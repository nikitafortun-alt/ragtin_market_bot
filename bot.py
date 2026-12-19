import asyncio
import io
import sqlite3
import time
import httpx
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import mplfinance as mpf
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta

from aiogram import Bot, Dispatcher, types
from aiogram.filters import Command
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.client.default import DefaultBotProperties

import os
TOKEN = "9224941606:AAGvwkwQFAQf2qfZlJO5n3MEzJYtduNtsk4"

MOEX_BASE = "https://iss.moex.com/iss"
CBR_URL = "https://www.cbr.ru/scripts/XML_daily.asp"
COINGECKO_URL = "https://api.coingecko.com/api/v3/simple/price"
YAHOO_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"
NEWS_RSS = "https://www.rbc.ru/rss/news.rss"
HEADERS = {"User-Agent": "Mozilla/5.0 (RAGTIN bot)"}
TIMEOUT = 30
START_USDT = 60000.0
MSK = timezone(timedelta(hours=3))

CRYPTO_IDS = {
    "BTC": "bitcoin", "ETH": "ethereum", "TON": "the-open-network",
    "SOL": "solana", "BNB": "binancecoin", "XRP": "ripple",
    "DOGE": "dogecoin", "ADA": "cardano", "USDT": "tether",
}
US_TOP = ["AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "TSLA", "BRK-B", "AVGO", "JPM", "V", "UNH"]

TIMEZONES = [
    ("🇷🇺 Москва", 3), ("🇬🇧 Лондон", 0), ("🇺🇸 Нью-Йорк", -5),
    ("🇺🇸 Лос-Анджелес", -8), ("🇯🇵 Токио", 9), ("🇨🇳 Пекин", 8),
    ("🇩🇪 Берлин", 1), ("🇫🇷 Париж", 1), ("🇦🇪 Дубай", 4),
    ("🇸🇬 Сингапур", 8), ("🇦🇺 Сидней", 10), ("🇮🇳 Дели", 5),
    ("🇧🇷 Сан-Паулу", -3), ("🇰🇿 Алматы", 5), ("🇹🇷 Стамбул", 3),
]

bot = Bot(token=TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
dp = Dispatcher()
last_msg: dict[int, int] = {}
last_user_msg: dict[int, int] = {}


# ================== БАЗА ==================
def db():
    conn = sqlite3.connect("game.db")
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = db()
    c = conn.cursor()
    c.execute("""CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY, username TEXT, created_at INTEGER)""")
    c.execute("""CREATE TABLE IF NOT EXISTS balances (
        user_id INTEGER PRIMARY KEY, usdt REAL, start_usdt REAL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS positions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER, symbol TEXT, qty REAL, buy_price REAL, created_at INTEGER)""")
    c.execute("""CREATE TABLE IF NOT EXISTS trades (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER, symbol TEXT, side TEXT, qty REAL, price REAL, created_at INTEGER)""")
    c.execute("""CREATE TABLE IF NOT EXISTS orders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER, symbol TEXT, side TEXT, kind TEXT,
        target_price REAL, qty REAL, percent REAL, active INTEGER DEFAULT 1, created_at INTEGER)""")
    c.execute("""CREATE TABLE IF NOT EXISTS daily_pnl (
        user_id INTEGER, date TEXT, start_value REAL, PRIMARY KEY (user_id, date))""")
    conn.commit()
    conn.close()


def ensure_user(user_id: int, username: str = ""):
    conn = db()
    conn.execute("INSERT OR IGNORE INTO users (user_id, username, created_at) VALUES (?,?,?)",
                 (user_id, username, int(time.time())))
    conn.execute("INSERT OR IGNORE INTO balances (user_id, usdt, start_usdt) VALUES (?,?,?)",
                 (user_id, START_USDT, START_USDT))
    conn.commit()
    conn.close()


def get_balance(user_id: int):
    conn = db()
    row = conn.execute("SELECT * FROM balances WHERE user_id=?", (user_id,)).fetchone()
    conn.close()
    return row


def update_usdt(user_id: int, delta: float):
    conn = db()
    conn.execute("UPDATE balances SET usdt = usdt + ? WHERE user_id=?", (delta, user_id))
    conn.commit()
    conn.close()


def add_position(user_id: int, symbol: str, qty: float, price: float):
    conn = db()
    conn.execute("INSERT INTO positions (user_id, symbol, qty, buy_price, created_at) VALUES (?,?,?,?,?)",
                 (user_id, symbol, qty, price, int(time.time())))
    conn.commit()
    conn.close()


def get_position_summary(user_id: int):
    conn = db()
    rows = conn.execute("""
        SELECT symbol, SUM(qty) as qty, SUM(qty*buy_price) as cost
        FROM positions WHERE user_id=? GROUP BY symbol
    """, (user_id,)).fetchall()
    conn.close()
    return rows


def sell_position(user_id: int, symbol: str, qty: float):
    conn = db()
    rows = conn.execute("SELECT * FROM positions WHERE user_id=? AND symbol=? ORDER BY id ASC",
                        (user_id, symbol)).fetchall()
    left = qty
    for r in rows:
        if left <= 0:
            break
        if r["qty"] <= left:
            conn.execute("DELETE FROM positions WHERE id=?", (r["id"],))
            left -= r["qty"]
        else:
            conn.execute("UPDATE positions SET qty=? WHERE id=?", (r["qty"] - left, r["id"]))
            left = 0
    conn.commit()
    conn.close()


def add_trade(user_id: int, symbol: str, side: str, qty: float, price: float):
    conn = db()
    conn.execute("INSERT INTO trades (user_id, symbol, side, qty, price, created_at) VALUES (?,?,?,?,?,?)",
                 (user_id, symbol, side, qty, price, int(time.time())))
    conn.commit()
    conn.close()


def get_trades(user_id: int, limit: int = 20):
    conn = db()
    rows = conn.execute("SELECT * FROM trades WHERE user_id=? ORDER BY id DESC LIMIT ?",
                        (user_id, limit)).fetchall()
    conn.close()
    return rows


def get_trades_today(user_id: int):
    conn = db()
    today_start = int(datetime.now(MSK).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    rows = conn.execute("SELECT * FROM trades WHERE user_id=? AND created_at>=? ORDER BY id DESC",
                        (user_id, today_start)).fetchall()
    conn.close()
    return rows


def reset_game(user_id: int):
    conn = db()
    conn.execute("DELETE FROM positions WHERE user_id=?", (user_id,))
    conn.execute("DELETE FROM trades WHERE user_id=?", (user_id,))
    conn.execute("DELETE FROM orders WHERE user_id=?", (user_id,))
    conn.execute("DELETE FROM daily_pnl WHERE user_id=?", (user_id,))
    conn.execute("UPDATE balances SET usdt=?, start_usdt=? WHERE user_id=?",
                 (START_USDT, START_USDT, user_id))
    conn.commit()
    conn.close()


def add_order(user_id: int, symbol: str, side: str, kind: str, target: float = 0, qty: float = 0, percent: float = 0):
    conn = db()
    conn.execute("""INSERT INTO orders (user_id, symbol, side, kind, target_price, qty, percent, created_at)
                    VALUES (?,?,?,?,?,?,?,?)""",
                 (user_id, symbol, side, kind, target, qty, percent, int(time.time())))
    conn.commit()
    conn.close()


def get_active_orders(user_id: int = None):
    conn = db()
    if user_id:
        rows = conn.execute("SELECT * FROM orders WHERE user_id=? AND active=1", (user_id,)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM orders WHERE active=1").fetchall()
    conn.close()
    return rows


def close_order(order_id: int):
    conn = db()
    conn.execute("UPDATE orders SET active=0 WHERE id=?", (order_id,))
    conn.commit()
    conn.close()


def get_daily_start(user_id: int):
    today = datetime.now(MSK).strftime("%Y-%m-%d")
    conn = db()
    row = conn.execute("SELECT * FROM daily_pnl WHERE user_id=? AND date=?", (user_id, today)).fetchone()
    conn.close()
    return row


def set_daily_start(user_id: int, value: float):
    today = datetime.now(MSK).strftime("%Y-%m-%d")
    conn = db()
    conn.execute("INSERT OR REPLACE INTO daily_pnl (user_id, date, start_value) VALUES (?,?,?)",
                 (user_id, today, value))
    conn.commit()
    conn.close()


# ================== СЕТЬ ==================
def http_client():
    return httpx.AsyncClient(timeout=TIMEOUT, headers=HEADERS, verify=False)


async def delete_prev(user_id: int):
    mid = last_msg.get(user_id)
    if mid:
        try:
            await bot.delete_message(chat_id=user_id, message_id=mid)
        except Exception:
            pass
        last_msg.pop(user_id, None)


async def delete_user_prev(user_id: int):
    mid = last_user_msg.get(user_id)
    if mid:
        try:
            await bot.delete_message(chat_id=user_id, message_id=mid)
        except Exception:
            pass
        last_user_msg.pop(user_id, None)


async def send_new(message: types.Message, text: str, reply_markup=None):
    uid = message.from_user.id
    await delete_prev(uid)
    await delete_user_prev(uid)
    sent = await message.answer(text, reply_markup=reply_markup)
    last_msg[uid] = sent.message_id
    return sent


# ================== КЛАВИАТУРЫ ==================
def main_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📈 Акции", callback_data="menu_stocks")],
        [InlineKeyboardButton(text="🪙 Криптовалюты", callback_data="menu_crypto")],
        [InlineKeyboardButton(text="💱 Валюты", callback_data="menu_fx")],
        [InlineKeyboardButton(text="🎮 Демо-игра", callback_data="menu_game")],
        [InlineKeyboardButton(text="🕒 Часовые пояса", callback_data="menu_tz")],
        [InlineKeyboardButton(text="📰 Новости", callback_data="menu_news")],
        [InlineKeyboardButton(text="ℹ️ Помощь", callback_data="menu_help")],
    ])


def stocks_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🇷🇺 Акции MOEX", callback_data="stocks_moex")],
        [InlineKeyboardButton(text="🇺🇸 Акции США", callback_data="stocks_us")],
        [InlineKeyboardButton(text="📊 Топ роста/падения", callback_data="stocks_top")],
        [InlineKeyboardButton(text="🔍 Поиск по тикеру", callback_data="stocks_search")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="menu_back")],
    ])


def moex_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="SBER", callback_data="stock_SBER")],
        [InlineKeyboardButton(text="GAZP", callback_data="stock_GAZP")],
        [InlineKeyboardButton(text="LKOH", callback_data="stock_LKOH")],
        [InlineKeyboardButton(text="YNDX", callback_data="stock_YNDX")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="menu_stocks")],
    ])


def us_kb():
    rows = [[InlineKeyboardButton(text=t, callback_data=f"stock_{t}")] for t in US_TOP]
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="menu_stocks")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def crypto_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="BTC", callback_data="crypto_BTC")],
        [InlineKeyboardButton(text="ETH", callback_data="crypto_ETH")],
        [InlineKeyboardButton(text="TON", callback_data="crypto_TON")],
        [InlineKeyboardButton(text="SOL", callback_data="crypto_SOL")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="menu_back")],
    ])


def fx_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="USD", callback_data="fx_USD")],
        [InlineKeyboardButton(text="EUR", callback_data="fx_EUR")],
        [InlineKeyboardButton(text="USDT", callback_data="fx_USDT")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="menu_back")],
    ])


def game_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💰 Баланс", callback_data="game_balance")],
        [InlineKeyboardButton(text="📊 Портфель", callback_data="game_portfolio")],
        [InlineKeyboardButton(text="🛒 Купить", callback_data="game_buy")],
        [InlineKeyboardButton(text="💸 Продать", callback_data="game_sell")],
        [InlineKeyboardButton(text="📋 Ордера", callback_data="game_orders")],
        [InlineKeyboardButton(text="🕘 История", callback_data="game_history")],
        [InlineKeyboardButton(text="🔄 Сбросить", callback_data="game_reset")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="menu_back")],
    ])


def game_buy_kb():
    rows = [[InlineKeyboardButton(text=s, callback_data=f"buy_{s}")] for s in CRYPTO_IDS if s != "USDT"]
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="menu_game")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def game_sell_kb():
    rows = [[InlineKeyboardButton(text=s, callback_data=f"sell_{s}")] for s in CRYPTO_IDS if s != "USDT"]
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="menu_game")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def tz_kb():
    rows = []
    for name, offset in TIMEZONES:
        rows.append([InlineKeyboardButton(text=name, callback_data=f"tz_{offset}")])
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="menu_back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ================== ДАННЫЕ ==================
async def moex_quote(ticker: str):
    url = f"{MOEX_BASE}/engines/stock/markets/shares/boards/TQBR/securities/{ticker}.json"
    try:
        async with http_client() as c:
            r = await c.get(url, params={"iss.meta": "off"})
            data = r.json()
    except Exception as e:
        print("MOEX error:", e)
        return None
    cols = data.get("marketdata", {}).get("columns", [])
    rows = data.get("marketdata", {}).get("data", [])
    if not rows:
        return None
    row = dict(zip(cols, rows[0]))
    price = row.get("LAST") or row.get("MARKETPRICE") or row.get("LCLOSEPRICE")
    if price is None:
        return None
    return {"ticker": ticker.upper(), "price": float(price), "change": row.get("LASTTOPREVPRICE"),
            "volume": row.get("VALTODAY"), "high": row.get("HIGH"), "low": row.get("LOW"), "currency": "₽"}


async def moex_top(limit: int = 10):
    url = f"{MOEX_BASE}/engines/stock/markets/shares/boards/TQBR/securities.json"
    try:
        async with http_client() as c:
            r = await c.get(url, params={"iss.meta": "off"})
            data = r.json()
    except Exception as e:
        print("MOEX top error:", e)
        return [], []
    cols = data.get("marketdata", {}).get("columns", [])
    rows = data.get("marketdata", {}).get("data", [])
    items = []
    for row in rows:
        d = dict(zip(cols, row))
        chg = d.get("LASTTOPREVPRICE")
        price = d.get("LAST")
        if chg is not None and price is not None:
            items.append((d.get("SECID"), float(chg), float(price)))
    items.sort(key=lambda x: x[1], reverse=True)
    return items[:limit], items[-limit:][::-1]


async def moex_candles(ticker: str, days: int = 30):
    url = f"{MOEX_BASE}/engines/stock/markets/shares/boards/TQBR/securities/{ticker}/candles.json"
    try:
        async with http_client() as c:
            r = await c.get(url, params={"interval": 24, "iss.meta": "off"})
            data = r.json()
    except Exception as e:
        print("MOEX candles error:", e)
        return []
    cols = data.get("candles", {}).get("columns", [])
    rows = data.get("candles", {}).get("data", [])
    return [dict(zip(cols, row)) for row in rows[-days:]] if rows else []


async def yahoo_quote(ticker: str):
    url = YAHOO_URL.format(ticker=ticker)
    try:
        async with http_client() as c:
            r = await c.get(url, params={"range": "1d", "interval": "1d"})
            data = r.json()
    except Exception as e:
        print("Yahoo error:", e)
        return None
    try:
        res = data["chart"]["result"][0]
        meta = res["meta"]
        price = meta.get("regularMarketPrice")
        prev = meta.get("chartPreviousClose") or meta.get("previousClose")
        if price is None:
            return None
        chg = (price - prev) / prev * 100 if prev else None
        return {"ticker": ticker.upper(), "price": float(price), "change": chg,
                "volume": meta.get("regularMarketVolume"), "high": meta.get("regularMarketDayHigh"),
                "low": meta.get("regularMarketDayLow"), "currency": "$"}
    except Exception as e:
        print("Yahoo parse error:", e)
        return None


async def yahoo_candles(ticker: str, days: int = 30):
    url = YAHOO_URL.format(ticker=ticker)
    try:
        async with http_client() as c:
            r = await c.get(url, params={"range": f"{days}d", "interval": "1d"})
            data = r.json()
    except Exception as e:
        print("Yahoo candles error:", e)
        return []
    try:
        res = data["chart"]["result"][0]
        ts = res["timestamp"]
        q = res["indicators"]["quote"][0]
        rows = []
        for i, t in enumerate(ts):
            rows.append({"begin": pd.to_datetime(t, unit="s").isoformat(),
                         "open": q["open"][i], "high": q["high"][i],
                         "low": q["low"][i], "close": q["close"][i], "volume": q["volume"][i]})
        return [r for r in rows if r["close"] is not None]
    except Exception as e:
        print("Yahoo candles parse error:", e)
        return []


async def cbr_rates():
    try:
        async with http_client() as c:
            r = await c.get(CBR_URL)
            r.raise_for_status()
    except Exception as e:
        print("CBR error:", e)
        return {}
    root = ET.fromstring(r.content)
    rates = {}
    for v in root.findall("Valute"):
        code = v.findtext("CharCode")
        nom = int(v.findtext("Nominal") or 1)
        val = v.findtext("Value", "0").replace(",", ".")
        rates[code] = float(val) / nom
    return rates


async def crypto_prices(symbols):
    ids = [CRYPTO_IDS[s] for s in symbols if s in CRYPTO_IDS]
    if not ids:
        return {}
    params = {"ids": ",".join(ids), "vs_currencies": "usd,rub", "include_24hr_change": "true"}
    try:
        async with http_client() as c:
            r = await c.get(COINGECKO_URL, params=params)
            data = r.json()
    except Exception as e:
        print("CoinGecko error:", e)
        return {}
    out = {}
    for s in symbols:
        cid = CRYPTO_IDS.get(s)
        if cid and cid in data:
            d = data[cid]
            out[s] = {"usd": d.get("usd"), "rub": d.get("rub"), "change": d.get("usd_24h_change")}
    return out


async def fetch_news(limit: int = 5):
    try:
        async with http_client() as c:
            r = await c.get(NEWS_RSS)
            r.raise_for_status()
    except Exception as e:
        print("News error:", e)
        return []
    try:
        root = ET.fromstring(r.content)
        items = root.findall(".//item")[:limit]
        news = []
        for it in items:
            title = it.findtext("title") or ""
            link = it.findtext("link") or ""
            pub = it.findtext("pubDate") or ""
            news.append((title, link, pub))
        return news
    except Exception as e:
        print("News parse error:", e)
        return []


# ================== ФОРМАТИРОВАНИЕ ==================
def fmt_change(ch):
    if ch is None:
        return "—"
    return f"{'🟢' if ch >= 0 else '🔴'} <b>{ch:+.2f}%</b>"


def msk_time(ts: int):
    return datetime.fromtimestamp(ts, MSK).strftime("%d.%m %H:%M МСК")


async def build_stock(ticker: str):
    data = await yahoo_quote(ticker) if ticker.upper() in [x.upper() for x in US_TOP] else await moex_quote(ticker)
    if not data:
        data = await yahoo_quote(ticker) or await moex_quote(ticker)
    if not data:
        return f"❌ Не удалось получить данные по <b>{ticker}</b>"
    cur = data.get("currency", "₽")
    emoji = "🟢" if (data.get("change") or 0) >= 0 else "🔴"
    return (f"{emoji} <b>{data['ticker']}</b>\n━━━━━━━━━━━━━━━\n"
            f"💰 Цена: <b>{data['price']:.2f} {cur}</b>\n"
            f"📊 Изм.: {fmt_change(data.get('change'))}\n"
            f"📦 Объём: {data.get('volume') or '—'}\n"
            f"⬆️ High: {data.get('high') or '—'} {cur}\n"
            f"⬇️ Low: {data.get('low') or '—'} {cur}")


async def build_crypto(sym: str):
    data = await crypto_prices([sym])
    if not data or sym not in data:
        return f"❌ Не удалось получить данные по <b>{sym}</b>"
    d = data[sym]
    emoji = "🟢" if (d.get("change") or 0) >= 0 else "🔴"
    lines = [f"{emoji} <b>{sym}</b>", "━━━━━━━━━━━━━━━"]
    if d.get("usd") is not None:
        lines.append(f"💵 USD: <b>${d['usd']:,.2f}</b>")
    if d.get("rub") is not None:
        lines.append(f"🇷🇺 RUB: <b>{d['rub']:,.0f}</b> ₽")
    lines.append(f"📊 24ч: {fmt_change(d.get('change'))}")
    return "\n".join(lines)


async def build_fx(code: str):
    if code == "USDT":
        data = await crypto_prices(["USDT"])
        if not data or "USDT" not in data:
            return "❌ Не удалось получить курс USDT"
        d = data["USDT"]
        return f"🪙 <b>USDT</b>\n━━━━━━━━━━━━━━━\n💵 USD: <b>${d.get('usd', 0):,.2f}</b>\n🇷🇺 RUB: <b>{d.get('rub', 0):,.2f}</b> ₽"
    rates = await cbr_rates()
    if not rates or code not in rates:
        return f"❌ Не удалось получить курс {code}"
    return f"💱 <b>{code}/RUB</b>\n━━━━━━━━━━━━━━━\n💰 Курс: <b>{rates[code]:.2f}</b> ₽"


# ================== ДЕМО-ИГРА ==================
async def game_balance_text(uid: int):
    ensure_user(uid)
    b = get_balance(uid)
    positions = get_position_summary(uid)
    total_crypto = 0.0
    if positions:
        syms = [p["symbol"] for p in positions]
        prices = await crypto_prices(syms)
        for p in positions:
            if p["symbol"] in prices and prices[p["symbol"]]["usd"]:
                total_crypto += p["qty"] * prices[p["symbol"]]["usd"]
    total = b["usdt"] + total_crypto
    pnl = total - b["start_usdt"]
    pnl_pct = (pnl / b["start_usdt"] * 100) if b["start_usdt"] else 0
    emoji = "🟢" if pnl >= 0 else "🔴"
    return (f"💰 <b>Твой счёт</b>\n━━━━━━━━━━━━━━━\n"
            f"💵 Свободно: <b>${b['usdt']:,.2f}</b>\n"
            f"🪙 В монетах: <b>${total_crypto:,.2f}</b>\n"
            f"💼 <b>Итого: ${total:,.2f}</b>\n"
            f"{emoji} P/L: <b>{pnl:+,.2f}$</b> ({pnl_pct:+.2f}%)\n"
            f"━━━━━━━━━━━━━━━\n"
            f"Старт: ${b['start_usdt']:,.2f}")


async def game_portfolio_text(uid: int):
    ensure_user(uid)
    positions = get_position_summary(uid)
    if not positions:
        return "📊 <b>Портфель пуст</b>\nКупи монету: <code>/buy BTC 0.01</code>"
    syms = [p["symbol"] for p in positions]
    prices = await crypto_prices(syms)
    lines = ["📊 <b>Твой портфель</b>\n━━━━━━━━━━━━━━━"]
    total_cost = 0.0
    total_val = 0.0
    for p in positions:
        sym = p["symbol"]
        qty = p["qty"]
        cost = p["cost"]
        avg = cost / qty if qty else 0
        cur = prices.get(sym, {}).get("usd") or avg
        val = qty * cur
        pnl = val - cost
        pnl_pct = (pnl / cost * 100) if cost else 0
        total_cost += cost
        total_val += val
        emoji = "🟢" if pnl >= 0 else "🔴"
        lines.append(f"{emoji} <b>{sym}</b>: {qty:.6f}\n   Средняя: ${avg:,.2f} | Текущая: ${cur:,.2f}\n   P/L: {pnl:+,.2f}$ ({pnl_pct:+.2f}%)")
    total_pnl = total_val - total_cost
    total_pct = (total_pnl / total_cost * 100) if total_cost else 0
    lines.append(f"━━━━━━━━━━━━━━━\n💼 Стоимость: <b>${total_val:,.2f}</b>\n{'🟢' if total_pnl >= 0 else '🔴'} P/L: <b>{total_pnl:+,.2f}$</b> ({total_pct:+.2f}%)")
    return "\n".join(lines)


async def game_history_text(uid: int):
    ensure_user(uid)
    trades = get_trades(uid)
    if not trades:
        return "🕘 <b>История пуста</b>"
    lines = ["🕘 <b>Последние сделки</b>\n━━━━━━━━━━━━━━━"]
    for t in trades:
        side = "🛒 Куплено" if t["side"] == "buy" else "💸 Продано"
        lines.append(f"{side} <b>{t['qty']:.6f} {t['symbol']}</b> по ${t['price']:,.2f}\n   {msk_time(t['created_at'])}")
    return "\n".join(lines)


async def game_daily_pnl_text(uid: int):
    ensure_user(uid)
    b = get_balance(uid)
    positions = get_position_summary(uid)
    total_crypto = 0.0
    if positions:
        syms = [p["symbol"] for p in positions]
        prices = await crypto_prices(syms)
        for p in positions:
            if p["symbol"] in prices and prices[p["symbol"]]["usd"]:
                total_crypto += p["qty"] * prices[p["symbol"]]["usd"]
    total = b["usdt"] + total_crypto
    day = get_daily_start(uid)
    if not day:
        set_daily_start(uid, total)
        day_val = total
    else:
        day_val = day["start_value"]
    pnl = total - day_val
    pct = (pnl / day_val * 100) if day_val else 0
    trades = get_trades_today(uid)
    buy_sum = sum(t["qty"] * t["price"] for t in trades if t["side"] == "buy")
    sell_sum = sum(t["qty"] * t["price"] for t in trades if t["side"] == "sell")
    emoji = "🟢" if pnl >= 0 else "🔴"
    lines = [f"📅 <b>P/L за сегодня</b>\n━━━━━━━━━━━━━━━",
             f"{emoji} P/L: <b>{pnl:+,.2f}$</b> ({pct:+.2f}%)",
             f"━━━━━━━━━━━━━━━",
             f"🛒 Куплено на: ${buy_sum:,.2f}",
             f"💸 Продано на: ${sell_sum:,.2f}",
             f"📊 Сделок: {len(trades)}"]
    return "\n".join(lines)


async def game_orders_text(uid: int):
    ensure_user(uid)
    orders = get_active_orders(uid)
    if not orders:
        return "📋 <b>Активных ордеров нет</b>\n\nЛимитный: <code>/limit BTC 55000 0.01</code>\nСтоп-лосс: <code>/stop BTC 10</code>"
    lines = ["📋 <b>Активные ордера</b>\n━━━━━━━━━━━━━━━"]
    for o in orders:
        if o["kind"] == "limit":
            kind = "⏳ Лимитный"
            target = f"${o['target_price']:,.2f}"
            qty = f"{o['qty']:.6f} {o['symbol']}"
        else:
            kind = "🛑 Стоп-лосс"
            target = f"-{o['percent']:.1f}%"
            qty = o["symbol"]
        lines.append(f"{kind} {o['side']} {qty}\n   Цель: {target} | ID: {o['id']}")
    return "\n".join(lines)


async def do_buy(uid: int, sym: str, qty: float):
    ensure_user(uid)
    sym = sym.upper()
    if sym not in CRYPTO_IDS or sym == "USDT":
        return f"❌ Монета <b>{sym}</b> не поддерживается"
    data = await crypto_prices([sym])
    if not data or sym not in data or data[sym]["usd"] is None:
        return f"❌ Не удалось получить цену <b>{sym}</b>"
    price = data[sym]["usd"]
    cost = qty * price
    b = get_balance(uid)
    if b["usdt"] < cost:
        return f"❌ Недостаточно USDT. Нужно ${cost:,.2f}, есть ${b['usdt']:,.2f}"
    update_usdt(uid, -cost)
    add_position(uid, sym, qty, price)
    add_trade(uid, sym, "buy", qty, price)
    return f"✅ Куплено <b>{qty:.6f} {sym}</b> по <b>${price:,.2f}</b>\nСписано: ${cost:,.2f}"


async def do_sell(uid: int, sym: str, qty: float):
    ensure_user(uid)
    sym = sym.upper()
    positions = {p["symbol"]: p["qty"] for p in get_position_summary(uid)}
    have = positions.get(sym, 0)
    if have < qty:
        return f"❌ У тебя только {have:.6f} {sym}"
    data = await crypto_prices([sym])
    if not data or sym not in data or data[sym]["usd"] is None:
        return f"❌ Не удалось получить цену <b>{sym}</b>"
    price = data[sym]["usd"]
    revenue = qty * price
    sell_position(uid, sym, qty)
    update_usdt(uid, revenue)
    add_trade(uid, sym, "sell", qty, price)
    return f"✅ Продано <b>{qty:.6f} {sym}</b> по <b>${price:,.2f}</b>\nПолучено: ${revenue:,.2f}"


async def check_orders():
    while True:
        try:
            orders = get_active_orders()
            for o in orders:
                sym = o["symbol"]
                data = await crypto_prices([sym])
                if not data or sym not in data or data[sym]["usd"] is None:
                    continue
                price = data[sym]["usd"]
                if o["kind"] == "limit":
                    trigger = (o["side"] == "buy" and price <= o["target_price"]) or \
                              (o["side"] == "sell" and price >= o["target_price"])
                    if trigger:
                        if o["side"] == "buy":
                            res = await do_buy(o["user_id"], sym, o["qty"])
                        else:
                            res = await do_sell(o["user_id"], sym, o["qty"])
                        close_order(o["id"])
                        try:
                            await bot.send_message(o["user_id"], f"⏳ <b>Лимитный ордер сработал!</b>\n{res}")
                        except Exception:
                            pass
                elif o["kind"] == "stop":
                    positions = {p["symbol"]: p["qty"] for p in get_position_summary(o["user_id"])}
                    have = positions.get(sym, 0)
                    if have <= 0:
                        close_order(o["id"])
                        continue
                    # средняя цена
                    rows = get_position_summary(o["user_id"])
                    avg = 0
                    for r in rows:
                        if r["symbol"] == sym:
                            avg = r["cost"] / r["qty"] if r["qty"] else 0
                    if avg and price <= avg * (1 - o["percent"] / 100):
                        res = await do_sell(o["user_id"], sym, have)
                        close_order(o["id"])
                        try:
                            await bot.send_message(o["user_id"], f"🛑 <b>Стоп-лосс сработал!</b>\n{res}")
                        except Exception:
                            pass
        except Exception as e:
            print("check_orders error:", e)
        await asyncio.sleep(120)


# ================== ХЕНДЛЕРЫ ==================
@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    last_user_msg[message.from_user.id] = message.message_id
    ensure_user(message.from_user.id, message.from_user.username or "")
    await send_new(message,
        f"👋 Привет, <b>{message.from_user.first_name}</b>!\n\n"
        "Я — <b>RAGTIN</b>.\nАкции, крипта, валюты, демо-игра.\n\n"
        "Выбери раздел 👇", reply_markup=main_kb())


@dp.message(Command("menu"))
async def cmd_menu(message: types.Message):
    last_user_msg[message.from_user.id] = message.message_id
    await send_new(message, "📋 <b>Главное меню</b>", reply_markup=main_kb())


@dp.message(Command("help"))
async def cmd_help(message: types.Message):
    last_user_msg[message.from_user.id] = message.message_id
    await send_new(message,
        "📖 <b>Помощь</b>\n\n"
        "/price SBER /price AAPL\n"
        "/chart SBER 30\n"
        "/crypto BTC\n"
        "/usd /eur /usdt\n"
        "/top — топ роста/падения\n"
        "/compare SBER GAZP\n"
        "/news — новости\n"
        "/timezones — часовые пояса\n\n"
        "<b>Демо-игра:</b>\n"
        "/game /buy BTC 0.01 /sell BTC 0.01\n"
        "/portfolio /history /reset\n"
        "/limit BTC 55000 0.01 — лимитный\n"
        "/stop BTC 10 — стоп-лосс")


@dp.message(Command("price"))
async def cmd_price(message: types.Message):
    last_user_msg[message.from_user.id] = message.message_id
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        await send_new(message, "Укажи тикер: <code>/price SBER</code> или <code>/price AAPL</code>")
        return
    await send_new(message, await build_stock(args[1].strip().upper()))


@dp.message(Command("search"))
async def cmd_search(message: types.Message):
    await cmd_price(message)


@dp.message(Command("crypto"))
async def cmd_crypto(message: types.Message):
    last_user_msg[message.from_user.id] = message.message_id
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        await send_new(message, "Укажи символ: <code>/crypto BTC</code>")
        return
    await send_new(message, await build_crypto(args[1].strip().upper()))


@dp.message(Command("usd"))
async def cmd_usd(message: types.Message):
    last_user_msg[message.from_user.id] = message.message_id
    await send_new(message, await build_fx("USD"))


@dp.message(Command("eur"))
async def cmd_eur(message: types.Message):
    last_user_msg[message.from_user.id] = message.message_id
    await send_new(message, await build_fx("EUR"))


@dp.message(Command("usdt"))
async def cmd_usdt(message: types.Message):
    last_user_msg[message.from_user.id] = message.message_id
    await send_new(message, await build_fx("USDT"))


@dp.message(Command("top"))
async def cmd_top(message: types.Message):
    last_user_msg[message.from_user.id] = message.message_id
    gainers, losers = await moex_top(limit=5)
    if not gainers:
        await send_new(message, "❌ Не удалось получить топ")
        return
    text = "📈 <b>Топ роста:</b>\n"
    for t, chg, price in gainers:
        text += f"• <b>{t}</b>: {price:.2f} ₽ ({chg:+.2f}%)\n"
    text += "\n📉 <b>Топ падения:</b>\n"
    for t, chg, price in losers:
        text += f"• <b>{t}</b>: {price:.2f} ₽ ({chg:+.2f}%)\n"
    await send_new(message, text)


@dp.message(Command("compare"))
async def cmd_compare(message: types.Message):
    last_user_msg[message.from_user.id] = message.message_id
    args = message.text.split()
    if len(args) < 3:
        await send_new(message, "Формат: <code>/compare SBER GAZP</code>")
        return
    t1, t2 = args[1].upper(), args[2].upper()
    d1 = await yahoo_quote(t1) if t1 in US_TOP else await moex_quote(t1)
    d2 = await yahoo_quote(t2) if t2 in US_TOP else await moex_quote(t2)
    if not d1:
        d1 = await yahoo_quote(t1) or await moex_quote(t1)
    if not d2:
        d2 = await yahoo_quote(t2) or await moex_quote(t2)
    if not d1 or not d2:
        await send_new(message, "❌ Не удалось получить данные для сравнения")
        return
    text = (
        f"⚖️ <b>Сравнение</b>\n━━━━━━━━━━━━━━━\n"
        f"<b>{t1}</b>: {d1['price']:.2f} {d1.get('currency','₽')} | {fmt_change(d1.get('change'))}\n"
        f"<b>{t2}</b>: {d2['price']:.2f} {d2.get('currency','₽')} | {fmt_change(d2.get('change'))}\n"
        f"━━━━━━━━━━━━━━━\n"
        f"Разница: {d1['price'] - d2['price']:+.2f}"
    )
    await send_new(message, text)


@dp.message(Command("news"))
async def cmd_news(message: types.Message):
    last_user_msg[message.from_user.id] = message.message_id
    news = await fetch_news(limit=5)
    if not news:
        await send_new(message, "❌ Не удалось получить новости")
        return
    lines = ["📰 <b>Последние новости</b>\n━━━━━━━━━━━━━━━"]
    for i, (title, link, pub) in enumerate(news, 1):
        lines.append(f"{i}. <a href='{link}'>{title}</a>")
    await send_new(message, "\n".join(lines))


@dp.message(Command("timezones"))
async def cmd_timezones(message: types.Message):
    last_user_msg[message.from_user.id] = message.message_id
    await send_new(message, "🕒 <b>Часовые пояса</b>\nВыбери город:", reply_markup=tz_kb())


@dp.message(Command("chart"))
async def cmd_chart(message: types.Message):
    last_user_msg[message.from_user.id] = message.message_id
    args = message.text.split()
    if len(args) < 2:
        await send_new(message, "Укажи тикер: <code>/chart SBER 30</code>")
        return
    ticker = args[1].upper()
    days = int(args[2]) if len(args) > 2 and args[2].isdigit() else 30
    await delete_prev(message.from_user.id)
    await delete_user_prev(message.from_user.id)
    candles = await yahoo_candles(ticker, days=days) or await moex_candles(ticker, days=days)
    if not candles:
        await send_new(message, f"❌ Нет свечей по <b>{ticker}</b>")
        return
    df = pd.DataFrame(candles)
    df["begin"] = pd.to_datetime(df["begin"])
    df = df.set_index("begin").rename(columns={"open":"Open","high":"High","low":"Low","close":"Close","volume":"Volume"})
    df = df[["Open","High","Low","Close","Volume"]].dropna()
    buf = io.BytesIO()
    mpf.plot(df, type="candle", style="charles", title=f"{ticker} — {days} дней", volume=False,
             savefig=dict(fname=buf, dpi=120, bbox_inches="tight"))
    buf.seek(0); plt.close("all")
    sent = await message.answer_photo(types.BufferedInputFile(buf.read(), filename=f"{ticker}.png"),
                                      caption=f"📊 <b>{ticker}</b> за {days} дней")
    last_msg[message.from_user.id] = sent.message_id


# ---------- ДЕМО-ИГРА КОМАНДЫ ----------
@dp.message(Command("game"))
async def cmd_game(message: types.Message):
    last_user_msg[message.from_user.id] = message.message_id
    ensure_user(message.from_user.id)
    await send_new(message, "🎮 <b>Демо-игра</b>\nВиртуальный счёт: <b>$60 000</b> (≈ 1 BTC)\nВыбери действие:", reply_markup=game_kb())


@dp.message(Command("buy"))
async def cmd_buy(message: types.Message):
    last_user_msg[message.from_user.id] = message.message_id
    args = message.text.split()
    if len(args) < 3:
        await send_new(message, "Формат: <code>/buy BTC 0.01</code>")
        return
    try:
        qty = float(args[2].replace(",", "."))
    except ValueError:
        await send_new(message, "Количество должно быть числом")
        return
    await send_new(message, await do_buy(message.from_user.id, args[1], qty))


@dp.message(Command("sell"))
async def cmd_sell(message: types.Message):
    last_user_msg[message.from_user.id] = message.message_id
    args = message.text.split()
    if len(args) < 3:
        await send_new(message, "Формат: <code>/sell BTC 0.01</code>")
        return
    try:
        qty = float(args[2].replace(",", "."))
    except ValueError:
        await send_new(message, "Количество должно быть числом")
        return
    await send_new(message, await do_sell(message.from_user.id, args[1], qty))


@dp.message(Command("portfolio"))
async def cmd_portfolio(message: types.Message):
    last_user_msg[message.from_user.id] = message.message_id
    await send_new(message, await game_portfolio_text(message.from_user.id), reply_markup=game_kb())


@dp.message(Command("history"))
async def cmd_history(message: types.Message):
    last_user_msg[message.from_user.id] = message.message_id
    await send_new(message, await game_history_text(message.from_user.id), reply_markup=game_kb())


@dp.message(Command("reset"))
async def cmd_reset(message: types.Message):
    last_user_msg[message.from_user.id] = message.message_id
    ensure_user(message.from_user.id)
    reset_game(message.from_user.id)
    await send_new(message, "🔄 <b>Игра сброшена</b>\nСчёт снова $60 000", reply_markup=game_kb())


@dp.message(Command("limit"))
async def cmd_limit(message: types.Message):
    last_user_msg[message.from_user.id] = message.message_id
    args = message.text.split()
    if len(args) < 4:
        await send_new(message, "Формат: <code>/limit BTC 55000 0.01</code> (цена, количество)")
        return
    sym = args[1].upper()
    try:
        price = float(args[2].replace(",", "."))
        qty = float(args[3].replace(",", "."))
    except ValueError:
        await send_new(message, "Цена и количество должны быть числами")
        return
    ensure_user(message.from_user.id)
    add_order(message.from_user.id, sym, "buy", "limit", target=price, qty=qty)
    await send_new(message, f"⏳ Лимитный ордер создан: купить {qty} {sym} по ${price:,.2f}")


@dp.message(Command("stop"))
async def cmd_stop(message: types.Message):
    last_user_msg[message.from_user.id] = message.message_id
    args = message.text.split()
    if len(args) < 3:
        await send_new(message, "Формат: <code>/stop BTC 10</code> (процент падения)")
        return
    sym = args[1].upper()
    try:
        pct = float(args[2].replace(",", "."))
    except ValueError:
        await send_new(message, "Процент должен быть числом")
        return
    ensure_user(message.from_user.id)
    add_order(message.from_user.id, sym, "sell", "stop", percent=pct)
    await send_new(message, f"🛑 Стоп-лосс создан: продать {sym} при падении на {pct:.1f}%")


@dp.message(Command("orders"))
async def cmd_orders(message: types.Message):
    last_user_msg[message.from_user.id] = message.message_id
    await send_new(message, await game_orders_text(message.from_user.id), reply_markup=game_kb())


# ================== CALLBACK ==================
@dp.callback_query(lambda c: c.data.startswith("menu_"))
async def handle_menu(cb: types.CallbackQuery):
    d = cb.data
    if d == "menu_stocks":
        await cb.message.edit_text("📈 <b>Акции</b>\nВыбери:", reply_markup=stocks_kb())
    elif d == "menu_crypto":
        await cb.message.edit_text("🪙 <b>Криптовалюты</b>\nВыбери монету:", reply_markup=crypto_kb())
    elif d == "menu_fx":
        await cb.message.edit_text("💱 <b>Валюты</b>\nВыбери валюту:", reply_markup=fx_kb())
    elif d == "menu_game":
        ensure_user(cb.from_user.id)
        await cb.message.edit_text("🎮 <b>Демо-игра</b>\nВыбери действие:", reply_markup=game_kb())
    elif d == "menu_tz":
        await cb.message.edit_text("🕒 <b>Часовые пояса</b>\nВыбери город:", reply_markup=tz_kb())
    elif d == "menu_news":
        await cb.message.edit_text("📰 Загружаю новости...")
        await cb.answer()
        news = await fetch_news(limit=5)
        if not news:
            await cb.message.edit_text("❌ Не удалось получить новости")
            return
        lines = ["📰 <b>Последние новости</b>\n━━━━━━━━━━━━━━━"]
        for i, (title, link, pub) in enumerate(news, 1):
            lines.append(f"{i}. <a href='{link}'>{title}</a>")
        await cb.message.edit_text("\n".join(lines), reply_markup=main_kb())
        return
    elif d == "menu_help":
        await cb.message.edit_text(
            "📖 <b>Помощь</b>\n\n/price SBER /price AAPL\n/chart SBER 30\n/crypto BTC\n/usd /eur /usdt\n/top /compare SBER GAZP\n/news /timezones\n/game — демо-игра",
            reply_markup=main_kb())
    elif d == "menu_back":
        await cb.message.edit_text("📋 <b>Главное меню</b>", reply_markup=main_kb())
    await cb.answer()


@dp.callback_query(lambda c: c.data.startswith("tz_"))
async def cb_tz(cb: types.CallbackQuery):
    offset = int(cb.data.split("_", 1)[1])
    tz = timezone(timedelta(hours=offset))
    now = datetime.now(tz)
    name = next((n for n, o in TIMEZONES if o == offset), "UTC")
    await delete_prev(cb.from_user.id)
    sent = await cb.message.answer(
        f"🕒 <b>{name}</b>\n━━━━━━━━━━━━━━━\n"
        f"⏰ Время: <b>{now.strftime('%H:%M:%S')}</b>\n"
        f"📅 Дата: <b>{now.strftime('%d.%m.%Y')}</b>\n"
        f"🌍 Смещение: UTC{offset:+d}",
        reply_markup=tz_kb())
    last_msg[cb.from_user.id] = sent.message_id
    await cb.answer()


@dp.callback_query(lambda c: c.data == "stocks_moex")
async def cb_moex(cb: types.CallbackQuery):
    await cb.message.edit_text("🇷🇺 <b>Акции MOEX</b>", reply_markup=moex_kb())
    await cb.answer()


@dp.callback_query(lambda c: c.data == "stocks_us")
async def cb_us(cb: types.CallbackQuery):
    await cb.message.edit_text("🇺🇸 <b>Акции США</b>", reply_markup=us_kb())
    await cb.answer()


@dp.callback_query(lambda c: c.data == "stocks_top")
async def cb_top(cb: types.CallbackQuery):
    await cb.message.edit_text("📊 Загружаю топ...")
    await cb.answer()
    gainers, losers = await moex_top(limit=5)
    if not gainers:
        await cb.message.edit_text("❌ Не удалось получить топ", reply_markup=stocks_kb())
        return
    text = "📈 <b>Топ роста:</b>\n"
    for t, chg, price in gainers:
        text += f"• <b>{t}</b>: {price:.2f} ₽ ({chg:+.2f}%)\n"
    text += "\n📉 <b>Топ падения:</b>\n"
    for t, chg, price in losers:
        text += f"• <b>{t}</b>: {price:.2f} ₽ ({chg:+.2f}%)\n"
    await cb.message.edit_text(text, reply_markup=stocks_kb())


@dp.callback_query(lambda c: c.data == "stocks_search")
async def cb_search(cb: types.CallbackQuery):
    await cb.message.answer("🔍 Напиши: <code>/price AAPL</code> или <code>/price SBER</code>")
    await cb.answer()


@dp.callback_query(lambda c: c.data.startswith("stock_"))
async def cb_stock(cb: types.CallbackQuery):
    ticker = cb.data.split("_", 1)[1]
    await delete_prev(cb.from_user.id)
    sent = await cb.message.answer(await build_stock(ticker))
    last_msg[cb.from_user.id] = sent.message_id
    await cb.answer()


@dp.callback_query(lambda c: c.data.startswith("crypto_"))
async def cb_crypto(cb: types.CallbackQuery):
    sym = cb.data.split("_", 1)[1]
    await delete_prev(cb.from_user.id)
    sent = await cb.message.answer(await build_crypto(sym))
    last_msg[cb.from_user.id] = sent.message_id
    await cb.answer()


@dp.callback_query(lambda c: c.data.startswith("fx_"))
async def cb_fx(cb: types.CallbackQuery):
    code = cb.data.split("_", 1)[1]
    await delete_prev(cb.from_user.id)
    sent = await cb.message.answer(await build_fx(code))
    last_msg[cb.from_user.id] = sent.message_id
    await cb.answer()


# --- Демо-игра callbacks ---
@dp.callback_query(lambda c: c.data == "game_balance")
async def cb_game_balance(cb: types.CallbackQuery):
    await delete_prev(cb.from_user.id)
    sent = await cb.message.answer(await game_balance_text(cb.from_user.id), reply_markup=game_kb())
    last_msg[cb.from_user.id] = sent.message_id
    await cb.answer()


@dp.callback_query(lambda c: c.data == "game_portfolio")
async def cb_game_portfolio(cb: types.CallbackQuery):
    await delete_prev(cb.from_user.id)
    sent = await cb.message.answer(await game_portfolio_text(cb.from_user.id), reply_markup=game_kb())
    last_msg[cb.from_user.id] = sent.message_id
    await cb.answer()


@dp.callback_query(lambda c: c.data == "game_history")
async def cb_game_history(cb: types.CallbackQuery):
    await delete_prev(cb.from_user.id)
    sent = await cb.message.answer(await game_history_text(cb.from_user.id), reply_markup=game_kb())
    last_msg[cb.from_user.id] = sent.message_id
    await cb.answer()


@dp.callback_query(lambda c: c.data == "game_orders")
async def cb_game_orders(cb: types.CallbackQuery):
    await delete_prev(cb.from_user.id)
    sent = await cb.message.answer(await game_orders_text(cb.from_user.id), reply_markup=game_kb())
    last_msg[cb.from_user.id] = sent.message_id
    await cb.answer()


@dp.callback_query(lambda c: c.data == "game_reset")
async def cb_game_reset(cb: types.CallbackQuery):
    ensure_user(cb.from_user.id)
    reset_game(cb.from_user.id)
    await delete_prev(cb.from_user.id)
    sent = await cb.message.answer("🔄 <b>Игра сброшена</b>\nСчёт снова $60 000", reply_markup=game_kb())
    last_msg[cb.from_user.id] = sent.message_id
    await cb.answer()


@dp.callback_query(lambda c: c.data == "game_buy")
async def cb_game_buy(cb: types.CallbackQuery):
    await cb.message.edit_text("🛒 <b>Купить</b>\nВыбери монету:", reply_markup=game_buy_kb())
    await cb.answer()


@dp.callback_query(lambda c: c.data == "game_sell")
async def cb_game_sell(cb: types.CallbackQuery):
    await cb.message.edit_text("💸 <b>Продать</b>\nВыбери монету:", reply_markup=game_sell_kb())
    await cb.answer()


@dp.callback_query(lambda c: c.data.startswith("buy_"))
async def cb_buy_sym(cb: types.CallbackQuery):
    sym = cb.data.split("_", 1)[1]
    await delete_prev(cb.from_user.id)
    sent = await cb.message.answer(
        f"🛒 <b>Покупка {sym}</b>\nНапиши: <code>/buy {sym} 0.01</code>\nПример: <code>/buy {sym} 0.1</code>",
        reply_markup=game_kb())
    last_msg[cb.from_user.id] = sent.message_id
    await cb.answer()


@dp.callback_query(lambda c: c.data.startswith("sell_"))
async def cb_sell_sym(cb: types.CallbackQuery):
    sym = cb.data.split("_", 1)[1]
    await delete_prev(cb.from_user.id)
    sent = await cb.message.answer(
        f"💸 <b>Продажа {sym}</b>\nНапиши: <code>/sell {sym} 0.01</code>",
        reply_markup=game_kb())
    last_msg[cb.from_user.id] = sent.message_id
    await cb.answer()


@dp.message()
async def fallback(message: types.Message):
    last_user_msg[message.from_user.id] = message.message_id
    await send_new(message, "🤖 Не понял. Используй /menu", reply_markup=main_kb())


async def main():
    init_db()
    asyncio.create_task(check_orders())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())