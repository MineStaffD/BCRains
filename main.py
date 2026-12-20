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
PROFILE_DIR = "/app/chrome_profile"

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
    global last_internal_health_check
    while True:
        time.sleep(10)
        elapsed = time.time() - last_internal_health_check
        if elapsed > 150:
            print(f"🚨 [WATCHDOG] Зависание на {int(elapsed)}с (>150с). Перезапуск контейнера...")
            os._exit(1)

# ================= МГНОВЕННАЯ ОТПРАВКА ВОРКЕРУ =================
# Держим сессию открытой (HTTP Keep-Alive), чтобы не тратить время на TLS рукопожатия
http_opener = urllib.request.build_opener(urllib.request.HTTPHandler)

def send_to_worker_sync(payload_data):
    try:
        data_bytes = json.dumps(payload_data).encode("utf-8")
        req = urllib.request.Request(
            WORKER_URL,
            data=data_bytes,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "bc-sniffer/2.0",
                "Connection": "keep-alive"
            },
            method="POST"
        )
        with http_opener.open(req, timeout=5) as resp:
            print(f"🚀 [ВОРКЕР] Отправлено мгновенно! Код: {resp.status}")
    except Exception as err:
        print(f"❌ [ВОРКЕР] Ошибка отправки: {err}")

# ================= ФИЛЬТРАЦИЯ ТРАФИКА =================
async def route_filter(route):
    req = route.request
    url_lower = req.url.lower()

    if any(k in url_lower for k in ["cloudflare", "challenges", "turnstile", "cdn-cgi"]):
        await route.continue_()
        return

    if req.resource_type in ["image", "media", "font"]:
        await route.abort()
    else:
        await route.continue_()

# ================= СЕССИЯ PLAYWRIGHT =================
async def run_session():
    global last_internal_health_check, cleanup_after_rain_at

    print("🚀 Старт сессии Chromium (с постоянным профилем)...")
    session_start_time = time.time()
    cleanup_after_rain_at = None
    last_internal_health_check = time.time()
    ws_connected_event = asyncio.Event()

    os.makedirs(PROFILE_DIR, exist_ok=True)

    async with async_playwright() as p:
        # Запуск с постоянным профилем: сохраняет cf_clearance куки навсегда!
        context = await p.chromium.launch_persistent_context(
            user_data_dir=PROFILE_DIR,
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--disable-webgl",
                "--disable-3d-apis",
                "--mute-audio",
                "--disable-background-networking",
                "--disable-default-apps",
                "--disable-extensions",
                "--disable-sync",
                "--disable-translate",
                "--js-flags=--max-old-space-size=128",
                "--window-size=1280,720"
            ],
            viewport={"width": 1280, "height": 720},
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
            locale="en-US"
        )

        page = context.pages[0] if context.pages else await context.new_page()
        await stealth_async(page)
        page.set_default_timeout(15000)

        # Отключаем CSS-анимации для разгрузки процессора
        await page.add_init_script("""
            const disableAnimations = () => {
                const style = document.createElement('style');
                style.textContent = `
                    *, *::before, *::after {
                        animation: none !important;
                        transition: none !important;
                    }
                `;
                document.head && document.head.appendChild(style);
            };
            window.addEventListener('DOMContentLoaded', disableAnimations);
        """)

        await page.route("**/*", route_filter)

        def on_websocket(ws):
            if "bandit.camp" in ws.url:
                print(f"📡 WebSocket подключен: {ws.url}")
                ws_connected_event.set()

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
            await page.goto(TARGET_URL, wait_until="domcontentloaded", timeout=40000)
        except Exception as e:
            if "Timeout" in str(e):
                print("⚠️ Таймаут page.goto, продолжаем...")
            else:
                raise e

        # БЫСТРЫЙ ВХОД (1 секунда на итерацию)
        print("🔍 Ожидание входа...")
        for attempt in range(1, 35):
            last_internal_health_check = time.time()

            if ws_connected_event.is_set():
                print(f"⚡ Вход подтвержден по открытому WebSocket! (попытка {attempt})")
                break

            try:
                title = await page.title()
                if "Just a moment" not in title and "Cloudflare" not in title and "bandit" in title.lower():
                    try:
                        await asyncio.wait_for(ws_connected_event.wait(), timeout=5)
                        break
                    except asyncio.TimeoutError:
                        pass

                if "Just a moment" in title or "Cloudflare" in title:
                    el = await page.query_selector("iframe[src*='challenges.cloudflare.com']")
                    if el:
                        box = await el.bounding_box()
                        if box and box["width"] > 50:
                            print("👆 Клик по Turnstile...")
                            await page.mouse.click(box["x"] + 28, box["y"] + (box["height"] / 2))
            except Exception:
                pass

            await asyncio.sleep(1)

        if not ws_connected_event.is_set():
            raise RuntimeError("Таймаут: сокет не подключился.")

        print("🎯 Сниффер полностью готов и слушает чат 24/7.")

        # ================= ОСНОВНОЙ РАБОЧИЙ ЦИКЛ =================
        while True:
            await asyncio.sleep(30)
            last_internal_health_check = time.time()

            # ИСПРАВЛЕНИЕ: нативная проверка V8 без конфликтующего asyncio.wait_for
            try:
                res = await page.evaluate("1 + 1")
                if res != 2:
                    raise RuntimeError("JS V8 check failed")
            except Exception as e:
                print(f"⚠️ Ошибка проверки движка: {e}")
                raise e

            # Окно тишины (2.5 мин после окончания рейна)
            if cleanup_after_rain_at and time.time() >= cleanup_after_rain_at:
                print("✨ Окно тишины (2.5 мин после рейна). Плановый перезапуск ОЗУ...")
                break

            # Защита от деградации памяти (каждые 2.5 часа)
            if time.time() - session_start_time > 9000:
                print("⏰ Достигнут лимит 9000с. Плановый перезапуск...")
                break

        await context.close()

# ================= ТОЧКА ВХОДА =================
async def main():
    threading.Thread(target=run_flask, daemon=True).start()
    threading.Thread(target=watchdog_monitor, daemon=True).start()

    while True:
        try:
            await run_session()
        except Exception as err:
            print(f"⚠️ Ошибка сессии: {err}. Перезапуск через 2с...")
        finally:
            gc.collect()
            print("✨ Память процесса очищена.")
        await asyncio.sleep(2)

if __name__ == "__main__":
    asyncio.run(main())