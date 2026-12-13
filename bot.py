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
GUARANTOR = os.getenv("GUARANTOR", "").strip()           # например @my_guarantor (необязательно)
CURRENCY_OPTIONS = ["₽", "TON", "⭐", "$"]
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
BTN_SEARCH = "🔍 Поиск"
BTN_PROFILE = "👤 Профиль"
MIN_DEALS = 3  # сделок продавца до показа рейтинга в посте
MENU = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text=BTN_NEW), KeyboardButton(text=BTN_MY)],
              [KeyboardButton(text=BTN_SEARCH), KeyboardButton(text=BTN_PROFILE)],
              [KeyboardButton(text=BTN_RULES)]],
    resize_keyboard=True,
)

RULES = (
    "📜 <b>Правила аукциона</b>\n\n"
    "1. Бот проводит торги и продажи по фиксированной цене, но не принимает оплату "
    "и не гарантирует сделку.\n"
    "2. Продавец обязан подтвердить владение каналом или ботом.\n"
    f"3. После торгов победитель и продавец получают контакты друг друга и в течение "
    f"{CONTACT_HOURS} часов выходят на связь.\n"
    "4. Крупные сделки советуем проводить через проверенного гаранта.\n"
    "5. Если сторона пропала, вторая отмечает это в боте, нарушителю ставится отметка.\n"
    "6. Накрутка подписчиков, фейковые ставки и запрещённый контент недопустимы.\n"
    f"7. Ставка в последние {SNIPE_MIN} мин. продлевает торги на {SNIPE_MIN} мин.\n"
    "8. После сделки, подтверждённой обеими сторонами, участники оценивают друг друга от 1 до 5. "
    "Рейтинг продавца (без имени) показывается в посте лота."
)


CATEGORIES = [
    "Новости и СМИ", "Юмор и развлечения", "Крипта и финансы", "Бизнес и маркетинг",
    "Технологии и IT", "Игры", "Кино, музыка и блогеры", "Образование", "Спорт",
    "Авто и техника", "Путешествия", "Красота, мода и здоровье", "Еда и рецепты",
    "Региональные", "Другое",
]
PAGE = 5  # результатов поиска на страницу


def tag(text: str) -> str:
    return "#" + re.sub(r"\W+", "_", text, flags=re.UNICODE).strip("_")


# ---------------------------------------------------------------- утилиты
def esc(x) -> str:
    return html.escape(str(x if x is not None else ""))


def money(n: int, cur: str = "") -> str:
    return f"{int(n):,}".replace(",", " ") + f" {cur or CURRENCY}"


def fmt_time(ts) -> str:
    if not ts:
        return "—"
    return datetime.fromtimestamp(ts, TZ).strftime("%d.%m %H:%M") + f" {TZ_LABEL}"


def lot_link(lot) -> str:
    return f"https://t.me/{lot['ref'].lstrip('@')}"


def post_link(lot) -> str:
    return f"https://t.me/{CHANNEL_NAME}/{lot['channel_msg_id']}"


def parse_int(text: str):
    if re.fullmatch(r"\s*\d+[.,]\d{1,2}\s*", text or ""):  # «1.5» — дробные числа не поддерживаются
        return None
    digits = re.sub(r"[\s_,.]", "", text or "")
    if digits.isdigit() and 0 < int(digits) < 10**10:
        return int(digits)
    return None


def parse_gift_link(text: str):
    """Ссылка на коллекционный подарок вида https://t.me/nft/PlushPepe-1234 → (ссылка, название, коллекция)."""
    m = re.match(r"^(?:https?://)?(?:www\.)?t\.me/nft/([A-Za-z0-9_]+?)(?:-(\d+))?/?$", (text or "").strip())
    if not m:
        return None
    name, num = m.group(1), m.group(2)
    topic = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", name)
    title = f"{topic} #{num}" if num else topic
    return f"https://t.me/nft/{name}" + (f"-{num}" if num else ""), title, topic


def seller_badge(uid: int) -> str:
    s = db.user_stats(uid)
    n = s["seller_deals"]
    if n < MIN_DEALS:
        return "🆕 Продавец: новичок" + (f" · сделок: {n}" if n else "")
    rate = f"⭐ {s['seller_avg']:.1f}" if s["seller_n"] else "оценок пока нет"
    return f"🏅 Продавец: {rate} · сделок: {n}"


def person_line(uid: int, role: str) -> str:
    s = db.user_stats(uid)
    avg, n, deals = s[f"{role}_avg"], s[f"{role}_n"], s[f"{role}_deals"]
    parts = [f"⭐ {avg:.1f} ({n} оц.)" if n else "оценок нет", f"сделок: {deals}"]
    if s["strikes"]:
        parts.append(f"⚠️ жалоб на неявку: {s['strikes']}")
    return " · ".join(parts)


def profile_text(uid: int) -> str:
    u, s = db.get_user(uid), db.user_stats(uid)

    def avg(a, n):
        return f"⭐ {a:.1f} (оценок: {n})" if n else "оценок пока нет"

    return "\n".join([
        f"👤 <b>{esc(username_of(uid))}</b>" + (" · 🚫 заблокирован" if u["banned"] else ""),
        f"Как продавец: {avg(s['seller_avg'], s['seller_n'])} · сделок: {s['seller_deals']}",
        f"Как покупатель: {avg(s['buyer_avg'], s['buyer_n'])} · сделок: {s['buyer_deals']}",
        f"⚠️ Жалоб на неявку: {s['strikes']}",
        f"📅 В боте с {datetime.fromtimestamp(u['created_at'], TZ).strftime('%d.%m.%Y')}"])


def kind_icon(kind: str) -> str:
    return {"channel": "📢", "bot": "🤖", "gift": "🎁"}.get(kind, "📦")


def gift_note(l) -> str:
    if l["kind"] != "gift":
        return ""
    guarantor = f"\nГарант: {GUARANTOR}" if GUARANTOR else ""
    return ("\n\n⚠️ Подарки передаются мгновенно и необратимо. Не отправляйте подарок или деньги "
            "первым без проверенного гаранта. Перед сделкой уточните в Telegram, нет ли ограничений "
            "на передачу этого подарка." + guarantor)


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
    fixed = l["mode"] == "fixed"
    kind = {"channel": "Канал", "bot": "Бот", "gift": "Подарок"}[l["kind"]]
    head = "🏷 <b>ПРОДАЖА" if fixed else "🔨 <b>ЛОТ"
    lines = [f"{head} №{l['id']} | {kind} «{esc(l['title'])}»</b>", ""]
    if l["kind"] == "gift":
        lines.append(f"📌 Коллекция: {esc(l['topic'])}")
        if l["extra"]:
            lines.append(f"✨ Детали: {esc(l['extra'])}")
    else:
        aud = "Подписчики" if l["kind"] == "channel" else "Пользователи"
        lines += [f"📌 Тематика: {esc(l['topic'])}",
                  f"👥 {aud}: {esc(l['audience'])}" + (f" | {esc(l['extra'])}" if l["extra"] else "")]
    if l["verified"]:
        lines.append("✅ Владение подтверждено")
    lines.append(seller_badge(l["seller_id"]))
    lines += [f"🔗 {esc(l['ref'])}", "", f"📝 {esc(l['description'])}", "", "━━━━━━━━━━"]
    st = l["status"]
    if st == "active" and fixed:
        lines += [f"💰 Цена: <b>{money(l['start_price'], l['currency'])}</b>",
                  f"⏰ Объявление действует до: {fmt_time(l['end_time'])}",
                  "Нажмите «Купить»: бот передаст вам контакт продавца."]
    elif st == "active":
        if l["bids_count"] == 0:
            lines.append(f"💰 Старт: <b>{money(l['start_price'], l['currency'])}</b>")
        else:
            lines.append(f"💰 Текущая ставка: <b>{money(l['current_price'], l['currency'])}</b> "
                         f"(ставок: {l['bids_count']})")
        lines += [f"📈 Шаг: {money(l['step'], l['currency'])}",
                  f"⏰ Окончание: {fmt_time(l['end_time'])}",
                  f"Ставка в последние {SNIPE_MIN} мин. продлевает торги на {SNIPE_MIN} мин."]
    elif st == "sold" and fixed:
        lines += [f"✅ <b>Продано</b> за {money(l['final_price'], l['currency'])}",
                  f"Покупатель и продавец получили контакты. На связь {CONTACT_HOURS} ч."]
    elif st == "sold":
        lines += ["✅ <b>Торги завершены</b>", f"Финальная ставка: <b>{money(l['final_price'], l['currency'])}</b> "
                  f"(ставок: {l['bids_count']})",
                  f"Победитель и продавец получили контакты. На связь {CONTACT_HOURS} ч."]
    elif st == "no_bids":
        lines.append("⏹ <b>Объявление закрыто: покупателя не нашлось</b>" if fixed
                     else "⏹ <b>Торги завершены без ставок</b>")
    elif st == "cancelled":
        lines.append("🚫 <b>Лот снят с продажи</b>")
    elif fixed:
        lines += [f"💰 Цена: {money(l['start_price'], l['currency'])}",
                  f"⏰ Объявление действует {max(1, l['duration_h'] // 24)} дн. после публикации"]
    else:
        lines += [f"💰 Старт: {money(l['start_price'], l['currency'])} | Шаг: {money(l['step'], l['currency'])}",
                  f"⏰ Торги идут {l['duration_h']} ч. после публикации"]
    lines += ["", f"{tag({'channel': 'канал', 'bot': 'бот', 'gift': 'подарок'}[l['kind']])} {tag(l['topic'])} "
                  f"{tag('продажа' if fixed else 'аукцион')}"]
    return "\n".join(lines)


def lot_kb(l) -> InlineKeyboardMarkup:
    if l["mode"] == "fixed":
        return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text=f"🛒 Купить за {money(l['start_price'], l['currency'])}", callback_data=f"buy:{l['id']}")]])
    nxt = db.next_bid_amount(l)
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=f"🔨 Ставка {money(nxt, l['currency'])}", callback_data=f"bid:{l['id']}")]])


EMPTY_KB = InlineKeyboardMarkup(inline_keyboard=[])


async def refresh_post(lot_id: int):
    lot = db.get_lot(lot_id)
    if not lot or not lot["channel_msg_id"]:
        return
    text = lot_text(lot)
    kb = lot_kb(lot) if lot["status"] == "active" else EMPTY_KB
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
    text, kb = lot_text(lot), lot_kb(lot)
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
    args = command.args or ""
    if args.startswith("buy_") and args[4:].isdigit():
        lot = db.get_lot(int(args[4:]))
        if lot and lot["status"] == "active" and lot["mode"] == "fixed":
            kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
                text="✅ Подтвердить покупку", callback_data=f"buyok:{lot['id']}")]])
            await m.answer("Проверьте лот и подтвердите покупку.", reply_markup=MENU)
            await m.answer(lot_text(lot) + "\n\nПосле подтверждения бот передаст вам контакт "
                           "продавца. Оплата и передача проходят между вами напрямую.", reply_markup=kb)
        else:
            await m.answer("Это объявление уже недоступно.", reply_markup=MENU)
        return
    if args.startswith("bid_"):
        text = "✅ Готово! Теперь вернитесь в канал и ещё раз нажмите кнопку ставки."
    else:
        text = ("👋 Это бот аукциона и продажи каналов и ботов Telegram.\n"
                f"Лоты публикуются в @{CHANNEL_NAME}.\n\n"
                "🔍 «Поиск» подберёт лоты по тематике, «➕ Создать лот» выставит ваш.")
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
        lines.append(f"{'🏷' if l['mode'] == 'fixed' else '🔨'} №{l['id']} «{esc(l['title'])}» | {STATUS_RU.get(l['status'], l['status'])} "
                     f"| {money(price, l['currency'])}{link}")
    await m.answer("\n".join(lines))


# ---------------------------------------------------------------- создание лота
class Form(StatesGroup):
    ref = State()
    title = State()
    category = State()
    audience = State()
    extra = State()
    description = State()
    currency = State()
    price = State()
    step = State()
    duration = State()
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
        await m.answer(f"У вас уже {MAX_OPEN_LOTS} активных лота(ов). Дождитесь завершения.")
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="📢 Канал", callback_data="kind:channel"),
        InlineKeyboardButton(text="🤖 Бот", callback_data="kind:bot"),
        InlineKeyboardButton(text="🎁 Подарок", callback_data="kind:gift")]])
    await m.answer("Что вы продаёте? (Отмена: /cancel)", reply_markup=kb)


@router.callback_query(F.data.startswith("kind:"))
async def pick_kind(cb: CallbackQuery, state: FSMContext):
    await state.update_data(kind=cb.data.split(":")[1])
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🔨 Аукцион", callback_data="mode:auction"),
        InlineKeyboardButton(text="🏷 Продажа по цене", callback_data="mode:fixed")]])
    await cb.message.answer(
        "Как продаём?\n🔨 Аукцион: цена растёт ставками.\n"
        "🏷 Продажа по цене: первый, кто подтвердит покупку, получает ваш контакт.", reply_markup=kb)
    await cb.answer()


@router.callback_query(F.data.startswith("mode:"))
async def pick_mode(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if "kind" not in data:
        await cb.answer("Начните заново: нажмите «Создать лот»", show_alert=True)
        return
    await state.update_data(mode=cb.data.split(":")[1])
    await state.set_state(Form.ref)
    if data["kind"] == "gift":
        await cb.message.answer("Пришлите ссылку на коллекционный подарок вида "
                                "https://t.me/nft/ИмяПодарка-123 (её можно скопировать в карточке подарка).")
    else:
        what = "канала" if data["kind"] == "channel" else "бота"
        await cb.message.answer(f"Пришлите юзернейм {what}, например @example (только публичный).")
    await cb.answer()


@router.message(Form.ref, F.text)
async def form_ref(m: Message, state: FSMContext):
    data = await state.get_data()
    if data["kind"] == "gift":
        gift = parse_gift_link(m.text)
        if not gift:
            await m.answer("Не похоже на ссылку на коллекционный подарок. Пришлите вид "
                           "https://t.me/nft/ИмяПодарка-123")
            return
        ref, title, topic = gift
        if db.ref_in_use(ref):
            await m.answer("Этот подарок уже выставлен или ждёт модерации.")
            return
        await state.update_data(ref=ref, title=title, topic=topic, audience="—")
        await state.set_state(Form.extra)
        await m.answer("Модель, фон, узор и другие детали подарка (редкость, число владельцев) "
                       "или «-», если добавить нечего:")
        return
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


def category_kb(prefix: str, counts=None) -> InlineKeyboardMarkup:
    rows, row = [], []
    for i, name in enumerate(CATEGORIES):
        n = (counts or {}).get(name)
        if counts is not None and not n:
            continue
        label = f"{name} ({n})" if counts is not None else name
        row.append(InlineKeyboardButton(text=label, callback_data=prefix(i)))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(Form.title, F.text)
async def form_title(m: Message, state: FSMContext):
    await state.update_data(title=m.text.strip()[:80])
    await state.set_state(Form.category)
    await m.answer("Выберите тематику (по ней покупатели будут искать ваш лот):",
                   reply_markup=category_kb(lambda i: f"cat:{i}"))


@router.callback_query(F.data.startswith("cat:"))
async def pick_category(cb: CallbackQuery, state: FSMContext):
    if await state.get_state() != Form.category.state:
        await cb.answer()
        return
    idx = int(cb.data.split(":")[1])
    if not 0 <= idx < len(CATEGORIES):
        await cb.answer()
        return
    await state.update_data(topic=CATEGORIES[idx])
    data = await state.get_data()
    await state.set_state(Form.audience)
    await cb.message.answer("Сколько подписчиков?" if data["kind"] == "channel"
                            else "Сколько пользователей у бота?")
    await cb.answer()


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
    await state.set_state(Form.currency)
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=c, callback_data=f"cur:{c}") for c in CURRENCY_OPTIONS]])
    await m.answer("В какой валюте указать цену?", reply_markup=kb)


@router.callback_query(F.data.startswith("cur:"))
async def pick_currency(cb: CallbackQuery, state: FSMContext):
    if await state.get_state() != Form.currency.state:
        await cb.answer()
        return
    cur = cb.data.split(":", 1)[1]
    if cur not in CURRENCY_OPTIONS:
        await cb.answer()
        return
    await state.update_data(currency=cur)
    await state.set_state(Form.price)
    data = await state.get_data()
    await cb.message.answer(f"Цена в {cur} (целое число):" if data["mode"] == "fixed"
                            else f"Стартовая цена в {cur} (целое число):")
    await cb.answer()


@router.message(Form.price, F.text)
async def form_price(m: Message, state: FSMContext):
    n = parse_int(m.text)
    if not n:
        await m.answer("Нужно целое число больше нуля.")
        return
    await state.update_data(start_price=n)
    data = await state.get_data()
    if data["mode"] == "fixed":
        await state.update_data(step=0)
        await state.set_state(Form.duration)
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=f"{d} дн", callback_data=f"dur:{d * 24}") for d in (7, 14, 30)]])
        await m.answer("Сколько дней держать объявление?", reply_markup=kb)
    else:
        await state.set_state(Form.step)
        await m.answer(f"Шаг ставки в {data.get('currency') or CURRENCY} (целое число):")


@router.message(Form.step, F.text)
async def form_step(m: Message, state: FSMContext):
    n = parse_int(m.text)
    if not n:
        await m.answer("Нужно целое число больше нуля.")
        return
    await state.update_data(step=n)
    await state.set_state(Form.duration)
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=f"{h} ч", callback_data=f"dur:{h}") for h in (6, 12, 24, 48, 72)]])
    await m.answer("Длительность торгов:", reply_markup=kb)


@router.callback_query(F.data.startswith("dur:"))
async def pick_duration(cb: CallbackQuery, state: FSMContext):
    if await state.get_state() != Form.duration.state:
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
        duration_h=d["duration_h"], photo_id=photo_id, mode=d["mode"], currency=d.get("currency", ""),
        verify_code="AUC-" + secrets.token_hex(3).upper())
    await state.clear()
    lot = db.get_lot(lot_id)
    rows = []
    if lot["kind"] == "channel":
        how = (f"Чтобы подтвердить владение, временно добавьте в описание канала код "
               f"<code>{lot['verify_code']}</code> и нажмите «Проверить владение». "
               "После проверки код можно убрать.")
        rows.append([InlineKeyboardButton(text="🔎 Проверить владение", callback_data=f"ver:{lot_id}")])
    elif lot["kind"] == "bot":
        how = (f"Для подтверждения владения добавьте в описание бота код "
               f"<code>{lot['verify_code']}</code> (BotFather → Edit Bot → Edit Description). "
               "Модератор проверит его вручную.")
    else:
        how = ("Модератор проверит, что подарок принадлежит вам (по ссылке и вашему профилю). "
               "Выставлять подарок, которого у вас нет, запрещено.")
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
    if lot["kind"] == "gift":
        mark = "проверьте вручную: ссылка на подарок и профиль продавца"
    else:
        mark = "подтверждено кодом" if lot["verified"] else f"НЕ подтверждено, код {lot['verify_code']}"
    await notify_admins(f"🆕 Новый лот на модерации. Продавец: {username_of(lot['seller_id'])} ({person_line(lot['seller_id'], 'seller')})\n"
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
        if not lot["verified"]:
            db.update_lot(lot["id"], verified=1)  # модератор проверил владение вручную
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
        cur = db.get_lot(lot_id)["currency"]
        extra = f"\nТорги продлены на {SNIPE_MIN} мин." if res["extended"] else ""
        await cb.answer(f"✅ Ставка {money(res['amount'], cur)} принята.{extra}", show_alert=True)
        await refresh_post(lot_id)
        if res["prev_bidder"]:
            lot = db.get_lot(lot_id)
            await safe_send(res["prev_bidder"],
                            f"⚠️ Вашу ставку на лот №{lot_id} перебили. "
                            f"Сейчас: {money(res['amount'], cur)}. {post_link(lot)}")


# ---------------------------------------------------------------- завершение торгов
async def announce_sold(lot):
    """Итоговый пост в канале и личные сообщения сторонам (аукцион или продажа по цене)."""
    link = post_link(lot)
    fixed = lot["mode"] == "fixed"
    if fixed:
        public = (f"✅ <b>ПРОДАЖА №{lot['id']} завершена</b>\n«{esc(lot['title'])}» продан за "
                  f"<b>{money(lot['final_price'], lot['currency'])}</b>\n"
                  f"Покупатель и продавец получили контакты. На связь {CONTACT_HOURS} ч.\n{link}")
        won = f"✅ Вы оформили покупку лота №{lot['id']} («{esc(lot['title'])}») за {money(lot['final_price'], lot['currency'])}."
        sold = (f"✅ Покупатель по лоту №{lot['id']}: {username_of(lot['winner_id'])}, "
                f"цена {money(lot['final_price'], lot['currency'])}.")
    else:
        public = (f"✅ <b>ЛОТ №{lot['id']} завершён</b>\n«{esc(lot['title'])}» продан за "
                  f"<b>{money(lot['final_price'], lot['currency'])}</b>\nСтавок: {lot['bids_count']} | "
                  f"Участников: {db.count_bidders(lot['id'])}\n"
                  f"Победитель и продавец получили контакты. На связь {CONTACT_HOURS} ч.\n{link}")
        won = (f"🏆 Вы выиграли лот №{lot['id']} («{esc(lot['title'])}») со ставкой "
               f"{money(lot['final_price'], lot['currency'])}.")
        sold = (f"✅ Торги по лоту №{lot['id']} завершены. Победитель: {username_of(lot['winner_id'])}, "
                f"ставка {money(lot['final_price'], lot['currency'])}.")
    await bot.send_message(CHANNEL, public + "\n\nХотите выставить свой лот? Бот: "
                           f"https://t.me/{BOT_USERNAME}")
    winner, seller = lot["winner_id"], lot["seller_id"]
    ok = await safe_send(
        winner, f"{won}\nКонтакт продавца: {username_of(seller)} ({person_line(seller, 'seller')})\n"
        f"На связь {CONTACT_HOURS} ч., лучше напишите первым.\n"
        "Мы не участвуем в оплате и передаче. Для крупной суммы используйте проверенного гаранта."
        + gift_note(lot))
    handover = ("Не передавайте подарок, пока не убедились в оплате, либо используйте гаранта."
                if lot["kind"] == "gift" else
                "Передавайте права на канал или бота только после получения оплаты или через гаранта.")
    await safe_send(
        seller, f"{sold}\nО покупателе: {person_line(winner, 'buyer')}\nСвяжитесь с ним в течение {CONTACT_HOURS} ч.\n{handover}" + gift_note(lot))
    if not ok:
        await notify_admins(f"⚠️ Покупатель лота №{lot['id']} ({username_of(winner)}) недоступен "
                            "для бота, свяжитесь с ним вручную.")


async def finish_lot(lot):
    lot = db.close_lot(lot["id"], int(time.time()), CONTACT_HOURS * 3600)
    if not lot:
        return
    await refresh_post(lot["id"])
    if lot["status"] == "no_bids":
        what = "Объявление" if lot["mode"] == "fixed" else "Лот"
        reason = "без покупателя" if lot["mode"] == "fixed" else "без ставок"
        await bot.send_message(CHANNEL, f"⏹ <b>{what} №{lot['id']} закрыт {reason}.</b>\n{post_link(lot)}")
        await safe_send(lot["seller_id"], f"{what} №{lot['id']} завершилось {reason}. "
                        "Можно выставить лот заново.")
        return
    await announce_sold(lot)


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
    if value == "ok":
        deal = db.get_deal(lot["id"])
        if deal and deal["seller_result"] == "ok" and deal["buyer_result"] == "ok":
            await send_rating_requests(lot)
    if value == "miss":
        strikes = db.add_strike(other)
        if BAN_STRIKES and strikes >= BAN_STRIKES:
            db.set_ban(other, True)
        await notify_admins(
            f"⚠️ Жалоба по лоту №{lot['id']}: {username_of(uid)} ({role}) сообщает, что "
            f"{username_of(other)} пропал. Отметок у него: {strikes}."
            + (" Автоматически заблокирован." if BAN_STRIKES and strikes >= BAN_STRIKES else "")
            + f"\nРучная блокировка: /ban {other}")


async def send_rating_requests(lot):
    for rater, ratee, what in ((lot["seller_id"], lot["winner_id"], "покупателя"),
                               (lot["winner_id"], lot["seller_id"], "продавца")):
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="⭐" * n if n < 3 else f"{n}⭐", callback_data=f"rate:{lot['id']}:{n}")
            for n in (1, 2, 3, 4, 5)]])
        await safe_send(rater, f"🤝 Сделка по лоту №{lot['id']} подтверждена обеими сторонами.\n"
                        f"Оцените {what} {username_of(ratee)} от 1 до 5:", kb)


async def refresh_seller_posts(seller_id: int):
    for l in db.active_lots_of(seller_id):
        await refresh_post(l["id"])


@router.callback_query(F.data.startswith("rate:"))
async def rate_cb(cb: CallbackQuery):
    try:
        _, lot_id, score = cb.data.split(":")
        lot, score = db.get_lot(int(lot_id)), int(score)
    except ValueError:
        await cb.answer()
        return
    uid = cb.from_user.id
    deal = db.get_deal(lot["id"]) if lot else None
    if (not lot or not 1 <= score <= 5 or lot["status"] != "sold"
            or uid not in (lot["seller_id"], lot["winner_id"])
            or not deal or deal["seller_result"] != "ok" or deal["buyer_result"] != "ok"):
        await cb.answer("Оценка недоступна", show_alert=True)
        return
    ratee, ratee_role = ((lot["winner_id"], "buyer") if uid == lot["seller_id"]
                         else (lot["seller_id"], "seller"))
    if not db.add_rating(lot["id"], uid, ratee, ratee_role, score, int(time.time())):
        await cb.answer("Вы уже оценили эту сделку.", show_alert=True)
        return
    await cb.message.edit_text(f"Спасибо! Ваша оценка: {score} из 5.")
    await cb.answer()
    if ratee_role == "seller":
        await refresh_seller_posts(ratee)


@router.message(F.text == BTN_PROFILE)
@router.message(Command("profile"))
async def my_profile(m: Message, state: FSMContext):
    await state.clear()
    u = m.from_user
    db.upsert_user(u.id, u.username, u.first_name, int(time.time()))
    await m.answer(profile_text(u.id) + f"\n\nРейтинг продавца виден в постах лотов после {MIN_DEALS} успешных сделок.")


@router.message(Command("user"))
async def cmd_user(m: Message, command: CommandObject):
    if not is_admin(m) or not command.args:
        return
    arg = command.args.strip()
    u = db.get_user(int(arg)) if arg.isdigit() else db.find_user(arg)
    await m.answer(profile_text(u["user_id"]) + f"\nID: <code>{u['user_id']}</code>" if u
                   else "Пользователь не найден.")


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


# ---------------------------------------------------------------- покупка по цене
@router.callback_query(F.data.startswith("buy:"))
async def buy_click(cb: CallbackQuery):
    lot_id = int(cb.data.split(":")[1])
    if not cb.from_user.username:
        await cb.answer("Задайте юзернейм в настройках Telegram, иначе продавец не сможет с вами "
                        "связаться.", show_alert=True)
        return
    await cb.answer(url=f"https://t.me/{BOT_USERNAME}?start=buy_{lot_id}")


@router.callback_query(F.data.startswith("buyok:"))
async def buy_confirm(cb: CallbackQuery):
    lot_id = int(cb.data.split(":")[1])
    u = cb.from_user
    db.upsert_user(u.id, u.username, u.first_name, int(time.time()))
    if not u.username:
        await cb.answer("Задайте юзернейм в настройках Telegram.", show_alert=True)
        return
    if db.get_user(u.id)["banned"]:
        await cb.answer("Вам недоступны покупки.", show_alert=True)
        return
    res = db.buy_now(lot_id, u.id, int(time.time()), CONTACT_HOURS * 3600)
    if res["status"] == "closed":
        await cb.answer("Объявление уже недоступно: возможно, лот купил кто-то другой.", show_alert=True)
    elif res["status"] == "own":
        await cb.answer("Нельзя купить свой лот.", show_alert=True)
    else:
        await cb.answer("✅ Покупка оформлена", show_alert=True)
        await cb.message.edit_text("✅ Покупка оформлена. Контакт продавца пришлём отдельным сообщением.")
        await refresh_post(lot_id)
        await announce_sold(db.get_lot(lot_id))


# ---------------------------------------------------------------- поиск по тематикам
def category_menu():
    counts = db.topic_counts()
    total = sum(counts.values())
    if total == 0:
        return "Пока нет активных лотов. Загляните позже или подпишитесь на канал.", None
    kb = category_kb(lambda i: f"s:{i}:a:a:0", counts)
    gifts = db.search_lots(kind="gift", limit=1)[1]
    top = [[InlineKeyboardButton(text=f"📚 Все лоты ({total})", callback_data="s:a:a:a:0")]]
    if gifts:
        top.append([InlineKeyboardButton(text=f"🎁 Подарки ({gifts})", callback_data="s:a:g:a:0")])
    top.append([InlineKeyboardButton(text="🔎 По названию", callback_data="sq")])
    kb.inline_keyboard[0:0] = top
    return "🔍 <b>Поиск лотов</b>\nВыберите тематику:", kb


@router.message(F.text == BTN_SEARCH)
async def search_start(m: Message, state: FSMContext):
    await state.clear()
    text, kb = category_menu()
    await m.answer(text, reply_markup=kb)


def lot_line(l) -> str:
    price = l["current_price"] if l["bids_count"] else l["start_price"]
    who = f"🎁 {esc(l['topic'])}" if l["kind"] == "gift" else f"👥 {esc(l['audience'])}"
    return (f"{'🏷' if l['mode'] == 'fixed' else '🔨'}{kind_icon(l['kind'])} "
            f"<b>«{esc(l['title'])}»</b>"
            + ("" if l["kind"] == "gift" else f" · {esc(l['topic'])}") + "\n"
            f"   {who} · {money(price, l['currency'])} · до {fmt_time(l['end_time'])}\n"
            f"   <a href=\"{post_link(l)}\">Открыть лот №{l['id']}</a>")


def search_view(ci: str, kind: str, mode: str, page: int):
    topic = None if ci == "a" else CATEGORIES[int(ci)]
    rows, total = db.search_lots(topic, {"a": None, "c": "channel", "b": "bot", "g": "gift"}[kind],
                                 {"a": None, "u": "auction", "f": "fixed"}[mode],
                                 PAGE, max(page, 0) * PAGE)
    pages = max(1, (total + PAGE - 1) // PAGE)
    if page >= pages:
        return search_view(ci, kind, mode, pages - 1)
    lines = [f"🔍 <b>Поиск:</b> {esc(topic or 'все тематики')}", f"Найдено: {total}", ""]
    for l in rows:
        lines.append(lot_line(l))
    if not rows:
        lines.append("По этим фильтрам ничего нет. Попробуйте изменить фильтры.")

    def row(options, current, build):
        return [InlineKeyboardButton(text=("✔ " if code == current else "") + label,
                                     callback_data=build(code)) for code, label in options]

    kb = [
        row([("a", "Все"), ("c", "📢 Каналы")], kind, lambda c: f"s:{ci}:{c}:{mode}:0"),
        row([("b", "🤖 Боты"), ("g", "🎁 Подарки")], kind, lambda c: f"s:{ci}:{c}:{mode}:0"),
        row([("a", "Все"), ("u", "🔨 Аукционы"), ("f", "🏷 Продажа")], mode,
            lambda c: f"s:{ci}:{kind}:{c}:0"),
    ]
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton(text="◀", callback_data=f"s:{ci}:{kind}:{mode}:{page - 1}"))
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="noop"))
        if page < pages - 1:
            nav.append(InlineKeyboardButton(text="▶", callback_data=f"s:{ci}:{kind}:{mode}:{page + 1}"))
        kb.append(nav)
    kb.append([InlineKeyboardButton(text="↩ Тематики", callback_data="scat")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb)


async def edit_or_ignore(cb: CallbackQuery, text, kb):
    try:
        await cb.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest as e:
        if "not modified" not in str(e).lower():
            log.warning("Поиск: не удалось обновить сообщение: %s", e)


@router.callback_query(F.data.startswith("s:"))
async def search_cb(cb: CallbackQuery):
    try:
        _, ci, kind, mode, page = cb.data.split(":")
        ok = (ci == "a" or (ci.isdigit() and int(ci) < len(CATEGORIES))) \
            and kind in "acbg" and mode in "auf" and page.isdigit()
    except ValueError:
        ok = False
    if not ok:
        await cb.answer()
        return
    text, kb = search_view(ci, kind, mode, int(page))
    await edit_or_ignore(cb, text, kb)
    await cb.answer()


class SearchState(StatesGroup):
    query = State()


@router.callback_query(F.data == "sq")
async def search_ask(cb: CallbackQuery, state: FSMContext):
    await state.set_state(SearchState.query)
    await cb.message.answer("Введите название канала, бота или подарка (например, Plush Pepe). "
                            "Отмена: /cancel")
    await cb.answer()


@router.message(SearchState.query, F.text)
async def search_query(m: Message, state: FSMContext):
    q = m.text.strip()[:60]
    await state.clear()
    rows, total = db.search_lots(q=q, limit=10)
    if not rows:
        await m.answer(f"По запросу «{esc(q)}» активных лотов нет.")
        return
    more = f"\nПоказаны первые {len(rows)} из {total}. Уточните запрос." if total > len(rows) else ""
    await m.answer(f"🔎 <b>Результаты:</b> «{esc(q)}»\nНайдено: {total}{more}\n\n"
                   + "\n".join(lot_line(l) for l in rows))


@router.callback_query(F.data == "scat")
async def search_back(cb: CallbackQuery):
    text, kb = category_menu()
    await edit_or_ignore(cb, text, kb)
    await cb.answer()


@router.callback_query(F.data == "noop")
async def noop(cb: CallbackQuery):
    await cb.answer()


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
        f"№{l['id']} {esc(l['title'])} | {money(l['current_price'], l['currency'])} | до {fmt_time(l['end_time'])}"
        for l in lots) or "Активных лотов нет.")


@router.message(Command("stats"))
async def cmd_stats(m: Message):
    if not is_admin(m):
        return
    s = db.stats()
    now = int(time.time())
    try:
        subs = await bot.get_chat_member_count(CHANNEL)
    except Exception:  # noqa: BLE001
        subs = "—"
    await m.answer(
        f"👥 Подписчиков канала: {subs}\n"
        f"🤖 Пользователей бота: {s['users']}\n"
        f"🆕 Новых за 24 часа: {db.users_since(now - 86400)}\n"
        f"🆕 Новых за 7 дней: {db.users_since(now - 7 * 86400)}\n\n"
        f"🔨 Активных лотов: {s['active']}\n"
        f"⏳ На модерации: {s['pending']}\n"
        f"✅ Продано: {s['sold']}\n"
        f"⏹ Без ставок/покупателя: {s['no_bids']}\n"
        f"📈 Всего ставок: {s['bids']}")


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
