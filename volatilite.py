# ==============================================================================
# CRYPTO RADAR - SECMELI (SADECE TIKLI OLANLAR) TELEGRAM BOTU
# Uretim: 16:41:12 · Üretim #13
# Mod: YALNIZCA SECILI (TIKLI) BILDIRIMLER
# Aktif Maddeler: Gunun Kazanani (21:00 TR) | Kapanan Islemler (TP/SL/Manuel) | Acilan Islemler | Ayni Coinden 5 Sinyal | Saatlik 24s En Yuksekler | 23:00 TR TOP 24 | Piyasa Nabzi | Binance Haber/Listeleme | Stratejiler (0-7 dk Ani Pump, Pump Alert [Binance 5m], 15 dk Hacimli Kirilim, ATL Kirilimi, ATH Kirilimi, 4s MA200 2-Mum, Anormal Volatilite, Yapay Zeka (AI), Tum Borsalar Capraz, Big Pumps (Tum Coinler), Buyume & DCA (5/13/34%), 1.5% Price Ticker, ADX Trend Gucu, Binance Futures RSI (80+/20-))
# ==============================================================================
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Set

# ==============================================================================
# SECILI BILDIRIM FILTRESI (YALNIZCA TIKLI OLANLAR True OLARAK URETILDI)
# ==============================================================================
FILTER_MODE = "SELECTED"
NOTIFY_DAILY_WINNER = True
NOTIFY_HOURLY_GAINERS = True
NOTIFY_TOP24_SUMMARY = True
NOTIFY_TRADE_CLOSED = True
NOTIFY_TRADE_OPENED = True
NOTIFY_COIN_FIVE_ALERT = True
NOTIFY_MARKET_PULSE = True
NOTIFY_BINANCE_NEWS = True
NOTIFY_SIGNALS_ENABLED = True
ALLOWED_SIGNAL_ENGINES: Set[str] = set(["PUMP","PUMP_ALERT","PUMP15M","ATL","ATH","MA200_4H","VOLATILITY","AI_MARKET","MULTI_EXCHANGE","BIG_PUMP","GROWTH_DCA","TICKER_1_5","ADX_TREND","RSI_FUTURES"])


def _read_env_any(*keys: str, default: str = "") -> str:
    for k in keys:
        val = os.getenv(k, "").strip().strip('"').strip("'").strip()
        if val:
            return val
    return default


def _normalize_bot_token(raw: str) -> str:
    cleaned = raw.strip().strip('"').strip("'").strip()
    return re.sub(r"^bot(?=\d+:)", "", cleaned, flags=re.IGNORECASE)


def _derive_snapshot_url(raw_url: str) -> str:
    u = raw_url.strip().rstrip("/")
    if not u:
        return ""
    if u.endswith("/api/snapshot"):
        return u
    if u.endswith("/api/bot-config"):
        return u[: -len("/api/bot-config")] + "/api/snapshot"
    if "/api/" in u:
        return u.split("/api/")[0] + "/api/snapshot"
    return u + "/api/snapshot"


def _derive_base_url(snapshot_url: str) -> str:
    if not snapshot_url:
        return ""
    if "/api/" in snapshot_url:
        return snapshot_url.split("/api/")[0].rstrip("/")
    return snapshot_url.rstrip("/")


BOT_TOKEN = _normalize_bot_token(
    _read_env_any("BOT_TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_TOKEN", "TG_BOT_TOKEN")
)
CHAT_ID_RAW = _read_env_any(
    "CHAT_ID", "TELEGRAM_CHAT_ID", "TG_CHAT_ID", "TELEGRAM_CHAT_IDS", default="1623907197"
)
SUBSCRIBED_CHATS: Set[str] = set([c.strip() for c in re.split(r"[\s,;]+", CHAT_ID_RAW) if c.strip()])
PORT = int(os.getenv("PORT", "10000"))

DEFAULT_WEB_SNAPSHOT_URL = "https://ais-dev-l2d5gisz6i6pqkmywxsfn7-618297779656.europe-west3.run.app/api/snapshot"
RAW_SYNC_URL = _read_env_any("WEB_SYNC_URL") or DEFAULT_WEB_SNAPSHOT_URL
WEB_SNAPSHOT_URL = _derive_snapshot_url(RAW_SYNC_URL)
WEB_BASE_URL = _derive_base_url(WEB_SNAPSHOT_URL)

POLL_INTERVAL_SEC = max(2.0, float(os.getenv("POLL_INTERVAL_SEC", "3")))
STATE_FILE = os.getenv("TG_SELECTIVE_STATE_FILE", "/tmp/tg_selective_bot_state.json")
TR_TZ = timezone(timedelta(hours=3))

STATE_LOCK = threading.Lock()
SEEN_SIGNAL_IDS: Set[str] = set()
SEEN_CLOSED_IDS: Set[str] = set()
SEEN_OPENED_IDS: Set[str] = set()
SEEN_PULSE_IDS: Set[str] = set()
SEEN_NEWS_IDS: Set[str] = set()
COIN_SIGNAL_TRACKER: Dict[str, List[Dict[str, Any]]] = {}
COIN_FIVE_SENT: Set[str] = set()
LAST_HOURLY_KEY = ""
LAST_WINNER_DATE = ""
LAST_TOP24_DATE = ""
TG_SENT_COUNT = 0
LAST_ERROR = ""
BOT_STARTED_AT = time.time()
LATEST_SNAPSHOT: Dict[str, Any] = {}


def _load_state() -> None:
    global LAST_HOURLY_KEY, LAST_WINNER_DATE, LAST_TOP24_DATE
    try:
        if not os.path.exists(STATE_FILE):
            return
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return
        for key, target in (
            ("seenSignals", SEEN_SIGNAL_IDS),
            ("seenClosed", SEEN_CLOSED_IDS),
            ("seenOpened", SEEN_OPENED_IDS),
            ("seenPulse", SEEN_PULSE_IDS),
            ("seenNews", SEEN_NEWS_IDS),
            ("coinFiveSent", COIN_FIVE_SENT),
        ):
            items = data.get(key)
            if isinstance(items, list):
                for item in items[-5000:]:
                    if isinstance(item, str) and item:
                        target.add(item)
        chats = data.get("chats")
        if isinstance(chats, list):
            for cid in chats:
                s = str(cid or "").strip()
                if s:
                    SUBSCRIBED_CHATS.add(s)
        LAST_HOURLY_KEY = str(data.get("lastHourlyKey") or "")
        LAST_WINNER_DATE = str(data.get("lastWinnerDate") or "")
        LAST_TOP24_DATE = str(data.get("lastTop24Date") or "")
    except Exception:
        pass


def _save_state() -> None:
    try:
        with STATE_LOCK:
            payload = {
                "seenSignals": list(SEEN_SIGNAL_IDS)[-4000:],
                "seenClosed": list(SEEN_CLOSED_IDS)[-4000:],
                "seenOpened": list(SEEN_OPENED_IDS)[-4000:],
                "seenPulse": list(SEEN_PULSE_IDS)[-1000:],
                "seenNews": list(SEEN_NEWS_IDS)[-1000:],
                "coinFiveSent": list(COIN_FIVE_SENT)[-1000:],
                "chats": list(SUBSCRIBED_CHATS),
                "lastHourlyKey": LAST_HOURLY_KEY,
                "lastWinnerDate": LAST_WINNER_DATE,
                "lastTop24Date": LAST_TOP24_DATE,
                "updatedAt": int(time.time() * 1000),
            }
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f)
    except Exception:
        pass


def _escape_html(text: Any) -> str:
    s = str(text if text is not None else "")
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _fmt_price(val: float) -> str:
    if not val:
        return "0"
    if val >= 1000:
        return f"{val:,.2f}"
    if val >= 1:
        return f"{val:.4f}"
    if val >= 0.01:
        return f"{val:.6f}"
    return f"{val:.8f}"


def _fmt_duration(opened_ms: Optional[float], closed_ms: Optional[float]) -> str:
    if not opened_ms or not closed_ms or closed_ms <= opened_ms:
        return "-"
    sec = int((closed_ms - opened_ms) // 1000)
    if sec < 60:
        return f"{sec}sn"
    mins = sec // 60
    rem_s = sec % 60
    if mins < 60:
        return f"{mins}dk {rem_s}sn" if rem_s > 0 else f"{mins}dk"
    hrs = mins // 60
    rem_m = mins % 60
    return f"{hrs}sa {rem_m}dk" if rem_m > 0 else f"{hrs}sa"


def _http_bytes(
    url: str,
    method: str = "GET",
    headers: Optional[Dict[str, str]] = None,
    body_bytes: Optional[bytes] = None,
    timeout: float = 12.0,
) -> bytes:
    req = urllib.request.Request(url, data=body_bytes, method=method)
    req.add_header("User-Agent", "SelectiveTelegramBot/1.0")
    if headers:
        for k, v in headers.items():
            req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _http_json(
    url: str,
    method: str = "GET",
    headers: Optional[Dict[str, str]] = None,
    body_bytes: Optional[bytes] = None,
    timeout: float = 12.0,
) -> Any:
    raw = _http_bytes(url, method=method, headers=headers, body_bytes=body_bytes, timeout=timeout)
    return json.loads(raw.decode("utf-8", errors="replace"))


def tg_send_html(html_text: str, explicit_chat_id: Optional[str] = None) -> bool:
    global TG_SENT_COUNT, LAST_ERROR
    if not BOT_TOKEN:
        LAST_ERROR = "BOT_TOKEN tanimli degil"
        return False
    targets = [explicit_chat_id] if explicit_chat_id else list(SUBSCRIBED_CHATS)
    if not targets:
        LAST_ERROR = "CHAT_ID / abone sohbet bulunamadi"
        return False
    any_ok = False
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    for cid in targets:
        try:
            payload = json.dumps(
                {
                    "chat_id": cid,
                    "text": html_text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                }
            ).encode("utf-8")
            res = _http_json(
                url,
                method="POST",
                headers={"Content-Type": "application/json"},
                body_bytes=payload,
                timeout=12.0,
            )
            if isinstance(res, dict) and res.get("ok"):
                TG_SENT_COUNT += 1
                LAST_ERROR = ""
                any_ok = True
            else:
                LAST_ERROR = str((res or {}).get("description", "Telegram hatasi"))
        except Exception as err:
            LAST_ERROR = str(err)
    return any_ok


def tg_send_photo_bytes(png_bytes: bytes, caption_html: str, explicit_chat_id: Optional[str] = None) -> bool:
    global TG_SENT_COUNT, LAST_ERROR
    if not png_bytes:
        return tg_send_html(caption_html, explicit_chat_id)
    if not BOT_TOKEN:
        return False
    targets = [explicit_chat_id] if explicit_chat_id else list(SUBSCRIBED_CHATS)
    if not targets:
        return False
    safe_cap = caption_html[:997] + "..." if len(caption_html) > 1000 else caption_html
    any_ok = False
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto"
    for cid in targets:
        try:
            boundary = f"----TgBoundary{int(time.time() * 1000)}"
            parts: List[bytes] = []
            for name, val in (("chat_id", cid), ("caption", safe_cap), ("parse_mode", "HTML")):
                parts.append(
                    f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{val}\r\n".encode("utf-8")
                )
            parts.append(
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"chart.png\"\r\nContent-Type: image/png\r\n\r\n".encode("utf-8")
                + png_bytes
                + b"\r\n"
            )
            parts.append(f"--{boundary}--\r\n".encode("utf-8"))
            body = b"".join(parts)
            res = _http_json(
                url,
                method="POST",
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
                body_bytes=body,
                timeout=18.0,
            )
            if isinstance(res, dict) and res.get("ok"):
                TG_SENT_COUNT += 1
                LAST_ERROR = ""
                any_ok = True
            else:
                if tg_send_html(caption_html, cid):
                    any_ok = True
        except Exception:
            if tg_send_html(caption_html, cid):
                any_ok = True
    return any_ok


# --- MODUL: SECILI STRATEJI SINYALLERI (PUMP, PUMP_ALERT, PUMP15M, ATL, ATH, MA200_4H, VOLATILITY, AI_MARKET, MULTI_EXCHANGE, BIG_PUMP, GROWTH_DCA, TICKER_1_5, ADX_TREND, RSI_FUTURES) ---
def format_signal_html(sig: Dict[str, Any]) -> str:
    eng = str(sig.get("engine") or "")
    base = str(sig.get("base") or "")
    if eng == "PUMP_ALERT" and isinstance(sig.get("pumpAlertMeta"), dict):
        m = sig["pumpAlertMeta"]
        pct = float(m.get("pct") or 0)
        vol_pct = int(m.get("volPct") or 0)
        vol_diff = int(m.get("volDiff") or 0)
        vol_line = f"Volume increased by {vol_diff} ⬆️" if vol_diff >= 0 else f"Volume decreased by {abs(vol_diff)} ⬇️"
        return (
            f"🚀 Pump - <b>{_escape_html(base)}/USDT</b> [Binance]\n"
            f"💰 Price: {_escape_html(_fmt_price(float(m.get('refPrice') or 0)))} ➡️ {_escape_html(_fmt_price(float(m.get('curPrice') or 0)))} ({pct:+.1f}%)\n"
            f"📊 Volume: {int(m.get('volumeInt') or 0)} ({vol_pct:+d} %)\n"
            f"{_escape_html(vol_line)}\n"
            f"Time: {_escape_html(m.get('timeStr') or '')} 🕒\n\n"
            f"🔗 <a href=\"{_escape_html(m.get('tradeUrl') or '')}\">Pair on Binance.</a>\n\n"
            f"{_escape_html(m.get('hashtag') or ('$' + base + ' #' + base))}"
        )
    direction = str(sig.get("direction") or "LONG")
    icon = "🟢" if direction == "LONG" else "🔴"
    if eng == "PUMP_ALERT":
        icon = "🚀"
    elif eng == "RSI_FUTURES":
        icon = "🟢⚡" if direction == "LONG" else "🔴⚡"
    elif eng == "AI_MARKET":
        icon = "🤖🟢" if direction == "LONG" else "🤖🔴"
    details = sig.get("details") if isinstance(sig.get("details"), list) else []
    body = "\n".join(_escape_html(line) for line in details[:6])
    return f"{icon} <b>{_escape_html(sig.get('headline') or '')}</b>" + (f"\n\n{body}" if body else "")


def process_selected_signals(signals_list: List[Dict[str, Any]], bootstrap_only: bool) -> bool:
    added = False
    ordered = sorted(signals_list, key=lambda x: float(x.get("createdAt") or 0))
    for sig in ordered:
        sid = str(sig.get("id") or "")
        eng = str(sig.get("engine") or "")
        if not sid:
            continue
        with STATE_LOCK:
            if sid in SEEN_SIGNAL_IDS:
                continue
            SEEN_SIGNAL_IDS.add(sid)
            added = True
        if bootstrap_only:
            continue
        if eng not in ALLOWED_SIGNAL_ENGINES:
            continue
        html = format_signal_html(sig)
        if eng == "PUMP_ALERT" and WEB_BASE_URL:
            sym = str(sig.get("symbol") or "BTCUSDT")
            try:
                png = _http_bytes(f"{WEB_BASE_URL}/api/pump-alert/chart?symbol={urllib.parse.quote(sym)}", timeout=10.0)
                tg_send_photo_bytes(png, html)
                continue
            except Exception:
                pass
        tg_send_html(html)
    return added


# --- MODUL: AYNI COINDEN 5 SINYAL UYARISI ---
def process_coin_five_alerts(signals_list: List[Dict[str, Any]], bootstrap_only: bool) -> bool:
    added = False
    ordered = sorted(signals_list, key=lambda x: float(x.get("createdAt") or 0))
    for sig in ordered:
        sid = str(sig.get("id") or "")
        base = str(sig.get("base") or sig.get("symbol") or "").upper()
        if not sid or not base:
            continue
        bucket = COIN_SIGNAL_TRACKER.setdefault(base, [])
        if any(item.get("id") == sid for item in bucket):
            continue
        bucket.append(sig)
        if len(bucket) == 5 and base not in COIN_FIVE_SENT:
            COIN_FIVE_SENT.add(base)
            added = True
            if not bootstrap_only:
                lines = []
                for idx, item in enumerate(bucket, 1):
                    ts = datetime.fromtimestamp(float(item.get("createdAt") or time.time() * 1000) / 1000.0, tz=TR_TZ).strftime("%H:%M:%S")
                    dr = "SHORT" if item.get("direction") == "SHORT" else "LONG"
                    ic = "🔴" if dr == "SHORT" else "🟢"
                    lines.append(f"{idx}. {ic} [{ts}] <b>{_escape_html(item.get('engineLabel') or item.get('engine'))}</b> ({dr}) · ${_fmt_price(float(item.get('entryPrice') or 0))}")
                tg_send_html(
                    f"🔥 <b>AYNI COİNDEN 5 SİNYAL UYARISI — #{_escape_html(base)} ({_escape_html(sig.get('symbol') or '')})</b>\n"
                    f"📊 Başlangıçtan bu yana <b>#{_escape_html(base)}</b> için <b>5 sinyal</b> oluştu:\n\n"
                    + "\n".join(lines)
                )
    return added


# --- MODUL: KAPANAN ISLEMLER (TP / SL / MANUEL) ---
def format_closed_trade_html(tr: Dict[str, Any]) -> str:
    symbol = str(tr.get("symbol") or "")
    mode = str(tr.get("mode") or "PAPER")
    direction = "SHORT" if str(tr.get("direction") or "").upper() == "SHORT" else "LONG"
    leverage = int(tr.get("leverage") or 1)
    engine = str(tr.get("engine") or "FUTURES")
    reason = str(tr.get("closeReason") or "MANUAL").upper()
    entry_px = float(tr.get("entryPrice") or 0)
    exit_px = float(tr.get("exitPrice") or tr.get("currentPrice") or entry_px)
    pnl_usdt = float(tr.get("pnlUsdt") or 0)
    pnl_pct = float(tr.get("pnlPct") or 0)
    roe_pct = float(tr.get("roePct") or 0)
    tp_pct = tr.get("tpPct")
    sl_pct = tr.get("slPct")
    opened_at = tr.get("openedAt")
    closed_at = tr.get("closedAt") or int(time.time() * 1000)
    icon = "✅" if pnl_usdt >= 0 else "🛑"
    if reason == "TP":
        reason_label = f"+%{tp_pct} KÂR AL" if tp_pct is not None else "KÂR AL (TP)"
    elif reason == "SL":
        reason_label = f"-%{sl_pct} STOP LOSS" if sl_pct is not None else "STOP LOSS (SL)"
    else:
        reason_label = "MANUEL KAPATMA"
    dur_str = _fmt_duration(opened_at, closed_at)
    return (
        f"{icon} <b>İŞLEM KAPANDI ({_escape_html(mode)}) — #{_escape_html(symbol)} {leverage}x {direction} ({_escape_html(reason_label)})</b>\n"
        f"• Strateji: {_escape_html(engine)} · Süre: {_escape_html(dur_str)}\n"
        f"• Giriş: ${_fmt_price(entry_px)} ➡️ Çıkış: ${_fmt_price(exit_px)}\n"
        f"• Net K/Z: <b>{'+' if pnl_usdt >= 0 else ''}${pnl_usdt:.2f}</b> (Fiyat: {'+' if pnl_pct >= 0 else ''}{pnl_pct:.2f}% · {leverage}x ROE: {'+' if roe_pct >= 0 else ''}{roe_pct:.2f}%)"
    )


def process_closed_trades(trades_list: List[Dict[str, Any]], bootstrap_only: bool) -> bool:
    added = False
    closed = [t for t in trades_list if isinstance(t, dict) and t.get("status") == "CLOSED"]
    closed.sort(key=lambda x: float(x.get("closedAt") or x.get("openedAt") or 0))
    for tr in closed:
        tid = str(tr.get("id") or "")
        if not tid:
            continue
        with STATE_LOCK:
            if tid in SEEN_CLOSED_IDS:
                continue
            SEEN_CLOSED_IDS.add(tid)
            added = True
        if not bootstrap_only:
            tg_send_html(format_closed_trade_html(tr))
    return added


# --- MODUL: ACILAN ISLEMLER (OTO ALIM) ---
def process_opened_trades(trades_list: List[Dict[str, Any]], bootstrap_only: bool) -> bool:
    added = False
    opened = [t for t in trades_list if isinstance(t, dict) and t.get("status") == "OPEN"]
    opened.sort(key=lambda x: float(x.get("openedAt") or 0))
    for tr in opened:
        tid = str(tr.get("id") or "")
        if not tid:
            continue
        with STATE_LOCK:
            if tid in SEEN_OPENED_IDS:
                continue
            SEEN_OPENED_IDS.add(tid)
            added = True
        if not bootstrap_only:
            dr = "SHORT" if tr.get("direction") == "SHORT" else "LONG"
            ic = "🟢" if dr == "LONG" else "🔴"
            lev = int(tr.get("leverage") or 1)
            tg_send_html(
                f"{ic} <b>FUTURES {lev}x {dr} AÇILDI ({_escape_html(tr.get('mode') or 'PAPER')} · {_escape_html(tr.get('engine') or '')})</b>\n"
                f"• Parite: <b>#{_escape_html(tr.get('symbol') or '')}</b> · Teminat: ${float(tr.get('marginUsdt') or 0):.2f} ({lev}x = ${float(tr.get('notionalUsdt') or 0):.2f})\n"
                f"• Giriş: ${_fmt_price(float(tr.get('entryPrice') or 0))}\n"
                f"🎯 Kâr Al: <b>${_fmt_price(float(tr.get('targetPrice') or 0))}</b> | 🛑 Stop: <b>${_fmt_price(float(tr.get('stopPrice') or 0))}</b>"
            )
    return added


# --- MODUL: PIYASA NABZI (ANI DUSUS / RALLI) ---
def process_market_pulse(alerts_list: List[Dict[str, Any]], bootstrap_only: bool) -> bool:
    added = False
    ordered = sorted(alerts_list, key=lambda x: float(x.get("createdAt") or 0))
    for pa in ordered:
        pid = str(pa.get("id") or "")
        if not pid:
            continue
        with STATE_LOCK:
            if pid in SEEN_PULSE_IDS:
                continue
            SEEN_PULSE_IDS.add(pid)
            added = True
        if not bootstrap_only:
            tg_send_html(
                f"<b>{_escape_html(pa.get('title') or 'Piyasa Nabzı')}</b>\n\n"
                f"{_escape_html(pa.get('summary') or '')}"
            )
    return added


# --- MODUL: BINANCE HABER / LISTELEME ---
def process_binance_news(news_list: List[Dict[str, Any]], bootstrap_only: bool) -> bool:
    added = False
    ordered = sorted(news_list, key=lambda x: float(x.get("publishedAt") or 0))
    for item in ordered:
        nid = str(item.get("id") or "")
        if not nid:
            continue
        with STATE_LOCK:
            if nid in SEEN_NEWS_IDS:
                continue
            SEEN_NEWS_IDS.add(nid)
            added = True
        if not bootstrap_only:
            tg_send_html(
                f"📰 <b>Binance | {_escape_html(item.get('category') or 'Duyuru')}</b>\n"
                f"{_escape_html(item.get('titleTr') or item.get('titleOrig') or '')}\n"
                f"{_escape_html(item.get('url') or '')}"
            )
    return added


# --- MODUL: ZAMANLANMIS RAPORLAR (Saatlik · Gunun Kazanani 21:00 · TOP 24 23:00) ---
def _get_top_gainers_from_snapshot_or_binance() -> List[Dict[str, Any]]:
    tickers = LATEST_SNAPSHOT.get("tickers")
    if isinstance(tickers, list) and len(tickers) > 10:
        g = [t for t in tickers if isinstance(t, dict) and float(t.get("change24h") or 0) > 0 and float(t.get("volume24h") or 0) >= 150000]
        g.sort(key=lambda x: float(x.get("change24h") or 0), reverse=True)
        return g
    try:
        raw = _http_json("https://data-api.binance.vision/api/v3/ticker/24hr", timeout=12.0)
        if isinstance(raw, list):
            out: List[Dict[str, Any]] = []
            for r in raw:
                sym = str(r.get("symbol") or "")
                if not sym.endswith("USDT"):
                    continue
                qv = float(r.get("quoteVolume") or 0)
                chg = float(r.get("priceChangePercent") or 0)
                px = float(r.get("lastPrice") or 0)
                if px > 0 and qv >= 150000 and chg > 0:
                    out.append({"symbol": sym, "base": sym[:-4], "price": px, "change24h": chg, "volume24h": qv})
            out.sort(key=lambda x: x["change24h"], reverse=True)
            return out
    except Exception:
        pass
    return []


def build_daily_winner_html() -> str:
    top = _get_top_gainers_from_snapshot_or_binance()
    if not top:
        return "⏳ Günün kazananı için canlı piyasa verisi bekleniyor."
    w = top[0]
    return (
        f"🏆 <b>GÜNÜN KAZANANI — #{_escape_html(w.get('base') or '')} ({_escape_html(w.get('symbol') or '')})</b>\n"
        f"• Güncel Fiyat: <b>${_fmt_price(float(w.get('price') or 0))}</b>\n"
        f"• 24s Değişim: <b>+%{float(w.get('change24h') or 0):.2f}</b>\n"
        f"• 24s Hacim: ${float(w.get('volume24h') or 0):,.0f}"
    )


def scheduled_reports_loop() -> None:
    global LAST_HOURLY_KEY, LAST_WINNER_DATE, LAST_TOP24_DATE, LAST_ERROR
    while True:
        try:
            now_tr = datetime.now(TR_TZ)
            date_s = now_tr.strftime("%Y-%m-%d")
            hour = now_tr.hour
            hour_key = now_tr.strftime("%Y-%m-%d-%H")
            changed = False
            if NOTIFY_HOURLY_GAINERS and LAST_HOURLY_KEY != hour_key:
                top = _get_top_gainers_from_snapshot_or_binance()[:8]
                if top:
                    LAST_HOURLY_KEY = hour_key
                    changed = True
                    lines = [f"📈 <b>24 SAATİN EN YÜKSEKLERİ ({now_tr.strftime('%H:%M')} TR)</b>\n"]
                    for idx, t in enumerate(top, 1):
                        lines.append(f"{idx}. <b>#{_escape_html(t.get('base') or '')}</b> · ${_fmt_price(float(t.get('price') or 0))} · <b>+%{float(t.get('change24h') or 0):.2f}</b>")
                    tg_send_html("\n".join(lines))
            if NOTIFY_DAILY_WINNER and hour == 21 and LAST_WINNER_DATE != date_s:
                LAST_WINNER_DATE = date_s
                changed = True
                tg_send_html(build_daily_winner_html())
            if NOTIFY_TOP24_SUMMARY and hour == 23 and LAST_TOP24_DATE != date_s:
                sigs = LATEST_SNAPSHOT.get("signals")
                if isinstance(sigs, list) and sigs:
                    LAST_TOP24_DATE = date_s
                    changed = True
                    cutoff = (time.time() - 86400) * 1000
                    day_sigs = [s for s in sigs if float(s.get("createdAt") or 0) >= cutoff]
                    day_sigs.sort(key=lambda x: float(x.get("peakPct") or 0), reverse=True)
                    lines = [f"🔥 <b>23:00 TR TOP 24 SAAT ÖZETİ ({len(day_sigs)} Sinyal)</b>\n"]
                    for idx, s in enumerate(day_sigs[:10], 1):
                        lines.append(f"{idx}. <b>#{_escape_html(s.get('base') or '')}</b> ({_escape_html(s.get('engineLabel') or s.get('engine'))}) · Zirve +%{float(s.get('peakPct') or 0):.2f}")
                    tg_send_html("\n".join(lines))
            if changed:
                _save_state()
        except Exception as err:
            LAST_ERROR = f"Rapor hatasi: {err}"
        time.sleep(30)


def poll_snapshot_once(bootstrap_only: bool = False) -> None:
    global LAST_ERROR, LATEST_SNAPSHOT
    if not WEB_SNAPSHOT_URL:
        return
    try:
        data = _http_json(WEB_SNAPSHOT_URL, timeout=12.0)
        if not isinstance(data, dict):
            return
        LATEST_SNAPSHOT = data
        sigs = data.get("signals")
        trades = data.get("trades")
        pulse_alerts = (data.get("marketDirection") or {}).get("recentPulseAlerts") if isinstance(data.get("marketDirection"), dict) else None
        news = data.get("news")
        changed = False
        if isinstance(sigs, list) and process_selected_signals(sigs, bootstrap_only):
            changed = True
        if isinstance(sigs, list) and process_coin_five_alerts(sigs, bootstrap_only):
            changed = True
        if isinstance(trades, list) and process_closed_trades(trades, bootstrap_only):
            changed = True
        if isinstance(trades, list) and process_opened_trades(trades, bootstrap_only):
            changed = True
        if isinstance(pulse_alerts, list) and process_market_pulse(pulse_alerts, bootstrap_only):
            changed = True
        if isinstance(news, list) and process_binance_news(news, bootstrap_only):
            changed = True
        if changed:
            _save_state()
        LAST_ERROR = ""
    except Exception as err:
        LAST_ERROR = f"Snapshot okuma: {err}"


def watcher_loop() -> None:
    _load_state()
    poll_snapshot_once(bootstrap_only=True)
    while True:
        poll_snapshot_once(bootstrap_only=False)
        time.sleep(POLL_INTERVAL_SEC)


def telegram_command_loop() -> None:
    if not BOT_TOKEN:
        return
    offset = 0
    active_list_text = "Gunun Kazanani (21:00 TR), Kapanan Islemler (TP/SL/Manuel), Acilan Islemler, Ayni Coinden 5 Sinyal, Saatlik 24s En Yuksekler, 23:00 TR TOP 24, Piyasa Nabzi, Binance Haber/Listeleme, Stratejiler (0-7 dk Ani Pump, Pump Alert [Binance 5m], 15 dk Hacimli Kirilim, ATL Kirilimi, ATH Kirilimi, 4s MA200 2-Mum, Anormal Volatilite, Yapay Zeka (AI), Tum Borsalar Capraz, Big Pumps (Tum Coinler), Buyume & DCA (5/13/34%), 1.5% Price Ticker, ADX Trend Gucu, Binance Futures RSI (80+/20-))"
    while True:
        try:
            url = f"https://api.telegram.org/bot{BOT_TOKEN}/getUpdates?timeout=25&offset={offset}"
            res = _http_json(url, timeout=32.0)
            if isinstance(res, dict) and res.get("ok"):
                for upd in res.get("result", []):
                    offset = max(offset, int(upd.get("update_id", 0)) + 1)
                    msg = upd.get("message") or upd.get("channel_post") or {}
                    chat = msg.get("chat") or {}
                    cid = str(chat.get("id") or "").strip()
                    text = str(msg.get("text") or "").strip()
                    if cid and cid not in SUBSCRIBED_CHATS:
                        SUBSCRIBED_CHATS.add(cid)
                        _save_state()
                    cmd = text.split()[0].split("@")[0].lower() if text else ""
                    if cmd in ("/start", "/test", "/durum"):
                        tg_send_html(
                            f"⚡ <b>Seçmeli Telegram Bildirim Botu Aktif ({FILTER_MODE})</b>\n"
                            f"• Yalnızca Seçili Maddeler: <b>{_escape_html(active_list_text)}</b>\n"
                            f"• Gönderilen Toplam Mesaj: {TG_SENT_COUNT}\n"
                            f"• Komutlar: /durum · /test · /kazanan",
                            explicit_chat_id=cid or None,
                        )
                    elif cmd == "/kazanan":
                        tg_send_html(build_daily_winner_html(), explicit_chat_id=cid or None)
        except Exception:
            time.sleep(5.0)


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        payload = {
            "ok": True,
            "mode": FILTER_MODE,
            "activeNotifications": ["Gunun Kazanani (21:00 TR)","Kapanan Islemler (TP/SL/Manuel)","Acilan Islemler","Ayni Coinden 5 Sinyal","Saatlik 24s En Yuksekler","23:00 TR TOP 24","Piyasa Nabzi","Binance Haber/Listeleme","Stratejiler (0-7 dk Ani Pump, Pump Alert [Binance 5m], 15 dk Hacimli Kirilim, ATL Kirilimi, ATH Kirilimi, 4s MA200 2-Mum, Anormal Volatilite, Yapay Zeka (AI), Tum Borsalar Capraz, Big Pumps (Tum Coinler), Buyume & DCA (5/13/34%), 1.5% Price Ticker, ADX Trend Gucu, Binance Futures RSI (80+/20-))"],
            "allowedSignalEngines": sorted(list(ALLOWED_SIGNAL_ENGINES)),
            "tgSentCount": TG_SENT_COUNT,
            "uptimeSec": int(time.time() - BOT_STARTED_AT),
            "lastError": LAST_ERROR,
        }
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        return


def main() -> None:
    threading.Thread(target=watcher_loop, daemon=True).start()
    threading.Thread(target=scheduled_reports_loop, daemon=True).start()
    threading.Thread(target=telegram_command_loop, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), HealthHandler)
    print(f"[SelectiveTelegramBot] Port {PORT} uzerinde aktif. Mod={FILTER_MODE}")
    server.serve_forever()


if __name__ == "__main__":
    main()
