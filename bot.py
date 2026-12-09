import os
import re
import math
import time
import json
import asyncio
import threading
import logging
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional, Tuple

import aiohttp
import pandas as pd
import numpy as np
from telegram import Update, ReplyKeyboardMarkup, InlineKeyboardMarkup, InlineKeyboardButton
from telegram.request import HTTPXRequest
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

# ==============================================================================
# ЛОГУВАННЯ ТА КОНФІГУРАЦІЯ «🎯 СНАЙПЕР 80%» (STANDALONE BOT FOR RAILWAY)
# ==============================================================================

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("sniper80-bot")

TOKEN = (
    os.getenv("BOT_TOKEN")
    or os.getenv("TELEGRAM_TOKEN")
    or os.getenv("TOKEN")
    or ""
).strip().strip('"').strip("'")

ENV_CHANNEL_ID = (os.getenv("CHANNEL_ID") or "").strip().strip('"').strip("'")
ENV_START_BANK = float((os.getenv("START_BANK") or "130.0").replace(",", "."))


def _resolve_data_dir() -> str:
    env_dir = (os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or os.getenv("DATA_DIR") or "").strip()
    candidates = [env_dir, "/data"] if env_dir else ["/data"]
    for path in candidates:
        if not path:
            continue
        try:
            os.makedirs(path, exist_ok=True)
            if os.path.isdir(path) and os.access(path, os.W_OK):
                return path
        except Exception:
            continue
    return "."


DATA_DIR = _resolve_data_dir()
FILE_IO_LOCK = asyncio.Lock()
_FILE_IO_THREAD_LOCK = threading.Lock()

TRADES_FILE = os.path.join(DATA_DIR, "test_signals_sniper80.json")
LESSONS_FILE = os.path.join(DATA_DIR, "sniper80_lessons.json")
SETTINGS_FILE = os.path.join(DATA_DIR, "settings_sniper80.json")

# ==============================================================================
# ПАРАМЕТРИ СТРАТЕГІЇ ТА ЗАХИСТУ ДЕПОЗИТУ (ЦІЛЬ: 80% WIN RATE)
# ==============================================================================

DEFAULT_BANK = max(10.0, round(ENV_START_BANK, 2))
MARGIN_PCT = 10.0                     # Базова маржа 10% банку (5% у ризиковану годину)
MAX_OPEN_TRADES = 4                   # Максимум 4 одночасні угоди (як у Тузимун, макс. 2 в один бік)
MAX_PER_SIDE = 2                      # Максимум 2 LONG або 2 SHORT одночасно
MAX_PORTFOLIO_RISK_PCT = 40.0         # Сумарний ризик і маржа усіх відкритих угод <= 40% банку
MAX_LOSS_USD = 6.0                    # Жорстка стеля збитку на 1 угоду <= $6.00 (авто-зменшення маржі)

TOP_COINS_LIMIT = 45                  # Топ-45 найбільш ліквідних USDT-ф'ючерсів (мінімум шуму і без 429)
MIN_VOL_24H_USD = 20_000_000.0        # Мін. добовий обсяг $20M
MIN_RVOL_15M = 1.6                    # Жорсткий фільтр обсягу RVOL >= 1.6x
MIN_ADX_15M = 20.0                    # Фільтр флету ADX(14) >= 20
MIN_DELTA_PCT = 56.0                  # Жива Дельта 15m >= 56% у бік угоди
MAX_VWAP_DIST_PCT = 1.05              # Вхід не далі 1.05% від 15m VWAP
BTC_BLOCK_45M_PCT = 0.55              # Блок входу проти імпульсу BTC >= 0.55% за 45 хв
BTC_BLOCK_1H_PCT = 0.65               # Блок входу проти імпульсу BTC >= 0.65% за 1 год

EARLY_BE_TRIGGER_PCT = 0.0085         # +0.85% руху -> ранній перенос SL у +0.15% (замок прибутку)
EARLY_BE_LOCK_PCT = 0.0015            # +0.15% (перекриває комісію, плюсова угода не йде в мінус)
TP1_LOCK_FRACTION = 0.60              # Фіксуємо 60% позиції на близькому TP1 (+1.15%..+1.65%)
ROUND_TRIP_FEE_PCT = 0.0008           # Реальна комісія туди-назад (0.08%)

SMART_PROFIT_ROE_PCT = 25.0           # Smart Profit від +25% ROE (або >= $3.50)
SMART_PROFIT_MIN_USD = 3.50
BTC_PANIC_15M_PCT = -0.80             # Panic Exit для плюсових LONG при проливі BTC <= -0.80% за 15 хв

ANTISPAM_SEC = 7200.0                 # 2 год антиспам на повтор тієї самої монети
SL_COOLDOWN_SEC = 5400.0              # 90 хв пауза по монеті після її SL
HOUR_SOFT_BAN_TTL_SEC = 48 * 3600.0   # 48 год м'яке навчання по ризикованих годинах UTC (маржа 5%)
TRADE_TIMEOUT_SEC = 6 * 3600.0        # Тайм-стоп 6 год

SCAN_INTERVAL_SEC = 600.0             # Авто-скан кожні 10 хвилин
LIVE_MONITOR_INTERVAL_SEC = 30.0      # Окремий швидкий цикл живого PnL / SL / TP / Smart Profit кожні 30 с

BINANCE_FAPI = "https://fapi.binance.com"
HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
}

CLOSED_STATUSES = {
    "TP2_WIN", "BE_WIN", "SL_LOSS", "TIME_WIN", "TIME_LOSS",
    "SMART_EXIT_WIN", "SMART_EXIT_LOSS", "SMART_SWAP_WIN",
}

STOCK_BLACKLIST = {
    "SNDK", "SKHYNIX", "AAPL", "TSLA", "NVDA", "AMZN", "MSFT", "GOOGL", "GOOG",
    "META", "NFLX", "AMD", "INTC", "COIN", "MSTR", "PLTR", "HOOD", "MU", "MUU",
    "SOXL", "SNXX", "SPY", "QQQ", "SPX", "NDX", "DJI", "CRCL", "ARM", "AVGO",
    "ORCL", "BABA", "GME", "AMC", "UBER", "DIS", "JPM", "GS", "PYPL", "XOM",
    "CVX", "BA", "PFE", "JNJ", "KO", "PEP", "WMT", "MCD", "NKE", "SBUX", "IBM",
    "CSCO", "QCOM", "TXN", "ASML", "TSM", "SMCI", "DELL", "HPQ", "WDC", "STX",
    "LRCX", "AMAT", "KLAC", "XAU", "XAG", "XPT", "XPD", "WTI", "USOIL", "BRENT",
    "NATGAS", "DXY", "EUR", "GBP", "AUD", "JPY", "CHF", "CAD", "PAXG",
}
EXCLUDED_SYMBOLS = {
    "XAUUSDT", "XAGUSDT", "SOXLUSDT", "USDCUSDT", "FDUSDUSDT", "TUSDUSDT",
    "USDPUSDT", "BUSDUSDT", "EURUSDT", "GBPUSDT", "AUDUSDT", "JPYUSDT",
    "BTCDOMUSDT", "DEFIUSDT", "PAXGUSDT",
}
_NON_CRYPTO_SUBTYPE_KW = (
    "stock", "xstock", "tradfi", "equity", "equities", "commodity",
    "commodities", "metal", "forex", "fx", "index", "etf", "rwa",
)

MAIN_MENU = ReplyKeyboardMarkup(
    [
        ["🎯 Снайпер 80%", "📊 Аналітика"],
        ["🧪 Всі тести", "⚙️ Налаштування"],
    ],
    resize_keyboard=True,
)

# ==============================================================================
# ГЛОБАЛЬНІ КЕШІ (HTTP + АНТИСПАМ)
# ==============================================================================

BINANCE_RATE_LIMIT_UNTIL: float = 0.0
BINANCE_CACHE: Dict[str, Tuple[float, Any]] = {}
_DYNAMIC_NON_CRYPTO_CACHE: Dict[str, Any] = {"ts": 0.0, "symbols": set()}
SIGNAL_CACHE: Dict[str, float] = {}

# ==============================================================================
# ХЕЛПЕРИ ФОРМАТУВАННЯ
# ==============================================================================

def escape_html(text: str) -> str:
    return (
        str(text or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def fmt_price(val: Any) -> str:
    try:
        v = float(val)
        if not np.isfinite(v):
            return "0.00"
    except Exception:
        return "0.00"
    av = abs(v)
    if av >= 1000:
        return f"{v:,.2f}"
    if av >= 10:
        return f"{v:.3f}"
    if av >= 1:
        return f"{v:.4f}"
    if av >= 0.01:
        return f"{v:.5f}"
    if av >= 0.0001:
        return f"{v:.6f}"
    return f"{v:.8f}"


def fmt_signed_usd(val: float) -> str:
    v = float(val or 0.0)
    return f"+${v:.2f}" if v >= 0 else f"-${abs(v):.2f}"


def fmt_wall_usd(usd: float) -> str:
    v = abs(float(usd or 0.0))
    if v >= 1_000_000.0:
        return f"${v / 1_000_000.0:.2f}M"
    if v >= 1_000.0:
        return f"${v / 1_000.0:.0f}k"
    return f"${v:.0f}"


def get_utc_session_code(dt: Optional[datetime] = None) -> str:
    now = dt or datetime.now(timezone.utc)
    h = int(now.hour)
    if 0 <= h < 8:
        return "ASIA"
    if 8 <= h < 13:
        return "LONDON"
    if 13 <= h < 17:
        return "LDN_NY"
    if 17 <= h < 22:
        return "NY"
    return "ROLLOVER"


# ==============================================================================
# НАДІЙНЕ ЗБЕРЕЖЕННЯ ДАНИХ (ATOMIC + BACKUP + ANTI-WIPE)
# ==============================================================================

def load_settings() -> Dict[str, Any]:
    with _FILE_IO_THREAD_LOCK:
        for cand in (SETTINGS_FILE, SETTINGS_FILE + ".bak"):
            if not os.path.exists(cand):
                continue
            try:
                with open(cand, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    data.setdefault("bank", DEFAULT_BANK)
                    data.setdefault("start_bank", DEFAULT_BANK)
                    data.setdefault("auto_enabled", True)
                    data.setdefault("notify_signals", True)
                    data.setdefault("channel_id", ENV_CHANNEL_ID)
                    data.setdefault("chat_ids", [])
                    if ENV_CHANNEL_ID and not data.get("channel_id"):
                        data["channel_id"] = ENV_CHANNEL_ID
                    return data
            except Exception as exc:
                logger.warning("load_settings(%s) error: %s", cand, exc)
    return {
        "bank": DEFAULT_BANK,
        "start_bank": DEFAULT_BANK,
        "auto_enabled": True,
        "notify_signals": True,
        "channel_id": ENV_CHANNEL_ID,
        "chat_ids": [],
    }


def save_settings(data: Dict[str, Any]) -> None:
    tmp = SETTINGS_FILE + ".tmp"
    bak = SETTINGS_FILE + ".bak"
    with _FILE_IO_THREAD_LOCK:
        try:
            os.makedirs(os.path.dirname(SETTINGS_FILE) or ".", exist_ok=True)
            if os.path.exists(SETTINGS_FILE) and os.path.getsize(SETTINGS_FILE) > 10:
                try:
                    with open(SETTINGS_FILE, "rb") as sf, open(bak, "wb") as bf:
                        bf.write(sf.read())
                except Exception:
                    pass
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, SETTINGS_FILE)
        except Exception as exc:
            logger.warning("save_settings error: %s", exc)


async def async_save_settings(data: Dict[str, Any]) -> None:
    async with FILE_IO_LOCK:
        await asyncio.to_thread(save_settings, data)


SETTINGS = load_settings()


def get_bank() -> float:
    try:
        v = float(SETTINGS.get("bank", DEFAULT_BANK))
        if v >= 10.0:
            return round(v, 2)
    except Exception:
        pass
    SETTINGS["bank"] = DEFAULT_BANK
    return DEFAULT_BANK


def register_chat_id(chat_id: int) -> None:
    cids = SETTINGS.setdefault("chat_ids", [])
    if int(chat_id) not in cids:
        cids.append(int(chat_id))
        SETTINGS["chat_ids"] = cids[-20:]
        save_settings(SETTINGS)


def ensure_trades_file() -> str:
    if not os.path.exists(TRADES_FILE):
        with _FILE_IO_THREAD_LOCK:
            try:
                os.makedirs(os.path.dirname(TRADES_FILE) or ".", exist_ok=True)
                if not os.path.exists(TRADES_FILE):
                    tmp = TRADES_FILE + ".tmp"
                    with open(tmp, "w", encoding="utf-8") as f:
                        json.dump([], f, ensure_ascii=False, indent=2)
                    os.replace(tmp, TRADES_FILE)
            except Exception as exc:
                logger.warning("ensure_trades_file error: %s", exc)
    return TRADES_FILE


def load_trades() -> List[Dict[str, Any]]:
    ensure_trades_file()
    bak = TRADES_FILE + ".bak"
    with _FILE_IO_THREAD_LOCK:
        for cand in (TRADES_FILE, bak):
            if not os.path.exists(cand):
                continue
            try:
                with open(cand, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, list):
                    return [t for t in data if isinstance(t, dict)]
                if isinstance(data, dict) and isinstance(data.get("trades"), list):
                    return [t for t in data["trades"] if isinstance(t, dict)]
            except Exception as exc:
                logger.warning("load_trades(%s) error: %s", cand, exc)
    return []


def save_trades(items: List[Dict[str, Any]], allow_clear: bool = False) -> None:
    tmp = TRADES_FILE + ".tmp"
    bak = TRADES_FILE + ".bak"
    clean = [dict(t) for t in (items or [])[-1000:] if isinstance(t, dict)]
    with _FILE_IO_THREAD_LOCK:
        try:
            os.makedirs(os.path.dirname(TRADES_FILE) or ".", exist_ok=True)
            existing_cnt = 0
            if os.path.exists(TRADES_FILE):
                try:
                    with open(TRADES_FILE, "r", encoding="utf-8") as rf:
                        cur = json.load(rf)
                    if isinstance(cur, list):
                        existing_cnt = len(cur)
                    elif isinstance(cur, dict) and isinstance(cur.get("trades"), list):
                        existing_cnt = len(cur["trades"])
                except Exception:
                    existing_cnt = 0
            if (not allow_clear) and existing_cnt > 0 and len(clean) < existing_cnt:
                logger.error("ANTI-WIPE BLOCKED save_trades: %d -> %d", existing_cnt, len(clean))
                return
            if existing_cnt > 0 and os.path.exists(TRADES_FILE):
                try:
                    with open(TRADES_FILE, "rb") as sf, open(bak, "wb") as bf:
                        bf.write(sf.read())
                except Exception:
                    pass
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(clean, f, ensure_ascii=False, indent=2)
            os.replace(tmp, TRADES_FILE)
        except Exception as exc:
            logger.warning("save_trades error: %s", exc)


async def async_save_trades(items: List[Dict[str, Any]], allow_clear: bool = False) -> None:
    async with FILE_IO_LOCK:
        await asyncio.to_thread(save_trades, items, allow_clear)


# ==============================================================================
# СИСТЕМА САМОНАВЧАННЯ ТА М'ЯКОГО ЗАХИСТУ ГОДИН (POST-MORTEM)
# ==============================================================================

def _default_lessons() -> Dict[str, Any]:
    return {
        "lessons": [],
        "condition_streaks": {},
        "blacklist": {},
        "hour_streaks": {},
        "blacklisted_hours": {},
    }


def load_lessons() -> Dict[str, Any]:
    with _FILE_IO_THREAD_LOCK:
        if os.path.exists(LESSONS_FILE):
            try:
                with open(LESSONS_FILE, "r", encoding="utf-8") as f:
                    d = json.load(f)
                if isinstance(d, dict):
                    base = _default_lessons()
                    base.update(d)
                    return base
            except Exception as exc:
                logger.warning("load_lessons error: %s", exc)
    return _default_lessons()


def save_lessons(data: Dict[str, Any]) -> None:
    tmp = LESSONS_FILE + ".tmp"
    with _FILE_IO_THREAD_LOCK:
        try:
            os.makedirs(os.path.dirname(LESSONS_FILE) or ".", exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, LESSONS_FILE)
        except Exception as exc:
            logger.warning("save_lessons error: %s", exc)


def prune_expired_hour_bans(data: Dict[str, Any], now_ts: Optional[float] = None, persist: bool = False) -> bool:
    now = float(now_ts if now_ts is not None else time.time())
    bl_h = data.get("blacklisted_hours")
    if not isinstance(bl_h, dict):
        return False
    removed = False
    for hk in list(bl_h.keys()):
        info = bl_h.get(hk)
        ts = float(info.get("ts", 0.0) or 0.0) if isinstance(info, dict) else 0.0
        if ts > 0 and (now - ts) >= HOUR_SOFT_BAN_TTL_SEC:
            bl_h.pop(hk, None)
            removed = True
    if removed and persist:
        save_lessons(data)
    return removed


def _condition_key(side: str, btc_trend: str, session_name: str) -> str:
    return f"{str(side).upper()}|{str(btc_trend or 'NEUTRAL').upper()}|{str(session_name or 'NY').upper()}"


def get_soft_learning_margin_mult(
    hour_utc: int,
    side: str = "",
    btc_trend: str = "",
    session_name: str = "",
    now_ts: Optional[float] = None,
) -> Tuple[float, str]:
    """
    М'яке навчання: у ризиковану годину UTC (після 2 SL) зменшуємо маржу до 5% (0.5x),
    не вимикаючи торгівлю повністю.
    """
    data = load_lessons()
    prune_expired_hour_bans(data, now_ts=now_ts, persist=True)
    hk = str(int(hour_utc) % 24)
    bl_h = data.get("blacklisted_hours") or {}
    if hk in bl_h:
        return 0.5, f"ризикована година {int(hk):02d}:00 UTC (маржа 5%)"
    if side and session_name:
        ck = _condition_key(side, btc_trend, session_name)
        st = int((data.get("condition_streaks") or {}).get(ck, 0) or 0)
        if st >= 2:
            return 0.5, f"обережний режим після {st} SL ({ck})"
    return 1.0, ""


def check_lessons_allowed(side: str, btc_trend: str, session_name: str) -> Tuple[bool, str]:
    """Жорсткий блок лише при критичній серії 3+ SL поспіль в однакових умовах."""
    data = load_lessons()
    ck = _condition_key(side, btc_trend, session_name)
    bl = data.get("blacklist") or {}
    if ck in bl:
        info = bl[ck]
        return False, str(info.get("reason") or ck) if isinstance(info, dict) else ck
    return True, ""


def record_win_lesson_reset() -> None:
    data = load_lessons()
    changed = False
    if data.get("condition_streaks"):
        data["condition_streaks"] = {}
        changed = True
    if data.get("hour_streaks"):
        data["hour_streaks"] = {}
        changed = True
    if changed:
        save_lessons(data)


def record_sl_lesson(trade: Dict[str, Any], btc_trend: str, hour_utc: int) -> Dict[str, Any]:
    data = load_lessons()
    prune_expired_hour_bans(data, persist=False)
    sym = str(trade.get("symbol") or "").upper()
    side = str(trade.get("side") or "LONG").upper()
    sess = str(trade.get("session_name") or get_utc_session_code())
    pnl = float(trade.get("pnl_eur", 0.0) or 0.0)
    rvol = float(trade.get("rvol_15m", 0.0) or 0.0)
    hk = str(int(hour_utc) % 24)
    ck = _condition_key(side, btc_trend, sess)

    summary = f"#{sym} ({side}) SL {fmt_signed_usd(pnl)} | {int(hk):02d}:00 UTC ({sess}) · BTC {btc_trend} · RVOL {rvol:.1f}x"
    lessons_list = data.setdefault("lessons", [])
    lessons_list.append({
        "ts": time.time(),
        "symbol": sym,
        "side": side,
        "hour_utc": int(hk),
        "condition": ck,
        "summary": summary,
    })
    data["lessons"] = lessons_list[-60:]

    h_streaks = data.setdefault("hour_streaks", {})
    h_cnt = int(h_streaks.get(hk, 0) or 0) + 1
    h_streaks[hk] = h_cnt
    newly_hour_risky = False
    if h_cnt >= 2:
        bl_h = data.setdefault("blacklisted_hours", {})
        if hk not in bl_h:
            newly_hour_risky = True
        bl_h[hk] = {"ts": time.time(), "count": h_cnt, "reason": f"2+ SL о {int(hk):02d}:00 UTC -> маржа 5%"}

    c_streaks = data.setdefault("condition_streaks", {})
    c_cnt = int(c_streaks.get(ck, 0) or 0) + 1
    c_streaks[ck] = c_cnt
    newly_blacklisted = False
    if c_cnt >= 3:
        bl = data.setdefault("blacklist", {})
        if ck not in bl:
            newly_blacklisted = True
        bl[ck] = {"ts": time.time(), "reason": f"3 SL поспіль ({side} / {sess} / BTC {btc_trend})"}

    save_lessons(data)
    return {
        "summary": summary,
        "newly_hour_risky": newly_hour_risky,
        "newly_blacklisted": newly_blacklisted,
    }


# ==============================================================================
# МЕРЕЖЕВИЙ ШАР BINANCE FUTURES API (ТАЙМАУТ + КЕШ + ЗАХИСТ ВІД 429)
# ==============================================================================

def _make_http_session(total_timeout: float = 25.0) -> aiohttp.ClientSession:
    return aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=total_timeout, connect=6.0, sock_read=10.0),
        connector=aiohttp.TCPConnector(limit=24, ttl_dns_cache=300),
    )


def _cache_ttl(url: str) -> float:
    if "/klines" in url:
        return 15.0
    if "/ticker/" in url:
        return 5.0
    if "/premiumIndex" in url:
        return 30.0
    return 0.0


async def fetch_json(
    session: aiohttp.ClientSession,
    url: str,
    params: Optional[Dict[str, Any]] = None,
    timeout_sec: float = 5.0,
) -> Any:
    global BINANCE_RATE_LIMIT_UNTIL
    ttl = _cache_ttl(url)
    cache_key = ""
    if ttl > 0:
        now_ts = time.time()
        p_sig = tuple(sorted((str(k), str(v)) for k, v in (params or {}).items()))
        cache_key = f"{url}|{p_sig}"
        cached = BINANCE_CACHE.get(cache_key)
        if cached and (now_ts - float(cached[0])) < ttl:
            return cached[1]

    try:
        async with session.get(
            url,
            params=params,
            headers=HTTP_HEADERS,
            timeout=aiohttp.ClientTimeout(total=max(1.5, min(timeout_sec, 6.0)), connect=3.0),
        ) as resp:
            if resp.status == 200:
                data = await resp.json(content_type=None)
                if ttl > 0 and cache_key:
                    now_put = time.time()
                    if len(BINANCE_CACHE) > 500:
                        for ek in list(BINANCE_CACHE.keys())[:200]:
                            BINANCE_CACHE.pop(ek, None)
                    BINANCE_CACHE[cache_key] = (now_put, data)
                return data
            if resp.status in {418, 429}:
                BINANCE_RATE_LIMIT_UNTIL = max(BINANCE_RATE_LIMIT_UNTIL, time.time() + 25.0)
                logger.warning("Binance HTTP %s rate limit on %s — cooldown 25s", resp.status, url)
    except asyncio.TimeoutError:
        logger.debug("Timeout on %s", url)
    except Exception as exc:
        logger.debug("fetch_json error %s: %s", url, exc)
    return None


def is_blacklisted_non_crypto(symbol: str, dynamic_excl: Optional[set] = None) -> bool:
    sym = str(symbol or "").upper().strip()
    if not sym or sym in EXCLUDED_SYMBOLS:
        return True
    if dynamic_excl and sym in dynamic_excl:
        return True
    base = sym[:-4] if (sym.endswith("USDT") and len(sym) > 4) else sym
    if base in STOCK_BLACKLIST:
        return True
    if base.endswith("X") and len(base) >= 3 and base[:-1] in STOCK_BLACKLIST:
        return True
    return False


async def get_dynamic_non_crypto_symbols(session: aiohttp.ClientSession) -> set:
    now_ts = time.time()
    if _DYNAMIC_NON_CRYPTO_CACHE["symbols"] and (now_ts - float(_DYNAMIC_NON_CRYPTO_CACHE["ts"])) < 21600.0:
        return _DYNAMIC_NON_CRYPTO_CACHE["symbols"]
    found = set()
    info = await fetch_json(session, f"{BINANCE_FAPI}/fapi/v1/exchangeInfo", timeout_sec=6.0)
    if isinstance(info, dict) and isinstance(info.get("symbols"), list):
        for s_obj in info["symbols"]:
            if not isinstance(s_obj, dict):
                continue
            s_name = str(s_obj.get("symbol", "")).upper()
            subtypes = s_obj.get("underlyingSubType") or []
            u_type = str(s_obj.get("underlyingType", "")).lower()
            joined = " ".join(str(x).lower() for x in subtypes) + " " + u_type
            if s_name and any(kw in joined for kw in _NON_CRYPTO_SUBTYPE_KW):
                found.add(s_name)
    _DYNAMIC_NON_CRYPTO_CACHE["ts"] = now_ts
    if found:
        _DYNAMIC_NON_CRYPTO_CACHE["symbols"] = found
    return _DYNAMIC_NON_CRYPTO_CACHE["symbols"]


async def get_top_usdt_perps(
    session: aiohttp.ClientSession,
    limit: int = TOP_COINS_LIMIT,
    min_quote_vol: float = MIN_VOL_24H_USD,
) -> List[Dict[str, Any]]:
    data, dyn_excl = await asyncio.gather(
        fetch_json(session, f"{BINANCE_FAPI}/fapi/v1/ticker/24hr", timeout_sec=6.0),
        get_dynamic_non_crypto_symbols(session),
    )
    if not isinstance(data, list):
        return []
    perps = []
    for item in data:
        if not isinstance(item, dict):
            continue
        sym = str(item.get("symbol", "")).upper()
        if not sym.endswith("USDT") or "_" in sym or is_blacklisted_non_crypto(sym, dyn_excl):
            continue
        qvol = float(item.get("quoteVolume", 0.0) or 0.0)
        if qvol < min_quote_vol:
            continue
        perps.append(item)
    perps.sort(key=lambda x: float(x.get("quoteVolume", 0.0) or 0.0), reverse=True)
    return perps[:limit]


# ==============================================================================
# МАТЕМАТИЧНІ ІНДИКАТОРИ ТА ФІЛЬТРИ СТРАТЕГІЇ «🎯 СНАЙПЕР 80%»
# ==============================================================================

def calc_rsi(series: pd.Series, period: int = 14) -> float:
    if len(series) < period + 1:
        return 50.0
    delta = series.diff()
    gain = delta.clip(lower=0.0).rolling(period).mean()
    loss = (-delta.clip(upper=0.0)).rolling(period).mean()
    rs = gain / loss.replace(0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    val = rsi.iloc[-1]
    return float(val) if pd.notna(val) and np.isfinite(val) else 50.0


def calc_adx_14(klines: List[Any], period: int = 14) -> float:
    if not isinstance(klines, list) or len(klines) < period * 2 + 2:
        return 0.0
    try:
        high = pd.Series([float(r[2]) for r in klines], dtype=float)
        low = pd.Series([float(r[3]) for r in klines], dtype=float)
        close = pd.Series([float(r[4]) for r in klines], dtype=float)

        up_m = high.diff()
        down_m = -low.diff()
        plus_dm = np.where((up_m > down_m) & (up_m > 0), up_m, 0.0)
        minus_dm = np.where((down_m > up_m) & (down_m > 0), down_m, 0.0)

        tr = pd.concat([(high - low), (high - close.shift(1)).abs(), (low - close.shift(1)).abs()], axis=1).max(axis=1)
        alpha = 1.0 / float(period)
        atr = tr.ewm(alpha=alpha, adjust=False).mean()
        plus_di = 100.0 * pd.Series(plus_dm).ewm(alpha=alpha, adjust=False).mean() / atr.replace(0, np.nan)
        minus_di = 100.0 * pd.Series(minus_dm).ewm(alpha=alpha, adjust=False).mean() / atr.replace(0, np.nan)
        dx = 100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)
        adx = dx.ewm(alpha=alpha, adjust=False).mean()
        val = adx.iloc[-1]
        return round(float(val), 1) if pd.notna(val) and np.isfinite(val) else 0.0
    except Exception:
        return 0.0


def calc_unified_15m_delta(kl_5m: List[Any]) -> Dict[str, Any]:
    """Синхронізована 15m Дельта (Buy% / Sell% / Net USD) з 3 останніх 5m свічок."""
    if not isinstance(kl_5m, list) or len(kl_5m) < 3:
        return {"buy_pct": 50.0, "sell_pct": 50.0, "net_usd": 0.0, "valid": False}
    try:
        bars = kl_5m[-3:]
        tot_q = sum(float(r[7]) for r in bars)
        buy_q = sum(float(r[10]) for r in bars)
        if tot_q <= 0:
            return {"buy_pct": 50.0, "sell_pct": 50.0, "net_usd": 0.0, "valid": False}
        buy_p = round(max(0.0, min(100.0, (buy_q / tot_q) * 100.0)), 1)
        sell_p = round(100.0 - buy_p, 1)
        net_u = round(2.0 * buy_q - tot_q, 0)
        return {"buy_pct": buy_p, "sell_pct": sell_p, "net_usd": net_u, "valid": True}
    except Exception:
        return {"buy_pct": 50.0, "sell_pct": 50.0, "net_usd": 0.0, "valid": False}


def detect_15m_sweep(kl_15m: List[Any], cur_px: float, side: str) -> bool:
    """Класичний Liquidity Sweep 15m (прокол 10-свічкового екстремуму + повернення назад)."""
    if len(kl_15m) < 14 or cur_px <= 0:
        return False
    prev_10 = kl_15m[-12:-2]
    bar = kl_15m[-2]
    prev_lo = min(float(r[3]) for r in prev_10)
    prev_hi = max(float(r[2]) for r in prev_10)
    b_hi, b_lo, b_cl = float(bar[2]), float(bar[3]), float(bar[4])
    b_q = float(bar[7])
    b_buy = float(bar[10])
    delta = 2.0 * b_buy - b_q
    if side == "LONG":
        return (b_lo < prev_lo) and (b_cl > prev_lo) and (cur_px >= prev_lo) and (delta > 0)
    return (b_hi > prev_hi) and (b_cl < prev_hi) and (cur_px <= prev_hi) and (delta < 0)


def detect_15m_divergence(kl_15m: List[Any], side: str) -> bool:
    """RSI(14) дивергенція на 15m із виснаженням протилежного обсягу."""
    if len(kl_15m) < 35:
        return False
    try:
        closes = [float(r[4]) for r in kl_15m]
        highs = [float(r[2]) for r in kl_15m]
        lows = [float(r[3]) for r in kl_15m]
        qvols = [float(r[7]) for r in kl_15m]
        buys = [float(r[10]) for r in kl_15m]
        sells = [max(0.0, q - b) for q, b in zip(qvols, buys)]

        ser_c = pd.Series(closes, dtype=float)
        d = ser_c.diff()
        rs = d.clip(lower=0.0).rolling(14).mean() / (-d.clip(upper=0.0)).rolling(14).mean().replace(0, np.nan)
        rsi_v = (100.0 - (100.0 / (1.0 + rs))).fillna(50.0).values

        if side == "LONG":
            w1, w2 = lows[-20:-10], lows[-10:-1]
            r1, r2 = rsi_v[-20:-10], rsi_v[-10:-1]
            i1, i2 = int(np.argmin(w1)), int(np.argmin(w2))
            sell_prev = sum(sells[-6:-3]) / 3.0
            sell_now = sum(sells[-3:-1]) / 2.0
            return (w2[i2] < w1[i1] * 0.9985) and (r2[i2] > r1[i1] + 2.5) and (r2[-1] < 54.0) and (sell_prev > 0 and sell_now < sell_prev * 0.90)
        else:
            w1, w2 = highs[-20:-10], highs[-10:-1]
            r1, r2 = rsi_v[-20:-10], rsi_v[-10:-1]
            i1, i2 = int(np.argmax(w1)), int(np.argmax(w2))
            buy_prev = sum(buys[-6:-3]) / 3.0
            buy_now = sum(buys[-3:-1]) / 2.0
            return (w2[i2] > w1[i1] * 1.0015) and (r2[i2] < r1[i1] - 2.5) and (r2[-1] > 46.0) and (buy_prev > 0 and buy_now < buy_prev * 0.90)
    except Exception:
        return False


def check_5m_confirmation_candle(kl_5m: Any, is_long: bool) -> Tuple[bool, str]:
    """
    Крок 4: Чиста 5m свічка підтвердження:
      - Остання закрита 5m свічка нашого кольору (зелена LONG / червона SHORT).
      - Хвіст відбою проти угоди <= 45% діапазону свічки.
    """
    if not isinstance(kl_5m, list) or len(kl_5m) < 4:
        return False, "мало 5m свічок"
    bar = kl_5m[-2]
    o, h, l, c = float(bar[1]), float(bar[2]), float(bar[3]), float(bar[4])
    rng = max(h - l, 1e-9)
    if is_long:
        if c <= o:
            return False, "5m свічка червона"
        if ((h - c) / rng) > 0.45:
            return False, "верхній хвіст відбою > 45%"
        return True, "5m зелена чиста"
    else:
        if c >= o:
            return False, "5m свічка зелена"
        if ((c - l) / rng) > 0.45:
            return False, "нижній хвіст відбою > 45%"
        return True, "5m червона чиста"


def check_antifomo_5m(kl_5m: Any, cur_px: float, is_long: bool) -> Tuple[bool, str]:
    """Anti-FOMO 5m: не входимо в перегріту свічку або далеко від 5m EMA20."""
    if not isinstance(kl_5m, list) or len(kl_5m) < 20 or cur_px <= 0:
        return False, ""
    try:
        closes = [float(r[4]) for r in kl_5m]
        opens = [float(r[1]) for r in kl_5m]
        ref_15 = opens[-3]
        chg_15 = ((cur_px - ref_15) / ref_15 * 100.0) if ref_15 > 0 else 0.0
        ser = pd.Series(closes, dtype=float)
        rsi_5m = calc_rsi(ser, 14)
        ema20 = float(ser.ewm(span=20, adjust=False).mean().iloc[-1])
        dist_ema = ((cur_px - ema20) / ema20 * 100.0) if ema20 > 0 else 0.0

        if is_long:
            if chg_15 > 2.2 or rsi_5m > 70.0 or dist_ema > 1.3:
                return True, f"Anti-FOMO LONG (15m {chg_15:+.1f}%, RSI {rsi_5m:.0f}, EMA {dist_ema:+.1f}%)"
        else:
            if chg_15 < -2.2 or rsi_5m < 30.0 or dist_ema < -1.3:
                return True, f"Anti-FOMO SHORT (15m {chg_15:+.1f}%, RSI {rsi_5m:.0f}, EMA {dist_ema:+.1f}%)"
    except Exception:
        pass
    return False, ""


def check_orderbook_wall_against(depth: Any, cur_px: float, is_long: bool) -> bool:
    """Блокує вхід, якщо в межах 1.5% стоїть щільна стіна ліквідності ПРОТИ нас."""
    if not isinstance(depth, dict) or cur_px <= 0:
        return False
    bids = depth.get("bids") or []
    asks = depth.get("asks") or []
    if not bids or not asks:
        return False
    try:
        min_dn, max_up = cur_px * 0.985, cur_px * 1.015
        b_usd = [float(p) * float(q) for p, q in bids if float(p) >= min_dn and float(q) > 0]
        a_usd = [float(p) * float(q) for p, q in asks if float(p) <= max_up and float(q) > 0]
        tot_b, tot_a = sum(b_usd), sum(a_usd)
        if tot_b <= 0 or tot_a <= 0:
            return False
        if is_long:
            return (tot_a > tot_b * 1.85) or (max(a_usd) >= tot_b * 0.35 and max(a_usd) > max(b_usd) * 2.2)
        return (tot_b > tot_a * 1.85) or (max(b_usd) >= tot_a * 0.35 and max(b_usd) > max(a_usd) * 2.2)
    except Exception:
        return False


def find_liquidity_magnet_from_depth(depth: Any, cur_px: float, is_long: bool) -> Dict[str, Any]:
    """Шукає найбільшу стіну-магніт у бік тейку (1%–3.5% від ціни) для точного TP1."""
    empty = {"found": False, "wall_price": None, "wall_usd": 0.0}
    if not isinstance(depth, dict) or cur_px <= 0:
        return empty
    # Для LONG ціль — стіна ASK вище ціни; для SHORT — стіна BID нижче ціни
    levels = depth.get("asks") if is_long else depth.get("bids")
    if not isinstance(levels, list) or not levels:
        return empty
    lo_b = cur_px * (1.010 if is_long else 0.965)
    hi_b = cur_px * (1.035 if is_long else 0.990)
    step = max(cur_px * 0.0015, 1e-9)
    buckets: Dict[int, List[float]] = {}
    for row in levels:
        try:
            p, q = float(row[0]), float(row[1])
            if p <= 0 or q <= 0 or not (lo_b <= p <= hi_b):
                continue
            usd = p * q
            bid = int(p / step)
            if bid not in buckets:
                buckets[bid] = [usd, p * usd]
            else:
                buckets[bid][0] += usd
                buckets[bid][1] += p * usd
        except Exception:
            continue
    if not buckets:
        return empty
    best_u, best_w = max(buckets.values(), key=lambda x: x[0])
    if best_u < 15_000.0:
        return empty
    return {"found": True, "wall_price": best_w / best_u, "wall_usd": round(best_u, 2)}


def calc_sniper80_sizing(
    cur_bank: float,
    cur_px: float,
    atr_14_15m: float,
    is_long: bool,
    margin_mult: float = 1.0,
) -> Dict[str, Any]:
    """
    Розрахунок позиції із жорсткою стелею збитку <= $6.00 (MAX_LOSS_USD)
    та динамічним стопом 0.75%–1.80% (1.3×ATR 15m).
    """
    sl_dist = min(0.0180, max(0.0075, (1.3 * atr_14_15m) / max(cur_px, 1e-9)))
    sl_px = cur_px * (1.0 - sl_dist) if is_long else cur_px * (1.0 + sl_dist)
    leverage = 25 if sl_dist <= 0.0135 else 20

    eff_mult = max(0.25, min(1.0, float(margin_mult or 1.0)))
    base_margin = round(max(1.0, float(cur_bank) * (MARGIN_PCT / 100.0) * eff_mult), 2)
    max_risk_usd = round(min(base_margin * 1.15, MAX_LOSS_USD), 2)

    raw_pos = base_margin * float(leverage)
    raw_risk = raw_pos * sl_dist
    if raw_risk > max_risk_usd and sl_dist > 0:
        margin_eur = max(0.50, math.floor((max_risk_usd / (float(leverage) * sl_dist)) * 100.0) / 100.0)
        pos_eur = round(margin_eur * float(leverage), 1)
        risk_eur = round(pos_eur * sl_dist, 2)
    else:
        margin_eur = base_margin
        pos_eur = round(raw_pos, 1)
        risk_eur = round(raw_risk, 2)

    return {
        "sl_dist": sl_dist,
        "sl_px": sl_px,
        "leverage": leverage,
        "margin_eur": margin_eur,
        "margin_pct": round((margin_eur / max(float(cur_bank), 1.0)) * 100.0, 2),
        "pos_eur": pos_eur,
        "risk_eur": risk_eur,
    }


def calc_atr_trailing_sl(
    is_long: bool,
    cur_price: float,
    cur_sl: float,
    atr14: float,
    be_price: float,
    mult: float = 1.5,
) -> float:
    """ATR(14) трейлінг-стоп: рухається ТІЛЬКИ в бік прибутку й не гірше за БУ."""
    if cur_price <= 0 or atr14 <= 0 or not np.isfinite(atr14):
        return cur_sl
    if is_long:
        cand = max(cur_price - mult * atr14, be_price)
        return cand if cand > cur_sl else cur_sl
    cand = min(cur_price + mult * atr14, be_price)
    return cand if (cur_sl <= 0 or cand < cur_sl) else cur_sl


# ==============================================================================
# СКАНЕР «🎯 СНАЙПЕР 80%» + ЗАПИС УГОД + SMART SWAP (РОТАЦІЯ КАПІТАЛУ)
# ==============================================================================

async def scan_sniper80_candidates(
    cur_bank: float,
    top_limit: int = TOP_COINS_LIMIT,
    max_signals: int = 2,
    respect_antispam: bool = True,
) -> List[Dict[str, Any]]:
    now_ts = time.time()
    utc_dt = datetime.now(timezone.utc)
    cur_hour_utc = int(utc_dt.hour)
    session_code = get_utc_session_code(utc_dt)
    hour_mult, soft_why = get_soft_learning_margin_mult(cur_hour_utc, now_ts=now_ts)
    if hour_mult < 1.0:
        logger.warning("⚠️ Ризикована година: маржа зменшена до 5%% (%s)", soft_why)

    async with _make_http_session(total_timeout=90.0) as session:
        btc_15m, top_pool, prem_all, dyn_excl = await asyncio.gather(
            fetch_json(session, f"{BINANCE_FAPI}/fapi/v1/klines", {"symbol": "BTCUSDT", "interval": "15m", "limit": 24}),
            get_top_usdt_perps(session, limit=top_limit, min_quote_vol=MIN_VOL_24H_USD),
            fetch_json(session, f"{BINANCE_FAPI}/fapi/v1/premiumIndex"),
            get_dynamic_non_crypto_symbols(session),
        )
        if not top_pool:
            return []

        btc_45m, btc_1h = 0.0, 0.0
        if isinstance(btc_15m, list) and len(btc_15m) >= 5:
            try:
                bc = [float(r[4]) for r in btc_15m]
                if bc[-4] > 0:
                    btc_45m = round((bc[-1] - bc[-4]) / bc[-4] * 100.0, 2)
                if bc[-5] > 0:
                    btc_1h = round((bc[-1] - bc[-5]) / bc[-5] * 100.0, 2)
            except Exception:
                pass

        btc_block_long = (btc_45m <= -BTC_BLOCK_45M_PCT) or (btc_1h <= -BTC_BLOCK_1H_PCT)
        btc_block_short = (btc_45m >= BTC_BLOCK_45M_PCT) or (btc_1h >= BTC_BLOCK_1H_PCT)
        btc_trend = "BEARISH" if btc_block_long else ("BULLISH" if btc_block_short else "NEUTRAL")

        funding_map: Dict[str, float] = {}
        if isinstance(prem_all, list):
            for row in prem_all:
                if isinstance(row, dict) and row.get("symbol") and row.get("lastFundingRate") is not None:
                    try:
                        funding_map[str(row["symbol"]).upper()] = round(float(row["lastFundingRate"]) * 100.0, 4)
                    except Exception:
                        pass

        sem = asyncio.Semaphore(3)

        async def _eval_one(item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            sym = str(item.get("symbol", "")).upper()
            if not sym or is_blacklisted_non_crypto(sym, dyn_excl):
                return None
            if respect_antispam and (now_ts - float(SIGNAL_CACHE.get(sym, 0.0)) < ANTISPAM_SEC):
                return None
            cur_px = float(item.get("lastPrice", 0.0) or 0.0)
            if cur_px <= 0:
                return None
            funding_pct = funding_map.get(sym, 0.0)

            async with sem:
                if time.time() < BINANCE_RATE_LIMIT_UNTIL:
                    return None
                kl_15m, kl_1h, kl_4h = await asyncio.gather(
                    fetch_json(session, f"{BINANCE_FAPI}/fapi/v1/klines", {"symbol": sym, "interval": "15m", "limit": 50}),
                    fetch_json(session, f"{BINANCE_FAPI}/fapi/v1/klines", {"symbol": sym, "interval": "1h", "limit": 60}),
                    fetch_json(session, f"{BINANCE_FAPI}/fapi/v1/klines", {"symbol": sym, "interval": "4h", "limit": 60}),
                )
                await asyncio.sleep(0.04)

            if (
                not isinstance(kl_15m, list) or len(kl_15m) < 35
                or not isinstance(kl_1h, list) or len(kl_1h) < 52
                or not isinstance(kl_4h, list) or len(kl_4h) < 52
            ):
                return None

            # 1) Суворий трендовий фільтр 1H + 4H EMA20/50
            try:
                c1h = pd.Series([float(r[4]) for r in kl_1h], dtype=float)
                ema20_1h = float(c1h.ewm(span=20, adjust=False).mean().iloc[-1])
                ema50_1h = float(c1h.ewm(span=50, adjust=False).mean().iloc[-1])

                c4h = pd.Series([float(r[4]) for r in kl_4h], dtype=float)
                ema20_4h = float(c4h.ewm(span=20, adjust=False).mean().iloc[-1])
                ema50_4h = float(c4h.ewm(span=50, adjust=False).mean().iloc[-1])
            except Exception:
                return None

            trend_4h_down = (cur_px < ema20_4h and ema20_4h < ema50_4h * 0.998)
            trend_4h_up = (cur_px > ema20_4h and ema20_4h > ema50_4h * 1.002)

            long_htf = (cur_px > ema50_1h) and (ema20_1h >= ema50_1h * 0.999) and (not trend_4h_down)
            short_htf = (cur_px < ema50_1h) and (ema20_1h <= ema50_1h * 1.001) and (not trend_4h_up)
            if not (long_htf or short_htf):
                return None

            side = "LONG" if long_htf else "SHORT"
            is_long = (side == "LONG")

            if (is_long and btc_block_long) or ((not is_long) and btc_block_short):
                return None
            if (is_long and funding_pct >= 0.04) or ((not is_long) and funding_pct <= -0.04):
                return None

            ok_ls, _ = check_lessons_allowed(side, btc_trend, session_code)
            if not ok_ls:
                return None

            # 2) Снайперські 15m фільтри: RVOL >= 1.6x, Дельта >= 56%, ADX >= 20, VWAP <= 1.05%
            try:
                q_prev = [float(r[7]) for r in kl_15m[-14:-2]]
                avg_q = (sum(q_prev) / len(q_prev)) if q_prev else 1.0
                rvol_15m = round(float(kl_15m[-2][7]) / avg_q, 2) if avg_q > 0 else 0.0
                if rvol_15m < MIN_RVOL_15M:
                    return None

                vol_2 = sum(float(r[7]) for r in kl_15m[-2:])
                buy_2 = sum(float(r[10]) for r in kl_15m[-2:])
                buy_pct = round((buy_2 / vol_2) * 100.0, 1) if vol_2 > 0 else 50.0
                sell_pct = round(100.0 - buy_pct, 1)
                if (is_long and buy_pct < MIN_DELTA_PCT) or ((not is_long) and sell_pct < MIN_DELTA_PCT):
                    return None

                adx_15m = calc_adx_14(kl_15m, 14)
                if adx_15m < MIN_ADX_15M:
                    return None

                c15 = pd.Series([float(r[4]) for r in kl_15m], dtype=float)
                h15 = pd.Series([float(r[2]) for r in kl_15m], dtype=float)
                l15 = pd.Series([float(r[3]) for r in kl_15m], dtype=float)
                v15 = pd.Series([float(r[5]) for r in kl_15m], dtype=float)
                ema20_15m = float(c15.ewm(span=20, adjust=False).mean().iloc[-1])

                tr15 = pd.concat([(h15 - l15), (h15 - c15.shift(1)).abs(), (l15 - c15.shift(1)).abs()], axis=1).max(axis=1)
                atr_14 = float(tr15.tail(14).mean())
                if not np.isfinite(atr_14) or atr_14 <= 0:
                    return None

                tp24 = ((h15 + l15 + c15) / 3.0).tail(24)
                v24 = v15.tail(24)
                vwap_15m = float((tp24 * v24).sum() / float(v24.sum())) if float(v24.sum()) > 0 else cur_px
                vwap_dist = abs(cur_px - vwap_15m) / vwap_15m * 100.0 if vwap_15m > 0 else 99.0
                if vwap_dist > MAX_VWAP_DIST_PCT:
                    return None
            except Exception:
                return None

            # Тригери входу по тренду (конфлюенція)
            triggers: List[str] = []
            if detect_15m_sweep(kl_15m, cur_px, side):
                triggers.append("15m Sweep")
            if detect_15m_divergence(kl_15m, side):
                triggers.append("15m RSI Div")

            b_lo, b_hi = float(kl_15m[-2][3]), float(kl_15m[-2][2])
            b_op, b_cl = float(kl_15m[-2][1]), float(kl_15m[-2][4])
            if is_long:
                if (b_lo <= max(ema20_15m, vwap_15m) * 1.004) and (b_cl > max(b_op, ema20_15m * 0.999)):
                    triggers.append("Відбій EMA20/VWAP")
            else:
                if (b_hi >= min(ema20_15m, vwap_15m) * 0.996) and (b_cl < min(b_op, ema20_15m * 1.001)):
                    triggers.append("Відбій EMA20/VWAP")

            if not triggers:
                return None

            # 3) 5m свічка підтвердження + Anti-FOMO + Top L/S + Стакан / Магніт ліквідності
            async with sem:
                if time.time() < BINANCE_RATE_LIMIT_UNTIL:
                    return None
                kl_5m, top_ls_raw, depth_raw = await asyncio.gather(
                    fetch_json(session, f"{BINANCE_FAPI}/fapi/v1/klines", {"symbol": sym, "interval": "5m", "limit": 25}),
                    fetch_json(session, f"{BINANCE_FAPI}/futures/data/topLongShortPositionRatio", {"symbol": sym, "period": "1h", "limit": 3}),
                    fetch_json(session, f"{BINANCE_FAPI}/fapi/v1/depth", {"symbol": sym, "limit": 500}),
                )
                await asyncio.sleep(0.04)

            c5_ok, _ = check_5m_confirmation_candle(kl_5m, is_long)
            if not c5_ok:
                return None
            fomo_blk, _ = check_antifomo_5m(kl_5m, cur_px, is_long)
            if fomo_blk:
                return None

            top_ls = 1.0
            if isinstance(top_ls_raw, list) and top_ls_raw:
                try:
                    top_ls = round(float(top_ls_raw[-1].get("longShortRatio", 1.0) or 1.0), 2)
                except Exception:
                    top_ls = 1.0
            if (is_long and top_ls < 0.95) or ((not is_long) and top_ls > 1.10):
                return None

            if check_orderbook_wall_against(depth_raw, cur_px, is_long):
                return None

            # 4) Сайзинг (SL <= $6.00 + м'яке навчання) та реалістичний TP1 (+1.15%..+1.65% / Магніт)
            cond_mult, _ = get_soft_learning_margin_mult(cur_hour_utc, side, btc_trend, session_code, now_ts=now_ts)
            eff_mult = min(hour_mult, cond_mult)
            sz = calc_sniper80_sizing(cur_bank, cur_px, atr_14, is_long, margin_mult=eff_mult)
            sl_dist = float(sz["sl_dist"])
            sl_px = float(sz["sl_px"])

            tp1_dist = min(0.0165, max(0.0115, (atr_14 / cur_px) * 1.15))
            tp2_dist = min(0.0360, max(0.0260, tp1_dist * 2.15))
            tp1_px = cur_px * (1.0 + tp1_dist) if is_long else cur_px * (1.0 - tp1_dist)
            tp2_px = cur_px * (1.0 + tp2_dist) if is_long else cur_px * (1.0 - tp2_dist)

            magnet = find_liquidity_magnet_from_depth(depth_raw, cur_px, is_long)
            magnet_px = None
            magnet_usd = 0.0
            if magnet["found"] and magnet["wall_price"]:
                w_px = float(magnet["wall_price"])
                if is_long and (cur_px * 1.010 <= w_px <= cur_px * 1.022):
                    tp1_px = min(tp1_px, w_px * 0.9985)
                    magnet_px, magnet_usd = w_px, float(magnet["wall_usd"])
                elif (not is_long) and (cur_px * 0.978 <= w_px <= cur_px * 0.990):
                    tp1_px = max(tp1_px, w_px * 1.0015)
                    magnet_px, magnet_usd = w_px, float(magnet["wall_usd"])

            conf_pts = len(triggers)
            score = min(
                98,
                84
                + (5 if conf_pts >= 2 else 0)
                + (4 if rvol_15m >= 2.2 else 0)
                + (3 if adx_15m >= 26.0 else 0)
                + (3 if magnet_px is not None else 0),
            )
            is_a_plus = bool((conf_pts >= 2 or score >= 90) and magnet_px is not None)

            return {
                "symbol": sym,
                "side": side,
                "entry": cur_px,
                "sl": sl_px,
                "tp1": tp1_px,
                "tp2": tp2_px,
                "sl_pct": round((-sl_dist * 100.0) if is_long else (sl_dist * 100.0), 2),
                "tp1_pct": round(((tp1_px - cur_px) / cur_px) * 100.0, 2),
                "tp2_pct": round(((tp2_px - cur_px) / cur_px) * 100.0, 2),
                "leverage": int(sz["leverage"]),
                "margin_eur": float(sz["margin_eur"]),
                "margin_pct": float(sz["margin_pct"]),
                "pos_eur": float(sz["pos_eur"]),
                "risk_eur": float(sz["risk_eur"]),
                "score": score,
                "confluence_score": conf_pts,
                "is_a_plus": is_a_plus,
                "signal_grade": "A+" if is_a_plus else "A",
                "trigger_note": " + ".join(triggers[:2]),
                "rvol_15m": rvol_15m,
                "adx_15m": adx_15m,
                "buy_pct": buy_pct,
                "sell_pct": sell_pct,
                "top_ls_ratio": top_ls,
                "vwap_dist_pct": round(vwap_dist, 2),
                "magnet_wall_price": magnet_px,
                "magnet_wall_usd": magnet_usd,
                "btc_trend_snap": btc_trend,
                "session_name": session_code,
                "entry_hour_utc": cur_hour_utc,
            }

        raw_res = await asyncio.gather(*(_eval_one(it) for it in top_pool), return_exceptions=True)

    cands = [r for r in raw_res if isinstance(r, dict)]
    cands.sort(
        key=lambda x: (1 if x.get("is_a_plus") else 0, int(x.get("score", 0)), float(x.get("rvol_15m", 0.0))),
        reverse=True,
    )
    return cands[:max_signals]


def record_sniper80_signals(setups: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[str]]:
    """
    Відкриває угоди у /data/test_signals_sniper80.json із жорстким контролем:
      - Макс. 4 угоди (макс. 2 в один бік).
      - Загальний ризик і маржа усіх відкритих угод <= 40% банку.
      - 90-хв пауза по монеті після SL.
    """
    if not setups or not SETTINGS.get("auto_enabled", True):
        return [], ["авто-вхід вимкнено"]

    saved = load_trades()
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    cur_bank = get_bank()

    sl_cooled: set = set()
    for t in saved[-40:]:
        if t.get("status") == "SL_LOSS":
            try:
                c_dt = datetime.fromisoformat(str(t.get("closed_ts") or t.get("ts") or ""))
                if c_dt.tzinfo is None:
                    c_dt = c_dt.replace(tzinfo=timezone.utc)
                if (now_dt - c_dt).total_seconds() < SL_COOLDOWN_SEC:
                    sl_cooled.add(str(t.get("symbol", "")).upper())
            except Exception:
                pass

    open_trades = [t for t in saved if t.get("status") in {"OPEN", "TP1"}]
    open_syms = {str(t.get("symbol", "")).upper() for t in open_trades}
    long_open = sum(1 for t in open_trades if t.get("side") == "LONG")
    short_open = sum(1 for t in open_trades if t.get("side") == "SHORT")

    cur_risk = sum(float(t.get("risk_eur", 0.0) or 0.0) for t in open_trades if t.get("status") == "OPEN")
    cur_margin = sum(float(t.get("margin_eur", 0.0) or 0.0) for t in open_trades if t.get("status") == "OPEN")
    max_port_risk = cur_bank * (MAX_PORTFOLIO_RISK_PCT / 100.0)
    max_port_margin = cur_bank * (MAX_PORTFOLIO_RISK_PCT / 100.0) + 0.05

    opened: List[Dict[str, Any]] = []
    skips: List[str] = []
    total_open = len(open_trades)

    for s in setups:
        if total_open >= MAX_OPEN_TRADES:
            skips.append(f"зайнято {total_open}/{MAX_OPEN_TRADES} слотів")
            break
        sym = str(s.get("symbol", "")).upper()
        side = str(s.get("side", "LONG")).upper()
        if not sym or sym in open_syms:
            skips.append(f"{sym} вже відкрито")
            continue
        if sym in sl_cooled:
            skips.append(f"{sym} 90-хв пауза після SL")
            continue
        if (side == "LONG" and long_open >= MAX_PER_SIDE) or (side == "SHORT" and short_open >= MAX_PER_SIDE):
            skips.append(f"ліміт {MAX_PER_SIDE} {side}")
            continue

        entry = float(s.get("entry", 0.0) or 0.0)
        sl_v = float(s.get("sl", 0.0) or 0.0)
        if entry <= 0 or sl_v <= 0:
            continue

        lev = max(1.0, float(s.get("leverage", 25) or 25))
        sl_d = max(abs(entry - sl_v) / entry, 0.005)
        new_margin = float(s.get("margin_eur", 0.0) or 0.0)
        new_pos = float(s.get("pos_eur", 0.0) or 0.0)
        new_risk = float(s.get("risk_eur", 0.0) or 0.0)

        rem_margin = round(max_port_margin - cur_margin, 2)
        rem_risk = round(max_port_risk - cur_risk, 2)
        if new_margin > rem_margin:
            new_margin = max(0.0, math.floor(rem_margin * 100.0) / 100.0)
            new_pos = round(new_margin * lev, 1)
            new_risk = round(new_pos * sl_d, 2)
        if new_risk > rem_risk:
            if rem_risk < 0.50:
                skips.append("ліміт ризику портфеля 40%")
                continue
            new_margin = max(0.0, math.floor((rem_risk / (lev * sl_d)) * 100.0) / 100.0)
            new_pos = round(new_margin * lev, 1)
            new_risk = round(new_pos * sl_d, 2)
        if new_margin < 0.50:
            skips.append("ліміт маржі портфеля 40%")
            continue

        rec = {
            "ts": now_iso,
            "symbol": sym,
            "side": side,
            "entry": entry,
            "last_price": entry,
            "sl": sl_v,
            "tp1": float(s["tp1"]),
            "tp2": float(s["tp2"]),
            "sl_pct": float(s.get("sl_pct", 0.0)),
            "tp1_pct": float(s.get("tp1_pct", 0.0)),
            "tp2_pct": float(s.get("tp2_pct", 0.0)),
            "leverage": int(lev),
            "margin_eur": new_margin,
            "pos_eur": new_pos,
            "rem_pos_eur": new_pos,
            "risk_eur": new_risk,
            "score": int(s.get("score", 85)),
            "signal_grade": str(s.get("signal_grade", "A")),
            "trigger_note": str(s.get("trigger_note", "")),
            "rvol_15m": float(s.get("rvol_15m", 0.0)),
            "adx_15m": float(s.get("adx_15m", 0.0)),
            "buy_pct": float(s.get("buy_pct", 50.0)),
            "sell_pct": float(s.get("sell_pct", 50.0)),
            "magnet_wall_price": s.get("magnet_wall_price"),
            "magnet_wall_usd": float(s.get("magnet_wall_usd", 0.0) or 0.0),
            "btc_trend_snap": str(s.get("btc_trend_snap", "NEUTRAL")),
            "session_name": str(s.get("session_name", get_utc_session_code(now_dt))),
            "entry_hour_utc": int(s.get("entry_hour_utc", now_dt.hour)),
            "be_moved": False,
            "trailing_sl_active": False,
            "realized_eur": 0.0,
            "compounded_pnl": 0.0,
            "pnl_eur": 0.0,
            "status": "OPEN",
        }
        saved.append(rec)
        opened.append(rec)
        open_syms.add(sym)
        total_open += 1
        cur_risk += new_risk
        cur_margin += new_margin
        if side == "LONG":
            long_open += 1
        else:
            short_open += 1

    if opened:
        save_trades(saved)
    return opened, skips


async def fetch_live_coin_metrics(
    session: aiohttp.ClientSession,
    symbols: List[str],
) -> Dict[str, Dict[str, Any]]:
    """5m RSI(14), 15m Дельта (Buy%/Sell%) та 15m зміна ціни для відкритих угод."""
    uniq = sorted({str(s).upper() for s in symbols if s})[:12]
    if not uniq or time.time() < BINANCE_RATE_LIMIT_UNTIL:
        return {}
    sem = asyncio.Semaphore(5)

    async def _one(sym: str) -> Tuple[str, Optional[Dict[str, Any]]]:
        async with sem:
            kl = await fetch_json(session, f"{BINANCE_FAPI}/fapi/v1/klines", {"symbol": sym, "interval": "5m", "limit": 20})
            if not isinstance(kl, list) or len(kl) < 5:
                return sym, None
            o15, c_now = float(kl[-3][1]), float(kl[-1][4])
            chg15 = round((c_now - o15) / o15 * 100.0, 2) if (o15 > 0 and c_now > 0) else 0.0
            d15 = calc_unified_15m_delta(kl)
            rsi5 = round(calc_rsi(pd.Series([float(r[4]) for r in kl], dtype=float), 14), 1)
            return sym, {
                "coin_chg_15m": chg15,
                "buy_pct": float(d15["buy_pct"]),
                "sell_pct": float(d15["sell_pct"]),
                "rsi_5m": rsi5,
                "valid": bool(d15["valid"]),
            }

    res = await asyncio.gather(*(_one(s) for s in uniq), return_exceptions=True)
    return {k: v for item in res if isinstance(item, tuple) for k, v in [item] if isinstance(v, dict)}


async def try_smart_swap(app: Optional[Application], new_sig: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """
    Ротація капіталу (Smart Swap) при 4/4 відкритих угодах:
      - Лише для нового A+ сигналу.
      - НІКОЛИ не закриває угоду в мінусі або нулі (PnL <= 0).
      - Закриває найслабшу ПЛЮСОВУ угоду з ознаками виснаження (RSI 5m > 75/<25 або розворот Дельти).
    """
    if not new_sig.get("is_a_plus"):
        return None
    new_sym = str(new_sig.get("symbol") or "").upper()
    new_side = str(new_sig.get("side") or "LONG").upper()
    trades = load_trades()
    open_tr = [t for t in trades if t.get("status") in {"OPEN", "TP1"}]
    if len(open_tr) < MAX_OPEN_TRADES or any(t.get("symbol") == new_sym for t in open_tr):
        return None

    open_syms = [str(t["symbol"]).upper() for t in open_tr]
    async with _make_http_session(total_timeout=15.0) as session:
        raw_p, rs_map = await asyncio.gather(
            fetch_json(session, f"{BINANCE_FAPI}/fapi/v1/ticker/price"),
            fetch_live_coin_metrics(session, open_syms),
        )
    pmap = (
        {str(x["symbol"]).upper(): float(x["price"]) for x in raw_p if isinstance(x, dict) and x.get("symbol")}
        if isinstance(raw_p, list) else {}
    )

    long_open = sum(1 for t in open_tr if t.get("side") == "LONG")
    short_open = sum(1 for t in open_tr if t.get("side") == "SHORT")
    cands: List[Tuple[int, float, float, Dict[str, Any], float, float]] = []

    for tr in open_tr:
        old_sym = str(tr["symbol"]).upper()
        old_side = str(tr["side"]).upper()
        old_long = (old_side == "LONG")
        entry = float(tr.get("entry", 0.0) or 0.0)
        cur_p = float(pmap.get(old_sym) or tr.get("last_price") or entry)
        if entry <= 0 or cur_p <= 0:
            continue
        rem_pos = float(tr.get("rem_pos_eur", tr.get("pos_eur", 50.0)) or 50.0)
        rlz = float(tr.get("realized_eur", 0.0) or 0.0)
        mv = ((cur_p - entry) / entry) if old_long else ((entry - cur_p) / entry)
        pnl = round(rlz + (mv - ROUND_TRIP_FEE_PCT) * rem_pos, 2)
        if pnl <= 0.0:
            continue
        if new_side == "LONG" and long_open >= MAX_PER_SIDE and old_side != "LONG":
            continue
        if new_side == "SHORT" and short_open >= MAX_PER_SIDE and old_side != "SHORT":
            continue

        rs = rs_map.get(old_sym) or {}
        rsi5 = float(rs.get("rsi_5m", tr.get("rsi_5m", 50.0)) or 50.0)
        bp = float(rs.get("buy_pct", tr.get("buy_pct_live", 50.0)) or 50.0)
        sp = float(rs.get("sell_pct", tr.get("sell_pct_live", 50.0)) or 50.0)
        rsi_ex = (rsi5 > 75.0) if old_long else (rsi5 < 25.0)
        del_rev = (sp > bp) if old_long else (bp > sp)
        if not (rsi_ex or del_rev):
            continue
        tier = 2 if (rsi_ex and del_rev) else 1
        adv_d = (sp - bp) if old_long else (bp - sp)
        cands.append((tier, adv_d, pnl, tr, cur_p, rsi5))

    if not cands:
        return None

    cands.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
    _, _, best_pnl, victim, close_px, v_rsi = cands[0]
    old_sym = str(victim["symbol"]).upper()
    now_iso = datetime.now(timezone.utc).isoformat()

    victim["status"] = "SMART_SWAP_WIN"
    victim["close_price"] = close_px
    victim["last_price"] = close_px
    victim["realized_eur"] = best_pnl
    victim["pnl_eur"] = best_pnl
    victim["rem_pos_eur"] = 0.0
    victim["closed_ts"] = now_iso
    victim["exit_reason"] = f"Smart Swap -> #{new_sym} (RSI 5m={v_rsi:.0f})"

    delta_comp = round(best_pnl - float(victim.get("compounded_pnl", 0.0) or 0.0), 2)
    if abs(delta_comp) >= 0.01:
        SETTINGS["bank"] = max(10.0, round(get_bank() + delta_comp, 2))
        victim["compounded_pnl"] = best_pnl
        await async_save_settings(SETTINGS)

    record_win_lesson_reset()
    await async_save_trades(trades)

    msg = f"🔄 <b>SMART SWAP:</b> Закрито <b>#{escape_html(old_sym)}</b> (<b>{fmt_signed_usd(best_pnl)}</b>) для входу в A+ сетап <b>#{escape_html(new_sym)}</b>."
    logger.info("🔄 SMART SWAP: Закрито #%s (+$%.2f) для входу в більш сильний сетап #%s.", old_sym, best_pnl, new_sym)
    await broadcast_alert(app, msg)
    return {"closed_symbol": old_sym, "closed_pnl": best_pnl}


# ==============================================================================
# ЖИВИЙ МОНІТОРИНГ УГОД (EARLY MICRO-BE + TP1 60% + ATR TRAIL + SMART PROFIT + PANIC EXIT)
# ==============================================================================

async def update_live_trades(app: Optional[Application] = None) -> List[Dict[str, Any]]:
    trades = load_trades()
    open_trades = [t for t in trades if t.get("status") in {"OPEN", "TP1"}]
    if not open_trades:
        return trades

    open_syms = sorted({str(t["symbol"]).upper() for t in open_trades if t.get("symbol")})
    tp1_syms = sorted({str(t["symbol"]).upper() for t in open_trades if t.get("status") == "TP1" and t.get("symbol")})

    async with _make_http_session(total_timeout=20.0) as session:
        raw_p, btc_kl, rs_map = await asyncio.gather(
            fetch_json(session, f"{BINANCE_FAPI}/fapi/v1/ticker/price"),
            fetch_json(session, f"{BINANCE_FAPI}/fapi/v1/klines", {"symbol": "BTCUSDT", "interval": "5m", "limit": 5}),
            fetch_live_coin_metrics(session, open_syms),
        )
        if not isinstance(raw_p, list):
            return trades
        pmap = {str(x["symbol"]).upper(): float(x["price"]) for x in raw_p if isinstance(x, dict) and x.get("symbol")}

        # 1m свічки (шпильки) для чесної перевірки SL/TP + 15m ATR для трейлінгу після TP1
        sem = asyncio.Semaphore(5)

        async def _wicks(sym: str) -> Tuple[str, List[Tuple[int, float, float]]]:
            async with sem:
                raw = await fetch_json(session, f"{BINANCE_FAPI}/fapi/v1/klines", {"symbol": sym, "interval": "1m", "limit": 3})
                out: List[Tuple[int, float, float]] = []
                if isinstance(raw, list):
                    for row in raw:
                        if isinstance(row, list) and len(row) >= 5:
                            out.append((int(row[0]), float(row[2]), float(row[3])))
                return sym, out

        async def _atr15(sym: str) -> Tuple[str, float]:
            async with sem:
                raw = await fetch_json(session, f"{BINANCE_FAPI}/fapi/v1/klines", {"symbol": sym, "interval": "15m", "limit": 20})
                if not isinstance(raw, list) or len(raw) < 15:
                    return sym, 0.0
                h = pd.Series([float(r[2]) for r in raw], dtype=float)
                l = pd.Series([float(r[3]) for r in raw], dtype=float)
                c = pd.Series([float(r[4]) for r in raw], dtype=float)
                tr = pd.concat([(h - l), (h - c.shift(1)).abs(), (l - c.shift(1)).abs()], axis=1).max(axis=1)
                v = float(tr.tail(14).mean())
                return sym, (v if np.isfinite(v) and v > 0 else 0.0)

        w_res, a_res = await asyncio.gather(
            asyncio.gather(*(_wicks(s) for s in open_syms), return_exceptions=True),
            asyncio.gather(*(_atr15(s) for s in tp1_syms), return_exceptions=True) if tp1_syms else asyncio.sleep(0, result=[]),
        )
        wick_map = {k: v for item in w_res if isinstance(item, tuple) for k, v in [item] if v}
        atr_map = {k: v for item in a_res if isinstance(item, tuple) for k, v in [item] if v > 0}

    btc_15m_chg = 0.0
    if isinstance(btc_kl, list) and len(btc_kl) >= 3:
        try:
            o_b, c_b = float(btc_kl[-3][1]), float(btc_kl[-1][4])
            if o_b > 0:
                btc_15m_chg = round((c_b - o_b) / o_b * 100.0, 2)
        except Exception:
            pass
    btc_trend_live = "BEARISH" if btc_15m_chg <= -0.45 else ("BULLISH" if btc_15m_chg >= 0.45 else "NEUTRAL")

    now_dt = datetime.now(timezone.utc)
    changed = False
    dep_changed = False
    alerts: List[str] = []

    for r in trades:
        st = str(r.get("status") or "OPEN")
        if st not in {"OPEN", "TP1"}:
            continue
        sym = str(r.get("symbol") or "").upper()
        cur_p = float(pmap.get(sym, 0.0) or 0.0)
        entry = float(r.get("entry", 0.0) or 0.0)
        if cur_p <= 0 or entry <= 0:
            continue

        r["last_price"] = cur_p
        is_long = (str(r.get("side") or "LONG").upper() == "LONG")
        pos_eur = float(r.get("pos_eur", 50.0) or 50.0)
        rem_pos = float(r.get("rem_pos_eur", pos_eur) or pos_eur)
        realized = float(r.get("realized_eur", 0.0) or 0.0)
        sl = float(r.get("sl", 0.0) or 0.0)
        tp1 = float(r.get("tp1", 0.0) or 0.0)
        tp2 = float(r.get("tp2", 0.0) or 0.0)
        be_price = entry * (1.0 + EARLY_BE_LOCK_PCT) if is_long else entry * (1.0 - EARLY_BE_LOCK_PCT)

        opened_ms = 0
        age_sec = 0.0
        try:
            odt = datetime.fromisoformat(str(r.get("ts") or ""))
            if odt.tzinfo is None:
                odt = odt.replace(tzinfo=timezone.utc)
            opened_ms = int(odt.timestamp() * 1000)
            age_sec = (now_dt - odt).total_seconds()
        except Exception:
            pass

        hi_chk, lo_chk = cur_p, cur_p
        for bar_ms, b_hi, b_lo in wick_map.get(sym, []):
            if bar_ms >= opened_ms and b_hi > 0 and b_lo > 0:
                hi_chk = max(hi_chk, b_hi)
                lo_chk = min(lo_chk, b_lo)

        move_pct = ((cur_p - entry) / entry) if is_long else ((entry - cur_p) / entry)
        hit_tp2 = (hi_chk >= tp2) if is_long else (lo_chk <= tp2)
        hit_tp1 = (hi_chk >= tp1) if is_long else (lo_chk <= tp1)
        hit_sl = (lo_chk <= sl) if is_long else (hi_chk >= sl)
        if hit_sl and hit_tp2:
            hit_tp2 = False
        if hit_sl and hit_tp1:
            hit_tp1 = False

        if hit_tp2:
            tp2_mv = (((tp2 - entry) / entry) if is_long else ((entry - tp2) / entry)) - ROUND_TRIP_FEE_PCT
            if st == "OPEN":
                tp1_mv = (((tp1 - entry) / entry) if is_long else ((entry - tp1) / entry)) - ROUND_TRIP_FEE_PCT
                p60 = rem_pos * TP1_LOCK_FRACTION
                tot_pnl = round(realized + tp1_mv * p60 + tp2_mv * (rem_pos - p60), 2)
            else:
                tot_pnl = round(realized + tp2_mv * rem_pos, 2)
            r.update(status="TP2_WIN", close_price=tp2, realized_eur=tot_pnl, pnl_eur=tot_pnl, rem_pos_eur=0.0, closed_ts=now_dt.isoformat())
            record_win_lesson_reset()
            alerts.append(f"🚀 <b>TP2 ДОСЯГНУТО · #{escape_html(sym)} ({r['side']})</b>\nРезультат: <b>{fmt_signed_usd(tot_pnl)}</b>")
            changed = True

        elif hit_sl:
            sl_mv = (((sl - entry) / entry) if is_long else ((entry - sl) / entry)) - ROUND_TRIP_FEE_PCT
            tot_pnl = round(realized + sl_mv * rem_pos, 2)
            is_be_win = bool((st == "TP1" or r.get("be_moved")) and tot_pnl >= 0.0)
            r.update(
                status="BE_WIN" if is_be_win else "SL_LOSS",
                close_price=sl,
                realized_eur=tot_pnl,
                pnl_eur=tot_pnl,
                rem_pos_eur=0.0,
                closed_ts=now_dt.isoformat(),
            )
            if is_be_win:
                record_win_lesson_reset()
                alerts.append(f"🛡️ <b>ЗАКРИТО В БУ/ПЛЮС · #{escape_html(sym)} ({r['side']})</b>\nРезультат: <b>{fmt_signed_usd(tot_pnl)}</b>")
            else:
                hr = int(r.get("entry_hour_utc", now_dt.hour))
                ls_res = record_sl_lesson(r, btc_trend=str(r.get("btc_trend_snap") or btc_trend_live), hour_utc=hr)
                note = "\n⏰ <i>Годину переведено в обережний режим (маржа 5%).</i>" if ls_res["newly_hour_risky"] else ""
                alerts.append(f"🛑 <b>СТОП-ЛОСС · #{escape_html(sym)} ({r['side']})</b>\nРезультат: <b>{fmt_signed_usd(tot_pnl)}</b>{note}")
            changed = True

        elif hit_tp1 and st == "OPEN":
            tp1_mv = (((tp1 - entry) / entry) if is_long else ((entry - tp1) / entry)) - ROUND_TRIP_FEE_PCT
            p60 = round(pos_eur * TP1_LOCK_FRACTION, 2)
            locked = round(tp1_mv * p60, 2)
            r["status"] = "TP1"
            r["realized_eur"] = round(realized + locked, 2)
            r["rem_pos_eur"] = round(pos_eur - p60, 2)
            r["sl"] = be_price
            r["be_moved"] = True
            r["pnl_eur"] = round(r["realized_eur"] + (move_pct - ROUND_TRIP_FEE_PCT) * r["rem_pos_eur"], 2)
            alerts.append(
                f"✅ <b>TP1 (60% ЗАФІКСОВАНО) · #{escape_html(sym)} ({r['side']})</b>\n"
                f"Зафіксовано: <b>{fmt_signed_usd(locked)}</b> · Стоп у БУ <code>${fmt_price(be_price)}</code> (+0.15%)."
            )
            changed = True

        elif age_sec >= TRADE_TIMEOUT_SEC:
            tot_pnl = round(realized + (move_pct - ROUND_TRIP_FEE_PCT) * rem_pos, 2)
            r.update(
                status="TIME_WIN" if tot_pnl >= 0 else "TIME_LOSS",
                close_price=cur_p,
                realized_eur=tot_pnl,
                pnl_eur=tot_pnl,
                rem_pos_eur=0.0,
                closed_ts=now_dt.isoformat(),
            )
            if tot_pnl >= 0:
                record_win_lesson_reset()
            alerts.append(f"⏱ <b>ТАЙМ-ВИХІД · #{escape_html(sym)} ({r['side']})</b>\nРезультат: <b>{fmt_signed_usd(tot_pnl)}</b>")
            changed = True

        else:
            # 1) Ранній мікро-БУ щит: при +0.85% руху переносимо SL у +0.15%
            if st == "OPEN" and (not r.get("be_moved")) and move_pct >= EARLY_BE_TRIGGER_PCT:
                if (is_long and be_price > sl) or ((not is_long) and be_price < sl):
                    r["sl"] = be_price
                    r["be_moved"] = True
                    sl = be_price
                    changed = True

            # 2) ATR(14) трейлінг-стоп для залишку 40% після TP1
            if st == "TP1" and atr_map.get(sym, 0.0) > 0:
                new_sl = calc_atr_trailing_sl(is_long, cur_p, sl, atr_map[sym], be_price, mult=1.5)
                if (is_long and new_sl > sl) or ((not is_long) and new_sl < sl):
                    r["sl"] = new_sl
                    r["trailing_sl_active"] = True
                    sl = new_sl
                    changed = True

            cur_pnl = round(realized + (move_pct - ROUND_TRIP_FEE_PCT) * rem_pos, 2)
            r["pnl_eur"] = cur_pnl
            margin_v = max(1.0, float(r.get("margin_eur", 10.0) or 10.0))
            roe_pct = (cur_pnl / margin_v) * 100.0

            rs = rs_map.get(sym) or {}
            if rs:
                r["rsi_5m"] = float(rs.get("rsi_5m", 50.0))
                r["buy_pct_live"] = float(rs.get("buy_pct", 50.0))
                r["sell_pct_live"] = float(rs.get("sell_pct", 50.0))

            # 3) Швидкий Smart Profit (ROE >= +25% або >= $3.50 + виснаження RSI 5m або розворот Дельти)
            smart_closed = False
            if cur_pnl > 0.0 and (roe_pct >= SMART_PROFIT_ROE_PCT or cur_pnl >= SMART_PROFIT_MIN_USD) and rs.get("valid"):
                rsi5 = float(rs["rsi_5m"])
                bp, sp = float(rs["buy_pct"]), float(rs["sell_pct"])
                rsi_ex = (rsi5 > 75.0) if is_long else (rsi5 < 25.0)
                del_ex = (sp > bp) if is_long else (bp > sp)
                if rsi_ex or del_ex:
                    why = f"RSI 5m={rsi5:.0f}" if rsi_ex else f"Дельта {bp:.0f}%/{sp:.0f}%"
                    r.update(
                        status="SMART_EXIT_WIN",
                        close_price=cur_p,
                        realized_eur=cur_pnl,
                        pnl_eur=cur_pnl,
                        rem_pos_eur=0.0,
                        closed_ts=now_dt.isoformat(),
                        exit_reason=f"Smart Profit ({why})",
                    )
                    record_win_lesson_reset()
                    alerts.append(
                        f"💰 <b>SMART PROFIT · #{escape_html(sym)} ({r['side']})</b>\n"
                        f"Фіксуємо 100%: <b>{fmt_signed_usd(cur_pnl)}</b> (ROE <b>{roe_pct:+.0f}%</b> · {why})"
                    )
                    smart_closed = True
                    changed = True

            # 4) BTC Panic Exit: якщо BTC падає <= -0.8% за 15 хв — закриваємо плюсовий LONG 100%
            if (not smart_closed) and is_long and btc_15m_chg <= BTC_PANIC_15M_PCT and cur_pnl > 0.0:
                coin_15 = float(rs.get("coin_chg_15m", 0.0) or 0.0)
                bp = float(rs.get("buy_pct", 50.0) or 50.0)
                if not (coin_15 > 0.30 and bp >= 58.0):
                    r.update(
                        status="SMART_EXIT_WIN",
                        close_price=cur_p,
                        realized_eur=cur_pnl,
                        pnl_eur=cur_pnl,
                        rem_pos_eur=0.0,
                        closed_ts=now_dt.isoformat(),
                        exit_reason=f"BTC Panic Exit ({btc_15m_chg:+.2f}%)",
                    )
                    record_win_lesson_reset()
                    alerts.append(
                        f"🛡️ <b>PANIC EXIT · #{escape_html(sym)} (LONG)</b>\n"
                        f"BTC падає ({btc_15m_chg:+.2f}%), закрито 100% у <b>{fmt_signed_usd(cur_pnl)}</b>."
                    )
                    changed = True

    # Авто-компаундинг банку (без подвійного нарахування)
    for r in trades:
        if r.get("status") in (CLOSED_STATUSES | {"TP1"}):
            rlz_now = round(float(r.get("realized_eur", 0.0) or 0.0), 2)
            done_c = round(float(r.get("compounded_pnl", 0.0) or 0.0), 2)
            diff = round(rlz_now - done_c, 2)
            if abs(diff) >= 0.01:
                SETTINGS["bank"] = max(10.0, round(get_bank() + diff, 2))
                r["compounded_pnl"] = rlz_now
                dep_changed = True
                changed = True

    if changed:
        await async_save_trades(trades)
    if dep_changed:
        await async_save_settings(SETTINGS)
    for txt in alerts:
        await broadcast_alert(app, txt)
    return trades


# ==============================================================================
# ДОСТАВКА ПОВІДОМЛЕНЬ У КАНАЛ І ЧАТ + ВІДОБРАЖЕННЯ ДАШБОРДУ (ЯК У ТУЗИМУН)
# ==============================================================================

async def broadcast_alert(app: Optional[Application], html_text: str) -> None:
    """Надсилає сповіщення в підключений канал (CHANNEL_ID) та в особистий чат (якщо увімкнено)."""
    if app is None or not html_text:
        return
    ch_id = str(SETTINGS.get("channel_id") or "").strip()
    targets: List[Any] = []
    if ch_id:
        targets.append(int(ch_id) if re.fullmatch(r"-?\d+", ch_id) else ch_id)
    if SETTINGS.get("notify_signals", True):
        for cid in SETTINGS.get("chat_ids", []):
            if cid not in targets:
                targets.append(cid)
    for tgt in targets:
        try:
            await app.bot.send_message(
                chat_id=tgt,
                text=html_text,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        except Exception as exc:
            logger.warning("broadcast_alert(%s) failed: %s", tgt, exc)


def format_opened_trade_card(t: Dict[str, Any]) -> str:
    side = str(t.get("side", "LONG")).upper()
    s_icon = "🟢 LONG" if side == "LONG" else "🔴 SHORT"
    grade = str(t.get("signal_grade") or "A")
    mag_line = (
        f"🧲 <b>Магніт ліквідності:</b> ${fmt_price(t['magnet_wall_price'])} ({fmt_wall_usd(t.get('magnet_wall_usd', 0))})\n"
        if t.get("magnet_wall_price") else ""
    )
    return (
        f"🎯 <b>СНАЙПЕР 80% · #{escape_html(t['symbol'])} · {s_icon} [{grade}]</b>\n"
        f"📊 1H+4H тренд ✅ · RVOL <b>x{float(t.get('rvol_15m', 0)):.1f}</b> · ADX <b>{float(t.get('adx_15m', 0)):.0f}</b> · "
        f"Дельта <b>{float(t.get('buy_pct' if side == 'LONG' else 'sell_pct', 50)):.0f}%</b>\n"
        f"🧩 <b>Тригер:</b> {escape_html(str(t.get('trigger_note') or 'Тренд EMA20/VWAP'))}\n"
        f"{mag_line}\n"
        f"💵 <b>Вхід (Market):</b> <code>${fmt_price(t['entry'])}</code>\n"
        f"🛑 <b>Стоп (SL):</b> <code>${fmt_price(t['sl'])}</code> ({float(t.get('sl_pct', 0)):+.2f}% · ризик <b>${float(t.get('risk_eur', 0)):.2f}</b>)\n"
        f"✅ <b>TP1 (фікс 60%):</b> <code>${fmt_price(t['tp1'])}</code> ({float(t.get('tp1_pct', 0)):+.2f}%)\n"
        f"🚀 <b>TP2 (трейл 40%):</b> <code>${fmt_price(t['tp2'])}</code> ({float(t.get('tp2_pct', 0)):+.2f}%)\n"
        f"⚡ <b>Плече:</b> {int(t.get('leverage', 25))}x Cross · 💼 <b>Маржа:</b> ${float(t.get('margin_eur', 0)):.2f}\n"
        f"🛡️ <i>Ранній БУ +0.15% при +0.85% · Smart Profit при +25% ROE.</i>"
    )


def make_dashboard_keyboard() -> InlineKeyboardMarkup:
    notif_lbl = "🔔 Сповіщення: ВКЛ" if SETTINGS.get("notify_signals", True) else "🔕 Тихий режим"
    auto_lbl = "🤖 Авто: 🟢 ВКЛ" if SETTINGS.get("auto_enabled", True) else "🤖 Авто: 🔴 ВИМК"
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📊 Аналітика", callback_data="s80:stats"),
            InlineKeyboardButton("🧪 Всі тести", callback_data="s80:tests"),
        ],
        [
            InlineKeyboardButton("🔄 Оновити PnL", callback_data="s80:refresh"),
            InlineKeyboardButton("🎯 Сканувати зараз", callback_data="s80:scan"),
        ],
        [
            InlineKeyboardButton(notif_lbl, callback_data="s80:toggle_notif"),
            InlineKeyboardButton(auto_lbl, callback_data="s80:toggle_auto"),
        ],
    ])


def make_stats_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔄 Оновити", callback_data="s80:stats"),
            InlineKeyboardButton("🎯 Дашборд", callback_data="s80:refresh"),
        ],
        [InlineKeyboardButton("🗑 Скинути історію", callback_data="s80:reset_ask")],
    ])


def format_dashboard(trades: List[Dict[str, Any]]) -> str:
    open_tr = [t for t in trades if t.get("status") in {"OPEN", "TP1"}]
    closed_tr = [t for t in trades if t.get("status") in CLOSED_STATUSES]
    wins = sum(1 for t in closed_tr if float(t.get("pnl_eur", 0.0) or 0.0) > 0)
    tot_cl = len(closed_tr)
    wr = (wins / tot_cl * 100.0) if tot_cl > 0 else 0.0
    cur_bank = get_bank()
    ch_id = str(SETTINGS.get("channel_id") or "").strip()
    ch_str = f"📢 Канал: <code>{escape_html(ch_id)}</code>" if ch_id else "📢 Канал: не підключено (<code>/setchannel</code>)"
    auto_str = "🟢 Працює у фоні (кожні 10 хв)." if SETTINGS.get("auto_enabled", True) else "🔴 Авто-вхід на паузі."

    lines = [
        "🎯 <b>СНАЙПЕР 80% (Автономний режим)</b>",
        auto_str,
        ch_str,
        "",
        "📈 <b>Активні угоди:</b>",
    ]
    if open_tr:
        for t in open_tr[-10:]:
            sym = escape_html(str(t.get("symbol", "")).upper())
            side = str(t.get("side", "LONG")).upper()
            ent = float(t.get("entry", 0.0) or 0.0)
            tp1 = float(t.get("tp1", 0.0) or 0.0)
            pnl_v = float(t.get("pnl_eur", 0.0) or 0.0)
            mark = " (TP1 60% ✅)" if t.get("status") == "TP1" else (" (БУ 🛡️)" if t.get("be_moved") else "")
            lines.append(
                f"• #{sym} ({side}) | Вхід: ${fmt_price(ent)} | TP1: ${fmt_price(tp1)} | PnL: <b>{fmt_signed_usd(pnl_v)}</b>{mark}"
            )
    else:
        lines.append("• <i>Немає активних угод (чекає ідеальний сигнал за трендом)</i>")

    lines.extend([
        "",
        "📊 <b>Статистика:</b>",
        f"• Відкрито: <b>{len(open_tr)}/{MAX_OPEN_TRADES}</b> | Закрито: <b>{tot_cl}</b> | Win Rate: <b>{wr:.1f}%</b>",
        f"• Банк: <b>${cur_bank:.2f}</b>",
        "",
        "🕰️ <b>Останні закриті:</b>",
    ])
    if closed_tr:
        st_lbls = {
            "TP2_WIN": "TP2 ✅",
            "BE_WIN": "БУ/TP1 ✅",
            "TIME_WIN": "TIME ✅",
            "SL_LOSS": "SL ❌",
            "TIME_LOSS": "TIME ❌",
            "SMART_EXIT_WIN": "SMART ✅",
            "SMART_SWAP_WIN": "SWAP ✅",
            "SMART_EXIT_LOSS": "SMART 🛡️",
        }
        for t in reversed(closed_tr[-5:]):
            sym = escape_html(str(t.get("symbol", "")).upper())
            side = str(t.get("side", "LONG")).upper()
            lbl = st_lbls.get(str(t.get("status", "")), str(t.get("status", "")))
            pnl_v = float(t.get("pnl_eur", 0.0) or 0.0)
            lines.append(f"• #{sym} ({side}) -&gt; {lbl} ({fmt_signed_usd(pnl_v)})")
    else:
        lines.append("• <i>Ще немає закритих угод</i>")

    ldata = load_lessons()
    prune_expired_hour_bans(ldata, persist=True)
    l_list = ldata.get("lessons") or []
    bl = ldata.get("blacklist") or {}
    bl_h = ldata.get("blacklisted_hours") or {}
    lines.append("")
    lines.append(
        f"🧠 <b>Уроків засвоєно:</b> <b>{len(l_list)}</b> "
        f"(чорний список: <b>{len(bl)}</b> умов · <b>{len(bl_h)}</b> год. UTC)"
    )
    if bl_h:
        hrs_s = ", ".join(f"{int(k):02d}:00" for k in sorted(bl_h.keys(), key=lambda x: int(x) if str(x).isdigit() else 99))
        lines.append(f"⏰ <i>Ризиковані години UTC (маржа 5%): {escape_html(hrs_s)}</i>")
    if l_list:
        for ls in reversed(l_list[-2:]):
            if isinstance(ls, dict):
                lines.append(f"• {escape_html(str(ls.get('summary') or ''))}")
    else:
        lines.append("• <i>Помилок ще немає — усі входи чисті.</i>")

    lines.append("")
    lines.append(
        "<blockquote><i>🛡️ <b>Захист депозиту:</b> SL ≤ $6.00 · портфель ≤ 40% · 1H+4H тренд · "
        "ранній БУ при +0.85% · TP1 60% · Smart Profit +25% ROE · BTC Panic Exit · Smart Swap A+.</i></blockquote>"
    )
    return "\n".join(lines)


def format_stats_view(trades: List[Dict[str, Any]]) -> str:
    open_tr = [t for t in trades if t.get("status") in {"OPEN", "TP1"}]
    closed_tr = [t for t in trades if t.get("status") in CLOSED_STATUSES]
    wins = [t for t in closed_tr if float(t.get("pnl_eur", 0.0) or 0.0) > 0]
    losses = [t for t in closed_tr if float(t.get("pnl_eur", 0.0) or 0.0) <= 0]
    wr = (len(wins) / len(closed_tr) * 100.0) if closed_tr else 0.0

    gross_w = sum(float(t.get("pnl_eur", 0.0) or 0.0) for t in wins)
    gross_l = abs(sum(float(t.get("pnl_eur", 0.0) or 0.0) for t in losses))
    pf = (gross_w / gross_l) if gross_l > 0 else (99.0 if gross_w > 0 else 0.0)
    tot_pnl = round(sum(float(t.get("pnl_eur", 0.0) or 0.0) for t in trades), 2)

    long_cl = [t for t in closed_tr if t.get("side") == "LONG"]
    short_cl = [t for t in closed_tr if t.get("side") == "SHORT"]
    l_wr = (sum(1 for t in long_cl if float(t.get("pnl_eur", 0.0) or 0.0) > 0) / len(long_cl) * 100.0) if long_cl else 0.0
    s_wr = (sum(1 for t in short_cl if float(t.get("pnl_eur", 0.0) or 0.0) > 0) / len(short_cl) * 100.0) if short_cl else 0.0

    cur_bank = get_bank()
    st_bank = float(SETTINGS.get("start_bank", DEFAULT_BANK) or DEFAULT_BANK)
    roi = ((cur_bank - st_bank) / st_bank * 100.0) if st_bank > 0 else 0.0

    lines = [
        "📊 <b>АНАЛІТИКА · 🎯 СНАЙПЕР 80%</b>",
        f"🏦 Банк: <b>${st_bank:.2f}</b> → <b>${cur_bank:.2f}</b> ({roi:+.2f}%)",
        f"🎯 Win Rate: <b>{wr:.1f}%</b> (✅ <b>{len(wins)}</b> / ❌ <b>{len(losses)}</b>) | PF: <b>{pf:.2f}</b>",
        f"💰 Сумарний PnL: <b>{fmt_signed_usd(tot_pnl)}</b> | Відкрито: <b>{len(open_tr)}/{MAX_OPEN_TRADES}</b>",
        f"⚖️ LONG: {len(long_cl)} (WR <b>{l_wr:.0f}%</b>) | SHORT: {len(short_cl)} (WR <b>{s_wr:.0f}%</b>)",
        "",
        "💡 <i>Команди: <code>/setbank 130</code> · <code>/setchannel -100...</code> · <code>/datacheck</code></i>",
    ]
    return "\n".join(lines)


def format_all_tests_view(trades: List[Dict[str, Any]]) -> str:
    open_tr = [t for t in trades if t.get("status") in {"OPEN", "TP1"}]
    lines = [f"🧪 <b>АКТИВНІ ТЕСТИ · 🎯 СНАЙПЕР 80% ({len(open_tr)}/{MAX_OPEN_TRADES})</b>", ""]
    if not open_tr:
        lines.append("• <i>Зараз немає відкритих угод.</i>")
        return "\n".join(lines)
    for t in open_tr:
        ic = "🟢" if t.get("side") == "LONG" else "🔴"
        st_m = "TP1 60% + БУ ✅" if t.get("status") == "TP1" else ("Ранній БУ 🛡️" if t.get("be_moved") else "Активна")
        lines.append(
            f"{ic} <b>#{escape_html(t['symbol'])}</b> {t['side']} ({int(t.get('leverage', 25))}x) [{st_m}]\n"
            f"  Вхід: ${fmt_price(t['entry'])} → ${fmt_price(t.get('last_price', t['entry']))}\n"
            f"  SL: ${fmt_price(t['sl'])} | TP1: ${fmt_price(t['tp1'])} | TP2: ${fmt_price(t['tp2'])}\n"
            f"  Маржа: ${float(t.get('margin_eur', 0)):.2f} | Ризик: ${float(t.get('risk_eur', 0)):.2f} | PnL: <b>{fmt_signed_usd(float(t.get('pnl_eur', 0)))}</b>"
        )
    return "\n".join(lines)


# ==============================================================================
# АВТОНОМНИЙ СКАН + ДВА ОКРЕМІ ФОНОВІ ЦИКЛИ (БЕЗ ЗАТРИМОК І 429)
# ==============================================================================

async def run_scanner_once(app: Optional[Application], respect_antispam: bool = True) -> List[Dict[str, Any]]:
    now_ts = time.time()
    for sym_k in list(SIGNAL_CACHE.keys()):
        if (now_ts - float(SIGNAL_CACHE[sym_k])) >= ANTISPAM_SEC:
            SIGNAL_CACHE.pop(sym_k, None)

    if not SETTINGS.get("auto_enabled", True):
        return []

    ensure_trades_file()
    cur_bank = get_bank()
    cands = await scan_sniper80_candidates(cur_bank=cur_bank, top_limit=TOP_COINS_LIMIT, max_signals=2, respect_antispam=respect_antispam)
    if not cands:
        return []

    opened_all: List[Dict[str, Any]] = []
    trades_now = load_trades()
    open_cnt = sum(1 for t in trades_now if t.get("status") in {"OPEN", "TP1"})

    if open_cnt < MAX_OPEN_TRADES:
        opened_recs, _ = record_sniper80_signals(cands)
        opened_all.extend(opened_recs)

    opened_syms = {str(r["symbol"]).upper() for r in opened_all}
    rem_a_plus = [s for s in cands if str(s["symbol"]).upper() not in opened_syms and s.get("is_a_plus")]
    if rem_a_plus:
        open_cnt_after = sum(1 for t in load_trades() if t.get("status") in {"OPEN", "TP1"})
        if open_cnt_after >= MAX_OPEN_TRADES:
            for a_sig in rem_a_plus:
                swapped = await try_smart_swap(app, a_sig)
                if swapped:
                    rec_sw, _ = record_sniper80_signals([a_sig])
                    opened_all.extend(rec_sw)

    for rec in opened_all:
        SIGNAL_CACHE[str(rec["symbol"]).upper()] = time.time()
        logger.info(
            "SNIPER80 OPENED #%s (%s | %dx | margin=$%.2f | risk=$%.2f | TP1=%+.2f%%)",
            rec["symbol"], rec["side"], rec["leverage"], rec["margin_eur"], rec["risk_eur"], rec["tp1_pct"],
        )
        await broadcast_alert(app, format_opened_trade_card(rec))

    return opened_all


async def live_monitor_loop(app: Application) -> None:
    """Окрема фонова задача кожні 30 с: PnL, ранній БУ, TP1 60%, ATR-трейл, Smart Profit, Panic Exit."""
    logger.info("Live monitor loop started (every %ds).", int(LIVE_MONITOR_INTERVAL_SEC))
    await asyncio.sleep(5)
    while True:
        try:
            if time.time() >= BINANCE_RATE_LIMIT_UNTIL:
                await asyncio.wait_for(update_live_trades(app), timeout=25.0)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.warning("live_monitor_loop error: %s", exc)
        await asyncio.sleep(LIVE_MONITOR_INTERVAL_SEC)


async def scanner_loop(app: Application) -> None:
    """Окрема фонова задача кожні 10 хв: пошук снайперських сетапів Топ-45."""
    logger.info("Scanner loop started (every %ds, Top-%d).", int(SCAN_INTERVAL_SEC), TOP_COINS_LIMIT)
    await asyncio.sleep(15)
    while True:
        try:
            if SETTINGS.get("auto_enabled", True) and time.time() >= BINANCE_RATE_LIMIT_UNTIL:
                await asyncio.wait_for(run_scanner_once(app), timeout=100.0)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.warning("scanner_loop error: %s", exc)
        await asyncio.sleep(SCAN_INTERVAL_SEC)


# ==============================================================================
# TELEGRAM ОБРОБНИКИ (КОМАНДИ, МЕНЮ, INLINE-КНОПКИ)
# ==============================================================================

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    register_chat_id(update.effective_chat.id)
    trades = await update_live_trades(context.application)
    await update.message.reply_text(
        format_dashboard(trades),
        parse_mode="HTML",
        reply_markup=MAIN_MENU,
        disable_web_page_preview=True,
    )
    await update.message.reply_text(
        "👇 <b>Керування ботом «🎯 Снайпер 80%»:</b>",
        parse_mode="HTML",
        reply_markup=make_dashboard_keyboard(),
    )


async def cmd_dashboard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    register_chat_id(update.effective_chat.id)
    trades = await update_live_trades(context.application)
    await update.message.reply_text(
        format_dashboard(trades),
        parse_mode="HTML",
        reply_markup=make_dashboard_keyboard(),
        disable_web_page_preview=True,
    )


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    register_chat_id(update.effective_chat.id)
    trades = await update_live_trades(context.application)
    await update.message.reply_text(
        format_stats_view(trades),
        parse_mode="HTML",
        reply_markup=make_stats_keyboard(),
    )


async def cmd_scan(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    register_chat_id(update.effective_chat.id)
    m = await update.message.reply_text("🎯 Сканую Топ-45 Binance Futures за фільтрами Снайпер 80%...")
    opened = await run_scanner_once(context.application, respect_antispam=True)
    trades = await update_live_trades(context.application)
    note = f"✅ Відкрито нових угод: <b>{len(opened)}</b>" if opened else "📭 Ідеальних A+ точок зараз немає — чекаємо чистий вхід."
    await m.edit_text(
        f"{note}\n\n{format_dashboard(trades)}",
        parse_mode="HTML",
        reply_markup=make_dashboard_keyboard(),
        disable_web_page_preview=True,
    )


async def cmd_setbank(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    if not context.args:
        await update.message.reply_text(
            f"🏦 Поточний банк: <b>${get_bank():.2f}</b>\nЗмінити: <code>/setbank 150</code>",
            parse_mode="HTML",
        )
        return
    try:
        val = round(max(10.0, float(context.args[0].replace(",", ".").replace("$", ""))), 2)
    except Exception:
        await update.message.reply_text("❌ Вкажи число, наприклад: <code>/setbank 150</code>", parse_mode="HTML")
        return
    SETTINGS["bank"] = val
    SETTINGS["start_bank"] = val
    await async_save_settings(SETTINGS)
    await update.message.reply_text(f"✅ Банк встановлено: <b>${val:.2f}</b>", parse_mode="HTML")


async def cmd_setchannel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Підключити канал для дублювання угод: /setchannel -1001234567890 або /setchannel @mychannel або /setchannel off"""
    if not update.message:
        return
    if not context.args:
        cur = str(SETTINGS.get("channel_id") or "")
        st = f"<code>{escape_html(cur)}</code>" if cur else "не підключено"
        await update.message.reply_text(
            f"📢 Поточний канал: {st}\n"
            "Підключити (бот має бути адміном каналу): <code>/setchannel -1001234567890</code> або <code>/setchannel @channel</code>\n"
            "Вимкнути: <code>/setchannel off</code>",
            parse_mode="HTML",
        )
        return
    arg = str(context.args[0]).strip()
    if arg.lower() in {"off", "none", "0", "disable"}:
        SETTINGS["channel_id"] = ""
        await async_save_settings(SETTINGS)
        await update.message.reply_text("🔕 Публікацію в канал вимкнено.")
        return
    SETTINGS["channel_id"] = arg
    await async_save_settings(SETTINGS)
    await update.message.reply_text(
        f"✅ Канал <code>{escape_html(arg)}</code> підключено! Усі нові входи, TP1/TP2, Smart Profit та Smart Swap дублюватимуться туди.",
        parse_mode="HTML",
    )


async def cmd_datacheck(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    trades = load_trades()
    lines = [
        "💾 <b>ПЕРЕВІРКА СХОВИЩА RAILWAY</b>",
        f"• DATA_DIR: <code>{escape_html(DATA_DIR)}</code>",
        f"• Банк: <b>${get_bank():.2f}</b> | Угод у файлі: <b>{len(trades)}</b>",
        f"• Канал: <code>{escape_html(str(SETTINGS.get('channel_id') or 'не задано'))}</code>",
    ]
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def handle_menu_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    register_chat_id(update.effective_chat.id)
    txt = (update.message.text or "").strip()
    if "Снайпер" in txt:
        await cmd_dashboard(update, context)
    elif "Аналітика" in txt:
        await cmd_stats(update, context)
    elif "Всі тести" in txt:
        trades = await update_live_trades(context.application)
        await update.message.reply_text(
            format_all_tests_view(trades),
            parse_mode="HTML",
            reply_markup=make_dashboard_keyboard(),
        )
    elif "Налаштування" in txt:
        ch = str(SETTINGS.get("channel_id") or "не підключено")
        await update.message.reply_text(
            "⚙️ <b>НАЛАШТУВАННЯ «🎯 СНАЙПЕР 80%»</b>\n\n"
            f"• 🏦 Банк: <b>${get_bank():.2f}</b> (змінити: <code>/setbank 150</code>)\n"
            f"• 📢 Канал: <code>{escape_html(ch)}</code> (змінити: <code>/setchannel @канал</code>)\n"
            f"• 🎯 Ліміт угод: <b>{MAX_OPEN_TRADES}</b> (макс. {MAX_PER_SIDE} в один бік, ризик ≤ {MAX_PORTFOLIO_RISK_PCT:.0f}%)\n"
            f"• 🛑 Стеля збитку на угоду: <b>≤ ${MAX_LOSS_USD:.2f}</b>\n"
            f"• 📈 Фільтри: 1H+4H тренд · RVOL ≥ {MIN_RVOL_15M}x · ADX ≥ {MIN_ADX_15M:.0f} · Дельта ≥ {MIN_DELTA_PCT:.0f}%\n"
            f"• 🛡️ Захист: ранній БУ +0.15% при +0.85% · TP1 фікс 60% · Smart Profit +25% ROE · BTC Panic Exit",
            parse_mode="HTML",
            reply_markup=make_dashboard_keyboard(),
        )


async def handle_callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    act = query.data
    try:
        if act == "s80:refresh":
            await query.answer("🔄 Оновлюю PnL...")
            trades = await update_live_trades(context.application)
            await query.message.edit_text(format_dashboard(trades), parse_mode="HTML", reply_markup=make_dashboard_keyboard(), disable_web_page_preview=True)
        elif act == "s80:scan":
            await query.answer("🎯 Сканую Топ-45...")
            opened = await run_scanner_once(context.application, respect_antispam=True)
            trades = await update_live_trades(context.application)
            prefix = f"✅ Відкрито нових угод: <b>{len(opened)}</b>\n\n" if opened else ""
            await query.message.edit_text(prefix + format_dashboard(trades), parse_mode="HTML", reply_markup=make_dashboard_keyboard(), disable_web_page_preview=True)
        elif act == "s80:stats":
            await query.answer("📊 Завантажую аналітику...")
            trades = await update_live_trades(context.application)
            await query.message.edit_text(format_stats_view(trades), parse_mode="HTML", reply_markup=make_stats_keyboard())
        elif act == "s80:tests":
            await query.answer("🧪 Активні угоди...")
            trades = await update_live_trades(context.application)
            await query.message.edit_text(format_all_tests_view(trades), parse_mode="HTML", reply_markup=make_dashboard_keyboard())
        elif act == "s80:toggle_notif":
            SETTINGS["notify_signals"] = not bool(SETTINGS.get("notify_signals", True))
            await async_save_settings(SETTINGS)
            await query.answer("🔔 Сповіщення увімкнено" if SETTINGS["notify_signals"] else "🔕 Тихий режим")
            await query.message.edit_reply_markup(reply_markup=make_dashboard_keyboard())
        elif act == "s80:toggle_auto":
            SETTINGS["auto_enabled"] = not bool(SETTINGS.get("auto_enabled", True))
            await async_save_settings(SETTINGS)
            await query.answer("🟢 Авто-вхід увімкнено" if SETTINGS["auto_enabled"] else "🔴 Авто-вхід на паузі")
            trades = load_trades()
            await query.message.edit_text(format_dashboard(trades), parse_mode="HTML", reply_markup=make_dashboard_keyboard(), disable_web_page_preview=True)
        elif act == "s80:reset_ask":
            await query.answer("⚠️ Підтвердіть скидання")
            kb = InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ Так, очистити", callback_data="s80:reset_confirm"),
                InlineKeyboardButton("❌ Скасувати", callback_data="s80:stats"),
            ]])
            await query.message.edit_text("⚠️ <b>Скинути всю історію та повернути банк до стартового?</b>", parse_mode="HTML", reply_markup=kb)
        elif act == "s80:reset_confirm":
            save_trades([], allow_clear=True)
            save_lessons(_default_lessons())
            SETTINGS["bank"] = float(SETTINGS.get("start_bank", DEFAULT_BANK) or DEFAULT_BANK)
            await async_save_settings(SETTINGS)
            await query.answer("🗑 Історію очищено!")
            await query.message.edit_text(format_dashboard([]), parse_mode="HTML", reply_markup=make_dashboard_keyboard(), disable_web_page_preview=True)
    except Exception as exc:
        logger.debug("Callback error (%s): %s", act, exc)


async def post_init(app: Application) -> None:
    ensure_trades_file()
    app.bot_data["live_task"] = asyncio.create_task(live_monitor_loop(app))
    app.bot_data["scan_task"] = asyncio.create_task(scanner_loop(app))


async def post_shutdown(app: Application) -> None:
    for k in ("live_task", "scan_task"):
        tk = app.bot_data.get(k)
        if tk:
            tk.cancel()


def main() -> None:
    if not TOKEN:
        raise RuntimeError("Не задано BOT_TOKEN у змінних середовища Railway!")
    req = HTTPXRequest(
        connection_pool_size=12,
        connect_timeout=20.0,
        read_timeout=20.0,
        write_timeout=20.0,
        pool_timeout=20.0,
    )
    app = (
        Application.builder()
        .token(TOKEN)
        .request(req)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("scan", cmd_scan))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("setbank", cmd_setbank))
    app.add_handler(CommandHandler("setchannel", cmd_setchannel))
    app.add_handler(CommandHandler("datacheck", cmd_datacheck))
    app.add_handler(CallbackQueryHandler(handle_callbacks))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_menu_text))

    logger.info("Starting Sniper 80%% standalone bot... DATA_DIR=%s", DATA_DIR)
    app.run_polling(drop_pending_updates=True, bootstrap_retries=5)


if __name__ == "__main__":
    main()
