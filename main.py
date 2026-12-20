import os
import json
import time
import asyncio
import logging
from aiohttp import web, ClientSession, ClientTimeout
from playwright.async_api import async_playwright

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

WORKER_URL = os.environ.get("WORKER_URL", "https://mybcbot.minestaffd.workers.dev/ws-event")
PORT = int(os.environ.get("PORT", 10000))

# Центральное состояние рейна в памяти Render
RAIN_STATE = {
    "active": False,
    "status": "Finished",
    "amount": "0.00",
    "started_at": 0,
    "duration": 180000,
    "manual_override": False,
    "updated_at": 0
}

rain_monitor_task = None
ws_connected_event = asyncio.Event()

# =============================================================================
# ВЕБ-СЕРВЕР AIOHTTP
# =============================================================================

async def handle_status(request):
    return web.json_response({
        "active": RAIN_STATE["active"],
        "status": RAIN_STATE["status"],
        "amount": RAIN_STATE["amount"],
        "startedAt": RAIN_STATE["started_at"],
        "duration": RAIN_STATE["duration"],
        "manualOverride": RAIN_STATE["manual_override"],
        "serverTime": int(time.time() * 1000)
    }, headers={
        "Access-Control-Allow-Origin": "*",
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        "Pragma": "no-cache"
    })

async def handle_set_status(request):
    global rain_monitor_task
    try:
        data = await request.json()
    except Exception:
        data = dict(request.query)

    now = int(time.time() * 1000)
    is_reset = str(data.get("reset", "")).lower() in ("true", "1")

    if is_reset:
        RAIN_STATE["manual_override"] = False
        RAIN_STATE["active"] = False
        RAIN_STATE["status"] = "Finished"
        RAIN_STATE["updated_at"] = now
        if rain_monitor_task and not rain_monitor_task.done():
            rain_monitor_task.cancel()
        logging.info("⚙️ [API] Статус сброшен в дефолт (/status reset)")
    else:
        new_active = str(data.get("active", "")).lower() in ("true", "1")
        RAIN_STATE["active"] = new_active
        RAIN_STATE["status"] = "Active" if new_active else "Finished"
        RAIN_STATE["manual_override"] = True
        RAIN_STATE["updated_at"] = now
        if new_active:
            if RAIN_STATE["amount"] == "0.00":
                RAIN_STATE["amount"] = "100.00"
            RAIN_STATE["started_at"] = now
        logging.info(f"⚙️ [API] Ручной оверрайд статуса: active={new_active}")

    return web.json_response({"success": True, "state": RAIN_STATE}, headers={"Access-Control-Allow-Origin": "*"})

# =============================================================================
# ВЕБХУКИ НА CLOUDFLARE WORKER
# =============================================================================

async def send_to_worker(event_type, payload_data):
    try:
        payload = {"event": event_type, "data": payload_data}
        timeout = ClientTimeout(total=5)
        async with ClientSession(timeout=timeout) as session:
            async with session.post(WORKER_URL, json=payload) as resp:
                if resp.status == 200:
                    logging.info(f"🚀 [WEBHOOK -> WORKER] Успешно отправлено: {event_type}")
                else:
                    logging.warning(f"⚠️ [WEBHOOK -> WORKER] Статус воркера: {resp.status}")
    except Exception as e:
        logging.error(f"❌ [WEBHOOK ERROR]: {e}")

# =============================================================================
# РЕАКТИВНЫЙ DOM МОНИТОР ОКОНЧАНИЯ РЕЙНА
# =============================================================================

async def monitor_rain_dom_finish(page, started_at_ms, duration_ms):
    logging.info("👀 [DOM MONITOR] Наблюдатель за плашкой рейна запущен...")
    await asyncio.sleep(4)

    disappeared_count = 0
    max_failsafe_time = (started_at_ms / 1000) + (duration_ms / 1000) + 45

    while True:
        try:
            await asyncio.sleep(1.5)

            if not RAIN_STATE["active"]:
                break

            # Проверяем наличие надписи рейна в DOM
            is_rain_banner_visible = await page.evaluate('''() => {
                const elements = Array.from(document.querySelectorAll('button, div, span, a'));
                return elements.some(el => {
                    const text = (el.innerText || '').toLowerCase();
                    const isRainRelated = text.includes('join now to get free scrap') || 
                                          text.includes('free scrap based') || 
                                          text.includes('rakeback rain') ||
                                          text.includes('rain ending in') ||
                                          (text.includes('joined') && text.includes('$'));
                    
                    if (!isRainRelated) return false;
                    const rect = el.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0 && window.getComputedStyle(el).visibility !== 'hidden';
                });
            }''')

            if not is_rain_banner_visible:
                disappeared_count += 1
                logging.info(f"🔍 [DOM MONITOR] Элемент рейна не найден ({disappeared_count}/2)...")
                if disappeared_count >= 2:
                    logging.info("🏁 [DOM MONITOR] Рейн окончен (баннер пропал из DOM)!")
                    await finalize_rain()
                    break
            else:
                disappeared_count = 0

            # Страховка по максимальному времени
            if time.time() > max_failsafe_time:
                logging.warning("⚠️ [DOM MONITOR] Страховочный таймаут истек. Финализация.")
                await finalize_rain()
                break

        except asyncio.CancelledError:
            break
        except Exception as e:
            logging.error(f"❌ [DOM MONITOR ERROR]: {e}")
            await asyncio.sleep(2)

async def finalize_rain():
    RAIN_STATE["active"] = False
    RAIN_STATE["status"] = "Finished"
    RAIN_STATE["manual_override"] = False
    RAIN_STATE["updated_at"] = int(time.time() * 1000)

    await send_to_worker("finish", {
        "amount": RAIN_STATE["amount"],
        "status": "Finished"
    })

# =============================================================================
# ОБРАБОТКА WEBSOCKET ПАКЕТОВ
# =============================================================================

async def handle_ws_frame(frame_text, page):
    global rain_monitor_task
    try:
        if not frame_text.startswith('a["'):
            return

        raw_json = json.loads(frame_text[1:])
        if not isinstance(raw_json, list) or len(raw_json) < 2:
            return

        event_type = raw_json[0]
        event_data = raw_json[1] if isinstance(raw_json[1], dict) else {}
        now = int(time.time() * 1000)

        # 1. СТАРТ РЕЙНА
        if event_type == "chat.rain":
            raw_val = event_data.get("value") or event_data.get("totalValue") or event_data.get("amount") or 0
            formatted_amount = f"{(float(raw_val) / 100):.2f}"
            duration = int(event_data.get("duration") or 180000)
            started_at = int(event_data.get("startedAt") or now)

            logging.info(f"🌧 [WS] СТАРТ РЕЙНА! Сумма: {formatted_amount}$, Длительность: {duration/1000}с")

            RAIN_STATE["manual_override"] = False
            RAIN_STATE["active"] = True
            RAIN_STATE["status"] = "Active"
            RAIN_STATE["amount"] = formatted_amount
            RAIN_STATE["started_at"] = started_at
            RAIN_STATE["duration"] = duration
            RAIN_STATE["updated_at"] = now

            await send_to_worker("start", {
                "amount": formatted_amount,
                "duration": duration,
                "startedAt": started_at
            })

            if rain_monitor_task and not rain_monitor_task.done():
                rain_monitor_task.cancel()
            rain_monitor_task = asyncio.create_task(monitor_rain_dom_finish(page, started_at, duration))

        # 2. ДОНАТ (TIP)
        elif event_type in ("chat.rain.tip", "chat.rain.tipped"):
            if not RAIN_STATE["active"]:
                return

            tip_raw = event_data.get("amount") or event_data.get("value") or event_data.get("tip") or 0
            tip_val = float(tip_raw) / 100
            current_val = float(RAIN_STATE["amount"] or 0)
            new_amount = f"{(current_val + tip_val):.2f}"

            logging.info(f"💸 [WS] ДОНАТ В РЕЙН (+{tip_val:.2f}$)! Банк: {new_amount}$")

            RAIN_STATE["amount"] = new_amount
            RAIN_STATE["updated_at"] = now

            await send_to_worker("tip", {
                "amount": new_amount,
                "tipAdded": f"{tip_val:.2f}"
            })

    except Exception:
        pass

# =============================================================================
# ПРОХОЖДЕНИЕ CLOUDFLARE TURNSTILE
# =============================================================================

async def solve_cloudflare(page):
    """Автоматически решает Turnstile / Cloudflare Challenge"""
    for attempt in range(40):
        try:
            title = await page.title()
            if "Just a moment" not in title and "Cloudflare" not in title:
                # Проверяем, есть ли сокет или элементы сайта
                if ws_connected_event.is_set():
                    logging.info("✅ [CLOUDFLARE] Успешно пройден! Сайт bandit.camp активен.")
                    return True

            logging.info(f"⏳ [CLOUDFLARE] Обнаружена защита Cloudflare ({title}). Попытка решения {attempt+1}/40...")

            # Ищем Turnstile чекбокс во фреймах
            for frame in page.frames:
                try:
                    checkbox = frame.locator('input[type="checkbox"], .ctp-checkbox-label, #challenge-stage')
                    if await checkbox.count() > 0 and await checkbox.first.is_visible():
                        logging.info("🎯 [CLOUDFLARE] Найден чекбокс капчи, кликаем...")
                        await checkbox.first.click(delay=150)
                        await asyncio.sleep(2)
                        break
                except Exception:
                    pass

            # Клик по центру возможного виджета
            turnstile_div = page.locator('div[class*="turnstile"], #cf-turnstile, iframe[src*="cloudflare"]')
            if await turnstile_div.count() > 0 and await turnstile_div.first.is_visible():
                box = await turnstile_div.first.bounding_box()
                if box:
                    await page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)

        except Exception as e:
            logging.debug(f"Cloudflare loop error: {e}")

        await asyncio.sleep(2)
    return False

# =============================================================================
# БРАУЗЕР PLAYWRIGHT 24/7
# =============================================================================

async def run_playwright():
    async with async_playwright() as p:
        logging.info("🚀 Запуск Chromium с защитой от детекта...")
        browser = await p.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--use-gl=swiftshader",
                "--mute-audio",
                "--disable-background-networking",
                "--disable-default-apps",
                "--disable-extensions",
                "--disable-sync",
                "--disable-translate",
                "--disable-blink-features=AutomationControlled",
                "--window-size=1280,720"
            ]
        )
        context = await browser.new_context(
            viewport={"width": 1280, "height": 720},
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36"
        )

        # Скрываем признаки автоматизации
        await context.add_init_script("""
            Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
            window.chrome = { runtime: {} };
            Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3] });
            Object.defineProperty(navigator, 'languages', { get: () => ['en-US', 'en'] });
        """)

        page = await context.new_page()

        # Блокируем медиа для экономии оперативной памяти (< 200MB)
        async def route_filter(route):
            if route.request.resource_type in ["image", "media", "font"]:
                await route.abort()
            else:
                await route.continue_()
        await page.route("**/*", route_filter)

        # Слушаем WebSockets
        def on_websocket(ws):
            logging.info(f"🔌 WebSocket подключен: {ws.url}")
            if "bandit.camp" in ws.url:
                ws_connected_event.set()
                logging.info("🎉 [SUCCESS] Подключен целевой сокет bandit.camp!")
            ws.on("framereceived", lambda payload: asyncio.create_task(handle_ws_frame(payload, page)))

        page.on("websocket", on_websocket)

        logging.info("🌐 Переход на сайт bandit.camp...")
        try:
            await page.goto("https://bandit.camp/", wait_until="domcontentloaded", timeout=45000)
        except Exception as e:
            logging.warning(f"Goto note: {e}")

        # Проходим Cloudflare
        await solve_cloudflare(page)

        # Бесконечный цикл поддержания активности
        while True:
            await asyncio.sleep(60)
            try:
                # Легкий пинг страницы без нагрузки на CPU
                await page.evaluate("1 + 1")
            except Exception:
                pass

# =============================================================================
# ТОЧКА ВХОДА
# =============================================================================

async def main():
    app = web.Application()
    app.router.add_get("/", lambda r: web.Response(text="Sniffer is alive!"))
    app.router.add_get("/status", handle_status)
    app.router.add_post("/set-status", handle_set_status)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logging.info(f"🌍 Веб-сервер активен на порту {PORT}")

    await run_playwright()

if __name__ == "__main__":
    asyncio.run(main())