import asyncio
import json
import logging
import os
import sys
import time
import gc
import threading
import urllib.request
from flask import Flask
from playwright.async_api import async_playwright
from playwright_stealth import stealth_async

# ================= КОНФИГУРАЦИЯ =================
PORT = int(os.environ.get("PORT", 10000))
WORKER_URL = os.environ.get("WORKER_URL", "https://mybcbot.minestaffd.workers.dev/ws-event")
TARGET_URL = "https://bandit.camp"

# Глобальные переменные состояния
last_internal_health_check = time.time()
cleanup_after_rain_at = None

# ================= FLASK & WATCHDOG =================
app = Flask("main")
log = logging.getLogger("werkzeug")
log.setLevel(logging.ERROR)

@app.route("/", methods=["GET", "HEAD"])
def health_endpoint():
    return "OK", 200

def run_flask():
    app.run(host="0.0.0.0", port=PORT)

def watchdog_monitor():
    """Перезапуск контейнера, если цикл завис > 150 секунд"""
    global last_internal_health_check
    while True:
        time.sleep(10)
        elapsed = time.time() - last_internal_health_check
        if elapsed > 150:
            print(f"🚨 [WATCHDOG] Зависание на {int(elapsed)}с (>150с). Перезапуск контейнера...")
            os._exit(1)

# ================= ОТПРАВКА ВОРКЕРУ =================
def send_to_worker_sync(payload_data):
    try:
        data_bytes = json.dumps(payload_data).encode("utf-8")
        req = urllib.request.Request(
            WORKER_URL,
            data=data_bytes,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "bc-sniffer/2.0"
            },
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            print(f"🚀 [ВОРКЕР] Отправлено! Код: {resp.status}")
    except Exception as err:
        print(f"❌ [ВОРКЕР] Ошибка отправки: {err}")

# ================= ФИЛЬТРАЦИЯ ТРАФИКА =================
async def route_filter(route):
    """Экономим память, но оставляем все ресурсы Cloudflare в целости"""
    req = route.request
    url_lower = req.url.lower()

    # Обязательно пропускаем всё, что связано с проверкой Cloudflare
    if any(k in url_lower for k in ["cloudflare", "challenges", "turnstile", "cdn-cgi"]):
        await route.continue_()
        return

    # Блокируем тяжёлые ресурсы сайта для экономии ОЗУ (<512 МБ)
    if req.resource_type in ["image", "media", "font"]:
        await route.abort()
    else:
        await route.continue_()

# ================= СЕССИЯ PLAYWRIGHT =================
async def run_session():
    global last_internal_health_check, cleanup_after_rain_at

    print("🚀 Старт новой сессии Chromium...")
    session_start_time = time.time()
    cleanup_after_rain_at = None
    last_internal_health_check = time.time()

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--disable-blink-features=AutomationControlled",
                "--window-size=1280,720"
            ]
        )
        
        context = await browser.new_context(
            viewport={"width": 1280, "height": 720},
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
            locale="en-US"
        )
        
        page = await context.new_page()
        # Включаем маскировку Stealth
        await stealth_async(page)
        page.set_default_timeout(25000)

        # Подключаем фильтр трафика
        await page.route("**/*", route_filter)

        # Перехват WebSocket
        def on_websocket(ws):
            if "bandit.camp" in ws.url:
                print(f"📡 WebSocket подключен: {ws.url}")

                def on_frame(payload):
                    global cleanup_after_rain_at, last_internal_health_check
                    last_internal_health_check = time.time()

                    if not isinstance(payload, str):
                        return

                    if payload.startswith("a[") or 'chat.rain' in payload:
                        try:
                            items = []
                            if payload.startswith("a["):
                                items = json.loads(payload[1:])
                            else:
                                raw_obj = json.loads(payload)
                                if "a" in raw_obj:
                                    items = [raw_obj["a"]]

                            for item in items:
                                parsed = item
                                if isinstance(item, str):
                                    try:
                                        parsed = json.loads(item)
                                    except Exception:
                                        continue

                                event_name = None
                                if isinstance(parsed, list) and len(parsed) >= 2:
                                    event_name = parsed[0]
                                elif isinstance(parsed, dict) and "a" in parsed and len(parsed["a"]) >= 2:
                                    event_name = parsed["a"][0]

                                if not event_name or not str(event_name).startswith("chat.rain"):
                                    continue

                                if event_name == "chat.rain.userCount":
                                    continue

                                print(f"🌧 [WS РЕЙН]: {event_name} -> {json.dumps(parsed, ensure_ascii=False)}")

                                if event_name == "chat.rain.finished":
                                    cleanup_after_rain_at = time.time() + 150
                                    print("⏳ Рейн окончен. Плановый перезапуск ОЗУ назначен через 150 секунд.")
                                elif event_name == "chat.rain":
                                    cleanup_after_rain_at = None

                                data_to_send = parsed if isinstance(parsed, dict) else {"a": parsed}
                                asyncio.create_task(asyncio.to_thread(send_to_worker_sync, data_to_send))
                        except Exception:
                            pass

                ws.on("framereceived", on_frame)

        page.on("websocket", on_websocket)

        print(f"🌐 Открываем {TARGET_URL}...")
        last_internal_health_check = time.time()

        try:
            await page.goto(TARGET_URL, wait_until="domcontentloaded", timeout=45000)
        except Exception as e:
            if "Timeout" in str(e):
                print("⚠️ Таймаут page.goto, продолжаем в фоне...")
            else:
                raise e

        # Прохождение Cloudflare (до 40 попыток с автокликом по Turnstile)
        for attempt in range(1, 41):
            last_internal_health_check = time.time()
            try:
                title = await page.title()
                if "Just a moment" in title or "Cloudflare" in title:
                    print(f"📄 Заголовок ({attempt}/40): '{title}'")

                    # Поиск и клик по чекбоксу Cloudflare Turnstile внутри фреймов
                    try:
                        for frame in page.frames:
                            if "challenges.cloudflare.com" in frame.url or "turnstile" in frame.url:
                                checkbox = await frame.query_selector("input[type=checkbox], #challenge-stage, .ctp-checkbox-label")
                                if checkbox and await checkbox.is_visible():
                                    print("👆 Обнаружен чекбокс Turnstile! Выполняем клик...")
                                    await checkbox.click()
                                    break
                    except Exception:
                        pass

                    await asyncio.sleep(2)
                else:
                    print(f"✅ Вход выполнен! Заголовок: '{title}'")
                    break
            except Exception:
                await asyncio.sleep(2)

        # ОСНОВНОЙ РАБОЧИЙ ЦИКЛ
        while True:
            await asyncio.sleep(30)
            last_internal_health_check = time.time()

            # Проверка отзывчивости JS-движка
            try:
                res = await asyncio.wait_for(page.evaluate("1 + 1"), timeout=15)
                if res != 2:
                    raise RuntimeError("JS V8 check failed")
            except Exception as e:
                print(f"⚠️ Ошибка проверки движка: {e}")
                raise e

            # Перезапуск в тихий период после рейна
            if cleanup_after_rain_at and time.time() >= cleanup_after_rain_at:
                print("✨ Наступило окно тишины (2.5 мин после рейна). Очистка ОЗУ...")
                break

            # Защита от долгосрочной деградации ОЗУ (каждые 2.5 часа)
            if time.time() - session_start_time > 9000:
                print("⏰ Достигнут лимит 9000с. Плановый перезапуск...")
                break

        await context.close()
        await browser.close()

# ================= ТОЧКА ВХОДА =================
async def main():
    threading.Thread(target=run_flask, daemon=True).start()
    threading.Thread(target=watchdog_monitor, daemon=True).start()

    while True:
        try:
            await run_session()
        except Exception as err:
            print(f"⚠️ Ошибка сессии: {err}. Перезапуск через 10с...")
        finally:
            gc.collect()
            print("✨ Память процесса очищена (gc.collect).")
        await asyncio.sleep(10)

if __name__ == "__main__":
    asyncio.run(main())