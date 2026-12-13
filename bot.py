import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass, asdict
from datetime import datetime, date, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

import httpx
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import Message, ReplyKeyboardMarkup, KeyboardButton
from bs4 import BeautifulSoup

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("uksivt_bot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise RuntimeError("Задай переменную окружения BOT_TOKEN перед запуском!")

DEFAULT_GROUP_ID = int(os.getenv("DEFAULT_GROUP_ID", "103"))
CHECK_INTERVAL_SEC = int(os.getenv("CHECK_INTERVAL_SEC", "180"))  # каждые 3 минуты
STATE_FILE = os.getenv("STATE_FILE", "state.json")
TZ = ZoneInfo(os.getenv("TZ", "Asia/Yekaterinburg"))

BASE_URL = "https://schedule.uksivt.ru/public"
BELLS_URL = "https://schedule.uksivt.ru/public/bells"

WEEKDAY_NAMES_FULL = [
    "Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"
]


@dataclass
class LessonItem:
    pair_num: str
    time_range: str
    subject: str
    teacher: str
    room: str
    status: str  # "обычно", "замена", "отмена", "перенос", "доставлена"
    extra: str


@dataclass
class DaySchedule:
    title: str
    short_date: str
    lessons: list[LessonItem]


@dataclass
class ParsedSchedule:
    group_name: str
    group_id: int
    week_label: str
    week_parity: str
    changes: list[str]
    days: list[DaySchedule]

    def snapshot(self) -> dict:
        return {
            "week": self.week_label,
            "changes": self.changes,
            "days": [asdict(d) for d in self.days],
        }


def clean(el) -> str:
    if not el:
        return ""
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip()


async def fetch_html(group_id: int, week_str: Optional[str] = None) -> str:
    params = {"mode": "group", "id": str(group_id)}
    if week_str:
        params["week"] = week_str
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        )
    }
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
        r = await client.get(BASE_URL, params=params, headers=headers)
        r.raise_for_status()
        return r.text


def parse_schedule(html: str, group_id: int) -> ParsedSchedule:
    soup = BeautifulSoup(html, "html.parser")

    raw_title = clean(soup.select_one("title"))
    group_name = raw_title.split("—")[0].replace("Расписание", "").replace("·", "").strip()
    if not group_name:
        group_name = f"Группа {group_id}"

    nav_title = clean(soup.select_one(".wk-nav .title"))
    nav_dates = ""
    wk_nav = soup.select_one(".wk-nav")
    if wk_nav:
        for sp in wk_nav.find_all("span", recursive=False):
            if not sp.get("class"):
                nav_dates = clean(sp)
                break
    week_label = " · ".join(p for p in [nav_title, nav_dates] if p) or "Текущая неделя"
    week_parity = clean(soup.select_one(".wk-nav .badge"))

    changes: list[str] = []
    for li in soup.select(".wk-subs__list li"):
        when_s = clean(li.select_one(".wk-subs__when"))
        badge_s = clean(li.select_one(".chg"))
        txt_s = clean(li.select_one(".wk-subs__txt"))
        line = " ".join(p for p in [when_s, f"[{badge_s}]" if badge_s else "", txt_s] if p)
        if line:
            changes.append(line)

    days: list[DaySchedule] = []
    for day_el in soup.select(".wk-days .wk-day"):
        h3_txt = clean(day_el.select_one("h3"))
        m = re.match(r"^([А-Яа-яЁё]+),\s*(\d{2}\.\d{2})", h3_txt)
        if m:
            day_title = f"{m.group(1)}, {m.group(2)}"
            short_date = m.group(2)
        else:
            day_title = h3_txt
            short_date = ""

        lessons: list[LessonItem] = []
        for slot in day_el.select(".slot"):
            pair_num = clean(slot.select_one(".when b"))
            times = [clean(s) for s in slot.select(".when small")]
            time_range = " – ".join(t for t in times if t)

            for cell in slot.select(".what .cell"):
                subj = clean(cell.select_one("b"))
                chg_badge = clean(cell.select_one(".chg")).lower()
                was_txt = clean(cell.select_one(".was"))
                note_i = clean(cell.select_one(".meta i"))
                classes = cell.get("class", [])

                if "gone" in classes or "отмен" in chg_badge or "пары не будет" in chg_badge:
                    status = "отмена"
                elif "incoming" in classes or "доставлен" in chg_badge:
                    status = "доставлена"
                elif "перенос" in chg_badge:
                    status = "перенос"
                elif "changed" in classes or "замен" in chg_badge:
                    status = "замена"
                else:
                    status = "обычно"

                meta_el = cell.select_one(".meta")
                teacher = ""
                room = ""
                if meta_el:
                    meta_copy = BeautifulSoup(str(meta_el), "html.parser")
                    for tag_i in meta_copy.find_all("i"):
                        tag_i.decompose()
                    parts = [p.strip() for p in re.split(r"[·|]", clean(meta_copy)) if p.strip()]
                    if len(parts) >= 1:
                        teacher = parts[0]
                    if len(parts) >= 2:
                        room = parts[1]

                extra_parts = [
                    p for p in [chg_badge if status != "обычно" else "", was_txt, note_i] if p
                ]
                lessons.append(
                    LessonItem(
                        pair_num=pair_num,
                        time_range=time_range,
                        subject=subj,
                        teacher=teacher,
                        room=room,
                        status=status,
                        extra=" • ".join(extra_parts),
                    )
                )

        days.append(DaySchedule(title=day_title, short_date=short_date, lessons=lessons))

    return ParsedSchedule(
        group_name=group_name,
        group_id=group_id,
        week_label=week_label,
        week_parity=week_parity,
        changes=changes,
        days=days,
    )


def fmt_lesson(l: LessonItem) -> str:
    icon = {
        "обычно": "📘",
        "замена": "🔄",
        "отмена": "❌",
        "перенос": "↪️",
        "доставлена": "➕",
    }.get(l.status, "📘")
    room_str = f"каб. {l.room}" if l.room else ""
    meta = " · ".join(p for p in [l.teacher, room_str] if p)
    out = [f"{icon} <b>{l.pair_num} пара</b> <code>({l.time_range})</code> — <b>{l.subject}</b>"]
    if meta:
        out.append(f"    {meta}")
    if l.extra:
        out.append(f"    <i>{l.extra}</i>")
    return "\n".join(out)


def fmt_day(d: DaySchedule, label: str = "") -> str:
    head = f"<b>{label}{d.title}</b>" if label else f"<b>{d.title}</b>"
    if not d.lessons:
        return f"{head}\nПар нет."
    return f"{head}\n\n" + "\n".join(fmt_lesson(l) for l in d.lessons)


def find_day(sched: ParsedSchedule, dt: date) -> Optional[DaySchedule]:
    target_dm = dt.strftime("%d.%m")
    for d in sched.days:
        if d.short_date == target_dm:
            return d
    wd = dt.weekday()
    if wd < len(WEEKDAY_NAMES_FULL):
        prefix = WEEKDAY_NAMES_FULL[wd].lower()
        for d in sched.days:
            if d.title.lower().startswith(prefix):
                return d
    return None


def load_state() -> dict:
    if not os.path.exists(STATE_FILE):
        return {"users": {}, "groups": {}}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"users": {}, "groups": {}}


def save_state(state: dict) -> None:
    tmp = f"{STATE_FILE}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


def get_gid(state: dict, chat_id: int) -> int:
    return int(state.get("users", {}).get(str(chat_id), {}).get("group_id", DEFAULT_GROUP_ID))


def set_gid(state: dict, chat_id: int, gid: int) -> None:
    state.setdefault("users", {})[str(chat_id)] = {"group_id": gid}
    save_state(state)


def kb_main() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="Сегодня"), KeyboardButton(text="Завтра")],
            [KeyboardButton(text="Неделя"), KeyboardButton(text="Замены")],
            [KeyboardButton(text="Звонки"), KeyboardButton(text="Группа")],
        ],
        resize_keyboard=True,
    )


dp = Dispatcher()


@dp.message(Command("start"))
async def on_start(msg: Message):
    state = load_state()
    gid = get_gid(state, msg.chat.id)
    set_gid(state, msg.chat.id, gid)
    await msg.answer(
        f"Готово! Я слежу за расписанием УКСИВТ (группа <code>id={gid}</code>).\n\n"
        "• Нажимай кнопки внизу для расписания и замен.\n"
        "• При появлении новых замен или изменений я пришлю уведомление.\n"
        "• Сменить группу: <code>/group ID</code> (например, <code>/group 103</code>)",
        reply_markup=kb_main(),
        parse_mode="HTML",
    )


@dp.message(Command("group"))
async def on_group_cmd(msg: Message):
    parts = (msg.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await msg.answer("Пример: <code>/group 103</code>", parse_mode="HTML")
        return
    gid = int(parts[1])
    state = load_state()
    set_gid(state, msg.chat.id, gid)
    try:
        html = await fetch_html(gid)
        sched = parse_schedule(html, gid)
        await msg.answer(f"✅ Выбрана группа: <b>{sched.group_name}</b> (<code>id={gid}</code>)", parse_mode="HTML")
    except Exception as e:
        await msg.answer(f"Группа <code>id={gid}</code> сохранена, но проверить страницу пока не удалось: {e}", parse_mode="HTML")


@dp.message(F.text == "Группа")
async def on_group_btn(msg: Message):
    state = load_state()
    gid = get_gid(state, msg.chat.id)
    await msg.answer(
        f"Текущая группа: <code>id={gid}</code>\n"
        f"Страница: {BASE_URL}?mode=group&id={gid}\n"
        "Сменить: <code>/group 103</code>",
        parse_mode="HTML",
    )


@dp.message(F.text == "Звонки")
@dp.message(Command("bells"))
async def on_bells(msg: Message):
    await msg.answer(f"Расписание звонков: {BELLS_URL}")


@dp.message(F.text.in_({"Сегодня", "Завтра", "Неделя", "Замены"}))
async def on_schedule_action(msg: Message):
    state = load_state()
    gid = get_gid(state, msg.chat.id)
    now_dt = datetime.now(TZ)
    target_dt = now_dt.date() if msg.text != "Завтра" else (now_dt.date() + timedelta(days=1))

    week_param = None
    if msg.text == "Завтра" and target_dt.weekday() == 6:
        target_dt = target_dt + timedelta(days=1)
        week_param = target_dt.isoformat()

    try:
        html = await fetch_html(gid, week_str=week_param)
        sched = parse_schedule(html, gid)
    except Exception as e:
        logger.exception("Fetch error")
        await msg.answer(f"⚠️ Не удалось получить расписание: {e}")
        return

    parity = f" ({sched.week_parity})" if sched.week_parity else ""
    header = f"<b>{sched.group_name}</b> · {sched.week_label}{parity}\n\n"

    if msg.text == "Замены":
        if not sched.changes:
            await msg.answer(f"{header}На этой неделе изменений нет.", parse_mode="HTML")
        else:
            body = "\n".join(f"• {c}" for c in sched.changes)
            await msg.answer(f"{header}<b>Изменения на неделе:</b>\n{body}", parse_mode="HTML")
        return

    if msg.text == "Неделя":
        blocks = [header]
        for d in sched.days:
            blocks.append(fmt_day(d))
            blocks.append("────────────")
        full_text = "\n".join(blocks[:-1])
        for pos in range(0, len(full_text), 3800):
            await msg.answer(full_text[pos:pos + 3800], parse_mode="HTML")
        return

    day = find_day(sched, target_dt)
    if not day:
        await msg.answer(f"{header}На {target_dt.strftime('%d.%m.%Y')} расписания нет.", parse_mode="HTML")
        return

    prefix = "Сегодня · " if msg.text == "Сегодня" else "Завтра · "
    await msg.answer(header + fmt_day(day, label=prefix), parse_mode="HTML")


async def watch_loop(bot: Bot):
    while True:
        await asyncio.sleep(CHECK_INTERVAL_SEC)
        try:
            state = load_state()
            users = state.get("users", {})
            if not users:
                continue

            group_chats: dict[int, list[int]] = {}
            for chat_str, info in users.items():
                gid = int(info.get("group_id", DEFAULT_GROUP_ID))
                group_chats.setdefault(gid, []).append(int(chat_str))

            groups_state = state.setdefault("groups", {})
            updated = False

            for gid, chats in group_chats.items():
                html = await fetch_html(gid)
                sched = parse_schedule(html, gid)
                snap = sched.snapshot()
                gkey = str(gid)
                prev = groups_state.get(gkey)

                if prev is None:
                    groups_state[gkey] = snap
                    updated = True
                    continue

                if prev != snap:
                    old_changes = set(prev.get("changes", []))
                    new_changes = [c for c in sched.changes if c not in old_changes]

                    lines = [
                        f"🔔 <b>Обновление расписания: {sched.group_name}</b>",
                        f"<i>{sched.week_label}</i>\n",
                    ]
                    if new_changes:
                        lines.append("<b>Новые изменения / замены:</b>")
                        lines.extend(f"• {c}" for c in new_changes)
                    elif sched.changes:
                        lines.append("<b>Изменения на неделе обновились:</b>")
                        lines.extend(f"• {c}" for c in sched.changes)
                    else:
                        lines.append("Состав пар или замен на странице обновился.")

                    text = "\n".join(lines)
                    for cid in chats:
                        try:
                            await bot.send_message(cid, text, parse_mode="HTML")
                        except Exception as err:
                            logger.warning("Failed to notify %s: %s", cid, err)

                    groups_state[gkey] = snap
                    updated = True

            if updated:
                save_state(state)

        except Exception as e:
            logger.exception("Watcher error: %s", e)


async def main():
    bot = Bot(token=BOT_TOKEN)
    task = asyncio.create_task(watch_loop(bot))
    try:
        await dp.start_polling(bot)
    finally:
        task.cancel()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
