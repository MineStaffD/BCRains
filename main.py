import asyncio
import json
import requests
import os
from playwright.async_api import async_playwright
from flask import Flask
from threading import Thread

# Настройки
WORKER_URL = "https://mybcbot.minestaffd.workers.dev/ws-event"
PORT = int(os.environ.get("PORT", 10000))

# Маленький веб-сервер, чтобы Render считал сервис живым
app = Flask(__name__)

@app.route('/')
def home():
    return "Sniffer is running!", 200

def run_flask():
    app.run(host="0.0.0.0", port=PORT)

async def sniffer():
    async with async_playwright() as p:
        print("🚀 Запуск браузера...")
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox"])
        context = await browser.new_context(user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36")
        page = await context.new_page()

        def on_web_socket(ws):
            print(f"📡 Соединение найдено: {ws.url}")
            ws.on("framereceived", lambda payload: handle_frame(payload))

        def handle_frame(payload):
            try:
                if "chat.rain" in payload:
                    data = json.loads(payload)
                    print("🌧 Рейн пойман! Отправка в воркер...")
                    requests.post(WORKER_URL, json=data, timeout=5)
            except:
                pass

        page.on("websocket", on_web_socket)
        
        while True:
            try:
                print("🌐 Загрузка сайта...")
                await page.goto("https://bandit.camp/", wait_until="networkidle", timeout=60000)
                print("✅ Мониторинг активен.")
                # Держим страницу открытой 1 час, потом перезагружаем для профилактики
                await asyncio.sleep(3600) 
            except Exception as e:
                print(f"⚠️ Ошибка, перезапуск через 10 сек: {e}")
                await asyncio.sleep(10)

if __name__ == "__main__":
    # Запускаем Flask в отдельном потоке
    Thread(target=run_flask).start()
    # Запускаем снайпер
    asyncio.run(sniffer())