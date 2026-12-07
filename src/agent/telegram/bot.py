"""Collegamento ad aiogram: solo trasporto. Tutta la logica sta in panel.py."""

from __future__ import annotations

import logging

from aiogram import Bot, Dispatcher
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from .panel import Buttons, ControlPanel, Reply

log = logging.getLogger(__name__)


def keyboard(buttons: Buttons) -> InlineKeyboardMarkup | None:
    if not buttons:
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=data) for label, data in row]
            for row in buttons
        ]
    )


class TelegramBot:
    def __init__(self, token: str, owner_id: int):
        self.bot = Bot(token=token)
        self.owner_id = owner_id
        self.dp = Dispatcher()
        self.panel: ControlPanel | None = None

        @self.dp.message()
        async def on_message(message: Message) -> None:
            if self.panel is None or message.from_user is None or not message.text:
                return
            reply = await self.panel.on_text(message.from_user.id, message.chat.type, message.text)
            if reply is not None:
                await self._send(message.chat.id, reply)

        @self.dp.callback_query()
        async def on_button(query: CallbackQuery) -> None:
            if self.panel is None or query.data is None:
                return
            chat_type = query.message.chat.type if query.message else ""
            reply = await self.panel.on_button(query.from_user.id, chat_type, query.data)
            await query.answer()
            if reply is not None and query.message is not None:
                await self._send(query.message.chat.id, reply)

    async def _send(self, chat_id: int, reply: Reply) -> None:
        await self.bot.send_message(chat_id, reply.text, reply_markup=keyboard(reply.buttons))

    async def notify(self, text: str) -> None:
        """Messaggio automatico al proprietario (nella chat privata chat_id = user_id)."""
        try:
            await self.bot.send_message(self.owner_id, text)
        except Exception as exc:
            log.warning("notifica Telegram non inviata: %s", type(exc).__name__)

    async def run(self, panel: ControlPanel) -> None:
        self.panel = panel
        await self.dp.start_polling(self.bot, handle_signals=False)
