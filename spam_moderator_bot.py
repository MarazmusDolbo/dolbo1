#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Телеграм-бот анти-спам + команды mute/ban.
Требования:
  pip install pyTelegramBotAPI
Запуск:
  export BOT_TOKEN="1234:ABC..."
  python3 spam_moderator_bot.py
"""

import os
import time
import threading
from collections import defaultdict, deque
import re
import logging

import telebot
from telebot import types

# ---------- Настройки ----------
BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN не задан. Установи переменную окружения BOT_TOKEN.")

# Порог спама: если >SPAM_LIMIT сообщений за WINDOW_SECONDS -> мут
SPAM_LIMIT = 10          # больше 10 сообщений
WINDOW_SECONDS = 10      # за 10 секунд
AUTO_MUTE_SECONDS = 12 * 60 * 60  # 12 часов

# Логирование
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

bot = telebot.TeleBot(BOT_TOKEN, parse_mode='HTML')

# Храним недавние times для каждого пользователя: chat_id -> user_id -> deque(times)
recent_msgs = defaultdict(lambda: defaultdict(lambda: deque()))
recent_lock = threading.Lock()

# Храним активные муты: (chat_id, user_id) -> until_timestamp
active_mutes = {}
mutes_lock = threading.Lock()

# ---------- Утилиты ----------

duration_re = re.compile(r'(\d+)([smhdM])')  # s, m, h, d, M(months, capital M)

def parse_duration(s: str) -> int:
    """
    Парсит строку длительности типа '1d12h30m' в число секунд.
    Поддерживаем единицы: s (сек), m (мин), h (час), d (день), M (месяц -> 30 дней).
    Возвращает количество секунд или выбрасывает ValueError.
    """
    s = s.strip()
    if not s:
        raise ValueError("Пустая длительность")
    total = 0
    pos = 0
    for match in duration_re.finditer(s):
        if match.start() != pos:
            # есть хвост, который не распознан
            raise ValueError(f"Непонятный фрагмент в длительности рядом с '{s[pos:match.start()+1]}'")
        value = int(match.group(1))
        unit = match.group(2)
        if unit == 's':
            total += value
        elif unit == 'm':
            total += value * 60
        elif unit == 'h':
            total += value * 3600
        elif unit == 'd':
            total += value * 86400
        elif unit == 'M':
            total += value * 30 * 86400  # месяц = 30 дней
        pos = match.end()
    if pos != len(s):
        raise ValueError("Непонятный формат длительности.")
    if total <= 0:
        raise ValueError("Длительность должна быть > 0.")
    return total

def restrict_user(chat_id: int, user_id: int, until_ts: int):
    """
    Ограничивает пользователя (мут) до until_ts (UNIX timestamp).
    """
    try:
        permissions = types.ChatPermissions(can_send_messages=False,
                                            can_send_media_messages=False,
                                            can_send_polls=False,
                                            can_send_other_messages=False,
                                            can_add_web_page_previews=False)
        bot.restrict_chat_member(chat_id, user_id, permissions=permissions, until_date=until_ts)
        logger.info(f"Restricted {user_id} in {chat_id} until {until_ts}")
    except Exception as e:
        logger.exception("Ошибка при попытке ограничить пользователя: %s", e)
        raise

def unrestrict_user(chat_id: int, user_id: int):
    """
    Снимает все ограничения (даёт базовые права отправлять сообщения).
    """
    try:
        permissions = types.ChatPermissions(can_send_messages=True,
                                            can_send_media_messages=True,
                                            can_send_polls=True,
                                            can_send_other_messages=True,
                                            can_add_web_page_previews=True)
        bot.restrict_chat_member(chat_id, user_id, permissions=permissions, until_date=None)
        logger.info(f"Unrestricted {user_id} in {chat_id}")
    except Exception as e:
        logger.exception("Ошибка при попытке размутить пользователя: %s", e)
        raise

def ban_user(chat_id: int, user_id: int):
    try:
        bot.kick_chat_member(chat_id, user_id)
        logger.info(f"Banned {user_id} from {chat_id}")
    except Exception as e:
        logger.exception("Ошибка при попытке забанить пользователя: %s", e)
        raise

def build_mute_keyboard(target_user_id: int, issuer_id: int):
    kb = types.InlineKeyboardMarkup()
    # callback data: action|target_user_id|issuer_id
    kb.add(types.InlineKeyboardButton("Размутить", callback_data=f"unmute|{target_user_id}|{issuer_id}"))
    kb.add(types.InlineKeyboardButton("Бан", callback_data=f"ban|{target_user_id}|{issuer_id}"))
    return kb

# ---------- Обработка всех входящих сообщений ----------
@bot.message_handler(func=lambda m: True, content_types=['text', 'sticker', 'photo', 'video', 'audio', 'document', 'voice', 'video_note', 'animation', 'contact', 'location'])
def handle_all_messages(message: types.Message):
    """
    Отслеживаем все сообщения и проверяем спам.
    Также отвечаем на команду /start в личке и игнорируем приватные чаты от проверки спама.
    """
    chat_id = message.chat.id
    # Не отслеживаем личные сообщения для спама (обычно нужно в группах/супергруппах)
    if message.chat.type == 'private':
        # можно обработать команды администрирования, но пока просто игнорируем
        return

    user_id = message.from_user.id
    now = time.time()

    # Добавляем timestamp и удаляем старые
    with recent_lock:
        dq = recent_msgs[chat_id][user_id]
        dq.append(now)
        # удаляем старые времена
        cutoff = now - WINDOW_SECONDS
        while dq and dq[0] < cutoff:
            dq.popleft()
        count = len(dq)
    # Проверка на порог (больше SPAM_LIMIT)
    if count > SPAM_LIMIT:
        # проверим — может уже замучен
        key = (chat_id, user_id)
        with mutes_lock:
            if key in active_mutes:
                # уже замучен, ничего не делаем
                return
            # создаём мут на AUTO_MUTE_SECONDS
            until_ts = int(now + AUTO_MUTE_SECONDS)
            try:
                restrict_user(chat_id, user_id, until_ts)
            except Exception:
                # не получилось — возможно бот не админ или нет прав
                bot.reply_to(message, "Не могу замутить пользователя — убедись, что бот является админом и имеет права на ограничение участников.")
                return
            active_mutes[key] = until_ts
        # Отправляем уведомление с кнопками
        user_mention = f"<a href='tg://user?id={user_id}'>{message.from_user.first_name}</a>"
        text = f"Пользователь {user_mention} был автоматически замучен за спам на 12 часов."
        kb = build_mute_keyboard(user_id, bot.get_me().id)
        bot.send_message(chat_id, text, reply_markup=kb)
        logger.info(f"Auto-muted user {user_id} in chat {chat_id} for spam.")
        return

# ---------- Команды /mute и /ban через reply ----------
def extract_args(text: str):
    if not text:
        return []
    parts = text.strip().split(maxsplit=2)  # команда, duration_or_target, optional_reason...
    return parts[1:] if len(parts) > 1 else []

@bot.message_handler(commands=['mute'])
def cmd_mute(message: types.Message):
    """
    Форматы:
    - ответ на сообщение: /mute 1d Причина...
    - если не reply: /mute <user_id> 1d Причина   (поддерживает numeric user_id)
    """
    chat_id = message.chat.id
    args = extract_args(message.text)
    # Определяем цель (reply или user_id)
    target_user = None
    if message.reply_to_message:
        target_user = message.reply_to_message.from_user
        # args[0] должен быть длительностью
        if not args:
            bot.reply_to(message, "Укажи длительность, например: /mute 1d Причина")
            return
        duration_token = args[0]
        reason = args[1] if len(args) > 1 else ""
    else:
        # не reply -> ожидаем user_id и duration
        if len(args) < 2:
            bot.reply_to(message, "Использование (если не reply): /mute <user_id> <duration> [причина]\nПример: /mute 12345678 1d Спам")
            return
        target_token = args[0]
        try:
            uid = int(target_token)
            # получаем информацию о пользователе через get_chat_member (может выбросить)
            try:
                cm = bot.get_chat_member(chat_id, uid)
                target_user = cm.user
            except Exception as e:
                bot.reply_to(message, f"Не удалось получить участника с id {uid}. Ошибка: {e}")
                return
        except ValueError:
            bot.reply_to(message, "Если не выполняется reply, укажи числовой user_id в качестве цели.")
            return
        duration_token = args[1]
        reason = args[2] if len(args) > 2 else ""

    # Парсим длительность
    try:
        seconds = parse_duration(duration_token)
    except ValueError as e:
        bot.reply_to(message, f"Неправильный формат длительности: {e}\nФормат: комбинация сегментов, напр. 1d, 2h30m, 45s, 1M (месяц = 30д).")
        return

    until_ts = int(time.time() + seconds)
    # Накладываем мут
    try:
        restrict_user(chat_id, target_user.id, until_ts)
    except Exception as e:
        bot.reply_to(message, "Не удалось замутить пользователя (проверь права бота).")
        return
    with mutes_lock:
        active_mutes[(chat_id, target_user.id)] = until_ts

    user_mention = f"<a href='tg://user?id={target_user.id}'>{target_user.first_name}</a>"
    bot.reply_to(message, f"Пользователь {user_mention} замучен до {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(until_ts))}. Причина: {reason}", disable_web_page_preview=True)

    # Отправляем сообщение с кнопками - чтобы модераторы могли разбанить или забанить
    kb = build_mute_keyboard(target_user.id, message.from_user.id)
    bot.send_message(chat_id, f"Пользователь {user_mention} замучен.", reply_markup=kb)

@bot.message_handler(commands=['ban'])
def cmd_ban(message: types.Message):
    """
    Форматы:
    - ответ на сообщение: /ban 1d Причина  (duration можно использовать как параметр ограничения перед баном или игнорировать)
    - если не reply: /ban <user_id> Причина
    """
    chat_id = message.chat.id
    args = extract_args(message.text)
    # Определяем цель (reply или user_id)
    target_user = None
    if message.reply_to_message:
        target_user = message.reply_to_message.from_user
        reason = args[0] if args else ""
    else:
        if not args:
            bot.reply_to(message, "Использование (если не reply): /ban <user_id> [причина]")
            return
        target_token = args[0]
        try:
            uid = int(target_token)
            try:
                cm = bot.get_chat_member(chat_id, uid)
                target_user = cm.user
            except Exception as e:
                bot.reply_to(message, f"Не удалось получить участника с id {uid}. Ошибка: {e}")
                return
        except ValueError:
            bot.reply_to(message, "Если не выполняется reply, укажи числовой user_id в качестве цели.")
            return
        reason = args[1] if len(args) > 1 else ""

    try:
        ban_user(chat_id, target_user.id)
    except Exception:
        bot.reply_to(message, "Не удалось забанить пользователя (проверь права бота).")
        return
    # Удалим активный мут, если был
    with mutes_lock:
        active_mutes.pop((chat_id, target_user.id), None)
    user_mention = f"<a href='tg://user?id={target_user.id}'>{target_user.first_name}</a>"
    bot.reply_to(message, f"Пользователь {user_mention} забанен. Причина: {reason}")

# ---------- Обработка нажатий на inline-кнопки ----------
@bot.callback_query_handler(func=lambda call: True)
def handle_callback(call: types.CallbackQuery):
    """
    Ожидаем callback_data в формате action|target_user_id|issuer_id
    action: unmute | ban
    issuer_id: id того, кто создал кнопку (можно использовать для проверки прав, но сейчас не ограничиваем)
    """
    data = call.data or ""
    parts = data.split("|")
    if len(parts) < 3:
        bot.answer_callback_query(call.id, "Неправильные данные.")
        return
    action, target_str, issuer_str = parts[0], parts[1], parts[2]
    try:
        target_id = int(target_str)
    except ValueError:
        bot.answer_callback_query(call.id, "Неправильный target id.")
        return

    chat_id = call.message.chat.id
    caller_id = call.from_user.id

    # (Опционально) можно проверить права: разрешать нажимать только админам
    try:
        caller_member = bot.get_chat_member(chat_id, caller_id)
        if not (caller_member.status in ('administrator', 'creator')):
            bot.answer_callback_query(call.id, "Только администратор может нажимать эти кнопки.")
            return
    except Exception:
        # если не получилось проверить — просто отвергаем
        bot.answer_callback_query(call.id, "Не могу проверить права.")
        return

    if action == 'unmute':
        try:
            unrestrict_user(chat_id, target_id)
        except Exception:
            bot.answer_callback_query(call.id, "Не удалось размутить (проверь права бота).")
            return
        with mutes_lock:
            active_mutes.pop((chat_id, target_id), None)
        bot.edit_message_text(chat_id=chat_id, message_id=call.message.message_id,
                              text=f"Пользователь <a href='tg://user?id={target_id}'>пользователь</a> был размучен администратором.", parse_mode='HTML')
        bot.answer_callback_query(call.id, "Пользователь размучен.")
    elif action == 'ban':
        try:
            ban_user(chat_id, target_id)
        except Exception:
            bot.answer_callback_query(call.id, "Не удалось забанить (проверь права бота).")
            return
        with mutes_lock:
            active_mutes.pop((chat_id, target_id), None)
        bot.edit_message_text(chat_id=chat_id, message_id=call.message.message_id,
                              text=f"Пользователь <a href='tg://user?id={target_id}'>пользователь</a> был забанен администратором.", parse_mode='HTML')
        bot.answer_callback_query(call.id, "Пользователь забанен.")
    else:
        bot.answer_callback_query(call.id, "Неизвестное действие.")

# ---------- Опциональная задача: очистка просроченных мьютов ----------
def mute_cleanup_loop():
    """Периодически снимаем мюты в словаре active_mutes, если время истекло (на случай рестарта)."""
    while True:
        now = int(time.time())
        to_unmute = []
        with mutes_lock:
            for (chat_id, user_id), until_ts in list(active_mutes.items()):
                if until_ts <= now:
                    to_unmute.append((chat_id, user_id))
            for key in to_unmute:
                active_mutes.pop(key, None)
        # пробуем размутить тех, у кого время истекло
        for chat_id, user_id in to_unmute:
            try:
                unrestrict_user(chat_id, user_id)
                logger.info(f"Auto-unmuted {user_id} in {chat_id} after timeout.")
            except Exception:
                logger.exception("Не удалось автоматически размутить %s в %s", user_id, chat_id)
        time.sleep(60)  # раз в минуту

# Запускаем cleanup в фоне
cleanup_thread = threading.Thread(target=mute_cleanup_loop, daemon=True)
cleanup_thread.start()

# ---------- Запуск поллинга ----------
if __name__ == '__main__':
    logger.info("Bot started.")
    bot.infinity_polling(timeout=60, long_polling_timeout=60)
