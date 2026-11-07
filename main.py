"""
Птичка между колоннами — Telegram бот + мини-апп + админ-панель.
aiogram 3 + FastAPI + SQLite. Всё в одном файле.

Запуск:  python main.py
Переменные окружения (или поменяй константы ниже):
  BOT_TOKEN   — токен от @BotFather
  ADMIN_IDS   — id админов через запятую, например 123456,789012
  WEBAPP_URL  — публичный https-адрес твоего хостинга (BotHost даёт домен)
  PORT        — порт (по умолчанию 3000)

Правило выплаты: выплата = ставка × колонны × pillar_pct / 100.
При pillar_pct = 10: ставка 10 и 10 колонн -> 10 ⭐, 20 колонн -> 20 ⭐.
Значение меняется в админке (⚙️ Настройки).
"""
import asyncio
import hashlib
import hmac
import json
import logging
import os
import sys
import time
from contextlib import asynccontextmanager
from html import escape
from urllib.parse import parse_qsl

import aiosqlite
import uvicorn
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
    WebAppInfo,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

# ============================ НАСТРОЙКИ ============================
BOT_TOKEN = os.getenv("BOT_TOKEN", "PASTE_TOKEN_HERE")
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x}
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://your-domain.example")
PORT = int(os.getenv("PORT", "3000"))
DB_PATH = os.getenv("DB_PATH", "birdgame.db")

# ---- сложность: чем больше колонн, тем быстрее и уже проход ----
SPEED_BASE = 170    # px/сек в начале
SPEED_STEP = 3      # +px/сек за каждую пройденную колонну
SPEED_MAX = 290     # потолок скорости (достигается на 40-й колонне)
GAP_BASE = 150      # просвет между колоннами в начале (px)
GAP_STEP = 1        # на сколько px сужается просвет с каждой колонной
GAP_MIN = 110       # минимальный просвет
SPACING = 255       # расстояние между колоннами (px)
FIRST_DIST = 444    # путь до первой колонны (px)

# защита от накрутки: считаем минимально возможное время прохождения N колонн
# по тем же формулам, что и в игре (с запасом 10% на лаги)
def speed_at(score: int) -> float:
    return min(SPEED_MAX, SPEED_BASE + SPEED_STEP * score)


def min_time(n: int) -> float:
    if n <= 0:
        return 0.0
    t = FIRST_DIST / speed_at(0)
    for k in range(2, n + 1):
        t += SPACING / speed_at(k - 1)
    return t * 0.9


def max_pillars_by_time(elapsed: float, cap: int) -> int:
    n = 0
    while n < cap and min_time(n + 1) <= elapsed:
        n += 1
    return n

# настройки по умолчанию (потом меняются в админке)
DEFAULTS = {
    "min_bet": "10",
    "max_bet": "1000",
    "pillar_pct": "10",      # % от ставки за каждую колонну
    "min_withdraw": "50",
    "max_pillars": "200",
    "maintenance": "0",      # 1 = технические работы
}
SETTING_NAMES = {
    "min_bet": "Мин. ставка (⭐)",
    "max_bet": "Макс. ставка (⭐)",
    "pillar_pct": "% от ставки за колонну",
    "min_withdraw": "Мин. вывод (⭐)",
    "max_pillars": "Макс. колонн за игру",
    "maintenance": "Тех. работы (1/0)",
}

if ":" not in BOT_TOKEN:
    sys.exit("Укажи BOT_TOKEN (переменная окружения или константа в начале файла)")

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("birdgame")

bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=MemoryStorage())
router = Router()
admin = Router()
admin.message.filter(F.from_user.id.in_(ADMIN_IDS))
admin.callback_query.filter(F.from_user.id.in_(ADMIN_IDS))
dp.include_router(admin)
dp.include_router(router)

db: aiosqlite.Connection = None  # type: ignore
SETTINGS: dict = {}


def sf(key: str) -> float:
    return float(SETTINGS[key])


def fmt(x) -> str:
    s = f"{float(x):.2f}".rstrip("0").rstrip(".")
    return s or "0"


# ============================ БАЗА ============================
async def init_db():
    global db
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row
    await db.executescript(
        """
        CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY, username TEXT, name TEXT,
            balance REAL DEFAULT 0, games INTEGER DEFAULT 0, best INTEGER DEFAULT 0,
            total_bet REAL DEFAULT 0, total_won REAL DEFAULT 0,
            banned INTEGER DEFAULT 0, created REAL);
        CREATE TABLE IF NOT EXISTS games(
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, bet REAL,
            pillars INTEGER DEFAULT 0, payout REAL DEFAULT 0, status TEXT,
            started REAL, finished REAL);
        CREATE TABLE IF NOT EXISTS withdrawals(
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, amount REAL,
            status TEXT DEFAULT 'pending', created REAL);
        CREATE TABLE IF NOT EXISTS payments(
            charge_id TEXT PRIMARY KEY, user_id INTEGER, amount INTEGER, created REAL);
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
        """
    )
    for k, v in DEFAULTS.items():
        await db.execute("INSERT OR IGNORE INTO settings VALUES(?,?)", (k, v))
    await db.commit()
    rows = await db.execute_fetchall("SELECT key, value FROM settings")
    SETTINGS.update({r["key"]: r["value"] for r in rows})


async def one(sql, args=()):
    cur = await db.execute(sql, args)
    return await cur.fetchone()


async def notify(uid: int, text: str):
    try:
        await bot.send_message(uid, text)
    except Exception:
        pass


# ============================ АВТОРИЗАЦИЯ МИНИ-АППА ============================
def verify_init(init_data: str) -> dict:
    try:
        data = dict(parse_qsl(init_data, keep_blank_values=True))
        got = data.pop("hash")
        check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, got):
            raise ValueError("hash")
        if time.time() - int(data.get("auth_date", 0)) > 86400:
            raise ValueError("expired")
        return json.loads(data["user"])
    except Exception:
        raise HTTPException(401, "Открой игру через бота")


async def auth(init_data: str):
    u = verify_init(init_data)
    await db.execute(
        "INSERT INTO users(id, username, name, created) VALUES(?,?,?,?) "
        "ON CONFLICT(id) DO UPDATE SET username=excluded.username, name=excluded.name",
        (u["id"], u.get("username"), u.get("first_name", ""), time.time()),
    )
    await db.commit()
    row = await one("SELECT * FROM users WHERE id=?", (u["id"],))
    if row["banned"]:
        raise HTTPException(403, "Ты заблокирован")
    return row


# ============================ API ============================
@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    try:
        await bot.delete_webhook()  # если раньше стоял вебхук, polling иначе не заработает
    except Exception as e:
        log.error("Не удалось связаться с Telegram (проверь BOT_TOKEN): %s", e)
    task = asyncio.create_task(dp.start_polling(bot, handle_signals=False))
    log.info("Бот запущен")
    yield
    task.cancel()
    await bot.session.close()
    await db.close()


app = FastAPI(lifespan=lifespan)


class StartReq(BaseModel):
    bet: float


class FinishReq(BaseModel):
    game_id: int
    pillars: int


class AmountReq(BaseModel):
    amount: int


@app.get("/", response_class=HTMLResponse)
async def index():
    cfg = {"speedBase": SPEED_BASE, "speedStep": SPEED_STEP, "speedMax": SPEED_MAX,
           "gapBase": GAP_BASE, "gapStep": GAP_STEP, "gapMin": GAP_MIN, "spacing": SPACING}
    return HTMLResponse(INDEX_HTML.replace("__CFG__", json.dumps(cfg)))


@app.get("/health")
async def health():
    return {"ok": True}


@app.get("/api/me")
async def api_me(x_init_data: str = Header("")):
    u = await auth(x_init_data)
    top = await db.execute_fetchall(
        "SELECT name, username, best FROM users WHERE best>0 ORDER BY best DESC LIMIT 10"
    )
    return {
        "balance": u["balance"],
        "best": u["best"],
        "settings": {k: float(SETTINGS[k]) for k in
                     ("min_bet", "max_bet", "pillar_pct", "min_withdraw")},
        "maintenance": SETTINGS["maintenance"] == "1",
        "top": [{"name": r["name"] or r["username"] or "Игрок", "best": r["best"]} for r in top],
    }


@app.post("/api/start")
async def api_start(r: StartReq, x_init_data: str = Header("")):
    u = await auth(x_init_data)
    if SETTINGS["maintenance"] == "1":
        raise HTTPException(503, "Технические работы, зайди позже")
    bet = round(r.bet, 2)
    if bet < sf("min_bet") or bet > sf("max_bet"):
        raise HTTPException(400, f"Ставка от {fmt(sf('min_bet'))} до {fmt(sf('max_bet'))} ⭐")
    # незавершённая игра = проигрыш (ставка уже списана)
    await db.execute(
        "UPDATE games SET status='lost', finished=? WHERE user_id=? AND status='active'",
        (time.time(), u["id"]),
    )
    cur = await db.execute(
        "UPDATE users SET balance=ROUND(balance-?,2), total_bet=ROUND(total_bet+?,2) "
        "WHERE id=? AND balance>=?",
        (bet, bet, u["id"], bet),
    )
    if cur.rowcount == 0:
        await db.commit()
        raise HTTPException(400, "Недостаточно звёзд")
    cur = await db.execute(
        "INSERT INTO games(user_id, bet, status, started) VALUES(?,?,'active',?)",
        (u["id"], bet, time.time()),
    )
    await db.commit()
    row = await one("SELECT balance FROM users WHERE id=?", (u["id"],))
    return {"game_id": cur.lastrowid, "balance": row["balance"]}


@app.post("/api/finish")
async def api_finish(r: FinishReq, x_init_data: str = Header("")):
    u = await auth(x_init_data)
    g = await one(
        "SELECT * FROM games WHERE id=? AND user_id=? AND status='active'",
        (r.game_id, u["id"]),
    )
    if not g:
        raise HTTPException(400, "Игра не найдена")
    elapsed = time.time() - g["started"]
    n = max(0, r.pillars)
    n = min(n, max_pillars_by_time(elapsed, int(sf("max_pillars"))))
    payout = round(g["bet"] * n * sf("pillar_pct") / 100, 2)
    cur = await db.execute(
        "UPDATE games SET status='done', pillars=?, payout=?, finished=? "
        "WHERE id=? AND status='active'",
        (n, payout, time.time(), g["id"]),
    )
    if cur.rowcount:
        await db.execute(
            "UPDATE users SET balance=ROUND(balance+?,2), games=games+1, "
            "total_won=ROUND(total_won+?,2), best=MAX(best,?) WHERE id=?",
            (payout, payout, n, u["id"]),
        )
    await db.commit()
    row = await one("SELECT balance FROM users WHERE id=?", (u["id"],))
    return {"pillars": n, "payout": payout, "bet": g["bet"], "balance": row["balance"]}


@app.post("/api/invoice")
async def api_invoice(r: AmountReq, x_init_data: str = Header("")):
    u = await auth(x_init_data)
    if not 1 <= r.amount <= 10000:
        raise HTTPException(400, "Сумма от 1 до 10000 ⭐")
    link = await bot.create_invoice_link(
        title="Пополнение баланса",
        description=f"Пополнение на {r.amount} ⭐",
        payload=f"topup:{u['id']}",
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label="Пополнение", amount=r.amount)],
    )
    return {"link": link}


@app.post("/api/withdraw")
async def api_withdraw(r: AmountReq, x_init_data: str = Header("")):
    u = await auth(x_init_data)
    if r.amount < sf("min_withdraw"):
        raise HTTPException(400, f"Минимальный вывод {fmt(sf('min_withdraw'))} ⭐")
    cur = await db.execute(
        "UPDATE users SET balance=ROUND(balance-?,2) WHERE id=? AND balance>=?",
        (r.amount, u["id"], r.amount),
    )
    if cur.rowcount == 0:
        await db.commit()
        raise HTTPException(400, "Недостаточно звёзд")
    cur = await db.execute(
        "INSERT INTO withdrawals(user_id, amount, created) VALUES(?,?,?)",
        (u["id"], r.amount, time.time()),
    )
    await db.commit()
    wid = cur.lastrowid
    who = f"@{u['username']}" if u["username"] else escape(u["name"] or "")
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Выплачено", callback_data=f"wd:ok:{wid}"),
        InlineKeyboardButton(text="❌ Отклонить", callback_data=f"wd:no:{wid}"),
    ]])
    for a in ADMIN_IDS:
        try:
            await bot.send_message(
                a, f"💸 Заявка на вывод #{wid}\nИгрок: {who} (<code>{u['id']}</code>)\n"
                   f"Сумма: <b>{r.amount} ⭐</b>", reply_markup=kb)
        except Exception:
            pass
    return {"ok": True}


# ============================ БОТ: ПОЛЬЗОВАТЕЛЬ ============================
@router.message(CommandStart())
async def cmd_start(m: Message):
    await db.execute(
        "INSERT OR IGNORE INTO users(id, username, name, created) VALUES(?,?,?,?)",
        (m.from_user.id, m.from_user.username, m.from_user.first_name, time.time()),
    )
    await db.commit()
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🐦 Играть", web_app=WebAppInfo(url=WEBAPP_URL))
    ]])
    pct = fmt(sf("pillar_pct"))
    await m.answer(
        "🐦 <b>Птичка между колоннами</b>\n\n"
        f"Сделай ставку и лети между колоннами. Каждая пройденная колонна даёт "
        f"<b>{pct}%</b> от ставки.\n"
        f"Пример: ставка 10 ⭐ и 10 колонн → 10 ⭐, 20 колонн → 20 ⭐.\n\n"
        f"Мин. ставка: {fmt(sf('min_bet'))} ⭐ · вывод от {fmt(sf('min_withdraw'))} ⭐",
        reply_markup=kb,
    )


@router.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery):
    await q.answer(ok=True)


@router.message(F.successful_payment)
async def paid(m: Message):
    p = m.successful_payment
    try:
        await db.execute(
            "INSERT INTO payments VALUES(?,?,?,?)",
            (p.telegram_payment_charge_id, m.from_user.id, p.total_amount, time.time()),
        )
    except aiosqlite.IntegrityError:
        return
    await db.execute(
        "INSERT OR IGNORE INTO users(id, username, name, created) VALUES(?,?,?,?)",
        (m.from_user.id, m.from_user.username, m.from_user.first_name, time.time()),
    )
    await db.execute(
        "UPDATE users SET balance=ROUND(balance+?,2) WHERE id=?",
        (p.total_amount, m.from_user.id),
    )
    await db.commit()
    await m.answer(f"✅ Баланс пополнен на {p.total_amount} ⭐")


# ============================ БОТ: АДМИНКА ============================
class AdminS(StatesGroup):
    give = State()
    ban = State()
    cast = State()
    find = State()
    setting = State()


def admin_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="📊 Статистика", callback_data="a:stats")
    b.button(text="📤 Заявки на вывод", callback_data="a:wd")
    b.button(text="💰 Выдать/списать", callback_data="a:give")
    b.button(text="🔎 Игрок", callback_data="a:find")
    b.button(text="🚫 Бан/разбан", callback_data="a:ban")
    b.button(text="📣 Рассылка", callback_data="a:cast")
    b.button(text="⚙️ Настройки", callback_data="a:set")
    b.adjust(2)
    return b.as_markup()


def back_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="⬅️ В админку", callback_data="a:menu")
    ]])


@admin.message(Command("admin"))
async def cmd_admin(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("🛠 <b>Админ-панель</b>", reply_markup=admin_kb())


@admin.message(Command("give"))
async def cmd_give(m: Message):
    """/give <id> <сумма>  (минус — списать)"""
    try:
        _, uid, amt = m.text.split()
        await change_balance(m, int(uid), float(amt.replace(",", ".")))
    except ValueError:
        await m.answer("Формат: /give ID сумма")


@admin.callback_query(F.data == "a:menu")
async def a_menu(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.message.edit_text("🛠 <b>Админ-панель</b>", reply_markup=admin_kb())
    await c.answer()


@admin.callback_query(F.data == "a:stats")
async def a_stats(c: CallbackQuery):
    users = (await one("SELECT COUNT(*) n, COALESCE(SUM(balance),0) b FROM users"))
    today = await one("SELECT COUNT(*) n FROM users WHERE created>?", (time.time() - 86400,))
    gm = await one("SELECT COUNT(*) n, COALESCE(SUM(bet),0) bet, COALESCE(SUM(payout),0) pay "
                   "FROM games WHERE status IN ('done','lost')")
    pay = await one("SELECT COALESCE(SUM(amount),0) s FROM payments")
    wd = await one("SELECT COUNT(*) n, COALESCE(SUM(amount),0) s FROM withdrawals WHERE status='pending'")
    paid_out = await one("SELECT COALESCE(SUM(amount),0) s FROM withdrawals WHERE status='paid'")
    text = (
        "📊 <b>Статистика</b>\n\n"
        f"👥 Игроков: {users['n']} (+{today['n']} за 24ч)\n"
        f"💼 На балансах игроков: {fmt(users['b'])} ⭐\n"
        f"💳 Всего пополнено: {fmt(pay['s'])} ⭐\n"
        f"📤 Выплачено: {fmt(paid_out['s'])} ⭐\n"
        f"⏳ Ожидает вывода: {wd['n']} шт. на {fmt(wd['s'])} ⭐\n\n"
        f"🎮 Игр: {gm['n']}\n"
        f"🎯 Поставлено: {fmt(gm['bet'])} ⭐\n"
        f"🏆 Выиграно игроками: {fmt(gm['pay'])} ⭐\n"
        f"📈 Результат казино: {fmt(gm['bet'] - gm['pay'])} ⭐"
    )
    await c.message.edit_text(text, reply_markup=back_kb())
    await c.answer()


# ---- выдача / списание баланса
async def change_balance(m: Message, uid: int, amount: float):
    u = await one("SELECT id FROM users WHERE id=?", (uid,))
    if not u:
        await m.answer("Игрок не найден (он должен хоть раз запустить бота)")
        return
    amount = round(amount, 2)
    await db.execute("UPDATE users SET balance=ROUND(balance+?,2) WHERE id=?", (amount, uid))
    await db.commit()
    row = await one("SELECT balance FROM users WHERE id=?", (uid,))
    await m.answer(f"✅ Баланс {uid}: {'+' if amount >= 0 else ''}{fmt(amount)} ⭐ → теперь {fmt(row['balance'])} ⭐",
                   reply_markup=back_kb())
    if amount > 0:
        await notify(uid, f"🎁 Тебе начислено {fmt(amount)} ⭐")


@admin.callback_query(F.data == "a:give")
async def a_give(c: CallbackQuery, state: FSMContext):
    await state.set_state(AdminS.give)
    await c.message.edit_text("Отправь: <code>ID сумма</code>\nМинус — списать, например <code>123456 -20</code>",
                              reply_markup=back_kb())
    await c.answer()


@admin.message(AdminS.give, F.text)
async def s_give(m: Message, state: FSMContext):
    try:
        uid, amt = m.text.split()
        await change_balance(m, int(uid), float(amt.replace(",", ".")))
        await state.clear()
    except ValueError:
        await m.answer("Не понял. Формат: ID сумма", reply_markup=back_kb())


# ---- информация об игроке
async def user_card(uid: int) -> str:
    u = await one("SELECT * FROM users WHERE id=?", (uid,))
    if not u:
        return "Игрок не найден"
    return (
        f"👤 <b>{escape(u['name'] or '—')}</b> @{u['username'] or '—'}\n"
        f"ID: <code>{u['id']}</code>\n"
        f"Баланс: {fmt(u['balance'])} ⭐\n"
        f"Игр: {u['games']} · рекорд: {u['best']} колонн\n"
        f"Поставил: {fmt(u['total_bet'])} ⭐ · выиграл: {fmt(u['total_won'])} ⭐\n"
        f"Бан: {'да' if u['banned'] else 'нет'}"
    )


@admin.callback_query(F.data == "a:find")
async def a_find(c: CallbackQuery, state: FSMContext):
    await state.set_state(AdminS.find)
    await c.message.edit_text("Отправь ID игрока или @username", reply_markup=back_kb())
    await c.answer()


@admin.message(AdminS.find, F.text)
async def s_find(m: Message, state: FSMContext):
    t = m.text.strip().lstrip("@")
    row = await one("SELECT id FROM users WHERE id=? OR username=?",
                    (int(t) if t.isdigit() else -1, t))
    await m.answer(await user_card(row["id"]) if row else "Игрок не найден", reply_markup=back_kb())
    await state.clear()


# ---- бан
@admin.callback_query(F.data == "a:ban")
async def a_ban(c: CallbackQuery, state: FSMContext):
    await state.set_state(AdminS.ban)
    await c.message.edit_text("Отправь ID игрока — переключу бан/разбан", reply_markup=back_kb())
    await c.answer()


@admin.message(AdminS.ban, F.text)
async def s_ban(m: Message, state: FSMContext):
    if not m.text.strip().isdigit():
        await m.answer("Нужен числовой ID", reply_markup=back_kb())
        return
    uid = int(m.text.strip())
    u = await one("SELECT banned FROM users WHERE id=?", (uid,))
    if not u:
        await m.answer("Игрок не найден", reply_markup=back_kb())
    else:
        nb = 0 if u["banned"] else 1
        await db.execute("UPDATE users SET banned=? WHERE id=?", (nb, uid))
        await db.commit()
        await m.answer(f"{'🚫 Забанен' if nb else '✅ Разбанен'}: {uid}", reply_markup=back_kb())
    await state.clear()


# ---- рассылка
@admin.callback_query(F.data == "a:cast")
async def a_cast(c: CallbackQuery, state: FSMContext):
    await state.set_state(AdminS.cast)
    await c.message.edit_text("Отправь текст рассылки (можно с HTML-разметкой)", reply_markup=back_kb())
    await c.answer()


@admin.message(AdminS.cast, F.text)
async def s_cast(m: Message, state: FSMContext):
    await state.clear()
    rows = await db.execute_fetchall("SELECT id FROM users WHERE banned=0")
    await m.answer(f"Начинаю рассылку на {len(rows)} чел...")
    ok = fail = 0
    for r in rows:
        try:
            await bot.send_message(r["id"], m.html_text)
            ok += 1
        except Exception:
            fail += 1
        await asyncio.sleep(0.05)
    await m.answer(f"📣 Готово: доставлено {ok}, не доставлено {fail}", reply_markup=back_kb())


# ---- настройки
def settings_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for k, name in SETTING_NAMES.items():
        b.button(text=f"{name}: {SETTINGS[k]}", callback_data=f"set:{k}")
    b.button(text="⬅️ В админку", callback_data="a:menu")
    b.adjust(1)
    return b.as_markup()


@admin.callback_query(F.data == "a:set")
async def a_set(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.message.edit_text("⚙️ <b>Настройки</b>\nНажми на параметр, чтобы изменить", reply_markup=settings_kb())
    await c.answer()


@admin.callback_query(F.data.startswith("set:"))
async def a_set_one(c: CallbackQuery, state: FSMContext):
    key = c.data.split(":")[1]
    await state.set_state(AdminS.setting)
    await state.update_data(key=key)
    await c.message.edit_text(f"{SETTING_NAMES[key]}\nСейчас: <b>{SETTINGS[key]}</b>\n\nОтправь новое число:",
                              reply_markup=back_kb())
    await c.answer()


@admin.message(AdminS.setting, F.text)
async def s_setting(m: Message, state: FSMContext):
    key = (await state.get_data())["key"]
    try:
        val = float(m.text.replace(",", "."))
        if val < 0:
            raise ValueError
    except ValueError:
        await m.answer("Нужно положительное число", reply_markup=back_kb())
        return
    SETTINGS[key] = fmt(val)
    await db.execute("UPDATE settings SET value=? WHERE key=?", (SETTINGS[key], key))
    await db.commit()
    await state.clear()
    await m.answer(f"✅ {SETTING_NAMES[key]} = {SETTINGS[key]}", reply_markup=settings_kb())


# ---- заявки на вывод
@admin.callback_query(F.data == "a:wd")
async def a_wd(c: CallbackQuery):
    rows = await db.execute_fetchall(
        "SELECT w.id, w.user_id, w.amount, u.username FROM withdrawals w "
        "LEFT JOIN users u ON u.id=w.user_id WHERE w.status='pending' ORDER BY w.id LIMIT 10")
    if not rows:
        await c.message.edit_text("Заявок нет 👌", reply_markup=back_kb())
        await c.answer()
        return
    await c.message.edit_text(f"📤 Ожидают: {len(rows)} (показаны первые 10). Заявки отправлены ниже.",
                              reply_markup=back_kb())
    for r in rows:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✅ Выплачено", callback_data=f"wd:ok:{r['id']}"),
            InlineKeyboardButton(text="❌ Отклонить", callback_data=f"wd:no:{r['id']}"),
        ]])
        await c.message.answer(
            f"#{r['id']} · @{r['username'] or '—'} (<code>{r['user_id']}</code>) · <b>{fmt(r['amount'])} ⭐</b>",
            reply_markup=kb)
    await c.answer()


@admin.callback_query(F.data.startswith("wd:"))
async def wd_action(c: CallbackQuery):
    _, act, wid = c.data.split(":")
    w = await one("SELECT * FROM withdrawals WHERE id=?", (int(wid),))
    if not w or w["status"] != "pending":
        await c.answer("Заявка уже обработана", show_alert=True)
        return
    if act == "ok":
        await db.execute("UPDATE withdrawals SET status='paid' WHERE id=?", (w["id"],))
        await db.commit()
        await notify(w["user_id"], f"✅ Вывод {fmt(w['amount'])} ⭐ выполнен")
        mark = "✅ выплачено"
    else:
        await db.execute("UPDATE withdrawals SET status='rejected' WHERE id=?", (w["id"],))
        await db.execute("UPDATE users SET balance=ROUND(balance+?,2) WHERE id=?", (w["amount"], w["user_id"]))
        await db.commit()
        await notify(w["user_id"], f"❌ Вывод {fmt(w['amount'])} ⭐ отклонён, звёзды вернулись на баланс")
        mark = "❌ отклонено, баланс возвращён"
    await c.message.edit_text(f"{c.message.html_text}\n\n<b>{mark}</b>")
    await c.answer()


# ============================ МИНИ-АПП (HTML) ============================
INDEX_HTML = r"""<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
<title>Птичка между колоннами</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
body{margin:0;background:#0f172a;color:#fff;font-family:-apple-system,Segoe UI,Roboto,sans-serif;user-select:none;-webkit-user-select:none}
#app{max-width:420px;margin:0 auto;padding:12px}
.top{display:flex;justify-content:space-between;align-items:center;margin-bottom:12px}
.bal{font-size:22px;font-weight:700}
.row{display:flex;gap:8px;flex-wrap:wrap}
.btn{border:0;border-radius:12px;padding:11px 14px;font-size:15px;font-weight:600;color:#fff;background:#3b82f6;cursor:pointer}
.btn.green{background:#22c55e}.btn.gray{background:#334155}.btn.big{width:100%;padding:16px;font-size:18px;margin-top:8px}
.btn.chip{padding:8px 12px;background:#334155}
.card{background:#1e293b;border-radius:16px;padding:14px;margin-bottom:12px}
.card h3{margin:0 0 8px;font-size:16px}
.muted{color:#94a3b8;font-size:13px;line-height:1.4}
input{width:100%;padding:12px;border-radius:12px;border:2px solid #334155;background:#0f172a;color:#fff;font-size:18px;margin:8px 0;outline:none}
.hidden{display:none!important}
canvas{width:100%;border-radius:16px;display:block;touch-action:none;background:#7dd3fc}
.lb div{display:flex;justify-content:space-between;padding:5px 0;border-bottom:1px solid #334155;font-size:15px}
.lb div:last-child{border:0}
.modal{position:fixed;inset:0;background:rgba(0,0,0,.65);display:flex;align-items:center;justify-content:center;padding:16px;z-index:10}
.mbox{background:#1e293b;border-radius:18px;padding:18px;width:100%;max-width:360px}
.mbox h3{margin:0 0 4px}
#result{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;background:rgba(15,23,42,.8);border-radius:16px;padding:16px}
#result .box{background:#1e293b;border-radius:18px;padding:18px;width:100%;text-align:center}
.big{font-size:34px;font-weight:800}
.win{color:#4ade80}.lose{color:#f87171}
</style></head><body><div id="app">

<div class="top">
  <div><div class="muted">Баланс</div><div class="bal">⭐ <span id="bal">0</span></div></div>
  <div class="row"><button class="btn green" id="btnTop">+ Пополнить</button><button class="btn gray" id="btnWd">Вывод</button></div>
</div>

<div id="menu">
  <div class="card">
    <h3>🐦 Ставка</h3>
    <input id="bet" type="number" inputmode="decimal" value="10">
    <div class="row" id="chips"></div>
    <div class="muted" style="margin-top:10px" id="calc"></div>
    <button class="btn green big" id="play">Играть</button>
  </div>
  <div class="card"><h3>📜 Правила</h3>
    <div class="muted" id="rules"></div></div>
  <div class="card"><h3>🏆 Топ игроков</h3><div class="lb" id="top"></div>
    <div class="muted" style="margin-top:6px">Твой рекорд: <b id="best">0</b> колонн</div></div>
</div>

<div id="game" class="hidden" style="position:relative">
  <canvas id="cv" width="360" height="560"></canvas>
  <div id="result" class="hidden"><div class="box">
    <div class="muted">Ты прошёл колонн</div>
    <div class="big" id="rp">0</div>
    <div style="margin:8px 0">Ставка: <b id="rb">0</b> ⭐ → выплата: <b id="rw">0</b> ⭐</div>
    <div class="big" id="rn"></div>
    <button class="btn green big" id="again">Играть ещё</button>
    <button class="btn gray big" id="tomenu">В меню</button>
  </div></div>
</div>
</div>

<div id="modal" class="modal hidden"><div class="mbox">
  <h3 id="mt"></h3><input id="mi" type="number" inputmode="numeric">
  <div class="row" id="mchips"></div>
  <button class="btn green big" id="mok">Подтвердить</button>
  <button class="btn gray big" id="mcancel">Отмена</button>
</div></div>

<script>
const tg=window.Telegram.WebApp;tg.ready();tg.expand();
if(tg.disableVerticalSwipes)tg.disableVerticalSwipes();
const $=id=>document.getElementById(id);
const show=id=>$(id).classList.remove('hidden'),hide=id=>$(id).classList.add('hidden');
const f2=x=>(Math.round(x*100)/100).toString();
let S={min_bet:10,max_bet:1000,pillar_pct:10,min_withdraw:50},balance=0,lastBet=10;

async function api(path,body){
  const r=await fetch('/api/'+path,{method:body?'POST':'GET',
    headers:{'Content-Type':'application/json','X-Init-Data':tg.initData},
    body:body?JSON.stringify(body):undefined});
  const j=await r.json().catch(()=>({}));
  if(!r.ok)throw new Error(typeof j.detail==='string'?j.detail:'Ошибка');
  return j;
}
function setBal(b){balance=b;$('bal').textContent=f2(b)}
function calc(){
  const b=parseFloat($('bet').value)||0,p=S.pillar_pct;
  const be=Math.ceil(100/p);
  $('calc').innerHTML='Каждая колонна = <b>+'+f2(b*p/100)+' ⭐</b> ('+p+'% от ставки). Окупаемость с <b>'+be+'</b> колонн.<br>10 колонн → '+f2(b*p/10)+' ⭐, 20 колонн → '+f2(b*p/5)+' ⭐';
}
async function refresh(){
  try{
    const j=await api('me');S=j.settings;setBal(j.balance);
    $('best').textContent=j.best;
    $('rules').innerHTML='Ставка от '+S.min_bet+' до '+S.max_bet+' ⭐. Нажимай на экран, чтобы птичка взлетала. За каждую пройденную колонну — '+S.pillar_pct+'% от ставки. Врезался — игра окончена, выплата за пройденные колонны. Вывод от '+S.min_withdraw+' ⭐.'+(j.maintenance?'<br><b>⚠️ Технические работы</b>':'');
    $('top').innerHTML=j.top.length?j.top.map((t,i)=>'<div><span>'+(i+1)+'. '+t.name.replace(/</g,'&lt;')+'</span><b>'+t.best+'</b></div>').join(''):'<div class="muted">Пока пусто</div>';
    calc();
  }catch(e){tg.showAlert(e.message)}
}
$('chips').innerHTML=[10,25,50,100,250].map(v=>'<button class="btn chip" data-v="'+v+'">'+v+'</button>').join('');
$('chips').onclick=e=>{const v=e.target.dataset.v;if(v){$('bet').value=v;calc()}};
$('bet').oninput=calc;

// ---------- пополнение / вывод
let mMode='';
function openModal(mode){
  mMode=mode;
  $('mt').textContent=mode==='topup'?'Пополнить баланс (⭐)':'Вывод (мин. '+S.min_withdraw+' ⭐)';
  $('mi').value=mode==='topup'?50:Math.max(S.min_withdraw,0);
  $('mchips').innerHTML=(mode==='topup'?[25,50,100,500]:[]).map(v=>'<button class="btn chip" data-v="'+v+'">'+v+'</button>').join('');
  show('modal');
}
$('mchips').onclick=e=>{if(e.target.dataset.v)$('mi').value=e.target.dataset.v};
$('btnTop').onclick=()=>openModal('topup');
$('btnWd').onclick=()=>openModal('wd');
$('mcancel').onclick=()=>hide('modal');
$('mok').onclick=async()=>{
  const a=parseInt($('mi').value);if(!a||a<1)return;hide('modal');
  try{
    if(mMode==='topup'){
      const j=await api('invoice',{amount:a});
      tg.openInvoice(j.link,s=>{if(s==='paid'){setTimeout(refresh,1500);setTimeout(refresh,4000)}});
    }else{
      await api('withdraw',{amount:a});tg.showAlert('Заявка на вывод отправлена админу');refresh();
    }
  }catch(e){tg.showAlert(e.message)}
};

// ---------- игра
const cv=$('cv'),ctx=cv.getContext('2d');
const CFG=__CFG__;
const W=360,H=560,GROUND=60,BX=90,R=14,PW=60,SPACING=CFG.spacing,GRAV=1500,FLAP=-430,DT=1/120;
let st=null,raf=0,last=0,acc=0;
// сложность растёт: скорость выше, просвет уже (те же формулы на сервере)
const speedAt=s=>Math.min(CFG.speedMax,CFG.speedBase+CFG.speedStep*s);
const gapFor=k=>Math.max(CFG.gapMin,CFG.gapBase-CFG.gapStep*(k-1));
function mkPipe(x,k){const gap=gapFor(k);return{x:x,gap:gap,top:80+Math.random()*(H-GROUND-gap-160),passed:false}}
function startGame(id,bet){
  lastBet=bet;
  st={id:id,bet:bet,y:H/2-40,vy:0,t:0,pipes:[0,1,2,3].map(i=>mkPipe(W+100+i*SPACING,i+1)),nextIdx:5,score:0,started:false,over:false};
  hide('menu');hide('result');show('game');
  last=0;acc=0;cancelAnimationFrame(raf);raf=requestAnimationFrame(loop);
}
function flap(){if(!st||st.over)return;st.started=true;st.vy=FLAP}
cv.addEventListener('pointerdown',e=>{e.preventDefault();flap()});
document.addEventListener('keydown',e=>{if(e.code==='Space'){e.preventDefault();flap()}});

function step(dt){
  st.t+=dt;
  if(!st.started){st.y=H/2-40+Math.sin(st.t*5)*8;return}
  st.vy+=GRAV*dt;st.y+=st.vy*dt;
  const sp=speedAt(st.score);
  for(const p of st.pipes)p.x-=sp*dt;
  if(st.pipes[0].x<-PW){st.pipes.shift();st.pipes.push(mkPipe(st.pipes[st.pipes.length-1].x+SPACING,st.nextIdx++))}
  for(const p of st.pipes){
    if(!p.passed&&p.x+PW<BX-R){p.passed=true;st.score++}
    if(BX+R>p.x&&BX-R<p.x+PW&&(st.y-R<p.top||st.y+R>p.top+p.gap))st.over=true;
  }
  if(st.y<R){st.y=R;st.vy=0}
  if(st.y+R>H-GROUND)st.over=true;
}
function loop(ts){
  if(!st)return;
  if(!last)last=ts;
  acc+=Math.min(0.1,(ts-last)/1000);last=ts;
  while(acc>=DT&&!st.over){step(DT);acc-=DT}
  draw();
  if(st.over){endGame();return}
  raf=requestAnimationFrame(loop);
}
function draw(){
  const g=ctx.createLinearGradient(0,0,0,H);g.addColorStop(0,'#38bdf8');g.addColorStop(1,'#bae6fd');
  ctx.fillStyle=g;ctx.fillRect(0,0,W,H);
  for(const p of st.pipes){
    ctx.fillStyle='#22c55e';
    ctx.fillRect(p.x,0,PW,p.top);ctx.fillRect(p.x,p.top+p.gap,PW,H);
    ctx.fillStyle='#16a34a';
    ctx.fillRect(p.x-4,p.top-22,PW+8,22);ctx.fillRect(p.x-4,p.top+p.gap,PW+8,22);
  }
  ctx.fillStyle='#a16207';ctx.fillRect(0,H-GROUND,W,GROUND);
  ctx.fillStyle='#65a30d';ctx.fillRect(0,H-GROUND,W,10);
  ctx.save();ctx.translate(BX,st.y);ctx.rotate(Math.max(-0.5,Math.min(1.2,st.vy/700)));
  ctx.fillStyle='#facc15';ctx.beginPath();ctx.arc(0,0,R,0,7);ctx.fill();
  ctx.fillStyle='#fb923c';ctx.beginPath();ctx.moveTo(R-2,-2);ctx.lineTo(R+9,2);ctx.lineTo(R-2,6);ctx.fill();
  ctx.fillStyle='#fff';ctx.beginPath();ctx.arc(5,-5,5,0,7);ctx.fill();
  ctx.fillStyle='#000';ctx.beginPath();ctx.arc(7,-5,2.2,0,7);ctx.fill();
  ctx.restore();
  ctx.textAlign='center';ctx.fillStyle='#fff';ctx.strokeStyle='rgba(0,0,0,.5)';ctx.lineWidth=5;
  ctx.font='bold 54px sans-serif';ctx.strokeText(st.score,W/2,70);ctx.fillText(st.score,W/2,70);
  ctx.font='bold 20px sans-serif';
  const w=f2(st.bet*st.score*S.pillar_pct/100)+' ⭐';
  ctx.strokeText(w,W/2,100);ctx.fillText(w,W/2,100);
  ctx.font='bold 15px sans-serif';
  const sx='Скорость ×'+(speedAt(st.score)/CFG.speedBase).toFixed(1);
  ctx.strokeText(sx,W/2,124);ctx.fillText(sx,W/2,124);ctx.font='bold 20px sans-serif';
  if(!st.started){ctx.font='bold 22px sans-serif';ctx.strokeText('Нажми, чтобы лететь',W/2,H/2+60);ctx.fillText('Нажми, чтобы лететь',W/2,H/2+60)}
}
async function endGame(){
  const s=st;
  try{
    const j=await api('finish',{game_id:s.id,pillars:s.score});
    setBal(j.balance);
    $('rp').textContent=j.pillars;$('rb').textContent=f2(j.bet);$('rw').textContent=f2(j.payout);
    const net=Math.round((j.payout-j.bet)*100)/100;
    $('rn').textContent=(net>=0?'+':'')+f2(net)+' ⭐';
    $('rn').className='big '+(net>=0?'win':'lose');
  }catch(e){tg.showAlert(e.message)}
  show('result');
}
$('again').onclick=async()=>{
  try{const j=await api('start',{bet:lastBet});setBal(j.balance);startGame(j.game_id,lastBet)}
  catch(e){tg.showAlert(e.message)}
};
$('tomenu').onclick=()=>{st=null;hide('game');show('menu');refresh()};
$('play').onclick=async()=>{
  const b=parseFloat($('bet').value);
  if(!b)return;
  try{const j=await api('start',{bet:b});setBal(j.balance);startGame(j.game_id,b)}
  catch(e){tg.showAlert(e.message)}
};
refresh();
</script></body></html>
"""

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=PORT, log_level="info")
