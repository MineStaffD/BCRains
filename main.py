import asyncio
import json
import os
import requests
from flask import Flask
from threading import Thread
from playwright.async_api import async_playwright

WORKER_URL = "https://mybcbot.minestaffd.workers.dev/ws-event"
PORT = int(os.environ.get("PORT", 10000))

app = Flask(__name__)

@app.route('/')
def home():
    return "Sniffer is running!", 200

def run_flask():
    app.run(host="0.0.0.0", port=PORT)

async def sniffer():
    while True:
        try:
            print("🚀 Запуск оптимизированного браузера...", flush=True)
            async with async_playwright() as p:
                # Специальные флаги для работы на 512MB RAM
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
                        "--js-flags=--max-old-space-size=256"
                    ]
                )
                context = await browser.new_context(
                    user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
                )
                page = await context.new_page()

                def on_web_socket(ws):
                    print(f"📡 WebSocket подключен: {ws.url}", flush=True)
                    ws.on("framereceived", handle_frame)

                def handle_frame(payload):
                    try:
                        if "chat.rain" in payload:
                            data = json.loads(payload)
                            print("🌧 [РЕЙН] Поймали событие! Передаем в воркер...", flush=True)
                            requests.post(WORKER_URL, json=data, timeout=5)
                    except Exception:
                        pass

                page.on("websocket", on_web_socket)

                print("🌐 Загрузка bandit.camp...", flush=True)
                await page.goto("https://bandit.camp/", wait_until="domcontentloaded", timeout=90000)
                print("✅ Мониторинг успешно запущен и слушает сокеты!", flush=True)

                # Бесконечный цикл поддержания страницы
                while True:
                    await asyncio.sleep(60)
                    await page.evaluate("1 + 1")

        except Exception as e:
            print(f"⚠️ Ошибка: {e}. Перезапуск цикла через 5 секунд...", flush=True)
            await asyncio.sleep(5)

if __name__ == "__main__":
    Thread(target=run_flask, daemon=True).start()
    asyncio.run(sniffer())