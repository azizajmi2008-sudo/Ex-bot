import os
import random
import logging
from decimal import Decimal
import asyncpg
from fastapi import FastAPI, Request, HTTPException
from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    KeyboardButton,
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
logger = logging.getLogger("tradex_bot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
DATABASE_URL = os.getenv("DATABASE_URL", "")
WEBHOOK_BASE_URL = os.getenv("WEBHOOK_BASE_URL", "")  # مثال: https://your-app.onrender.com

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is required.")
if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL environment variable is required.")

PAIRS = ["USD/COP OTC", "EUR/RUB OTC", "EUR/USD OTC", "GBP/JPY OTC"]
AMOUNTS = {
    "amt_1": Decimal("1.00"),
    "amt_3": Decimal("3.00"),
    "amt_5": Decimal("5.00"),
    "amt_10": Decimal("10.00"),
    "amt_20": Decimal("20.00"),
}

db_pool: asyncpg.Pool | None = None
ptb_app: Application | None = None


async def init_db(pool: asyncpg.Pool) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                telegram_id BIGINT PRIMARY KEY,
                username TEXT,
                email TEXT,
                mode TEXT NOT NULL DEFAULT 'DEMO',
                trading_mode TEXT NOT NULL DEFAULT 'MANUAL',
                strategy TEXT NOT NULL DEFAULT 'SHIELD_10S',
                tokens INTEGER NOT NULL DEFAULT 70,
                demo_balance NUMERIC(12, 2) NOT NULL DEFAULT 50004.15,
                real_balance NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS trade_series (
                id SERIAL PRIMARY KEY,
                telegram_id BIGINT REFERENCES users(telegram_id) ON DELETE CASCADE,
                pair TEXT NOT NULL,
                direction TEXT NOT NULL,
                base_amount NUMERIC(10, 2) NOT NULL,
                current_step INTEGER NOT NULL DEFAULT 1,
                max_steps INTEGER NOT NULL DEFAULT 3,
                multiplier NUMERIC(6, 2) NOT NULL DEFAULT 2.10,
                net_pnl NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
                status TEXT NOT NULL DEFAULT 'ACTIVE',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            """
        )


async def get_or_create_user(tg_id: int, username: str | None) -> asyncpg.Record:
    assert db_pool is not None
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO users (telegram_id, username)
            VALUES ($1, $2)
            ON CONFLICT (telegram_id) DO UPDATE
            SET username = COALESCE(EXCLUDED.username, users.username)
            """,
            tg_id,
            username,
        )
        row = await conn.fetchrow("SELECT * FROM users WHERE telegram_id = $1", tg_id)
        assert row is not None
        return row


def main_reply_keyboard() -> ReplyKeyboardMarkup:
    keyboard = [
        [KeyboardButton("▶️ ابدأ صفقة"), KeyboardButton("📊 الإحصائيات")],
        [KeyboardButton("👤 حسابي"), KeyboardButton("⚙️ الإعدادات")],
        [KeyboardButton("💎 التوكنات"), KeyboardButton("❓ كيف يعمل")],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)


def dashboard_inline_keyboard(mode: str) -> InlineKeyboardMarkup:
    switch_label = "🔴 التبديل إلى الحقيقي" if mode == "DEMO" else "🟠 التبديل إلى التجريبي"
    rows = [
        [InlineKeyboardButton(switch_label, callback_data="toggle_mode")],
        [InlineKeyboardButton("📡 فحص إعداد جديد (Setup)", callback_data="scan_setup")],
        [
            InlineKeyboardButton("🎮 يدوي", callback_data="tmode_MANUAL"),
            InlineKeyboardButton("🤖 آلي", callback_data="tmode_AUTO"),
        ],
    ]
    return InlineKeyboardMarkup(rows)


def amount_inline_keyboard() -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton("$1", callback_data="amt_1"),
            InlineKeyboardButton("$3", callback_data="amt_3"),
            InlineKeyboardButton("$5", callback_data="amt_5"),
        ],
        [
            InlineKeyboardButton("$10 RISK", callback_data="amt_10"),
            InlineKeyboardButton("$20 RISK", callback_data="amt_20"),
        ],
        [InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="home")],
    ]
    return InlineKeyboardMarkup(rows)


def generate_market_setup() -> dict:
    pair = random.choice(PAIRS)
    direction = random.choice(["UP 🟢", "DOWN 🔴"])
    rsi_state = "oversold" if "UP" in direction else "overbought"
    macd_state = "bullish cross" if "UP" in direction else "bearish cross"
    ma50_state = "price above" if "UP" in direction else "price below"
    ma200_state = "near price"
    return {
        "pair": pair,
        "direction": direction,
        "rsi": rsi_state,
        "macd": macd_state,
        "ma50": ma50_state,
        "ma200": ma200_state,
    }


def format_home_text(user: asyncpg.Record) -> str:
    mode_badge = "🟠 Trading mode: DEMO" if user["mode"] == "DEMO" else "🔴 Trading mode: REAL"
    t_mode_ar = "يدوي" if user["trading_mode"] == "MANUAL" else "آلي"
    return (
        f"{mode_badge}\n\n"
        f"💰 الرصيد الحقيقي: {user['real_balance']} USD\n"
        f"🎮 الرصيد التجريبي: {user['demo_balance']} USD\n"
        f"💎 التوكنات: {user['tokens']}\n\n"
        f"⚙️ الاستراتيجية: {user['strategy']}\n"
        f"🕹️ وضع التداول: {t_mode_ar}\n\n"
        f"🏠 القائمة الرئيسية — اختر ما التالي 👇"
    )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    user = await get_or_create_user(update.effective_user.id, update.effective_user.username)
    await update.message.reply_text(
        format_home_text(user),
        reply_markup=main_reply_keyboard(),
    )
    await update.message.reply_text(
        "لوحة التحكم السريعة:",
        reply_markup=dashboard_inline_keyboard(user["mode"]),
    )


async def send_setup_card(chat_id: int, tg_id: int, username: str | None, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = await get_or_create_user(tg_id, username)
    if user["tokens"] <= 0:
        await context.bot.send_message(
            chat_id=chat_id,
            text="⚠️ نفدت التوكنات لديك. استخدم /topup لشحن توكنات تجريبية.",
        )
        return

    setup = generate_market_setup()
    context.user_data["pending_setup"] = setup

    text = (
        "🟢 *Strong Setup Detected*\n\n"
        f"• *Trading pair:* `{setup['pair']}`\n"
        f"• *RSI:* `{setup['rsi']}`\n"
        f"• *MACD:* `{setup['macd']}`\n"
        f"• *MA50:* `{setup['ma50']}`\n"
        f"• *MA200:* `{setup['ma200']}`\n"
        f"• *Direction:* {setup['direction']}\n\n"
        "اختر قيمة صفقتك 👇"
    )
    await context.bot.send_message(
        chat_id=chat_id,
        text=text,
        parse_mode="Markdown",
        reply_markup=amount_inline_keyboard(),
    )


async def execute_scaling_series(
    chat_id: int,
    tg_id: int,
    username: str | None,
    base_amount: Decimal,
    setup: dict,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    assert db_pool is not None
    user = await get_or_create_user(tg_id, username)

    max_steps = 3
    multiplier = Decimal("2.10")
    payout_rate = Decimal("0.85")  # محاكاة نسبة عائد 85%

    current_stake = base_amount
    net_pnl = Decimal("0.00")
    final_status = "LOST"
    step_used = 0

    await context.bot.send_message(
        chat_id=chat_id,
        text=f"⚡ تم تفعيل Smart Scaling على `{setup['pair']}` ({setup['direction']})",
        parse_mode="Markdown",
    )

    for step in range(1, max_steps + 1):
        step_used = step
        # محاكاة نتيجة كل خطوة (نسبة فوز تقريبية 55% لأغراض التجربة)
        won_step = random.random() < 0.55
        if won_step:
            profit = (current_stake * payout_rate).quantize(Decimal("0.01"))
            net_pnl += profit
            final_status = "WON"
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"⚡ الصفقة 1 | الخطوة {step} | 🟢 +{profit}$",
            )
            break
        else:
            net_pnl -= current_stake
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"⚡ الصفقة 1 | الخطوة {step} | 🔴 -{current_stake}$",
            )
            current_stake = (current_stake * multiplier).quantize(Decimal("0.01"))

    balance_col = "demo_balance" if user["mode"] == "DEMO" else "real_balance"
    async with db_pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                f"""
                UPDATE users
                SET {balance_col} = {balance_col} + $1,
                    tokens = GREATEST(tokens - 1, 0)
                WHERE telegram_id = $2
                """,
                net_pnl,
                tg_id,
            )
            await conn.execute(
                """
                INSERT INTO trade_series
                    (telegram_id, pair, direction, base_amount, current_step, max_steps, multiplier, net_pnl, status)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
                """,
                tg_id,
                setup["pair"],
                setup["direction"],
                base_amount,
                step_used,
                max_steps,
                multiplier,
                net_pnl,
                final_status,
            )

    updated_user = await get_or_create_user(tg_id, username)
    active_balance = updated_user["demo_balance"] if updated_user["mode"] == "DEMO" else updated_user["real_balance"]
    status_ar = "اكتملت السلسلة بربح ✅" if final_status == "WON" else "أُغلقت السلسلة على خسارة 📉"

    summary = (
        f"🏆 *{status_ar}*\n\n"
        f"🎯 النتيجة الصافية: `{net_pnl:+}` USD\n"
        f"🏦 الرصيد الحالي ({updated_user['mode']}): `{active_balance}` USD\n"
        f"💎 التوكنات المتبقية: `{updated_user['tokens']}`"
    )
    await context.bot.send_message(
        chat_id=chat_id,
        text=summary,
        parse_mode="Markdown",
        reply_markup=dashboard_inline_keyboard(updated_user["mode"]),
    )


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.from_user or not query.message:
        return
    await query.answer()

    tg_id = query.from_user.id
    username = query.from_user.username
    data = query.data or ""
    assert db_pool is not None

    if data == "home":
        user = await get_or_create_user(tg_id, username)
        await query.message.reply_text(format_home_text(user), reply_markup=dashboard_inline_keyboard(user["mode"]))
        return

    if data == "toggle_mode":
        user = await get_or_create_user(tg_id, username)
        new_mode = "REAL" if user["mode"] == "DEMO" else "DEMO"
        async with db_pool.acquire() as conn:
            await conn.execute("UPDATE users SET mode = $1 WHERE telegram_id = $2", new_mode, tg_id)
        updated = await get_or_create_user(tg_id, username)
        await query.message.edit_text(
            format_home_text(updated),
            reply_markup=dashboard_inline_keyboard(updated["mode"]),
        )
        return

    if data.startswith("tmode_"):
        new_tmode = data.replace("tmode_", "", 1)
        async with db_pool.acquire() as conn:
            await conn.execute("UPDATE users SET trading_mode = $1 WHERE telegram_id = $2", new_tmode, tg_id)
        updated = await get_or_create_user(tg_id, username)
        await query.message.edit_text(
            format_home_text(updated),
            reply_markup=dashboard_inline_keyboard(updated["mode"]),
        )
        return

    if data == "scan_setup":
        await send_setup_card(query.message.chat_id, tg_id, username, context)
        return

    if data in AMOUNTS:
        setup = context.user_data.get("pending_setup") or generate_market_setup()
        await execute_scaling_series(
            chat_id=query.message.chat_id,
            tg_id=tg_id,
            username=username,
            base_amount=AMOUNTS[data],
            setup=setup,
            context=context,
        )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message or not update.message.text:
        return
    tg_id = update.effective_user.id
    username = update.effective_user.username
    msg = update.message.text.strip()
    assert db_pool is not None

    if msg == "▶️ ابدأ صفقة":
        await send_setup_card(update.message.chat_id, tg_id, username, context)
    elif msg == "👤 حسابي":
        user = await get_or_create_user(tg_id, username)
        await update.message.reply_text(format_home_text(user), reply_markup=dashboard_inline_keyboard(user["mode"]))
    elif msg == "💎 التوكنات":
        user = await get_or_create_user(tg_id, username)
        await update.message.reply_text(f"💎 رصيد التوكنات الحالي: {user['tokens']}")
    elif msg == "⚙️ الإعدادات":
        user = await get_or_create_user(tg_id, username)
        await update.message.reply_text(
            f"⚙️ الإعدادات الحالية:\n• الاستراتيجية: {user['strategy']}\n• الوضع: {user['mode']} / {user['trading_mode']}"
        )
    elif msg == "📊 الإحصائيات":
        async with db_pool.acquire() as conn:
            stats = await conn.fetchrow(
                """
                SELECT
                    COUNT(*) AS total_series,
                    COUNT(*) FILTER (WHERE status = 'WON') AS won_series,
                    COALESCE(SUM(net_pnl), 0) AS total_pnl
                FROM trade_series
                WHERE telegram_id = $1
                """,
                tg_id,
            )
        await update.message.reply_text(
            f"📊 *إحصائياتك*\n\n"
            f"• إجمالي السلاسل: `{stats['total_series']}`\n"
            f"• السلاسل الرابحة: `{stats['won_series']}`\n"
            f"• صافي النتائج: `{stats['total_pnl']}` USD",
            parse_mode="Markdown",
        )
    elif msg == "❓ كيف يعمل":
        await update.message.reply_text(
            "هذا البوت نموذج تفاعلي مبني بـ FastAPI و PostgreSQL لإدارة الإشارات ومحاكاة سلاسل الصفقات والتوكنات."
        )
    else:
        user = await get_or_create_user(tg_id, username)
        await update.message.reply_text(format_home_text(user), reply_markup=dashboard_inline_keyboard(user["mode"]))


def build_ptb_application() -> Application:
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    return app


api = FastAPI(title="TradeEX Bot Service")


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


@api.get("/health")
async def health_check() -> dict:
    return {"status": "ok"}


@api.post("/webhook/{token}")
async def telegram_webhook(token: str, request: Request) -> dict:
    if token != BOT_TOKEN or ptb_app is None:
        raise HTTPException(status_code=403, detail="Invalid token")
    payload = await request.json()
    update = Update.de_json(payload, ptb_app.bot)
    await ptb_app.process_update(update)
    return {"ok": True}
