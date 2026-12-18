import asyncio
import json
import os
import requests
from flask import Flask
from threading import Thread
from playwright.async_api import async_playwright
from playwright_stealth import stealth_async

WORKER_URL = "https://mybcbot.minestaffd.workers.dev/ws-event"
PORT = int(os.environ.get("PORT", 10000))

app = Flask(__name__)

@app.route('/')
def home():
    return "OK", 200

def run_flask():
    app.run(host="0.0.0.0", port=PORT)

def send_to_worker(data):
    try:
        res = requests.post(WORKER_URL, json=data, timeout=5)
        print(f"🚀 Запрос в воркер отправлен! Статус: {res.status_code}", flush=True)
    except Exception as e:
        print(f"⚠️ Ошибка отправки в воркер: {e}", flush=True)

def handle_frame(payload):
    try:
        if isinstance(payload, bytes):
            payload = payload.decode('utf-8', errors='ignore')

        if '"chat.rain"' in payload or '"chat.rain.finished"' in payload:
            data = json.loads(payload)
            event_type = data.get("a", [None])[0]

            if event_type in ["chat.rain", "chat.rain.finished"]:
                print(f"🌧 [СОБЫТИЕ РЕЙНА] {event_type} -> Шлем в Cloudflare!", flush=True)
                Thread(target=send_to_worker, args=(data,), daemon=True).start()
    except Exception:
        pass

async def sniffer():
    while True:
        browser = None
        try:
            print("🚀 Запуск Stealth-браузера...", flush=True)
            async with async_playwright() as p:
                browser = await p.chromium.launch(
                    headless=True,
                    args=[
                        "--no-sandbox",
                        "--disable-setuid-sandbox",
                        "--disable-dev-shm-usage",
                        "--disable-blink-features=AutomationControlled"
                    ]
                )
                context = await browser.new_context(
                    user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
                    viewport={"width": 1280, "height": 720}
                )
                page = await context.new_page()
                
                # Включаем скрытие автоматизации
                await stealth_async(page)

                def on_web_socket(ws):
                    print(f"📡 WebSocket подключен: {ws.url}", flush=True)
                    ws.on("framereceived", handle_frame)

                page.on("websocket", on_web_socket)

                print("🌐 Открываем bandit.camp...", flush=True)
                await page.goto("https://bandit.camp/", timeout=90000)

                # Ждем прохождения проверки Cloudflare, пока заголовок не станет нормальным
                for _ in range(30):
                    title = await page.title()
                    print(f"📄 Текущий заголовок: '{title}'", flush=True)
                    if "Just a moment" not in title and title != "":
                        print("🎉 Защита пройдена, сайт успешно загрузился!", flush=True)
                        break
                    await asyncio.sleep(2)

                # Бесконечный цикл поддержания страницы
                while True:
                    await asyncio.sleep(30)
                    await page.evaluate("1 + 1")

        except Exception as e:
            print(f"⚠️ Ошибка: {e}. Перезапуск через 10 сек...", flush=True)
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