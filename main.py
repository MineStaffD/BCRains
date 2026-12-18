import asyncio
import json
import os
import requests
from flask import Flask
from threading import Thread
from playwright.async_api import async_playwright

WORKER_URL = "https://mybcbot.minestaffd.workers.dev/ws-event"
PORT = int(os.environ.get("PORT", 10000))

# 1. Веб-сервер, который отдает 2 байта (cron-job.org никогда не будет жаловаться)
app = Flask(__name__)

@app.route('/')
def home():
    return "OK", 200

def run_flask():
    app.run(host="0.0.0.0", port=PORT)

# 2. Безопасная отправка в Cloudflare Worker
def send_to_worker(data):
    try:
        requests.post(WORKER_URL, json=data, timeout=5)
    except Exception as e:
        print(f"⚠️ Ошибка сети при отправке в воркер: {e}", flush=True)

# 3. Фильтрация и парсинг сообщений
def handle_frame(payload):
    try:
        # Если прилетели байты — декодируем в строку
        if isinstance(payload, bytes):
            payload = payload.decode('utf-8', errors='ignore')

        # ФИЛЬТР: Реагируем ТОЛЬКО на сам рейн или его окончание.
        # ИГНОРИРУЕМ chat.rain.userCount и прочий спам!
        if '"chat.rain"' in payload or '"chat.rain.finished"' in payload:
            data = json.loads(payload)
            event_type = data.get("a", [None])[0]

            if event_type in ["chat.rain", "chat.rain.finished"]:
                print(f"🌧 [СОБЫТИЕ] Поймали {event_type}! Шлем в воркер...", flush=True)
                Thread(target=send_to_worker, args=(data,), daemon=True).start()
    except Exception:
        pass

# 4. Асинхронная блокировка картинок и тяжелых медиа
async def block_heavy_resources(route):
    req = route.request
    if (
        req.resource_type in ["image", "media", "font"]
        or ".webm" in req.url
        or ".mp3" in req.url
        or ".png" in req.url
        or ".jpg" in req.url
    ):
        await route.abort()
    else:
        await route.continue_()

# 5. Основной цикл мониторинга
async def sniffer():
    while True:
        browser = None
        try:
            print("🚀 Запуск оптимизированного браузера...", flush=True)
            async with async_playwright() as p:
                browser = await p.chromium.launch(
                    headless=True,
                    args=[
                        "--no-sandbox",
                        "--disable-setuid-sandbox",
                        "--disable-dev-shm-usage",
                        "--disable-gpu",
                        "--no-zygote",
                        "--single-process",
                        "--disable-extensions",
                        "--mute-audio",
                        "--blink-settings=imagesEnabled=false",
                        "--js-flags=--max-old-space-size=128"
                    ]
                )
                context = await browser.new_context(
                    user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
                )
                page = await context.new_page()

                # Блокируем медиа ресурсы
                await page.route("**/*", block_heavy_resources)

                def on_web_socket(ws):
                    print(f"📡 WebSocket подключен: {ws.url}", flush=True)
                    ws.on("framereceived", handle_frame)

                page.on("websocket", on_web_socket)

                print("🌐 Открываем bandit.camp...", flush=True)
                await page.goto("https://bandit.camp/", wait_until="domcontentloaded", timeout=60000)
                print("✅ Мониторинг успешно запущен и слушает события 24/7!", flush=True)

                # Бесконечный цикл: проверяем активность раз в минуту
                # Перезагружать браузер НЕ нужно — так мы не нарываемся на капчу Cloudflare
                while True:
                    await asyncio.sleep(60)
                    # Легкая проверка жизнеспособности вкладки
                    await page.evaluate("1 + 1")

        except Exception as e:
            print(f"⚠️ Сбой: {e}. Перезапуск через 10 секунд...", flush=True)
            await asyncio.sleep(10)
        finally:
            if browser:
                try:
                    await browser.close()
                except Exception:
                    pass

if __name__ == "__main__":
    Thread(target=run_flask, daemon=True).start()
    asyncio.run(sniffer())