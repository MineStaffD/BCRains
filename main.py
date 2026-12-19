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

@app.route('/')
def home():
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
    try:
        if isinstance(payload, bytes):
            payload = payload.decode('utf-8', errors='ignore')

        if "chat.rain" in payload:
            if "chat.rain.userCount" in payload:
                return

            data = json.loads(payload)
            event_type = data.get("a", [None])[0]

            if event_type and event_type.startswith("chat.rain"):
                print(f"🌧 [WS РЕЙН]: {event_type} -> {payload[:140]}", flush=True)
                Thread(target=send_to_worker, args=(data,), daemon=True).start()
    except Exception:
        pass

async def filter_traffic(route):
    req = route.request
    url = req.url.lower()

    # 1. Запросы Cloudflare и Turnstile пропускаем ВСЕГДА целиком
    if any(cf in url for cf in ["cloudflare", "challenges.cloudflare.com", "turnstile"]):
        await route.continue_()
        return

    # 2. Блокируем медиа (аудио/видео)
    if req.resource_type in ["media"]:
        await route.abort()
        return

    # 3. Блокируем трекеры и виджеты
    if any(bad in url for bad in ["intercom", "sentry", "datadog", "analytics"]):
        await route.abort()
        return

    # 4. Блокируем тяжелые изображения сайта
    is_image = req.resource_type == "image" or any(ext in url for ext in [".png", ".webp", ".jpg", ".jpeg", ".gif"])
    if is_image:
        await route.abort()
        return

    await route.continue_()

async def try_solve_turnstile(page):
    """Поиск интерактивного чекбокса Turnstile и клик по нему"""
    try:
        # Ищем iframe капчи Cloudflare
        for frame in page.frames:
            if "challenges.cloudflare.com" in frame.url:
                checkbox = await frame.query_selector("input[type='checkbox'], span.mark")
                if checkbox:
                    print("🔍 Обнаружен чекбокс Cloudflare, нажимаем...", flush=True)
                    await checkbox.click()
                    return True
    except Exception:
        pass
    return False

async def run_browser_session():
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
                # Ограничение памяти V8 оставляем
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

        ws_connected = False

        def on_web_socket(ws):
            nonlocal ws_connected
            if "api.bandit.camp" in ws.url:
                print(f"📡 WebSocket подключен: {ws.url}", flush=True)
                ws_connected = True
                ws.on("framereceived", handle_frame)

                def on_close():
                    nonlocal ws_connected
                    print("⚠️ WebSocket разорван!", flush=True)
                    ws_connected = False

                ws.on("close", on_close)

        page.on("websocket", on_web_socket)

        print("🌐 Открываем bandit.camp...", flush=True)
        await page.goto("https://bandit.camp/", timeout=90000)

        # Ожидание прохождения проверки (до 60 секунд)
        for i in range(30):
            title = await page.title()
            print(f"📄 Заголовок ({i+1}/30): '{title}'", flush=True)
            
            if "Just a moment" not in title and title != "":
                print("🎉 Защита пройдена!", flush=True)
                break

            # Если зависло — пробуем найти и кликнуть чекбокс
            if i > 2:
                await try_solve_turnstile(page)

            await asyncio.sleep(2)

        # Сессия работает 20 минут, затем перезапускается для очистки ОЗУ
        session_start = time.time()
        no_ws_ticks = 0

        while time.time() - session_start < 1200:
            await asyncio.sleep(15)

            if not ws_connected:
                no_ws_ticks += 1
                if no_ws_ticks >= 3:
                    print("🔄 Сокет не активен 45с. Перезапуск сессии...", flush=True)
                    break
            else:
                no_ws_ticks = 0

            await page.evaluate("1 + 1")

        print("🧹 Сброс памяти: плановый перезапуск сессии...", flush=True)
        await context.close()
        await browser.close()

async def sniffer():
    while True:
        try:
            print("🚀 Старт сессии Chromium...", flush=True)
            await run_browser_session()
        except Exception as e:
            print(f"⚠️ Ошибка сессии: {e}. Перезапуск через 10с...", flush=True)
            await asyncio.sleep(10)
        finally:
            gc.collect()

if __name__ == "__main__":
    Thread(target=run_flask, daemon=True).start()
    asyncio.run(sniffer())