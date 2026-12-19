import asyncio
import gc
import json
import os
import time
import requests
from flask import Flask, Response
from threading import Thread
from playwright.async_api import async_playwright
from playwright_stealth import stealth_async

WORKER_URL = "https://mybcbot.minestaffd.workers.dev/ws-event"
PORT = int(os.environ.get("PORT", 10000))

app = Flask(__name__)

# Таймеры жизнедеятельности
startup_time = time.time()
last_internal_health_check = time.time()
cleanup_after_rain_at = None

@app.route('/')
def home():
    """Контроль зависания контейнера со стороны Render / cron-job"""
    global last_internal_health_check, startup_time
    now = time.time()

    # Даем 5 минут (300 сек) на холодный запуск контейнера
    if now - startup_time > 300:
        # Если ПОЛНАЯ тишина в процессах длится более 150 секунд — контейнер мертв
        if now - last_internal_health_check > 150:
            print("🚨 [WATCHDOG] Полное зависание процессов! Принудительный рестарт...", flush=True)
            os._exit(1)

    return Response("OK", mimetype="text/plain", status=200)

def run_flask():
    app.run(host="0.0.0.0", port=PORT)

def send_to_worker(data):
    try:
        res = requests.post(WORKER_URL, json=data, timeout=5)
        print(f"🚀 [ВОРКЕР] Отправлено! Код: {res.status_code}", flush=True)
    except Exception as e:
        print(f"⚠️ Ошибка отправки: {e}", flush=True)

def handle_frame(payload):
    global cleanup_after_rain_at, last_internal_health_check
    last_internal_health_check = time.time()  # Фреймы идут -> Python жив!

    try:
        if isinstance(payload, bytes):
            payload = payload.decode('utf-8', errors='ignore')

        if "chat.rain" in payload:
            if "chat.rain.userCount" in payload:
                return

            clean = payload
            if clean.startswith('a["') and clean.endswith('"]'):
                try:
                    clean = json.loads(clean[1:])[0]
                except Exception:
                    pass

            data = json.loads(clean)
            event_type = data.get("a", [None])[0] if isinstance(data, dict) else None

            if not event_type or not event_type.startswith("chat.rain"):
                return

            print(f"🌧 [WS РЕЙН]: {event_type} -> {payload[:140]}", flush=True)
            Thread(target=send_to_worker, args=(data,), daemon=True).start()

            # Планируем сброс ОЗУ через 2.5 минуты (150 сек) после окончания рейна
            if event_type == "chat.rain.finished":
                cleanup_after_rain_at = time.time() + 150
                print("⏳ [ТАЙМЕР] Рейн завершен. Перезапуск браузера запланирован на окно тишины (через 2.5 мин)...", flush=True)

    except Exception as e:
        print(f"⚠️ Ошибка обработки фрейма: {e}", flush=True)

async def filter_traffic(route):
    url = route.request.url.lower()

    if any(cf in url for cf in ["cloudflare", "challenges.cloudflare.com", "turnstile"]):
        await route.continue_()
        return

    if route.request.resource_type in ["media", "image"] or any(bad in url for bad in ["intercom", "sentry", "analytics"]):
        await route.abort()
        return

    await route.continue_()

async def try_solve_turnstile(page):
    global last_internal_health_check
    last_internal_health_check = time.time()
    try:
        for frame in page.frames:
            if "challenges.cloudflare.com" in frame.url:
                chk = await frame.query_selector("input[type='checkbox'], span.mark")
                if chk:
                    print("🔍 Обнаружен чекбокс Cloudflare, кликаем...", flush=True)
                    await chk.click()
                    return True
    except Exception:
        pass
    return False

async def run_browser_session():
    global last_internal_health_check, cleanup_after_rain_at

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--mute-audio",
                "--no-default-browser-check",
                "--disable-background-timer-throttling",
                "--js-flags=--max-old-space-size=160",
                "--renderer-process-limit=1"
            ]
        )

        context = await browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
            viewport={"width": 1280, "height": 720}
        )
        page = await context.new_page()
        await stealth_async(page)
        await page.route("**/*", filter_traffic)

        def on_web_socket(ws):
            if "api.bandit.camp" in ws.url:
                print(f"📡 WebSocket подключен: {ws.url}", flush=True)
                ws.on("framereceived", handle_frame)

        page.on("websocket", on_web_socket)

        print("🌐 Открываем bandit.camp...", flush=True)
        await page.goto("https://bandit.camp/", timeout=90000)

        # Ожидание Cloudflare (максимум 60 секунд)
        for i in range(30):
            last_internal_health_check = time.time()  # Активно обновляем таймер здоровья при запуске!
            title = await page.title()
            print(f"📄 Заголовок ({i+1}/30): '{title}'", flush=True)
            if "Just a moment" not in title and title != "":
                print("🎉 Защита пройдена!", flush=True)
                break
            if i > 2:
                await try_solve_turnstile(page)
            await asyncio.sleep(2)

        session_start = time.time()

        # Рабочий цикл
        while True:
            # Спим 30 секунд (вместо 10), снижая нагрузку на процессор Render
            await asyncio.sleep(30)
            last_internal_health_check = time.time()

            # Мягкая проверка здоровья V8 с большим таймаутом (15 секунд)
            try:
                await asyncio.wait_for(page.evaluate("1 + 1"), timeout=15.0)
                last_internal_health_check = time.time()  # Проверка успешна
            except Exception as e:
                print(f"⚠️ Движок страницы не ответил на пинг ({e}). Рестарт сессии...", flush=True)
                break

            # УСЛОВИЕ 1: Наступило время очистки после завершения рейна (в окне тишины)
            if cleanup_after_rain_at and time.time() > cleanup_after_rain_at:
                print("🧹 [ПОСЛЕ РЕЙНА] Выполняем плановую очистку памяти сессии...", flush=True)
                cleanup_after_rain_at = None
                break

            # УСЛОВИЕ 2: Редкая профилактика (раз в 2.5 часа без рейнов)
            if time.time() - session_start > 9000:
                print("🧹 Профилактический перезапуск сессии (2.5 часа без активности)...", flush=True)
                break

        await context.close()
        await browser.close()

async def sniffer():
    while True:
        try:
            print("🚀 Старт новой сессии Chromium...", flush=True)
            await run_browser_session()
        except Exception as e:
            print(f"⚠️ Ошибка сессии: {e}. Перезапуск через 10с...", flush=True)
            await asyncio.sleep(10)
        finally:
            gc.collect()
            print("✨ Память процесса очищена (gc.collect).", flush=True)

if __name__ == "__main__":
    Thread(target=run_flask, daemon=True).start()
    asyncio.run(sniffer())