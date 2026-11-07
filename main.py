"""
Птичка + Кейсы — Telegram бот + мини-апп + админ-панель.
aiogram 3 + FastAPI + SQLite. Всё в одном файле.

Запуск:  python main.py
Переменные окружения (или поменяй константы ниже):
  BOT_TOKEN   — токен от @BotFather
  ADMIN_IDS   — id админов через запятую, например 123456,789012
  WEBAPP_URL  — публичный https-адрес (BotHost даёт домен, галочка «Использовать домен»)
  PORT        — порт (по умолчанию 3000)

Что внутри:
  * Птичка между колоннами: выплата = ставка × колонны × pillar_pct / 100
  * Кейсы (платные и бесплатный ежедневный), призы падают в инвентарь,
    их можно продать за ⭐ или запросить выдачу подарком у админа
  * Реферальная программа: пригласившему ref_pct % от чистого проигрыша приглашённого
  * Админка /admin: статистика, кейсы и шансы, шансы игроков, выдача баланса,
    бан, рассылка, заявки на вывод и на выдачу подарков, настройки
"""
import asyncio
import hashlib
import hmac
import json
import logging
import os
import random
import sys
import time
from collections import defaultdict
from contextlib import asynccontextmanager
from html import escape
from urllib.parse import parse_qsl

import aiosqlite
import uvicorn
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject, CommandStart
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

# ---- сложность птички: чем больше колонн, тем быстрее и уже проход ----
SPEED_BASE = 170    # px/сек в начале
SPEED_STEP = 3      # +px/сек за каждую пройденную колонну
SPEED_MAX = 290     # потолок скорости
GAP_BASE = 150      # просвет между колоннами в начале (px)
GAP_STEP = 1        # на сколько px сужается просвет с каждой колонной
GAP_MIN = 110       # минимальный просвет
SPACING = 255       # расстояние между колоннами (px)
FIRST_DIST = 444    # путь до первой колонны (px)

# настройки по умолчанию (потом меняются в админке)
DEFAULTS = {
    "min_bet": "10",
    "max_bet": "1000",
    "pillar_pct": "10",      # % от ставки за каждую колонну
    "min_withdraw": "50",
    "max_pillars": "200",
    "ref_pct": "10",         # % от прибыли бота с приглашённого, который получает пригласивший
    "gift_min": "25",        # с какой стоимости приз можно запросить подарком (а не продать)
    "maintenance": "0",      # 1 = технические работы
}
SETTING_NAMES = {
    "min_bet": "Мин. ставка (⭐)",
    "max_bet": "Макс. ставка (⭐)",
    "pillar_pct": "% от ставки за колонну",
    "min_withdraw": "Мин. вывод (⭐)",
    "max_pillars": "Макс. колонн за игру",
    "ref_pct": "Реферальный % ",
    "gift_min": "Мин. стоимость для выдачи подарком (⭐)",
    "maintenance": "Тех. работы (1/0)",
}

# стартовые кейсы: (эмодзи, название, цена, кулдаун_часов, [(эмодзи, название, стоимость, шанс%)])
SEED_CASES = [
    ("🎁", "Ежедневный", 0, 24, [
        ("🪙", "Монетка", 0.1, 99.99),
        ("⭐", "Звёздочка", 0.5, 0),
        ("🍬", "Леденец", 1, 0),
        ("🧸", "Мишка", 5, 0),
        ("🌹", "Роза", 25, 0),
        ("🏆", "Кубок", 100, 0),
        ("💎", "NFT-подарок", 500, 0.01),
    ]),
    ("📦", "Стартовый", 10, 0, [
        ("🪙", "Монетка", 2, 43), ("🧸", "Мишка", 5, 30), ("🌹", "Роза", 10, 14),
        ("🎂", "Торт", 20, 9), ("🏆", "Кубок", 50, 3.5), ("💎", "NFT-подарок", 200, 0.5),
    ]),
    ("🥈", "Серебряный", 50, 0, [
        ("🧸", "Мишка", 10, 42), ("🌹", "Роза", 25, 28), ("🎂", "Торт", 50, 17),
        ("🏆", "Кубок", 100, 9), ("💍", "Кольцо", 250, 3.7), ("💎", "NFT-подарок", 1000, 0.3),
    ]),
    ("🥇", "Золотой", 250, 0, [
        ("🌹", "Роза", 50, 40), ("🎂", "Торт", 125, 28), ("🏆", "Кубок", 250, 17),
        ("💍", "Кольцо", 500, 10), ("👑", "Корона", 1000, 4.5), ("💎", "NFT-подарок", 5000, 0.5),
    ]),
]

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
BOT_USERNAME = ""
RNG = random.SystemRandom()
LOCKS = defaultdict(asyncio.Lock)


def sf(key: str) -> float:
    return float(SETTINGS[key])


def fmt(x) -> str:
    s = f"{float(x):.2f}".rstrip("0").rstrip(".")
    return s or "0"


def fmt4(x) -> str:
    s = f"{float(x):.4f}".rstrip("0").rstrip(".")
    return s or "0"


# ---- защита от накрутки птички: минимально возможное время прохождения N колонн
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
            banned INTEGER DEFAULT 0, created REAL,
            ref_by INTEGER, ref_earned REAL DEFAULT 0,
            ref_net REAL DEFAULT 0, ref_hwm REAL DEFAULT 0);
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
        CREATE TABLE IF NOT EXISTS cases(
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, emoji TEXT,
            price REAL DEFAULT 0, cooldown_h REAL DEFAULT 0,
            active INTEGER DEFAULT 1, sort INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS prizes(
            id INTEGER PRIMARY KEY AUTOINCREMENT, case_id INTEGER, name TEXT, emoji TEXT,
            value REAL, weight REAL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS inv(
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, name TEXT, emoji TEXT,
            value REAL, status TEXT DEFAULT 'own', created REAL);
        CREATE TABLE IF NOT EXISTS case_opens(
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, case_id INTEGER,
            prize_id INTEGER, price REAL, value REAL, created REAL);
        CREATE TABLE IF NOT EXISTS user_odds(
            user_id INTEGER, prize_id INTEGER, mult REAL,
            PRIMARY KEY(user_id, prize_id));
        """
    )
    # миграция для старых баз
    for col, ddl in (("ref_by", "INTEGER"), ("ref_earned", "REAL DEFAULT 0"),
                     ("ref_net", "REAL DEFAULT 0"), ("ref_hwm", "REAL DEFAULT 0")):
        try:
            await db.execute(f"ALTER TABLE users ADD COLUMN {col} {ddl}")
        except Exception:
            pass
    for k, v in DEFAULTS.items():
        await db.execute("INSERT OR IGNORE INTO settings VALUES(?,?)", (k, v))
    cnt = await one("SELECT COUNT(*) n FROM cases")
    if cnt["n"] == 0:
        for i, (emoji, name, price, cd, prizes) in enumerate(SEED_CASES):
            cur = await db.execute(
                "INSERT INTO cases(name, emoji, price, cooldown_h, sort) VALUES(?,?,?,?,?)",
                (name, emoji, price, cd, i))
            for pe, pn, pv, pw in prizes:
                await db.execute(
                    "INSERT INTO prizes(case_id, name, emoji, value, weight) VALUES(?,?,?,?,?)",
                    (cur.lastrowid, pn, pe, pv, pw))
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


async def notify_admins(text: str, kb=None):
    for a in ADMIN_IDS:
        try:
            await bot.send_message(a, text, reply_markup=kb)
        except Exception:
            pass


async def ref_bonus(uid: int, delta: float):
    """
    Пригласившему — ref_pct % от ЧИСТОЙ прибыли бота с этого игрока.
    delta = результат одной игры для бота (ставка - выплата): плюс, если игрок проиграл,
    минус, если выиграл. Выигрыши игрока гасят прошлые проигрыши, а бонус платится только
    когда чистая прибыль выходит на новый максимум. Так нельзя накрутить бонус
    через второй аккаунт, а реферер никогда не получит больше ref_pct % от чистого проигрыша.
    """
    row = await one("SELECT ref_by, ref_net, ref_hwm FROM users WHERE id=?", (uid,))
    if not row or not row["ref_by"]:
        return
    net = (row["ref_net"] or 0.0) + delta
    hwm = row["ref_hwm"] or 0.0
    bonus = round(max(0.0, net - hwm) * sf("ref_pct") / 100, 2)
    if bonus < 0.01:
        await db.execute("UPDATE users SET ref_net=? WHERE id=?", (net, uid))
        return
    await db.execute("UPDATE users SET ref_net=?, ref_hwm=? WHERE id=?", (net, max(hwm, net), uid))
    await db.execute(
        "UPDATE users SET balance=ROUND(balance+?,2), ref_earned=ROUND(ref_earned+?,2) WHERE id=?",
        (bonus, bonus, row["ref_by"]))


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
    global BOT_USERNAME
    await init_db()
    try:
        await bot.delete_webhook()  # если раньше стоял вебхук, polling иначе не заработает
        BOT_USERNAME = (await bot.get_me()).username or ""
    except Exception as e:
        log.error("Не удалось связаться с Telegram (проверь BOT_TOKEN): %s", e)
    task = asyncio.create_task(dp.start_polling(bot, handle_signals=False))
    log.info("Бот запущен: @%s", BOT_USERNAME)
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


class CaseReq(BaseModel):
    case_id: int


class InvReq(BaseModel):
    inv_id: int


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
        "SELECT name, username, best FROM users WHERE best>0 AND banned=0 ORDER BY best DESC LIMIT 10"
    )
    invited = await one("SELECT COUNT(*) n FROM users WHERE ref_by=?", (u["id"],))
    return {
        "id": u["id"],
        "balance": u["balance"],
        "best": u["best"],
        "settings": {k: float(SETTINGS[k]) for k in
                     ("min_bet", "max_bet", "pillar_pct", "min_withdraw", "ref_pct", "gift_min")},
        "maintenance": SETTINGS["maintenance"] == "1",
        "top": [{"name": r["name"] or r["username"] or "Игрок", "best": r["best"]} for r in top],
        "ref": {
            "link": f"https://t.me/{BOT_USERNAME}?start=ref_{u['id']}" if BOT_USERNAME else "",
            "count": invited["n"],
            "earned": u["ref_earned"] or 0,
        },
    }


# ---------------- птичка ----------------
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
        await ref_bonus(u["id"], g["bet"] - payout)
    await db.commit()
    row = await one("SELECT balance FROM users WHERE id=?", (u["id"],))
    return {"pillars": n, "payout": payout, "bet": g["bet"], "balance": row["balance"]}


# ---------------- кейсы ----------------
@app.get("/api/cases")
async def api_cases(x_init_data: str = Header("")):
    u = await auth(x_init_data)
    cs = await db.execute_fetchall("SELECT * FROM cases WHERE active=1 ORDER BY sort, id")
    ps = await db.execute_fetchall("SELECT * FROM prizes ORDER BY value")
    by = defaultdict(list)
    for p in ps:
        by[p["case_id"]].append(p)
    last_rows = await db.execute_fetchall(
        "SELECT case_id, MAX(created) m FROM case_opens WHERE user_id=? GROUP BY case_id", (u["id"],))
    last = {r["case_id"]: r["m"] for r in last_rows}
    now = time.time()
    out = []
    for c in cs:
        pr = by[c["id"]]
        tot = sum(p["weight"] for p in pr) or 1
        left = 0
        if c["cooldown_h"] > 0 and c["id"] in last:
            left = max(0, int(last[c["id"]] + c["cooldown_h"] * 3600 - now))
        out.append({
            "id": c["id"], "name": c["name"], "emoji": c["emoji"], "price": c["price"],
            "cooldown_h": c["cooldown_h"], "left": left,
            "prizes": [{"id": p["id"], "name": p["name"], "emoji": p["emoji"],
                        "value": p["value"], "pct": p["weight"] / tot * 100} for p in pr],
        })
    return {"cases": out}


@app.post("/api/case/open")
async def api_case_open(r: CaseReq, x_init_data: str = Header("")):
    u = await auth(x_init_data)
    if SETTINGS["maintenance"] == "1":
        raise HTTPException(503, "Технические работы, зайди позже")
    async with LOCKS[u["id"]]:
        case = await one("SELECT * FROM cases WHERE id=? AND active=1", (r.case_id,))
        if not case:
            raise HTTPException(404, "Кейс недоступен")
        prizes = await db.execute_fetchall("SELECT * FROM prizes WHERE case_id=?", (case["id"],))
        if not prizes or sum(p["weight"] for p in prizes) <= 0:
            raise HTTPException(400, "Кейс пока пуст")
        price = case["price"]
        now = time.time()
        if case["cooldown_h"] > 0:
            last = await one("SELECT MAX(created) m FROM case_opens WHERE user_id=? AND case_id=?",
                             (u["id"], case["id"]))
            if last["m"] and now < last["m"] + case["cooldown_h"] * 3600:
                raise HTTPException(400, "Кейс ещё не доступен, подожди таймер")
        # персональные множители шансов действуют только на бесплатные кейсы
        mults = {}
        if price == 0:
            rows = await db.execute_fetchall("SELECT prize_id, mult FROM user_odds WHERE user_id=?", (u["id"],))
            mults = {x["prize_id"]: x["mult"] for x in rows}
        ws = [max(0.0, p["weight"] * mults.get(p["id"], 1.0)) for p in prizes]
        if sum(ws) <= 0:
            ws = [p["weight"] for p in prizes]
        prize = RNG.choices(prizes, weights=ws)[0]
        if price > 0:
            cur = await db.execute(
                "UPDATE users SET balance=ROUND(balance-?,2), total_bet=ROUND(total_bet+?,2) "
                "WHERE id=? AND balance>=?", (price, price, u["id"], price))
            if cur.rowcount == 0:
                await db.commit()
                raise HTTPException(400, "Недостаточно звёзд")
        await db.execute(
            "INSERT INTO case_opens(user_id, case_id, prize_id, price, value, created) VALUES(?,?,?,?,?,?)",
            (u["id"], case["id"], prize["id"], price, prize["value"], now))
        cur = await db.execute(
            "INSERT INTO inv(user_id, name, emoji, value, created) VALUES(?,?,?,?,?)",
            (u["id"], prize["name"], prize["emoji"], prize["value"], now))
        inv_id = cur.lastrowid
        await ref_bonus(u["id"], price - prize["value"])
        await db.commit()
        row = await one("SELECT balance FROM users WHERE id=?", (u["id"],))
        left = int(case["cooldown_h"] * 3600) if case["cooldown_h"] > 0 else 0
        return {"prize": {"id": prize["id"], "name": prize["name"], "emoji": prize["emoji"],
                          "value": prize["value"]},
                "inv_id": inv_id, "balance": row["balance"], "left": left}


# ---------------- инвентарь ----------------
@app.get("/api/inv")
async def api_inv(x_init_data: str = Header("")):
    u = await auth(x_init_data)
    rows = await db.execute_fetchall(
        "SELECT id, name, emoji, value, status FROM inv WHERE user_id=? AND status IN ('own','pending') "
        "ORDER BY value DESC, id DESC LIMIT 300", (u["id"],))
    return {"items": [dict(r) for r in rows]}


@app.post("/api/inv/sell")
async def api_inv_sell(r: InvReq, x_init_data: str = Header("")):
    u = await auth(x_init_data)
    it = await one("SELECT * FROM inv WHERE id=? AND user_id=? AND status='own'", (r.inv_id, u["id"]))
    if not it:
        raise HTTPException(400, "Предмет не найден")
    cur = await db.execute("UPDATE inv SET status='sold' WHERE id=? AND status='own'", (it["id"],))
    if cur.rowcount:
        await db.execute(
            "UPDATE users SET balance=ROUND(balance+?,2), total_won=ROUND(total_won+?,2) WHERE id=?",
            (it["value"], it["value"], u["id"]))
    await db.commit()
    row = await one("SELECT balance FROM users WHERE id=?", (u["id"],))
    return {"balance": row["balance"]}


@app.post("/api/inv/sell_all")
async def api_inv_sell_all(x_init_data: str = Header("")):
    u = await auth(x_init_data)
    rows = await db.execute_fetchall("SELECT id, value FROM inv WHERE user_id=? AND status='own'", (u["id"],))
    total = 0.0
    for it in rows:
        cur = await db.execute("UPDATE inv SET status='sold' WHERE id=? AND status='own'", (it["id"],))
        if cur.rowcount:
            total += it["value"]
    total = round(total, 2)
    if total:
        await db.execute(
            "UPDATE users SET balance=ROUND(balance+?,2), total_won=ROUND(total_won+?,2) WHERE id=?",
            (total, total, u["id"]))
    await db.commit()
    row = await one("SELECT balance FROM users WHERE id=?", (u["id"],))
    return {"balance": row["balance"], "sold": total}


@app.post("/api/inv/withdraw")
async def api_inv_withdraw(r: InvReq, x_init_data: str = Header("")):
    u = await auth(x_init_data)
    it = await one("SELECT * FROM inv WHERE id=? AND user_id=? AND status='own'", (r.inv_id, u["id"]))
    if not it:
        raise HTTPException(400, "Предмет не найден")
    if it["value"] < sf("gift_min"):
        raise HTTPException(400, f"Подарком можно вывести от {fmt(sf('gift_min'))} ⭐, остальное продай")
    cur = await db.execute("UPDATE inv SET status='pending' WHERE id=? AND status='own'", (it["id"],))
    await db.commit()
    if cur.rowcount:
        who = f"@{u['username']}" if u["username"] else escape(u["name"] or "")
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✅ Выдано", callback_data=f"gw:ok:{it['id']}"),
            InlineKeyboardButton(text="❌ Отклонить", callback_data=f"gw:no:{it['id']}"),
        ]])
        await notify_admins(
            f"🎁 Запрос на выдачу подарка #{it['id']}\nИгрок: {who} (<code>{u['id']}</code>)\n"
            f"Подарок: {it['emoji']} <b>{escape(it['name'])}</b> ({fmt(it['value'])} ⭐)", kb)
    return {"ok": True}


# ---------------- пополнение / вывод ----------------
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
    await notify_admins(
        f"💸 Заявка на вывод #{wid}\nИгрок: {who} (<code>{u['id']}</code>)\n"
        f"Сумма: <b>{r.amount} ⭐</b>", kb)
    return {"ok": True}


# ============================ БОТ: ПОЛЬЗОВАТЕЛЬ ============================
@router.message(CommandStart())
async def cmd_start(m: Message, command: CommandObject):
    uid = m.from_user.id
    arg = command.args or ""
    ref = int(arg[4:]) if arg.startswith("ref_") and arg[4:].isdigit() else None
    exists = await one("SELECT 1 FROM users WHERE id=?", (uid,))
    if not exists:
        await db.execute(
            "INSERT INTO users(id, username, name, created) VALUES(?,?,?,?)",
            (uid, m.from_user.username, m.from_user.first_name, time.time()))
        if ref and ref != uid and await one("SELECT 1 FROM users WHERE id=?", (ref,)):
            await db.execute("UPDATE users SET ref_by=? WHERE id=?", (ref, uid))
            await notify(ref, "👥 По твоей ссылке пришёл новый игрок!")
    else:
        await db.execute("UPDATE users SET username=?, name=? WHERE id=?",
                         (m.from_user.username, m.from_user.first_name, uid))
    await db.commit()
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🐦 Играть", web_app=WebAppInfo(url=WEBAPP_URL))
    ]])
    await m.answer(
        "🐦 <b>Птичка и кейсы</b>\n\n"
        f"• Птичка: каждая колонна даёт <b>{fmt(sf('pillar_pct'))}%</b> от ставки\n"
        "• Кейсы с подарками и ежедневный бесплатный кейс 🎁\n"
        f"• Приглашай друзей и получай <b>{fmt(sf('ref_pct'))}%</b> от их чистого проигрыша\n\n"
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
    case_new = State()
    case_price = State()
    case_cd = State()
    prize_add = State()
    prize_pct = State()
    prize_val = State()
    odds_user = State()
    odds_mult = State()


def btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def kb_of(rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="📊 Статистика", callback_data="a:stats")
    b.button(text="🎁 Кейсы и шансы", callback_data="a:cases")
    b.button(text="🎲 Шансы игрока", callback_data="a:odds")
    b.button(text="📤 Заявки на вывод", callback_data="a:wd")
    b.button(text="💰 Выдать/списать", callback_data="a:give")
    b.button(text="🔎 Игрок", callback_data="a:find")
    b.button(text="🚫 Бан/разбан", callback_data="a:ban")
    b.button(text="📣 Рассылка", callback_data="a:cast")
    b.button(text="⚙️ Настройки", callback_data="a:set")
    b.adjust(2)
    return b.as_markup()


def back_kb() -> InlineKeyboardMarkup:
    return kb_of([[btn("⬅️ В админку", "a:menu")]])


async def edit(c: CallbackQuery, text: str, mk=None):
    try:
        await c.message.edit_text(text, reply_markup=mk)
    except Exception:
        pass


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
    await edit(c, "🛠 <b>Админ-панель</b>", admin_kb())
    await c.answer()


@admin.callback_query(F.data == "a:stats")
async def a_stats(c: CallbackQuery):
    users = await one("SELECT COUNT(*) n, COALESCE(SUM(balance),0) b, COALESCE(SUM(ref_earned),0) r FROM users")
    today = await one("SELECT COUNT(*) n FROM users WHERE created>?", (time.time() - 86400,))
    gm = await one("SELECT COUNT(*) n, COALESCE(SUM(bet),0) bet, COALESCE(SUM(payout),0) pay "
                   "FROM games WHERE status IN ('done','lost')")
    cs = await one("SELECT COUNT(*) n, COALESCE(SUM(price),0) p, COALESCE(SUM(value),0) v FROM case_opens")
    pay = await one("SELECT COALESCE(SUM(amount),0) s FROM payments")
    wd = await one("SELECT COUNT(*) n, COALESCE(SUM(amount),0) s FROM withdrawals WHERE status='pending'")
    paid_out = await one("SELECT COALESCE(SUM(amount),0) s FROM withdrawals WHERE status='paid'")
    gifts = await one("SELECT COUNT(*) n FROM inv WHERE status='pending'")
    text = (
        "📊 <b>Статистика</b>\n\n"
        f"👥 Игроков: {users['n']} (+{today['n']} за 24ч)\n"
        f"💼 На балансах игроков: {fmt(users['b'])} ⭐\n"
        f"💳 Всего пополнено: {fmt(pay['s'])} ⭐\n"
        f"📤 Выплачено: {fmt(paid_out['s'])} ⭐\n"
        f"⏳ Ожидает вывода: {wd['n']} шт. на {fmt(wd['s'])} ⭐\n"
        f"🎁 Ожидает выдачи подарков: {gifts['n']}\n\n"
        f"🐦 Птичка: игр {gm['n']}, поставлено {fmt(gm['bet'])} ⭐, "
        f"выплачено {fmt(gm['pay'])} ⭐ → результат {fmt(gm['bet'] - gm['pay'])} ⭐\n"
        f"📦 Кейсы: открытий {cs['n']}, цена {fmt(cs['p'])} ⭐, призов на {fmt(cs['v'])} ⭐ "
        f"→ результат {fmt(cs['p'] - cs['v'])} ⭐\n"
        f"👥 Выплачено рефералам: {fmt(users['r'])} ⭐"
    )
    await edit(c, text, back_kb())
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
    await edit(c, "Отправь: <code>ID сумма</code>\nМинус — списать, например <code>123456 -20</code>", back_kb())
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
    invited = await one("SELECT COUNT(*) n FROM users WHERE ref_by=?", (uid,))
    odds = await db.execute_fetchall(
        "SELECT o.mult, p.name, p.emoji FROM user_odds o JOIN prizes p ON p.id=o.prize_id WHERE o.user_id=?", (uid,))
    odds_txt = ""
    if odds:
        odds_txt = "\n🎲 Свои шансы: " + ", ".join(f"{o['emoji']}{escape(o['name'])} ×{fmt(o['mult'])}" for o in odds)
    return (
        f"👤 <b>{escape(u['name'] or '—')}</b> @{u['username'] or '—'}\n"
        f"ID: <code>{u['id']}</code>\n"
        f"Баланс: {fmt(u['balance'])} ⭐\n"
        f"Игр: {u['games']} · рекорд: {u['best']} колонн\n"
        f"Поставил: {fmt(u['total_bet'])} ⭐ · выиграл: {fmt(u['total_won'])} ⭐\n"
        f"Пригласил: {invited['n']} · реф. доход: {fmt(u['ref_earned'] or 0)} ⭐"
        f"{' · пришёл от ' + str(u['ref_by']) if u['ref_by'] else ''}\n"
        f"Бан: {'да' if u['banned'] else 'нет'}{odds_txt}"
    )


@admin.callback_query(F.data == "a:find")
async def a_find(c: CallbackQuery, state: FSMContext):
    await state.set_state(AdminS.find)
    await edit(c, "Отправь ID игрока или @username", back_kb())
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
    await edit(c, "Отправь ID игрока — переключу бан/разбан", back_kb())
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
    await edit(c, "Отправь текст рассылки (можно с HTML-разметкой)", back_kb())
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
    await edit(c, "⚙️ <b>Настройки</b>\nНажми на параметр, чтобы изменить", settings_kb())
    await c.answer()


@admin.callback_query(F.data.startswith("set:"))
async def a_set_one(c: CallbackQuery, state: FSMContext):
    key = c.data.split(":")[1]
    await state.set_state(AdminS.setting)
    await state.update_data(key=key)
    await edit(c, f"{SETTING_NAMES[key]}\nСейчас: <b>{SETTINGS[key]}</b>\n\nОтправь новое число:", back_kb())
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


# ---- заявки на вывод звёзд
@admin.callback_query(F.data == "a:wd")
async def a_wd(c: CallbackQuery):
    rows = await db.execute_fetchall(
        "SELECT w.id, w.user_id, w.amount, u.username FROM withdrawals w "
        "LEFT JOIN users u ON u.id=w.user_id WHERE w.status='pending' ORDER BY w.id LIMIT 10")
    gifts = await db.execute_fetchall(
        "SELECT i.id, i.user_id, i.name, i.emoji, i.value, u.username FROM inv i "
        "LEFT JOIN users u ON u.id=i.user_id WHERE i.status='pending' ORDER BY i.id LIMIT 10")
    if not rows and not gifts:
        await edit(c, "Заявок нет 👌", back_kb())
        await c.answer()
        return
    await edit(c, f"📤 Ожидают: выводов {len(rows)}, подарков {len(gifts)} (по 10 максимум). Заявки ниже.", back_kb())
    for r in rows:
        kb = kb_of([[btn("✅ Выплачено", f"wd:ok:{r['id']}"), btn("❌ Отклонить", f"wd:no:{r['id']}")]])
        await c.message.answer(
            f"#{r['id']} · @{r['username'] or '—'} (<code>{r['user_id']}</code>) · <b>{fmt(r['amount'])} ⭐</b>",
            reply_markup=kb)
    for g in gifts:
        kb = kb_of([[btn("✅ Выдано", f"gw:ok:{g['id']}"), btn("❌ Отклонить", f"gw:no:{g['id']}")]])
        await c.message.answer(
            f"🎁 #{g['id']} · @{g['username'] or '—'} (<code>{g['user_id']}</code>) · "
            f"{g['emoji']} <b>{escape(g['name'])}</b> ({fmt(g['value'])} ⭐)", reply_markup=kb)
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
    await edit(c, f"{c.message.html_text}\n\n<b>{mark}</b>")
    await c.answer()


@admin.callback_query(F.data.startswith("gw:"))
async def gw_action(c: CallbackQuery):
    _, act, iid = c.data.split(":")
    it = await one("SELECT * FROM inv WHERE id=?", (int(iid),))
    if not it or it["status"] != "pending":
        await c.answer("Заявка уже обработана", show_alert=True)
        return
    if act == "ok":
        await db.execute("UPDATE inv SET status='sent' WHERE id=?", (it["id"],))
        await db.commit()
        await notify(it["user_id"], f"🎁 Подарок {it['emoji']} {it['name']} выдан!")
        mark = "✅ выдано"
    else:
        await db.execute("UPDATE inv SET status='own' WHERE id=?", (it["id"],))
        await db.commit()
        await notify(it["user_id"], f"❌ Выдача подарка {it['emoji']} {it['name']} отклонена, он снова в инвентаре")
        mark = "❌ отклонено, подарок вернулся в инвентарь"
    await edit(c, f"{c.message.html_text}\n\n<b>{mark}</b>")
    await c.answer()


# ---- кейсы и шансы
async def set_percent(pid: int, p: float):
    """Ставит приза шанс p %, остальные призы кейса пересчитываются пропорционально до суммы 100."""
    pr = await one("SELECT * FROM prizes WHERE id=?", (pid,))
    if not pr:
        return
    p = min(100.0, max(0.0, p))
    others = await db.execute_fetchall("SELECT id, weight FROM prizes WHERE case_id=? AND id<>?", (pr["case_id"], pid))
    rest = 100.0 - p
    tot = sum(o["weight"] for o in others)
    await db.execute("UPDATE prizes SET weight=? WHERE id=?", (round(p, 6), pid))
    for o in others:
        w = (o["weight"] / tot * rest) if tot > 0 else (rest / len(others))
        await db.execute("UPDATE prizes SET weight=? WHERE id=?", (round(w, 6), o["id"]))
    await db.commit()


async def case_view(cid: int):
    c = await one("SELECT * FROM cases WHERE id=?", (cid,))
    if not c:
        return "Кейс не найден", back_kb()
    ps = await db.execute_fetchall("SELECT * FROM prizes WHERE case_id=? ORDER BY value", (cid,))
    tot = sum(p["weight"] for p in ps) or 1
    ev = sum(p["value"] * p["weight"] for p in ps) / tot
    lines = [f"{p['emoji']} {escape(p['name'])} — {fmt(p['value'])} ⭐ — <b>{fmt4(p['weight'] / tot * 100)}%</b>" for p in ps]
    if c["price"] > 0:
        rtp = ev / c["price"] * 100
        warn = "\n⚠️ <b>Возврат ≥ 100% — кейс убыточен для тебя!</b>" if rtp >= 100 else ""
        econ = f"Средний возврат игроку: <b>{rtp:.1f}%</b> (твоя маржа {100 - rtp:.1f}%){warn}"
    else:
        econ = f"Средняя стоимость приза: <b>{ev:.3f} ⭐</b> за открытие"
    cd = f"раз в {fmt(c['cooldown_h'])} ч" if c["cooldown_h"] > 0 else "без ограничений"
    text = (
        f"{c['emoji']} <b>{escape(c['name'])}</b>\n"
        f"Цена: {'бесплатно' if c['price'] == 0 else fmt(c['price']) + ' ⭐'} · открытие: {cd} · "
        f"{'🟢 включён' if c['active'] else '🔴 выключен'}\n\n"
        + ("\n".join(lines) if lines else "Призов пока нет") + f"\n\n{econ}"
    )
    mk = kb_of([
        [btn("🎯 Призы и шансы", f"cz:{cid}"), btn("➕ Приз", f"pa:{cid}")],
        [btn("💰 Цена", f"cp:{cid}"), btn("⏱ Кулдаун", f"cc:{cid}")],
        [btn("🔴 Выключить" if c["active"] else "🟢 Включить", f"ct:{cid}"), btn("🗑 Удалить", f"cd:{cid}")],
        [btn("⬅️ К кейсам", "a:cases")],
    ])
    return text, mk


async def prize_view(pid: int):
    p = await one("SELECT * FROM prizes WHERE id=?", (pid,))
    if not p:
        return "Приз не найден", back_kb()
    tot = (await one("SELECT SUM(weight) s FROM prizes WHERE case_id=?", (p["case_id"],)))["s"] or 1
    pct = p["weight"] / tot * 100
    text = (f"{p['emoji']} <b>{escape(p['name'])}</b>\nСтоимость: {fmt(p['value'])} ⭐\n"
            f"Шанс: <b>{fmt4(pct)}%</b>\n\n"
            "Кнопки меняют шанс, остальные призы пересчитываются автоматически.")
    mk = kb_of([
        [btn("−1", f"pp:{pid}:-1"), btn("−0.1", f"pp:{pid}:-0.1"), btn("+0.1", f"pp:{pid}:0.1"), btn("+1", f"pp:{pid}:1")],
        [btn("✏️ Задать шанс %", f"pe:{pid}"), btn("💎 Стоимость", f"pv:{pid}")],
        [btn("🗑 Удалить приз", f"pd:{pid}")],
        [btn("⬅️ К призам", f"cz:{p['case_id']}")],
    ])
    return text, mk


@admin.callback_query(F.data == "a:cases")
async def a_cases(c: CallbackQuery, state: FSMContext):
    await state.clear()
    cs = await db.execute_fetchall("SELECT * FROM cases ORDER BY sort, id")
    rows = [[btn(f"{x['emoji']} {x['name']} · {'бесплатно' if x['price'] == 0 else fmt(x['price']) + ' ⭐'}"
                 f"{'' if x['active'] else ' (выкл)'}", f"c:{x['id']}")] for x in cs]
    rows.append([btn("➕ Новый кейс", "cn")])
    rows.append([btn("⬅️ В админку", "a:menu")])
    await edit(c, "🎁 <b>Кейсы</b>\nВыбери кейс, чтобы поменять призы и шансы", kb_of(rows))
    await c.answer()


@admin.callback_query(F.data.startswith("c:"))
async def a_case(c: CallbackQuery, state: FSMContext):
    await state.clear()
    text, mk = await case_view(int(c.data.split(":")[1]))
    await edit(c, text, mk)
    await c.answer()


@admin.callback_query(F.data == "cn")
async def a_case_new(c: CallbackQuery, state: FSMContext):
    await state.set_state(AdminS.case_new)
    await edit(c, "Отправь в формате:\n<code>эмодзи Название | цена | кулдаун в часах</code>\n"
                  "Пример: <code>🥇 Золотой | 250 | 0</code>\nЦена 0 = бесплатный кейс (обычно с кулдауном 24).", back_kb())
    await c.answer()


@admin.message(AdminS.case_new, F.text)
async def s_case_new(m: Message, state: FSMContext):
    try:
        a, price, cd = [x.strip() for x in m.text.split("|")]
        emoji, name = a.split(" ", 1) if " " in a else ("🎁", a)
        cur = await db.execute("INSERT INTO cases(name, emoji, price, cooldown_h, sort) VALUES(?,?,?,?,?)",
                               (name.strip(), emoji, float(price.replace(",", ".")), float(cd.replace(",", ".")), 99))
        await db.commit()
    except Exception:
        await m.answer("Не понял формат. Пример: <code>🥇 Золотой | 250 | 0</code>", reply_markup=back_kb())
        return
    await state.clear()
    text, mk = await case_view(cur.lastrowid)
    await m.answer("✅ Кейс создан, теперь добавь призы.\n\n" + text, reply_markup=mk)


@admin.callback_query(F.data.startswith("cp:"))
async def a_case_price(c: CallbackQuery, state: FSMContext):
    cid = int(c.data.split(":")[1])
    await state.set_state(AdminS.case_price)
    await state.update_data(cid=cid)
    await edit(c, "Отправь новую цену в ⭐ (0 = бесплатный)", kb_of([[btn("⬅️ Назад", f"c:{cid}")]]))
    await c.answer()


@admin.message(AdminS.case_price, F.text)
async def s_case_price(m: Message, state: FSMContext):
    cid = (await state.get_data())["cid"]
    try:
        v = float(m.text.replace(",", "."))
        if v < 0:
            raise ValueError
    except ValueError:
        await m.answer("Нужно число ≥ 0")
        return
    await db.execute("UPDATE cases SET price=? WHERE id=?", (v, cid))
    await db.commit()
    await state.clear()
    text, mk = await case_view(cid)
    await m.answer(text, reply_markup=mk)


@admin.callback_query(F.data.startswith("cc:"))
async def a_case_cd(c: CallbackQuery, state: FSMContext):
    cid = int(c.data.split(":")[1])
    await state.set_state(AdminS.case_cd)
    await state.update_data(cid=cid)
    await edit(c, "Раз в сколько часов можно открывать? (0 = без ограничений, 24 = раз в сутки)",
               kb_of([[btn("⬅️ Назад", f"c:{cid}")]]))
    await c.answer()


@admin.message(AdminS.case_cd, F.text)
async def s_case_cd(m: Message, state: FSMContext):
    cid = (await state.get_data())["cid"]
    try:
        v = float(m.text.replace(",", "."))
        if v < 0:
            raise ValueError
    except ValueError:
        await m.answer("Нужно число ≥ 0")
        return
    await db.execute("UPDATE cases SET cooldown_h=? WHERE id=?", (v, cid))
    await db.commit()
    await state.clear()
    text, mk = await case_view(cid)
    await m.answer(text, reply_markup=mk)


@admin.callback_query(F.data.startswith("ct:"))
async def a_case_toggle(c: CallbackQuery):
    cid = int(c.data.split(":")[1])
    await db.execute("UPDATE cases SET active=1-active WHERE id=?", (cid,))
    await db.commit()
    text, mk = await case_view(cid)
    await edit(c, text, mk)
    await c.answer()


@admin.callback_query(F.data.startswith("cd:"))
async def a_case_del(c: CallbackQuery):
    cid = int(c.data.split(":")[1])
    await edit(c, "Удалить кейс вместе со всеми призами? Предметы, которые уже у игроков, останутся.",
               kb_of([[btn("Да, удалить", f"cdy:{cid}"), btn("Отмена", f"c:{cid}")]]))
    await c.answer()


@admin.callback_query(F.data.startswith("cdy:"))
async def a_case_del_yes(c: CallbackQuery):
    cid = int(c.data.split(":")[1])
    await db.execute("DELETE FROM user_odds WHERE prize_id IN (SELECT id FROM prizes WHERE case_id=?)", (cid,))
    await db.execute("DELETE FROM prizes WHERE case_id=?", (cid,))
    await db.execute("DELETE FROM cases WHERE id=?", (cid,))
    await db.commit()
    await edit(c, "🗑 Кейс удалён", kb_of([[btn("⬅️ К кейсам", "a:cases")]]))
    await c.answer()


@admin.callback_query(F.data.startswith("cz:"))
async def a_prizes(c: CallbackQuery):
    cid = int(c.data.split(":")[1])
    ps = await db.execute_fetchall("SELECT * FROM prizes WHERE case_id=? ORDER BY value", (cid,))
    tot = sum(p["weight"] for p in ps) or 1
    rows = [[btn(f"{p['emoji']} {p['name']} · {fmt(p['value'])} ⭐ · {fmt4(p['weight'] / tot * 100)}%", f"pz:{p['id']}")]
            for p in ps]
    rows.append([btn("➕ Добавить приз", f"pa:{cid}")])
    rows.append([btn("⬅️ К кейсу", f"c:{cid}")])
    await edit(c, "🎯 <b>Призы и шансы</b>\nНажми на приз, чтобы поменять его шанс или стоимость", kb_of(rows))
    await c.answer()


@admin.callback_query(F.data.startswith("pz:"))
async def a_prize(c: CallbackQuery, state: FSMContext):
    await state.clear()
    text, mk = await prize_view(int(c.data.split(":")[1]))
    await edit(c, text, mk)
    await c.answer()


@admin.callback_query(F.data.startswith("pp:"))
async def a_prize_adj(c: CallbackQuery):
    _, pid, delta = c.data.split(":")
    pid = int(pid)
    p = await one("SELECT * FROM prizes WHERE id=?", (pid,))
    if not p:
        await c.answer("Приз не найден", show_alert=True)
        return
    tot = (await one("SELECT SUM(weight) s FROM prizes WHERE case_id=?", (p["case_id"],)))["s"] or 1
    await set_percent(pid, p["weight"] / tot * 100 + float(delta))
    text, mk = await prize_view(pid)
    await edit(c, text, mk)
    await c.answer()


@admin.callback_query(F.data.startswith("pe:"))
async def a_prize_pct(c: CallbackQuery, state: FSMContext):
    pid = int(c.data.split(":")[1])
    await state.set_state(AdminS.prize_pct)
    await state.update_data(pid=pid)
    await edit(c, "Отправь шанс приза в процентах, например <code>0.05</code> или <code>12.5</code>",
               kb_of([[btn("⬅️ Назад", f"pz:{pid}")]]))
    await c.answer()


@admin.message(AdminS.prize_pct, F.text)
async def s_prize_pct(m: Message, state: FSMContext):
    pid = (await state.get_data())["pid"]
    try:
        v = float(m.text.replace(",", ".").replace("%", ""))
        if not 0 <= v <= 100:
            raise ValueError
    except ValueError:
        await m.answer("Нужно число от 0 до 100")
        return
    await set_percent(pid, v)
    await state.clear()
    text, mk = await prize_view(pid)
    await m.answer(text, reply_markup=mk)


@admin.callback_query(F.data.startswith("pv:"))
async def a_prize_val(c: CallbackQuery, state: FSMContext):
    pid = int(c.data.split(":")[1])
    await state.set_state(AdminS.prize_val)
    await state.update_data(pid=pid)
    await edit(c, "Отправь новую стоимость приза в ⭐ (за сколько его можно продать)",
               kb_of([[btn("⬅️ Назад", f"pz:{pid}")]]))
    await c.answer()


@admin.message(AdminS.prize_val, F.text)
async def s_prize_val(m: Message, state: FSMContext):
    pid = (await state.get_data())["pid"]
    try:
        v = float(m.text.replace(",", "."))
        if v < 0:
            raise ValueError
    except ValueError:
        await m.answer("Нужно число ≥ 0")
        return
    await db.execute("UPDATE prizes SET value=? WHERE id=?", (v, pid))
    await db.commit()
    await state.clear()
    text, mk = await prize_view(pid)
    await m.answer(text, reply_markup=mk)


@admin.callback_query(F.data.startswith("pd:"))
async def a_prize_del(c: CallbackQuery):
    pid = int(c.data.split(":")[1])
    p = await one("SELECT case_id FROM prizes WHERE id=?", (pid,))
    if p:
        await db.execute("DELETE FROM user_odds WHERE prize_id=?", (pid,))
        await db.execute("DELETE FROM prizes WHERE id=?", (pid,))
        await db.commit()
    cid = p["case_id"] if p else 0
    await edit(c, "🗑 Приз удалён", kb_of([[btn("⬅️ К кейсу", f"c:{cid}")]]))
    await c.answer()


@admin.callback_query(F.data.startswith("pa:"))
async def a_prize_add(c: CallbackQuery, state: FSMContext):
    cid = int(c.data.split(":")[1])
    await state.set_state(AdminS.prize_add)
    await state.update_data(cid=cid)
    await edit(c, "Отправь в формате:\n<code>эмодзи Название | стоимость | шанс %</code>\n"
                  "Пример: <code>🌹 Роза | 25 | 1.5</code>\nШанс 0 — приз добавится, но выпадать не будет, пока не поднимешь шанс.",
               kb_of([[btn("⬅️ Назад", f"c:{cid}")]]))
    await c.answer()


@admin.message(AdminS.prize_add, F.text)
async def s_prize_add(m: Message, state: FSMContext):
    cid = (await state.get_data())["cid"]
    try:
        a, val, pct = [x.strip() for x in m.text.split("|")]
        emoji, name = a.split(" ", 1) if " " in a else ("🎁", a)
        val = float(val.replace(",", "."))
        pct = float(pct.replace(",", ".").replace("%", ""))
        if val < 0 or not 0 <= pct <= 100:
            raise ValueError
        cur = await db.execute("INSERT INTO prizes(case_id, name, emoji, value, weight) VALUES(?,?,?,?,0)",
                               (cid, name.strip(), emoji, val))
        await db.commit()
        await set_percent(cur.lastrowid, pct)
    except Exception:
        await m.answer("Не понял формат. Пример: <code>🌹 Роза | 25 | 1.5</code>")
        return
    await state.clear()
    text, mk = await case_view(cid)
    await m.answer("✅ Приз добавлен\n\n" + text, reply_markup=mk)


# ---- персональные шансы игрока (только бесплатные кейсы)
@admin.callback_query(F.data == "a:odds")
async def a_odds(c: CallbackQuery, state: FSMContext):
    await state.set_state(AdminS.odds_user)
    await edit(c, "🎲 <b>Шансы игрока</b>\nМожно усилить или ослабить шансы на призы <b>бесплатных</b> кейсов "
                  "(например, ежедневного). Платные кейсы у всех одинаковые.\n\nОтправь ID игрока или @username", back_kb())
    await c.answer()


@admin.message(AdminS.odds_user, F.text)
async def s_odds_user(m: Message, state: FSMContext):
    t = m.text.strip().lstrip("@")
    row = await one("SELECT id FROM users WHERE id=? OR username=?", (int(t) if t.isdigit() else -1, t))
    if not row:
        await m.answer("Игрок не найден", reply_markup=back_kb())
        return
    await state.clear()
    await m.answer(*await odds_view(row["id"]))


async def odds_view(uid: int):
    ps = await db.execute_fetchall(
        "SELECT p.*, c.name cname FROM prizes p JOIN cases c ON c.id=p.case_id WHERE c.price=0 ORDER BY c.id, p.value")
    mine = {r["prize_id"]: r["mult"] for r in
            await db.execute_fetchall("SELECT prize_id, mult FROM user_odds WHERE user_id=?", (uid,))}
    rows = [[btn(f"{p['emoji']} {p['name']} · {fmt(p['value'])} ⭐ · ×{fmt(mine.get(p['id'], 1))}", f"ou:{uid}:{p['id']}")]
            for p in ps]
    rows.append([btn("♻️ Сбросить все", f"or:{uid}")])
    rows.append([btn("⬅️ В админку", "a:menu")])
    text = (await user_card(uid)) + ("\n\nВыбери приз и задай множитель шанса: ×1 обычный, ×10 в 10 раз чаще, "
                                      "×0 не выпадет совсем.") if ps else "Бесплатных кейсов нет"
    return text, kb_of(rows)


@admin.callback_query(F.data.startswith("ou:"))
async def a_odds_pick(c: CallbackQuery, state: FSMContext):
    _, uid, pid = c.data.split(":")
    p = await one("SELECT * FROM prizes WHERE id=?", (int(pid),))
    if not p:
        await c.answer("Приз не найден", show_alert=True)
        return
    await state.set_state(AdminS.odds_mult)
    await state.update_data(uid=int(uid), pid=int(pid))
    await edit(c, f"{p['emoji']} <b>{escape(p['name'])}</b>\nОтправь множитель шанса для игрока <code>{uid}</code>:\n"
                  "1 — обычный, 10 — в 10 раз чаще, 1000 — почти гарантированно, 0 — не выпадет.",
               kb_of([[btn("⬅️ Назад", f"ob:{uid}")]]))
    await c.answer()


@admin.callback_query(F.data.startswith("ob:"))
async def a_odds_back(c: CallbackQuery, state: FSMContext):
    await state.clear()
    text, mk = await odds_view(int(c.data.split(":")[1]))
    await edit(c, text, mk)
    await c.answer()


@admin.message(AdminS.odds_mult, F.text)
async def s_odds_mult(m: Message, state: FSMContext):
    d = await state.get_data()
    try:
        v = float(m.text.replace(",", ".").replace("×", "").replace("x", ""))
        if v < 0 or v > 1e6:
            raise ValueError
    except ValueError:
        await m.answer("Нужно число ≥ 0")
        return
    if v == 1:
        await db.execute("DELETE FROM user_odds WHERE user_id=? AND prize_id=?", (d["uid"], d["pid"]))
    else:
        await db.execute("INSERT OR REPLACE INTO user_odds(user_id, prize_id, mult) VALUES(?,?,?)",
                         (d["uid"], d["pid"], v))
    await db.commit()
    await state.clear()
    await m.answer(*await odds_view(d["uid"]))


@admin.callback_query(F.data.startswith("or:"))
async def a_odds_reset(c: CallbackQuery):
    uid = int(c.data.split(":")[1])
    await db.execute("DELETE FROM user_odds WHERE user_id=?", (uid,))
    await db.commit()
    text, mk = await odds_view(uid)
    await edit(c, text, mk)
    await c.answer("Сброшено")


# ============================ МИНИ-АПП (HTML) ============================
INDEX_HTML = r"""<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no,viewport-fit=cover">
<title>Птичка и кейсы</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
:root{--bg:#0a0a18;--card:#14142b;--card2:#1c1c3a;--line:#2b2b55;--acc:#7c5cff;--acc2:#22d3ee;--gold:#fbbf24;--mut:#8b8bb3;--ok:#22c55e;--bad:#f43f5e}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html,body{margin:0;background:var(--bg);color:#fff;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;-webkit-user-select:none;user-select:none}
body{padding-bottom:90px;background:radial-gradient(900px 420px at 50% -120px,#3a22a066,transparent),radial-gradient(600px 300px at 100% 40%,#0891b222,transparent),var(--bg);min-height:100vh}
body.playing{padding-bottom:0}
body.playing .hdr,body.playing nav{display:none}
#app{max-width:440px;margin:0 auto;padding:12px 14px}
.hidden{display:none!important}
.hdr{display:flex;justify-content:space-between;align-items:center;margin-bottom:14px;padding:12px 14px;border-radius:18px;background:linear-gradient(135deg,#1d1d42,#14142b);border:1px solid var(--line)}
.hdr .l{font-size:12px;color:var(--mut)}
.bal{font-size:24px;font-weight:800;letter-spacing:.3px}
.bal span.s{color:var(--gold)}
.btn{border:0;border-radius:14px;padding:12px 16px;font-size:15px;font-weight:700;color:#fff;background:linear-gradient(135deg,var(--acc),#5b8cff);cursor:pointer;transition:transform .08s,opacity .2s}
.btn:active{transform:scale(.97)}
.btn.green{background:linear-gradient(135deg,#16a34a,#22c55e)}
.btn.gold{background:linear-gradient(135deg,#d97706,#fbbf24);color:#2a1a00}
.btn.gray{background:var(--card2);border:1px solid var(--line)}
.btn.red{background:linear-gradient(135deg,#be123c,#f43f5e)}
.btn.big{width:100%;padding:16px;font-size:17px;margin-top:10px}
.btn.sm{padding:8px 12px;font-size:13px;border-radius:11px}
.btn[disabled]{opacity:.45;pointer-events:none}
.card{background:linear-gradient(180deg,var(--card2),var(--card));border:1px solid var(--line);border-radius:20px;padding:16px;margin-bottom:14px}
.card h3{margin:0 0 10px;font-size:17px}
.muted{color:var(--mut);font-size:13px;line-height:1.45}
.row{display:flex;gap:8px;flex-wrap:wrap}
input{width:100%;padding:14px;border-radius:14px;border:2px solid var(--line);background:#0c0c1f;color:#fff;font-size:20px;font-weight:700;outline:none;margin:6px 0}
input:focus{border-color:var(--acc)}
.chip{padding:9px 14px;border-radius:12px;background:var(--card2);border:1px solid var(--line);font-weight:700;font-size:14px;cursor:pointer}
.chip:active{background:var(--acc)}
.lb div{display:flex;justify-content:space-between;padding:8px 0;border-bottom:1px solid var(--line);font-size:15px}
.lb div:last-child{border:0}
.lb b{color:var(--acc2)}
/* нижнее меню */
nav{position:fixed;left:0;right:0;bottom:0;display:flex;justify-content:center;padding:8px 10px calc(8px + env(safe-area-inset-bottom));background:linear-gradient(180deg,transparent,#0a0a18 35%);z-index:5}
nav .in{display:flex;gap:4px;width:100%;max-width:440px;background:#14142bee;border:1px solid var(--line);border-radius:22px;padding:6px;backdrop-filter:blur(10px)}
nav button{flex:1;border:0;background:none;color:var(--mut);font-size:11px;font-weight:700;padding:8px 2px;border-radius:16px;display:flex;flex-direction:column;align-items:center;gap:3px;cursor:pointer}
nav button i{font-style:normal;font-size:21px}
nav button.on{color:#fff;background:linear-gradient(135deg,#7c5cff55,#22d3ee33)}
/* кейсы */
.cases{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.case{position:relative;border-radius:20px;padding:16px 10px 14px;text-align:center;background:linear-gradient(160deg,#241f5a,#14142b);border:1px solid var(--line);cursor:pointer;overflow:hidden}
.case:active{transform:scale(.97)}
.case.free{background:linear-gradient(160deg,#0f4a3f,#14142b);border-color:#1b7a66}
.case .ce{font-size:54px;filter:drop-shadow(0 6px 14px #7c5cff88);margin-bottom:4px}
.case .cn{font-weight:800;font-size:15px}
.case .cp{margin-top:8px;display:inline-block;padding:5px 12px;border-radius:999px;background:#0008;font-weight:800;font-size:13px;color:var(--gold)}
.case.free .cp{color:#4ade80}
.case.wait{opacity:.8}
/* редкость */
.t0{--c:#94a3b8}.t1{--c:#4ade80}.t2{--c:#38bdf8}.t3{--c:#a78bfa}.t4{--c:#fb923c}.t5{--c:#f43f5e}
.pgrid{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin:10px 0}
.pz{background:#0c0c1f;border:1px solid var(--c);border-radius:14px;padding:8px 4px;text-align:center;box-shadow:inset 0 -18px 24px -18px var(--c)}
.pz .pe{font-size:30px}.pz .pn{font-size:11px;color:var(--mut);margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.pz .pv{font-size:12px;font-weight:800;color:var(--gold)}.pz .pc{font-size:11px;color:var(--c);font-weight:800}
/* модалки */
.modal{position:fixed;inset:0;background:rgba(5,5,15,.78);display:flex;align-items:center;justify-content:center;padding:14px;z-index:20;backdrop-filter:blur(4px)}
.mbox{background:linear-gradient(180deg,#1c1c3a,#12122a);border:1px solid var(--line);border-radius:22px;padding:18px;width:100%;max-width:400px;max-height:92vh;overflow:auto}
.mbox h3{margin:0 0 4px;font-size:19px}
/* рулетка */
#roul{position:relative;height:118px;overflow:hidden;border-radius:16px;background:#0c0c1f;border:1px solid var(--line);margin:12px 0}
#roul::before,#roul::after{content:'';position:absolute;top:0;bottom:0;width:60px;z-index:2;pointer-events:none}
#roul::before{left:0;background:linear-gradient(90deg,#0c0c1f,transparent)}
#roul::after{right:0;background:linear-gradient(270deg,#0c0c1f,transparent)}
#mark{position:absolute;left:50%;top:0;bottom:0;width:3px;margin-left:-1.5px;background:var(--gold);z-index:3;box-shadow:0 0 12px var(--gold)}
#track{display:flex;height:100%;align-items:center;padding-left:0;will-change:transform}
.ri{flex:0 0 88px;margin-right:4px;height:96px;border-radius:14px;border:1px solid var(--c);background:#14142b;display:flex;flex-direction:column;align-items:center;justify-content:center;box-shadow:inset 0 -22px 26px -22px var(--c)}
.ri .pe{font-size:36px}.ri .pv{font-size:12px;font-weight:800;color:var(--gold)}
.res{text-align:center}
.res .big{font-size:84px;filter:drop-shadow(0 0 26px var(--c));animation:pop .5s}
@keyframes pop{0%{transform:scale(.3);opacity:0}70%{transform:scale(1.15)}100%{transform:scale(1);opacity:1}}
.res .nm{font-size:20px;font-weight:800;color:var(--c)}
.res .vl{font-size:15px;color:var(--gold);font-weight:800;margin:4px 0 8px}
/* инвентарь */
.it{display:flex;align-items:center;gap:12px;padding:10px;border-radius:16px;background:#0c0c1f;border:1px solid var(--c);margin-bottom:10px}
.it .pe{font-size:36px}.it .nn{flex:1;min-width:0}.it .nn b{display:block;font-size:15px}.it .nn span{font-size:13px;color:var(--gold);font-weight:700}
.it .acts{display:flex;flex-direction:column;gap:6px}
/* птичка */
canvas{width:100%;max-height:calc(100vh - 24px);aspect-ratio:360/560;object-fit:contain;border-radius:20px;display:block;touch-action:none;background:#7dd3fc}
#result{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;background:rgba(10,10,24,.82);border-radius:20px;padding:16px}
#result .box{background:linear-gradient(180deg,#1c1c3a,#12122a);border:1px solid var(--line);border-radius:20px;padding:18px;width:100%;text-align:center}
.huge{font-size:38px;font-weight:900}.win{color:#4ade80}.lose{color:#fb7185}
.ref{display:flex;gap:10px;margin:10px 0}.ref div{flex:1;background:#0c0c1f;border:1px solid var(--line);border-radius:14px;padding:10px;text-align:center}
.ref b{display:block;font-size:20px;color:var(--acc2)}
#toast{position:fixed;left:50%;bottom:100px;transform:translateX(-50%);background:#000c;border:1px solid var(--line);padding:10px 16px;border-radius:12px;font-size:14px;z-index:50;opacity:0;transition:opacity .25s;pointer-events:none}
#toast.on{opacity:1}
</style></head><body>
<div id="app">
 <div class="hdr">
  <div><div class="l">Баланс</div><div class="bal"><span class="s">⭐</span> <span id="bal">0</span></div></div>
  <button class="btn green" id="btnTop">+ Пополнить</button>
 </div>

 <!-- ИГРА -->
 <section id="tab-game">
  <div id="menu">
   <div class="card">
    <h3>🐦 Птичка между колоннами</h3>
    <div class="muted">Чем дальше летишь, тем выше скорость и уже проход.</div>
    <input id="bet" type="number" inputmode="decimal" value="10">
    <div class="row" id="chips"></div>
    <div class="muted" style="margin-top:12px" id="calc"></div>
    <button class="btn green big" id="play">Играть</button>
   </div>
   <div class="card"><h3>🏆 Топ игроков</h3><div class="lb" id="top"></div>
    <div class="muted" style="margin-top:8px">Твой рекорд: <b id="best" style="color:#fff">0</b> колонн</div></div>
  </div>
  <div id="game" class="hidden" style="position:relative">
   <canvas id="cv" width="360" height="560"></canvas>
   <div id="result" class="hidden"><div class="box">
     <div class="muted">Ты прошёл колонн</div>
     <div class="huge" id="rp">0</div>
     <div style="margin:8px 0">Ставка: <b id="rb">0</b> ⭐ → выплата: <b id="rw">0</b> ⭐</div>
     <div class="huge" id="rn"></div>
     <button class="btn green big" id="again">Играть ещё</button>
     <button class="btn gray big" id="tomenu">В меню</button>
   </div></div>
  </div>
 </section>

 <!-- КЕЙСЫ -->
 <section id="tab-cases" class="hidden">
  <div class="card" style="padding:14px"><h3 style="margin:0">🎁 Кейсы</h3>
   <div class="muted">Открывай кейсы и забирай подарки. Приз можно продать за ⭐ или вывести подарком.</div></div>
  <div class="cases" id="cases"></div>
 </section>

 <!-- ИНВЕНТАРЬ -->
 <section id="tab-inv" class="hidden">
  <div class="card" style="padding:14px"><div class="row" style="justify-content:space-between;align-items:center">
   <h3 style="margin:0">🎒 Инвентарь</h3><button class="btn gold sm" id="sellAll">Продать всё</button></div></div>
  <div id="inv"></div>
 </section>

 <!-- ПРОФИЛЬ -->
 <section id="tab-prof" class="hidden">
  <div class="card">
   <h3>👥 Реферальная программа</h3>
   <div class="muted" id="refTxt"></div>
   <div class="ref"><div><b id="refCnt">0</b><span class="muted">приглашено</span></div><div><b id="refEarn">0</b><span class="muted">заработано ⭐</span></div></div>
   <div class="row"><button class="btn big" id="refShare" style="flex:1">Пригласить друга</button></div>
   <button class="btn gray big" id="refCopy">Скопировать ссылку</button>
  </div>
  <div class="card"><h3>💸 Вывод звёзд</h3><div class="muted" id="wdTxt"></div>
   <button class="btn gold big" id="btnWd">Вывести ⭐</button></div>
  <div class="card"><h3>📜 Правила</h3><div class="muted" id="rules"></div></div>
 </section>
</div>

<nav><div class="in">
 <button data-t="game" class="on"><i>🐦</i>Игра</button>
 <button data-t="cases"><i>🎁</i>Кейсы</button>
 <button data-t="inv"><i>🎒</i>Инвентарь</button>
 <button data-t="prof"><i>👤</i>Профиль</button>
</div></nav>

<!-- пополнение / вывод -->
<div id="modal" class="modal hidden"><div class="mbox">
  <h3 id="mt"></h3><input id="mi" type="number" inputmode="numeric">
  <div class="row" id="mchips"></div>
  <button class="btn green big" id="mok">Подтвердить</button>
  <button class="btn gray big" id="mcancel">Отмена</button>
</div></div>

<!-- кейс -->
<div id="cmodal" class="modal hidden"><div class="mbox">
  <div id="cm-info">
    <h3 id="cmTitle"></h3><div class="muted" id="cmSub"></div>
    <div class="pgrid" id="cmPrizes"></div>
    <button class="btn green big" id="cmOpen">Открыть</button>
    <button class="btn gray big" id="cmClose">Закрыть</button>
  </div>
  <div id="cm-spin" class="hidden">
    <h3 id="cmTitle2" style="text-align:center"></h3>
    <div id="roul"><div id="mark"></div><div id="track"></div></div>
    <div class="muted" style="text-align:center">Крутим...</div>
  </div>
  <div id="cm-res" class="hidden res">
    <div class="big" id="rsE"></div><div class="nm" id="rsN"></div><div class="vl" id="rsV"></div>
    <button class="btn gold big" id="rsSell">Продать</button>
    <button class="btn big" id="rsKeep">В инвентарь</button>
    <button class="btn green big" id="rsAgain">Открыть ещё</button>
  </div>
</div></div>
<div id="toast"></div>

<script>
const CFG=__CFG__;
const tg=window.Telegram.WebApp;tg.ready();tg.expand();
try{tg.setHeaderColor('#0a0a18');tg.setBackgroundColor('#0a0a18')}catch(e){}
if(tg.disableVerticalSwipes)tg.disableVerticalSwipes();
const $=id=>document.getElementById(id);
const show=id=>$(id).classList.remove('hidden'),hide=id=>$(id).classList.add('hidden');
const esc=s=>String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const f2=x=>String(Math.round(x*100)/100);
const pctf=x=>{let s=Number(x).toFixed(4).replace(/0+$/,'').replace(/\.$/,'');return s||'0'};
const tier=v=>v<1?0:v<10?1:v<50?2:v<250?3:v<1000?4:5;
function fmtT(s){const h=Math.floor(s/3600),m=Math.floor(s%3600/60),c=s%60;return (h?h+':':'')+String(m).padStart(h?2:1,'0')+':'+String(c).padStart(2,'0')}
let toastT=0;function toast(t){const e=$('toast');e.textContent=t;e.classList.add('on');clearTimeout(toastT);toastT=setTimeout(()=>e.classList.remove('on'),1800)}

let S={min_bet:10,max_bet:1000,pillar_pct:10,min_withdraw:50,ref_pct:10,gift_min:25},ME=null,balance=0,lastBet=10,CASES=[],curTab='game';
async function api(path,body){
  const r=await fetch('/api/'+path,{method:body!==undefined?'POST':'GET',
    headers:{'Content-Type':'application/json','X-Init-Data':tg.initData},
    body:body!==undefined?JSON.stringify(body):undefined});
  const j=await r.json().catch(()=>({}));
  if(!r.ok)throw new Error(typeof j.detail==='string'?j.detail:'Ошибка');
  return j;
}
function setBal(b){balance=b;$('bal').textContent=f2(b)}

// ---------- вкладки
function go(t){
  curTab=t;
  for(const n of ['game','cases','inv','prof']){$('tab-'+n).classList.toggle('hidden',n!==t)}
  document.querySelectorAll('nav button').forEach(b=>b.classList.toggle('on',b.dataset.t===t));
  if(t==='cases')loadCases();if(t==='inv')loadInv();if(t==='prof'||t==='game')refresh();
  window.scrollTo(0,0);
}
document.querySelectorAll('nav button').forEach(b=>b.onclick=()=>go(b.dataset.t));

// ---------- главные данные
function calc(){
  const b=parseFloat($('bet').value)||0,p=S.pillar_pct,be=Math.ceil(100/p);
  $('calc').innerHTML='Каждая колонна = <b>+'+f2(b*p/100)+' ⭐</b> ('+p+'% от ставки). Окупаемость с <b>'+be+'</b> колонн.<br>10 колонн → '+f2(b*p/10)+' ⭐, 20 колонн → '+f2(b*p/5)+' ⭐';
}
async function refresh(){
  try{
    const j=await api('me');ME=j;S=j.settings;setBal(j.balance);
    $('best').textContent=j.best;
    $('rules').innerHTML='Птичка: ставка от '+S.min_bet+' до '+S.max_bet+' ⭐, за каждую колонну — '+S.pillar_pct+'% от ставки. Врезался — игра окончена, выплата за пройденные колонны.<br>Кейсы: приз попадает в инвентарь, его можно продать или вывести подарком (от '+S.gift_min+' ⭐).<br>Вывод звёзд от '+S.min_withdraw+' ⭐.'+(j.maintenance?'<br><b>⚠️ Технические работы</b>':'');
    $('top').innerHTML=j.top.length?j.top.map((t,i)=>'<div><span>'+(i+1)+'. '+esc(t.name)+'</span><b>'+t.best+'</b></div>').join(''):'<div class="muted">Пока пусто</div>';
    $('refTxt').innerHTML='Приглашай друзей по своей ссылке — ты получаешь <b>'+S.ref_pct+'%</b> от их чистого проигрыша (выигрыши друга вычитаются). Начисляется автоматически на твой баланс.';
    $('refCnt').textContent=j.ref.count;$('refEarn').textContent=f2(j.ref.earned);
    $('wdTxt').textContent='Минимальный вывод '+S.min_withdraw+' ⭐. Заявку обработает админ.';
    calc();
  }catch(e){tg.showAlert(e.message)}
}
$('chips').innerHTML=[10,25,50,100,250].map(v=>'<div class="chip" data-v="'+v+'">'+v+'</div>').join('');
$('chips').onclick=e=>{const v=e.target.dataset.v;if(v){$('bet').value=v;calc()}};
$('bet').oninput=calc;
$('refShare').onclick=()=>{if(!ME||!ME.ref.link)return;tg.openTelegramLink('https://t.me/share/url?url='+encodeURIComponent(ME.ref.link)+'&text='+encodeURIComponent('Залетай: птичка со ставками и кейсы с подарками 🎁'))};
$('refCopy').onclick=()=>{if(!ME||!ME.ref.link)return;(navigator.clipboard?navigator.clipboard.writeText(ME.ref.link):Promise.reject()).then(()=>toast('Ссылка скопирована')).catch(()=>tg.showAlert(ME.ref.link))};

// ---------- пополнение / вывод
let mMode='';
function openModal(mode){
  mMode=mode;
  $('mt').textContent=mode==='topup'?'Пополнить баланс (⭐)':'Вывод (мин. '+S.min_withdraw+' ⭐)';
  $('mi').value=mode==='topup'?50:Math.max(S.min_withdraw,0);
  $('mchips').innerHTML=(mode==='topup'?[25,50,100,500]:[]).map(v=>'<div class="chip" data-v="'+v+'">'+v+'</div>').join('');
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
    }else{await api('withdraw',{amount:a});tg.showAlert('Заявка на вывод отправлена админу');refresh()}
  }catch(e){tg.showAlert(e.message)}
};

// ---------- кейсы
async function loadCases(){try{const j=await api('cases');CASES=j.cases;renderCases()}catch(e){tg.showAlert(e.message)}}
function renderCases(){
  $('cases').innerHTML=CASES.length?CASES.map(c=>{
    const free=c.price===0,wait=c.left>0;
    return '<div class="case '+(free?'free ':'')+(wait?'wait':'')+'" data-id="'+c.id+'"><div class="ce">'+esc(c.emoji)+'</div><div class="cn">'+esc(c.name)+'</div><div class="cp">'+(wait?'⏳ '+fmtT(c.left):free?'БЕСПЛАТНО':'⭐ '+f2(c.price))+'</div></div>'}).join(''):'<div class="muted">Кейсов пока нет</div>';
}
$('cases').onclick=e=>{const el=e.target.closest('.case');if(el)openCase(+el.dataset.id)};
setInterval(()=>{let ch=false;CASES.forEach(c=>{if(c.left>0){c.left--;ch=true}});if(ch&&curTab==='cases')renderCases();if(ch&&!$('cmodal').classList.contains('hidden'))updOpenBtn()},1000);

let cur=null;
function updOpenBtn(){
  if(!cur)return;const b=$('cmOpen');
  if(cur.left>0){b.textContent='⏳ Доступен через '+fmtT(cur.left);b.disabled=true}
  else{b.textContent=cur.price===0?'Открыть бесплатно':'Открыть за ⭐ '+f2(cur.price);b.disabled=false}
}
function openCase(id){
  cur=CASES.find(x=>x.id===id);if(!cur)return;
  $('cmTitle').textContent=cur.emoji+' '+cur.name;
  $('cmSub').textContent=cur.price===0?'Бесплатный кейс'+(cur.cooldown_h?' · раз в '+cur.cooldown_h+' ч':''):'Шансы призов указаны ниже';
  $('cmPrizes').innerHTML=cur.prizes.map(p=>'<div class="pz t'+tier(p.value)+'"><div class="pe">'+esc(p.emoji)+'</div><div class="pn">'+esc(p.name)+'</div><div class="pv">⭐ '+f2(p.value)+'</div><div class="pc">'+pctf(p.pct)+'%</div></div>').join('');
  updOpenBtn();
  hide('cm-spin');hide('cm-res');show('cm-info');show('cmodal');
}
$('cmClose').onclick=()=>hide('cmodal');
$('cmodal').onclick=e=>{if(e.target.id==='cmodal'&&!$('cm-spin').offsetParent)hide('cmodal')};
function pickVisual(c){
  const w=c.prizes.map(p=>Math.max(p.pct,4));let r=Math.random()*w.reduce((a,b)=>a+b,0);
  for(let i=0;i<w.length;i++){r-=w[i];if(r<=0)return c.prizes[i]}return c.prizes[0];
}
let lastRes=null;
$('cmOpen').onclick=doOpen;$('rsAgain').onclick=()=>{hide('cm-res');openCase(cur.id)};
async function doOpen(){
  if(!cur)return;const c=cur;$('cmOpen').disabled=true;
  try{
    const j=await api('case/open',{case_id:c.id});
    setBal(j.balance);lastRes=j;c.left=j.left;
    $('cmTitle2').textContent=c.emoji+' '+c.name;
    hide('cm-info');hide('cm-res');show('cm-spin');
    const N=50,IDX=42,items=[];
    for(let i=0;i<N;i++)items.push(i===IDX?j.prize:pickVisual(c));
    const tr=$('track');tr.style.transition='none';tr.style.transform='translateX(0)';
    tr.innerHTML=items.map(p=>'<div class="ri t'+tier(p.value)+'"><div class="pe">'+esc(p.emoji)+'</div><div class="pv">'+f2(p.value)+'</div></div>').join('');
    void tr.offsetWidth;
    const W=$('roul').clientWidth,IW=92,target=IDX*IW+44-W/2+(Math.random()*40-20);
    tr.style.transition='transform 5.6s cubic-bezier(.12,.72,.1,1)';
    tr.style.transform='translateX('+(-target)+'px)';
    try{tg.HapticFeedback.impactOccurred('light')}catch(e){}
    setTimeout(()=>showRes(j),5800);
  }catch(e){tg.showAlert(e.message);updOpenBtn()}
}
function showRes(j){
  const p=j.prize,t=tier(p.value);
  const box=$('cm-res');box.className='res t'+t;
  $('rsE').textContent=p.emoji;$('rsN').textContent=p.name;$('rsV').textContent='⭐ '+f2(p.value);
  $('rsSell').textContent='Продать за ⭐ '+f2(p.value);$('rsSell').disabled=false;
  $('rsAgain').style.display=(cur&&cur.left<=0)?'':'none';
  hide('cm-spin');show('cm-res');
  try{tg.HapticFeedback.notificationOccurred('success')}catch(e){}
}
$('rsSell').onclick=async()=>{
  try{const j=await api('inv/sell',{inv_id:lastRes.inv_id});setBal(j.balance);toast('Продано');hide('cmodal');loadCases()}catch(e){tg.showAlert(e.message)}
};
$('rsKeep').onclick=()=>{hide('cmodal');loadCases();toast('Приз в инвентаре')};

// ---------- инвентарь
async function loadInv(){try{const j=await api('inv');renderInv(j.items)}catch(e){tg.showAlert(e.message)}}
function renderInv(items){
  $('inv').innerHTML=items.length?items.map(i=>{
    const pend=i.status==='pending',can=i.value>=S.gift_min;
    return '<div class="it t'+tier(i.value)+'"><div class="pe">'+esc(i.emoji)+'</div><div class="nn"><b>'+esc(i.name)+'</b><span>⭐ '+f2(i.value)+'</span></div><div class="acts">'+
      (pend?'<span class="muted">⏳ ждёт выдачи</span>':'<button class="btn gold sm" data-s="'+i.id+'">Продать</button>'+(can?'<button class="btn sm gray" data-w="'+i.id+'">Вывести подарком</button>':''))+'</div></div>'}).join(''):'<div class="card muted">Пока пусто. Открой кейс 🎁</div>';
}
$('inv').onclick=async e=>{
  const s=e.target.dataset.s,w=e.target.dataset.w;
  try{
    if(s){const j=await api('inv/sell',{inv_id:+s});setBal(j.balance);toast('Продано');loadInv()}
    if(w){await api('inv/withdraw',{inv_id:+w});tg.showAlert('Запрос отправлен админу, он выдаст подарок');loadInv()}
  }catch(er){tg.showAlert(er.message)}
};
$('sellAll').onclick=async()=>{
  try{const j=await api('inv/sell_all',{});setBal(j.balance);toast('Продано на ⭐ '+f2(j.sold));loadInv()}catch(e){tg.showAlert(e.message)}
};

// ---------- птичка
const cv=$('cv'),ctx=cv.getContext('2d');
const W=360,H=560,GROUND=60,BX=90,R=14,PW=60,SPACING=CFG.spacing,GRAV=1500,FLAP=-430,DT=1/120;
let st=null,raf=0,last=0,acc=0;
const speedAt=s=>Math.min(CFG.speedMax,CFG.speedBase+CFG.speedStep*s);
const gapFor=k=>Math.max(CFG.gapMin,CFG.gapBase-CFG.gapStep*(k-1));
function mkPipe(x,k){const gap=gapFor(k);return{x:x,gap:gap,top:80+Math.random()*(H-GROUND-gap-160),passed:false}}
function startGame(id,bet){
  lastBet=bet;
  st={id:id,bet:bet,y:H/2-40,vy:0,t:0,scroll:0,pipes:[0,1,2,3].map(i=>mkPipe(W+100+i*SPACING,i+1)),nextIdx:5,score:0,started:false,over:false,
    clouds:[0,1,2,3].map(i=>({x:i*110,y:50+Math.random()*200,s:.6+Math.random()*.8})),parts:[]};
  hide('menu');hide('result');show('game');document.body.classList.add('playing');
  last=0;acc=0;cancelAnimationFrame(raf);raf=requestAnimationFrame(loop);
}
function flap(){if(!st||st.over)return;st.started=true;st.vy=FLAP}
cv.addEventListener('pointerdown',e=>{e.preventDefault();flap()});
document.addEventListener('keydown',e=>{if(e.code==='Space'){e.preventDefault();flap()}});
function burst(x,y){for(let i=0;i<10;i++)st.parts.push({x:x,y:y,vx:(Math.random()-.5)*200,vy:(Math.random()-.8)*200,l:.6})}
function step(dt){
  st.t+=dt;
  for(const c of st.clouds){c.x-=(st.started?speedAt(st.score):30)*dt*.25*c.s;if(c.x<-90){c.x=W+60;c.y=40+Math.random()*220}}
  for(const q of st.parts){q.x+=q.vx*dt;q.y+=q.vy*dt;q.vy+=400*dt;q.l-=dt}
  st.parts=st.parts.filter(q=>q.l>0);
  if(!st.started){st.y=H/2-40+Math.sin(st.t*5)*8;return}
  st.vy+=GRAV*dt;st.y+=st.vy*dt;
  const sp=speedAt(st.score);st.scroll+=sp*dt;
  for(const p of st.pipes)p.x-=sp*dt;
  if(st.pipes[0].x<-PW){st.pipes.shift();st.pipes.push(mkPipe(st.pipes[st.pipes.length-1].x+SPACING,st.nextIdx++))}
  for(const p of st.pipes){
    if(!p.passed&&p.x+PW<BX-R){p.passed=true;st.score++;burst(BX,st.y);try{tg.HapticFeedback.impactOccurred('soft')}catch(e){}}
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
function cloud(c){ctx.fillStyle='rgba(255,255,255,.75)';ctx.beginPath();const s=c.s*22;ctx.arc(c.x,c.y,s,0,7);ctx.arc(c.x+s,c.y+4,s*.8,0,7);ctx.arc(c.x-s,c.y+6,s*.7,0,7);ctx.arc(c.x+s*.2,c.y-s*.5,s*.8,0,7);ctx.fill()}
function draw(){
  const g=ctx.createLinearGradient(0,0,0,H);g.addColorStop(0,'#1e1b4b');g.addColorStop(.55,'#6d28d9');g.addColorStop(1,'#f9a8d4');
  ctx.fillStyle=g;ctx.fillRect(0,0,W,H);
  for(const c of st.clouds)cloud(c);
  for(const p of st.pipes){
    const pg=ctx.createLinearGradient(p.x,0,p.x+PW,0);pg.addColorStop(0,'#15803d');pg.addColorStop(.45,'#4ade80');pg.addColorStop(1,'#166534');
    ctx.fillStyle=pg;ctx.fillRect(p.x,0,PW,p.top);ctx.fillRect(p.x,p.top+p.gap,PW,H);
    const cg=ctx.createLinearGradient(p.x-4,0,p.x+PW+4,0);cg.addColorStop(0,'#166534');cg.addColorStop(.45,'#86efac');cg.addColorStop(1,'#14532d');
    ctx.fillStyle=cg;ctx.fillRect(p.x-4,p.top-24,PW+8,24);ctx.fillRect(p.x-4,p.top+p.gap,PW+8,24);
    ctx.strokeStyle='rgba(0,0,0,.35)';ctx.lineWidth=2;ctx.strokeRect(p.x-4,p.top-24,PW+8,24);ctx.strokeRect(p.x-4,p.top+p.gap,PW+8,24);
  }
  ctx.fillStyle='#7c2d12';ctx.fillRect(0,H-GROUND,W,GROUND);
  ctx.fillStyle='#65a30d';ctx.fillRect(0,H-GROUND,W,12);
  ctx.fillStyle='#4d7c0f';const off=-(st.scroll%24);for(let x=off;x<W;x+=24){ctx.beginPath();ctx.moveTo(x,H-GROUND);ctx.lineTo(x+12,H-GROUND);ctx.lineTo(x+4,H-GROUND+12);ctx.lineTo(x-8,H-GROUND+12);ctx.fill()}
  for(const q of st.parts){ctx.globalAlpha=Math.max(0,q.l/.6);ctx.fillStyle='#fde047';ctx.beginPath();ctx.arc(q.x,q.y,3,0,7);ctx.fill()}ctx.globalAlpha=1;
  ctx.save();ctx.translate(BX,st.y);ctx.rotate(Math.max(-0.5,Math.min(1.2,st.vy/700)));
  const bg=ctx.createRadialGradient(-4,-5,2,0,0,R+2);bg.addColorStop(0,'#fef08a');bg.addColorStop(1,'#f59e0b');
  ctx.fillStyle=bg;ctx.beginPath();ctx.arc(0,0,R,0,7);ctx.fill();
  const wing=Math.sin(st.t*(st.started?24:9))*5;
  ctx.fillStyle='#f97316';ctx.beginPath();ctx.ellipse(-4,3+wing/2,8,5+Math.abs(wing)/2,-.3,0,7);ctx.fill();
  ctx.fillStyle='#fb923c';ctx.beginPath();ctx.moveTo(R-2,-2);ctx.lineTo(R+10,2);ctx.lineTo(R-2,6);ctx.fill();
  ctx.fillStyle='#fff';ctx.beginPath();ctx.arc(5,-5,5,0,7);ctx.fill();
  ctx.fillStyle='#000';ctx.beginPath();ctx.arc(7,-5,2.2,0,7);ctx.fill();
  ctx.restore();
  ctx.textAlign='center';ctx.fillStyle='#fff';ctx.strokeStyle='rgba(0,0,0,.55)';ctx.lineWidth=5;
  ctx.font='bold 54px sans-serif';ctx.strokeText(st.score,W/2,70);ctx.fillText(st.score,W/2,70);
  ctx.font='bold 20px sans-serif';
  const w='⭐ '+f2(st.bet*st.score*S.pillar_pct/100);
  ctx.strokeText(w,W/2,100);ctx.fillText(w,W/2,100);
  ctx.font='bold 15px sans-serif';
  const sx='Скорость ×'+(speedAt(st.score)/CFG.speedBase).toFixed(1);
  ctx.strokeText(sx,W/2,124);ctx.fillText(sx,W/2,124);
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
    $('rn').className='huge '+(net>=0?'win':'lose');
  }catch(e){tg.showAlert(e.message)}
  show('result');
}
$('again').onclick=async()=>{
  try{const j=await api('start',{bet:lastBet});setBal(j.balance);startGame(j.game_id,lastBet)}
  catch(e){tg.showAlert(e.message)}
};
$('tomenu').onclick=()=>{st=null;hide('game');show('menu');document.body.classList.remove('playing');refresh()};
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
