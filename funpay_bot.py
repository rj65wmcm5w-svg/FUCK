"""
Телеграм-бот для FunPay — открытый многопользовательский (для всех).
Каждый друг входит в СВОЙ аккаунт FunPay, видит только свои заказы и чаты.
Пользоваться может любой: каждый входит в свой аккаунт FunPay. OWNER_ID не обязателен.

Переменные Railway: BOT_TOKEN (обязательно), OWNER_ID (желательно), DATA_DIR (если подключён Volume, напр. /data)
"""
import asyncio
import json
import logging
import os
import tempfile
import threading

import requests
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandObject, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import Message
from bs4 import BeautifulSoup
from FunPayAPI import Account, Runner
from FunPayAPI.updater.events import NewMessageEvent, NewOrderEvent

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
DATA_DIR = os.getenv("DATA_DIR", ".")
DATA_FILE = os.path.join(DATA_DIR, "data.json")
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"

OWNER_CALL = ("/owner", "/овнер", "/овер")
GREETING = ("Здравствуйте! Это бот для выдачи товара. "
            "Если хотите позвать владельца, напишите /owner.")
CONFIRM_TEXT = ("Пожалуйста, после проверки подтвердите выполнение заказа и оставьте отзыв: "
                "https://funpay.com/orders/{oid}/")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("funpay_bot")

if not BOT_TOKEN:
    raise SystemExit("Нет BOT_TOKEN (добавь в Railway -> Variables)")

# ---------- хранилище ----------
dlock = threading.Lock()
DATA = {"owner": 0, "allowed": [], "users": {}}
if os.path.exists(DATA_FILE):
    try:
        DATA.update(json.load(open(DATA_FILE, encoding="utf-8")))
    except Exception:
        pass
OWNER_ID = int(os.getenv("OWNER_ID") or DATA.get("owner") or 0)


def save_data():
    with dlock:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(DATA_FILE, "w", encoding="utf-8") as f:
            json.dump(DATA, f, ensure_ascii=False, indent=1)


def udata(uid: int) -> dict:
    return DATA["users"].setdefault(str(uid), {"key": "", "goods": []})


# ---------- контекст ----------
bot = Bot(BOT_TOKEN)
dp = Dispatcher()
loop: asyncio.AbstractEventLoop | None = None


class Ctx:
    def __init__(self, uid: int):
        self.uid = uid
        self.acc: Account | None = None
        self.key = ""
        self.listener = False


ctxs: dict[int, Ctx] = {}
login_tmp: dict[int, dict] = {}
pending_target: dict[int, tuple[int, str]] = {}
notif_map: dict[tuple[int, int], int] = {}


def is_owner(m: Message) -> bool:
    return bool(m.from_user) and m.from_user.id == OWNER_ID


def allowed(m: Message) -> bool:
    return bool(m.from_user)          # бот открыт для всех


def ctx_of(m: Message):
    return ctxs.get(m.from_user.id)


NEED_LOGIN = "Сначала войди в FunPay: /login"


def tg_text(uid: int, text: str):
    asyncio.run_coroutine_threadsafe(bot.send_message(uid, text), loop)


# ---------- доступ ----------
@dp.message(Command("start"))
async def cmd_start(m: Message):
    await m.answer(
        "Привет! Я бот для FunPay: ответы покупателям, заказы, автовыдача.\n\n"
        "1) /login — войти в СВОЙ аккаунт FunPay\n"
        "2) /orders /purchases /balance /send /cash\n"
        "3) Автовыдача: /goods /addgood /addstock /delgood\n"
        "4) /logout — удалить все твои данные из бота\n\n"
        "🔒 Пароль не сохраняется. Хранится только ключ сессии (golden_key), "
        "и ты в любой момент можешь удалить его командой /logout.")


@dp.message(Command("logout"))
async def cmd_logout(m: Message):
    uid = m.from_user.id
    ctxs.pop(uid, None)
    DATA["users"].pop(str(uid), None)
    pending_target.pop(uid, None)
    save_data()
    await m.answer("🗑 Все твои данные удалены, фоновый приём сообщений остановлен.")


@dp.message(Command("allow"), is_owner)
async def cmd_allow(m: Message, command: CommandObject):
    arg = (command.args or "").strip()
    if not arg.isdigit():
        return await m.answer("Использование: /allow ID")
    if arg not in DATA["allowed"]:
        DATA["allowed"].append(arg)
        save_data()
    await m.answer(f"✅ Доступ выдан: {arg}")
    try:
        await bot.send_message(int(arg), "✅ Доступ открыт! Напиши /login")
    except Exception:
        pass


@dp.message(Command("deny"), is_owner)
async def cmd_deny(m: Message, command: CommandObject):
    arg = (command.args or "").strip()
    if arg in DATA["allowed"]:
        DATA["allowed"].remove(arg)
    DATA["users"].pop(arg, None)
    ctxs.pop(int(arg), None) if arg.isdigit() else None
    save_data()
    await m.answer(f"🚫 Доступ закрыт и данные удалены: {arg}\n(фоновый поток остановится после перезапуска)")


@dp.message(Command("users"), is_owner)
async def cmd_users(m: Message):
    lines = [f"{uid} {'🟢' if int(uid) in ctxs else '⚪'}" for uid in DATA["allowed"]]
    await m.answer("Пользователи:\n" + ("\n".join(lines) or "пусто"))


# ---------- вход ----------
class Auth(StatesGroup):
    login = State()
    password = State()
    card = State()


MAX_USERS = int(os.getenv("MAX_USERS") or 30)


def activate(uid: int, golden_key: str):
    if uid not in ctxs and len(ctxs) >= MAX_USERS:
        raise RuntimeError("Бот переполнен, попробуй позже")
    ctx = ctxs.get(uid) or Ctx(uid)
    ctx.key = golden_key
    ctx.acc = Account(golden_key, user_agent=USER_AGENT)
    ctx.acc.get()
    ctxs[uid] = ctx
    udata(uid)["key"] = golden_key
    save_data()
    if not ctx.listener:
        ctx.listener = True
        threading.Thread(target=funpay_listener, args=(ctx,), daemon=True).start()


def fp_login(login: str, password: str):
    s = requests.Session()
    s.headers["User-Agent"] = USER_AGENT
    r = s.get("https://funpay.com/", timeout=20)
    body = BeautifulSoup(r.text, "html.parser").find("body")
    csrf = json.loads(body["data-app-data"])["csrf-token"]
    r = s.post("https://funpay.com/account/login",
               data={"csrf_token": csrf, "login": login, "password": password,
                     "golden_key": "", "g-recaptcha-response": ""},
               headers={"X-Requested-With": "XMLHttpRequest"}, timeout=20)
    if s.cookies.get("golden_key"):
        return "ok", s.cookies.get("golden_key")
    text = r.text.lower()
    if "карт" in text:
        return "card", s
    if "captcha" in text or "капч" in text:
        return "error", "FunPay просит капчу. Войди в браузере и пришли /key"
    return "error", "Не удалось войти (неверный логин/пароль?)"


def fp_card(session: requests.Session, digits: str):
    # Нужен запрос шага с 4 цифрами карты (DevTools -> Network)
    raise NotImplementedError("Шаг с 4 цифрами карты не настроен (нужен запрос из DevTools)")


@dp.message(Command("login"), allowed)
async def cmd_login(m: Message, state: FSMContext):
    await state.set_state(Auth.login)
    await m.answer("🔐 Вход в твой аккаунт FunPay.\nВведи логин:")


@dp.message(StateFilter(Auth.login), allowed)
async def auth_login(m: Message, state: FSMContext):
    login_tmp[m.from_user.id] = {"login": m.text.strip()}
    await state.set_state(Auth.password)
    await m.answer("Теперь пароль (сообщение я сразу удалю, сам пароль не сохраняется):")


@dp.message(StateFilter(Auth.password), allowed)
async def auth_password(m: Message, state: FSMContext):
    password = m.text
    await m.delete()
    uid = m.from_user.id
    data = login_tmp.get(uid, {})
    try:
        kind, val = await asyncio.to_thread(fp_login, data.get("login", ""), password)
    except Exception as e:
        await state.clear()
        return await m.answer(f"❌ Ошибка входа: {e}")
    if kind == "ok":
        await asyncio.to_thread(activate, uid, val)
        login_tmp.pop(uid, None)
        await state.clear()
        await m.answer(f"✅ Вошёл как {ctxs[uid].acc.username}")
    elif kind == "card":
        data["session"] = val
        await state.set_state(Auth.card)
        await m.answer("FunPay просит последние 4 цифры карты. Пришли их:")
    else:
        await state.clear()
        await m.answer(f"❌ {val}")


@dp.message(StateFilter(Auth.card), allowed)
async def auth_card(m: Message, state: FSMContext):
    digits = (m.text or "").strip()
    await m.delete()
    if not (digits.isdigit() and len(digits) == 4):
        return await m.answer("Нужны ровно 4 цифры. Ещё раз:")
    uid = m.from_user.id
    data = login_tmp.get(uid, {})
    try:
        await asyncio.to_thread(fp_card, data["session"], digits)
        key = data["session"].cookies.get("golden_key")
        if not key:
            raise RuntimeError("golden_key не получен")
        await asyncio.to_thread(activate, uid, key)
        await m.answer(f"✅ Вошёл как {ctxs[uid].acc.username}")
    except NotImplementedError as e:
        await m.answer(f"⚠️ {e}")
    except Exception as e:
        await m.answer(f"❌ {e}")
    login_tmp.pop(uid, None)
    await state.clear()


@dp.message(Command("key"), allowed)
async def cmd_key(m: Message, command: CommandObject):
    key = (command.args or "").strip()
    await m.delete()
    if not key:
        return await m.answer("Использование: /key golden_key")
    try:
        await asyncio.to_thread(activate, m.from_user.id, key)
        await m.answer(f"✅ Вошёл как {ctxs[m.from_user.id].acc.username}")
    except Exception as e:
        await m.answer(f"❌ Неверный ключ: {e}")


# ---------- автовыдача ----------
def find_good(uid: int, description: str):
    d = (description or "").lower()
    for g in udata(uid)["goods"]:
        if g["match"].lower() in d:
            return g
    return None


@dp.message(Command("goods"), allowed)
async def cmd_goods(m: Message):
    goods = udata(m.from_user.id)["goods"]
    if not goods:
        return await m.answer("Автовыдача не настроена.\n/addgood слово | текст выдачи\n"
                              "/addstock слово | товар (по одному за раз)")
    lines = []
    for g in goods:
        extra = f", на складе: {len(g['stock'])}" if g.get("use_stock") else ""
        lines.append(f"• {g['match']}: {(g.get('text') or '')[:40]}{extra}")
    await m.answer("📦 Автовыдача:\n" + "\n".join(lines))


@dp.message(Command("addgood"), allowed)
async def cmd_addgood(m: Message, command: CommandObject):
    if "|" not in (command.args or ""):
        return await m.answer("Использование: /addgood слово из названия | текст выдачи")
    match, text = [x.strip() for x in command.args.split("|", 1)]
    goods = udata(m.from_user.id)["goods"]
    for g in goods:
        if g["match"].lower() == match.lower():
            g["text"] = text
            break
    else:
        goods.append({"match": match, "text": text, "use_stock": False, "stock": []})
    save_data()
    await m.answer(f"✅ Лоты со словом «{match}» теперь выдаются автоматически.")


@dp.message(Command("addstock"), allowed)
async def cmd_addstock(m: Message, command: CommandObject):
    if "|" not in (command.args or ""):
        return await m.answer("Использование: /addstock слово | товар\n(можно несколько строк товара)")
    match, items = [x.strip() for x in command.args.split("|", 1)]
    goods = udata(m.from_user.id)["goods"]
    good = next((g for g in goods if g["match"].lower() == match.lower()), None)
    if good is None:
        good = {"match": match, "text": "", "use_stock": True, "stock": []}
        goods.append(good)
    good["use_stock"] = True
    new = [l.strip() for l in items.splitlines() if l.strip()]
    good["stock"].extend(new)
    save_data()
    await m.answer(f"✅ Добавлено: {len(new)}. Всего на складе «{match}»: {len(good['stock'])}")
    await m.delete()


@dp.message(Command("delgood"), allowed)
async def cmd_delgood(m: Message, command: CommandObject):
    match = (command.args or "").strip().lower()
    goods = udata(m.from_user.id)["goods"]
    goods[:] = [g for g in goods if g["match"].lower() != match]
    save_data()
    await m.answer("🗑 Удалено.")


# ---------- события FunPay ----------
def handle_new_order(ctx: Ctx, order):
    acc, uid = ctx.acc, ctx.uid
    oid = str(order.id).lstrip("#")
    buyer = order.buyer_username
    chat_id = acc.get_chat_by_name(buyer, True).id
    good = find_good(uid, order.description)
    acc.send_message(chat_id, GREETING)

    if good:
        parts = []
        if good.get("text"):
            parts.append(good["text"])
        if good.get("use_stock"):
            if not good["stock"]:
                acc.send_message(chat_id, "Товар временно закончился, владелец скоро свяжется с вами.")
                return tg_text(uid, f"⚠️ Заказ #{oid} ({buyer}): склад пуст, выдай вручную!")
            parts.append(good["stock"].pop(0))
            save_data()
        acc.send_message(chat_id, "Ваш товар:\n" + "\n".join(parts))
        acc.send_message(chat_id, CONFIRM_TEXT.format(oid=oid))
        tg_text(uid, f"✅ Заказ #{oid} ({buyer}): {order.description}\nТовар выдан автоматически.")
    else:
        acc.send_message(chat_id, "Владелец скоро выдаст ваш товар вручную.")
        tg_text(uid, f"🛍 Новый заказ #{oid} ({buyer}): {order.description}\nВыдай вручную.")


def funpay_listener(ctx: Ctx):
    runner = Runner(ctx.acc)
    for event in runner.listen(requests_delay=4):
        if ctxs.get(ctx.uid) is not ctx:      # пользователь удалён
            return
        try:
            if isinstance(event, NewOrderEvent):
                handle_new_order(ctx, event.order)
                continue
            if not isinstance(event, NewMessageEvent):
                continue
            msg = event.message
            if msg.author_id == ctx.acc.id:
                continue
            if (msg.text or "").strip().lower() in OWNER_CALL:
                ctx.acc.send_message(msg.chat_id, "Позвал владельца, он скоро ответит.")
                text = f"🔔 {msg.chat_name or msg.author} зовёт тебя!"
            else:
                text = f"💬 {msg.chat_name or msg.author}:\n{msg.text or ''}"
            asyncio.run_coroutine_threadsafe(notify(ctx.uid, text, msg.chat_id, msg.image_link), loop)
        except Exception as e:
            tg_text(ctx.uid, f"❌ Ошибка обработки события: {e}")


async def notify(uid: int, text: str, chat_id: int, image_link: str | None):
    if image_link:
        sent = await bot.send_photo(uid, image_link, caption=text[:1000])
    else:
        sent = await bot.send_message(uid, text)
    notif_map[(uid, sent.message_id)] = chat_id


# ---------- отправка на FunPay ----------
@dp.message(Command("send"), allowed)
async def cmd_send(m: Message, command: CommandObject):
    ctx = ctx_of(m)
    if not ctx:
        return await m.answer(NEED_LOGIN)
    nick = (command.args or "").strip()
    if not nick:
        return await m.answer("Использование: /send ник\nПотом пришли текст или фото.")
    try:
        chat = await asyncio.to_thread(ctx.acc.get_chat_by_name, nick, True)
    except Exception as e:
        return await m.answer(f"Не нашёл чат с «{nick}»: {e}")
    if not chat:
        return await m.answer(f"Чат с «{nick}» не найден.")
    pending_target[m.from_user.id] = (chat.id, nick)
    await m.answer(f"Ок, пиши текст или кидай фото — отправлю «{nick}».")


@dp.message(F.reply_to_message, allowed)
async def reply_to_notification(m: Message):
    ctx = ctx_of(m)
    chat_id = notif_map.get((m.from_user.id, m.reply_to_message.message_id))
    if ctx is None or chat_id is None:
        return
    await deliver(m, ctx, chat_id, "чат")


@dp.message(F.photo | F.text, allowed)
async def plain_message(m: Message):
    if m.text and m.text.startswith("/"):
        return
    ctx = ctx_of(m)
    target = pending_target.get(m.from_user.id)
    if not ctx or not target:
        return
    await deliver(m, ctx, target[0], target[1])


async def deliver(m: Message, ctx: Ctx, chat_id: int, name: str):
    try:
        if m.photo:
            f = await bot.get_file(m.photo[-1].file_id)
            path = os.path.join(tempfile.gettempdir(), f"{f.file_unique_id}.jpg")
            await bot.download_file(f.file_path, path)
            await asyncio.to_thread(ctx.acc.send_image, chat_id, path)
            if m.caption:
                await asyncio.to_thread(ctx.acc.send_message, chat_id, m.caption)
        else:
            await asyncio.to_thread(ctx.acc.send_message, chat_id, m.text)
        await m.answer(f"✅ Отправлено ({name})")
    except Exception as e:
        await m.answer(f"❌ Ошибка: {e}")


# ---------- заказы / баланс ----------
def parse_orders(url: str, key: str, limit: int = 15):
    r = requests.get(url, cookies={"golden_key": key}, headers={"User-Agent": USER_AGENT}, timeout=20)
    soup = BeautifulSoup(r.text, "html.parser")
    rows = []
    for a in soup.select("a.tc-item")[:limit]:
        g = lambda sel: (a.select_one(sel).get_text(" ", strip=True) if a.select_one(sel) else "")
        rows.append({
            "id": g(".tc-order"), "date": g(".tc-date-time"),
            "desc": g(".order-desc div") or g(".order-desc"),
            "who": g(".media-user-name"), "status": g(".tc-status"),
            "price": g(".tc-seller-sum") or g(".tc-price"),
        })
    return rows


def format_orders(rows):
    done = [r for r in rows if "закрыт" in r["status"].lower() or "заверш" in r["status"].lower()]
    active = [r for r in rows if r not in done]

    def block(title, items):
        if not items:
            return f"{title}: пусто"
        lines = [f"{r['id']} · {r['status']} · {r['price']}\n   {r['desc'][:60]} — {r['who']} ({r['date']})"
                 for r in items]
        return f"{title}:\n" + "\n".join(lines)

    return block("🟡 Незавершённые", active) + "\n\n" + block("✅ Завершённые", done)


@dp.message(Command("orders"), allowed)
async def cmd_orders(m: Message):
    ctx = ctx_of(m)
    if not ctx:
        return await m.answer(NEED_LOGIN)
    rows = await asyncio.to_thread(parse_orders, "https://funpay.com/orders/trade", ctx.key)
    await m.answer("📦 Мои продажи\n\n" + format_orders(rows))


@dp.message(Command("purchases"), allowed)
async def cmd_purchases(m: Message):
    ctx = ctx_of(m)
    if not ctx:
        return await m.answer(NEED_LOGIN)
    rows = await asyncio.to_thread(parse_orders, "https://funpay.com/orders/", ctx.key)
    await m.answer("🛒 Мои покупки\n\n" + format_orders(rows))


@dp.message(Command("balance"), allowed)
async def cmd_balance(m: Message):
    ctx = ctx_of(m)
    if not ctx:
        return await m.answer(NEED_LOGIN)
    await asyncio.to_thread(ctx.acc.get)
    a = ctx.acc
    await m.answer(f"💰 Баланс: {a.total_balance} {getattr(a, 'currency', '')}\n"
                   f"Активных продаж: {a.active_sales} | покупок: {a.active_purchases}")


def funpay_withdraw(ctx: Ctx) -> str:
    # Нужен запрос вывода из DevTools (funpay.com/account/balance -> Вывести)
    raise NotImplementedError("Вывод не настроен (нужен запрос из DevTools)")


@dp.message(Command("cash"), allowed)
async def cmd_cash(m: Message):
    ctx = ctx_of(m)
    if not ctx:
        return await m.answer(NEED_LOGIN)
    try:
        result = await asyncio.to_thread(funpay_withdraw, ctx)
        await m.answer(f"💸 {result}")
    except NotImplementedError as e:
        await m.answer(f"⚠️ {e}")
    except Exception as e:
        await m.answer(f"❌ Не удалось вывести: {e}")


async def main():
    global loop
    loop = asyncio.get_running_loop()
    me = await bot.get_me()                      # если токен неверный — ошибка будет видна в логах
    log.info("Бот запущен: @%s, OWNER_ID=%s", me.username, OWNER_ID)
    await bot.delete_webhook(drop_pending_updates=False)
    for uid, u in list(DATA["users"].items()):
        if u.get("key"):
            try:
                await asyncio.to_thread(activate, int(uid), u["key"])
            except Exception as e:
                log.warning("Не удалось войти для %s: %s", uid, e)
    if OWNER_ID:
        try:
            await bot.send_message(OWNER_ID, "✅ Бот запущен и работает. Напиши /start")
        except Exception as e:
            log.warning("Не смог написать владельцу: %s", e)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
