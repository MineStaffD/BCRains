import os
import json
import time
import asyncio
import logging
from aiohttp import web, ClientSession, ClientTimeout
from playwright.async_api import async_playwright

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

# Воркер для отправки уведомлений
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
current_page = None

# =============================================================================
# ВЕБ-СЕРВЕР (AIOHTTP) ДЛЯ СТАТУСА И КОМАНД
# =============================================================================

async def handle_status(request):
    """Эндпоинт моментальной отдачи статуса для test.py и Cloudflare Worker"""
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
    """Эндпоинт ручной смены статуса через команды /status true/false/reset"""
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
# ОТПРАВКА ВЕБХУКОВ НА CLOUDFLARE WORKER
# =============================================================================

async def send_to_worker(event_type, payload_data):
    """Отправляет событие воркеру для мгновенного обновления Telegram"""
    try:
        payload = {"event": event_type, "data": payload_data}
        timeout = ClientTimeout(total=5)
        async with ClientSession(timeout=timeout) as session:
            async with session.post(WORKER_URL, json=payload) as resp:
                if resp.status == 200:
                    logging.info(f"🚀 [WEBHOOK -> WORKER] Успешно отправлено событие: {event_type}")
                else:
                    logging.warning(f"⚠️ [WEBHOOK -> WORKER] Код ответа воркера: {resp.status}")
    except Exception as e:
        logging.error(f"❌ [WEBHOOK ERROR]: {e}")

# =============================================================================
# РЕАКТИВНЫЙ НАБЛЮДАТЕЛЬ ЗА DOM ДЛЯ ДЕТЕКЦИИ ОКОНЧАНИЯ РЕЙНА
# =============================================================================

async def monitor_rain_dom_finish(page, started_at_ms, duration_ms):
    """
    Не спит по таймеру!
    Каждые 1.5 сек проверяет фактическое наличие баннера/кнопки сбора рейна в DOM.
    """
    logging.info("👀 [DOM MONITOR] Запущен наблюдатель за элементами рейна на сайте...")
    # Ждём 4 секунды после сокета, чтобы сайт точно отрисовал плашку
    await asyncio.sleep(4)

    disappeared_count = 0
    max_failsafe_time = (started_at_ms / 1000) + (duration_ms / 1000) + 45

    while True:
        try:
            await asyncio.sleep(1.5)

            # Проверяем, не сбросили ли статус вручную
            if not RAIN_STATE["active"]:
                logging.info("🛑 [DOM MONITOR] Наблюдение остановлено (статус уже не active).")
                break

            # Ищем активный баннер или кнопку рейна на странице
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
                    const isVisible = rect.width > 0 && rect.height > 0 && window.getComputedStyle(el).visibility !== 'hidden';
                    return isVisible;
                });
            }''')

            if not is_rain_banner_visible:
                disappeared_count += 1
                logging.info(f"🔍 [DOM MONITOR] Элемент рейна не найден в DOM ({disappeared_count}/2)...")
                if disappeared_count >= 2:
                    logging.info("🏁 [DOM MONITOR] Баннер рейна полностью исчез! Фиксируем окончание рейна.")
                    await finalize_rain()
                    break
            else:
                disappeared_count = 0

            # Страховочный таймаут на случай критического зависания скрипта на сайте
            if time.time() > max_failsafe_time:
                logging.warning("⚠️ [DOM MONITOR] Сработал страховочный таймаут. Завершаем рейн.")
                await finalize_rain()
                break

        except asyncio.CancelledError:
            logging.info("🛑 [DOM MONITOR] Таска наблюдения отменена.")
            break
        except Exception as e:
            logging.error(f"❌ [DOM MONITOR ERROR]: {e}")
            await asyncio.sleep(2)

async def finalize_rain():
    """Переключает статус в Finished и уведомляет воркер"""
    RAIN_STATE["active"] = False
    RAIN_STATE["status"] = "Finished"
    RAIN_STATE["manual_override"] = False
    RAIN_STATE["updated_at"] = int(time.time() * 1000)

    await send_to_worker("finish", {
        "amount": RAIN_STATE["amount"],
        "status": "Finished"
    })

# =============================================================================
# ПАРСИНГ WEBSOCKET В PLAYWRIGHT
# =============================================================================

async def handle_ws_frame(frame_text, page):
    global rain_monitor_task
    try:
        # SockJS пакеты имеют вид: a["event_name", {...}]
        if not frame_text.startswith('a["'):
            return

        raw_json = json.loads(frame_text[1:])
        if not isinstance(raw_json, list) or len(raw_json) < 2:
            return

        event_type = raw_json[0]
        event_data = raw_json[1] if isinstance(raw_json[1], dict) else {}

        now = int(time.time() * 1000)

        # ----------------- 1. СТАРТ РЕЙНА (chat.rain) -----------------
        if event_type == "chat.rain":
            raw_val = event_data.get("value") or event_data.get("totalValue") or event_data.get("amount") or 0
            formatted_amount = f"{(float(raw_val) / 100):.2f}"
            duration = int(event_data.get("duration") or 180000)
            started_at = int(event_data.get("startedAt") or now)

            logging.info(f"🌧 [WS DETECTED] НАЧАЛО РЕЙНА! Сумма: {formatted_amount}$, Длительность: {duration/1000}с")

            # Сбрасываем любой ручной /status false
            RAIN_STATE["manual_override"] = False
            RAIN_STATE["active"] = True
            RAIN_STATE["status"] = "Active"
            RAIN_STATE["amount"] = formatted_amount
            RAIN_STATE["started_at"] = started_at
            RAIN_STATE["duration"] = duration
            RAIN_STATE["updated_at"] = now

            # Уведомляем воркер (он отправит новое сообщение в Telegram)
            await send_to_worker("start", {
                "amount": formatted_amount,
                "duration": duration,
                "startedAt": started_at
            })

            # Запускаем отслеживание финиша через DOM
            if rain_monitor_task and not rain_monitor_task.done():
                rain_monitor_task.cancel()
            rain_monitor_task = asyncio.create_task(monitor_rain_dom_finish(page, started_at, duration))

        # ----------------- 2. ДОНАТ В РЕЙН (chat.rain.tip) -----------------
        elif event_type in ("chat.rain.tip", "chat.rain.tipped"):
            if not RAIN_STATE["active"]:
                return

            tip_raw = event_data.get("amount") or event_data.get("value") or event_data.get("tip") or 0
            tip_val = float(tip_raw) / 100
            current_val = float(RAIN_STATE["amount"] or 0)
            new_amount = f"{(current_val + tip_val):.2f}"

            logging.info(f"💸 [WS DETECTED] ДОНАТ В РЕЙН (+{tip_val:.2f}$)! Новый банк: {new_amount}$")

            RAIN_STATE["amount"] = new_amount
            RAIN_STATE["updated_at"] = now

            # Уведомляем воркер (он ОТРЕДАКТИРУЕТ старое сообщение в Telegram)
            await send_to_worker("tip", {
                "amount": new_amount,
                "tipAdded": f"{tip_val:.2f}"
            })

    except Exception as e:
        logging.debug(f"WS frame parse skip: {e}")

# =============================================================================
# ЗАПУСК БРАУЗЕРА PLAYWRIGHT
# =============================================================================

async def run_playwright():
    global current_page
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
                "--disable-blink-features=AutomationControlled"
            ]
        )
        context = await browser.new_context(
            viewport={"width": 1280, "height": 720},
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
        )
        page = await context.new_page()
        current_page = page

        # Перехват WebSocket
        def on_websocket(ws):
            logging.info(f"🔌 WebSocket подключен: {ws.url}")
            ws.on("framereceived", lambda payload: asyncio.create_task(handle_ws_frame(payload, page)))

        page.on("websocket", on_websocket)

        logging.info("🌐 Переход на сайт bandit.camp...")
        try:
            await page.goto("https://bandit.camp/", wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            logging.warning(f"Goto warning (нормально для фонового сокета): {e}")

        # Держим контекст живым 24/7
        while True:
            await asyncio.sleep(60)

# =============================================================================
# ТОЧКА ВХОДА
# =============================================================================

async def main():
    app = web.Application()
    app.router.add_get("/", lambda r: web.Response(text="Render Sniffer is running!"))
    app.router.add_get("/status", handle_status)
    app.router.add_post("/set-status", handle_set_status)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logging.info(f"🌍 Веб-сервер активен на порту {PORT}")

    # Запускаем браузер в параллельном таске
    await run_playwright()

if __name__ == "__main__":
    asyncio.run(main())