from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram import Bot
from aiogram.filters import CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import AnswerInlineQuery
from aiogram.types import CallbackQuery, InlineQuery, Message
from asgiref.sync import async_to_sync
from django.test import SimpleTestCase, TestCase, override_settings

from ecohawk.valuation import Currency, Instrument

from .models import GroupRateBoard, QuoteObservation
from .price_tools import parse_price_offer
from .services import store_demo_snapshot
from .telegram import router
from .telegram_boards import board_command, refresh_boards


NOW = datetime(2026, 12, 7, 12, 0, 20, tzinfo=UTC)
USER = {"id": 123, "is_bot": False, "first_name": "User"}


class OfferParseTests(SimpleTestCase):
    def test_persian_offer_with_total_fee_and_mixed_currency(self):
        offer = parse_price_offer("۵۰۰ تتر، هر تتر ۹۲٬۵۰۰ تومان، کارمزد کل ۲۵۰٬۰۰۰ ریال")
        self.assertEqual(offer.instrument, Instrument.USDT_IRAN)
        self.assertEqual(offer.total_toman(Currency.TOMAN), Decimal("46275000"))
        self.assertIsNone(parse_price_offer("۵۰۰ تتر، هر تتر ۹۲٬۵۰ تومان"))
        self.assertIsNone(parse_price_offer("۵۰۰ تتر، هر تتر ۹۲٬۵۰۰ تومان، ۳۰۰۰۰"))
        self.assertIsNone(parse_price_offer("۵۰۰ تتر، هر دلار ۹۲٬۵۰۰ تومان"))


@override_settings(ECOHAWK_RADAR_SOURCE="mock")
class TelegramPriceToolsTests(TestCase):
    def test_inline_rate_can_send_quantity_card_with_time_and_mock_label(self):
        store_demo_snapshot(NOW - timedelta(days=1), with_crypto=True)
        store_demo_snapshot(NOW, with_crypto=True)
        session = AsyncMock(return_value=SimpleNamespace(username="test_ecohawk_bot"))
        bot = Bot("123456:test-token", session=session)
        query = InlineQuery.model_validate(
            {"id": "inline", "from": USER, "query": "۵۰۰ تتر", "offset": ""},
            context={"bot": bot},
        )
        with patch("ecohawk.market.telegram_price_tools.timezone.now", return_value=NOW):
            async_to_sync(router.propagate_event)("inline_query", query, bot=bot)
        answer = session.await_args.args[1]
        self.assertIsInstance(answer, AnswerInlineQuery)
        text = answer.results[0].input_message_content.message_text
        self.assertIn("40,500,000 تومان", text)
        self.assertIn("15:30 تهران", text)
        self.assertIn("دادهٔ آزمایشی", text)
        self.assertEqual(answer.results[0].reply_markup.inline_keyboard[0][0].url, "https://t.me/test_ecohawk_bot")

    def test_offer_asks_for_missing_units_then_shows_comparable_totals(self):
        store_demo_snapshot(NOW, with_crypto=True)
        QuoteObservation.objects.filter(instrument_id=Instrument.USDT_IRAN).update(price=Decimal("91800"))
        session = AsyncMock(return_value=SimpleNamespace(message_id=42))
        bot = Bot("123456:test-token", session=session)
        context = {"bot": bot}
        state = FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=bot.id, chat_id=123, user_id=123))
        chat = {"id": 123, "type": "private"}
        event = Message.model_validate(
            {
                "message_id": 41, "date": int(NOW.timestamp()), "chat": chat,
                "text": "۵۰۰ تتر، دونه‌ای ۹۲٬۵۰۰، کارمزد ۲۵ هزار",
                "forward_origin": {"type": "hidden_user", "date": int(NOW.timestamp()), "sender_user_name": "Exchange"},
            },
            context=context,
        )
        async_to_sync(router.propagate_event)("message", event, state=state, bot=bot, raw_state=None)
        buttons = session.await_args.args[1].reply_markup.inline_keyboard[0]
        self.assertEqual([button.text for button in buttons], ["تومان", "ریال"])
        callback = CallbackQuery.model_validate(
            {
                "id": "deal", "from": USER, "chat_instance": "chat", "data": buttons[0].callback_data,
                "message": {"message_id": 42, "date": int(NOW.timestamp()), "chat": chat},
            },
            context=context,
        )
        with patch("ecohawk.market.telegram_price_tools.timezone.now", return_value=NOW):
            async_to_sync(router.propagate_event)("callback_query", callback, state=state, bot=bot)
        result = session.await_args.args[1]
        for amount in ("46,275,000", "45,900,000", "375,000"):
            self.assertIn(amount, result.text)

    def test_board_pins_once_edits_existing_message_and_keeps_modes_separate(self):
        store_demo_snapshot(NOW, with_crypto=True)
        bot = AsyncMock()
        bot.get_chat_member.return_value = SimpleNamespace(status="administrator")
        bot.send_message.return_value = SimpleNamespace(message_id=73)
        message = AsyncMock()
        message.chat.id = -123
        message.sender_chat = None
        message.from_user.id = 123
        command = CommandObject(prefix="/", command="board", args="usd usdt gold")
        with patch("ecohawk.market.telegram_boards.timezone.now", return_value=NOW):
            async_to_sync(board_command)(message, command, bot)
            async_to_sync(refresh_boards)(bot)
        bot.pin_chat_message.assert_awaited_once_with(-123, 73, disable_notification=True, request_timeout=12)
        bot.edit_message_text.assert_not_awaited()

        later = NOW + timedelta(minutes=1)
        store_demo_snapshot(later, with_crypto=True)
        with patch("ecohawk.market.telegram_boards.timezone.now", return_value=later):
            with self.settings(ECOHAWK_RADAR_SOURCE="arzhaam"):
                async_to_sync(refresh_boards)(bot)
            bot.edit_message_text.assert_not_awaited()
            async_to_sync(refresh_boards)(bot)
        self.assertEqual(bot.edit_message_text.await_args.kwargs["message_id"], 73)
        self.assertIn("15:31 تهران", GroupRateBoard.objects.get(chat_id=-123).last_text)
        bot.send_message.assert_awaited_once()

    def test_regular_group_member_cannot_configure_board(self):
        bot = AsyncMock()
        bot.get_chat_member.return_value = SimpleNamespace(status="member")
        message = AsyncMock()
        message.sender_chat = None
        message.chat.id = -123
        message.from_user.id = 123
        async_to_sync(board_command)(message, CommandObject(prefix="/", command="board"), bot)
        bot.send_message.assert_not_awaited()
        self.assertFalse(GroupRateBoard.objects.exists())
