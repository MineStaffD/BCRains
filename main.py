import os
import sys
import gc
import json
import time
import asyncio
import logging
import threading
from datetime import datetime
import requests
from flask import Flask, jsonify, request
from playwright.async_api import async_playwright
from playwright_stealth import stealth_async

# ==================== НАСТРОЙКИ ====================
WORKER_WEBHOOK_URL = os.getenv("WORKER_WEBHOOK_URL", "https://mybcbot.minestaffd.workers.dev/ws-event")
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL", "https://bc-sniffer.onrender.com")
PORT = int(os.getenv("PORT", 8080))
USER_DATA_DIR = "/tmp/render_chrome_profile"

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
    "cf_detected": False,
    "page_title": "Инициализация...",
    "last_error": "Нет"
}
state_lock = threading.Lock()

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

        diag = {
            "uptime": uptime_str,
            "uptime_seconds": uptime_sec,
            "ws_connected": METRICS["ws_connected"],
            "ws_url": METRICS["ws_url"],
            "ws_frames_total": METRICS["ws_frames_total"],
            "last_frame_ago_sec": last_frame_ago,
            "cf_detected": METRICS["cf_detected"],
            "page_title": METRICS["page_title"],
            "browser_restarts": METRICS["browser_restarts"],
            "page_reloads": METRICS["page_reloads"],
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

@app.route('/health', methods=['GET'])
def health():
    return jsonify({"status": "ok"}), 200

def run_flask():
    app.run(host='0.0.0.0', port=PORT, debug=False, use_reloader=False)

def keep_alive_worker():
    time.sleep(30)
    while True:
        try:
            requests.get(f"{RENDER_EXTERNAL_URL}/health", timeout=10)
        except Exception:
            pass
        time.sleep(240)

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
def handle_rain_start(data):
    with state_lock:
        if RAIN_STATE["manualOverride"]:
            log.info("[WS] Реальный рейн! Сброс ручного оверрайда.")
            RAIN_STATE["manualOverride"] = False

        raw_val = data.get("value") or data.get("amount", 0)
        amount = parse_scrap(raw_val)

        raw_dur = data.get("duration", 180000)
        duration = int(raw_dur / 1000) if raw_dur > 1000 else int(raw_dur)

        RAIN_STATE["active"] = True
        RAIN_STATE["status"] = "Active"
        RAIN_STATE["amount"] = amount
        RAIN_STATE["duration"] = duration
        RAIN_STATE["startedAt"] = int(time.time() * 1000)

        METRICS["last_rain_time"] = datetime.now().strftime("%H:%M:%S")
        METRICS["last_rain_amount"] = amount

    log.info(f"🌧 [WS] НАЧАЛСЯ РЕЙН! Сумма: ${amount:.2f} | Длительность: {duration}с")
    send_to_worker("start", {"amount": amount, "duration": duration})

def handle_rain_tip(data):
    with state_lock:
        raw_tip = data.get("value") or data.get("amount", 0)
        tip_amount = parse_scrap(raw_tip)
        RAIN_STATE["amount"] = round(RAIN_STATE["amount"] + tip_amount, 2)
        total = RAIN_STATE["amount"]
        METRICS["last_rain_amount"] = total

    log.info(f"💸 [WS] ДОНАТ В РЕЙН! +${tip_amount:.2f} (Банк: ${total:.2f})")
    send_to_worker("tip", {"amount": total, "tip": tip_amount})

def handle_rain_finish():
    with state_lock:
        if not RAIN_STATE["active"]:
            return
        RAIN_STATE["active"] = False
        RAIN_STATE["status"] = "Finished"
        final_amount = RAIN_STATE["amount"]

    log.info("🔴 [WS] РЕЙН ОКОНЧЕН!")
    send_to_worker("finish", {"amount": final_amount})

# ==================== ПАРСЕР WEBSOCKET ====================
def parse_ws_payload(payload):
    try:
        if not any(k in payload for k in ["chat.rain", "rain.finished", "rain.finish", "rain.end"]):
            return

        if payload.startswith("a["):
            items = json.loads(payload[1:])
            for item in items:
                if isinstance(item, str):
                    try:
                        parsed = json.loads(item)
                    except Exception:
                        parsed = [item]
                else:
                    parsed = item
                _dispatch_event(parsed)
        elif payload.startswith("{"):
            data = json.loads(payload)
            if "a" in data and isinstance(data["a"], list):
                _dispatch_event(data["a"])
            elif "event" in data:
                _dispatch_event([data.get("event"), data.get("data", {})])
        elif payload.startswith("["):
            _dispatch_event(json.loads(payload))
    except Exception as e:
        log.debug(f"Ошибка парсинга кадра: {e}")

def _dispatch_event(parsed):
    if not isinstance(parsed, list) or len(parsed) == 0:
        return
    event_name = str(parsed[0]).strip()
    event_data = parsed[1] if len(parsed) > 1 and isinstance(parsed[1], dict) else {}

    if event_name == "chat.rain":
        handle_rain_start(event_data)
    elif event_name in ("chat.rain.tip", "chat.rain.tipped"):
        handle_rain_tip(event_data)
    elif event_name in ("chat.rain.finished", "chat.rain.finish", "chat.rain.end", "chat.rain.ended"):
        handle_rain_finish()

# ==================== ПРЕДОХРАНИТЕЛЬ ====================
async def watchdog_loop():
    while True:
        await asyncio.sleep(2)
        with state_lock:
            if RAIN_STATE["active"] and not RAIN_STATE["manualOverride"]:
                started = RAIN_STATE.get("startedAt")
                duration = RAIN_STATE.get("duration", 180)
                if started:
                    elapsed = (time.time() * 1000 - started) / 1000.0
                    if elapsed > (duration + 10):
                        log.warning(f"[Watchdog] Время вышло ({elapsed:.0f}с > {duration}с). Завершаем.")
                        RAIN_STATE["active"] = False
                        RAIN_STATE["status"] = "Finished"
                        send_to_worker("finish", {"amount": RAIN_STATE["amount"]})

# ==================== БЫСТРЫЙ ОБХОД CLOUDFLARE ====================
async def bypass_cloudflare(page):
    with state_lock:
        METRICS["cf_detected"] = True
    log.info("🛡 [CF] Попытка прожатия Cloudflare Turnstile...")
    for _ in range(4):
        await asyncio.sleep(1.2)
        try:
            for frame in page.frames:
                if any(x in frame.url for x in ["challenge", "turnstile", "cloudflare"]):
                    target = frame.locator('input[type="checkbox"], #challenge-stage, .ctp-checkbox-label')
                    if await target.count() > 0:
                        log.info("🛡 [CF] Чекбокс найден! Кликаем...")
                        await target.first.click(force=True, timeout=1500)
                        return True

            iframes = page.locator('iframe[src*="challenge"], iframe[src*="turnstile"], iframe[src*="cloudflare"]')
            count = await iframes.count()
            for i in range(count):
                box = await iframes.nth(i).bounding_box()
                if box and box['width'] >= 90 and box['height'] >= 35:
                    await page.mouse.click(box['x'] + 30, box['y'] + (box['height'] / 2))
                    return True
        except Exception:
            pass
    return False

# ==================== РАБОЧАЯ СЕССИЯ PLAYWRIGHT ====================
async def run_single_session():
    """Один жизненный цикл браузера. Если что-то пойдет не так — супервизор перезапустит сессию"""
    os.makedirs(USER_DATA_DIR, exist_ok=True)

    async with async_playwright() as p:
        context = await p.chromium.launch_persistent_context(
            user_data_dir=USER_DATA_DIR,
            headless=True,
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
            viewport={"width": 1280, "height": 720},
            args=[
                '--no-sandbox',
                '--disable-setuid-sandbox',
                '--disable-dev-shm-usage',
                '--disable-gpu',
                '--use-gl=swiftshader',
                '--disable-blink-features=AutomationControlled',
                '--js-flags=--max-old-space-size=128'
            ]
        )

        page = context.pages[0] if context.pages else await context.new_page()
        await stealth_async(page)

        async def route_filter(route):
            url = route.request.url.lower()
            if "intercom" in url or "nexus-websocket" in url:
                await route.abort()
                return
            if "cloudflare.com" in url or "cdn-cgi" in url or "turnstile" in url:
                await route.continue_()
                return
            if route.request.resource_type in ["image", "media", "font"]:
                await route.abort()
                return
            await route.continue_()

        await page.route("**/*", route_filter)

        def on_websocket(ws):
            log.info(f"WebSocket подключен: {ws.url}")
            with state_lock:
                METRICS["ws_connected"] = True
                METRICS["ws_url"] = ws.url

            if "challenges.cloudflare.com" in ws.url:
                log.warning("🛡 [CF] Обнаружен сокет Cloudflare!")
                asyncio.create_task(bypass_cloudflare(page))

            def on_frame(payload):
                with state_lock:
                    METRICS["ws_frames_total"] += 1
                    METRICS["last_frame_time"] = time.time()

                if isinstance(payload, bytes):
                    try:
                        payload = payload.decode('utf-8', errors='ignore')
                    except Exception:
                        return
                parse_ws_payload(payload)

            ws.on("framereceived", on_frame)
            ws.on("close", lambda: log.warning(f"WebSocket отключен: {ws.url}"))

        page.on("websocket", on_websocket)

        while True:
            try:
                log.info("Открытие bandit.camp...")
                with state_lock:
                    METRICS["page_reloads"] += 1
                
                await page.goto("https://bandit.camp", wait_until="domcontentloaded", timeout=40000)
                log.info("Страница загружена. Сниффер слушает события...")

                # Оптимизируем рендеринг БЕЗ удаления элементов React
                await page.add_style_tag(content="* { text-shadow: none !important; box-shadow: none !important; }")

                while True:
                    await asyncio.sleep(10)
                    now = time.time()

                    # 1. Считываем заголовок
                    try:
                        title = await page.title()
                        with state_lock:
                            METRICS["page_title"] = title
                        
                        if "just a moment" in title.lower() or "cloudflare" in title.lower():
                            await bypass_cloudflare(page)
                        else:
                            with state_lock:
                                METRICS["cf_detected"] = False
                    except Exception:
                        pass

                    # 2. АНТИ-ЗАВИСАНИЕ (Watchdog тишины 120 секунд)
                    last_seen = METRICS["last_frame_time"]
                    if last_seen > 0 and (now - last_seen) > 120:
                        log.warning(f"⚠️ Нет пакетов сокета более 120с. Мягкая перезагрузка страницы...")
                        break

                    gc.collect()

            except Exception as e:
                log.error(f"Ошибка в цикле страницы: {e}")
                with state_lock:
                    METRICS["last_error"] = str(e)
                await asyncio.sleep(5)
                break

# ==================== ГЛАВНЫЙ СУПЕРВИЗОР ====================
async def run_supervisor():
    """Бессмертный супервизор: никогда не завершает работу"""
    asyncio.create_task(watchdog_loop())
    while True:
        try:
            await run_single_session()
        except Exception as e:
            log.critical(f"Сбой сессии браузера: {e}. Перезапуск через 3с...")
            with state_lock:
                METRICS["browser_restarts"] += 1
                METRICS["last_error"] = str(e)
            await asyncio.sleep(3)

if __name__ == "__main__":
    flask_thread = threading.Thread(target=run_flask, daemon=True)
    flask_thread.start()

    pinger_thread = threading.Thread(target=keep_alive_worker, daemon=True)
    pinger_thread.start()

    asyncio.run(run_supervisor())