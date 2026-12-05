import os
import time
import requests
import pandas as pd
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
SEND_TEST_ON_START = os.environ.get("SEND_TEST_ON_START", "false").strip().lower() == "true"

SYMBOLS = [
    s.strip().upper()
    for s in os.environ.get("SYMBOLS", "XAUUSD,BTCUSDT").split(",")
    if s.strip()
]
BINANCE_GOLD_PAIR = os.environ.get("BINANCE_GOLD_PAIR", "PAXGUSDT").strip().upper()
TWELVEDATA_API_KEY = os.environ.get("TWELVEDATA_API_KEY", "").strip()

TIMEFRAMES = [
    tf.strip()
    for tf in os.environ.get("TIMEFRAMES", "5m").split(",")
    if tf.strip()
]
MAX_RUNTIME_SECONDS = int(os.environ.get("MAX_RUNTIME_SECONDS", "900"))
POLL_INTERVAL_SECONDS = int(os.environ.get("POLL_INTERVAL_SECONDS", "30"))

SWING_LOOKBACK = int(os.environ.get("SWING_LOOKBACK", "3"))
MAX_WAIT_BARS = int(os.environ.get("MAX_WAIT_BARS", "25"))
ALLOW_WICK_RETEST = os.environ.get("ALLOW_WICK_RETEST", "false").strip().lower() == "true"
SIGNAL_COOLDOWN_SECONDS = int(os.environ.get("SIGNAL_COOLDOWN_SECONDS", "300"))


def build_http_session() -> requests.Session:
    session = requests.Session()
    retry = Retry(
        total=2,
        backoff_factor=0.4,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET", "POST"],
    )
    adapter = HTTPAdapter(pool_connections=10, pool_maxsize=10, max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update({"User-Agent": "SMC-Signal-Bot/1.0", "Connection": "keep-alive"})
    return session


HTTP = build_http_session()


def format_price(symbol: str, val: float) -> float:
    return round(val, 2) if "BTC" in symbol or "XAU" in symbol else round(val, 4)


def send_telegram_signal(message: str) -> bool:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID", flush=True)
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
    }
    try:
        resp = HTTP.post(url, json=payload, timeout=8)
        resp.raise_for_status()
        return True
    except Exception as e:
        print(f"Telegram send error: {e}", flush=True)
        return False


def fetch_klines(symbol: str, interval: str = "5m", limit: int = 100):
    sym = symbol.upper()

    if sym == "XAUUSD" and TWELVEDATA_API_KEY:
        td_interval_map = {
            "1m": "1min",
            "5m": "5min",
            "15m": "15min",
            "30m": "30min",
            "1h": "1h",
            "4h": "4h",
        }
        td_interval = td_interval_map.get(interval.lower(), "5min")
        url = "https://api.twelvedata.com/time_series"
        params = {
            "symbol": "XAU/USD",
            "interval": td_interval,
            "outputsize": limit,
            "apikey": TWELVEDATA_API_KEY,
        }
        resp = HTTP.get(url, params=params, timeout=10)
        resp.raise_for_status()
        data = resp.json()
        values = data.get("values", [])
        if not values:
            raise ValueError(f"TwelveData empty response: {data}")
        df = pd.DataFrame(reversed(values))
        for col in ["open", "high", "low", "close"]:
            df[col] = df[col].astype(float)
        return df[["open", "high", "low", "close"]].reset_index(drop=True), "TwelveData:XAU/USD"

    binance_symbol = BINANCE_GOLD_PAIR if sym == "XAUUSD" else sym
    endpoints = [
        ("api.binance.com", "https://api.binance.com/api/v3/klines"),
        ("data-api.binance.vision", "https://data-api.binance.vision/api/v3/klines"),
        ("api.binance.us", "https://api.binance.us/api/v3/klines"),
    ]
    last_err = None
    for host_label, base_url in endpoints:
        try:
            resp = HTTP.get(
                base_url,
                params={"symbol": binance_symbol, "interval": interval, "limit": limit},
                timeout=10,
            )
            resp.raise_for_status()
            rows = resp.json()
            if not isinstance(rows, list) or len(rows) < 20:
                raise ValueError(f"Unexpected klines payload from {base_url}")
            df = pd.DataFrame(
                rows,
                columns=[
                    "open_time", "open", "high", "low", "close", "volume",
                    "close_time", "quote_asset_volume", "num_trades",
                    "taker_buy_base", "taker_buy_quote", "ignore",
                ],
            )
            for col in ["open", "high", "low", "close"]:
                df[col] = df[col].astype(float)
            return df[["open", "high", "low", "close"]].reset_index(drop=True), f"{host_label}:{binance_symbol}"
        except Exception as e:
            last_err = e
    raise last_err


def find_swing_levels(df: pd.DataFrame, lookback: int = 3):
    swing_highs = []
    swing_lows = []

    for i in range(lookback, len(df) - lookback):
        high_val = float(df["high"].iloc[i])
        low_val = float(df["low"].iloc[i])

        if high_val == float(df["high"].iloc[i - lookback : i + lookback + 1].max()):
            swing_highs.append((i, high_val))
        if low_val == float(df["low"].iloc[i - lookback : i + lookback + 1].min()):
            swing_lows.append((i, low_val))

    return swing_highs, swing_lows


def find_fvg_zone(df: pd.DataFrame, idx: int, direction: str):
    if idx < 2 or idx >= len(df):
        return None
    c1_high = float(df["high"].iloc[idx - 2])
    c1_low = float(df["low"].iloc[idx - 2])
    c3_low = float(df["low"].iloc[idx])
    c3_high = float(df["high"].iloc[idx])

    if direction == "BUY" and c1_high < c3_low:
        return (c1_high, c3_low)
    if direction == "SELL" and c1_low > c3_high:
        return (c3_high, c1_low)
    return None


def find_order_block_zone(df: pd.DataFrame, break_idx: int, direction: str):
    start_scan = max(0, break_idx - 10)
    if direction == "BUY":
        for j in range(break_idx - 1, start_scan - 1, -1):
            if float(df["close"].iloc[j]) < float(df["open"].iloc[j]):
                return (float(df["low"].iloc[j]), float(df["high"].iloc[j]))
    else:
        for j in range(break_idx - 1, start_scan - 1, -1):
            if float(df["close"].iloc[j]) > float(df["open"].iloc[j]):
                return (float(df["low"].iloc[j]), float(df["high"].iloc[j]))
    return None


def build_retest_zone(df: pd.DataFrame, break_idx: int, direction: str, bos_level: float):
    ob = find_order_block_zone(df, break_idx, direction)
    fvg = find_fvg_zone(df, break_idx, direction) or find_fvg_zone(df, break_idx - 1, direction)

    if ob and fvg:
        return min(ob[0], fvg[0]), max(ob[1], fvg[1]), "OB + FVG"
    if ob:
        return ob[0], ob[1], "Order Block (OB)"
    if fvg:
        return fvg[0], fvg[1], "Fair Value Gap (FVG)"

    c_low = float(df["low"].iloc[break_idx])
    c_high = float(df["high"].iloc[break_idx])
    span = max(abs(c_high - c_low) * 0.35, abs(bos_level) * 0.0005, 1e-6)
    if direction == "BUY":
        return bos_level - span, bos_level + span * 0.4, "BOS Retest Zone"
    return bos_level - span * 0.4, bos_level + span, "BOS Retest Zone"


def create_pending_setup(df: pd.DataFrame):
    if len(df) < 18:
        return None

    df = df.copy().reset_index(drop=True)
    swing_highs, swing_lows = find_swing_levels(df, lookback=SWING_LOOKBACK)
    if not swing_highs or not swing_lows:
        return None

    last_idx = len(df) - 1
    prev_idx = len(df) - 2
    last_close = float(df["close"].iloc[last_idx])
    prev_close = float(df["close"].iloc[prev_idx])

    nearest_resistance = swing_highs[-1][1]
    nearest_support = swing_lows[-1][1]

    if prev_close <= nearest_resistance and last_close > nearest_resistance:
        zone_info = build_retest_zone(df, last_idx, "BUY", nearest_resistance)
        if zone_info:
            z_low, z_high, zone_type = zone_info
            return {
                "direction": "BUY",
                "bos_level": nearest_resistance,
                "zone_low": z_low,
                "zone_high": z_high,
                "zone_type": zone_type,
                "bars_waited": 0,
                "triggered": False,
            }

    if prev_close >= nearest_support and last_close < nearest_support:
        zone_info = build_retest_zone(df, last_idx, "SELL", nearest_support)
        if zone_info:
            z_low, z_high, zone_type = zone_info
            return {
                "direction": "SELL",
                "bos_level": nearest_support,
                "zone_low": z_low,
                "zone_high": z_high,
                "zone_type": zone_type,
                "bars_waited": 0,
                "triggered": False,
            }

    return None


def check_retest_and_signal(
    symbol: str,
    timeframe: str,
    df: pd.DataFrame,
    setup: dict,
    max_wait_bars: int = MAX_WAIT_BARS,
    notify_cancel: bool = False,
):
    if not setup or setup.get("triggered"):
        return None, setup

    setup["bars_waited"] += 1
    z_low = setup["zone_low"]
    z_high = setup["zone_high"]
    direction = setup["direction"]

    if setup["bars_waited"] > max_wait_bars:
        if notify_cancel:
            send_telegram_signal(
                f"⚪️ <b>SETUP EXPIRED (CANCELLED): {direction} {symbol}</b> ({timeframe})\n"
                f"━━━━━━━━━━━━━━━\n"
                f"🎯 <b>Zone ({setup['zone_type']}):</b> {format_price(symbol, z_low)} - {format_price(symbol, z_high)}\n"
                f"⏱ <b>Reason:</b> No retest within {max_wait_bars} candles."
            )
        return None, None

    last_candle = df.iloc[-1]
    low_val = float(last_candle["low"])
    high_val = float(last_candle["high"])
    close_val = float(last_candle["close"])

    if direction == "BUY":
        if close_val < z_low:
            if notify_cancel:
                send_telegram_signal(
                    f"⚠️ <b>SETUP INVALIDATED: BUY {symbol}</b> ({timeframe})\n"
                    f"━━━━━━━━━━━━━━━\n"
                    f"🧱 <b>BOS Level:</b> {format_price(symbol, setup['bos_level'])}\n"
                    f"🎯 <b>Zone ({setup['zone_type']}):</b> {format_price(symbol, z_low)} - {format_price(symbol, z_high)}\n"
                    f"📉 <b>Close Price:</b> {format_price(symbol, close_val)} (broke below {format_price(symbol, z_low)})\n"
                    f"🗑 <b>Status:</b> Cancelled automatically."
                )
            return None, None

        retest_ok = (low_val <= z_high and close_val >= z_low) if ALLOW_WICK_RETEST else (
            z_low <= close_val <= z_high
        )
        if retest_ok:
            entry = format_price(symbol, close_val)
            sl = format_price(symbol, min(z_low, low_val))
            risk = entry - sl
            if risk <= 0:
                sl = format_price(symbol, entry * 0.997 if "BTC" in symbol else entry - 1.5)
                risk = max(entry - sl, 0.01)
            tp1 = format_price(symbol, entry + (1.5 * risk))
            tp2 = format_price(symbol, entry + (3.0 * risk))
            setup["triggered"] = True
            msg = (
                f"🟡 <b>RETEST CONFIRMED: BUY {symbol}</b> ({timeframe})\n"
                f"━━━━━━━━━━━━━━━\n"
                f"🧱 <b>BOS Level:</b> {format_price(symbol, setup['bos_level'])}\n"
                f"🎯 <b>Retest Zone ({setup['zone_type']}):</b> {format_price(symbol, z_low)} - {format_price(symbol, z_high)}\n"
                f"📍 <b>Entry:</b> {entry}\n"
                f"🛑 <b>SL:</b> {sl}\n"
                f"🎯 <b>TP1 (1.5R):</b> {tp1}\n"
                f"🚀 <b>TP2 (3.0R):</b> {tp2}\n"
                f"⏳ <b>Waited:</b> {setup['bars_waited']} candles"
            )
            return msg, None

    elif direction == "SELL":
        if close_val > z_high:
            if notify_cancel:
                send_telegram_signal(
                    f"⚠️ <b>SETUP INVALIDATED: SELL {symbol}</b> ({timeframe})\n"
                    f"━━━━━━━━━━━━━━━\n"
                    f"🧱 <b>BOS Level:</b> {format_price(symbol, setup['bos_level'])}\n"
                    f"🎯 <b>Zone ({setup['zone_type']}):</b> {format_price(symbol, z_low)} - {format_price(symbol, z_high)}\n"
                    f"📈 <b>Close Price:</b> {format_price(symbol, close_val)} (broke above {format_price(symbol, z_high)})\n"
                    f"🗑 <b>Status:</b> Cancelled automatically."
                )
            return None, None

        retest_ok = (high_val >= z_low and close_val <= z_high) if ALLOW_WICK_RETEST else (
            z_low <= close_val <= z_high
        )
        if retest_ok:
            entry = format_price(symbol, close_val)
            sl = format_price(symbol, max(z_high, high_val))
            risk = sl - entry
            if risk <= 0:
                sl = format_price(symbol, entry * 1.003 if "BTC" in symbol else entry + 1.5)
                risk = max(sl - entry, 0.01)
            tp1 = format_price(symbol, entry - (1.5 * risk))
            tp2 = format_price(symbol, entry - (3.0 * risk))
            setup["triggered"] = True
            msg = (
                f"🔴 <b>RETEST CONFIRMED: SELL {symbol}</b> ({timeframe})\n"
                f"━━━━━━━━━━━━━━━\n"
                f"🧱 <b>BOS Level:</b> {format_price(symbol, setup['bos_level'])}\n"
                f"🎯 <b>Retest Zone ({setup['zone_type']}):</b> {format_price(symbol, z_low)} - {format_price(symbol, z_high)}\n"
                f"📍 <b>Entry:</b> {entry}\n"
                f"🛑 <b>SL:</b> {sl}\n"
                f"🎯 <b>TP1 (1.5R):</b> {tp1}\n"
                f"🚀 <b>TP2 (3.0R):</b> {tp2}\n"
                f"⏳ <b>Waited:</b> {setup['bars_waited']} candles"
            )
            return msg, None

    return None, setup


def main():
    start_ts = time.time()
    pending_setups = {(sym, tf): None for sym in SYMBOLS for tf in TIMEFRAMES}
    last_signal_ts = {}
    print(
        f"Starting SMC Signal Bot for {SYMBOLS} on {TIMEFRAMES} "
        f"(poll={POLL_INTERVAL_SECONDS}s, lookback={SWING_LOOKBACK}, cooldown={SIGNAL_COOLDOWN_SECONDS}s)...",
        flush=True,
    )

    if SEND_TEST_ON_START:
        test_msg = (
            f"🧪 <b>TEST SIGNAL: SMC BOT ONLINE</b>\n"
            f"━━━━━━━━━━━━━━━\n"
            f"📊 <b>Pairs:</b> {', '.join(SYMBOLS)}\n"
            f"⏱ <b>Timeframes:</b> {', '.join(TIMEFRAMES)}"
        )
        if send_telegram_signal(test_msg):
            print("[TEST] Startup test signal sent to Telegram!", flush=True)

    while (time.time() - start_ts) < MAX_RUNTIME_SECONDS:
        loop_start = time.time()
        for sym in SYMBOLS:
            for tf in TIMEFRAMES:
                try:
                    df, source_tag = fetch_klines(symbol=sym, interval=tf, limit=100)
                    key = (sym, tf)
                    setup = pending_setups.get(key)

                    if setup is None:
                        new_setup = create_pending_setup(df)
                        if new_setup:
                            pending_setups[key] = new_setup
                            print(
                                f"[{sym} {tf}] New pending setup: {new_setup['direction']} ({new_setup['zone_type']})",
                                flush=True,
                            )
                    else:
                        sig_msg, updated_setup = check_retest_and_signal(sym, tf, df, setup)
                        pending_setups[key] = updated_setup
                        if sig_msg:
                            cd_key = (sym, tf, setup["direction"])
                            now_ts = time.time()
                            prev_ts = last_signal_ts.get(cd_key, 0.0)
                            if (now_ts - prev_ts) >= SIGNAL_COOLDOWN_SECONDS:
                                if send_telegram_signal(sig_msg):
                                    last_signal_ts[cd_key] = now_ts
                                    print(f"[{sym} {tf}] Signal sent to Telegram!", flush=True)
                            else:
                                remain = int(SIGNAL_COOLDOWN_SECONDS - (now_ts - prev_ts))
                                print(f"[{sym} {tf}] Signal skipped by cooldown ({remain}s left).", flush=True)

                    last_close = format_price(sym, float(df["close"].iloc[-1]))
                    cur_setup = pending_setups.get(key)
                    status = (
                        f"Waiting for retest ({cur_setup['direction']} {cur_setup['zone_type']})"
                        if cur_setup
                        else "No breakout"
                    )
                    print(f"[{sym} {tf}] ({source_tag}) close={last_close} | status={status}", flush=True)
                except Exception as e:
                    print(f"[{sym} {tf}] Loop error: {e}", flush=True)

        elapsed = time.time() - loop_start
        sleep_for = max(5.0, POLL_INTERVAL_SECONDS - elapsed)
        if (time.time() - start_ts) + sleep_for >= MAX_RUNTIME_SECONDS:
            break
        time.sleep(sleep_for)

    print("Reached MAX_RUNTIME_SECONDS cleanly. Exiting for next scheduled run.", flush=True)


if __name__ == "__main__":
    main()
