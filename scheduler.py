"""Автозапуск квизов по расписанию.

Схема принципиально другая, чем run_once на весь день вперёд: раз в минуту
тик сверяет текущее время со слотами. Такой планировщик переживает рестарт —
после подъёма бот сам увидит, что слот наступил, и откроет регистрацию.

Защита от двойного запуска — атомарный UPDATE last_run_date в SQLite
(db.claim_schedule_run), а не флаг в памяти.
"""

import logging
from datetime import datetime, timedelta, timezone

from telegram.ext import ContextTypes

import awards
import db
import engine
import packs
import texts
from config import (ANNOUNCE_AT, ANNOUNCE_IMAGE_BASE, ANNOUNCE_IMAGE_EXT,
                    MONTH_SLUG, MSK, TIMINGS)

log = logging.getLogger(__name__)

# Если бот лежал и проспал слот — запускаем с опозданием не больше этого.
LATE_GRACE = timedelta(minutes=15)
# Слоты, о занятости которых уже написали в лог.
_reported_busy: set[int] = set()
# Минимальный запас на регистрацию при опоздавшем старте.
LATE_LEAD = timedelta(minutes=3)

DAY_ALIASES = {
    "пн": 0, "вт": 1, "ср": 2, "чт": 3, "пт": 4, "сб": 5, "вс": 6,
    "mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6,
}
DAY_NAMES = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
DAILY = {"ежедневно", "daily", "всегда", "каждый день"}


class ScheduleError(Exception):
    pass


# ==================== Разбор пользовательского ввода ====================

def parse_days(raw: str) -> str:
    """'пн,ср,пт' | 'ежедневно' -> нормализованная строка для БД."""
    value = raw.strip().lower()
    if value in DAILY:
        return "daily"
    parts = [p.strip() for p in value.replace(" ", ",").split(",") if p.strip()]
    days = set()
    for p in parts:
        if p not in DAY_ALIASES:
            raise ScheduleError(f"не понимаю день «{p}». Используйте пн вт ср чт пт сб вс")
        days.add(DAY_ALIASES[p])
    if not days:
        raise ScheduleError("не указан ни один день")
    return ",".join(DAY_NAMES[d] for d in sorted(days))


def parse_time(raw: str) -> str:
    try:
        parsed = datetime.strptime(raw.strip(), "%H:%M")
    except ValueError:
        raise ScheduleError("время указывается как ЧЧ:ММ, например 20:00") from None
    return parsed.strftime("%H:%M")


def parse_pack_source(raw: str) -> tuple[str, str]:
    """Возвращает (pack_source, pack_pool)."""
    value = raw.strip().lower()
    if value in ("auto", "авто", ""):
        return "auto", ""
    if value.startswith("auto:"):
        return "auto", value.split(":", 1)[1].strip()
    packs.load_pack(value)          # валидируем сразу, а не в момент запуска
    return value, ""


def days_match(days: str, weekday: int, today: str = "") -> bool:
    if days == "daily" or (today and days == today):
        return True
    return DAY_NAMES[weekday] in days.split(",")


def describe(row) -> str:
    days = "ежедневно" if row["days"] == "daily" else row["days"]
    if row["pack_source"] == "auto":
        pack = f"авто{':' + row['pack_pool'] if row['pack_pool'] else ''}"
    else:
        pack = row["pack_source"]
    state = "" if row["enabled"] else " (выключен)"
    lead = row["reg_lead_minutes"]
    return (f"#{row['id']} — {days} в {row['time_msk']} МСК, пакет: {pack}, "
            f"регистрация за {lead} мин{state}")


# ==================== Выбор пакета ====================

def pick_pack(chat_id: int, pack_source: str, pool: str) -> tuple[packs.Pack, bool]:
    """(пакет, признак повторного показа).

    Приоритет — ни разу не игранные в этой группе пакеты. Когда пул исчерпан,
    берётся тот, что не выпадал дольше всех, и бот честно об этом сообщает.
    """
    if pack_source != "auto":
        return packs.load_pack(pack_source), False

    available = packs.list_pack_ids(pool)
    if not available:
        raise ScheduleError(f"в пуле «{pool or 'все'}» нет ни одного пакета")

    played = db.played_pack_ids(chat_id)
    unplayed = [p for p in available if p not in played]
    if unplayed:
        pack, _ = packs.load_first_valid(unplayed)
        return pack, False

    last = db.last_played_at(chat_id)
    available.sort(key=lambda p: last.get(p, ""))
    pack, _ = packs.load_first_valid(available)
    return pack, True


# ==================== Тик ====================

def install(application) -> None:
    application.job_queue.run_repeating(
        tick, interval=TIMINGS.scheduler_tick, first=20, name="scheduler",
    )
    log.info("Планировщик запущен, период %s с", TIMINGS.scheduler_tick)


async def tick(context: ContextTypes.DEFAULT_TYPE) -> None:
    now_utc = datetime.now(timezone.utc)
    now_msk = now_utc.astimezone(MSK)
    today = now_msk.strftime("%Y-%m-%d")

    try:
        rows = await engine.to_db(db.list_schedules)
    except Exception:
        log.exception("Не удалось прочитать расписание")
        return

    try:
        await _announce_game_day(context, rows, now_msk, today)
    except Exception:
        log.exception("Ошибка публикации анонса")

    try:
        await awards.maybe_run(context, now_utc, now_msk, today)
    except Exception:
        log.exception("Ошибка церемонии награждения")

    for row in rows:
        try:
            await _maybe_run(context, row, now_utc, now_msk, today)
        except Exception:
            log.exception("Слот #%s: ошибка обработки", row["id"])


async def _announce_game_day(context, rows, now_msk, today: str) -> None:
    """Публикует анонс игрового дня в назначенный час.

    Темы показываются предварительно: при auto пакет выбирается в момент
    старта слота, поэтому вечерний набор может отличаться, если днём
    сыграют что-то вручную.
    """
    if not ANNOUNCE_AT:
        return
    try:
        hour, minute = (int(x) for x in ANNOUNCE_AT.split(":"))
    except ValueError:
        return

    announce_at = now_msk.replace(hour=hour, minute=minute, second=0, microsecond=0)
    # Окно в 10 минут: если бот в этот момент лежал, анонс всё равно выйдет.
    if not (announce_at <= now_msk < announce_at + timedelta(minutes=10)):
        return

    by_chat: dict[int, list] = {}
    for row in rows:
        if days_match(row["days"], now_msk.weekday(), today) and row["skip_date"] != today:
            by_chat.setdefault(row["chat_id"], []).append(row)

    for chat_id, slots in by_chat.items():
        if not await engine.to_db(db.claim_announcement, chat_id, today):
            continue
        try:
            await _publish_announce(context, chat_id, slots, now_msk, today)
        except Exception:
            log.exception("Анонс для чата %s не отправлен", chat_id)


def _announce_image(now_msk) -> str | None:
    """URL картинки для сегодняшнего анонса: <месяц><число>, например oct5.png.

    Раньше номер был порядковым и считался по таблице анонсов. Любой сбой
    в счёте — пропущенный день, перевыпуск, ручная правка — сдвигал всю
    оставшуюся месячную серию, и картинки разъезжались с днями. Число
    месяца ни от чего не зависит и совпадает с тем, как файлы называют
    руками, когда рисуют их заранее на месяц вперёд.
    """
    if not ANNOUNCE_IMAGE_BASE:
        return None
    месяц = MONTH_SLUG[now_msk.month - 1]
    return f"{ANNOUNCE_IMAGE_BASE}{месяц}{now_msk.day}{ANNOUNCE_IMAGE_EXT}"


async def _publish_announce(context, chat_id: int, slots, now_msk, today: str) -> None:
    slots = sorted(slots, key=lambda r: r["time_msk"])
    # Один и тот же пакет не должен попасть в анонс дважды.
    занято = await engine.to_db(db.played_pack_ids, chat_id)
    занято = set(занято)

    строки = []
    for row in slots:
        if row["pack_source"] != "auto":
            pack_id = row["pack_source"]
        else:
            доступно = [p for p in packs.list_pack_ids(row["pack_pool"])
                        if p not in занято]
            pack_id = доступно[0] if доступно else None
        if not pack_id:
            строки.append((row["time_msk"], "тема будет объявлена позже"))
            continue
        занято.add(pack_id)
        try:
            строки.append((row["time_msk"], packs.load_pack(pack_id).title))
        except Exception:
            строки.append((row["time_msk"], "тема будет объявлена позже"))

    final = await engine.to_db(db.awards_for_chat, chat_id)
    ceremony = next((r for r in final if r["run_date"] == today and not r["done_at"]), None)
    image = _announce_image(now_msk)
    thread_id = slots[0]["thread_id"]
    base = {"chat_id": chat_id}
    if thread_id:
        base["message_thread_id"] = thread_id

    def announcement(with_image=False):
        text = texts.game_day_announce(now_msk.date(), строки, with_image=with_image)
        if ceremony and any(row["days"] == today for row in slots):
            return (f"🏆 Финал сезона\n\n{text}\n\n"
                    f"🏅 {ceremony['time_msk']} — награждение по итогам сезона. "
                    "Если последняя игра ещё идёт, начнём после её завершения.")
        return text

    msg = None
    if image:
        text = announcement(with_image=True)
        try:
            msg = await context.bot.send_photo(photo=image, caption=text, **base)
        except Exception:
            # Картинки на этот месяц может не быть — анонс важнее оформления.
            log.warning("Картинка анонса недоступна (%s), шлём текстом", image)

    if msg is None:
        text = announcement()
        msg = await context.bot.send_message(text=text, **base)
    await engine.to_db(db.save_announcement_message, chat_id, today, msg.message_id)
    try:
        await context.bot.pin_chat_message(chat_id=chat_id, message_id=msg.message_id)
    except Exception:
        log.warning("Анонс не закрепился в чате %s", chat_id, exc_info=True)
    log.info("Анонс игрового дня опубликован в чате %s (%s игр)", chat_id, len(строки))


async def announce_now(context, chat_id: int) -> str:
    """Публикует анонс игрового дня по требованию. Возвращает ответ админу.

    Автоанонс выходит раз в день и строит расписание из того, что доступно
    на тот момент. Если пакеты завели позже, в анонсе остаются заглушки
    «тема будет объявлена позже», и переиграть это было нечем: отметку дня
    claim_announcement второй раз не отдаёт.

    Сначала публикуем, потом убираем прежнее сообщение: при обратном
    порядке сорвавшаяся отправка оставила бы группу вообще без анонса.
    """
    now_msk = datetime.now(timezone.utc).astimezone(MSK)
    today = now_msk.strftime("%Y-%m-%d")

    rows = await engine.to_db(db.list_schedules, chat_id)
    slots = [r for r in rows if r["enabled"]
             and days_match(r["days"], now_msk.weekday(), today)
             and r["skip_date"] != today]
    if not slots:
        return "❌ На сегодня автозапусков в этой группе нет — анонсировать нечего."

    previous = await engine.to_db(db.announcement, chat_id, today)
    if previous is None:
        # Нумерация картинок считает свой же день, поэтому отметка нужна
        # до публикации, а не после.
        await engine.to_db(db.claim_announcement, chat_id, today)

    await _publish_announce(context, chat_id, slots, now_msk, today)

    if previous is not None:
        await engine.quiet_delete(context, chat_id, previous["message_id"])
        return "✅ Анонс опубликован заново, прежний убран."
    return "✅ Анонс опубликован."


async def _maybe_run(context, row, now_utc, now_msk, today) -> None:
    """Проверяет один слот и при совпадении запускает квиз."""
    if not days_match(row["days"], now_msk.weekday(), today):
        return
    if row["last_run_date"] == today or row["skip_date"] == today:
        return

    hour, minute = (int(x) for x in row["time_msk"].split(":"))
    start_msk = now_msk.replace(hour=hour, minute=minute, second=0, microsecond=0)
    start_utc = start_msk.astimezone(timezone.utc)
    open_at = start_utc - timedelta(minutes=row["reg_lead_minutes"])

    if now_utc < open_at:
        return                       # ещё рано
    if now_utc > start_utc + LATE_GRACE:
        return                       # слот проспан, ждём следующего дня

    chat_id = row["chat_id"]
    if chat_id in engine.LIVE:
        # Логируем один раз за слот, а не каждую минуту: строка повторялась
        # весь квиз и засоряла лог.
        if row["id"] not in _reported_busy:
            _reported_busy.add(row["id"])
            log.info("Слот #%s ждёт: в чате идёт квиз", row["id"])
        return
    existing = await engine.to_db(db.active_game_for_chat, chat_id)
    if existing:
        if row["id"] not in _reported_busy:
            _reported_busy.add(row["id"])
            log.info("Слот #%s ждёт: незакрытая игра %s", row["id"], existing["id"])
        return
    _reported_busy.discard(row["id"])

    # Атомарная заявка. Если параллельный тик успел раньше — выходим.
    if not await engine.to_db(db.claim_schedule_run, row["id"], today):
        return

    try:
        pack, repeat = await engine.to_db(pick_pack, chat_id, row["pack_source"],
                                          row["pack_pool"])
    except Exception as e:
        log.exception("Слот #%s: не удалось выбрать пакет", row["id"])
        await _notify(context, chat_id, row["thread_id"],
                      f"⚠️ Автозапуск квиза отменён: {e}")
        return

    # Опоздали к слоту — даём людям хотя бы несколько минут на регистрацию.
    actual_start = start_utc if start_utc > now_utc else now_utc + LATE_LEAD

    game = await engine.create_game(
        context, chat_id=chat_id, thread_id=row["thread_id"], pack=pack,
        creator_id=row["created_by"], start_utc=actual_start, source="schedule",
    )
    log.info("Слот #%s запустил квиз %s (пакет %s)", row["id"], game.game_id, pack.pack_id)

    if repeat:
        await _notify(context, chat_id, row["thread_id"],
                      "ℹ️ Все пакеты из пула уже сыграны в этой группе — "
                      "берём самый давний. Пора добавить новые вопросы.")


async def _notify(context, chat_id: int, thread_id, text: str) -> None:
    kwargs = {"chat_id": chat_id, "text": text}
    if thread_id:
        kwargs["message_thread_id"] = thread_id
    try:
        await context.bot.send_message(**kwargs)
    except Exception:
        log.warning("Не удалось уведомить чат %s", chat_id, exc_info=True)
