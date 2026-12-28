"""
stealth.py — минимальный набор анти-детекта без внешних зависимостей.

Заменяет playwright-stealth: тот несовместим с новыми версиями Playwright
(модуль stealth_async убран с 1.44), а тянуть старый playwright ради обёртки
на Render не имеет смысла.

Использование:
    from stealth import apply_stealth
    await apply_stealth(page)
"""

STEALTH_JS = """
(() => {
    const define = (obj, prop, getter) => {
        try {
            Object.defineProperty(obj, prop, { get: getter, configurable: true });
        } catch (e) {}
    };

    // navigator.webdriver — главный признак автоматизации
    define(navigator, 'webdriver', () => false);

    // Плагины: в headless их обычно ноль, для живого Chrome это красный флаг
    const fakePlugins = [
        { name: 'PDF Viewer', filename: 'internal-pdf-viewer', description: 'Portable Document Format' },
        { name: 'Chrome PDF Viewer', filename: 'internal-pdf-viewer', description: 'Portable Document Format' },
        { name: 'Chromium PDF Viewer', filename: 'internal-pdf-viewer', description: 'Portable Document Format' },
    ];
    const pluginArray = fakePlugins.map(p => Object.assign(Object.create(Plugin.prototype), p));
    define(navigator, 'plugins', () => {
        const arr = pluginArray.slice();
        arr.item = i => arr[i] || null;
        arr.namedItem = n => arr.find(p => p.name === n) || null;
        arr.refresh = () => {};
        return arr;
    });

    // Языки и локаль — типичный headless отдаёт только en-US
    define(navigator, 'languages', () => ['ru-RU', 'ru', 'en-US', 'en']);

    // Chrome-специфичный объект, который есть у настоящего браузера
    if (!window.chrome) {
        window.chrome = { runtime: {}, loadTimes: () => {}, csi: () => {}, app: { isInstalled: false } };
    }

    // Permissions.query для notifications в headless ведёт себя иначе
    if (navigator.permissions && navigator.permissions.query) {
        const original = navigator.permissions.query.bind(navigator.permissions);
        navigator.permissions.query = (params) => {
            if (params && params.name === 'notifications') {
                return Promise.resolve({ state: Notification.permission, onchange: null });
            }
            return original(params);
        };
    }

    // Небольшая правка vendor
    define(navigator, 'vendor', () => 'Google Inc.');

    // Функция toString не должна палить подменённые getter'ы
    const origToString = Function.prototype.toString;
    Function.prototype.toString = function () {
        if (this === define || this === navigator.__lookupGetter__) return 'function () { [native code] }';
        return origToString.call(this);
    };
})();
"""


async def apply_stealth(page):
    """Навешивает патчи до загрузки страницы (init script применяется при каждом навигейте)."""
    try:
        await page.add_init_script(STEALTH_JS)
        return True
    except Exception:
        return False
