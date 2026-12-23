from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any

import aiohttp
import telebot

from discovery_api.config import get_start_webhook_url

log = logging.getLogger(__name__)

_handlers_registered = False


def _message_to_dict(message: telebot.types.Message) -> dict[str, Any]:
    raw_json = getattr(message, "json", None)
    if isinstance(raw_json, dict):
        return raw_json

    to_dict = getattr(message, "to_dict", None)
    if callable(to_dict):
        data = to_dict()
        if isinstance(data, dict):
            return data

    to_json = getattr(message, "to_json", None)
    if callable(to_json):
        data = json.loads(to_json())
        if isinstance(data, dict):
            return data

    return {
        "message_id": getattr(message, "message_id", None),
        "date": getattr(message, "date", None),
        "text": getattr(message, "text", None),
        "chat": getattr(getattr(message, "chat", None), "id", None),
        "from_user": getattr(getattr(message, "from_user", None), "id", None),
    }


def _extract_start_payload(text: str | None) -> str:
    parts = (text or "").split(maxsplit=1)
    return parts[1] if len(parts) > 1 else ""


def _site_dialog_url() -> str:
    base = (os.getenv("LIDOGEN_SITE_URL") or os.getenv("APP_URL") or "https://leadochka.f5tech.ru").rstrip("/")
    return f"{base}/api/internal/telegram-bot/dialog"


def _internal_secret() -> str:
    secret = (os.getenv("INTERNAL_API_SECRET") or os.getenv("CLIENT_WEBHOOK_INTERNAL_SECRET") or "").strip()
    if not secret:
        raise RuntimeError("INTERNAL_API_SECRET не задан")
    return secret


def _is_login_payload(payload: str) -> bool:
    # Токен входа: префикс l и 32 символа base64url. Токен привязки тоже 32 символа и может начинаться с l.
    return len(payload) == 33 and payload.startswith("l")


async def _post_start_webhook(message: telebot.types.Message) -> None:
    webhook_url = get_start_webhook_url()
    payload = {
        "event": "telegram_bot_start",
        "start_payload": _extract_start_payload(message.text),
        "message": _message_to_dict(message),
    }

    timeout = aiohttp.ClientTimeout(total=10)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(webhook_url, json=payload) as response:
            response.raise_for_status()


async def _post_site_dialog(bot: telebot.TeleBot, payload: dict[str, Any], chat_id: int, callback_id: str | None = None) -> None:
    try:
        timeout = aiohttp.ClientTimeout(total=120)
        headers = {"X-Internal-Secret": _internal_secret(), "Content-Type": "application/json"}
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(_site_dialog_url(), json=payload, headers=headers) as response:
                data = await response.json(content_type=None)
                if response.status >= 400 or not isinstance(data, dict) or not data.get("ok"):
                    bot.send_message(chat_id, "Не удалось обработать запрос. Попробуйте ещё раз.")
                    return
        if callback_id:
            try:
                bot.answer_callback_query(callback_id)
            except Exception:
                log.exception("Не удалось ответить на callback")
        for item in data.get("messages") or []:
            text = item.get("text") if isinstance(item, dict) else None
            if not text:
                continue
            markup = None
            buttons = item.get("buttons") if isinstance(item, dict) else None
            if buttons:
                keyboard = []
                for row in buttons:
                    keyboard_row = []
                    for button in row:
                        if button.get("url"):
                            keyboard_row.append(telebot.types.InlineKeyboardButton(text=button["text"], url=button["url"]))
                        elif button.get("callback_data"):
                            keyboard_row.append(
                                telebot.types.InlineKeyboardButton(text=button["text"], callback_data=button["callback_data"])
                            )
                    if keyboard_row:
                        keyboard.append(keyboard_row)
                if keyboard:
                    markup = telebot.types.InlineKeyboardMarkup(keyboard)
            bot.send_message(chat_id, text, reply_markup=markup)
    except Exception:
        log.exception("Ошибка диалога с сайтом")
        bot.send_message(chat_id, "Не удалось обработать запрос. Попробуйте ещё раз.")


def _user_payload(user: telebot.types.User | None, chat_id: int, **extra: Any) -> dict[str, Any]:
    return {
        "telegramId": str(getattr(user, "id", "") or ""),
        "chatId": str(chat_id),
        "firstName": getattr(user, "first_name", None),
        "lastName": getattr(user, "last_name", None),
        "username": getattr(user, "username", None),
        **extra,
    }


def _run_async(coro: Any) -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        asyncio.run(coro)
        return

    loop.create_task(coro)


def register_bot_handlers(bot: telebot.TeleBot) -> None:
    global _handlers_registered

    if _handlers_registered:
        return

    from discovery_api.lead_purchase import register_purchase_callbacks
    from discovery_api.send_bot_message import _build_inline_markup
    register_purchase_callbacks(bot, _build_inline_markup)

    @bot.message_handler(commands=["start"])
    def handle_start(message: telebot.types.Message) -> None:
        payload = _extract_start_payload(message.text)
        try:
            if not payload or _is_login_payload(payload):
                _run_async(
                    _post_site_dialog(
                        bot,
                        _user_payload(message.from_user, message.chat.id, text=message.text, startPayload=payload),
                        message.chat.id,
                    )
                )
                return
            _run_async(_post_start_webhook(message))
        except Exception:
            log.exception("Ошибка обработки /start")
            try:
                bot.send_message(message.chat.id, "Не удалось обработать запрос. Попробуйте ещё раз.")
            except Exception:
                log.exception("Не удалось ответить на /start")

    @bot.callback_query_handler(func=lambda call: bool(call.data and str(call.data).startswith("tg:")))
    def handle_callback(call: telebot.types.CallbackQuery) -> None:
        if not call.message or not call.from_user:
            return
        try:
            _run_async(
                _post_site_dialog(
                    bot,
                    _user_payload(
                        call.from_user,
                        call.message.chat.id,
                        callbackData=call.data,
                    ),
                    call.message.chat.id,
                    call.id,
                )
            )
        except Exception:
            log.exception("Ошибка обработки кнопки бота")

    @bot.message_handler(func=lambda message: bool(message.text) and not str(message.text).startswith("/"), content_types=["text"])
    def handle_text(message: telebot.types.Message) -> None:
        if message.chat.type != "private":
            return
        try:
            _run_async(
                _post_site_dialog(
                    bot,
                    _user_payload(message.from_user, message.chat.id, text=message.text),
                    message.chat.id,
                )
            )
        except Exception:
            log.exception("Ошибка обработки текста бота")

    _handlers_registered = True
