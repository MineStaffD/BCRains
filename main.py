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

# Центральное состояние рейна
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
# ВЕБ-СЕРВЕР (БЕЗ СПАМА В ЛОГАХ)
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
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"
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
            RAIN_STATE["started_at"] = now
            if RAIN_STATE["amount"] == "0.00":
                RAIN_STATE["amount"] = "100.00"
        logging.info(f"⚙️ [API] Ручной оверрайд: active={new_active}")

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
                    logging.info(f"🚀 [WEBHOOK -> WORKER] Отправлено: {event_type}")
    except Exception as e:
        logging.error(f"❌ [WEBHOOK ERROR]: {e}")

# =============================================================================
# DOM МОНИТОР ОКОНЧАНИЯ РЕЙНА
# =============================================================================

async def monitor_rain_dom_finish(page, started_at_ms, duration_ms):
    logging.info("👀 [DOM MONITOR] Наблюдение за окончанием рейна запущено...")
    await asyncio.sleep(4)

    disappeared_count = 0
    max_failsafe_time = (started_at_ms / 1000) + (duration_ms / 1000) + 45

    while True:
        try:
            await asyncio.sleep(1.5)

            if not RAIN_STATE["active"]:
                break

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
                if disappeared_count >= 2:
                    logging.info("🏁 [DOM MONITOR] Рейн окончен (плашка пропала с сайта)!")
                    await finalize_rain()
                    break
            else:
                disappeared_count = 0

            if time.time() > max_failsafe_time:
                logging.warning("⚠️ [DOM MONITOR] Страховочный таймаут истек. Финализация.")
                await finalize_rain()
                break

        except asyncio.CancelledError:
            break
        except Exception:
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
# ПАРСИНГ WEBSOCKET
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

        # 1. СТАРТ
        if event_type == "chat.rain":
            raw_val = event_data.get("value") or event_data.get("totalValue") or event_data.get("amount") or 0
            formatted_amount = f"{(float(raw_val) / 100):.2f}"
            duration = int(event_data.get("duration") or 180000)
            started_at = int(event_data.get("startedAt") or now)

            logging.info(f"🌧 [WS] СТАРТ РЕЙНА: {formatted_amount}$")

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

            logging.info(f"💸 [WS] ДОНАТ: +{tip_val:.2f}$ | Всего: {new_amount}$")

            RAIN_STATE["amount"] = new_amount
            RAIN_STATE["updated_at"] = now

            await send_to_worker("tip", {
                "amount": new_amount,
                "tipAdded": f"{tip_val:.2f}"
            })

    except Exception:
        pass

# =============================================================================
# ОБХОД КАПЧИ
# =============================================================================

async def solve_cloudflare(page):
    try:
        for frame in page.frames:
            try:
                cb = frame.locator('input[type="checkbox"], #challenge-stage, .ctp-checkbox-label, div.mark')
                if await cb.count() > 0 and await cb.first.is_visible():
                    logging.info("🎯 [CLOUDFLARE] Обнаружен чекбокс капчи, кликаем...")
                    await cb.first.click(delay=100)
                    return True
            except Exception:
                pass

        cf_widget = page.locator('#cf-turnstile, iframe[src*="cloudflare"], #challenge-stage')
        if await cf_widget.count() > 0 and await cf_widget.first.is_visible():
            box = await cf_widget.first.bounding_box()
            if box:
                await page.mouse.click(box["x"] + 30, box["y"] + box["height"] / 2)
                return True
    except Exception:
        pass
    return False

# =============================================================================
# БРАУЗЕР PLAYWRIGHT С КОНТРОЛЕМ ОЗУ (<200 МБ)
# =============================================================================

async def run_playwright():
    async with async_playwright() as p:
        logging.info("🚀 Запуск Chromium Playwright...")
        browser = await p.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--use-gl=swiftshader",
                "--mute-audio",
                "--js-flags=--max-old-space-size=128",
                "--disable-blink-features=AutomationControlled",
                "--window-size=1280,720"
            ]
        )
        context = await browser.new_context(
            viewport={"width": 1280, "height": 720},
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36"
        )

        await context.add_init_script("""
            Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
            window.chrome = { runtime: {} };
        """)

        page = await context.new_page()

        # УМНЫЙ ФИЛЬТР: капче разрешаем картинки, сайту блокируем медиа (спасает от OOM)
        async def route_filter(route):
            req_url = route.request.url.lower()

            # 1. Разрешаем ресурсы для прохождения Cloudflare Turnstile
            if "challenges.cloudflare.com" in req_url or "challenge-platform" in req_url:
                await route.continue_()
                return

            # 2. Наглухо блокируем аналитику и чаты
            if any(bad in req_url for bad in ["intercom.io", "sentry.io", "google-analytics", "hotjar", "crisp.chat"]):
                await route.abort()
                return

            # 3. Блокируем тяжелые картинки скинов, видео и шрифты самого сайта bandit.camp
            if route.request.resource_type in ["image", "media", "font"]:
                await route.abort()
                return

            await route.continue_()

        await page.route("**/*", route_filter)

        def on_websocket(ws):
            if "bandit.camp" in ws.url:
                ws_connected_event.set()
                logging.info("🎉 [SUCCESS] Подключен боевой сокет api.bandit.camp!")
            ws.on("framereceived", lambda payload: asyncio.create_task(handle_ws_frame(payload, page)))

        page.on("websocket", on_websocket)

        logging.info("🌐 Переход на bandit.camp...")
        try:
            await page.goto("https://bandit.camp/", wait_until="domcontentloaded", timeout=40000)
        except Exception:
            pass

        # Первый проход капчи
        for _ in range(15):
            if ws_connected_event.is_set():
                break
            await solve_cloudflare(page)
            await asyncio.sleep(1.5)

        # WATCHDOG 24/7 С БЫСТРЫМ РЕЛОАДОМ И ОЧИСТКОЙ ПАМЯТИ
        last_mem_clean = time.time()
        while True:
            await asyncio.sleep(10)

            # Если сокет почему-то потерялся — быстрый релоад без зависания
            if not ws_connected_event.is_set():
                logging.warning("⚠️ [WATCHDOG] Сокет не активен, быстрый релоад...")
                try:
                    await page.reload(wait_until="commit", timeout=10000)
                    for _ in range(6):
                        if ws_connected_event.is_set():
                            break
                        await solve_cloudflare(page)
                        await asyncio.sleep(1.5)
                except Exception as e:
                    logging.debug(f"Reload notice: {e}")
            else:
                # Регулярная сборка мусора V8 каждые 3 минуты (чтобы контейнер не перезагружался)
                if time.time() - last_mem_clean > 180:
                    try:
                        await page.evaluate("window.gc && window.gc()")
                    except Exception:
                        pass
                    last_mem_clean = time.time()

# =============================================================================
# ТОЧКА ВХОДА
# =============================================================================

async def main():
    app = web.Application()
    app.router.add_get("/", lambda r: web.Response(text="Sniffer is alive!"))
    app.router.add_get("/status", handle_status)
    app.router.add_post("/set-status", handle_set_status)

    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logging.info(f"🌍 Веб-сервер запущен на порту {PORT} (Access-логи отключены)")

    await run_playwright()

if __name__ == "__main__":
    asyncio.run(main())