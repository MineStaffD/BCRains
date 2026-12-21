import os
import sys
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
PORT = int(os.getenv("PORT", 8080))

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    datefmt='%H:%M:%S'
)
log = logging.getLogger("BC-Sniffer")

# Отключаем спам в консоль
logging.getLogger('werkzeug').setLevel(logging.ERROR)

# ==================== СОСТОЯНИЕ РЕЙНА ====================
RAIN_STATE = {
    "active": False,
    "status": "Inactive",
    "amount": 0.0,
    "startedAt": None,
    "duration": 180,
    "manualOverride": False,
    "serverTime": int(time.time() * 1000)
}
state_lock = threading.Lock()

def parse_scrap(val):
    """Конвертирует скрап в доллары (2000 -> 20.00, 694 -> 6.94)"""
    try:
        f = float(val)
        if f <= 0:
            return 0.0
        # Если число уже в долларах (например 20.0)
        if isinstance(val, float) and (val % 1 != 0):
            return round(f, 2)
        # Внутренний скрап делится на 100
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
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp, 200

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

    return jsonify({
        "status": "ok",
        "success": True,
        "active": data.get("active"),
        "amount": data.get("amount")
    }), 200

@app.route('/health', methods=['GET'])
def health():
    return jsonify({"status": "ok"}), 200

def run_flask():
    app.run(host='0.0.0.0', port=PORT, debug=False, use_reloader=False)

# ==================== ОТПРАВКА В WORKER ====================
def send_to_worker(event_name, data):
    def _send():
        try:
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                "Content-Type": "application/json"
            }
            payload = {
                "event": event_name,
                "data": data,
                "timestamp": int(time.time() * 1000)
            }
            resp = requests.post(WORKER_WEBHOOK_URL, json=payload, headers=headers, timeout=10)
            log.info(f"[Worker] Отправлен '{event_name}' -> HTTP {resp.status_code}")
        except Exception as e:
            log.error(f"[Worker] Ошибка связи: {e}")

    threading.Thread(target=_send, daemon=True).start()

# ==================== СОБЫТИЯ РЕЙНА ====================
def handle_rain_start(data):
    with state_lock:
        if RAIN_STATE["manualOverride"]:
            log.info("[WS] Реальный рейн! Сброс ручного оверрайда.")
            RAIN_STATE["manualOverride"] = False

        # Bandit передает банк в "value", а "amount" равен 0!
        raw_val = data.get("value")
        if raw_val is None or float(raw_val) == 0:
            raw_val = data.get("amount", 0)
        
        amount = parse_scrap(raw_val)

        # Bandit передает duration в ms (180000 = 180 сек)
        raw_dur = data.get("duration", 180000)
        duration = int(raw_dur / 1000) if raw_dur > 1000 else int(raw_dur)

        RAIN_STATE["active"] = True
        RAIN_STATE["status"] = "Active"
        RAIN_STATE["amount"] = amount
        RAIN_STATE["duration"] = duration
        RAIN_STATE["startedAt"] = int(time.time() * 1000)

    log.info(f"🌧 [WS] НАЧАЛСЯ РЕЙН! Сумма: ${amount:.2f} | Длительность: {duration}с")
    
    # Отправляем "start" (как ждет Worker)
    send_to_worker("start", {"amount": amount, "duration": duration})

def handle_rain_tip(data):
    with state_lock:
        raw_tip = data.get("value") or data.get("amount", 0)
        tip_amount = parse_scrap(raw_tip)
        RAIN_STATE["amount"] = round(RAIN_STATE["amount"] + tip_amount, 2)
        total = RAIN_STATE["amount"]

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
        # Проверяем ключевые фразы
        if not any(k in payload for k in ["chat.rain", "rain.finished", "rain.finish", "rain.end"]):
            return

        # 1. SockJS массив: a["..."]
        if payload.startswith("a["):
            items = json.loads(payload[1:])
            for item in items:
                if isinstance(item, str):
                    try:
                        parsed = json.loads(item)
                    except Exception:
                        parsed = [item]  # Если строка "chat.rain.finished"
                else:
                    parsed = item
                _dispatch_event(parsed)

        # 2. Обычный JSON: {"a": [...]}
        elif payload.startswith("{"):
            data = json.loads(payload)
            if "a" in data and isinstance(data["a"], list):
                _dispatch_event(data["a"])
            elif "event" in data:
                _dispatch_event([data.get("event"), data.get("data", {})])

        # 3. Список: [...]
        elif payload.startswith("["):
            _dispatch_event(json.loads(payload))

    except Exception as e:
        log.debug(f"Ошибка кадра: {e}")

def _dispatch_event(parsed):
    if not isinstance(parsed, list) or len(parsed) == 0:
        return

    event_name = str(parsed[0]).strip()
    event_data = parsed[1] if len(parsed) > 1 and isinstance(parsed[1], dict) else {}

    # СТАРТ
    if event_name == "chat.rain":
        handle_rain_start(event_data)

    # ТИП
    elif event_name in ("chat.rain.tip", "chat.rain.tipped"):
        handle_rain_tip(event_data)

    # ФИНИШ
    elif event_name in ("chat.rain.finished", "chat.rain.finish", "chat.rain.end", "chat.rain.ended"):
        handle_rain_finish()

# ==================== СТРАХОВОЧНЫЙ ТАЙМАУТ ====================
async def watchdog_loop():
    """Если событие окончания потерялось, завершаем рейн через duration + 10 секунд"""
    while True:
        await asyncio.sleep(2)
        with state_lock:
            if RAIN_STATE["active"] and not RAIN_STATE["manualOverride"]:
                started = RAIN_STATE.get("startedAt")
                duration = RAIN_STATE.get("duration", 180)
                if started:
                    elapsed = (time.time() * 1000 - started) / 1000.0
                    if elapsed > (duration + 10):
                        log.warning(f"[Watchdog] Время вышло ({elapsed:.0f}с > {duration}с). Завершаем рейн.")
                        RAIN_STATE["active"] = False
                        RAIN_STATE["status"] = "Finished"
                        send_to_worker("finish", {"amount": RAIN_STATE["amount"]})

# ==================== PLAYWRIGHT ====================
async def run_sniffer():
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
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

        context = await browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
            viewport={"width": 1280, "height": 720}
        )
        page = await context.new_page()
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

            def on_frame(payload):
                if isinstance(payload, bytes):
                    try:
                        payload = payload.decode('utf-8', errors='ignore')
                    except Exception:
                        return
                parse_ws_payload(payload)

            ws.on("framereceived", on_frame)

        page.on("websocket", on_websocket)
        asyncio.create_task(watchdog_loop())

        while True:
            try:
                log.info("Открытие bandit.camp...")
                await page.goto("https://bandit.camp", wait_until="networkidle", timeout=60000)
                log.info("Страница загружена. Сниффер слушает события...")

                while True:
                    await asyncio.sleep(30)
                    await page.evaluate("1 + 1")

            except Exception as e:
                log.error(f"Переподключение: {e}")
                await asyncio.sleep(10)

if __name__ == "__main__":
    t = threading.Thread(target=run_flask, daemon=True)
    t.start()
    asyncio.run(run_sniffer())