import hashlib
import json
import os
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

TWELVEDATA_API_KEY = os.getenv("TWELVEDATA_API_KEY", "").strip()
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

RAW_SYMBOLS = [
    s.strip().upper()
    for s in os.getenv("SYMBOLS", "XAUUSD,BTCUSDT").split(",")
    if s.strip()
]
RAW_TIMEFRAMES = [
    tf.strip().lower()
    for tf in os.getenv("TIMEFRAMES", "5m,15m,30m").split(",")
    if tf.strip()
]

STATE_FILE = os.getenv("STATE_FILE", "smc_signal_state.json")
OUTPUT_SIZE = int(os.getenv("OUTPUT_SIZE", "120"))
LOOKBACK_SWING = int(os.getenv("LOOKBACK_SWING", "20"))
RR_TARGET = float(os.getenv("RR_TARGET", "2.0"))
API_PAUSE_SECONDS = float(os.getenv("API_PAUSE_SECONDS", "1.2"))

TF_MAP = {
    "5m": "5min",
    "5min": "5min",
    "15m": "15min",
    "15min": "15min",
    "30m": "30min",
    "30min": "30min",
}


def to_td_symbol(symbol: str) -> str:
    cleaned = symbol.replace("/", "").replace("-", "").upper()
    if cleaned == "XAUUSD":
        return "XAU/USD"
    if cleaned in ("BTCUSDT", "BTCUSD"):
        return "BTC/USD"
    if "/" in symbol:
        return symbol.upper()
    if cleaned.endswith("USDT"):
        return f"{cleaned[:-4]}/USD"
    if len(cleaned) == 6:
        return f"{cleaned[:3]}/{cleaned[3:]}"
    return symbol.upper()


def to_td_interval(tf: str) -> str:
    return TF_MAP.get(tf.lower(), tf.lower())


def format_price(symbol: str, value: float) -> str:
    u = symbol.upper()
    if "BTC" in u:
        return f"{value:,.2f}"
    return f"{value:.2f}"


def http_get_json(url: str, timeout: int = 20) -> Dict[str, Any]:
    req = Request(url, headers={"User-Agent": "QIIQII168-SMC-Bot/1.0"})
    with urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw)


def fetch_candles(td_symbol: str, interval: str, outputsize: int = 120) -> List[Dict[str, Any]]:
    params = urlencode(
        {
            "symbol": td_symbol,
            "interval": interval,
            "outputsize": str(outputsize),
            "apikey": TWELVEDATA_API_KEY,
            "order": "ASC",
        }
    )
    url = f"https://api.twelvedata.com/time_series?{params}"
    data = http_get_json(url)

    if data.get("status") == "error":
        raise RuntimeError(f"Twelve Data error ({td_symbol} {interval}): {data.get('message')}")

    values = data.get("values")
    if not isinstance(values, list) or len(values) < 25:
        raise RuntimeError(f"Insufficient candles for {td_symbol} {interval}")

    candles: List[Dict[str, Any]] = []
    for row in values:
        try:
            candles.append(
                {
                    "datetime": str(row["datetime"]),
                    "open": float(row["open"]),
                    "high": float(row["high"]),
                    "low": float(row["low"]),
                    "close": float(row["close"]),
                    "volume": float(row.get("volume", 0) or 0),
                }
            )
        except (KeyError, TypeError, ValueError):
            continue

    candles.sort(key=lambda c: c["datetime"])
    return candles


def send_telegram_message(text: str) -> bool:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("[WARN] Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID. Printing message instead:")
        print(text)
        return False

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = json.dumps(
        {
            "chat_id": TELEGRAM_CHAT_ID,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
    ).encode("utf-8")

    req = Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": "QIIQII168-SMC-Bot/1.0"},
        method="POST",
    )

    try:
        with urlopen(req, timeout=20) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            if not body.get("ok"):
                print(f"[ERROR] Telegram API returned ok=false: {body}")
                return False
            return True
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError) as exc:
        print(f"[ERROR] Failed to send Telegram message: {exc}")
        return False


def load_state(path: str) -> Dict[str, Any]:
    if not os.path.exists(path):
        return {"active_setups": {}, "sent_keys": {}}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            if not isinstance(data, dict):
                return {"active_setups": {}, "sent_keys": {}}
            data.setdefault("active_setups", {})
            data.setdefault("sent_keys", {})
            return data
    except (OSError, json.JSONDecodeError):
        return {"active_setups": {}, "sent_keys": {}}


def save_state(path: str, state: Dict[str, Any]) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)


def average_range(candles: List[Dict[str, Any]], lookback: int = 20) -> float:
    sample = candles[-lookback:] if len(candles) >= lookback else candles
    if not sample:
        return 0.0
    ranges = [max(0.0, c["high"] - c["low"]) for c in sample]
    return sum(ranges) / len(ranges)


def find_latest_fvgs(candles: List[Dict[str, Any]], max_age_bars: int = 35) -> List[Dict[str, Any]]:
    """
    Bullish FVG: candle[i-2].high < candle[i].low (gap between bar i-2 high and bar i low)
    Bearish FVG: candle[i-2].low > candle[i].high (gap between bar i high and bar i-2 low)
    """
    fvgs: List[Dict[str, Any]] = []
    n = len(candles)
    start_idx = max(2, n - max_age_bars)

    for i in range(start_idx, n):
        c0 = candles[i - 2]
        c1 = candles[i - 1]
        c2 = candles[i]

        # Bullish FVG
        if c0["high"] < c2["low"]:
            gap_size = c2["low"] - c0["high"]
            if gap_size > 0:
                fvgs.append(
                    {
                        "type": "FVG",
                        "direction": "BULLISH",
                        "bottom": c0["high"],
                        "top": c2["low"],
                        "midpoint": (c0["high"] + c2["low"]) / 2.0,
                        "formed_at": c1["datetime"],
                        "impulse_high": c2["high"],
                    }
                )

        # Bearish FVG
        if c0["low"] > c2["high"]:
            gap_size = c0["low"] - c2["high"]
            if gap_size > 0:
                fvgs.append(
                    {
                        "type": "FVG",
                        "direction": "BEARISH",
                        "bottom": c2["high"],
                        "top": c0["low"],
                        "midpoint": (c0["low"] + c2["high"]) / 2.0,
                        "formed_at": c1["datetime"],
                        "impulse_low": c2["low"],
                    }
                )

    return fvgs


def find_latest_order_blocks(
    candles: List[Dict[str, Any]], avg_rng: float, max_age_bars: int = 40
) -> List[Dict[str, Any]]:
    """
    Bullish OB: last bearish candle before a strong bullish displacement / break above recent swing high.
    Bearish OB: last bullish candle before a strong bearish displacement / break below recent swing low.
    """
    obs: List[Dict[str, Any]] = []
    n = len(candles)
    start_idx = max(6, n - max_age_bars)
    min_impulse = max(avg_rng * 1.35, 1e-9)

    for i in range(start_idx, n - 1):
        curr = candles[i]
        nxt = candles[i + 1]
        prior_high = max(c["high"] for c in candles[max(0, i - 10) : i])
        prior_low = min(c["low"] for c in candles[max(0, i - 10) : i])

        # Bullish Order Block (bearish candle followed by strong bullish push / BOS)
        if curr["close"] < curr["open"]:
            bull_push = nxt["high"] - curr["low"]
            bull_body = nxt["close"] - nxt["open"]
            if nxt["close"] > nxt["open"] and bull_push >= min_impulse and (
                nxt["close"] > prior_high or bull_body >= avg_rng * 1.1
            ):
                obs.append(
                    {
                        "type": "OB",
                        "direction": "BULLISH",
                        "bottom": curr["low"],
                        "top": curr["high"],
                        "midpoint": (curr["low"] + curr["high"]) / 2.0,
                        "formed_at": curr["datetime"],
                        "break_level": prior_high,
                    }
                )

        # Bearish Order Block (bullish candle followed by strong bearish push / BOS)
        if curr["close"] > curr["open"]:
            bear_push = curr["high"] - nxt["low"]
            bear_body = nxt["open"] - nxt["close"]
            if nxt["close"] < nxt["open"] and bear_push >= min_impulse and (
                nxt["close"] < prior_low or bear_body >= avg_rng * 1.1
            ):
                obs.append(
                    {
                        "type": "OB",
                        "direction": "BEARISH",
                        "bottom": curr["low"],
                        "top": curr["high"],
                        "midpoint": (curr["low"] + curr["high"]) / 2.0,
                        "formed_at": curr["datetime"],
                        "break_level": prior_low,
                    }
                )

    return obs


def detect_sr_breakout_and_retest(
    symbol: str, tf_label: str, candles: List[Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    """
    1. Detects Support/Resistance breakout over the prior window.
    2. Finds matching OB or FVG created/aligned with the breakout direction.
    3. Confirms current/latest candle retests the OB or FVG zone with rejection wick/close.
    """
    if len(candles) < LOOKBACK_SWING + 5:
        return None

    avg_rng = average_range(candles, lookback=20)
    if avg_rng <= 0:
        return None

    latest = candles[-1]
    prev = candles[-2]
    history_window = candles[-(LOOKBACK_SWING + 6) : -2]
    if len(history_window) < 5:
        return None

    resistance = max(c["high"] for c in history_window)
    support = min(c["low"] for c in history_window)

    # Check if a breakout happened recently within the last 8 candles
    recent_slice = candles[-8:]
    bull_breakout = any(c["close"] > resistance for c in recent_slice)
    bear_breakout = any(c["close"] < support for c in recent_slice)

    fvgs = find_latest_fvgs(candles, max_age_bars=30)
    obs = find_latest_order_blocks(candles, avg_rng=avg_rng, max_age_bars=35)

    # BULLISH (BUY) SETUP: S&R resistance breakout + Bullish OB/FVG retest
    if bull_breakout and latest["close"] > support:
        bull_zones = [z for z in (obs + fvgs) if z["direction"] == "BULLISH"]
        # Prefer zone closest to current price below/around latest low
        bull_zones.sort(key=lambda z: abs(latest["close"] - z["midpoint"]))

        for zone in bull_zones:
            touched_zone = (latest["low"] <= zone["top"]) and (latest["high"] >= zone["bottom"])
            rejected_up = latest["close"] >= zone["bottom"] and latest["close"] > latest["open"]
            if touched_zone and rejected_up:
                entry = latest["close"]
                buffer_amt = max(avg_rng * 0.25, (zone["top"] - zone["bottom"]) * 0.15)
                sl = min(zone["bottom"], latest["low"]) - buffer_amt
                risk = entry - sl
                if risk <= 0:
                    continue
                tp = entry + (risk * RR_TARGET)
                setup_id = f"{symbol}|{tf_label}|BUY|{zone['type']}|{zone['formed_at']}"
                return {
                    "setup_id": setup_id,
                    "symbol": symbol,
                    "timeframe": tf_label,
                    "side": "BUY",
                    "zone_type": zone["type"],
                    "zone_formed_at": zone["formed_at"],
                    "zone_low": zone["bottom"],
                    "zone_high": zone["top"],
                    "level_ref": resistance,
                    "entry": entry,
                    "sl": sl,
                    "tp": tp,
                    "rr": RR_TARGET,
                    "candle_time": latest["datetime"],
                }

    # BEARISH (SELL) SETUP: S&R support breakdown + Bearish OB/FVG retest
    if bear_breakout and latest["close"] < resistance:
        bear_zones = [z for z in (obs + fvgs) if z["direction"] == "BEARISH"]
        bear_zones.sort(key=lambda z: abs(latest["close"] - z["midpoint"]))

        for zone in bear_zones:
            touched_zone = (latest["high"] >= zone["bottom"]) and (latest["low"] <= zone["top"])
            rejected_down = latest["close"] <= zone["top"] and latest["close"] < latest["open"]
            if touched_zone and rejected_down:
                entry = latest["close"]
                buffer_amt = max(avg_rng * 0.25, (zone["top"] - zone["bottom"]) * 0.15)
                sl = max(zone["top"], latest["high"]) + buffer_amt
                risk = sl - entry
                if risk <= 0:
                    continue
                tp = entry - (risk * RR_TARGET)
                setup_id = f"{symbol}|{tf_label}|SELL|{zone['type']}|{zone['formed_at']}"
                return {
                    "setup_id": setup_id,
                    "symbol": symbol,
                    "timeframe": tf_label,
                    "side": "SELL",
                    "zone_type": zone["type"],
                    "zone_formed_at": zone["formed_at"],
                    "zone_low": zone["bottom"],
                    "zone_high": zone["top"],
                    "level_ref": support,
                    "entry": entry,
                    "sl": sl,
                    "tp": tp,
                    "rr": RR_TARGET,
                    "candle_time": latest["datetime"],
                }

    return None


def check_setup_invalidation(setup: Dict[str, Any], latest_price: float) -> Optional[str]:
    """
    Returns invalidation reason if price breaches SL or invalidates the OB/FVG structure.
    """
    side = setup["side"]
    sl = float(setup["sl"])
    zone_low = float(setup["zone_low"])
    zone_high = float(setup["zone_high"])

    if side == "BUY":
        if latest_price <= sl:
            return f"តម្លៃទម្លុះ Stop Loss ({format_price(setup['symbol'], sl)})"
        if latest_price < zone_low:
            return f"តម្លៃបិទទម្លុះ Bullish {setup['zone_type']} ({format_price(setup['symbol'], zone_low)})"
    elif side == "SELL":
        if latest_price >= sl:
            return f"តម្លៃទម្លុះ Stop Loss ({format_price(setup['symbol'], sl)})"
        if latest_price > zone_high:
            return f"តម្លៃបិទទម្លុះ Bearish {setup['zone_type']} ({format_price(setup['symbol'], zone_high)})"

    return None


def format_signal_message(setup: Dict[str, Any]) -> str:
    sym = setup["symbol"]
    side = setup["side"]
    emoji = "🟢" if side == "BUY" else "🔴"
    zone_label = "Order Block (OB)" if setup["zone_type"] == "OB" else "Fair Value Gap (FVG)"
    level_name = "Resistance Breakout" if side == "BUY" else "Support Breakdown"

    return (
        f"{emoji} <b>SMC SIGNAL — {sym} ({setup['timeframe']})</b>\n"
        f"• <b>Action:</b> {side}\n"
        f"• <b>Structure:</b> {level_name} + {zone_label} Retest\n"
        f"• <b>Zone:</b> {format_price(sym, setup['zone_low'])} - {format_price(sym, setup['zone_high'])}\n"
        f"• <b>Entry:</b> <code>{format_price(sym, setup['entry'])}</code>\n"
        f"• <b>Stop Loss (SL):</b> <code>{format_price(sym, setup['sl'])}</code>\n"
        f"• <b>Take Profit (TP):</b> <code>{format_price(sym, setup['tp'])}</code> (1:{setup['rr']:.1f})\n"
        f"• <b>Candle (UTC):</b> {setup['candle_time']}"
    )


def format_invalidation_message(setup: Dict[str, Any], reason: str, current_price: float) -> str:
    sym = setup["symbol"]
    return (
        f"⚠️ <b>SETUP INVALIDATED — {sym} ({setup['timeframe']})</b>\n"
        f"• <b>Cancelled Setup:</b> {setup['side']} ({setup['zone_type']})\n"
        f"• <b>Current Price:</b> <code>{format_price(sym, current_price)}</code>\n"
        f"• <b>Reason:</b> {reason}"
    )


def make_dedup_key(setup_id: str, candle_time: str) -> str:
    raw = f"{setup_id}|{candle_time}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def run_bot() -> None:
    if not TWELVEDATA_API_KEY:
        raise RuntimeError("Missing TWELVEDATA_API_KEY environment variable.")

    state = load_state(STATE_FILE)
    active_setups: Dict[str, Dict[str, Any]] = state.get("active_setups", {})
    sent_keys: Dict[str, float] = state.get("sent_keys", {})

    # Prune old sent keys older than 7 days
    now_ts = time.time()
    sent_keys = {k: ts for k, ts in sent_keys.items() if (now_ts - ts) < 7 * 86400}

    timeframes = RAW_TIMEFRAMES or ["5m", "15m", "30m"]
    symbols = RAW_SYMBOLS or ["XAUUSD", "BTCUSDT"]

    for symbol in symbols:
        td_symbol = to_td_symbol(symbol)
        for tf_raw in timeframes:
            tf_label = tf_raw
            td_interval = to_td_interval(tf_raw)

            try:
                candles = fetch_candles(td_symbol, td_interval, outputsize=OUTPUT_SIZE)
            except Exception as exc:
                print(f"[ERROR] {symbol} ({tf_label}): {exc}")
                time.sleep(API_PAUSE_SECONDS)
                continue

            latest_close = candles[-1]["close"]

            # 1. Check active setups for invalidation
            to_remove: List[str] = []
            for setup_id, setup_data in active_setups.items():
                if setup_data.get("symbol") == symbol and setup_data.get("timeframe") == tf_label:
                    reason = check_setup_invalidation(setup_data, latest_close)
                    if reason:
                        msg = format_invalidation_message(setup_data, reason, latest_close)
                        send_telegram_message(msg)
                        to_remove.append(setup_id)

            for setup_id in to_remove:
                active_setups.pop(setup_id, None)

            # 2. Detect new S&R breakout + OB/FVG retest signal
            signal = detect_sr_breakout_and_retest(symbol, tf_label, candles)
            if signal:
                dedup_key = make_dedup_key(signal["setup_id"], signal["candle_time"])
                if dedup_key not in sent_keys:
                    msg = format_signal_message(signal)
                    if send_telegram_message(msg):
                        sent_keys[dedup_key] = now_ts
                    active_setups[signal["setup_id"]] = signal
                else:
                    print(f"[SKIP] Duplicate signal for {signal['setup_id']} @ {signal['candle_time']}")

            time.sleep(API_PAUSE_SECONDS)

    state["active_setups"] = active_setups
    state["sent_keys"] = sent_keys
    state["last_run_utc"] = datetime.now(timezone.utc).isoformat()
    save_state(STATE_FILE, state)
    print(f"[DONE] Checked {len(symbols)} symbols across {len(timeframes)} timeframes.")


if __name__ == "__main__":
    run_bot()
