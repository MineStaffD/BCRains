import os
import gc
import json
import time
import uuid
import shutil
import signal
import hashlib
import asyncio
import logging
import threading
import subprocess
from datetime import datetime
import requests
from flask import Flask, jsonify, request, Response
from stealth import apply_stealth

# ==================== НАСТРОЙКИ ====================
WORKER_WEBHOOK_URL = os.getenv("WORKER_WEBHOOK_URL", "https://mybcbot.minestaffd.workers.dev/ws-event")
PORT = int(os.getenv("PORT", 8080))
APP_URL = os.getenv("APP_URL") or os.getenv("PUBLIC_URL") or f"http://127.0.0.1:{PORT}"
USER_DATA_DIR = "/tmp/render_chrome_profile"

CODE_VERSION = "2026.12.30-cf18"
HOME_URL = "https://bandit.camp"
LOAD_TIMEOUT = 45000
SILENCE_LIMIT = 150
CF_BUDGET = int(os.getenv("CF_BUDGET", "120"))
MAX_SILENT_RELOADS = 3
MAX_RSS_MB = int(os.getenv("MAX_RSS_MB", "0"))
RESTART_AFTER_RAIN = os.getenv("RESTART_AFTER_RAIN", "1").lower() not in ("0", "false", "no")
RAIN_RESTART_DELAY = 15
STATE_FILE = "/tmp/bc_rain_state.json"
DEFAULT_RAIN_DURATION = 180

class RestartRequested(Exception):
    pass

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    datefmt='%H:%M:%S'
)
log = logging.getLogger("BC-Sniffer")
logging.getLogger('werkzeug').setLevel(logging.ERROR)

# ==================== СОСТОЯНИЕ И МЕТРИКИ ====================
START_TIME = time.time()

RAIN_STATE = {
    "active": False,
    "status": "Inactive",
    "amount": 0.0,
    "startedAt": None,
    "duration": 180,
    "manualOverride": False,
    "serverTime": int(time.time() * 1000)
}

METRICS = {
    "ws_connected": False,
    "ws_url": "Нет подключения",
    "ws_frames_total": 0,
    "last_frame_time": 0,
    "last_rain_time": "Еще не было",
    "last_rain_amount": 0.0,
    "browser_restarts": 0,
    "page_reloads": 0,
    "silent_reloads": 0,
    "sessions_total": 0,
    "cf_detected": False,
    "cf_bypass_active": False,
    "cf_last_state": {},
    "page_title": "Инициализация...",
    "last_error": "Нет",
    # диагностика игрового сокета
    "game_ws_url": "Нет подключения",
    "game_frames_total": 0,
    "last_game_frame_time": 0,
    "last_any_frame_time": 0,
    "sockets": {},
    "foreign_ws_time": 0,
    "rain_resumed": False
}

_cf_task = None
_restart_deadline = None
_seen_frames = {}
FRAME_DEDUP_TTL = 8
state_lock = threading.Lock()

# В Docker headless Chromium капчу не проходит, а Firefox не стартует (таймаут 180с).
# Основной режим — headed Chromium под Xvfb (виртуальный дисплей из образа Playwright).
BROWSER_MODE = {"engine": "chromium", "headless": "headed"}

# Порядок стратегий при провалах капчи
BROWSER_STRATEGIES = [
    ("chromium", "headed"),   # headed под Xvfb — основной
    ("chromium", "new"),      # --headless=new, если Xvfb недоступен
    ("chromium", "classic"),  # классический headless
]

def parse_scrap(val):
    try:
        f = float(val)
        if f <= 0:
            return 0.0
        if isinstance(val, float) and (val % 1 != 0):
            return round(f, 2)
        return round(f / 100.0, 2)
    except Exception:
        return 0.0

def is_cf_socket(url):
    u = (url or "").lower()
    return any(x in u for x in ("challenges.cloudflare.com", "turnstile", "challenge-platform"))

GAME_WS_HINT = "api.bandit.camp"

def is_game_socket(url):
    """Игровой сокет bandit.camp. Intercom/аналитика — посторонний шум."""
    return GAME_WS_HINT in (url or "").lower()

def register_socket(url):
    """Регистрирует сокет в диагностике (ограничено 25 записями)."""
    with state_lock:
        info = METRICS["sockets"].get(url)
        if info is None:
            if len(METRICS["sockets"]) >= 25:
                METRICS["sockets"].pop(next(iter(METRICS["sockets"])), None)
            info = {"frames": 0, "rain_events": 0, "connected_at": int(time.time()), "last_frame": None}
            METRICS["sockets"][url] = info
        return info

# ==================== FLASK API ====================
app = Flask(__name__)

@app.route('/status', methods=['GET'])
def get_status():
    with state_lock:
        data = dict(RAIN_STATE)
        data["serverTime"] = int(time.time() * 1000)
    resp = jsonify(data)
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return resp, 200

@app.route('/info', methods=['GET'])
def get_info():
    """Полная диагностика для Telegram бота"""
    with state_lock:
        now = time.time()
        uptime_sec = int(now - START_TIME)
        hours, rem = divmod(uptime_sec, 3600)
        minutes, seconds = divmod(rem, 60)
        uptime_str = f"{hours}ч {minutes}м {seconds}с"

        last_frame_ago = round(now - METRICS["last_frame_time"], 1) if METRICS["last_frame_time"] > 0 else -1
        last_game_ago = round(now - METRICS["last_game_frame_time"], 1) if METRICS["last_game_frame_time"] > 0 else -1

        sockets = []
        for url, info in METRICS["sockets"].items():
            sockets.append({
                "url": url,
                "frames": info["frames"],
                "rain_events": info["rain_events"],
                "last_frame_ago_sec": round(now - info["last_frame"], 1) if info["last_frame"] else -1,
                "is_cloudflare": is_cf_socket(url)
            })
        sockets.sort(key=lambda s: s["frames"], reverse=True)

        diag = {
            "code_version": CODE_VERSION,
            "uptime": uptime_str,
            "uptime_seconds": uptime_sec,
            "ws_connected": METRICS["ws_connected"],
            "ws_url": METRICS["ws_url"],
            "ws_frames_total": METRICS["ws_frames_total"],
            "last_frame_ago_sec": last_frame_ago,
            "game_ws_url": METRICS["game_ws_url"],
            "game_frames_total": METRICS["game_frames_total"],
            "last_game_frame_ago_sec": last_game_ago,
            "sockets": sockets,
            "cf_detected": METRICS["cf_detected"],
            "cf_last_state": METRICS["cf_last_state"],
            "page_title": METRICS["page_title"],
            "browser_restarts": METRICS["browser_restarts"],
            "page_reloads": METRICS["page_reloads"],
            "silent_reloads": METRICS["silent_reloads"],
            "sessions_total": METRICS["sessions_total"],
            "last_error": METRICS["last_error"],
            "rain_active": RAIN_STATE["active"],
            "rain_amount": RAIN_STATE["amount"],
            "last_rain_time": METRICS["last_rain_time"],
            "last_rain_amount": METRICS["last_rain_amount"],
            "manual_override": RAIN_STATE["manualOverride"]
        }
    return jsonify(diag), 200

@app.route('/set-status', methods=['POST'])
def set_status():
    try:
        body = request.get_json(force=True, silent=True) or {}
    except Exception:
        body = {}

    with state_lock:
        if body.get("reset"):
            RAIN_STATE["manualOverride"] = False
            RAIN_STATE["active"] = False
            RAIN_STATE["status"] = "Inactive"
            log.info("[API] Сброс ручного режима.")
        elif "active" in body:
            is_active = bool(body["active"])
            RAIN_STATE["manualOverride"] = True
            RAIN_STATE["active"] = is_active
            RAIN_STATE["status"] = "Active" if is_active else "Finished"
            if is_active:
                RAIN_STATE["startedAt"] = int(time.time() * 1000)
                RAIN_STATE["amount"] = float(body.get("amount", 20.0))
            log.info(f"[API] Ручной режим: active={is_active}")

        data = dict(RAIN_STATE)

    return jsonify({"status": "ok", "success": True, "active": data.get("active")}), 200

@app.route('/', methods=['GET'])
def index():
    """Корень: cron-пинг Render бьёт сюда, без него отдавался 404."""
    with state_lock:
        data = {
            "status": "ok",
            "service": "bc-sniffer",
            "code_version": CODE_VERSION,
            "ws_connected": METRICS["ws_connected"],
            "ws_url": METRICS["ws_url"],
            "page_title": METRICS["page_title"],
            "cf_detected": METRICS["cf_detected"],
            "rain_active": RAIN_STATE["active"],
        }
    return jsonify(data), 200

@app.route('/health', methods=['GET'])
def health():
    return jsonify({"status": "ok"}), 200

@app.route('/diag/shot', methods=['GET'])
def diag_shot():
    try:
        with open('/tmp/cf_debug.png', 'rb') as f:
            data = f.read()
        return Response(data, mimetype='image/png', headers={'Cache-Control': 'no-cache'})
    except Exception:
        return jsonify({"error": "нет скриншота"}), 404

@app.route('/diag/html', methods=['GET'])
def diag_html():
    try:
        with open('/tmp/cf_debug.html', 'r', encoding='utf-8', errors='ignore') as f:
            data = f.read()
        return Response(data, mimetype='text/html', headers={'Cache-Control': 'no-cache'})
    except Exception:
        return jsonify({"error": "нет html"}), 404

def run_flask():
    app.run(host='0.0.0.0', port=PORT, debug=False, use_reloader=False, threaded=True)

def keep_alive_worker():
    time.sleep(30)
    while True:
        try:
            requests.get(f"{APP_URL}/health", timeout=10)
        except Exception:
            pass
        time.sleep(120)

# ==================== ОТПРАВКА В WORKER ====================
def send_to_worker(event_name, data):
    def _send():
        try:
            headers = {"User-Agent": "Mozilla/5.0", "Content-Type": "application/json"}
            payload = {"event": event_name, "data": data, "timestamp": int(time.time() * 1000)}
            resp = requests.post(WORKER_WEBHOOK_URL, json=payload, headers=headers, timeout=10)
            log.info(f"[Worker] Отправлен '{event_name}' -> HTTP {resp.status_code}")
        except Exception as e:
            log.error(f"[Worker] Ошибка отправки вебхука: {e}")
    threading.Thread(target=_send, daemon=True).start()

# ==================== ОБРАБОТЧИКИ РЕЙНА ====================
def _to_ms(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        try:
            value = float(s.replace(",", "."))
        except Exception:
            try:
                return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() * 1000)
            except Exception:
                return None
    if isinstance(value, (int, float)):
        v = float(value)
        if v <= 0:
            return None
        if v >= 1e11:
            return int(v)
        if v >= 1e9:
            return int(v * 1000)
    return None

def _event_time_ms(data):
    if not isinstance(data, dict):
        return None
    for key in ("startedAt", "started_at", "startTime", "start_time", "createdAt", "created_at",
                "timestamp", "time", "date", "at"):
        if key in data:
            t = _to_ms(data.get(key))
            if t:
                return t
    for key in ("rain", "data", "meta"):
        nested = data.get(key)
        if isinstance(nested, dict):
            t = _event_time_ms(nested)
            if t:
                return t
    return None

def _save_rain_state_locked():
    try:
        if not RAIN_STATE["active"]:
            if os.path.exists(STATE_FILE):
                os.remove(STATE_FILE)
            return
        payload = {
            "active": True,
            "amount": RAIN_STATE["amount"],
            "startedAt": RAIN_STATE["startedAt"],
            "duration": RAIN_STATE["duration"],
        }
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        os.replace(tmp, STATE_FILE)
    except Exception:
        pass

def restore_rain_state():
    try:
        if not os.path.isfile(STATE_FILE):
            return
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return
    now_ms = int(time.time() * 1000)
    started = int(data.get("startedAt") or 0)
    duration = int(data.get("duration") or DEFAULT_RAIN_DURATION)
    if data.get("active") and started and now_ms < started + duration * 1000:
        remaining = int((started + duration * 1000 - now_ms) / 1000)
        with state_lock:
            RAIN_STATE["active"] = True
            RAIN_STATE["status"] = "Active"
            RAIN_STATE["amount"] = float(data.get("amount") or 0)
            RAIN_STATE["duration"] = duration
            RAIN_STATE["startedAt"] = started
            METRICS["rain_resumed"] = True
            METRICS["last_rain_amount"] = RAIN_STATE["amount"]
        log.info(f"🌧 [State] Восстановлен идущий рейн: ${RAIN_STATE['amount']:.2f}, осталось {remaining}с")
    else:
        try:
            os.remove(STATE_FILE)
        except Exception:
            pass

def _schedule_restart_after_rain():
    global _restart_deadline
    if RESTART_AFTER_RAIN:
        _restart_deadline = time.time() + RAIN_RESTART_DELAY
        log.info(f"[Restart] Перезапуск браузера через {RAIN_RESTART_DELAY}с после рейна.")

def _cancel_rain_restart():
    global _restart_deadline
    _restart_deadline = None

def handle_rain_start(data, inferred=False):
    if not isinstance(data, dict):
        data = {}
    now_ms = int(time.time() * 1000)
    raw_val = data.get("value")
    if raw_val is None:
        raw_val = data.get("amount", 0)
    if not raw_val:
        for key in ("total", "sum", "pot", "bank"):
            if data.get(key):
                raw_val = data.get(key)
                break
    amount = parse_scrap(raw_val)

    try:
        raw_dur = float(data.get("duration", data.get("durationMs", data.get("duration_ms", DEFAULT_RAIN_DURATION * 1000))))
    except Exception:
        raw_dur = float(DEFAULT_RAIN_DURATION * 1000)
    duration = int(raw_dur / 1000) if raw_dur > 1000 else int(raw_dur)
    if duration <= 0:
        duration = DEFAULT_RAIN_DURATION
    duration = max(30, min(duration, 1800))

    started_ms = _event_time_ms(data) or now_ms
    ends = _to_ms(data.get("endsAt") or data.get("ends_at") or data.get("endTime") or data.get("end_time"))
    if ends and ends > started_ms:
        derived = int((ends - started_ms) / 1000)
        if 30 <= derived <= 1800:
            duration = derived
    elapsed = max(0.0, (now_ms - started_ms) / 1000.0)

    if elapsed > duration + 5:
        log.info(f"[WS] Пропущено старое событие рейна: начался {elapsed:.0f}с назад при длительности {duration}с.")
        return

    late = elapsed > 3
    remaining = max(1, int(round(duration - elapsed))) if late else duration

    with state_lock:
        if RAIN_STATE["manualOverride"]:
            log.info("[WS] Реальный рейн! Сброс ручного оверрайда.")
            RAIN_STATE["manualOverride"] = False
        cur_started = RAIN_STATE.get("startedAt")
        same_start = RAIN_STATE["active"] and cur_started and abs(int(cur_started) - int(started_ms)) < 5000
        same_payload = (RAIN_STATE["active"] and not late
                        and abs(RAIN_STATE["amount"] - amount) < 0.01
                        and RAIN_STATE.get("duration") == duration)
        if not inferred and (same_start or same_payload):
            duplicate = True
        else:
            duplicate = False
            RAIN_STATE["active"] = True
            RAIN_STATE["status"] = "Active"
            RAIN_STATE["amount"] = amount
            RAIN_STATE["duration"] = duration
            RAIN_STATE["startedAt"] = started_ms
            METRICS["last_rain_time"] = datetime.now().strftime("%H:%M:%S")
            METRICS["last_rain_amount"] = amount
            _save_rain_state_locked()

    if duplicate:
        return
    _cancel_rain_restart()
    if inferred:
        log.info(f"🌧 [WS] РЕЙН ПОДХВАЧЕН: сумма ${amount:.2f} | длительность {duration}с")
        send_to_worker("start", {"amount": amount, "duration": duration})
    elif late:
        log.info(f"🌧 [WS] РЕЙН УЖЕ ИДЁТ! Сумма: ${amount:.2f} | длительность {duration}с, осталось {remaining}с")
        send_to_worker("start", {"amount": amount, "duration": remaining})
    else:
        log.info(f"🌧 [WS] НАЧАЛСЯ РЕЙН! Сумма: ${amount:.2f} | Длительность: {duration}с")
        send_to_worker("start", {"amount": amount, "duration": duration})

def handle_rain_tip(data):
    if not isinstance(data, dict):
        data = {}
    raw_tip = data.get("value")
    if raw_tip is None:
        raw_tip = data.get("amount", 0)
    if not raw_tip:
        for key in ("tip", "tipAmount", "tip_amount"):
            if data.get(key):
                raw_tip = data.get(key)
                break
    tip_amount = parse_scrap(raw_tip)
    ts = _event_time_ms(data)
    now_ms = int(time.time() * 1000)
    if ts and now_ms - ts > 15 * 60 * 1000:
        log.info("[WS] Пропущено старое событие доната.")
        return
    with state_lock:
        active = RAIN_STATE["active"]
    if not active:
        started_ms = ts or now_ms
        with state_lock:
            RAIN_STATE["active"] = True
            RAIN_STATE["status"] = "Active"
            RAIN_STATE["amount"] = round(tip_amount, 2)
            RAIN_STATE["duration"] = DEFAULT_RAIN_DURATION
            RAIN_STATE["startedAt"] = int(started_ms)
            METRICS["last_rain_time"] = datetime.now().strftime("%H:%M:%S")
            METRICS["last_rain_amount"] = RAIN_STATE["amount"]
            _save_rain_state_locked()
        _cancel_rain_restart()
        log.info(f"🌧 [WS] РЕЙН УЖЕ ШЁЛ — подхвачен по донату ${tip_amount:.2f}")
        send_to_worker("start", {"amount": round(tip_amount, 2), "duration": DEFAULT_RAIN_DURATION})
        return
    with state_lock:
        if not RAIN_STATE["active"]:
            return
        RAIN_STATE["amount"] = round(RAIN_STATE["amount"] + tip_amount, 2)
        total = RAIN_STATE["amount"]
        METRICS["last_rain_amount"] = total
        _save_rain_state_locked()

    log.info(f"💸 [WS] ДОНАТ В РЕЙН! +${tip_amount:.2f} (Банк: ${total:.2f})")
    send_to_worker("tip", {"amount": total, "tip": tip_amount})

def handle_rain_finish():
    with state_lock:
        if not RAIN_STATE["active"]:
            return
        RAIN_STATE["active"] = False
        RAIN_STATE["status"] = "Finished"
        final_amount = RAIN_STATE["amount"]
        _save_rain_state_locked()

    _schedule_restart_after_rain()
    log.info("🔴 [WS] РЕЙН ОКОНЧЕН!")
    send_to_worker("finish", {"amount": final_amount})

# ==================== ПАРСЕР WEBSOCKET ====================
def _collect_events(obj, out, depth=0):
    """Собирает пары (event, data) из кадра любого формата. Только события с 'rain'."""
    if depth > 6 or obj is None:
        return

    if isinstance(obj, str):
        s = obj.strip()
        if s[:1] in ("[", "{"):
            try:
                _collect_events(json.loads(s), out, depth + 1)
            except Exception:
                pass
        return

    if isinstance(obj, list):
        if obj and isinstance(obj[0], str) and "rain" in obj[0].lower():
            out.append((obj[0].strip(), obj[1] if len(obj) > 1 and isinstance(obj[1], dict) else {}))
            return
        # SignalR-вариант: [invocationIdOrSeq, "chat.rain", {...}]
        if len(obj) > 2 and isinstance(obj[1], str) and "rain" in obj[1].lower():
            out.append((obj[1].strip(), obj[2] if isinstance(obj[2], dict) else {}))
            return
        for item in obj:
            _collect_events(item, out, depth + 1)
        return

    if isinstance(obj, dict):
        ev = obj.get("event")
        if not isinstance(ev, str):
            ev = obj.get("target")
        if isinstance(ev, str) and "rain" in ev.lower():
            data = obj.get("data")
            if not isinstance(data, dict):
                args = obj.get("arguments")
                if isinstance(args, dict):
                    data = args
                elif isinstance(args, list) and len(args) == 1 and isinstance(args[0], dict):
                    data = args[0]
            out.append((ev.strip(), data if isinstance(data, dict) else {}))
            return
        for key in ("a", "messages", "msg", "data", "event", "arguments", "payload", "result"):
            if key in obj:
                _collect_events(obj[key], out, depth + 1)

def parse_ws_payload(payload):
    """Возвращает список найденных событий [ (name, data), ... ]"""
    out = []
    text = payload
    if text.startswith("a["):
        text = text[1:]
    try:
        obj = json.loads(text)
    except Exception:
        return out
    _collect_events(obj, out)
    return out

def _is_duplicate_frame(payload):
    now = time.time()
    key = hashlib.sha1(payload.encode("utf-8", "ignore")).hexdigest()
    for k, ts in list(_seen_frames.items()):
        if now - ts > FRAME_DEDUP_TTL:
            _seen_frames.pop(k, None)
    if key in _seen_frames:
        return True
    if len(_seen_frames) > 200:
        _seen_frames.clear()
    _seen_frames[key] = now
    return False

def handle_ws_frame(payload, ws_url):
    """Разбирает кадр и применяет найденные рейн-события. Возвращает количество."""
    if _is_duplicate_frame(payload):
        return 0
    events = parse_ws_payload(payload)
    hits = 0
    for name, data in events:
        lowered = name.lower()
        if lowered in ("chat.rain", "chat.rain.start", "chat.rain.started",
                       "rain.start", "rain.started",
                       "chat.rain.state", "chat.rain.status", "chat.rain.current",
                       "rain.state", "rain.status", "rain.current"):
            if data.get("active") is False or data.get("isActive") is False:
                continue
            handle_rain_start(data)
        elif lowered in ("chat.rain.tip", "chat.rain.tipped", "chat.rain.added",
                         "rain.tip", "rain.tipped", "rain.added"):
            handle_rain_tip(data)
        elif lowered in ("chat.rain.finished", "chat.rain.finish", "chat.rain.end",
                         "chat.rain.ended", "chat.rain.stop", "chat.rain.stopped",
                         "rain.finish", "rain.finished", "rain.end", "rain.ended",
                         "rain.stop", "rain.stopped"):
            handle_rain_finish()
        else:
            continue
        hits += 1

    if hits and ws_url:
        with state_lock:
            sock = METRICS["sockets"].get(ws_url)
            if sock:
                sock["rain_events"] += hits
            METRICS["game_ws_url"] = ws_url
            METRICS["game_frames_total"] += hits
            METRICS["last_game_frame_time"] = time.time()
    return hits

# ==================== ПРЕДОХРАНИТЕЛЬ ====================
async def watchdog_loop():
    while True:
        await asyncio.sleep(2)
        finished_amount = None
        with state_lock:
            if RAIN_STATE["active"] and not RAIN_STATE["manualOverride"]:
                started = RAIN_STATE.get("startedAt")
                duration = RAIN_STATE.get("duration", 180)
                if started:
                    elapsed = (time.time() * 1000 - started) / 1000.0
                    prev = METRICS["last_game_frame_time"]
                    live = (time.time() - prev) < 60 if prev > 0 else False
                    grace = (duration + 30) if live else (duration + 10)
                    if elapsed > grace:
                        log.warning(f"[Watchdog] Время вышло ({elapsed:.0f}с > {grace:.0f}с). Завершаем.")
                        RAIN_STATE["active"] = False
                        RAIN_STATE["status"] = "Finished"
                        finished_amount = RAIN_STATE["amount"]
                        _save_rain_state_locked()
        if finished_amount is not None:
            _schedule_restart_after_rain()
            send_to_worker("finish", {"amount": finished_amount})

# ==================== ОБХОД CLOUDFLARE ====================
TURNSTILE_SELECTORS = (
    'label.ctp-checkbox-label',
    'input[type="checkbox"]',
    '#challenge-stage input',
    '.cb-lb input',
    'div[role="checkbox"]',
    'text=Verify you are human',
)

CF_TITLE_MARKERS = (
    "just a moment",
    "attention required",
    "you have been blocked",
    "checking your browser",
    "performing security verification",
    "security verification",
    "verify you are human",
    "один момент",
    "подождите",
    "проверка безопасности",
    "доступ ограничен",
)

BODY_MARKERS = (
    "verify you are human",
    "performing security verification",
    "verifying you are human",
    "security service to protect against malicious bots",
    "проверьте, что вы человек",
    "проверка безопасности",
)

CF_PASS_MARKERS = (
    "verification successful",
    "verify success",
    "success! you are human",
)

WIDGET_FRAME_HINTS = ("challenges.cloudflare.com", "challenge-platform", "turnstile", "cdn-cgi")

async def _page_body_text(page, limit=3000):
    try:
        return await asyncio.wait_for(
            page.evaluate(
                "(document.body ? (document.body.innerText || '') : '').slice(0, %d)" % limit
            ),
            timeout=2,
        )
    except Exception:
        return ""

async def _page_body_challenge(page):
    body = (await _page_body_text(page)).lower()
    if any(x in body for x in CF_PASS_MARKERS):
        return False
    return any(x in body for x in BODY_MARKERS)

async def _frame_body_text(frame):
    try:
        return await asyncio.wait_for(
            frame.evaluate("document.body ? (document.body.innerText || '').slice(0, 1000) : ''"),
            timeout=0.8,
        )
    except Exception:
        return ""

async def _widget_frames(page):
    items = []
    try:
        frames = list(page.frames)
        main = page.main_frame
    except Exception:
        return items
    for frame in frames[:12]:
        if frame is main:
            continue
        furl = (frame.url or "").lower()
        hinted_url = any(x in furl for x in WIDGET_FRAME_HINTS)
        text = (await _frame_body_text(frame)).lower()
        if not hinted_url and "verify" not in text and "human" not in text:
            continue
        box = None
        try:
            el = await asyncio.wait_for(frame.frame_element(), timeout=2)
            box = await asyncio.wait_for(el.bounding_box(), timeout=1.5)
        except Exception:
            box = None
        items.append({"frame": frame, "url": furl, "text": text, "box": box})
    return items

def _pick_widget(items):
    visible = [it for it in items if it["box"] and it["box"]["width"] >= 80]
    for it in visible:
        if "verify you are human" in it["text"] or "verify" in it["text"]:
            return it
    if visible:
        visible.sort(key=lambda it: it["box"]["width"] * it["box"]["height"])
        return visible[0]
    for it in items:
        if it["box"]:
            return it
    return None

WIDGET_CLICK_JS = """
(() => {
    const found = [];
    const scan = (root) => {
        let nodes = [];
        try { nodes = root.querySelectorAll('*'); } catch (e) { return; }
        for (const el of nodes) {
            try {
                const tag = (el.tagName || '').toUpperCase();
                const role = el.getAttribute ? (el.getAttribute('role') || '') : '';
                let prio = -1;
                if (tag === 'INPUT' && ((el.type || '').toLowerCase() === 'checkbox' || !el.type)) prio = 0;
                else if (role === 'checkbox') prio = 1;
                else if (tag === 'LABEL') prio = 2;
                else if (tag === 'BUTTON') prio = 3;
                if (prio >= 0) {
                    const r = el.getBoundingClientRect();
                    if (r.width >= 8 && r.height >= 8 && r.left >= 0 && r.top >= 0) {
                        found.push({ x: r.left + r.width / 2, y: r.top + r.height / 2, tag: tag, prio: prio });
                    }
                }
                if (el.shadowRoot) scan(el.shadowRoot);
            } catch (e) {}
        }
    };
    scan(document);
    found.sort((a, b) => a.prio - b.prio || a.x - b.x || a.y - b.y);
    if (!found.length) return null;
    const br = document.body ? document.body.getBoundingClientRect() : { left: 0, top: 0 };
    return { x: found[0].x, y: found[0].y, tag: found[0].tag, bx: br.left, by: br.top };
})()
"""

PAGE_IFRAME_JS = """
(() => {
    const out = [];
    const scan = (root) => {
        let frames = [];
        try { frames = root.querySelectorAll('iframe'); } catch (e) {}
        for (const el of frames) {
            try {
                const src = ((el.getAttribute('src') || '') + ' ' + (el.src || '') + ' ' + (el.getAttribute('title') || '')).toLowerCase();
                if (!/cloudflare|turnstile|challenge|cdn-cgi/.test(src)) continue;
                const r = el.getBoundingClientRect();
                if (r.width >= 80 && r.height >= 30) {
                    out.push({ x: r.left, y: r.top, w: r.width, h: r.height });
                }
            } catch (e) {}
        }
        let all = [];
        try { all = root.querySelectorAll('*'); } catch (e) { return; }
        for (const el of all) {
            try { if (el.shadowRoot) scan(el.shadowRoot); } catch (e) {}
        }
    };
    scan(document);
    return out;
})()
"""

async def _cf_present(page):
    """Блокировка активна по признакам страницы-челленджа, а не по любому iframe Turnstile.

    Важно: после прохода CF `#challenge-stage` может остаться в DOM, а SPA уже
    работает и сокет игры подключён. Поэтому решает заголовок, а не наличие div.
    """
    try:
        with state_lock:
            ws_ok = METRICS.get("ws_connected")
        title = await asyncio.wait_for(page.title(), timeout=3)
        low = title.lower()
        if any(x in low for x in CF_TITLE_MARKERS):
            return True
        if ws_ok:
            return False
        if "/cdn-cgi/challenge-platform" in page.url or "#challenge-stage" in page.url:
            return True
        body_text = (await _page_body_text(page)).lower()
        if any(x in body_text for x in CF_PASS_MARKERS):
            return False
        if any(x in body_text for x in BODY_MARKERS):
            return True
        # Заголовок не челленджевый и не пустой — страница уже настоящая
        if title.strip():
            return False
        if await asyncio.wait_for(page.locator('#challenge-stage').count(), timeout=3) > 0:
            return True
        return False
    except Exception:
        return True

async def _cf_describe(page):
    """Диагностика: что именно видим на странице блокировки."""
    info = {"title": "?", "iframes": [], "checkbox": False, "blocked": False, "challenge_stage": False, "body_challenge": False, "pass_marker": False}
    try:
        info["title"] = await asyncio.wait_for(page.title(), timeout=3)
    except Exception:
        pass
    low = info["title"].lower()
    info["blocked"] = any(x in low for x in ("you have been blocked", "access denied", "доступ ограничен"))
    try:
        body = (await _page_body_text(page)).lower()
    except Exception:
        body = ""
    info["pass_marker"] = any(x in body for x in CF_PASS_MARKERS)
    info["body_challenge"] = (not info["pass_marker"]) and any(x in body for x in BODY_MARKERS)
    try:
        info["challenge_stage"] = await asyncio.wait_for(page.locator('#challenge-stage').count(), timeout=2) > 0
    except Exception:
        pass
    try:
        info["token"] = int(await asyncio.wait_for(page.evaluate(TOKEN_JS), timeout=1) or 0)
    except Exception:
        pass
    try:
        items = await _widget_frames(page)
    except Exception:
        items = []
    for it in items:
        box = it["box"]
        info["iframes"].append({
            "src": (it["url"] or "about:blank")[:90],
            "size": f"{int(box['width'])}x{int(box['height'])}" if box else "hidden",
            "text": (it["text"] or "").replace("\n", " ")[:50],
        })
    return info

WIDGET_CONTAINER_JS = """
(() => {
    const input = document.querySelector('input[name="cf-turnstile-response"]');
    if (!input) return null;
    let el = input.parentElement;
    for (let i = 0; i < 8 && el; i++) {
        const r = el.getBoundingClientRect();
        if (r.width >= 120 && r.width <= 520 && r.height >= 30 && r.height <= 420) {
            return { x: r.left, y: r.top, width: r.width, height: r.height };
        }
        el = el.parentElement;
    }
    return null;
})()
"""

TOKEN_JS = """
(() => {
    const el = document.querySelector('input[name="cf-turnstile-response"]');
    return el && el.value ? el.value.length : 0;
})()
"""

async def _container_widget_box(page):
    try:
        raw = await asyncio.wait_for(page.evaluate(WIDGET_CONTAINER_JS), timeout=2)
    except Exception:
        return None
    if not isinstance(raw, dict):
        return None
    box = {"x": raw["x"], "y": raw["y"], "width": raw["width"], "height": raw["height"]}
    if box["width"] >= 120 and 30 <= box["height"] <= 400:
        return box
    return None

async def _find_turnstile_box(page):
    """Координаты видимого iframe Turnstile в главном документе."""
    frames = page.locator('iframe[src*="challenges.cloudflare.com"], iframe[src*="challenge-platform"]')
    try:
        count = await asyncio.wait_for(frames.count(), timeout=2)
    except Exception:
        count = 0
    for i in range(min(count, 8)):
        try:
            box = await asyncio.wait_for(frames.nth(i).bounding_box(), timeout=1.5)
        except Exception:
            continue
        if box and box["width"] >= 90 and 35 <= box["height"] <= 260:
            return box
    try:
        raw = await asyncio.wait_for(page.evaluate(PAGE_IFRAME_JS), timeout=2)
    except Exception:
        raw = None
    if isinstance(raw, list) and raw:
        raw.sort(key=lambda it: it["w"] * it["h"])
        it = raw[0]
        return {"x": it["x"], "y": it["y"], "width": it["w"], "height": it["h"]}
    try:
        items = await _widget_frames(page)
    except Exception:
        items = []
    picked = _pick_widget(items)
    if picked and picked["box"] and picked["box"]["width"] >= 90:
        return picked["box"]
    return await _container_widget_box(page)

async def _human_click(page, x, y):
    await asyncio.wait_for(page.mouse.move(x, y, steps=8), timeout=3)
    await asyncio.sleep(0.15)
    await asyncio.wait_for(page.mouse.click(x, y), timeout=3)

async def _click_turnstile_in_frames(page):
    """Клик по виджету внутри iframe капчи: селекторы, затем shadow DOM, затем координаты."""
    try:
        items = await _widget_frames(page)
    except Exception:
        items = []
    for it in items:
        frame = it["frame"]
        for sel in TURNSTILE_SELECTORS:
            try:
                loc = frame.locator(sel)
                n = await asyncio.wait_for(loc.count(), timeout=1.5)
                if n == 0:
                    continue
                target = loc.first
                if not await asyncio.wait_for(target.is_visible(), timeout=1.5):
                    continue
                await asyncio.wait_for(target.click(timeout=1500), timeout=4)
                log.info(f"🛡 [CF] Клик по чекбоксу '{sel}' внутри iframe виджета.")
                return True
            except Exception:
                continue
        point = None
        try:
            point = await asyncio.wait_for(frame.evaluate(WIDGET_CLICK_JS), timeout=2)
        except Exception:
            point = None
        if point:
            try:
                px = point["x"] - point.get("bx", 0)
                py = point["y"] - point.get("by", 0)
                await asyncio.wait_for(
                    frame.locator('body').click(position={"x": max(1, px), "y": max(1, py)}, timeout=2000),
                    timeout=5,
                )
                log.info(f"🛡 [CF] Клик по <{point['tag']}> внутри iframe виджета.")
                return True
            except Exception:
                if it.get("box"):
                    try:
                        box = it["box"]
                        await _human_click(page, box["x"] + point["x"], box["y"] + point["y"])
                        log.info(f"🛡 [CF] Клик по координатам внутри iframe виджета ({int(box['x'] + point['x'])},{int(box['y'] + point['y'])}).")
                        return True
                    except Exception:
                        pass
        if it.get("box"):
            try:
                box = it["box"]
                await _human_click(page, box["x"] + min(30, box["width"] * 0.15), box["y"] + box["height"] / 2)
                log.info("🛡 [CF] Клик по левой части iframe виджета.")
                return True
            except Exception:
                pass
    return False

async def _bypass_cloudflare(page):
    """Обход Turnstile с разделением сценариев.

    managed-challenge без виджета решается сам за десятки секунд — его нельзя прерывать
    перезагрузкой. Если виджет есть, но не прожат — кликаем.
    """
    log.info("🛡 [CF] Попытка прожатия Cloudflare Turnstile...")
    deadline = time.time() + CF_BUDGET
    attempt = 0
    saw_widget = False

    while time.time() < deadline:
        attempt += 1

        desc = await _cf_describe(page)
        with state_lock:
            METRICS["cf_last_state"] = desc

        if desc["blocked"]:
            log.error("⛔ [CF] Это не челлендж, а блокировка IP. Клики не помогут — нужен прокси или другой IP.")
            return False

        box = None
        try:
            box = await _find_turnstile_box(page)
        except Exception:
            box = None
        with state_lock:
            METRICS["cf_last_state"] = dict(desc, box=box)

        has_widget = bool(desc["iframes"]) or desc["challenge_stage"] or bool(box)
        if has_widget and not saw_widget:
            saw_widget = True
            log.info(
                f"🛡 [CF] Виджет найден: iframes={desc['iframes']} stage={desc['challenge_stage']} "
                f"box={'да' if box else 'нет'} token={desc.get('token', 0)}"
            )
        elif not has_widget and attempt == 1:
            log.info(
                f"🛡 [CF] Виджета нет — managed-challenge, ждём авто-прожатия до {CF_BUDGET} с. "
                f"title={desc['title'][:60]!r}"
            )

        if has_widget and (attempt <= 3 or attempt % 4 == 0):
            clicked = await _click_turnstile_in_frames(page)
            if not clicked and box:
                try:
                    x = box["x"] + min(30, box["width"] * 0.2)
                    y = box["y"] + (box["height"] / 2)
                    await _human_click(page, x, y)
                    clicked = True
                    log.info(f"🛡 [CF] Координатный клик по виджету ({int(x)},{int(y)}).")
                except Exception:
                    pass
            if clicked:
                await asyncio.sleep(2.5)

        if not await _cf_present(page):
            with state_lock:
                METRICS["cf_detected"] = False
            mode = "кликом" if has_widget else "автоматически"
            log.info(f"🛡 [CF] Капча пройдена {mode} ✅ (попыток: {attempt}, прошло {int(time.time() - (deadline - CF_BUDGET))}с)")
            return True

        # Сокет игры подключился — челлендж фактически позади, даже если титул/URL отстают
        with state_lock:
            ws_ok = METRICS.get("ws_connected")
        if ws_ok:
            with state_lock:
                METRICS["cf_detected"] = False
            log.info(f"🛡 [CF] Сокет игры подключён — челлендж пройден ✅ (попыток: {attempt})")
            return True

        note = "виджет есть" if has_widget else "виджета нет"
        if note and attempt % 10 == 0:
            log.info(f"🛡 [CF] Ждём: {note}, прошло {int(time.time() - (deadline - CF_BUDGET))}с / {CF_BUDGET}с")
        # Лёгкое движение мыши, как у живого пользователя — иногда помогает Turnstile
        try:
            await page.mouse.move(250 + (attempt * 37) % 600, 200 + (attempt * 53) % 320, steps=4)
        except Exception:
            pass
        await asyncio.sleep(2)

    log.warning(f"🛡 [CF] Капча не прожата за {CF_BUDGET}с (попыток: {attempt}, виджет: {'да' if saw_widget else 'нет'}).")
    try:
        await page.screenshot(path="/tmp/cf_debug.png", timeout=5000)
        html = await page.content()
        with open("/tmp/cf_debug.html", "w", encoding="utf-8") as f:
            f.write(html)
        log.info("🛡 [CF] Диагностика сохранена: /diag/shot и /diag/html")
    except Exception:
        pass
    return False

async def bypass_cloudflare(page):
    """Единая точка входа в обход капчи.

    Раньше второй одновременный вызов возвращал False, и основной цикл принимал
    это за провал капчи и перезагружал страницу, сбрасывая челлендж. Теперь
    второй вызов ждёт результата уже идущего обхода.
    """
    global _cf_task
    if _cf_task is not None and not _cf_task.done():
        return await _cf_task

    async def _run():
        with state_lock:
            METRICS["cf_bypass_active"] = True
        try:
            return await _bypass_cloudflare(page)
        finally:
            with state_lock:
                METRICS["cf_bypass_active"] = False

    _cf_task = asyncio.ensure_future(_run())
    return await _cf_task

# ==================== БРАУЗЕР ====================
BASE_ARGS = [
    '--no-sandbox',
    '--disable-setuid-sandbox',
    '--disable-dev-shm-usage',
    '--disable-gpu',
    '--disable-software-rasterizer',
    '--use-gl=swiftshader',
    '--disable-blink-features=AutomationControlled',
    '--js-flags=--max-old-space-size=256',
    '--renderer-process-limit=1',
    '--blink-settings=imagesEnabled=false',
    '--disable-extensions',
    '--no-first-run',
    '--no-default-browser-check',
    '--disable-background-networking',
    '--disable-sync',
    '--mute-audio',
    '--window-size=1280,720',
    '--disable-features=Translate,MediaRouter,OptimizationHints',
]

PROFILE_BASE = f"{USER_DATA_DIR}_{uuid.uuid4().hex[:10]}"

def profile_dir(engine=None):
    engine = engine or BROWSER_MODE.get("engine", "chromium")
    if engine == "firefox":
        return PROFILE_BASE + "_firefox"
    return PROFILE_BASE

def cleanup_profile_locks(engine=None):
    """Убирает lock-файлы профиля: после падения Chromium они блокируют запуск."""
    base = profile_dir(engine)
    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket", "lockfile"):
        path = os.path.join(base, name)
        try:
            if os.path.islink(path) or os.path.isfile(path):
                os.remove(path)
                log.info(f"[Browser] Удалён lock-файл профиля: {name}")
        except Exception:
            pass

def reset_profile():
    import shutil
    for base in (PROFILE_BASE, PROFILE_BASE + "_firefox"):
        try:
            if os.path.isdir(base):
                shutil.rmtree(base, ignore_errors=True)
                log.warning("[Browser] Профиль браузера пересоздан.")
        except Exception as e:
            log.error(f"[Browser] Не удалось пересоздать профиль: {e}")

def _pss_kb(pid):
    """PSS процесса в КБ: учитывает общие страницы пропорционально, без двойного счёта."""
    try:
        with open(f"/proc/{pid}/smaps_rollup", "r") as f:
            for line in f:
                if line.startswith("Pss:"):
                    return int(line.split()[1])
    except Exception:
        pass
    return None

def children_rss_mb():
    """Фактическая память процессов браузера в МБ (PSS).

    Раньше суммировался RSS по каждому процессу Chromium — общие библиотеки и
    куча V8 считались в каждом процессе отдельно, отсюда 900+ МБ при реальных
    ~300. PSS делит общие страницы между процессами и даёт честный объём.
    """
    total_kb = 0
    try:
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as f:
                    cmd = f.read().decode("utf-8", "ignore")
                if "chrom" not in cmd.lower() and "firefox" not in cmd.lower() and USER_DATA_DIR not in cmd:
                    continue
                pss = _pss_kb(pid)
                if pss is None:
                    with open(f"/proc/{pid}/status", "r") as f:
                        for line in f:
                            if line.startswith("VmRSS:"):
                                pss = int(line.split()[1])
                                break
                if pss:
                    total_kb += pss
            except Exception:
                continue
    except Exception:
        return 0.0
    return total_kb / 1024.0

async def launch_context(p):
    """Запуск браузера. Движок и режим переключаются супервизором после провалов капчи.

    У каждого движка своя папка профиля: формат профилей Chromium и Firefox разный.
    """
    engine_name = BROWSER_MODE["engine"]
    headless = BROWSER_MODE["headless"]

    udir = profile_dir(engine_name)
    # Свежий профиль на каждую сессию, как в probe.py (там каждый вариант стартовал
    # с нуля и капча проходила за 48-80с). Старый профиль после провалов только мешает.
    reset_profile()
    os.makedirs(udir, exist_ok=True)
    cleanup_profile_locks(engine_name)

    opts = dict(
        user_data_dir=udir,
        viewport={"width": 1280, "height": 720},
        java_script_enabled=True,
        ignore_https_errors=False,
        locale="en-US",
        # Render Oregon (cf-ray -PDX): часовой пояс под регион IP
        timezone_id="America/Los_Angeles",
    )
    # В headless Playwright подставляет HeadlessChrome/... в UA — CF это палит
    ua_opts = dict(opts, user_agent=(
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
    ))

    if engine_name == "firefox":
        log.info("[Browser] Запуск Firefox (headless).")
        return await p.firefox.launch_persistent_context(headless=True, timeout=60000, **opts)

    if headless == "headed":
        if os.environ.get("DISPLAY"):
            try:
                ctx = await p.chromium.launch_persistent_context(
                    headless=False,
                    args=BASE_ARGS,
                    timeout=60000,
                    **opts
                )
                log.info("[Browser] Запущен headed Chromium под Xvfb (DISPLAY=%s)." % os.environ.get("DISPLAY"))
                return ctx
            except Exception as e:
                log.warning(f"[Browser] Headed Chromium не стартовал ({e}). Откат на --headless=new.")
                cleanup_profile_locks(engine_name)
        else:
            log.warning("[Browser] DISPLAY не задан (запусти через xvfb-run). Откат на --headless=new.")
        headless = "new"

    if headless == "new":
        try:
            ctx = await p.chromium.launch_persistent_context(
                headless=False,
                args=['--headless=new'] + BASE_ARGS,
                timeout=60000,
                **ua_opts
            )
            log.info("[Browser] Запущен новый headless-режим Chromium (--headless=new).")
            return ctx
        except Exception as e:
            log.warning(f"[Browser] --headless=new недоступен ({e}). Откат на классический headless.")
            cleanup_profile_locks(engine_name)

    log.info("[Browser] Запуск классического headless-режима Chromium.")
    return await p.chromium.launch_persistent_context(headless=True, args=BASE_ARGS, timeout=60000, **ua_opts)

# ==================== БРАУЗЕР ====================
async def session_loop(page):
    """Основной цикл страницы: открытие, капча, контроль тишины сокета и памяти."""
    silent_reloads = 0
    while True:
        if page.is_closed():
            raise RuntimeError("Страница браузера закрыта")

        with state_lock:
            METRICS["page_reloads"] += 1
            METRICS["last_game_frame_time"] = 0
            METRICS["last_any_frame_time"] = 0
            METRICS["foreign_ws_time"] = 0
            METRICS["ws_connected"] = False

        log.info("Открытие bandit.camp...")
        try:
            await page.goto(HOME_URL, wait_until="domcontentloaded", timeout=LOAD_TIMEOUT)
        except Exception as e:
            raise RuntimeError(f"Не удалось открыть страницу: {e}")

        log.info("Страница загружена. Сниффер слушает события...")

        load_time = time.time()
        mem_over = 0

        while True:
            await asyncio.sleep(5)
            if page.is_closed():
                raise RuntimeError("Страница браузера закрыта")
            now = time.time()

            with state_lock:
                restart_at = _restart_deadline
                rain_on = RAIN_STATE["active"]
                cf_busy = METRICS.get("cf_detected") or METRICS.get("cf_bypass_active")
            if restart_at and not rain_on and not cf_busy and now >= restart_at:
                raise RestartRequested("Плановый перезапуск после рейна")

            # 1. Заголовок и капча
            try:
                title = await asyncio.wait_for(page.title(), timeout=5)
                with state_lock:
                    METRICS["page_title"] = title
                low = title.lower()
                with state_lock:
                    ws_live = METRICS.get("ws_connected")
                title_challenge = any(x in low for x in CF_TITLE_MARKERS)
                body_challenge = False
                if not title_challenge and not ws_live:
                    try:
                        body_challenge = await _page_body_challenge(page)
                    except Exception:
                        body_challenge = False
                if title_challenge or body_challenge:
                    if ws_live:
                        # Игра уже шлёт данные, а титул завис от челленджа — не трогаем страницу
                        with state_lock:
                            METRICS["cf_detected"] = False
                        continue
                    with state_lock:
                        METRICS["cf_detected"] = True
                    if body_challenge and not title_challenge:
                        log.info(f"🛡 [CF] Челлендж по тексту страницы (title={title[:60]!r}).")
                    if await bypass_cloudflare(page):
                        load_time = time.time()
                        with state_lock:
                            METRICS["last_any_frame_time"] = 0
                            METRICS["last_game_frame_time"] = 0
                        continue
                    raise RuntimeError(
                        f"Cloudflare не пройден за {CF_BUDGET}с — перезапуск браузера со свежим профилем"
                    )
                else:
                    with state_lock:
                        METRICS["cf_detected"] = False
            except RuntimeError:
                raise
            except Exception:
                pass

            # 2. Контроль памяти: по умолчанию ОТКЛЮЧЁН. Render сам перезапустит
            # контейнер при реальном OOM, а проактивный рестарт убивал живые сессии
            # (Chromium штатно держит 550-600 МБ PSS). Включается только если
            # явно задать MAX_RSS_MB>0 в переменных окружения.
            if MAX_RSS_MB > 0 and now - load_time > 40:
                rss = children_rss_mb()
                if rss > MAX_RSS_MB:
                    mem_over += 1
                    log.warning(f"⚠️ [Mem] {rss:.0f} МБ > {MAX_RSS_MB} МБ (замер {mem_over}/3)")
                    if mem_over >= 3:
                        with state_lock:
                            ws_alive = METRICS.get("ws_connected")
                        if not ws_alive:
                            raise RuntimeError(f"Память Chromium {rss:.0f} МБ > {MAX_RSS_MB} МБ — перезапуск браузера")
                        log.warning("⚠️ [Mem] Память выше порога, но сокет игры жив — сессию не трогаем.")
                        mem_over = 0
                else:
                    mem_over = 0

            # 2.5. Игровой сокет: посторонние (Intercom и т.п.) не считаются.
            # Если посторонний подключился, а api.bandit.camp нет — сразу
            # перезагружаем страницу; если игровой не появился за 45с — тоже.
            with state_lock:
                ws_live = METRICS.get("ws_connected")
                foreign_t = METRICS.get("foreign_ws_time", 0)
                cf_busy = METRICS.get("cf_detected") or METRICS.get("cf_bypass_active")
            if not ws_live and not cf_busy:
                foreign_new = foreign_t > load_time
                if (foreign_new and now - foreign_t >= 3) or (now - load_time > 45):
                    silent_reloads += 1
                    with state_lock:
                        METRICS["silent_reloads"] += 1
                        METRICS["last_any_frame_time"] = 0
                        METRICS["last_game_frame_time"] = 0
                        METRICS["foreign_ws_time"] = 0
                    if silent_reloads >= MAX_SILENT_RELOADS:
                        raise RuntimeError(
                            f"Игровой сокет не подключается после {silent_reloads} перезагрузок — перезапуск браузера"
                        )
                    reason = "подключился посторонний сокет" if foreign_new else "игровой сокет не появился"
                    log.warning(f"🔌 {reason} — перезагрузка страницы ({silent_reloads}/{MAX_SILENT_RELOADS})...")
                    try:
                        await page.reload(wait_until="domcontentloaded", timeout=LOAD_TIMEOUT)
                        load_time = time.time()
                        mem_over = 0
                        continue
                    except Exception as e:
                        raise RuntimeError(f"Перезагрузка не удалась: {e}")

            # 3. Контроль тишины: живой сокет = любой кадр, не только рейн (heartbeat)
            with state_lock:
                last_any = METRICS["last_any_frame_time"]
                cf_busy = METRICS.get("cf_detected") or METRICS.get("cf_bypass_active")

            reference = last_any if last_any > 0 else load_time
            silence = now - reference

            if last_any > 0 and silence < 60:
                silent_reloads = 0

            if cf_busy:
                # Идёт челлендж Cloudflare — перезагрузка сбросит его, не трогаем
                continue

            if silence > SILENCE_LIMIT:
                silent_reloads += 1
                with state_lock:
                    METRICS["silent_reloads"] += 1
                if silent_reloads >= MAX_SILENT_RELOADS:
                    raise RuntimeError(
                        f"Ни один сокет не прислал кадров {silence:.0f}с после {silent_reloads} перезагрузок — полный перезапуск"
                    )
                log.warning(f"⚠️ Тишина сокетов {silence:.0f}с. Мягкая перезагрузка ({silent_reloads}/{MAX_SILENT_RELOADS})...")
                try:
                    with state_lock:
                        METRICS["last_any_frame_time"] = 0
                        METRICS["last_game_frame_time"] = 0
                        METRICS["ws_connected"] = False
                    await page.reload(wait_until="domcontentloaded", timeout=LOAD_TIMEOUT)
                    load_time = time.time()
                    log.info("Страница перезагружена. Продолжаем слушать...")
                    continue
                except Exception as e:
                    raise RuntimeError(f"Перезагрузка не удалась: {e}")

async def run_single_session():
    """Один жизненный цикл браузера. Супервизор перезапускает при любом сбое."""
    from playwright.async_api import async_playwright
    async with async_playwright() as p:
        context = None
        try:
            context = await launch_context(p)
            page = context.pages[0] if context.pages else await context.new_page()
            await apply_stealth(page)

            def on_websocket(ws):
                url = ws.url
                register_socket(url)

                if is_cf_socket(url):
                    # Только помечаем. Обход запускает основной цикл; раньше здесь
                    # создавалась параллельная задача, и цикл принимал её за провал.
                    log.info(f"🛡 [CF] Сокет капчи: {url[:80]}")
                    with state_lock:
                        METRICS["cf_detected"] = True
                    return

                if not is_game_socket(url):
                    # Intercom и прочая аналитика: раньше такой сокет выставлял
                    # ws_connected=True и обновлял last_any_frame_time, из-за чего
                    # мёртвый api.bandit.camp выглядел живым и рейны пропускались.
                    log.info(f"🔌 Посторонний сокет (игнорируем): {url[:70]}")
                    with state_lock:
                        METRICS["foreign_ws_time"] = time.time()
                    return

                log.info(f"WebSocket подключен: {url}")
                with state_lock:
                    METRICS["ws_connected"] = True
                    METRICS["ws_url"] = url

                def on_close():
                    log.warning(f"WebSocket отключен: {url}")
                    with state_lock:
                        if METRICS["ws_url"] == url:
                            METRICS["ws_connected"] = False

                def on_frame(payload):
                    now = time.time()
                    with state_lock:
                        METRICS["ws_frames_total"] += 1
                        METRICS["last_frame_time"] = now
                        METRICS["last_any_frame_time"] = now
                        sock = METRICS["sockets"].get(url)
                        if sock:
                            sock["frames"] += 1
                            sock["last_frame"] = now

                    if isinstance(payload, bytes):
                        if b"rain" not in payload:
                            return
                        try:
                            payload = payload.decode('utf-8', errors='ignore')
                        except Exception:
                            return
                    elif "rain" not in payload:
                        return
                    try:
                        hits = handle_ws_frame(payload, url)
                    except Exception as e:
                        log.debug(f"Ошибка обработки кадра: {e}")
                        return

                    if hits:
                        with state_lock:
                            METRICS["ws_connected"] = True
                            METRICS["ws_url"] = url

                ws.on("framereceived", on_frame)
                ws.on("close", on_close)

            page.on("websocket", on_websocket)
            page.on("crash", lambda: log.critical("💥 Страница упала (crash)."))

            await session_loop(page)

        finally:
            with state_lock:
                METRICS["ws_connected"] = False
            if context is not None:
                try:
                    await context.close()
                except Exception:
                    pass
            gc.collect()

# ==================== ГЛАВНЫЙ СУПЕРВИЗОР ====================
async def run_supervisor():
    """Бессмертный супервизор: никогда не завершает работу"""
    global _restart_deadline
    asyncio.create_task(watchdog_loop())
    cf_streak = 0
    while True:
        with state_lock:
            METRICS["sessions_total"] += 1
        try:
            await run_single_session()
            log.warning("Сессия завершилась. Перезапуск через 1с...")
            await asyncio.sleep(1)
        except RestartRequested as e:
            _restart_deadline = None
            cf_streak = 0
            log.info(f"[Supervisor] {e}: память освобождена, перезапуск через 2с...")
            with state_lock:
                METRICS["browser_restarts"] += 1
                METRICS["ws_connected"] = False
            gc.collect()
            await asyncio.sleep(2)
        except Exception as e:
            msg = str(e)
            log.critical(f"Сбой сессии браузера: {msg}. Перезапуск через 3с...")
            with state_lock:
                METRICS["browser_restarts"] += 1
                METRICS["last_error"] = msg
                METRICS["ws_connected"] = False

            # Самовосстановление по результатам probe:
            # 07 firefox+stealth прошёл за 49с, 03/02/05 chromium+stealth за 69-74с, без stealth — провал.
            pause = 3
            if "Cloudflare" in msg or "капч" in msg.lower():
                cf_streak += 1
                if cf_streak >= 3:
                    log.warning("[Supervisor] 3 провала капчи подряд — пересоздаём профиль браузера.")
                    reset_profile()
                    cf_streak = 0
                    pause = 10  # даём Cloudflare остыть после смены отпечатка

                strategy = BROWSER_STRATEGIES[cf_streak % len(BROWSER_STRATEGIES)]
                if BROWSER_MODE["engine"] != strategy[0] or BROWSER_MODE["headless"] != strategy[1]:
                    BROWSER_MODE["engine"], BROWSER_MODE["headless"] = strategy
                    log.warning(f"[Supervisor] Переключение на {strategy[0]}/{strategy[1]}.")
            else:
                cf_streak = 0

            await asyncio.sleep(pause)

def ensure_display():
    """Поднимает Xvfb сами, без xvfb-run: headed Chromium нужен DISPLAY.

    Если DISPLAY уже задан или Xvfb недоступен — просто выходим, тогда
    launch_context откатится на --headless=new.
    """
    if os.environ.get("DISPLAY"):
        log.info(f"[Display] DISPLAY уже задан: {os.environ['DISPLAY']}")
        return True
    if os.name == "nt":
        return False
    xvfb = shutil.which("Xvfb")
    if not xvfb:
        log.warning("[Display] Xvfb не найден — headed-режим недоступен, будет headless.")
        return False

    for num in range(99, 110):
        sock = f"/tmp/.X11-unix/X{num}"
        if os.path.exists(sock) or os.path.exists(f"/tmp/.X{num}-lock"):
            continue
        try:
            proc = subprocess.Popen(
                [xvfb, f":{num}", "-screen", "0", "1280x720x24", "-nolisten", "tcp"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as e:
            log.warning(f"[Display] Не удалось запустить Xvfb: {e}")
            return False
        for _ in range(50):
            if proc.poll() is not None:
                break
            if os.path.exists(sock):
                os.environ["DISPLAY"] = f":{num}"
                log.info(f"[Display] Xvfb запущен на :{num} (pid {proc.pid}).")
                return True
            time.sleep(0.1)
        try:
            proc.terminate()
        except Exception:
            pass
    log.warning("[Display] Xvfb не стартовал — будет headless.")
    return False

def cleanup_orphans():
    killed = 0
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        p = int(pid)
        if p == os.getpid():
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                cmd = f.read().decode("utf-8", "ignore").replace("\x00", " ")
        except Exception:
            continue
        low = cmd.lower()
        if ("render_chrome_profile" in low and ("chrom" in low or "firefox" in low)) or ("xvfb" in low and "1280x720x24" in low):
            try:
                os.kill(p, signal.SIGKILL)
                killed += 1
            except Exception:
                pass
    for n in range(99, 121):
        lock = f"/tmp/.X{n}-lock"
        if not os.path.exists(lock):
            continue
        alive = False
        try:
            with open(lock, "r", encoding="utf-8", errors="ignore") as f:
                text = f.read().strip()
            xpid = int(text.split()[0])
            os.kill(xpid, 0)
            alive = True
        except Exception:
            alive = False
        if not alive:
            for path in (lock, f"/tmp/.X11-unix/X{n}"):
                try:
                    os.remove(path)
                except Exception:
                    pass
    if killed:
        log.info(f"[Cleanup] Убито зависших процессов браузера/Xvfb: {killed}")
    return killed

def _on_terminate(signum, frame):
    try:
        log.info(f"[Stop] Сигнал {signum}, чистим процессы...")
        cleanup_orphans()
    except Exception:
        pass
    os._exit(0)

if __name__ == "__main__":
    log.info(f"[Start] {CODE_VERSION}, Python {os.sys.version.split()[0]}, PORT={PORT}")

    signal.signal(signal.SIGTERM, _on_terminate)
    signal.signal(signal.SIGINT, _on_terminate)

    cleanup_orphans()
    restore_rain_state()

    flask_thread = threading.Thread(target=run_flask, daemon=True)
    flask_thread.start()

    ensure_display()

    pinger_thread = threading.Thread(target=keep_alive_worker, daemon=True)
    pinger_thread.start()

    asyncio.run(run_supervisor())
