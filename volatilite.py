# ==============================================================================
# YAPAY ZEKA PIYASA TARAYICISI - TEK MOTORLU TELEGRAM BOTU (RENDER 7/24)
# Gemini analizi -> hata verirse RSI/EMA teknik yedek motor -> Telegram kanalina sinyal
# Harici paket gerekmez (sadece Python standart kutuphanesi).
# ==============================================================================
import asyncio
import json
import os
import re
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib
from collections import deque
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Set, Tuple

# ==============================================================================
# AYARLAR (Render -> Environment)
# ==============================================================================
def _env(*keys: str, default: str = "") -> str:
    for k in keys:
        v = os.getenv(k, "").strip().strip('"').strip("'").strip()
        if v:
            return v
    return default


BOT_TOKEN = re.sub(r"^bot(?=\d+:)", "", _env("BOT_TOKEN", "TELEGRAM_BOT_TOKEN"), flags=re.IGNORECASE)
# Kanal ID'si (-100...) veya @kanaladi. Birden fazla ise virgulle ayirin.
CHAT_IDS: List[str] = [c.strip() for c in re.split(r"[\s,;]+", _env("CHAT_ID", "TELEGRAM_CHAT_ID")) if c.strip()]
GEMINI_API_KEY = _env("GEMINI_API_KEY")
GEMINI_MODELS = tuple(m.strip() for m in _env("GEMINI_MODELS", default="gemini-3.1-flash-lite,gemini-4-hydrogen").split(",") if m.strip())
PORT = int(os.getenv("PORT", "10000"))

AI_DIRECTION = _env("AI_DIRECTION", default="BOTH").upper()          # LONG | SHORT | BOTH
AI_INTERVAL_MIN = max(1, int(_env("AI_INTERVAL_MIN", default="15")))  # tarama araligi (dk)
AI_MIN_CONF = max(40, min(99, int(_env("AI_MIN_CONF", default="72")))) # minimum guven %
AI_MIN_VOL = float(_env("AI_MIN_VOL", default="250000"))              # min 24s hacim (USDT)
AI_SEND_EMPTY = _env("AI_SEND_EMPTY", default="0") in ("1", "true", "yes", "on")  # otomatik taramada "firsat yok" mesaji
AI_COOLDOWN_SEC = 900.0

TR_TZ = timezone(timedelta(hours=3))
BINANCE_MIRRORS = [
    "https://data-api.binance.vision",
    "https://api.binance.com",
    "https://api1.binance.com",
    "https://api2.binance.com",
    "https://api3.binance.com",
]

# ==============================================================================
# DURUM
# ==============================================================================
TICKER_MAP: Dict[str, Dict[str, Any]] = {}
PRICE_HIST: Dict[str, deque] = {}
FUTURES_SYMBOLS: Set[str] = set()
AI_COOLDOWN: Dict[str, float] = {}
GEMINI_BLOCKED_UNTIL: Dict[str, float] = {}
SIGNAL_COUNT = 0
TG_SENT = 0
TG_OK = False
TG_USERNAME = ""
LAST_ERR = ""
FEED_SOURCE = "-"
BINANCE_BAN_UNTIL = 0.0
MIRROR_IDX = 0
SCAN_LOCK = asyncio.Lock() if False else None  # main() icinde olusturulur


def _log(msg: str) -> None:
    print(f"[{datetime.now(TR_TZ).strftime('%H:%M:%S')} TR] {msg}", flush=True)


def esc(s: Any) -> str:
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def fmt_price(p: float) -> str:
    if p <= 0:
        return "0"
    if p >= 1000:
        return f"{p:,.2f}"
    if p >= 10:
        return f"{p:.3f}".rstrip("0").rstrip(".")
    if p >= 1:
        return f"{p:.4f}".rstrip("0").rstrip(".")
    if p >= 0.01:
        return f"{p:.5f}".rstrip("0").rstrip(".")
    if p >= 0.0001:
        return f"{p:.6f}".rstrip("0").rstrip(".")
    return f"{p:.8f}".rstrip("0").rstrip(".")


# ==============================================================================
# HTTP
# ==============================================================================
def _http_sync(method: str, url: str, headers: Optional[Dict[str, str]] = None,
               body: Optional[bytes] = None, timeout: float = 12.0) -> Tuple[int, bytes]:
    h = {"User-Agent": "AiMarketBot/1.0"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=body, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return int(r.status), r.read()
    except urllib.error.HTTPError as e:
        try:
            return int(e.code), e.read()
        except Exception:
            return int(e.code), b""


async def http_request(method: str, url: str, headers=None, body=None, timeout: float = 12.0) -> Tuple[int, bytes]:
    return await asyncio.to_thread(_http_sync, method, url, headers, body, timeout)


def _loads(raw: bytes) -> Any:
    try:
        return json.loads(raw.decode("utf-8", errors="replace"))
    except Exception:
        return {}


async def get_json(url: str, timeout: float = 10.0) -> Tuple[int, Any]:
    st, raw = await http_request("GET", url, timeout=timeout)
    return st, _loads(raw)


async def post_json(url: str, payload: Dict[str, Any], timeout: float = 15.0) -> Tuple[int, Any]:
    st, raw = await http_request("POST", url, {"Content-Type": "application/json"},
                                 json.dumps(payload).encode("utf-8"), timeout)
    return st, _loads(raw)


async def binance_json(path: str, timeout: float = 9.0) -> Any:
    global MIRROR_IDX, BINANCE_BAN_UNTIL
    if time.time() < BINANCE_BAN_UNTIL:
        raise RuntimeError("Binance cooldown")
    last: Any = None
    n = len(BINANCE_MIRRORS)
    for off in range(n):
        idx = (MIRROR_IDX + off) % n
        try:
            st, data = await get_json(f"{BINANCE_MIRRORS[idx]}{path}", timeout)
            if st == 200 and isinstance(data, (list, dict)) and not (isinstance(data, dict) and "code" in data):
                MIRROR_IDX = idx
                return data
            last = f"HTTP {st}"
            if st == 418:
                BINANCE_BAN_UNTIL = time.time() + 180
                break
            if st == 429:
                BINANCE_BAN_UNTIL = time.time() + 45
                break
        except Exception as e:
            last = e
    raise RuntimeError(f"Binance erisilemedi: {last}")


# ==============================================================================
# MUM VERISI (Binance -> MEXC -> Bybit -> Gate)
# ==============================================================================
async def fetch_klines(symbol: str, interval: str, limit: int = 60) -> List[Dict[str, float]]:
    if time.time() >= BINANCE_BAN_UNTIL:
        try:
            raw = await binance_json(f"/api/v3/klines?symbol={symbol}&interval={interval}&limit={limit}")
            if isinstance(raw, list) and raw:
                return [{"openTime": int(k[0]) // 1000, "open": float(k[1]), "high": float(k[2]),
                         "low": float(k[3]), "close": float(k[4]), "volume": float(k[5])} for k in raw]
        except Exception:
            pass
    try:
        iv = "60m" if interval == "1h" else interval
        st, raw = await get_json(f"https://api.mexc.com/api/v3/klines?symbol={symbol}&interval={iv}&limit={limit}", 8.0)
        if st == 200 and isinstance(raw, list) and raw:
            return [{"openTime": int(k[0]) // 1000, "open": float(k[1]), "high": float(k[2]),
                     "low": float(k[3]), "close": float(k[4]), "volume": float(k[5])} for k in raw]
    except Exception:
        pass
    try:
        bmap = {"1m": "1", "15m": "15", "1h": "60", "4h": "240", "1d": "D"}
        st, res = await get_json(
            f"https://api.bybit.com/v5/market/kline?category=spot&symbol={symbol}&interval={bmap.get(interval, interval)}&limit={limit}", 8.0)
        lst = (res.get("result") or {}).get("list") if isinstance(res, dict) else None
        if st == 200 and isinstance(lst, list) and lst:
            return [{"openTime": int(k[0]) // 1000, "open": float(k[1]), "high": float(k[2]),
                     "low": float(k[3]), "close": float(k[4]), "volume": float(k[5])} for k in reversed(lst)]
    except Exception:
        pass
    try:
        if symbol.endswith("USDT"):
            pair = f"{symbol[:-4]}_USDT"
            st, raw = await get_json(
                f"https://api.gateio.ws/api/v4/spot/candlesticks?currency_pair={pair}&interval={interval}&limit={limit}", 8.0)
            if st == 200 and isinstance(raw, list) and raw:
                return [{"openTime": int(float(k[0])), "open": float(k[5]), "high": float(k[3]),
                         "low": float(k[4]), "close": float(k[2]), "volume": float(k[6]) if len(k) > 6 else float(k[1])}
                        for k in raw]
    except Exception:
        pass
    return []


# ==============================================================================
# GOSTERGELER
# ==============================================================================
def compute_ema(closes: List[float], period: int) -> List[float]:
    if not closes:
        return []
    k = 2.0 / (period + 1)
    out = [float(closes[0])]
    for i in range(1, len(closes)):
        out.append(closes[i] * k + out[i - 1] * (1.0 - k))
    return out


def compute_rsi(closes: List[float], period: int = 14) -> List[float]:
    n = len(closes)
    out = [50.0] * n
    if n < period + 2:
        return out
    g = l = 0.0
    for i in range(1, period + 1):
        d = closes[i] - closes[i - 1]
        if d > 0:
            g += d
        else:
            l += -d
    ag, al = g / period, l / period
    for i in range(period, n):
        if i > period:
            d = closes[i] - closes[i - 1]
            ag = (ag * (period - 1) + max(d, 0.0)) / period
            al = (al * (period - 1) + max(-d, 0.0)) / period
        out[i] = (100.0 if ag > 0 else 50.0) if al == 0 else 100.0 - 100.0 / (1.0 + ag / al)
    return out


# ==============================================================================
# SAF PYTHON PNG (MUM GRAFIGI)
# ==============================================================================
FONT = {
    "0": [0x3E, 0x51, 0x49, 0x45, 0x3E], "1": [0x00, 0x42, 0x7F, 0x40, 0x00], "2": [0x42, 0x61, 0x51, 0x49, 0x46],
    "3": [0x21, 0x41, 0x45, 0x4B, 0x31], "4": [0x18, 0x14, 0x12, 0x7F, 0x10], "5": [0x27, 0x45, 0x45, 0x45, 0x39],
    "6": [0x3C, 0x4A, 0x49, 0x49, 0x30], "7": [0x01, 0x71, 0x09, 0x05, 0x03], "8": [0x36, 0x49, 0x49, 0x49, 0x36],
    "9": [0x06, 0x49, 0x49, 0x29, 0x1E], "A": [0x7E, 0x11, 0x11, 0x11, 0x7E], "B": [0x7F, 0x49, 0x49, 0x49, 0x36],
    "C": [0x3E, 0x41, 0x41, 0x41, 0x22], "D": [0x7F, 0x41, 0x41, 0x22, 0x1C], "E": [0x7F, 0x49, 0x49, 0x49, 0x41],
    "F": [0x7F, 0x09, 0x09, 0x09, 0x01], "G": [0x3E, 0x41, 0x49, 0x49, 0x7A], "H": [0x7F, 0x08, 0x08, 0x08, 0x7F],
    "I": [0x00, 0x41, 0x7F, 0x41, 0x00], "J": [0x20, 0x40, 0x41, 0x3F, 0x01], "K": [0x7F, 0x08, 0x14, 0x22, 0x41],
    "L": [0x7F, 0x40, 0x40, 0x40, 0x40], "M": [0x7F, 0x02, 0x0C, 0x02, 0x7F], "N": [0x7F, 0x04, 0x08, 0x10, 0x7F],
    "O": [0x3E, 0x41, 0x41, 0x41, 0x3E], "P": [0x7F, 0x09, 0x09, 0x09, 0x06], "Q": [0x3E, 0x41, 0x51, 0x21, 0x5E],
    "R": [0x7F, 0x09, 0x19, 0x29, 0x46], "S": [0x46, 0x49, 0x49, 0x49, 0x31], "T": [0x01, 0x01, 0x7F, 0x01, 0x01],
    "U": [0x3F, 0x40, 0x40, 0x40, 0x3F], "V": [0x1F, 0x20, 0x40, 0x20, 0x1F], "W": [0x3F, 0x40, 0x38, 0x40, 0x3F],
    "X": [0x63, 0x14, 0x08, 0x14, 0x63], "Y": [0x07, 0x08, 0x70, 0x08, 0x07], "Z": [0x61, 0x51, 0x49, 0x45, 0x43],
    ".": [0x00, 0x60, 0x60, 0x00, 0x00], ",": [0x00, 0x50, 0x30, 0x00, 0x00], ":": [0x00, 0x36, 0x36, 0x00, 0x00],
    "-": [0x08, 0x08, 0x08, 0x08, 0x08], "+": [0x08, 0x08, 0x3E, 0x08, 0x08], "/": [0x20, 0x10, 0x08, 0x04, 0x02],
    "%": [0x23, 0x13, 0x08, 0x64, 0x62], "$": [0x24, 0x2A, 0x7F, 0x2A, 0x12], "|": [0x00, 0x00, 0x7F, 0x00, 0x00],
    "(": [0x00, 0x1C, 0x22, 0x41, 0x00], ")": [0x00, 0x41, 0x22, 0x1C, 0x00], " ": [0x00, 0x00, 0x00, 0x00, 0x00],
}


def _encode_png(w: int, h: int, buf: bytearray) -> bytes:
    stride = w * 3
    raw = bytearray((stride + 1) * h)
    for y in range(h):
        raw[y * (stride + 1) + 1: y * (stride + 1) + 1 + stride] = buf[y * stride:(y + 1) * stride]

    def chunk(tag: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw), 6)) + chunk(b"IEND", b""))


def render_candle_png(title: str, bars: List[Dict[str, float]], live_price: float, is_short: bool = False) -> bytes:
    sl = bars[-50:]
    if len(sl) < 5:
        return b""
    w, h = 860, 440
    buf = bytearray(bytes((11, 16, 27)) * (w * h))

    def px(x: int, y: int, c: Tuple[int, int, int]) -> None:
        if 0 <= x < w and 0 <= y < h:
            i = (y * w + x) * 3
            buf[i], buf[i + 1], buf[i + 2] = c

    def rect(x0: int, y0: int, x1: int, y1: int, c: Tuple[int, int, int]) -> None:
        for yy in range(max(0, min(y0, y1)), min(h - 1, max(y0, y1)) + 1):
            for xx in range(max(0, min(x0, x1)), min(w - 1, max(x0, x1)) + 1):
                px(xx, yy, c)

    def line(x0: int, y0: int, x1: int, y1: int, c: Tuple[int, int, int], dashed: bool = False) -> None:
        dx, dy = abs(x1 - x0), -abs(y1 - y0)
        sx, sy = (1 if x0 < x1 else -1), (1 if y0 < y1 else -1)
        err, step, cx, cy = dx + dy, 0, x0, y0
        while True:
            if not dashed or (step % 8) < 5:
                px(cx, cy, c)
            if cx == x1 and cy == y1:
                break
            e2 = 2 * err
            if e2 >= dy:
                err += dy
                cx += sx
            if e2 <= dx:
                err += dx
                cy += sy
            step += 1

    def text(x: int, y: int, s: str, c: Tuple[int, int, int], scale: int = 1) -> None:
        cx = x
        for ch in s.upper():
            g = FONT.get(ch, FONT[" "])
            for gx in range(5):
                for gy in range(7):
                    if g[gx] & (1 << gy):
                        rect(cx + gx * scale, y + gy * scale, cx + (gx + 1) * scale - 1, y + (gy + 1) * scale - 1, c)
            cx += 6 * scale

    pad_l, pad_r, pad_t, pad_b, vol_h, gap = 18, 118, 44, 22, 58, 12
    plot_w = w - pad_l - pad_r
    price_h = h - pad_t - pad_b - vol_h - gap
    prices = [b["high"] for b in sl] + [b["low"] for b in sl] + ([live_price] if live_price > 0 else [])
    lo_p, hi_p = min(prices) * 0.993, max(prices) * 1.007
    rng = max(hi_p - lo_p, lo_p * 0.004)
    max_vol = max((b["volume"] for b in sl), default=1.0) or 1.0

    def y_of(p: float) -> int:
        return round(pad_t + ((hi_p - p) / rng) * price_h)

    text(pad_l, 14, title[:62], (248, 250, 252), 2)
    for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
        gy = round(pad_t + price_h * frac)
        line(pad_l, gy, pad_l + plot_w, gy, (30, 41, 59), True)
        text(pad_l + plot_w + 8, gy - 3, fmt_price(hi_p - rng * frac), (148, 163, 184))
    step = plot_w / len(sl)
    bw = max(3, int(step * 0.62))
    vol_top = pad_t + price_h + gap
    for i, b in enumerate(sl):
        cx = round(pad_l + (i + 0.5) * step)
        col = (16, 185, 129) if b["close"] >= b["open"] else (244, 63, 94)
        yo, yc, yh, yl = y_of(b["open"]), y_of(b["close"]), y_of(b["high"]), y_of(b["low"])
        line(cx, yh, cx, yl, col)
        rect(cx - bw // 2, min(yo, yc), cx + bw // 2, max(min(yo, yc) + 1, max(yo, yc)), col)
        vh = max(1, round((b["volume"] / max_vol) * vol_h))
        rect(cx - bw // 2, vol_top + vol_h - vh, cx + bw // 2, vol_top + vol_h, (col[0] // 2, col[1] // 2, col[2] // 2))
    if live_price > 0:
        ly = y_of(live_price)
        line(pad_l, ly, pad_l + plot_w, ly, (56, 189, 248), True)
        rect(pad_l + plot_w + 4, ly - 7, w - 4, ly + 7, (2, 132, 199))
        text(pad_l + plot_w + 8, ly - 3, fmt_price(live_price), (248, 250, 252))
    return _encode_png(w, h, buf)


# ==============================================================================
# TELEGRAM
# ==============================================================================
def _strip_tags(s: str) -> str:
    return re.sub(r"<[^>]+>", "", s)


async def tg_text(html: str, cid: Optional[str] = None) -> bool:
    global LAST_ERR, TG_SENT, TG_OK
    if not BOT_TOKEN:
        LAST_ERR = "BOT_TOKEN tanimli degil"
        return False
    targets = [cid] if cid else CHAT_IDS
    if not targets:
        LAST_ERR = "CHAT_ID tanimli degil"
        return False
    ok_any = False
    for c in targets:
        try:
            payload = {"chat_id": c, "text": html[:4000], "parse_mode": "HTML", "disable_web_page_preview": True}
            url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
            st, js = await post_json(url, payload)
            if st == 429 and isinstance(js, dict):
                await asyncio.sleep(min(10.0, float((js.get("parameters") or {}).get("retry_after") or 2)) + 0.3)
                st, js = await post_json(url, payload)
            desc = str(js.get("description") or "") if isinstance(js, dict) else ""
            if (st >= 400) and "parse entities" in desc.lower():
                st, js = await post_json(url, {"chat_id": c, "text": _strip_tags(html)[:4000], "disable_web_page_preview": True})
                desc = str(js.get("description") or "") if isinstance(js, dict) else ""
            if st < 400 and isinstance(js, dict) and js.get("ok"):
                ok_any, TG_OK, LAST_ERR = True, True, ""
                TG_SENT += 1
            else:
                LAST_ERR = f"sendMessage HTTP {st}: {desc}"
                _log(f"[TG HATA -> {c}] {LAST_ERR}")
        except Exception as e:
            LAST_ERR = f"sendMessage istisna: {e}"
            _log(f"[TG HATA -> {c}] {LAST_ERR}")
    return ok_any


def _multipart(cid: str, caption: str, png: bytes) -> Tuple[bytes, str]:
    b = f"----AiBoundary{uuid.uuid4().hex}"
    parts: List[bytes] = []
    for k, v in (("chat_id", cid), ("caption", caption), ("parse_mode", "HTML")):
        parts.append(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode("utf-8"))
    parts.append((f'--{b}\r\nContent-Disposition: form-data; name="photo"; filename="chart.png"\r\n'
                  f"Content-Type: image/png\r\n\r\n").encode("utf-8") + png + f"\r\n--{b}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={b}"


async def tg_photo(png: bytes, caption: str, cid: Optional[str] = None) -> bool:
    global LAST_ERR, TG_SENT, TG_OK
    if not png:
        return await tg_text(caption, cid)
    if not BOT_TOKEN:
        return False
    targets = [cid] if cid else CHAT_IDS
    cap = caption[:995] + "..." if len(caption) > 1000 else caption
    ok_any = False
    for c in targets:
        try:
            body, ctype = _multipart(c, cap, png)
            st, raw = await http_request("POST", f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto",
                                         {"Content-Type": ctype}, body, 20.0)
            js = _loads(raw)
            if st < 400 and isinstance(js, dict) and js.get("ok"):
                ok_any, TG_OK, LAST_ERR = True, True, ""
                TG_SENT += 1
            else:
                LAST_ERR = f"sendPhoto HTTP {st}: {js.get('description') if isinstance(js, dict) else ''}"
                _log(f"[TG FOTO YEDEK -> {c}] {LAST_ERR}")
                if await tg_text(caption, c):
                    ok_any = True
        except Exception as e:
            LAST_ERR = f"sendPhoto istisna: {e}"
            if await tg_text(caption, c):
                ok_any = True
    return ok_any


# ==============================================================================
# PIYASA VERISI (REST; Binance -> MEXC -> Bybit -> Gate)
# ==============================================================================
BAD_SUFFIX = ("UPUSDT", "DOWNUSDT", "BULLUSDT", "BEARUSDT")
STABLES = {"USDC", "FDUSD", "TUSD", "USDP", "DAI", "EUR", "EURI", "AEUR", "USD1", "USDE", "XUSD"}


def ingest(item: Dict[str, Any], now_s: float) -> None:
    sym = str(item.get("symbol") or "")
    if not sym.endswith("USDT") or sym.endswith(BAD_SUFFIX) or sym[:-4] in STABLES:
        return
    price = float(item.get("lastPrice") or 0)
    if price <= 0:
        return
    t = {
        "symbol": sym, "base": sym[:-4], "price": price,
        "change24h": float(item.get("priceChangePercent") or 0),
        "volume24h": float(item.get("quoteVolume") or 0),
        "high24h": float(item.get("highPrice") or price),
        "low24h": float(item.get("lowPrice") or price),
        "window7mPct": 0.0,
    }
    dq = PRICE_HIST.setdefault(sym, deque(maxlen=400))
    dq.append((now_s, price))
    while dq and dq[0][0] < now_s - 420.0:
        dq.popleft()
    if len(dq) >= 2 and dq[0][1] > 0:
        t["window7mPct"] = (price - dq[0][1]) / dq[0][1] * 100.0   # son 7 dk degisim (+/-)
    TICKER_MAP[sym] = t


async def fetch_fallback_tickers() -> Tuple[str, List[Dict[str, Any]]]:
    try:
        st, raw = await get_json("https://api.mexc.com/api/v3/ticker/24hr", 9.0)
        if st == 200 and isinstance(raw, list) and len(raw) > 50:
            return "MEXC", [x for x in raw if isinstance(x, dict)]
    except Exception:
        pass
    try:
        st, res = await get_json("https://api.bybit.com/v5/market/tickers?category=spot", 9.0)
        lst = (res.get("result") or {}).get("list") if isinstance(res, dict) else None
        if st == 200 and isinstance(lst, list) and len(lst) > 50:
            return "Bybit", [{
                "symbol": x.get("symbol"), "lastPrice": x.get("lastPrice"),
                "priceChangePercent": float(x.get("price24hPcnt") or 0) * 100.0,
                "quoteVolume": x.get("turnover24h"), "highPrice": x.get("highPrice24h"), "lowPrice": x.get("lowPrice24h"),
            } for x in lst]
    except Exception:
        pass
    try:
        st, raw = await get_json("https://api.gateio.ws/api/v4/spot/tickers", 9.0)
        if st == 200 and isinstance(raw, list) and len(raw) > 50:
            return "Gate", [{
                "symbol": str(x.get("currency_pair") or "").replace("_USDT", "USDT"), "lastPrice": x.get("last"),
                "priceChangePercent": x.get("change_percentage"), "quoteVolume": x.get("quote_volume"),
                "highPrice": x.get("high_24h"), "lowPrice": x.get("low_24h"),
            } for x in raw if str(x.get("currency_pair") or "").endswith("_USDT")]
    except Exception:
        pass
    return "", []


async def market_loop() -> None:
    global FEED_SOURCE
    last_err = 0.0
    while True:
        try:
            raw: Any = None
            src = ""
            if time.time() >= BINANCE_BAN_UNTIL:
                try:
                    raw = await binance_json("/api/v3/ticker/24hr", 10.0)
                    src = "Binance"
                except Exception:
                    raw = None
            if not isinstance(raw, list) or not raw:
                src, raw = await fetch_fallback_tickers()
            if isinstance(raw, list) and raw:
                FEED_SOURCE = src
                now_s = time.time()
                for it in raw:
                    try:
                        if isinstance(it, dict):
                            ingest(it, now_s)
                    except Exception:
                        continue
            elif time.time() - last_err > 90:
                last_err = time.time()
                _log("[Piyasa] Tum kaynaklar gecici erisilemedi, tekrar denenecek.")
        except Exception as e:
            _log(f"[Piyasa Hatasi] {e}")
        await asyncio.sleep(20.0)


async def futures_symbols_loop() -> None:
    global FUTURES_SYMBOLS
    while True:
        try:
            for base in ("https://fapi.binance.com", "https://fapi1.binance.com", "https://fapi2.binance.com"):
                st, fp = await get_json(f"{base}/fapi/v1/exchangeInfo", 10.0)
                if st == 200 and isinstance(fp, dict) and fp.get("symbols"):
                    FUTURES_SYMBOLS = {s["symbol"] for s in fp["symbols"]
                                       if s.get("status") == "TRADING" and s.get("quoteAsset") == "USDT"
                                       and s.get("contractType") == "PERPETUAL"}
                    break
        except Exception:
            pass
        await asyncio.sleep(900)


# ==============================================================================
# YAPAY ZEKA MOTORU
# ==============================================================================
def normalize_symbol(raw_sym: Any) -> str:
    c = re.sub(r"[^A-Z0-9]", "", str(raw_sym or "").upper())
    if not c:
        return ""
    if c in TICKER_MAP:
        return c
    if not c.endswith("USDT") and f"{c}USDT" in TICKER_MAP:
        return f"{c}USDT"
    return c


async def quant_fallback(dir_mode: str) -> Tuple[str, List[Dict[str, Any]]]:
    """Gemini yoksa/hata verirse: 15dk RSI + EMA9/21 + ivme tabanli teknik puanlama."""
    usdt = [t for t in TICKER_MAP.values() if t["volume24h"] >= AI_MIN_VOL and t["price"] > 0]
    liq = sorted(usdt, key=lambda x: x["volume24h"], reverse=True)[:35]
    bull = sum(1 for t in liq if t["change24h"] > 1.0 and t["window7mPct"] >= 0)
    bear = sum(1 for t in liq if t["change24h"] < -1.0 and t["window7mPct"] <= 0)
    need = max(12, int(len(liq) * 0.55))
    regime = "Yükseliş Eğilimli" if bull >= need else ("Satış Baskılı" if bear >= need else "Dengeli & Seçici")

    def fut(t: Dict[str, Any]) -> float:
        return 2.0 if t["symbol"] in FUTURES_SYMBOLS else 0.0

    long_pool = sorted(usdt, key=lambda x: x["window7mPct"] * 2.5 + x["change24h"] * 0.35 + fut(x), reverse=True)[:5]
    short_pool = sorted(usdt, key=lambda x: -x["window7mPct"] * 2.5 - x["change24h"] * 0.35 + fut(x), reverse=True)[:5]
    pool = long_pool if dir_mode == "LONG" else (short_pool if dir_mode == "SHORT" else long_pool + short_pool)
    seen: Set[str] = set()
    cands: List[Dict[str, Any]] = []
    for it in pool:
        if it["symbol"] not in seen:
            seen.add(it["symbol"])
            cands.append(it)

    evaluated: List[Dict[str, Any]] = []
    for tk in cands[:8]:
        rsi14, ema9, ema21 = 50.0, tk["price"], tk["price"]
        move15 = tk["window7mPct"]
        try:
            bars = await fetch_klines(tk["symbol"], "15m", 35)
            if len(bars) >= 22:
                closes = [b["close"] for b in bars]
                rsi14 = compute_rsi(closes, 14)[-1]
                ema9, ema21 = compute_ema(closes, 9)[-1], compute_ema(closes, 21)[-1]
                prev_c = closes[-2] or tk["price"]
                if prev_c > 0:
                    move15 = (tk["price"] - prev_c) / prev_c * 100.0
        except Exception:
            pass
        w7, c24 = tk["window7mPct"], tk["change24h"]
        hi, lo, px = tk["high24h"], tk["low24h"], tk["price"]
        rpos = (px - lo) / (hi - lo) * 100.0 if hi > lo else 50.0
        vscore = 10.0 if tk["volume24h"] >= 10_000_000 else (6.0 if tk["volume24h"] >= 2_000_000 else 3.0)
        has_fut = tk["symbol"] in FUTURES_SYMBOLS
        if dir_mode in ("LONG", "BOTH"):
            sc = (52.0 + (min(16.0, w7 * 4.5) if w7 > 0.3 else 0.0) + (min(8.0, move15 * 3.0) if move15 > 0.2 else 0.0)
                  + (8.0 if ema9 > ema21 else 0.0)
                  + (8.0 if 48 <= rsi14 <= 74 else (7.0 if rsi14 < 35 and w7 > 0 else 0.0))
                  + (5.0 if 45 <= rpos <= 92 else 0.0) + (5.0 if has_fut else 0.0) + vscore * 0.5)
            evaluated.append({"symbol": tk["symbol"], "direction": "LONG", "confidence": min(93, max(54, int(round(sc)))),
                              "reason": f"15dk RSI {rsi14:.0f} · {'EMA9>EMA21 pozitif' if ema9 >= ema21 else 'dip tepki'} · 7dk {w7:+.2f}% · 24s {c24:+.1f}%"})
        if dir_mode in ("SHORT", "BOTH"):
            sc = (52.0 + (min(16.0, abs(w7) * 4.5) if w7 < -0.3 else 0.0) + (min(8.0, abs(move15) * 3.0) if move15 < -0.2 else 0.0)
                  + (8.0 if ema9 < ema21 else 0.0)
                  + (8.0 if 26 <= rsi14 <= 52 else (7.0 if rsi14 > 72 and w7 < 0 else 0.0))
                  + (5.0 if 8 <= rpos <= 55 else 0.0) + (5.0 if has_fut else 0.0) + vscore * 0.5)
            evaluated.append({"symbol": tk["symbol"], "direction": "SHORT", "confidence": min(93, max(54, int(round(sc)))),
                              "reason": f"15dk RSI {rsi14:.0f} · {'EMA9<EMA21 satış baskısı' if ema9 <= ema21 else 'tepe dönüşü'} · 7dk {w7:+.2f}% · 24s {c24:+.1f}%"})

    evaluated.sort(key=lambda x: x["confidence"], reverse=True)
    picked: Set[str] = set()
    picks: List[Dict[str, Any]] = []
    for it in evaluated:
        if it["symbol"] in picked:
            continue
        picked.add(it["symbol"])
        picks.append(it)
        if len(picks) >= 3:
            break
    return regime, picks


async def ask_gemini(dir_mode: str) -> Optional[Tuple[str, str, List[Dict[str, Any]]]]:
    if not GEMINI_API_KEY:
        return None
    usdt = [t for t in TICKER_MAP.values() if t["volume24h"] >= AI_MIN_VOL]
    top_v = sorted(usdt, key=lambda x: x["volume24h"], reverse=True)[:12]
    top_g = sorted(usdt, key=lambda x: x["change24h"], reverse=True)[:12]
    top_d = sorted(usdt, key=lambda x: x["change24h"])[:10]
    seen: Set[str] = set()
    sample: List[Dict[str, Any]] = []
    for lst in (top_v, top_g, top_d):
        for it in lst:
            if it["symbol"] not in seen:
                seen.add(it["symbol"])
                sample.append(it)
    lines = [f"{t['symbol']}|p={fmt_price(t['price'])}|24s={t['change24h']:+.2f}%|7dk={t['window7mPct']:+.2f}%|hacim=${int(t['volume24h'] / 1000)}K"
             for t in sample[:30]]
    prompt = (
        f"Canli kripto piyasasini analiz et ve su an en olumlu en fazla 3 islem sec. Yon={dir_mode}, MinGuven={AI_MIN_CONF}. "
        "Tum aciklamalari Turkce yaz.\n"
        'Yalnizca JSON dondur: {"marketRegime":"...","summary":"...","picks":[{"symbol":"BTCUSDT","direction":"LONG","confidence":82,"reason":"..."}]}\n'
        + "\n".join(lines)
    )
    body = json.dumps({"contents": [{"parts": [{"text": prompt}]}],
                       "generationConfig": {"responseMimeType": "application/json"}}).encode("utf-8")
    now_s = time.time()
    for model in GEMINI_MODELS:
        if GEMINI_BLOCKED_UNTIL.get(model, 0.0) > now_s:
            continue
        try:
            st, raw = await http_request(
                "POST", f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                {"Content-Type": "application/json", "x-goog-api-key": GEMINI_API_KEY}, body, 25.0)
            js = _loads(raw)
            if st == 200 and isinstance(js, dict) and js.get("candidates"):
                txt = str((((js["candidates"][0].get("content") or {}).get("parts") or [{}])[0]).get("text") or "{}").strip()
                txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", txt, flags=re.IGNORECASE).strip()
                parsed = json.loads(txt)
                return (str(parsed.get("marketRegime") or "Canlı Analiz"), str(parsed.get("summary") or ""),
                        list(parsed.get("picks") or []))
            wait_s = 1800.0
            m = re.search(r'"retryDelay"\s*:\s*"(\d+)s"', raw.decode("utf-8", errors="replace"))
            if m:
                wait_s = max(60.0, min(86400.0, float(m.group(1))))
            GEMINI_BLOCKED_UNTIL[model] = now_s + (wait_s if st == 429 else 300.0)
            _log(f"[Gemini {model}] HTTP {st} -> yedek modele/teknik motora geciliyor.")
        except Exception as e:
            GEMINI_BLOCKED_UNTIL[model] = now_s + 300.0
            _log(f"[Gemini {model}] Istisna ({e}) -> yedek.")
    return None


async def run_ai_scan(manual: bool = False, cid: Optional[str] = None) -> None:
    global SIGNAL_COUNT
    if len(TICKER_MAP) < 15:
        if cid:
            await tg_text("⏳ Piyasa verileri yükleniyor, birkaç saniye sonra tekrar deneyin.", cid)
        return
    dir_mode = AI_DIRECTION if AI_DIRECTION in ("LONG", "SHORT", "BOTH") else "BOTH"
    now_s = time.time()

    res = await ask_gemini(dir_mode)
    gemini_used = res is not None
    if res:
        regime, summary, picks = res
    else:
        regime, picks = await quant_fallback(dir_mode)
        summary = f"{len(TICKER_MAP)} canlı parite 15dk RSI/EMA ve ivme ile tarandı ({regime})."
    engine_tag = "Gemini AI" if gemini_used else "Teknik AI Yedek"

    emitted = 0
    for pk in picks:
        sym = normalize_symbol(pk.get("symbol"))
        dr = str(pk.get("direction") or "").upper().strip()
        try:
            conf = int(float(pk.get("confidence") or 0))
        except Exception:
            conf = 0
        if dr not in ("LONG", "SHORT") or conf < AI_MIN_CONF or sym not in TICKER_MAP:
            continue
        if dir_mode != "BOTH" and dr != dir_mode:
            continue
        ck = f"{sym}:{dr}"
        cd = 45.0 if manual else AI_COOLDOWN_SEC
        if now_s - AI_COOLDOWN.get(ck, 0.0) < cd:
            continue
        AI_COOLDOWN[ck] = now_s
        tk = TICKER_MAP[sym]
        bars = await fetch_klines(sym, "15m", 50)
        png = render_candle_png(f"{sym} | 15DK YAPAY ZEKA ({dr})", bars, tk["price"], is_short=(dr == "SHORT")) if len(bars) >= 10 else b""
        icon = "🟢" if dr == "LONG" else "🔴"
        cap = (
            f"🤖 <b>YAPAY ZEKA {dr} (%{conf}) — #{esc(sym)}</b> {icon}\n\n"
            f"🧠 Rejim: {esc(regime)} · Güven: %{conf} ({engine_tag})\n"
            f"💡 Analiz: {esc(pk.get('reason', 'Piyasa & momentum analizi'))}\n"
            f"💰 Anlık Fiyat: ${fmt_price(tk['price'])} (24s: {tk['change24h']:+.2f}%)"
            + (f"\n📝 Özet: {esc(summary)}" if emitted == 0 and summary else "")
        )
        await tg_photo(png, cap, cid)
        SIGNAL_COUNT += 1
        emitted += 1

    if emitted == 0 and (manual or AI_SEND_EMPTY):
        pk_lines = [
            f"{'🟢' if str(p.get('direction', '')).upper() == 'LONG' else '🔴'} <b>#{esc(normalize_symbol(p.get('symbol')))}</b> "
            f"({esc(p.get('direction'))} · %{esc(p.get('confidence'))}) — {esc(p.get('reason', ''))}"
            for p in picks[:3]
        ]
        await tg_text(
            f"🤖 <b>YAPAY ZEKA PİYASA ANALİZİ ({esc(engine_tag)})</b>\n"
            f"🧠 Rejim: <b>{esc(regime)}</b>\n"
            + (f"📝 {esc(summary)}\n" if summary else "")
            + ("\n" + "\n".join(pk_lines) if pk_lines else f"\nℹ️ Şu an %{AI_MIN_CONF} güven eşiği üzerinde fırsat yok."),
            cid,
        )


async def ai_loop() -> None:
    while True:
        try:
            if len(TICKER_MAP) < 15:
                await asyncio.sleep(5)
                continue
            async with SCAN_LOCK:
                await run_ai_scan(manual=False)
            await asyncio.sleep(max(60.0, AI_INTERVAL_MIN * 60.0))
        except Exception as e:
            _log(f"[AI Loop Hatasi] {e}")
            await asyncio.sleep(60)


# ==============================================================================
# TELEGRAM KOMUTLARI (yalnizca CHAT_ID'de tanimli sohbetler kullanabilir)
# ==============================================================================
def _allowed(chat: Dict[str, Any]) -> bool:
    cid = str(chat.get("id") or "")
    uname = "@" + str(chat.get("username") or "") if chat.get("username") else ""
    return cid in CHAT_IDS or (uname and uname.lower() in [c.lower() for c in CHAT_IDS])


async def command_loop() -> None:
    global LAST_ERR
    if not BOT_TOKEN:
        return
    offset = 0
    while True:
        try:
            st, js = await post_json(f"https://api.telegram.org/bot{BOT_TOKEN}/getUpdates",
                                     {"offset": offset, "timeout": 25, "allowed_updates": ["message", "channel_post"]}, 32.0)
            if st == 409:
                LAST_ERR = "getUpdates 409: ayni BOT_TOKEN baska yerde calisiyor"
                await asyncio.sleep(15)
                continue
            if st >= 400 or not isinstance(js, dict) or not js.get("ok"):
                await asyncio.sleep(5)
                continue
            for upd in js.get("result", []):
                offset = max(offset, int(upd["update_id"]) + 1)
                msg = upd.get("message") or upd.get("channel_post") or {}
                chat = msg.get("chat") or {}
                txt = str(msg.get("text") or "").strip()
                if not txt or not chat or not _allowed(chat):
                    continue
                cid = str(chat["id"])
                cmd = txt.split()[0].split("@")[0].lower()
                if cmd in ("/start", "/help"):
                    await tg_text("🤖 <b>Yapay Zeka Piyasa Botu Aktif</b>\n"
                                  f"🆔 Sohbet ID: <code>{esc(cid)}</code>\n"
                                  "Komutlar: /ai (anlık tarama) · /durum · /test", cid)
                elif cmd in ("/ai", "/yapayzeka"):
                    await tg_text("🤖 <b>Yapay Zeka piyasa taraması başlatılıyor...</b>", cid)
                    async with SCAN_LOCK:
                        await run_ai_scan(manual=True, cid=cid)
                elif cmd == "/test":
                    await tg_text(f"🧪 <b>TEST</b> — Telegram aktif!\n• Taranan çift: {len(TICKER_MAP)} · Sinyal: {SIGNAL_COUNT} · Gönderilen: {TG_SENT}", cid)
                elif cmd == "/durum":
                    await tg_text(
                        f"📊 <b>Bot Durumu</b>\n• Veri kaynağı: {esc(FEED_SOURCE)} · Çift: {len(TICKER_MAP)}\n"
                        f"• Gemini: {'Var' if GEMINI_API_KEY else 'Yok (teknik yedek)'} · Yön: {AI_DIRECTION}\n"
                        f"• Aralık: {AI_INTERVAL_MIN} dk · Min güven: %{AI_MIN_CONF} · Sinyal: {SIGNAL_COUNT}"
                        + (f"\n• Son hata: {esc(LAST_ERR)}" if LAST_ERR else ""), cid)
        except Exception as e:
            LAST_ERR = f"getUpdates: {e}"
            await asyncio.sleep(4)


# ==============================================================================
# BASLANGIC + SAGLIK SUNUCUSU
# ==============================================================================
async def startup_check() -> None:
    global TG_USERNAME, TG_OK, LAST_ERR
    _log(f"[BOOT] BOT_TOKEN={'Var' if BOT_TOKEN else 'YOK!'} | CHAT_ID={CHAT_IDS or 'YOK!'} | "
         f"Gemini={'Var' if GEMINI_API_KEY else 'Yok'} | Port={PORT}")
    if not BOT_TOKEN:
        LAST_ERR = "BOT_TOKEN tanimli degil"
        return
    st, me = await post_json(f"https://api.telegram.org/bot{BOT_TOKEN}/getMe", {}, 10.0)
    if st < 400 and isinstance(me, dict) and me.get("ok"):
        TG_USERNAME = str((me.get("result") or {}).get("username") or "")
        TG_OK = True
        await post_json(f"https://api.telegram.org/bot{BOT_TOKEN}/deleteWebhook", {"drop_pending_updates": False}, 10.0)
        await tg_text(f"⚡ <b>Yapay Zeka Piyasa Botu Aktif</b>\n• Bot: @{esc(TG_USERNAME)}\n"
                      f"• Tarama: {AI_INTERVAL_MIN} dk · Min güven: %{AI_MIN_CONF} · Yön: {AI_DIRECTION}\n"
                      f"• Komutlar: /ai · /durum · /test")
    else:
        LAST_ERR = f"getMe HTTP {st}"
        _log(f"[TG HATA] Token gecersiz: {LAST_ERR}")


class _Health(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path.startswith("/health"):
            body = json.dumps({"ok": True, "feed": FEED_SOURCE, "pairs": len(TICKER_MAP), "signals": SIGNAL_COUNT,
                               "tgOk": TG_OK, "tgSent": TG_SENT, "lastError": LAST_ERR}).encode("utf-8")
            ctype = "application/json; charset=utf-8"
        else:
            body, ctype = b"OK - AI Market Bot Running", "text/plain; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        return


async def main() -> None:
    global SCAN_LOCK
    SCAN_LOCK = asyncio.Lock()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), _Health)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    await startup_check()
    await asyncio.gather(market_loop(), futures_symbols_loop(), ai_loop(), command_loop())


if __name__ == "__main__":
    asyncio.run(main())
