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
frame_counter = 0  # Счетчик входящих пакетов для контроля связи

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
    global frame_counter
    frame_counter += 1

    try:
        if isinstance(payload, bytes):
            payload = payload.decode('utf-8', errors='ignore')

        # Интересуют ТОЛЬКО события рейна
        if "chat.rain" in payload:
            # Спам кликов вошедших юзеров скипаем
            if "chat.rain.userCount" in payload:
                return

            print(f"🌧 [ОБНАРУЖЕН РЕЙН В СОКЕТЕ]: {payload[:200]}", flush=True)

            clean_payload = payload
            # Распаковка, если фрейм пришел в SockJS-обертке вида a["{...}"]
            if clean_payload.startswith('a["') and clean_payload.endswith('"]'):
                try:
                    inner_arr = json.loads(clean_payload[1:])
                    clean_payload = inner_arr[0]
                except Exception:
                    pass

            data = json.loads(clean_payload)
            event_type = data.get("a", [None])[0] if isinstance(data, dict) else None

            if event_type and event_type.startswith("chat.rain"):
                print(f"📢 [ПЕРЕСЫЛКА РЕЙНА В ВОРКЕР]: {event_type}", flush=True)
                Thread(target=send_to_worker, args=(data,), daemon=True).start()

    except Exception as e:
        print(f"⚠️ Ошибка разбора фрейма рейна: {e}", flush=True)

async def filter_traffic(route):
    req = route.request
    url = req.url.lower()

    if any(cf in url for cf in ["cloudflare", "challenges.cloudflare.com", "turnstile"]):
        await route.continue_()
        return

    if req.resource_type in ["media"]:
        await route.abort()
        return

    if any(bad in url for bad in ["intercom", "sentry", "datadog", "analytics"]):
        await route.abort()
        return

    is_image = req.resource_type == "image" or any(ext in url for ext in [".png", ".webp", ".jpg", ".jpeg", ".gif"])
    if is_image:
        await route.abort()
        return

    await route.continue_()

async def try_solve_turnstile(page):
    try:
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
    global frame_counter
    frame_counter = 0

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
                "--disable-backgrounding-occluded-windows",
                "--disable-renderer-backgrounding",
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
                    print("⚠️ WebSocket разорван сайтом!", flush=True)
                    ws_connected = False

                ws.on("close", on_close)

        page.on("websocket", on_web_socket)

        print("🌐 Открываем bandit.camp...", flush=True)
        await page.goto("https://bandit.camp/", timeout=90000)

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
        no_ws_ticks = 0
        loop_counter = 0

        # Сессия 20 минут со сбросом ОЗУ
        while time.time() - session_start < 1200:
            await asyncio.sleep(15)
            loop_counter += 1

            # Каждую минуту выводим статус пульса
            if loop_counter % 4 == 0:
                print(f"🟢 [ПУЛЬС] Сокет активен. Входящих пакетов чата: {frame_counter}. Ожидание рейна...", flush=True)

            if not ws_connected:
                no_ws_ticks += 1
                if no_ws_ticks >= 3:
                    print("🔄 Сокет не активен 45с. Быстрый перезапуск сессии...", flush=True)
                    break
            else:
                no_ws_ticks = 0

            await page.evaluate("1 + 1")

        print("🧹 Сброс памяти: плановый перезапуск браузера...", flush=True)
        await context.close()
        await browser.close()

async def sniffer():
    while True:
        try:
            print("🚀 Старт сессии Chromium...", flush=True)
            await run_browser_session()
        except Exception as e:
            print(f"⚠️ Ошибка в сессии: {e}. Перезапуск через 10с...", flush=True)
            await asyncio.sleep(10)
        finally:
            gc.collect()

if __name__ == "__main__":
    Thread(target=run_flask, daemon=True).start()
    asyncio.run(sniffer())