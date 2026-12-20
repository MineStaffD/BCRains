# -*- coding: utf-8 -*-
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
            print(f"🚨 [WATCHDOG] Зависание на {int(elapsed)}с (>150с). Принудительный перезапуск контейнера...")
            os._exit(1)

# ================= МГНОВЕННАЯ ОТПРАВКА ВОРКЕРУ =================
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
            print(f"🚀 [ВОРКЕР] Отправлено успешно! Код: {resp.status}")
    except Exception as err:
        print(f"❌ [ВОРКЕР] Ошибка отправки: {err}")

# ================= ФИЛЬТРАЦИЯ ТРАФИКА =================
async def route_filter(route):
    try:
        req = route.request
        url_lower = req.url.lower()

        # Пропускаем служебные запросы Cloudflare
        if any(k in url_lower for k in ["cloudflare", "challenges", "turnstile", "cdn-cgi"]):
            await route.continue_()
            return

        # Блокируем картинки, медиа и шрифты сайта для экономии ОЗУ
        if req.resource_type in ["image", "media", "font"]:
            await route.abort()
        else:
            await route.continue_()
    except Exception:
        # Игнорируем ошибки при закрытии страницы
        pass

# ================= СЕССИЯ PLAYWRIGHT =================
async def run_session():
    global last_internal_health_check, cleanup_after_rain_at

    print("🚀 Старт новой сессии Chromium...")
    session_start_time = time.time()
    cleanup_after_rain_at = None
    last_internal_health_check = time.time()
    ws_connected_event = asyncio.Event()

    rain_finish_task = None

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--disable-webgl",
                "--disable-3d-apis",
                "--mute-audio",
                "--no-first-run",
                "--disable-background-networking",
                "--disable-default-apps",
                "--disable-extensions",
                "--disable-sync",
                "--disable-translate",
                "--disable-blink-features=AutomationControlled",
                "--js-flags=--max-old-space-size=128",
                "--window-size=1280,720"
            ]
        )

        context = await browser.new_context(
            viewport={"width": 1280, "height": 720},
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
            locale="en-US"
        )

        page = await context.new_page()
        await stealth_async(page)
        page.set_default_timeout(20000)

        # Отключаем анимации для экономии CPU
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

        # Точный таймер окончания рейна
        async def trigger_rain_finish_timer(delay_sec):
            try:
                await asyncio.sleep(delay_sec)
                print(f"🏁 [ФИНИШ]: Время рейна ({delay_sec}с) вышло! Отправляем chat.rain.finished в воркер...")
                finish_payload = {"a": ["chat.rain.finished", {}]}
                await asyncio.to_thread(send_to_worker_sync, finish_payload)

                global cleanup_after_rain_at
                cleanup_after_rain_at = time.time() + 150
                print("⏳ Плановый перезапуск ОЗУ назначен через 150 секунд.")
            except asyncio.CancelledError:
                pass

        # Перехват WebSocket
        def on_websocket(ws):
            nonlocal rain_finish_task

            if "bandit.camp" in ws.url:
                print(f"📡 WebSocket подключен: {ws.url}")
                ws_connected_event.set()

                def on_frame(payload):
                    nonlocal rain_finish_task
                    global cleanup_after_rain_at, last_internal_health_check
                    last_internal_health_check = time.time()

                    if not isinstance(payload, str):
                        return

                    if payload.startswith("a[") or "chat.rain" in payload or "rain" in payload:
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
                                event_payload = {}

                                if isinstance(parsed, list) and len(parsed) >= 2:
                                    event_name = parsed[0]
                                    event_payload = parsed[1] if isinstance(parsed[1], dict) else {}
                                elif isinstance(parsed, dict) and "a" in parsed and len(parsed["a"]) >= 2:
                                    event_name = parsed["a"][0]
                                    event_payload = parsed["a"][1] if isinstance(parsed["a"][1], dict) else {}

                                if not event_name or not str(event_name).startswith("chat.rain"):
                                    continue

                                if event_name == "chat.rain.userCount":
                                    continue

                                # 1. СТАРТ РЕЙНА
                                if event_name == "chat.rain":
                                    cleanup_after_rain_at = None
                                    duration_ms = event_payload.get("duration", 180000)
                                    duration_sec = duration_ms / 1000.0

                                    val = event_payload.get("value", 0) / 100.0
                                    print(f"🌧 [WS РЕЙН СТАРТ]: chat.rain (Сумма: ${val:.2f}, Длительность: {duration_sec}с)")

                                    if rain_finish_task and not rain_finish_task.done():
                                        rain_finish_task.cancel()
                                    rain_finish_task = asyncio.create_task(trigger_rain_finish_timer(duration_sec))

                                    data_to_send = parsed if isinstance(parsed, dict) else {"a": parsed}
                                    asyncio.create_task(asyncio.to_thread(send_to_worker_sync, data_to_send))

                                # 2. ФИНИШ ОТ СЕРВЕРА
                                elif event_name in ["chat.rain.finished", "chat.rain.ended", "chat.rain.finish"]:
                                    print(f"🏁 [WS ФИНИШ ОТ СЕРВЕРА]: {event_name}")
                                    if rain_finish_task and not rain_finish_task.done():
                                        rain_finish_task.cancel()

                                    cleanup_after_rain_at = time.time() + 150
                                    print("⏳ Плановый перезапуск ОЗУ назначен через 150 секунд.")

                                    data_to_send = {"a": ["chat.rain.finished", event_payload]}
                                    asyncio.create_task(asyncio.to_thread(send_to_worker_sync, data_to_send))

                                # 3. ДОНАТЫ В РЕЙН (TIP)
                                else:
                                    print(f"💸 [WS РЕЙН СОБЫТИЕ]: {event_name}")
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
                print("⚠️ Таймаут page.goto, продолжаем...")
            else:
                raise e

        # ================= ОЖИДАНИЕ ВХОДА И СОКЕТА (ДО 120 СЕКУНД) =================
        print("🔍 Ожидание сокета и проверка Cloudflare...")
        for attempt in range(1, 61):
            last_internal_health_check = time.time()

            if ws_connected_event.is_set():
                print(f"⚡ Вход подтвержден по открытому WebSocket! (попытка {attempt})")
                break

            try:
                title = await page.title()

                # Если висит проверка Cloudflare
                if "Just a moment" in title or "Cloudflare" in title:
                    print(f"📄 [{attempt}/60] Висит Cloudflare ('{title}'). Ищем чекбокс Turnstile...")

                    # 1. Попытка клика через frame_locator
                    try:
                        locator = page.frame_locator("iframe[src*='challenges.cloudflare.com']").locator("input[type='checkbox'], #challenge-stage, .ctp-checkbox-label")
                        if await locator.count() > 0:
                            await locator.first.click(timeout=1500)
                            print("👆 Клик по чекбоксу Turnstile (locator)!")
                    except Exception:
                        pass

                    # 2. Попытка клика по координатам виджета
                    try:
                        for ifr in await page.query_selector_all("iframe"):
                            src = (await ifr.get_attribute("src")) or ""
                            if "challenges.cloudflare.com" in src or "turnstile" in src:
                                box = await ifr.bounding_box()
                                if box and box["width"] > 50 and box["height"] > 20:
                                    print(f"👆 Клик по координатам Turnstile ({int(box['width'])}x{int(box['height'])})...")
                                    await page.mouse.click(box["x"] + 28, box["y"] + (box["height"] / 2))
                                    break
                    except Exception:
                        pass

                else:
                    print(f"📄 [{attempt}/60] Заголовок сайта: '{title}'. Ждем подключение сокета...")

            except Exception:
                pass

            await asyncio.sleep(2)

        if not ws_connected_event.is_set():
            raise RuntimeError("Таймаут: сокет не подключился за 120 секунд.")

        print("🎯 Сниффер полностью готов и слушает чат 24/7.")

        # ================= ОСНОВНОЙ РАБОЧИЙ ЦИКЛ =================
        while True:
            await asyncio.sleep(30)
            last_internal_health_check = time.time()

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

        try:
            await page.unroute("**/*")
        except Exception:
            pass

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
            print(f"⚠️ Ошибка сессии: {err}. Перезапуск через 5с...")
        finally:
            gc.collect()
            print("✨ Память процесса очищена.")
        await asyncio.sleep(5)

if __name__ == "__main__":
    asyncio.run(main())