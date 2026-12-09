"""Бот-аукцион каналов и ботов Telegram.

Бот не принимает деньги за товар. Он принимает лоты от продавцов,
публикует их в канале, ведёт торги и передаёт контакты сторон после итогов.
"""
import asyncio
import html
import logging
import os
import re
import secrets
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

from db import DB


# ---------------------------------------------------------------- настройки
def load_env(path: str = ".env") -> None:
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env()

TOKEN = os.environ["BOT_TOKEN"]
CHANNEL = os.environ["CHANNEL"]                       # например @auctiontelegram_ru
CHANNEL_NAME = CHANNEL.lstrip("@")
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x}
CURRENCY = os.getenv("CURRENCY", "₽")
SNIPE_MIN = int(os.getenv("SNIPE_MINUTES", "2"))      # продление при поздней ставке
CONTACT_HOURS = int(os.getenv("CONTACT_HOURS", "24"))  # время на связь после торгов
MAX_OPEN_LOTS = int(os.getenv("MAX_OPEN_LOTS", "3"))   # лотов на модерации/в торгах на продавца
BAN_STRIKES = int(os.getenv("BAN_STRIKES", "3"))       # 0 = не банить автоматически
AUTO_APPROVE = os.getenv("AUTO_APPROVE", "0") == "1"   # публиковать подтверждённые каналы без модерации
DB_PATH = os.getenv("DB_PATH", "auction.db")
TZ = ZoneInfo(os.getenv("TIMEZONE", "Europe/Moscow"))
TZ_LABEL = os.getenv("TIMEZONE_LABEL", "МСК")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("auction")

bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML,
                                              link_preview_is_disabled=True))
db = DB(DB_PATH)
router = Router()
router.message.filter(F.chat.type == "private")
BOT_USERNAME = ""

BTN_NEW, BTN_MY, BTN_RULES = "➕ Создать лот", "📋 Мои лоты", "📜 Правила"
MENU = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text=BTN_NEW), KeyboardButton(text=BTN_MY)],
              [KeyboardButton(text=BTN_RULES)]],
    resize_keyboard=True,
)

RULES = (
    "📜 <b>Правила аукциона</b>\n\n"
    "1. Бот проводит торги, но не принимает оплату и не гарантирует сделку.\n"
    "2. Продавец обязан подтвердить владение каналом или ботом.\n"
    f"3. После торгов победитель и продавец получают контакты друг друга и в течение "
    f"{CONTACT_HOURS} часов выходят на связь.\n"
    "4. Крупные сделки советуем проводить через проверенного гаранта.\n"
    "5. Если сторона пропала, вторая отмечает это в боте, нарушителю ставится отметка.\n"
    "6. Накрутка подписчиков, фейковые ставки и запрещённый контент недопустимы.\n"
    f"7. Ставка в последние {SNIPE_MIN} мин. продлевает торги на {SNIPE_MIN} мин."
)


# ---------------------------------------------------------------- утилиты
def esc(x) -> str:
    return html.escape(str(x if x is not None else ""))


def money(n: int) -> str:
    return f"{int(n):,}".replace(",", " ") + f" {CURRENCY}"


def fmt_time(ts: int) -> str:
    return datetime.fromtimestamp(ts, TZ).strftime("%d.%m %H:%M") + f" {TZ_LABEL}"


def lot_link(lot) -> str:
    return f"https://t.me/{lot['ref'].lstrip('@')}"


def post_link(lot) -> str:
    return f"https://t.me/{CHANNEL_NAME}/{lot['channel_msg_id']}"


def parse_int(text: str):
    digits = re.sub(r"[\s_,.]", "", text or "")
    if digits.isdigit() and 0 < int(digits) < 10**10:
        return int(digits)
    return None


def normalize_ref(text: str):
    m = re.match(r"^(?:https?://)?(?:t\.me/)?@?([A-Za-z][A-Za-z0-9_]{4,31})/?$", (text or "").strip())
    return f"@{m.group(1)}" if m else None


async def notify_admins(text: str, kb=None):
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id, text, reply_markup=kb)
        except Exception as e:  # noqa: BLE001
            log.warning("Не удалось написать админу %s: %s", admin_id, e)


async def safe_send(user_id: int, text: str, kb=None) -> bool:
    try:
        await bot.send_message(user_id, text, reply_markup=kb)
        return True
    except (TelegramForbiddenError, TelegramBadRequest) as e:
        log.info("Не удалось написать %s: %s", user_id, e)
        return False


def username_of(user_id) -> str:
    u = db.get_user(user_id)
    return f"@{u['username']}" if u and u["username"] else f"id{user_id}"


# ---------------------------------------------------------------- тексты лота
def lot_text(l) -> str:
    kind = "Канал" if l["kind"] == "channel" else "Бот"
    aud = "Подписчики" if l["kind"] == "channel" else "Пользователи"
    lines = [f"🔨 <b>ЛОТ №{l['id']} | {kind} «{esc(l['title'])}»</b>", "",
             f"📌 Тематика: {esc(l['topic'])}",
             f"👥 {aud}: {esc(l['audience'])}" + (f" | {esc(l['extra'])}" if l["extra"] else "")]
    if l["verified"]:
        lines.append("✅ Владение подтверждено")
    lines += [f"🔗 {esc(l['ref'])}", "", f"📝 {esc(l['description'])}", "", "━━━━━━━━━━"]
    st = l["status"]
    if st == "active":
        if l["bids_count"] == 0:
            lines.append(f"💰 Старт: <b>{money(l['start_price'])}</b>")
        else:
            lines.append(f"💰 Текущая ставка: <b>{money(l['current_price'])}</b> "
                         f"(ставок: {l['bids_count']})")
        lines += [f"📈 Шаг: {money(l['step'])}",
                  f"⏰ Окончание: {fmt_time(l['end_time'])}",
                  f"Ставка в последние {SNIPE_MIN} мин. продлевает торги на {SNIPE_MIN} мин."]
    elif st == "sold":
        lines += ["✅ <b>Торги завершены</b>", f"Финальная ставка: <b>{money(l['final_price'])}</b> "
                  f"(ставок: {l['bids_count']})",
                  f"Победитель и продавец получили контакты. На связь {CONTACT_HOURS} ч."]
    elif st == "no_bids":
        lines.append("⏹ <b>Торги завершены без ставок</b>")
    elif st == "cancelled":
        lines.append("🚫 <b>Лот снят с торгов</b>")
    else:
        lines += [f"💰 Старт: {money(l['start_price'])} | Шаг: {money(l['step'])}",
                  f"⏰ Торги идут {l['duration_h']} ч. после публикации"]
    return "\n".join(lines)


def bid_kb(l) -> InlineKeyboardMarkup:
    nxt = db.next_bid_amount(l)
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=f"🔨 Ставка {money(nxt)}", callback_data=f"bid:{l['id']}")]])


EMPTY_KB = InlineKeyboardMarkup(inline_keyboard=[])


async def refresh_post(lot_id: int):
    lot = db.get_lot(lot_id)
    if not lot or not lot["channel_msg_id"]:
        return
    text = lot_text(lot)
    kb = bid_kb(lot) if lot["status"] == "active" else EMPTY_KB
    try:
        if lot["photo_id"]:
            await bot.edit_message_caption(chat_id=CHANNEL, message_id=lot["channel_msg_id"],
                                           caption=text[:1024], reply_markup=kb)
        else:
            await bot.edit_message_text(text, chat_id=CHANNEL,
                                        message_id=lot["channel_msg_id"], reply_markup=kb)
    except TelegramBadRequest as e:
        if "not modified" not in str(e).lower():
            log.warning("Не удалось обновить пост лота %s: %s", lot_id, e)
    except TelegramRetryAfter as e:
        log.warning("Лимит правок, пост лота %s обновится со следующей ставкой (%ss)",
                    lot_id, e.retry_after)


async def publish_lot(lot_id: int):
    lot = db.get_lot(lot_id)
    now = int(time.time())
    db.update_lot(lot_id, status="active", start_time=now,
                  end_time=now + lot["duration_h"] * 3600, current_price=lot["start_price"])
    lot = db.get_lot(lot_id)
    text, kb = lot_text(lot), bid_kb(lot)
    if lot["photo_id"]:
        msg = await bot.send_photo(CHANNEL, lot["photo_id"], caption=text[:1024], reply_markup=kb)
    else:
        msg = await bot.send_message(CHANNEL, text, reply_markup=kb)
    db.update_lot(lot_id, channel_msg_id=msg.message_id)
    lot = db.get_lot(lot_id)
    await safe_send(lot["seller_id"],
                    f"🚀 Лот №{lot_id} опубликован: {post_link(lot)}\n"
                    f"Окончание: {fmt_time(lot['end_time'])}")


# ---------------------------------------------------------------- старт и меню
@router.message(CommandStart())
async def cmd_start(m: Message, command: CommandObject, state: FSMContext):
    await state.clear()
    u = m.from_user
    db.upsert_user(u.id, u.username, u.first_name, int(time.time()))
    if command.args and command.args.startswith("bid_"):
        text = "✅ Готово! Теперь вернитесь в канал и ещё раз нажмите кнопку ставки."
    else:
        text = ("👋 Это бот аукциона каналов и ботов Telegram.\n"
                f"Торги проходят в @{CHANNEL_NAME}.\n\n"
                "Здесь можно выставить свой лот. Ставки делаются кнопкой под лотом в канале.")
    if not u.username:
        text += ("\n\n⚠️ У вас не задан юзернейм. Он нужен, чтобы вторая сторона сделки могла "
                 "с вами связаться. Задайте его в настройках Telegram.")
    await m.answer(text, reply_markup=MENU)


@router.message(Command("cancel"))
async def cmd_cancel(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Отменено.", reply_markup=MENU)


@router.message(F.text == BTN_RULES)
async def show_rules(m: Message):
    await m.answer(RULES)


STATUS_RU = {"draft": "черновик", "pending": "на модерации", "active": "идут торги",
             "sold": "продан", "no_bids": "без ставок", "rejected": "отклонён",
             "cancelled": "снят"}


@router.message(F.text == BTN_MY)
async def my_lots(m: Message):
    lots = db.user_lots(m.from_user.id)
    if not lots:
        await m.answer("У вас пока нет лотов.")
        return
    lines = []
    for l in lots:
        link = f" — <a href=\"{post_link(l)}\">пост</a>" if l["channel_msg_id"] else ""
        price = l["current_price"] if l["bids_count"] else l["start_price"]
        lines.append(f"№{l['id']} «{esc(l['title'])}» | {STATUS_RU.get(l['status'], l['status'])} "
                     f"| {money(price)}{link}")
    await m.answer("\n".join(lines))


# ---------------------------------------------------------------- создание лота
class Form(StatesGroup):
    ref = State()
    title = State()
    topic = State()
    audience = State()
    extra = State()
    description = State()
    price = State()
    step = State()
    photo = State()


@router.message(F.text == BTN_NEW)
async def new_lot(m: Message, state: FSMContext):
    await state.clear()
    u = m.from_user
    db.upsert_user(u.id, u.username, u.first_name, int(time.time()))
    user = db.get_user(u.id)
    if user["banned"]:
        await m.answer("Вам недоступно размещение лотов.")
        return
    if not u.username:
        await m.answer("Задайте юзернейм в настройках Telegram: он нужен для связи с покупателем.")
        return
    if db.count_open_lots(u.id) >= MAX_OPEN_LOTS:
        await m.answer(f"У вас уже {MAX_OPEN_LOTS} активных лота(ов). Дождитесь завершения торгов.")
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="📢 Канал", callback_data="kind:channel"),
        InlineKeyboardButton(text="🤖 Бот", callback_data="kind:bot")]])
    await m.answer("Что вы продаёте? (Отмена: /cancel)", reply_markup=kb)


@router.callback_query(F.data.startswith("kind:"))
async def pick_kind(cb: CallbackQuery, state: FSMContext):
    kind = cb.data.split(":")[1]
    await state.update_data(kind=kind)
    await state.set_state(Form.ref)
    what = "канала" if kind == "channel" else "бота"
    await cb.message.answer(f"Пришлите юзернейм {what}, например @example (только публичный).")
    await cb.answer()


@router.message(Form.ref, F.text)
async def form_ref(m: Message, state: FSMContext):
    ref = normalize_ref(m.text)
    if not ref:
        await m.answer("Не похоже на публичный юзернейм. Пришлите вид @example или ссылку t.me/example.")
        return
    if db.ref_in_use(ref):
        await m.answer("Этот лот уже выставлен или ждёт модерации.")
        return
    data = await state.get_data()
    if data["kind"] == "channel":
        try:
            chat = await bot.get_chat(ref)
        except (TelegramBadRequest, TelegramForbiddenError):
            await m.answer("Не нашёл такой канал. Проверьте юзернейм.")
            return
        if chat.type != "channel":
            await m.answer("Это не канал. Пришлите юзернейм канала.")
            return
    await state.update_data(ref=ref)
    await state.set_state(Form.title)
    await m.answer("Название лота (как будет в заголовке):")


@router.message(Form.title, F.text)
async def form_title(m: Message, state: FSMContext):
    await state.update_data(title=m.text.strip()[:80])
    await state.set_state(Form.topic)
    await m.answer("Тематика (например: крипта, юмор, новости города):")


@router.message(Form.topic, F.text)
async def form_topic(m: Message, state: FSMContext):
    await state.update_data(topic=m.text.strip()[:60])
    data = await state.get_data()
    await state.set_state(Form.audience)
    await m.answer("Сколько подписчиков?" if data["kind"] == "channel"
                   else "Сколько пользователей у бота?")


@router.message(Form.audience, F.text)
async def form_audience(m: Message, state: FSMContext):
    await state.update_data(audience=m.text.strip()[:40])
    data = await state.get_data()
    await state.set_state(Form.extra)
    await m.answer("Средний охват поста, возраст канала, источник трафика (кратко):"
                   if data["kind"] == "channel" else
                   "Активные за 30 дней, возраст бота, есть ли доход (кратко):")
    await m.answer("Если добавить нечего, отправьте «-».")


@router.message(Form.extra, F.text)
async def form_extra(m: Message, state: FSMContext):
    text = m.text.strip()
    await state.update_data(extra=None if text == "-" else text[:100])
    await state.set_state(Form.description)
    await m.answer("Описание лота (2-3 предложения, до 400 символов): о чём он и почему продаётся.")


@router.message(Form.description, F.text)
async def form_desc(m: Message, state: FSMContext):
    await state.update_data(description=m.text.strip()[:400])
    await state.set_state(Form.price)
    await m.answer(f"Стартовая цена в {CURRENCY} (число):")


@router.message(Form.price, F.text)
async def form_price(m: Message, state: FSMContext):
    n = parse_int(m.text)
    if not n:
        await m.answer("Нужно целое число больше нуля.")
        return
    await state.update_data(start_price=n)
    await state.set_state(Form.step)
    await m.answer(f"Шаг ставки в {CURRENCY} (число):")


@router.message(Form.step, F.text)
async def form_step(m: Message, state: FSMContext):
    n = parse_int(m.text)
    if not n:
        await m.answer("Нужно целое число больше нуля.")
        return
    await state.update_data(step=n)
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=f"{h} ч", callback_data=f"dur:{h}") for h in (6, 12, 24, 48, 72)]])
    await m.answer("Длительность торгов:", reply_markup=kb)


@router.callback_query(F.data.startswith("dur:"))
async def pick_duration(cb: CallbackQuery, state: FSMContext):
    if await state.get_state() != Form.step.state:
        await cb.answer()
        return
    await state.update_data(duration_h=int(cb.data.split(":")[1]))
    await state.set_state(Form.photo)
    await cb.message.answer("Пришлите картинку для лота (скриншот статистики или обложку) "
                            "или отправьте «-», чтобы пропустить.")
    await cb.answer()


async def finish_form(m: Message, state: FSMContext, photo_id):
    d = await state.get_data()
    lot_id = db.create_lot(
        int(time.time()), seller_id=m.from_user.id, kind=d["kind"], ref=d["ref"],
        title=d["title"], topic=d["topic"], audience=d["audience"], extra=d.get("extra"),
        description=d["description"], start_price=d["start_price"], step=d["step"],
        duration_h=d["duration_h"], photo_id=photo_id,
        verify_code="AUC-" + secrets.token_hex(3).upper())
    await state.clear()
    lot = db.get_lot(lot_id)
    rows = []
    if lot["kind"] == "channel":
        how = (f"Чтобы подтвердить владение, временно добавьте в описание канала код "
               f"<code>{lot['verify_code']}</code> и нажмите «Проверить владение». "
               "После проверки код можно убрать.")
        rows.append([InlineKeyboardButton(text="🔎 Проверить владение", callback_data=f"ver:{lot_id}")])
    else:
        how = (f"Для подтверждения владения добавьте в описание бота код "
               f"<code>{lot['verify_code']}</code> (BotFather → Edit Bot → Edit Description). "
               "Модератор проверит его вручную.")
    rows.append([InlineKeyboardButton(text="📤 Отправить на модерацию", callback_data=f"sub:{lot_id}")])
    rows.append([InlineKeyboardButton(text="🗑 Удалить черновик", callback_data=f"del:{lot_id}")])
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    await m.answer("Так будет выглядеть лот:\n\n" + lot_text(lot))
    await m.answer(how, reply_markup=kb)


@router.message(Form.photo, F.photo)
async def form_photo(m: Message, state: FSMContext):
    await finish_form(m, state, m.photo[-1].file_id)


@router.message(Form.photo, F.text)
async def form_photo_skip(m: Message, state: FSMContext):
    if m.text.strip() in {"-", "пропустить", "Пропустить"}:
        await finish_form(m, state, None)
    else:
        await m.answer("Пришлите картинку или отправьте «-», чтобы пропустить.")


# ---------------------------------------------------------------- проверка и модерация
def _own_draft(cb: CallbackQuery, lot):
    return lot and lot["seller_id"] == cb.from_user.id


@router.callback_query(F.data.startswith("ver:"))
async def verify_owner(cb: CallbackQuery):
    lot = db.get_lot(int(cb.data.split(":")[1]))
    if not _own_draft(cb, lot) or lot["kind"] != "channel":
        await cb.answer("Недоступно", show_alert=True)
        return
    try:
        chat = await bot.get_chat(lot["ref"])
    except (TelegramBadRequest, TelegramForbiddenError):
        await cb.answer("Не удалось прочитать канал. Проверьте, что он публичный.", show_alert=True)
        return
    if lot["verify_code"] not in (chat.description or ""):
        await cb.answer("Код в описании канала не найден. Сохраните описание и повторите.",
                        show_alert=True)
        return
    fields = {"verified": 1}
    try:
        count = await bot.get_chat_member_count(lot["ref"])
        fields["audience"] = f"{count:,}".replace(",", " ") + " (данные Telegram)"
    except Exception:  # noqa: BLE001
        pass
    db.update_lot(lot["id"], **fields)
    await cb.answer("✅ Владение подтверждено", show_alert=True)


@router.callback_query(F.data.startswith("del:"))
async def delete_draft(cb: CallbackQuery):
    lot = db.get_lot(int(cb.data.split(":")[1]))
    if _own_draft(cb, lot) and lot["status"] == "draft":
        db.delete_draft(lot["id"])
        await cb.message.edit_text("Черновик удалён.")
    await cb.answer()


@router.callback_query(F.data.startswith("sub:"))
async def submit_lot(cb: CallbackQuery):
    lot = db.get_lot(int(cb.data.split(":")[1]))
    if not _own_draft(cb, lot) or lot["status"] != "draft":
        await cb.answer("Уже отправлено или недоступно", show_alert=True)
        return
    if lot["kind"] == "channel" and not lot["verified"]:
        await cb.answer("Сначала подтвердите владение каналом.", show_alert=True)
        return
    if db.count_open_lots(cb.from_user.id) >= MAX_OPEN_LOTS:
        await cb.answer("Достигнут лимит активных лотов.", show_alert=True)
        return
    db.update_lot(lot["id"], status="pending")
    await cb.message.edit_text(f"📤 Лот №{lot['id']} отправлен. Сообщим, когда он будет опубликован.")
    await cb.answer()
    if AUTO_APPROVE and lot["verified"]:
        await publish_lot(lot["id"])
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Опубликовать", callback_data=f"adm_ok:{lot['id']}"),
        InlineKeyboardButton(text="❌ Отклонить", callback_data=f"adm_no:{lot['id']}")]])
    mark = "подтверждено кодом" if lot["verified"] else f"НЕ подтверждено, код {lot['verify_code']}"
    await notify_admins(f"🆕 Новый лот на модерации. Продавец: {username_of(lot['seller_id'])}\n"
                        f"Владение: {mark}\n\n" + lot_text(lot), kb)


@router.callback_query(F.data.startswith("adm_"))
async def admin_decision(cb: CallbackQuery):
    if cb.from_user.id not in ADMIN_IDS:
        await cb.answer("Только для администраторов", show_alert=True)
        return
    action, lot_id = cb.data.split(":")
    lot = db.get_lot(int(lot_id))
    if not lot or lot["status"] != "pending":
        await cb.answer("Лот уже обработан", show_alert=True)
        return
    if action == "adm_ok":
        await publish_lot(lot["id"])
        await cb.message.edit_text(f"✅ Лот №{lot['id']} опубликован.")
    else:
        db.update_lot(lot["id"], status="rejected")
        await safe_send(lot["seller_id"], f"❌ Лот №{lot['id']} отклонён модератором. "
                        "Проверьте правила и подайте лот заново.")
        await cb.message.edit_text(f"❌ Лот №{lot['id']} отклонён.")
    await cb.answer()


# ---------------------------------------------------------------- ставки
@router.callback_query(F.data.startswith("bid:"))
async def place_bid(cb: CallbackQuery):
    lot_id = int(cb.data.split(":")[1])
    u = cb.from_user
    if not db.get_user(u.id):
        await cb.answer(url=f"https://t.me/{BOT_USERNAME}?start=bid_{lot_id}")
        return
    if not u.username:
        await cb.answer("Задайте юзернейм в настройках Telegram, иначе продавец не сможет с вами "
                        "связаться.", show_alert=True)
        return
    db.upsert_user(u.id, u.username, u.first_name, int(time.time()))
    if db.get_user(u.id)["banned"]:
        await cb.answer("Вам недоступны ставки.", show_alert=True)
        return
    res = db.place_bid(lot_id, u.id, int(time.time()), SNIPE_MIN * 60)
    st = res["status"]
    if st == "closed":
        await cb.answer("Торги по этому лоту завершены.", show_alert=True)
    elif st == "own":
        await cb.answer("Нельзя делать ставки на свой лот.", show_alert=True)
    elif st == "leading":
        await cb.answer("Ваша ставка уже лидирует.", show_alert=True)
    else:
        extra = f"\nТорги продлены на {SNIPE_MIN} мин." if res["extended"] else ""
        await cb.answer(f"✅ Ставка {money(res['amount'])} принята.{extra}", show_alert=True)
        await refresh_post(lot_id)
        if res["prev_bidder"]:
            lot = db.get_lot(lot_id)
            await safe_send(res["prev_bidder"],
                            f"⚠️ Вашу ставку на лот №{lot_id} перебили. "
                            f"Сейчас: {money(res['amount'])}. {post_link(lot)}")


# ---------------------------------------------------------------- завершение торгов
async def finish_lot(lot):
    lot = db.close_lot(lot["id"], int(time.time()), CONTACT_HOURS * 3600)
    if not lot:
        return
    await refresh_post(lot["id"])
    link = post_link(lot)
    if lot["status"] == "no_bids":
        await bot.send_message(CHANNEL, f"⏹ <b>ЛОТ №{lot['id']} завершён без ставок.</b>\n{link}")
        await safe_send(lot["seller_id"], f"Торги по лоту №{lot['id']} завершились без ставок. "
                        "Можно выставить лот заново.")
        return
    await bot.send_message(
        CHANNEL,
        f"✅ <b>ЛОТ №{lot['id']} завершён</b>\n«{esc(lot['title'])}» продан за "
        f"<b>{money(lot['final_price'])}</b>\nСтавок: {lot['bids_count']} | "
        f"Участников: {db.count_bidders(lot['id'])}\n"
        f"Победитель и продавец получили контакты. На связь {CONTACT_HOURS} ч.\n{link}\n\n"
        "Хотите выставить свой лот? Бот: "
        f"https://t.me/{BOT_USERNAME}")
    winner, seller = lot["winner_id"], lot["seller_id"]
    ok = await safe_send(
        winner,
        f"🏆 Вы выиграли лот №{lot['id']} («{esc(lot['title'])}») со ставкой "
        f"{money(lot['final_price'])}.\nКонтакт продавца: {username_of(seller)}\n"
        f"На связь {CONTACT_HOURS} ч., лучше напишите первым.\n"
        "Мы не участвуем в оплате и передаче. Для крупной суммы используйте проверенного гаранта.")
    await safe_send(
        seller,
        f"✅ Торги по лоту №{lot['id']} завершены. Победитель: {username_of(winner)}, "
        f"ставка {money(lot['final_price'])}.\nСвяжитесь с ним в течение {CONTACT_HOURS} ч.\n"
        "Передавайте права на канал или бота только после получения оплаты или через гаранта.")
    if not ok:
        await notify_admins(f"⚠️ Победитель лота №{lot['id']} ({username_of(winner)}) недоступен "
                            "для бота, свяжитесь с ним вручную.")


async def send_followup(lot):
    db.update_lot(lot["id"], followup_sent=1)
    for role, uid, miss_text in (("seller", lot["seller_id"], "❌ Покупатель пропал"),
                                 ("buyer", lot["winner_id"], "❌ Продавец пропал")):
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✅ Сделка состоялась", callback_data=f"res:{lot['id']}:ok"),
            InlineKeyboardButton(text=miss_text, callback_data=f"res:{lot['id']}:miss")]])
        await safe_send(uid, f"Прошло {CONTACT_HOURS} ч. после торгов по лоту №{lot['id']} "
                        f"(«{esc(lot['title'])}»). Чем закончилась сделка?", kb)


@router.callback_query(F.data.startswith("res:"))
async def deal_result(cb: CallbackQuery):
    _, lot_id, value = cb.data.split(":")
    lot = db.get_lot(int(lot_id))
    uid = cb.from_user.id
    if not lot or lot["status"] != "sold" or uid not in (lot["seller_id"], lot["winner_id"]):
        await cb.answer("Недоступно", show_alert=True)
        return
    role = "seller" if uid == lot["seller_id"] else "buyer"
    other = lot["winner_id"] if role == "seller" else lot["seller_id"]
    if not db.set_result(lot["id"], role, value):
        await cb.answer("Вы уже отметили результат.", show_alert=True)
        return
    await cb.message.edit_text("Спасибо, результат записан.")
    await cb.answer()
    if value == "miss":
        strikes = db.add_strike(other)
        if BAN_STRIKES and strikes >= BAN_STRIKES:
            db.set_ban(other, True)
        await notify_admins(
            f"⚠️ Жалоба по лоту №{lot['id']}: {username_of(uid)} ({role}) сообщает, что "
            f"{username_of(other)} пропал. Отметок у него: {strikes}."
            + (" Автоматически заблокирован." if BAN_STRIKES and strikes >= BAN_STRIKES else "")
            + f"\nРучная блокировка: /ban {other}")


async def background():
    while True:
        try:
            now = int(time.time())
            for lot in db.due_lots(now):
                try:
                    await finish_lot(lot)
                except Exception:  # noqa: BLE001
                    log.exception("Ошибка завершения лота %s", lot["id"])
            for lot in db.followup_due(now):
                try:
                    await send_followup(lot)
                except Exception:  # noqa: BLE001
                    log.exception("Ошибка опроса по лоту %s", lot["id"])
        except Exception:  # noqa: BLE001
            log.exception("Ошибка фонового цикла")
        await asyncio.sleep(10)


# ---------------------------------------------------------------- команды админа
def is_admin(m: Message) -> bool:
    return m.from_user.id in ADMIN_IDS


@router.message(Command("ban"))
async def cmd_ban(m: Message, command: CommandObject):
    if is_admin(m) and command.args and command.args.strip().isdigit():
        db.set_ban(int(command.args.strip()), True)
        await m.answer("Заблокирован.")


@router.message(Command("unban"))
async def cmd_unban(m: Message, command: CommandObject):
    if is_admin(m) and command.args and command.args.strip().isdigit():
        db.set_ban(int(command.args.strip()), False)
        await m.answer("Разблокирован.")


@router.message(Command("closelot"))
async def cmd_closelot(m: Message, command: CommandObject):
    if not is_admin(m) or not command.args or not command.args.strip().isdigit():
        return
    lot = db.get_lot(int(command.args.strip()))
    if not lot or lot["status"] != "active":
        await m.answer("Лот не найден или не активен.")
        return
    db.update_lot(lot["id"], status="cancelled")
    await refresh_post(lot["id"])
    await safe_send(lot["seller_id"], f"Лот №{lot['id']} снят с торгов модератором.")
    await m.answer(f"Лот №{lot['id']} снят.")


@router.message(Command("lots"))
async def cmd_lots(m: Message):
    if not is_admin(m):
        return
    lots = db.active_lots()
    await m.answer("\n".join(
        f"№{l['id']} {esc(l['title'])} | {money(l['current_price'])} | до {fmt_time(l['end_time'])}"
        for l in lots) or "Активных лотов нет.")


@router.message(Command("stats"))
async def cmd_stats(m: Message):
    if is_admin(m):
        s = db.stats()
        await m.answer(f"Пользователей: {s['users']}\nАктивных лотов: {s['active']}\n"
                       f"На модерации: {s['pending']}\nПродано: {s['sold']}\n"
                       f"Без ставок: {s['no_bids']}\nВсего ставок: {s['bids']}")


# ---------------------------------------------------------------- запуск
async def main():
    global BOT_USERNAME
    if not ADMIN_IDS:
        raise SystemExit("Укажите хотя бы один ADMIN_IDS в .env")
    me = await bot.get_me()
    BOT_USERNAME = me.username
    try:
        member = await bot.get_chat_member(CHANNEL, me.id)
        if member.status != "administrator":
            log.warning("Бот не администратор канала %s: публикация и правки не заработают.", CHANNEL)
    except Exception as e:  # noqa: BLE001
        log.warning("Не удалось проверить права бота в канале %s: %s", CHANNEL, e)
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    asyncio.create_task(background())
    log.info("Бот @%s запущен, канал %s", BOT_USERNAME, CHANNEL)
    await dp.start_polling(bot, allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    asyncio.run(main())
