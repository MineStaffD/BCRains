const NO_CACHE_HEADERS = {
  'Content-Type': 'application/json',
  'Access-Control-Allow-Origin': '*',
  'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
  'Cache-Control': 'no-store, no-cache, must-revalidate, proxy-revalidate, max-age=0',
  'Pragma': 'no-cache',
  'Expires': '0'
};

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);

    // =========================================================================
    // 1. ПРИЕМ СОБЫТИЙ ОТ RENDER (СНИФФЕРА)
    // =========================================================================
    if (request.method === 'POST' && url.pathname === '/ws-event') {
      try {
        const msg = await request.json();
        const payload = msg.a ? msg.a : (Array.isArray(msg) ? msg : null);

        if (!payload || !Array.isArray(payload)) {
          return new Response('OK', { status: 200, headers: NO_CACHE_HEADERS });
        }

        const eventType = payload[0];
        const eventData = payload[1];

        // ----------------- ФИНИШ РЕЙНА -----------------
        if (eventType === 'chat.rain.finished') {
          console.log('🏁 [ФИНИШ] Событие chat.rain.finished получено от Render');
          const currentState = (await env.BOT_KV?.get('rain_state', 'json')) || { active: false, amount: '0.00' };

          // 1. МГНОВЕННО обновляем статус для /status
          const updatedState = {
            ...currentState,
            active: false,
            status: 'Finished',
            finishedAt: Date.now()
          };
          await env.BOT_KV?.put('rain_state', JSON.stringify(updatedState));

          // 2. Редактируем сообщение в Telegram
          ctx.waitUntil((async () => {
            const activeMessages = (await env.BOT_KV?.get('active_messages', 'json')) || [];
            if (activeMessages.length > 0) {
              const finishedText = formatRainMessage(currentState.amount || '0.00', 'Finished');
              for (const item of activeMessages) {
                await editTelegram(item.chatId, item.messageId, finishedText, env);
              }
              await env.BOT_KV?.put('active_messages', JSON.stringify([]));
            }
          })());

          return new Response('OK', { status: 200, headers: NO_CACHE_HEADERS });
        }

        // ----------------- СТАРТ ИЛИ ДОНАТ В РЕЙН -----------------
        if (typeof eventType === 'string' && eventType.startsWith('chat.rain')) {
          const currentState = (await env.BOT_KV?.get('rain_state', 'json')) || { active: false, amount: '0.00' };

          // Пропускаем донаты (tip), если рейн сейчас не активен
          if (eventType === 'chat.rain.tip' || eventType.endsWith('.tip')) {
            if (!currentState.active) {
              return new Response('OK', { status: 200, headers: NO_CACHE_HEADERS });
            }
          }

          // Вычисляем сумму
          let finalAmount = null;
          if (typeof eventData === 'object' && eventData !== null) {
            const rawTotal = eventData.value ?? eventData.totalValue ?? eventData.total ?? eventData.rain?.value;
            if (rawTotal !== undefined && rawTotal !== null) {
              finalAmount = (Number(rawTotal) / 100).toFixed(2);
            } else if (eventData.amount || eventData.tip) {
              const delta = Number(eventData.amount || eventData.tip) / 100;
              finalAmount = (Number(currentState.amount || 0) + delta).toFixed(2);
            }
          }

          if (!finalAmount) {
            return new Response('OK', { status: 200, headers: NO_CACHE_HEADERS });
          }

          const now = Date.now();
          const isNewRain = !currentState.active;

          if (isNewRain) {
            console.log(`🌧 [СТАРТ] Новый рейн: ${finalAmount}$`);

            // 1. МГНОВЕННО обновляем статус для ПК-кликера (/status)
            const newState = {
              active: true,
              status: 'Active',
              amount: finalAmount,
              startedAt: eventData?.startedAtMs || eventData?.startedAt || now,
              duration: eventData?.duration || 180000,
              updatedAt: now
            };
            await env.BOT_KV?.put('rain_state', JSON.stringify(newState));

            // 2. Рассылаем уведомления в Telegram
            ctx.waitUntil((async () => {
              const messageText = formatRainMessage(finalAmount, 'Active');
              const users = (await env.BOT_KV?.get('bot_users', 'json')) || [];
              const activeMessages = [];

              for (const chatId of users) {
                const sent = await sendTelegram(chatId, messageText, env);
                if (sent?.message_id) {
                  activeMessages.push({ chatId, messageId: sent.message_id });
                }
              }
              await env.BOT_KV?.put('active_messages', JSON.stringify(activeMessages));
            })());

          } else if (currentState.amount !== finalAmount) {
            console.log(`💸 [ДОНАТ] Сумма обновилась: ${currentState.amount}$ -> ${finalAmount}$`);

            // Обновляем сумму в базе
            await env.BOT_KV?.put('rain_state', JSON.stringify({
              ...currentState,
              amount: finalAmount,
              updatedAt: now
            }));

            // Обновляем текст сообщения в TG
            ctx.waitUntil((async () => {
              const activeMessages = (await env.BOT_KV?.get('active_messages', 'json')) || [];
              const messageText = formatRainMessage(finalAmount, 'Active');
              for (const item of activeMessages) {
                await editTelegram(item.chatId, item.messageId, messageText, env);
              }
            })());
          }
        }

        return new Response('OK', { status: 200, headers: NO_CACHE_HEADERS });
      } catch (err) {
        return new Response('Error', { status: 400, headers: NO_CACHE_HEADERS });
      }
    }

    // =========================================================================
    // 2. ЭНДПОИНТ СТАТУСА ДЛЯ test.py (/status)
    // =========================================================================
    if (url.pathname === '/status') {
      // Проверяем, не включен ли ручной режим через команду /status true/false
      const override = await env.BOT_KV?.get('manual_override', 'json');

      if (override && override.enabled) {
        return new Response(JSON.stringify({
          active: override.active,
          amount: override.amount || '0.00',
          status: override.active ? 'Active' : 'Finished',
          mode: 'manual_override'
        }), { headers: NO_CACHE_HEADERS });
      }

      // Если ручной режим выключен — отдаем чистые данные Render
      const rainData = (await env.BOT_KV?.get('rain_state', 'json')) || { active: false, amount: '0.00' };

      return new Response(JSON.stringify({
        active: !!rainData.active,
        amount: rainData.amount || '0.00',
        status: rainData.active ? 'Active' : 'Finished',
        startedAt: rainData.startedAt || null,
        duration: rainData.duration || null
      }), { headers: NO_CACHE_HEADERS });
    }

    // Регистрация меню команд Telegram
    if (request.method === 'GET' && url.pathname === '/set-commands') {
      const res = await fetch(`https://api.telegram.org/bot${env.BOT_TOKEN}/setMyCommands`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          commands: [
            { command: 'rain', description: 'Информация о последнем/текущем рейне' },
            { command: 'status', description: 'Проверка или переключение статуса (/status true|false|reset)' }
          ]
        })
      });
      return new Response(JSON.stringify(await res.json()), { headers: NO_CACHE_HEADERS });
    }

    if (request.method !== 'POST') {
      return new Response('Bot is running', { status: 200 });
    }

    // =========================================================================
    // 3. КОМАНДЫ TELEGRAM БОТА
    // =========================================================================
    try {
      const update = await request.json();

      if (update.message && update.message.text) {
        const chatId = update.message.chat.id;
        const text = update.message.text.trim();
        const parts = text.split(/\s+/);
        const command = parts[0].toLowerCase();
        const arg = parts[1] ? parts[1].toLowerCase() : null;

        await saveUser(chatId, env);

        // --- КОМАНДА /rain (или /start) ---
        if (command === '/rain' || command.startsWith('/rain@') || command === '/start') {
          const rainData = (await env.BOT_KV?.get('rain_state', 'json')) || { active: false, amount: '0.00' };

          if (rainData.amount && rainData.amount !== '0.00') {
            const currentStatus = rainData.active ? 'Active' : 'Finished';
            await sendTelegram(chatId, formatRainMessage(rainData.amount, currentStatus), env);
          } else {
            await sendTelegram(chatId, "——————————————————\n 🌧 Рейна сейчас нет\n 💤 Status : Inactive\n——————————————————", env);
          }
          return new Response('OK', { headers: NO_CACHE_HEADERS });
        }

        // --- КОМАНДА /status [true | false | reset] ---
        if (command === '/status' || command.startsWith('/status@')) {
          if (arg === 'true') {
            // Принудительно включить Active
            await env.BOT_KV?.put('manual_override', JSON.stringify({
              enabled: true,
              active: true,
              amount: '100.00'
            }));
            await sendTelegram(chatId, "🔧 <b>[РУЧНОЙ РЕЖИМ]</b>\nСтатус на странице /status установлен в: <b>🟢 Active (true)</b>", env);

          } else if (arg === 'false') {
            // Принудительно включить Finished
            await env.BOT_KV?.put('manual_override', JSON.stringify({
              enabled: true,
              active: false,
              amount: '0.00'
            }));
            await sendTelegram(chatId, "🔧 <b>[РУЧНОЙ РЕЖИМ]</b>\nСтатус на странице /status установлен в: <b>🏁 Finished (false)</b>", env);

          } else if (arg === 'reset') {
            // Сброс на реальные данные
            await env.BOT_KV?.put('manual_override', JSON.stringify({ enabled: false }));
            await sendTelegram(chatId, "🔄 <b>Ручной статус сброшен!</b>\nТеперь страница /status показывает реальные данные от Render.", env);

          } else {
            // Если без аргументов — покажем текущее состояние
            const override = await env.BOT_KV?.get('manual_override', 'json');
            const rainData = (await env.BOT_KV?.get('rain_state', 'json')) || { active: false, amount: '0.00' };

            let msg = `📊 <b>Текущий статус API:</b>\n`;
            if (override && override.enabled) {
              msg += `⚠️ Режим: <b>РУЧНОЙ OVERRIDE</b>\nСтатус: <b>${override.active ? '🟢 Active' : '🏁 Finished'}</b>\n\n<i>Для возврата напишите: /status reset</i>`;
            } else {
              msg += `✅ Режим: <b>LIVE (Render)</b>\nСтатус: <b>${rainData.active ? '🟢 Active' : '🏁 Finished'}</b>\nСумма: <b>${rainData.amount}$</b>`;
            }
            await sendTelegram(chatId, msg, env);
          }
          return new Response('OK', { headers: NO_CACHE_HEADERS });
        }
      }
    } catch (e) {}

    return new Response('OK', { status: 200, headers: NO_CACHE_HEADERS });
  }
};

// =========================================================================
// ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ
// =========================================================================
function formatRainMessage(amount, status) {
  const line = "——————————————————";
  const icon = status === 'Active' ? '🟢' : '🏁';
  return `${line}\n 🌧 Rakeback Rain: ${amount}$\n ${icon} Status : ${status}\n${line}`;
}

async function sendTelegram(chatId, text, env) {
  try {
    const res = await fetch(`https://api.telegram.org/bot${env.BOT_TOKEN}/sendMessage`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ chat_id: chatId, text, parse_mode: 'HTML' }),
    });
    const data = await res.json();
    return data.ok ? data.result : null;
  } catch (e) {
    return null;
  }
}

async function editTelegram(chatId, messageId, text, env) {
  try {
    await fetch(`https://api.telegram.org/bot${env.BOT_TOKEN}/editMessageText`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ chat_id: chatId, message_id: messageId, text, parse_mode: 'HTML' }),
    });
  } catch (e) {}
}

async function saveUser(chatId, env) {
  if (!env.BOT_KV) return;
  try {
    const users = (await env.BOT_KV.get('bot_users', 'json')) || [];
    if (!users.includes(chatId)) {
      users.push(chatId);
      await env.BOT_KV.put('bot_users', JSON.stringify(users));
    }
  } catch (e) {}
}