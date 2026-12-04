# ==============================================================================
# CRYPTO RADAR - SADECE DEV HACIM PATLAMALARI (+%2300 VE USTU) TELEGRAM BOTU
# Uretim: 18:46:29 · Üretim #2
# Mod: YALNIZCA +%2300 VE UZERI 5DK HACIM PATLAMALARI
# Aktif Maddeler: Dev Hacim Patlamalari (+%2300 ve Ustu)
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
FILTER_MODE = "HIGH_VOL_2300"
NOTIFY_HIGH_VOL_2300 = True
MIN_VOLUME_SPIKE_PCT = 2300
NOTIFY_DAILY_WINNER = False
NOTIFY_HOURLY_GAINERS = False
NOTIFY_TOP24_SUMMARY = False
NOTIFY_TRADE_CLOSED = False
NOTIFY_TRADE_OPENED = False
NOTIFY_COIN_FIVE_ALERT = False
NOTIFY_MARKET_PULSE = False
NOTIFY_BINANCE_NEWS = False
NOTIFY_SIGNALS_ENABLED = False
ALLOWED_SIGNAL_ENGINES: Set[str] = set([])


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
SEEN_HIGH_VOL_KEYS: Set[str] = set()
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
            ("seenHighVol", SEEN_HIGH_VOL_KEYS),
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
                "seenHighVol": list(SEEN_HIGH_VOL_KEYS)[-4000:],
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


# --- MODUL: DEV HACIM PATLAMALARI (+%2300 VE USTU) ---
def _extract_high_vol_2300_candidates(high_vol_list: Any, signals_list: Any) -> List[Dict[str, Any]]:
    merged: Dict[str, Dict[str, Any]] = {}
    if isinstance(high_vol_list, list):
        for item in high_vol_list:
            if not isinstance(item, dict):
                continue
            vol_pct = float(item.get("volPct") or 0)
            if vol_pct < MIN_VOLUME_SPIKE_PCT:
                continue
            sym = str(item.get("symbol") or "").upper()
            if not sym:
                continue
            merged[sym] = item

    if isinstance(signals_list, list):
        for sig in signals_list:
            if not isinstance(sig, dict) or sig.get("engine") != "PUMP_ALERT":
                continue
            m = sig.get("pumpAlertMeta")
            if not isinstance(m, dict):
                continue
            vol_pct = float(m.get("volPct") or 0)
            if vol_pct < MIN_VOLUME_SPIKE_PCT:
                continue
            sym = str(sig.get("symbol") or "").upper()
            if not sym:
                continue
            created_at = float(sig.get("createdAt") or 0)
            prev = merged.get(sym)
            if prev and float(prev.get("lockedAt") or 0) >= created_at:
                continue
            base = str(sig.get("base") or sym.replace("USDT", ""))
            merged[sym] = {
                "base": base,
                "symbol": sym,
                "refPrice": float(m.get("refPrice") or sig.get("entryPrice") or 0),
                "curPrice": float(m.get("curPrice") or sig.get("currentPrice") or 0),
                "livePrice": float(sig.get("currentPrice") or m.get("curPrice") or 0),
                "pct": float(m.get("pct") or sig.get("changePct") or 0),
                "volumeInt": int(m.get("volumeInt") or 0),
                "volPct": int(round(vol_pct)),
                "volDiff": int(m.get("volDiff") or 0),
                "alertCount": int(sig.get("alertCount") or 1),
                "timeStr": str(m.get("timeStr") or ""),
                "tradeUrl": str(m.get("tradeUrl") or f"https://www.binance.com/en/trade/{base}_USDT"),
                "hashtag": str(m.get("hashtag") or ("$" + base + " #" + base)),
                "lockedAt": int(created_at),
                "lastSignalId": str(sig.get("id") or ""),
            }

    items = list(merged.values())
    items.sort(key=lambda x: float(x.get("lockedAt") or 0))
    return items


def format_high_vol_2300_html(item: Dict[str, Any]) -> str:
    base = str(item.get("base") or "")
    pct = float(item.get("pct") or 0)
    vol_pct = int(item.get("volPct") or 0)
    vol_diff = int(item.get("volDiff") or 0)
    alert_count = int(item.get("alertCount") or 1)
    count_badge = f" [{alert_count}x]" if alert_count > 1 else ""
    vol_line = f"Volume increased by {vol_diff} ⬆️" if vol_diff >= 0 else f"Volume decreased by {abs(vol_diff)} ⬇️"
    return (
        f"📊 <b>DEV HACİM PATLAMASI (+2300%+)</b>\n"
        f"🚀 Pump - <b>{_escape_html(base)}/USDT</b> [Binance]{count_badge}\n"
        f"💰 Price: {_escape_html(_fmt_price(float(item.get('refPrice') or 0)))} ➡️ {_escape_html(_fmt_price(float(item.get('curPrice') or 0)))} ({pct:+.1f}%)\n"
        f"📊 Volume: {int(item.get('volumeInt') or 0)} (<b>{vol_pct:+d} %</b>)\n"
        f"{_escape_html(vol_line)}\n"
        f"Time: {_escape_html(item.get('timeStr') or '')} 🕒\n\n"
        f"🔗 <a href=\"{_escape_html(item.get('tradeUrl') or '')}\">Pair on Binance.</a>\n\n"
        f"{_escape_html(item.get('hashtag') or ('$' + base + ' #' + base))}"
    )


def build_latest_high_vol_summary_html() -> str:
    items = _extract_high_vol_2300_candidates(
        LATEST_SNAPSHOT.get("highVolPumpAlerts"),
        LATEST_SNAPSHOT.get("signals"),
    )
    if not items:
        return "📊 Henüz +%2300 ve üzeri 5dk hacim patlaması kaydı yok."
    recent = list(reversed(items))[:10]
    lines = [f"📊 <b>DEV HACİM PATLAMALARI (+%2300 VE ÜSTÜ · Son {len(recent)})</b>\n"]
    for idx, it in enumerate(recent, 1):
        lines.append(
            f"{idx}. 🚀 <b>#{_escape_html(it.get('base') or '')}</b> · Fiyat {float(it.get('pct') or 0):+.1f}% · "
            f"Hacim <b>+{int(it.get('volPct') or 0)} %</b> (Vol: {int(it.get('volumeInt') or 0)})"
        )
    return "\n".join(lines)


def process_high_vol_2300(high_vol_list: Any, signals_list: Any, bootstrap_only: bool) -> bool:
    added = False
    candidates = _extract_high_vol_2300_candidates(high_vol_list, signals_list)
    for item in candidates:
        sym = str(item.get("symbol") or "").upper()
        sid = str(item.get("lastSignalId") or "")
        locked_at = int(item.get("lockedAt") or 0)
        vol_pct = int(item.get("volPct") or 0)
        dedup_key = sid if sid else f"{sym}:{locked_at}:{vol_pct}"
        with STATE_LOCK:
            if dedup_key in SEEN_HIGH_VOL_KEYS:
                continue
            already_sent_by_pump_alert = (
                NOTIFY_SIGNALS_ENABLED
                and ("PUMP_ALERT" in ALLOWED_SIGNAL_ENGINES)
                and bool(sid)
                and (sid in SEEN_SIGNAL_IDS)
            )
            SEEN_HIGH_VOL_KEYS.add(dedup_key)
            added = True
        if bootstrap_only or already_sent_by_pump_alert:
            continue
        html = format_high_vol_2300_html(item)
        if WEB_BASE_URL and sym:
            try:
                png = _http_bytes(f"{WEB_BASE_URL}/api/pump-alert/chart?symbol={urllib.parse.quote(sym)}", timeout=10.0)
                tg_send_photo_bytes(png, html)
                continue
            except Exception:
                pass
        tg_send_html(html)
    return added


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
        high_vol_alerts = data.get("highVolPumpAlerts")
        trades = data.get("trades")
        pulse_alerts = (data.get("marketDirection") or {}).get("recentPulseAlerts") if isinstance(data.get("marketDirection"), dict) else None
        news = data.get("news")
        changed = False
        if process_high_vol_2300(high_vol_alerts, sigs, bootstrap_only):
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
    active_list_text = "Dev Hacim Patlamalari (+%2300 ve Ustu)"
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
                            f"• Komutlar: /durum · /test · /devhacim",
                            explicit_chat_id=cid or None,
                        )
                    elif cmd == "/devhacim":
                        tg_send_html(build_latest_high_vol_summary_html(), explicit_chat_id=cid or None)
        except Exception:
            time.sleep(5.0)


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        payload = {
            "ok": True,
            "mode": FILTER_MODE,
            "activeNotifications": ["Dev Hacim Patlamalari (+%2300 ve Ustu)"],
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
    
    threading.Thread(target=telegram_command_loop, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), HealthHandler)
    print(f"[SelectiveTelegramBot] Port {PORT} uzerinde aktif. Mod={FILTER_MODE}")
    server.serve_forever()


if __name__ == "__main__":
    main()
