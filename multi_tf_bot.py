import time
import os
import math
import numpy as np
import pandas as pd
import yfinance as yf
from tickerall import Tickerall
from biquote import Biquote
from datetime import datetime, timedelta, timezone

# --- CONFIGURATION & AUTO-CONNECT ---
MIN_RR_RATIO = 3.0
TRADES_PLACED_THIS_RUN = 0
ADX_THRESHOLD = 25.0

ATR_SL_MULT = 1.5
ATR_TRAIL_MULT = 2.0

RISK_PER_TRADE_PERCENT = 0.005
USD_TO_ACCOUNT = 1500.0

H4_EMA_PERIOD = 20

API_KEY = os.getenv("TICKERALL_API_KEY")
MT5_LOGIN = os.getenv("MT5_LOGIN")
MT5_PASSWORD = os.getenv("MT5_PASSWORD")
MT5_SERVER = os.getenv("MT5_SERVER")

if not all([API_KEY, MT5_LOGIN, MT5_PASSWORD, MT5_SERVER]):
    print("ERROR: Missing MT5 or TickerAll credentials in GitHub Secrets.")
    exit(1)

# --- WEEKEND FILTER ---
now = datetime.now(timezone.utc)
if (now.weekday() == 5) or (now.weekday() == 6 and now.hour < 21) or (now.weekday() == 4 and now.hour >= 21):
    print("🛑 WEEKEND DETECTED: Forex market is closed. Going back to sleep.")
    exit(0)

client = Tickerall(api_key=API_KEY)
bq = Biquote()

print("Connecting to NairaProp account via TickerAll (Keep-Alive Mode)...")
try:
    session = client.sessions.keep_alive(
        broker="mt5",
        server=MT5_SERVER,
        account=int(MT5_LOGIN),
        password=MT5_PASSWORD,
    )
    ACCOUNT_ID = session.account_id
    print(f"✅ Connected! Account ID: {ACCOUNT_ID}")
except Exception as e:
    print(f"❌ Failed to connect to broker: {repr(e)}")
    exit(1)

# --- SAFETY LIMITS ---
MAX_OPEN_TRADES = 2

MIN_SL_PIPS_STANDARD = 15.0
MIN_SL_PIPS_JPY = 20.0
MIN_SL_PIPS_GOLD = 800.0

MAX_SL_PIPS_STANDARD = 60.0
MAX_SL_PIPS_JPY = 80.0
MAX_SL_GOLD = 10.0

LOT_SIZES = {
    "EURUSDm": "0.05",
    "GBPUSDm": "0.05",
    "GBPJPYm": "0.02",
    "AUDJPYm": "0.02",
    "XAUUSDm": "0.01",
}
DEFAULT_LOT_SIZE = "0.01"

# --- PROP FIRM RULES ---
DAILY_LOSS_LIMIT_PERCENT = 0.03
MAX_LOSS_LIMIT_PERCENT = 0.06
INITIAL_ACCOUNT_BALANCE = 1500000.00
ACCOUNT_EQUITY = INITIAL_ACCOUNT_BALANCE
ALLOW_NEWS_TRADING = True

PAIRS = [
    ("GC=F", "XAUUSDm"),
    ("EURUSD=X", "EURUSDm"),
    ("GBPUSD=X", "GBPUSDm"),
    ("GBPJPY=X", "GBPJPYm"),
    ("AUDJPY=X", "AUDJPYm"),
]

SYMBOL_MAP = {
    "EURUSDm": "EURUSD=X",
    "GBPUSDm": "GBPUSD=X",
    "GBPJPYm": "GBPJPY=X",
    "AUDJPYm": "AUDJPY=X",
    "XAUUSDm": "GC=F",
}

CORRELATION_GROUPS = {
    "EURUSDm": {"EURUSDm", "GBPUSDm", "XAUUSDm"},
    "GBPUSDm": {"EURUSDm", "GBPUSDm", "XAUUSDm"},
    "XAUUSDm": {"EURUSDm", "GBPUSDm", "XAUUSDm"},
    "GBPJPYm": {"GBPJPYm", "AUDJPYm"},
    "AUDJPYm": {"GBPJPYm", "AUDJPYm"},
}

ENTRY_FIELD_NAMES = [
    "entry_price", "entry", "open_price", "price_open", "openPrice",
    "price", "avg_price", "average_price", "open"
]

print("Starting Advanced SMC Bot (Biquote H4 Fix + ATR SL + Risk Sizing + H4 Context + Correlation)...")


# --- HELPERS ---
def get_attr_safe(obj, names, default=None):
    for name in names:
        if isinstance(obj, dict) and name in obj and obj[name] is not None:
            return obj[name]
        if hasattr(obj, name):
            val = getattr(obj, name)
            if val is not None:
                return val
    return default


def normalize_side(raw_side):
    s = str(raw_side or "").strip().lower()
    if s in ("0", "buy", "order_side_buy", "position_type_buy"):
        return "buy"
    if s in ("1", "sell", "order_side_sell", "position_type_sell"):
        return "sell"
    return s


def is_position_risk_free(pos) -> bool:
    try:
        entry = float(get_attr_safe(pos, ENTRY_FIELD_NAMES, 0.0) or 0.0)
        sl = float(get_attr_safe(pos, ["stop_loss", "sl", "stopLoss"], 0.0) or 0.0)
        side = normalize_side(get_attr_safe(pos, ["side", "type"]))

        if entry <= 0.0 or sl <= 0.0:
            return False
        if side == "buy" and sl >= entry:
            return True
        if side == "sell" and sl <= entry:
            return True
        return False
    except Exception:
        return False


def price_decimals(symbol: str) -> int:
    sym = symbol.upper()
    if "XAU" in sym:
        return 2
    if "JPY" in sym:
        return 3
    return 5


def fmt_price(symbol: str, value: float) -> float:
    return round(float(value), price_decimals(symbol))


def get_pip_buffer(symbol: str, tier_step: int = 1) -> float:
    sym = symbol.upper()
    if "XAU" in sym:
        base = 0.15
    elif "JPY" in sym:
        base = 0.015
    else:
        base = 0.00015
    return base * tier_step


def get_sl_buffer(symbol: str) -> float:
    sym = symbol.upper()
    if "XAU" in sym:
        return 0.20
    if "JPY" in sym:
        return 0.020
    return 0.00020


def to_bq_symbol(mt5_symbol: str) -> str:
    sym = str(mt5_symbol or "").strip().upper()
    if sym.endswith("M"):
        sym = sym[:-1]
    return sym


def normalize_df(df: pd.DataFrame) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame()

    df = df.copy()

    if isinstance(df.index, pd.DatetimeIndex):
        df = df.reset_index()

    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)

    df.columns = [str(c).lower() for c in df.columns]

    if "datetime" not in df.columns:
        for c in ("date", "time", "index"):
            if c in df.columns:
                df = df.rename(columns={c: "datetime"})
                break

    for c in ("open", "high", "low", "close"):
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")

    if "datetime" in df.columns:
        df["datetime"] = pd.to_datetime(df["datetime"], errors="coerce")
        df = df.dropna(subset=["datetime"]).sort_values("datetime").reset_index(drop=True)

    return df


def resample_h4(df_h1: pd.DataFrame) -> pd.DataFrame:
    if df_h1 is None or df_h1.empty or "datetime" not in df_h1.columns:
        return pd.DataFrame()

    try:
        d = df_h1.copy().set_index("datetime")
        h4 = d.resample("4h").agg({
            "open": "first",
            "high": "max",
            "low": "min",
            "close": "last",
        }).dropna().reset_index()
        return h4
    except Exception:
        return pd.DataFrame()


def fetch_bq_ohlc(bq_symbol: str, intervals, limit=200):
    last_err = None
    for interval in intervals:
        try:
            rows = bq.ohlc(bq_symbol, interval=interval, limit=limit)
            df = normalize_df(pd.DataFrame(rows))
            if not df.empty and {"open", "high", "low", "close"}.issubset(df.columns):
                return df
            last_err = ValueError(f"Empty/invalid OHLC for interval {interval}")
        except Exception as e:
            last_err = e
    raise last_err if last_err else ValueError("Biquote OHLC failed")


def fetch_market_data(yf_symbol: str, mt5_symbol: str):
    """
    Returns (live_price, df_m15, df_h1, df_h4, source) or None.
    Biquote first, yfinance fallback.
    """
    bq_symbol = to_bq_symbol(mt5_symbol)

    # 1. Biquote primary
    try:
        tick = bq.tick(bq_symbol)
        live_price = float(tick.get("mid"))
        if live_price <= 0:
            raise ValueError("Invalid Biquote mid price")

        df = fetch_bq_ohlc(bq_symbol, ("15m", "15min"), 200)
        df_h1 = fetch_bq_ohlc(bq_symbol, ("1h", "60min"), 300)

        # Try direct 4h from Biquote first, then resample H1
        df_h4 = pd.DataFrame()
        try:
            df_h4 = fetch_bq_ohlc(bq_symbol, ("4h",), 60)
        except Exception:
            df_h4 = pd.DataFrame()

        if df_h4.empty:
            df_h4 = resample_h4(df_h1)

        print(f"   [DEBUG Biquote] M15={len(df)}, H1={len(df_h1)}, H4={len(df_h4)}")

        if len(df) < 50 or len(df_h1) < 10 or len(df_h4) < 8:
            raise ValueError(
                f"Insufficient Biquote candles: M15={len(df)}, H1={len(df_h1)}, H4={len(df_h4)}"
            )

        return live_price, df, df_h1, df_h4, "Biquote"

    except Exception as e:
        print(f"   ⚠️ Biquote failed ({repr(e)}). Falling back to yfinance...")

    # 2. yfinance fallback
    try:
        ticker = yf.Ticker(yf_symbol)
        df = ticker.history(period="5d", interval="15m")
        df_h1 = ticker.history(period="30d", interval="1h")

        df = normalize_df(df)
        df_h1 = normalize_df(df_h1)
        df_h4 = resample_h4(df_h1)

        print(f"   [DEBUG yfinance] M15={len(df)}, H1={len(df_h1)}, H4={len(df_h4)}")

        if df.empty or df_h1.empty or len(df) < 50 or len(df_h4) < 8:
            raise ValueError("Insufficient yfinance candles/H4")

        live_price = float(df["close"].iloc[-1])
        return live_price, df, df_h1, df_h4, "yfinance fallback"

    except Exception as yf_err:
        print(f"   ❌ Both Biquote and yfinance failed: {repr(yf_err)}")
        return None


# --- ATR ---
def calculate_atr(df, period=14):
    try:
        df = df.copy()
        prev_close = df["close"].shift(1)
        tr1 = df["high"] - df["low"]
        tr2 = (df["high"] - prev_close).abs()
        tr3 = (df["low"] - prev_close).abs()
        df["tr"] = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
        df["atr"] = df["tr"].ewm(alpha=1 / period, adjust=False).mean()
        return df
    except Exception:
        return df


# --- ADX ---
def calculate_adx(df, period=14):
    try:
        df = df.copy()
        df["prev_close"] = df["close"].shift(1)
        df["prev_high"] = df["high"].shift(1)
        df["prev_low"] = df["low"].shift(1)

        df["tr1"] = df["high"] - df["low"]
        df["tr2"] = (df["high"] - df["prev_close"]).abs()
        df["tr3"] = (df["low"] - df["prev_close"]).abs()
        df["tr"] = df[["tr1", "tr2", "tr3"]].max(axis=1)

        df["up_move"] = df["high"] - df["prev_high"]
        df["down_move"] = df["prev_low"] - df["low"]

        df["+dm"] = np.where((df["up_move"] > df["down_move"]) & (df["up_move"] > 0), df["up_move"], 0.0)
        df["-dm"] = np.where((df["down_move"] > df["up_move"]) & (df["down_move"] > 0), df["down_move"], 0.0)

        df["tr_smooth"] = df["tr"].ewm(alpha=1 / period, adjust=False).mean()
        df["+dm_smooth"] = df["+dm"].ewm(alpha=1 / period, adjust=False).mean()
        df["-dm_smooth"] = df["-dm"].ewm(alpha=1 / period, adjust=False).mean()

        df["+di"] = 100 * (df["+dm_smooth"] / df["tr_smooth"])
        df["-di"] = 100 * (df["-dm_smooth"] / df["tr_smooth"])

        denom = df["+di"] + df["-di"]
        df["dx"] = 100 * (df["+di"] - df["-di"]).abs() / denom.replace(0, np.nan)
        df["adx"] = df["dx"].ewm(alpha=1 / period, adjust=False).mean()
        return df

    except Exception:
        return df


# --- PIVOT SWEEP HELPERS ---
def find_pivot_low(df, lookback=20, wing=2):
    try:
        lows = df["low"].values
        n = len(lows)
        max_i = n - wing - 2
        min_i = max(n - lookback, wing)
        for i in range(max_i, min_i, -1):
            left_ok = all(lows[i] <= lows[i - j] for j in range(1, wing + 1))
            right_ok = all(lows[i] <= lows[i + j] for j in range(1, wing + 1))
            if left_ok and right_ok:
                return float(lows[i])
    except Exception:
        pass
    return None


def find_pivot_high(df, lookback=20, wing=2):
    try:
        highs = df["high"].values
        n = len(highs)
        max_i = n - wing - 2
        min_i = max(n - lookback, wing)
        for i in range(max_i, min_i, -1):
            left_ok = all(highs[i] >= highs[i - j] for j in range(1, wing + 1))
            right_ok = all(highs[i] >= highs[i + j] for j in range(1, wing + 1))
            if left_ok and right_ok:
                return float(highs[i])
    except Exception:
        pass
    return None


def correlation_blocked(symbol, active_symbols):
    group = CORRELATION_GROUPS.get(symbol)
    if not group:
        return False
    others = (active_symbols - {symbol}) & group
    return len(others) > 0


# --- NEWS FILTER ---
def is_news_time():
    if ALLOW_NEWS_TRADING:
        return False
    try:
        import forexfactory
        now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
        df = forexfactory.read(currencies=["USD", "EUR", "GBP", "JPY"], impacts=["high"])
        df["datetime_utc"] = pd.to_datetime(df["datetime_utc"])
        upcoming = df[
            (df["datetime_utc"] >= now_utc) &
            (df["datetime_utc"] <= now_utc + timedelta(minutes=30))
        ]
        return not upcoming.empty
    except Exception as e:
        print(f"⚠️ News filter check error: {repr(e)}")
        return False


# --- PROP FIRM CHECK ---
def check_prop_firm_rules():
    global ACCOUNT_EQUITY
    try:
        acc_detail = client.accounts.get(ACCOUNT_ID)
        acc_info = get_attr_safe(acc_detail, ["account"], acc_detail)
        balance = float(get_attr_safe(acc_info, ["balance"], 0.0) or 0.0)
        equity = float(get_attr_safe(acc_info, ["equity"], 0.0) or 0.0)
        ACCOUNT_EQUITY = equity

        current_daily_loss = ((balance - equity) / balance) if balance > 0 else 0.0
        total_loss = ((INITIAL_ACCOUNT_BALANCE - equity) / INITIAL_ACCOUNT_BALANCE) if INITIAL_ACCOUNT_BALANCE > 0 else 0.0

        print(
            f"📊 Account: Balance={balance:.2f}, Equity={equity:.2f}, "
            f"DailyFloatingDD={current_daily_loss*100:.2f}%, TotalDD={total_loss*100:.2f}%"
        )

        if current_daily_loss >= DAILY_LOSS_LIMIT_PERCENT:
            print("🛑 DAILY LOSS BREACH: Stopping all new trades.")
            return False
        if total_loss >= MAX_LOSS_LIMIT_PERCENT:
            print("🛑 MAX LOSS BREACH: Stopping all new trades.")
            return False
        return True
    except Exception as e:
        print(f"⚠️ Could not check rules: {repr(e)}. Proceeding.")
        return True


# --- RISK-PERCENT LOT SIZING ---
def calculate_lot_size(symbol, risk_distance):
    max_lot = float(LOT_SIZES.get(symbol, DEFAULT_LOT_SIZE))
    risk_amount = ACCOUNT_EQUITY * RISK_PER_TRADE_PERCENT

    if risk_amount <= 0 or risk_distance <= 0:
        return max_lot

    sym = symbol.upper()

    if "XAU" in sym:
        loss_per_lot = risk_distance * 100 * USD_TO_ACCOUNT
    elif "JPY" in sym:
        pips = risk_distance / 0.01
        loss_per_lot = pips * 6.67 * USD_TO_ACCOUNT
    else:
        pips = risk_distance / 0.0001
        loss_per_lot = pips * 10 * USD_TO_ACCOUNT

    if loss_per_lot <= 0:
        return max_lot

    raw_lot = risk_amount / loss_per_lot
    lot = math.floor(raw_lot * 100) / 100
    lot = max(0.01, lot)
    lot = min(lot, max_lot)
    return round(lot, 2)


# --- MANAGE OPEN TRADES ---
def manage_open_trades():
    try:
        acc_detail = client.accounts.get(ACCOUNT_ID)
        positions = get_attr_safe(acc_detail, ["positions"], []) or []
        print(f"🔎 Open positions count: {len(positions)}")

        for pos in positions:
            ticket = get_attr_safe(pos, ["ticket", "id", "position_id", "order_ticket"])
            symbol = str(get_attr_safe(pos, ["symbol", "instrument"], ""))
            side = normalize_side(get_attr_safe(pos, ["side", "type"]))
            entry = float(get_attr_safe(pos, ENTRY_FIELD_NAMES, 0.0) or 0.0)
            current_price = float(get_attr_safe(pos, ["current_price", "price_current", "priceCurrent", "close_price", "market_price"], 0.0) or 0.0)
            current_sl = float(get_attr_safe(pos, ["stop_loss", "sl", "stopLoss"], 0.0) or 0.0)
            tp = float(get_attr_safe(pos, ["take_profit", "tp", "takeProfit"], 0.0) or 0.0)

            print(
                f"   [DEBUG Pos] symbol={symbol} ticket={ticket} side={side} "
                f"entry={entry} curr={current_price} sl={current_sl} tp={tp}"
            )

            if not ticket or not symbol or side not in ("buy", "sell"):
                continue

            # Ghost trade detection
            if current_sl > 0 and current_price > 0:
                buffer = get_sl_buffer(symbol)
                if side == "buy" and current_price < (current_sl - buffer):
                    print(f"👻 GHOST TRADE DETECTED on {symbol} (#{ticket}). Force closing...")
                    try:
                        client.positions.close(ACCOUNT_ID, ticket=ticket)
                    except Exception as e:
                        print(f"   ❌ Failed: {repr(e)}")
                    continue
                elif side == "sell" and current_price > (current_sl + buffer):
                    print(f"👻 GHOST TRADE DETECTED on {symbol} (#{ticket}). Force closing...")
                    try:
                        client.positions.close(ACCOUNT_ID, ticket=ticket)
                    except Exception as e:
                        print(f"   ❌ Failed: {repr(e)}")
                    continue

            if entry <= 0.0 or current_price <= 0.0:
                continue

            if current_sl > 0.0:
                risk_distance = abs(entry - current_sl)
            elif tp > 0.0:
                risk_distance = abs(tp - entry) / MIN_RR_RATIO
            else:
                risk_distance = 0.0

            if risk_distance <= 0:
                continue

            # ATR for adaptive trailing
            atr = None
            try:
                yf_symbol = SYMBOL_MAP.get(symbol)
                if yf_symbol:
                    data = fetch_market_data(yf_symbol, symbol)
                    if data:
                        _, df_pos, _, _, _ = data
                        df_pos = calculate_atr(df_pos)
                        atr = float(df_pos["atr"].iloc[-1])
            except Exception:
                atr = None

            buf = get_pip_buffer(symbol, tier_step=1)
            new_sl = None

            if side == "buy":
                profit_r = (current_price - entry) / risk_distance
                print(f"   📈 {symbol} (#{ticket}) BUY profit_r={profit_r:.2f}R")

                candidate = None
                if profit_r >= 1.0:
                    candidate = entry + buf
                if profit_r >= 1.5 and atr:
                    atr_candidate = current_price - (atr * ATR_TRAIL_MULT)
                    candidate = atr_candidate if candidate is None else max(candidate, atr_candidate)
                if profit_r >= 2.0:
                    candidate = max(candidate if candidate is not None else entry, entry + risk_distance * 1.0 + buf)
                if profit_r >= 2.5:
                    candidate = max(candidate if candidate is not None else entry, entry + risk_distance * 1.5 + buf)

                if candidate is not None:
                    formatted = fmt_price(symbol, candidate)
                    if formatted > current_sl and formatted < current_price:
                        new_sl = formatted

            elif side == "sell":
                profit_r = (entry - current_price) / risk_distance
                print(f"   📉 {symbol} (#{ticket}) SELL profit_r={profit_r:.2f}R")

                candidate = None
                if profit_r >= 1.0:
                    candidate = entry - buf
                if profit_r >= 1.5 and atr:
                    atr_candidate = current_price + (atr * ATR_TRAIL_MULT)
                    candidate = atr_candidate if candidate is None else min(candidate, atr_candidate)
                if profit_r >= 2.0:
                    candidate = min(candidate if candidate is not None else entry, entry - risk_distance * 1.0 - buf)
                if profit_r >= 2.5:
                    candidate = min(candidate if candidate is not None else entry, entry - risk_distance * 1.5 - buf)

                if candidate is not None:
                    formatted = fmt_price(symbol, candidate)
                    improves = (current_sl == 0.0) or (formatted < current_sl)
                    if improves and formatted > current_price:
                        new_sl = formatted

            if new_sl is not None:
                try:
                    print(f"🛡️ Modifying SL for {symbol} (#{ticket}) from {current_sl} -> {new_sl}")
                    client.positions.modify(ACCOUNT_ID, ticket=ticket, stop_loss=new_sl)
                except Exception as e:
                    print(f"   ❌ Failed: {repr(e)}")

    except Exception as e:
        print(f"❌ Trade management error: {repr(e)}")


# --- GLOBAL CLEANUP ---
def cleanup_invalid_orders():
    try:
        all_pending_orders = client.orders.list_pending(ACCOUNT_ID, wait_ms=3000) or []
        if not all_pending_orders:
            return

        ticker_cache = {}

        for order in all_pending_orders:
            o_symbol = str(get_attr_safe(order, ["symbol", "instrument"], ""))
            o_state = str(get_attr_safe(order, ["state", "status"], "")).lower()
            o_id = get_attr_safe(order, ["order_ticket", "ticket", "id"])
            o_side = normalize_side(get_attr_safe(order, ["side", "type"]))
            o_sl = float(get_attr_safe(order, ["stop_loss", "sl", "stopLoss"], 0.0) or 0.0)
            o_tp = float(get_attr_safe(order, ["take_profit", "tp", "takeProfit"], 0.0) or 0.0)

            if o_state and o_state != "placed":
                continue

            yf_symbol = SYMBOL_MAP.get(o_symbol)
            if not yf_symbol:
                continue

            if o_symbol not in ticker_cache:
                data = fetch_market_data(yf_symbol, o_symbol)
                if not data:
                    continue
                check_price, _, df_h1, _, _ = data

                try:
                    df_h1["EMA_50"] = df_h1["close"].ewm(span=50, adjust=False).mean()
                    h1_bullish = float(df_h1["close"].iloc[-1]) > float(df_h1["EMA_50"].iloc[-1])
                    ticker_cache[o_symbol] = (check_price, h1_bullish)
                except Exception:
                    continue

            check_price, h1_bullish = ticker_cache[o_symbol]
            is_valid = True
            reason = ""

            if o_side == "sell" and h1_bullish:
                is_valid = False
                reason = "H1 trend flipped Bullish"
            elif o_side == "buy" and not h1_bullish:
                is_valid = False
                reason = "H1 trend flipped Bearish"
            elif check_price > 0 and o_sl > 0:
                if o_side == "sell" and check_price > o_sl:
                    is_valid = False
                    reason = "Price blew past SELL SL"
                elif o_side == "buy" and check_price < o_sl:
                    is_valid = False
                    reason = "Price blew past BUY SL"

            if is_valid and check_price > 0 and o_tp > 0:
                if o_side == "sell" and check_price <= o_tp:
                    is_valid = False
                    reason = "Price reached SELL TP"
                elif o_side == "buy" and check_price >= o_tp:
                    is_valid = False
                    reason = "Price reached BUY TP"

            if not is_valid and o_id is not None:
                print(f"🗑️ Canceling INVALID {o_side.upper()} limit on {o_symbol}. Reason: {reason}")
                try:
                    client.orders.cancel_pending(ACCOUNT_ID, o_id)
                except Exception as e:
                    print(f"   ⚠️ Failed to cancel: {repr(e)}")

    except Exception as e:
        print(f"⚠️ Error during global cleanup: {repr(e)}")


# --- STRATEGY & EXECUTION ---
def check_pair(yf_symbol, mt5_symbol):
    global TRADES_PLACED_THIS_RUN

    print(f"\n--- Checking {mt5_symbol} ({yf_symbol}) ---")

    # 0. Global exposure validation
    try:
        all_pending_orders = client.orders.list_pending(ACCOUNT_ID, wait_ms=3000) or []
        acc_detail = client.accounts.get(ACCOUNT_ID)
        positions = get_attr_safe(acc_detail, ["positions"], []) or []

        valid_pending_symbols = [
            str(get_attr_safe(o, ["symbol", "instrument"], ""))
            for o in all_pending_orders
            if str(get_attr_safe(o, ["state", "status"], "")).lower() == "placed"
        ]

        risky_positions = [pos for pos in positions if not is_position_risk_free(pos)]
        total_risky_exposure = len(risky_positions) + len(valid_pending_symbols) + TRADES_PLACED_THIS_RUN

        if total_risky_exposure >= MAX_OPEN_TRADES:
            print(f"🛑 MAX RISKY EXPOSURE REACHED ({total_risky_exposure}/{MAX_OPEN_TRADES}). Skipping.")
            return

        if mt5_symbol in valid_pending_symbols:
            print(f"ℹ️ Valid pending order already exists for {mt5_symbol}. Skipping.")
            return

        for pos in positions:
            if str(get_attr_safe(pos, ["symbol", "instrument"], "")) == mt5_symbol:
                print(f"ℹ️ Active position already exists for {mt5_symbol}. Skipping.")
                return

        active_symbols = set(valid_pending_symbols)
        for pos in positions:
            active_symbols.add(str(get_attr_safe(pos, ["symbol", "instrument"], "")))

        if correlation_blocked(mt5_symbol, active_symbols):
            print(f"🛑 CORRELATION FILTER: another correlated symbol is active. Skipping {mt5_symbol}.")
            return

    except Exception as e:
        print(f"⚠️ Error checking global risk: {repr(e)}")
        return

    # 1. Fetch data
    data = fetch_market_data(yf_symbol, mt5_symbol)
    if not data:
        return

    live_price, df, df_h1, df_h4, source = data
    print(f"   📡 Live price ({source}): {live_price}")

    # 2. ADX + ATR
    df = calculate_adx(df)
    df = calculate_atr(df)
    current_adx = float(df["adx"].iloc[-1])

    if pd.isna(current_adx):
        print("   ⚠️ Not enough data to calculate ADX. Skipping.")
        return

    print(f"   📊 Current ADX: {current_adx:.2f}")
    if current_adx < ADX_THRESHOLD:
        print(f"   🛑 MARKET IS RANGING (ADX < {ADX_THRESHOLD}). Skipping {mt5_symbol}.")
        return

    atr = float(df["atr"].iloc[-1])
    sl_buffer = max(get_sl_buffer(mt5_symbol), atr * ATR_SL_MULT)
    print(f"   📐 ATR: {atr:.5f}, SL buffer: {sl_buffer:.5f}")

    # 3. H1 trend
    try:
        df_h1["EMA_50"] = df_h1["close"].ewm(span=50, adjust=False).mean()
        h1_bullish = float(df_h1["close"].iloc[-1]) > float(df_h1["EMA_50"].iloc[-1])
    except Exception as e:
        print(f"   ⚠️ Error calculating H1 trend: {repr(e)}")
        return

    # 4. H4 context (adaptive EMA period + adaptive lookback)
    try:
        h4_len = len(df_h4)
        h4_ema_period = min(H4_EMA_PERIOD, max(3, h4_len - 2))
        df_h4["EMA_H4"] = df_h4["close"].ewm(span=h4_ema_period, adjust=False).mean()
        h4_bullish = float(df_h4["close"].iloc[-1]) > float(df_h4["EMA_H4"].iloc[-1])
        h4_lookback = min(20, h4_len)
        print(f"   [DEBUG H4] len={h4_len}, ema_period={h4_ema_period}, lookback={h4_lookback}")
    except Exception as e:
        print(f"   ⚠️ Error calculating H4 trend: {repr(e)}")
        return

    if h4_bullish != h1_bullish:
        print(f"   🛑 H4/H1 NOT ALIGNED (H4={h4_bullish}, H1={h1_bullish}). Skipping.")
        return

    current_price = live_price
    major_high = float(df_h4["high"].iloc[-h4_lookback:].max())
    major_low = float(df_h4["low"].iloc[-h4_lookback:].min())

    # M15 range for discount/premium
    m15_high = float(df["high"].iloc[-50:].max())
    m15_low = float(df["low"].iloc[-50:].min())
    equilibrium = (m15_high + m15_low) / 2

    curr_open = float(df["open"].iloc[-1])
    curr_close = float(df["close"].iloc[-1])
    curr_low = float(df["low"].iloc[-1])
    curr_high = float(df["high"].iloc[-1])
    body_size = abs(curr_close - curr_open)
    lower_wick = min(curr_open, curr_close) - curr_low
    upper_wick = curr_high - max(curr_open, curr_close)

    # ==========================================
    # STRATEGY 1: SMC FVG + LIQUIDITY SWEEP
    # ==========================================
    c1_high = float(df["high"].iloc[-3])
    c1_low = float(df["low"].iloc[-3])
    c2_open = float(df["open"].iloc[-2])
    c2_close = float(df["close"].iloc[-2])
    c3_high = float(df["high"].iloc[-1])
    c3_low = float(df["low"].iloc[-1])

    displacement = abs(c2_close - c2_open) > (atr * 1.5)

    bullish_fvg = (
        c3_low > c1_high
        and displacement
        and c1_high < equilibrium
        and curr_close > c1_high
    )

    bearish_fvg = (
        c3_high < c1_low
        and displacement
        and c1_low > equilibrium
        and curr_close < c1_low
    )

    pivot_low = find_pivot_low(df, lookback=20, wing=2)
    pivot_high = find_pivot_high(df, lookback=20, wing=2)

    bullish_sweep = (
        pivot_low is not None
        and curr_low < pivot_low
        and curr_close > pivot_low
        and lower_wick >= body_size
    )

    bearish_sweep = (
        pivot_high is not None
        and curr_high > pivot_high
        and curr_close < pivot_high
        and upper_wick >= body_size
    )

    if bullish_fvg and h1_bullish:
        print("🟢 SMC Bullish FVG (displacement + discount + unmitigated) -> Limit Order")
        if bullish_sweep:
            print("   🛡️ Confirmed pivot sweep + reclaim. SL below sweep wick.")
            sl = curr_low - sl_buffer
        else:
            sl = float(df["low"].iloc[-3:].min()) - sl_buffer

        execute_trade(mt5_symbol, "buy", "limit", c1_high, sl, major_high, current_price)
        return

    elif bearish_fvg and not h1_bullish:
        print("🔴 SMC Bearish FVG (displacement + premium + unmitigated) -> Limit Order")
        if bearish_sweep:
            print("   🛡️ Confirmed pivot sweep + reclaim. SL above sweep wick.")
            sl = curr_high + sl_buffer
        else:
            sl = float(df["high"].iloc[-3:].max()) + sl_buffer

        execute_trade(mt5_symbol, "sell", "limit", c1_low, sl, major_low, current_price)
        return

    # ==========================================
    # STRATEGY 2: BREAK & RETEST
    # ==========================================
    recent_high = float(df["high"].iloc[-25:-1].max())
    recent_low = float(df["low"].iloc[-25:-1].min())
    prev_close = float(df["close"].iloc[-2])

    if (prev_close > recent_high) and (curr_low <= recent_high) and (curr_close > curr_open) and h1_bullish:
        print("🟢 Bullish B&R -> Limit Order")
        sl = curr_low - sl_buffer
        execute_trade(mt5_symbol, "buy", "limit", recent_high, sl, major_high, current_price)
        return

    elif (prev_close < recent_low) and (curr_high >= recent_low) and (curr_close < curr_open) and not h1_bullish:
        print("🔴 Bearish B&R -> Limit Order")
        sl = curr_high + sl_buffer
        execute_trade(mt5_symbol, "sell", "limit", recent_low, sl, major_low, current_price)
        return

    # ==========================================
    # STRATEGY 3: APA (PIN BAR / ENGULFING)
    # ==========================================
    prev_open = float(df["open"].iloc[-2])

    bull_pin = (lower_wick > (body_size * 2)) and (upper_wick < body_size) and (curr_close > curr_open)
    bull_engulf = (
        (prev_close < prev_open) and (curr_close > curr_open) and
        (curr_close > prev_open) and (curr_open < prev_close)
    )

    bear_pin = (upper_wick > (body_size * 2)) and (lower_wick < body_size) and (curr_close < curr_open)
    bear_engulf = (
        (prev_close > prev_open) and (curr_close < curr_open) and
        (curr_close < prev_open) and (curr_open > prev_close)
    )

    if (bull_pin or bull_engulf) and h1_bullish:
        print("🟢 APA Bullish -> Market Order")
        sl = curr_low - sl_buffer
        execute_trade(mt5_symbol, "buy", "market", current_price, sl, major_high, current_price)
        return

    elif (bear_pin or bear_engulf) and not h1_bullish:
        print("🔴 APA Bearish -> Market Order")
        sl = curr_high + sl_buffer
        execute_trade(mt5_symbol, "sell", "market", current_price, sl, major_low, current_price)
        return

    print("No clear setup right now.")


# --- PLACE TRADE ---
def execute_trade(symbol, side, order_type, entry_price, sl, original_major_target, current_price):
    global TRADES_PLACED_THIS_RUN

    order_side = "BUY" if side.lower() == "buy" else "SELL"

    fmt_entry = fmt_price(symbol, entry_price)
    fmt_sl = fmt_price(symbol, sl)
    risk_distance = abs(fmt_entry - fmt_sl)

    if risk_distance <= 0:
        print(f"❌ Invalid risk_distance (0) for {symbol}. Aborting order.")
        return

    # Minimum SL
    if "XAU" in symbol:
        min_sl = MIN_SL_PIPS_GOLD * 0.01
    elif "JPY" in symbol:
        min_sl = MIN_SL_PIPS_JPY * 0.01
    else:
        min_sl = MIN_SL_PIPS_STANDARD * 0.0001

    if risk_distance < min_sl:
        print(
            f"❌ ABORTING TRADE: SL too tight for {symbol}. "
            f"Risk ({risk_distance:.5f}) < min ({min_sl:.5f})."
        )
        return

    # Maximum SL
    if "XAU" in symbol:
        if risk_distance > MAX_SL_GOLD:
            print(
                f"❌ ABORTING TRADE: Gold SL too wide. "
                f"Risk ({risk_distance:.2f}) > max allowed ({MAX_SL_GOLD})."
            )
            return
    elif "JPY" in symbol:
        risk_pips = risk_distance * 100
        if risk_pips > MAX_SL_PIPS_JPY:
            print(
                f"❌ ABORTING TRADE: {symbol} SL too wide. "
                f"Risk ({risk_pips:.1f} pips) > max allowed ({MAX_SL_PIPS_JPY})."
            )
            return
    else:
        risk_pips = risk_distance * 10000
        if risk_pips > MAX_SL_PIPS_STANDARD:
            print(
                f"❌ ABORTING TRADE: {symbol} SL too wide. "
                f"Risk ({risk_pips:.1f} pips) > max allowed ({MAX_SL_PIPS_STANDARD})."
            )
            return

    # Risk-percent lot sizing
    current_lot = calculate_lot_size(symbol, risk_distance)
    print(f"   📦 Risk sizing: equity={ACCOUNT_EQUITY:.2f}, risk%={RISK_PER_TRADE_PERCENT*100:.2f}%, lot={current_lot}")

    # Validate limit price
    if order_type == "limit":
        if "XAU" in symbol:
            buffer = 0.50
        elif "JPY" in symbol:
            buffer = 0.05
        else:
            buffer = 0.0005

        if order_side == "BUY" and fmt_entry >= (current_price - buffer):
            print(
                f"❌ ABORTING LIMIT: BUY entry ({fmt_entry}) is too close to "
                f"current price ({current_price})."
            )
            return

        elif order_side == "SELL" and fmt_entry <= (current_price + buffer):
            print(
                f"❌ ABORTING LIMIT: SELL entry ({fmt_entry}) is too close to "
                f"current price ({current_price})."
            )
            return

    if order_side == "BUY":
        raw_tp = max(float(original_major_target), fmt_entry + (risk_distance * MIN_RR_RATIO))
    else:
        raw_tp = min(float(original_major_target), fmt_entry - (risk_distance * MIN_RR_RATIO))

    fmt_tp = fmt_price(symbol, raw_tp)

    print(
        f"🎯 Placing {order_side} {symbol} via {order_type.upper()} | "
        f"Entry={fmt_entry} | Lots={current_lot} | SL={fmt_sl} | TP={fmt_tp}"
    )

    try:
        if order_type == "limit":
            res = client.orders.place(
                account_id=ACCOUNT_ID,
                symbol=symbol,
                side=order_side,
                type="limit",
                volume=current_lot,
                price=fmt_entry,
                stop_loss=fmt_sl,
                take_profit=fmt_tp,
            )
            print(f"✅ LIMIT ORDER PLACED! Response: {res}")
        else:
            res = client.orders.place(
                account_id=ACCOUNT_ID,
                symbol=symbol,
                side=order_side,
                type="market",
                volume=current_lot,
                stop_loss=fmt_sl,
                take_profit=fmt_tp,
            )
            print(f"✅ MARKET ORDER PLACED! Response: {res}")

        TRADES_PLACED_THIS_RUN += 1

    except Exception as e:
        print(f"❌ Trade placement error for {symbol} ({order_type}): {repr(e)}")


# --- MAIN RUN ---
TRADES_PLACED_THIS_RUN = 0

print("1. Managing open trades (ATR Trailing + Ghost Cleanup)...")
manage_open_trades()

print("\n2. Cleaning up invalid pending orders...")
cleanup_invalid_orders()

print("\n3. Checking NairaProp Rules...")
if not check_prop_firm_rules():
    print("🛑 Stopping all trading for this cycle.")
else:
    if is_news_time():
        print("📰 Skipping new entries due to news.")
    else:
        print("✅ Scanning pairs...")
        for yf_sym, mt5_sym in PAIRS:
            check_pair(yf_sym, mt5_sym)
            time.sleep(5)

print("\nFinished. Going back to sleep.")
