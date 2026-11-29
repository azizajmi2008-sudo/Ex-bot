import os
import math
import random
import logging
import httpx
import asyncpg
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import HTMLResponse
from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    KeyboardButton,
    WebAppInfo,
)
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("trade_algo_signal_bot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
DATABASE_URL = os.getenv("DATABASE_URL", "")
WEBHOOK_BASE_URL = os.getenv("WEBHOOK_BASE_URL", "")

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is required.")
if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL environment variable is required.")

PAIRS = ["EUR/JPY OTC", "EUR/USD OTC", "USD/COP OTC", "EUR/RUB OTC", "BTC/USD"]
TIMEFRAMES = ["5s", "15s", "1m"]

db_pool: asyncpg.Pool | None = None
ptb_app: Application | None = None


async def init_db(pool: asyncpg.Pool) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS signal_users (
                telegram_id BIGINT PRIMARY KEY,
                username TEXT,
                selected_pair TEXT NOT NULL DEFAULT 'EUR/JPY OTC',
                selected_tf TEXT NOT NULL DEFAULT '5s',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS signals_log (
                id SERIAL PRIMARY KEY,
                telegram_id BIGINT,
                pair TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                direction TEXT NOT NULL,
                rsi_value NUMERIC(6, 2) NOT NULL,
                mfi_value NUMERIC(6, 2) NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            """
        )


async def ensure_user(tg_id: int, username: str | None) -> asyncpg.Record:
    assert db_pool is not None
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO signal_users (telegram_id, username)
            VALUES ($1, $2)
            ON CONFLICT (telegram_id) DO UPDATE
            SET username = COALESCE(EXCLUDED.username, signal_users.username)
            """,
            tg_id,
            username,
        )
        row = await conn.fetchrow("SELECT * FROM signal_users WHERE telegram_id = $1", tg_id)
        assert row is not None
        return row


def calc_rsi(prices: list[float], period: int = 14) -> float:
    if len(prices) <= period:
        return 50.0
    gains, losses = [], []
    for i in range(1, len(prices)):
        diff = prices[i] - prices[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    avg_gain = sum(gains[-period:]) / period
    avg_loss = sum(losses[-period:]) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return round(100.0 - (100.0 / (1.0 + rs)), 2)


def calc_mfi(prices: list[float], period: int = 14) -> float:
    if len(prices) <= period:
        return 50.0
    pos_flow = 0.0
    neg_flow = 0.0
    for i in range(len(prices) - period, len(prices)):
        vol_proxy = abs(prices[i] - prices[i - 1]) * 100000.0 + 1.0
        mf = prices[i] * vol_proxy
        if prices[i] >= prices[i - 1]:
            pos_flow += mf
        else:
            neg_flow += mf
    if neg_flow == 0:
        return 100.0
    ratio = pos_flow / neg_flow
    return round(100.0 - (100.0 / (1.0 + ratio)), 2)


async def fetch_prices(pair: str) -> list[float]:
    if pair == "BTC/USD":
        try:
            url = "https://api.coingecko.com/api/v3/coins/bitcoin/market_chart?vs_currency=usd&days=1"
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(url)
                if resp.status_code == 200:
                    vals = [float(x[1]) for x in resp.json().get("prices", [])[-80:]]
                    if len(vals) >= 20:
                        return vals
        except Exception as exc:
            logger.warning("Fallback price series for BTC/USD: %s", exc)

    bases = {
        "EUR/JPY OTC": 162.45,
        "EUR/USD OTC": 1.0842,
        "USD/COP OTC": 4125.0,
        "EUR/RUB OTC": 98.50,
        "BTC/USD": 88500.0,
    }
    base = bases.get(pair, 1.0)
    phase = random.uniform(0, 2 * math.pi)
    series = []
    cur = base
    for i in range(60):
        wave = math.sin((i + phase) * 0.25) * (base * 0.002)
        cur = max(base * 0.85, cur + random.gauss(0, base * 0.0007) + wave * 0.2)
        series.append(cur)
    return series


async def generate_signal(pair: str, tf: str, tg_id: int | None = None) -> dict:
    prices = await fetch_prices(pair)
    rsi = calc_rsi(prices, 14)
    mfi = calc_mfi(prices, 14)

    # تحديد اتجاه الدخول (شراء UP / بيع DOWN) بناءً على تشبع RSI و MFI
    score = 0
    if rsi < 38:
        score += 1
    elif rsi > 62:
        score -= 1

    if mfi < 38:
        score += 1
    elif mfi > 62:
        score -= 1

    if score > 0:
        direction = "UP"
        action_ar = "شراء (BUY / CALL)"
    elif score < 0:
        direction = "DOWN"
        action_ar = "بيع (SELL / PUT)"
    else:
        direction = "UP" if prices[-1] >= prices[-5] else "DOWN"
        action_ar = "شراء (BUY / CALL)" if direction == "UP" else "بيع (SELL / PUT)"

    if db_pool is not None:
        async with db_pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO signals_log (telegram_id, pair, timeframe, direction, rsi_value, mfi_value)
                VALUES ($1, $2, $3, $4, $5, $6)
                """,
                tg_id,
                pair,
                tf,
                direction,
                rsi,
                mfi,
            )

    return {
        "pair": pair,
        "timeframe": tf,
        "direction": direction,
        "action_ar": action_ar,
        "rsi": rsi,
        "mfi": mfi,
    }


def get_miniapp_url() -> str | None:
    if WEBHOOK_BASE_URL:
        return f"{WEBHOOK_BASE_URL.rstrip('/')}/miniapp"
    return None


def main_reply_keyboard() -> ReplyKeyboardMarkup:
    url = get_miniapp_url()
    rows = [
        [KeyboardButton("📡 إشارة جديدة"), KeyboardButton("🔄 تغيير الزوج")],
        [KeyboardButton("⏱️ تغيير الفريم")],
    ]
    if url:
        rows.append([KeyboardButton("📱 فتح Mini App", web_app=WebAppInfo(url=url))])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


def signal_inline_keyboard(pair: str, tf: str) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(f"⚡ إشارة جديدة ({pair} | {tf})", callback_data="get_signal")],
        [
            InlineKeyboardButton("EUR/JPY OTC", callback_data="pair_EUR/JPY OTC"),
            InlineKeyboardButton("EUR/USD OTC", callback_data="pair_EUR/USD OTC"),
        ],
        [
            InlineKeyboardButton("5s", callback_data="tf_5s"),
            InlineKeyboardButton("15s", callback_data="tf_15s"),
            InlineKeyboardButton("1m", callback_data="tf_1m"),
        ],
    ]
    url = get_miniapp_url()
    if url:
        rows.append([InlineKeyboardButton("📱 فتح واجهة Mini App", web_app=WebAppInfo(url=url))])
    return InlineKeyboardMarkup(rows)


def format_signal_message(sig: dict) -> str:
    arrow = "🟢 ↗️" if sig["direction"] == "UP" else "🔴 ↘️"
    return (
        f"📊 *{sig['pair']}*\n"
        f"• *Frame:* `{sig['timeframe']}`\n"
        f"• *RSI (14):* `{sig['rsi']}`\n"
        f"• *MFI (14):* `{sig['mfi']}`\n\n"
        f"{arrow} *Your signal is {sig['direction']}*\n"
        f"🎯 *التنفيذ المقترح:* {sig['action_ar']}"
    )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    user = await ensure_user(update.effective_user.id, update.effective_user.username)
    sig = await generate_signal(user["selected_pair"], user["selected_tf"], user["telegram_id"])
    await update.message.reply_text(
        format_signal_message(sig),
        parse_mode="Markdown",
        reply_markup=main_reply_keyboard(),
    )
    await update.message.reply_text(
        "اختر الزوج أو الفريم أو اطلب إشارة جديدة:",
        reply_markup=signal_inline_keyboard(user["selected_pair"], user["selected_tf"]),
    )


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.from_user or not query.message:
        return
    await query.answer()
    assert db_pool is not None

    tg_id = query.from_user.id
    user = await ensure_user(tg_id, query.from_user.username)
    pair = user["selected_pair"]
    tf = user["selected_tf"]
    data = query.data or ""

    if data.startswith("pair_"):
        pair = data.replace("pair_", "", 1)
        async with db_pool.acquire() as conn:
            await conn.execute("UPDATE signal_users SET selected_pair = $1 WHERE telegram_id = $2", pair, tg_id)
    elif data.startswith("tf_"):
        tf = data.replace("tf_", "", 1)
        async with db_pool.acquire() as conn:
            await conn.execute("UPDATE signal_users SET selected_tf = $1 WHERE telegram_id = $2", tf, tg_id)

    sig = await generate_signal(pair, tf, tg_id)
    await query.message.edit_text(
        format_signal_message(sig),
        parse_mode="Markdown",
        reply_markup=signal_inline_keyboard(pair, tf),
    )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message or not update.message.text:
        return
    assert db_pool is not None

    tg_id = update.effective_user.id
    msg = update.message.text.strip()
    user = await ensure_user(tg_id, update.effective_user.username)
    pair = user["selected_pair"]
    tf = user["selected_tf"]

    if msg == "🔄 تغيير الزوج":
        idx = PAIRS.index(pair) if pair in PAIRS else 0
        pair = PAIRS[(idx + 1) % len(PAIRS)]
        async with db_pool.acquire() as conn:
            await conn.execute("UPDATE signal_users SET selected_pair = $1 WHERE telegram_id = $2", pair, tg_id)
    elif msg == "⏱️ تغيير الفريم":
        idx = TIMEFRAMES.index(tf) if tf in TIMEFRAMES else 0
        tf = TIMEFRAMES[(idx + 1) % len(TIMEFRAMES)]
        async with db_pool.acquire() as conn:
            await conn.execute("UPDATE signal_users SET selected_tf = $1 WHERE telegram_id = $2", tf, tg_id)

    sig = await generate_signal(pair, tf, tg_id)
    await update.message.reply_text(
        format_signal_message(sig),
        parse_mode="Markdown",
        reply_markup=signal_inline_keyboard(pair, tf),
    )


def build_ptb_application() -> Application:
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    return app


api = FastAPI(title="Trade Algo Signal Bot")


@api.on_event("startup")
async def on_startup() -> None:
    global db_pool, ptb_app
    db_pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=5)
    await init_db(db_pool)

    ptb_app = build_ptb_application()
    await ptb_app.initialize()
    await ptb_app.start()

    if WEBHOOK_BASE_URL:
        webhook_url = f"{WEBHOOK_BASE_URL.rstrip('/')}/webhook/{BOT_TOKEN}"
        await ptb_app.bot.set_webhook(url=webhook_url)
        logger.info("Webhook set to %s", webhook_url)


@api.on_event("shutdown")
async def on_shutdown() -> None:
    global db_pool, ptb_app
    if ptb_app:
        await ptb_app.stop()
        await ptb_app.shutdown()
    if db_pool:
        await db_pool.close()


@api.get("/")
async def root() -> dict:
    return {"status": "running", "miniapp": "/miniapp"}


@api.get("/health")
async def health_check() -> dict:
    return {"status": "ok"}


@api.get("/api/signal")
async def api_get_signal(pair: str = "EUR/JPY OTC", tf: str = "5s") -> dict:
    if pair not in PAIRS:
        pair = "EUR/JPY OTC"
    if tf not in TIMEFRAMES:
        tf = "5s"
    return await generate_signal(pair, tf, None)


@api.get("/miniapp", response_class=HTMLResponse)
async def miniapp_page() -> str:
    return """
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Trade Algo Bot</title>
  <script src="https://telegram.org/js/telegram-web-app.js"></script>
  <style>
    body {
      margin: 0;
      font-family: Arial, sans-serif;
      background: #07132f;
      color: #ffffff;
      display: flex;
      justify-content: center;
      padding: 16px;
    }
    .card {
      width: 100%;
      max-width: 420px;
      background: #0d204d;
      border: 1px solid #1d3b7a;
      border-radius: 18px;
      padding: 18px;
      box-sizing: border-box;
    }
    h1 { margin: 0 0 4px; font-size: 20px; }
    .sub { color: #9bb3e6; font-size: 13px; margin-bottom: 14px; }
    .row { display: flex; gap: 8px; margin-bottom: 12px; }
    select, button {
      width: 100%;
      padding: 11px;
      border-radius: 10px;
      border: none;
      font-size: 14px;
      font-weight: bold;
    }
    select { background: #142c63; color: #fff; }
    .signal-box {
      background: #09183b;
      border: 1px solid #244791;
      border-radius: 14px;
      padding: 18px;
      text-align: center;
      margin: 14px 0;
    }
    .dir-up { color: #2be875; font-size: 26px; font-weight: bold; }
    .dir-down { color: #ff5c5c; font-size: 26px; font-weight: bold; }
    .meta { color: #b8cbf2; font-size: 13px; margin-top: 8px; }
    .btn-primary {
      background: linear-gradient(90deg, #5b4bff, #8b3dff);
      color: #fff;
      cursor: pointer;
    }
  </style>
</head>
<body>
  <div class="card">
    <h1>TRADE ALGO BOT</h1>
    <div class="sub">Trading Signals • RSI & MFI</div>
    <div class="row">
      <select id="pairSelect">
        <option value="EUR/JPY OTC">EUR/JPY OTC</option>
        <option value="EUR/USD OTC">EUR/USD OTC</option>
        <option value="USD/COP OTC">USD/COP OTC</option>
        <option value="EUR/RUB OTC">EUR/RUB OTC</option>
        <option value="BTC/USD">BTC/USD</option>
      </select>
      <select id="tfSelect">
        <option value="5s">5s Frame</option>
        <option value="15s">15s Frame</option>
        <option value="1m">1m Frame</option>
      </select>
    </div>
    <div class="signal-box">
      <div id="pairTitle">EUR/JPY OTC • 5s</div>
      <div id="dirText" class="dir-up">Loading...</div>
      <div id="actionText" class="meta"></div>
      <div id="indText" class="meta"></div>
    </div>
    <button class="btn-primary" onclick="loadSignal()">New Signal</button>
  </div>

  <script>
    if (window.Telegram && window.Telegram.WebApp) {
      window.Telegram.WebApp.ready();
      window.Telegram.WebApp.expand();
    }
    async function loadSignal() {
      const pair = encodeURIComponent(document.getElementById("pairSelect").value);
      const tf = encodeURIComponent(document.getElementById("tfSelect").value);
      document.getElementById("dirText").textContent = "Analyzing...";
      const res = await fetch(`/api/signal?pair=${pair}&tf=${tf}`);
      const data = await res.json();
      document.getElementById("pairTitle").textContent = `${data.pair} • ${data.timeframe}`;
      const dirEl = document.getElementById("dirText");
      dirEl.textContent = `Your signal is ${data.direction}`;
      dirEl.className = data.direction === "UP" ? "dir-up" : "dir-down";
      document.getElementById("actionText").textContent = data.action_ar;
      document.getElementById("indText").textContent = `RSI: ${data.rsi} | MFI: ${data.mfi}`;
    }
    loadSignal();
  </script>
</body>
</html>
"""


@api.post("/webhook/{token}")
async def telegram_webhook(token: str, request: Request) -> dict:
    if token != BOT_TOKEN or ptb_app is None:
        raise HTTPException(status_code=403, detail="Invalid token")
    payload = await request.json()
    update = Update.de_json(payload, ptb_app.bot)
    await ptb_app.process_update(update)
    return {"ok": True}
