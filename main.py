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

# Метки времени внутреннего состояния (НЕ зависят от сайта)
startup_time = time.time()
last_internal_health_check = time.time()
cleanup_after_rain_at = None  # Таймер отложенного сброса памяти

@app.route('/')
def home():
    """Эндпоинт для cron-job.org и контроля здоровья Render"""
    global last_internal_health_check, startup_time
    now = time.time()

    # Даем 3 минуты на первый запуск и прохождение Cloudflare
    if now - startup_time > 180:
        # Если внутренний движок не отзывался более 45 секунд - вызываем жесткий рестарт
        if now - last_internal_health_check > 45:
            print("🚨 [WATCHDOG] Внутренний движок Chromium завис! Принудительный перезапуск контейнера...", flush=True)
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
    global cleanup_after_rain_at

    try:
        if isinstance(payload, bytes):
            payload = payload.decode('utf-8', errors='ignore')

        if "chat.rain" in payload:
            # Игнорируем спам счетчика игроков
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

            # 1. Отправляем событие в воркер
            Thread(target=send_to_worker, args=(data,), daemon=True).start()

            # 2. Если рейн ЗАВЕРШИЛСЯ — планируем сброс памяти через 2.5 минуты (150 сек)
            if event_type == "chat.rain.finished":
                cleanup_after_rain_at = time.time() + 150
                print("⏳ Рейн завершился. Плановая очистка памяти и кэша назначена через 2.5 минуты...", flush=True)

    except Exception as e:
        print(f"⚠️ Ошибка обработки фрейма: {e}", flush=True)

async def filter_traffic(route):
    url = route.request.url.lower()

    # Пропускаем скрипты и проверки Cloudflare
    if any(cf in url for cf in ["cloudflare", "challenges.cloudflare.com", "turnstile"]):
        await route.continue_()
        return

    # Блокируем медиа, картинки и аналитику сайта
    if route.request.resource_type in ["media", "image"] or any(bad in url for bad in ["intercom", "sentry", "analytics"]):
        await route.abort()
        return

    await route.continue_()

async def try_solve_turnstile(page):
    try:
        for frame in page.frames:
            if "challenges.cloudflare.com" in frame.url:
                chk = await frame.query_selector("input[type='checkbox'], span.mark")
                if chk:
                    print("🔍 Обнаружен чекбокс Turnstile, кликаем...", flush=True)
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

        # Прохождение защиты Cloudflare
        for i in range(30):
            title = await page.title()
            print(f"📄 Заголовок ({i+1}/30): '{title}'", flush=True)
            if "Just a moment" not in title and title != "":
                print("🎉 Защита пройдена!", flush=True)
                break
            if i > 2:
                await try_solve_turnstile(page)
            await asyncio.sleep(2)

        session_start = time.time()

        # Основной рабочий цикл
        while True:
            await asyncio.sleep(10)

            # ВНУТРЕННИЙ ТЕСТ: Проверяем, что движок страницы жив (таймаут 4 сек)
            try:
                await asyncio.wait_for(page.evaluate("1 + 1"), timeout=4.0)
                last_internal_health_check = time.time()  # Браузер гарантированно здоров!
            except Exception:
                print("⚠️ Движок страницы не ответил на внутренний пинг. Рестарт сессии...", flush=True)
                break

            # УСЛОВИЕ 1: Наступило время плановой очистки после завершения рейна
            if cleanup_after_rain_at and time.time() > cleanup_after_rain_at:
                print("🧹 [ПОСЛЕ РЕЙНА] Окно тишины: выполняем плановую очистку памяти...", flush=True)
                cleanup_after_rain_at = None
                break

            # УСЛОВИЕ 2: Редкая подстраховка (если рейна не было 2.5 часа подряд)
            if time.time() - session_start > 9000:
                print("🧹 Профилактическая очистка памяти (2.5 часа без рейнов)...", flush=True)
                break

        await context.close()
        await browser.close()

async def sniffer():
    while True:
        try:
            print("🚀 Старт новой сессии Chromium...", flush=True)
            await run_browser_session()
        except Exception as e:
            print(f"⚠️ Ошибка сессии: {e}. Перезапуск через 5с...", flush=True)
            await asyncio.sleep(5)
        finally:
            gc.collect()
            print("✨ Память процесса очищена.", flush=True)

if __name__ == "__main__":
    Thread(target=run_flask, daemon=True).start()
    asyncio.run(sniffer())