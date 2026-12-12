from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from io import StringIO
from threading import Barrier
from unittest import skipUnless
from unittest.mock import AsyncMock, Mock, patch

import httpx
from aiogram import Bot
from aiogram.exceptions import TelegramNetworkError
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import AnswerCallbackQuery, EditMessageCaption, EditMessageMedia, EditMessageText, GetMe, SendMessage, SendPhoto
from aiogram.types import CallbackQuery, Message
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.db import connection, connections
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from ecohawk.valuation import Instrument, ValuationUnavailable

from .arzhaam import ArzhaamError, fetch_quotes
from .ingestion import poll_arzhaam
from .management.commands import runbot
from .models import IngestionRun, QuoteObservation, TelegramUser
from .scan_alerts import active_hunts, configure_hunt, scan_alert_enabled
from .services import load_radar, store_demo_snapshot
from .telegram import WATCHLIST_IMAGE, WELCOME_IMAGE, market_summary, panel_text, radar, router
from .telegram_brand import ABOUT_IMAGE, BOT_DESCRIPTION, BOT_SHORT_DESCRIPTION, CREATOR_URL
from .watchlist import set_watched, watchlist_instruments


NOW = datetime(2026, 12, 7, 12, 0, 20, tzinfo=UTC)


class TelegramStartupTests(SimpleTestCase):
    def test_runbot_uses_the_system_https_proxy(self):
        command = runbot.Command()
        with (
            patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "123456:test-token"}),
            patch.object(runbot, "getproxies", return_value={"https": "http://127.0.0.1:7890"}),
            patch.object(runbot, "proxy_bypass", return_value=False),
            patch.object(runbot, "AiohttpSession") as session,
            patch.object(runbot, "Bot") as bot,
            patch.object(command, "poll", new_callable=AsyncMock) as poll,
        ):
            call_command(command)

        session.assert_called_once_with(proxy="http://127.0.0.1:7890")
        bot.assert_called_once_with("123456:test-token", session=session.return_value)
        poll.assert_awaited_once_with(bot.return_value)

    def test_connection_error_stops_before_polling_without_echoing_details(self):
        bot = AsyncMock()
        bot.me.side_effect = TelegramNetworkError(GetMe(), "private test connection details")
        command = runbot.Command()
        with patch.object(runbot, "Dispatcher") as dispatcher, self.assertRaises(CommandError) as error:
            async_to_sync(command.poll)(bot)

        self.assertIn("Could not reach Telegram Bot API", str(error.exception))
        self.assertNotIn("private test connection details", str(error.exception))
        dispatcher.return_value.start_polling.assert_not_called()

    def test_valid_bot_without_webhook_reports_its_username_and_starts_polling(self):
        bot = AsyncMock()
        bot.me.return_value = Mock(username="test_ecohawk_bot", supports_inline_queries=False, can_join_groups=False)
        bot.get_webhook_info.return_value = Mock(url="")
        stdout = StringIO()
        command = runbot.Command(stdout=stdout)
        dispatcher = Mock(start_polling=AsyncMock())
        dispatcher.resolve_used_update_types.return_value = ["message"]
        with patch.object(runbot, "Dispatcher", return_value=dispatcher):
            async_to_sync(command.poll)(bot)

        self.assertIn("Connected to Telegram as @test_ecohawk_bot.", stdout.getvalue())
        bot.set_my_settings.assert_awaited_once_with(
            supports_inline_queries=True, inline_query_placeholder="نماد یا مقدار، مثل ۵۰۰ تتر",
            can_join_groups=True, request_timeout=8,
        )
        self.assertIn("hunt", [command.command for command in bot.set_my_commands.await_args_list[0].args[0]])
        self.assertIn("board", [command.command for command in bot.set_my_commands.await_args_list[1].args[0]])
        bot.set_chat_menu_button.assert_awaited_once()
        bot.set_my_description.assert_awaited_once_with(description=BOT_DESCRIPTION, request_timeout=8)
        bot.set_my_short_description.assert_awaited_once_with(short_description=BOT_SHORT_DESCRIPTION, request_timeout=8)
        self.assertLessEqual(len(BOT_DESCRIPTION), 512)
        self.assertLessEqual(len(BOT_SHORT_DESCRIPTION), 120)
        dispatcher.start_polling.assert_awaited_once_with(bot, allowed_updates=["message"], close_bot_session=False)


class RadarTests(TestCase):
    def test_seed_command_is_idempotent_and_preserves_receipt_time(self):
        output = StringIO()
        call_command("seed_demo", at=NOW.isoformat(), stdout=output)
        self.assertIn("4 new mock observations", output.getvalue())
        self.assertEqual(store_demo_snapshot(NOW + timedelta(seconds=5)), 0)
        self.assertEqual(QuoteObservation.objects.count(), 4)
        self.assertTrue(all(row.retrieved_at == NOW for row in QuoteObservation.objects.all()))

        self.assertEqual(store_demo_snapshot(NOW + timedelta(minutes=1)), 4)
        self.assertEqual(QuoteObservation.objects.count(), 8)

    def test_conflicting_observation_rolls_back_the_whole_mock_batch(self):
        store_demo_snapshot(NOW)
        QuoteObservation.objects.exclude(instrument_id=Instrument.IMAMI_COIN_IRAN).delete()
        QuoteObservation.objects.update(price=Decimal("1"))

        with self.assertRaisesRegex(ValueError, "Conflicting observation"):
            store_demo_snapshot(NOW)

        self.assertEqual(QuoteObservation.objects.count(), 1)

    def test_latest_available_quotes_are_loaded_in_one_query_for_both_products(self):
        store_demo_snapshot(NOW)
        store_demo_snapshot(NOW + timedelta(minutes=1))

        with self.assertNumQueries(1):
            snapshot = load_radar(as_of=NOW + timedelta(seconds=1))
            gold = snapshot.value(Instrument.GOLD_18_IRAN)
            coin = snapshot.value(Instrument.IMAMI_COIN_IRAN)

        self.assertEqual(gold.intrinsic_toman, Decimal("6000000"))
        self.assertEqual(coin.premium_percent, Decimal("10"))
        self.assertTrue(all(quote.retrieved_at == NOW for quote in (*gold.quotes, *coin.quotes)))

    def test_mock_radar_rejects_live_provider_rows(self):
        store_demo_snapshot(NOW)
        provider = QuoteObservation.objects.first().provider
        provider.is_mock = False
        provider.save(update_fields=["is_mock"])

        with self.assertRaises(ValuationUnavailable) as error:
            load_radar(as_of=NOW).value(Instrument.GOLD_18_IRAN)

        self.assertEqual(error.exception.code, "missing_quotes")

    def test_api_exposes_both_valuations_with_provenance(self):
        store_demo_snapshot(NOW)
        with patch("ecohawk.market.services.timezone.now", return_value=NOW):
            gold_response = self.client.get(reverse("gold-valuation"))
            coin_response = self.client.get(reverse("coin-valuation"))

        self.assertEqual(gold_response.status_code, 200)
        self.assertEqual(coin_response.status_code, 200)
        gold = gold_response.json()
        coin = coin_response.json()
        self.assertEqual(Decimal(gold["intrinsic_value"]), Decimal("6000000"))
        self.assertEqual(Decimal(coin["premium"]), Decimal("5600000"))
        self.assertTrue(gold["is_mock"] and coin["coin_spec"]["is_mock"])
        self.assertEqual(len(gold["quotes"]), 3)
        self.assertEqual(gold["quotes"][0]["provider"], "mock-demo")
        self.assertEqual(gold["quotes"][0]["retrieved_at"], NOW.isoformat())
        self.assertEqual(self.client.post(reverse("gold-valuation")).status_code, 405)

    def test_api_distinguishes_missing_and_stale_quotes(self):
        with patch("ecohawk.market.services.timezone.now", return_value=NOW):
            missing = self.client.get(reverse("gold-valuation"))
        store_demo_snapshot(NOW)
        with patch("ecohawk.market.services.timezone.now", return_value=NOW + timedelta(minutes=6)):
            stale = self.client.get(reverse("gold-valuation"))

        self.assertEqual((missing.status_code, missing.json()["code"]), (503, "missing_quotes"))
        self.assertEqual((stale.status_code, stale.json()["code"]), (503, "stale_quotes"))

    def test_telegram_handler_reads_the_db_and_labels_the_prices_mock(self):
        store_demo_snapshot(NOW)
        message = AsyncMock()
        with patch("ecohawk.market.services.timezone.now", return_value=NOW):
            async_to_sync(radar)(message)

        message.answer.assert_awaited_once()
        text = message.answer.await_args.args[0]
        self.assertIn("آزمایشی", text)
        self.assertIn("6,000,000", text)
        self.assertIn("+10.00٪", text)
        self.assertIn("mock-demo", text)

    def test_telegram_start_opens_clean_menu_and_radar_still_shows_valuations(self):
        store_demo_snapshot(NOW)
        session = AsyncMock()
        bot = Bot("123456:test-token", session=session)

        with patch("ecohawk.market.services.timezone.now", return_value=NOW):
            for message_id, command in enumerate(("/start", "/radar"), start=1):
                message = Message.model_validate(
                    {
                        "message_id": message_id,
                        "date": int(NOW.timestamp()),
                        "chat": {"id": 123, "type": "private"},
                        "text": command,
                    },
                    context={"bot": bot},
                )
                async_to_sync(router.propagate_event)("message", message, bot=bot)

        sent = [call.args[1] for call in session.await_args_list]
        self.assertEqual(len(sent), 2)
        self.assertIsInstance(sent[0], SendPhoto)
        self.assertEqual(sent[0].chat_id, 123)
        self.assertIn("به EcoHawk خوش اومدی", sent[0].caption)
        self.assertNotIn("سکهٔ امامی", sent[0].caption)
        buttons = {button.callback_data: button for row in sent[0].reply_markup.inline_keyboard for button in row}
        self.assertEqual(buttons["home:hunt"].style, "danger")
        self.assertIsInstance(sent[1], SendMessage)
        self.assertIn("سکهٔ امامی", sent[1].text)

    @override_settings(ECOHAWK_RADAR_SOURCE="arzhaam")
    def test_private_start_preserves_first_registration_and_updates_the_username(self):
        bot = Bot("123456:test-token", session=AsyncMock())
        telegram_user_id = 4_000_000_001

        def start(username, *, group=False):
            sender = {"id": telegram_user_id, "is_bot": False, "first_name": "Test"}
            if username is not None:
                sender["username"] = username
            message = Message.model_validate(
                {
                    "message_id": 45, "date": int(NOW.timestamp()), "text": "/start", "from": sender,
                    "chat": {"id": -123 if group else telegram_user_id, "type": "group" if group else "private"},
                },
                context={"bot": bot},
            )
            async_to_sync(router.propagate_event)("message", message, bot=bot)

        start("initial_name", group=True)
        self.assertFalse(TelegramUser.objects.exists())
        start("initial_name")
        initial = TelegramUser.objects.get(telegram_user_id=telegram_user_id, is_mock=False)
        self.assertEqual(initial.username, "initial_name")

        start("updated_name")
        updated = TelegramUser.objects.get(telegram_user_id=telegram_user_id, is_mock=False)
        self.assertEqual((updated.pk, updated.first_started_at, updated.username), (
            initial.pk, initial.first_started_at, "updated_name",
        ))
        with self.settings(ECOHAWK_RADAR_SOURCE="mock"):
            start("mock_name")
        self.assertEqual(TelegramUser.objects.get(telegram_user_id=telegram_user_id, is_mock=True).username, "mock_name")

        start(None)
        updated.refresh_from_db()
        self.assertEqual(updated.username, "")

    def test_admin_can_find_a_registered_telegram_username(self):
        TelegramUser.objects.create(telegram_user_id=123, username="lookup_test", is_mock=False)
        TelegramUser.objects.create(telegram_user_id=456, username="another_test", is_mock=True)
        self.client.force_login(get_user_model().objects.create_superuser(username="admin_test"))
        url = reverse("admin:market_telegramuser_changelist")
        response = self.client.get(url, {"q": "@lookup_test"})
        self.assertContains(response, "lookup_test")
        self.assertNotContains(response, "another_test")

    @override_settings(ECOHAWK_RADAR_SOURCE="mock")
    def test_telegram_submenus_show_price_direction_and_accept_persian_hunt_target(self):
        store_demo_snapshot(NOW - timedelta(days=1), with_crypto=True)
        QuoteObservation.objects.filter(instrument_id=Instrument.BTC_IRAN).update(price=Decimal("6000000000"))
        QuoteObservation.objects.filter(instrument_id=Instrument.USDT_IRAN).update(price=Decimal("85000"))
        store_demo_snapshot(NOW, with_crypto=True)
        session = AsyncMock()
        bot = Bot("123456:test-token", session=session)
        state = FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=bot.id, chat_id=123, user_id=123))
        chat = {"id": 123, "type": "private"}
        message_data = {"message_id": 45, "date": int(NOW.timestamp()), "chat": chat}
        context = {"bot": bot}

        def tap(action):
            event = CallbackQuery.model_validate(
                {
                    "id": "test-callback",
                    "from": {"id": 123, "is_bot": False, "first_name": "Test"},
                    "chat_instance": "test-chat",
                    "data": action,
                    "message": {**message_data, "photo": [{"file_id": "test", "file_unique_id": "unique", "width": 1, "height": 1}]},
                },
                context=context,
            )
            async_to_sync(router.propagate_event)("callback_query", event, bot=bot, state=state)
            return session.await_args.args[1]

        with patch("ecohawk.market.telegram.timezone.now", return_value=NOW):
            market = tap("home:market")
            self.assertIsInstance(market, EditMessageCaption)
            bitcoin = tap("home:bitcoin")
            price_button = bitcoin.reply_markup.inline_keyboard[0][0]
            self.assertIn("6,500,000,000", price_button.text)
            detail = tap(price_button.callback_data)
            self.assertIn("🟢 ↗", detail.caption)
            self.assertNotIn("mock-demo", detail.caption)
            self.assertIn("mock-demo", tap("home:detail:btc").caption)
            self.assertEqual(detail.reply_markup.inline_keyboard[-1][0].callback_data, "home:bitcoin")
            self.assertIn("🔴 ↘", tap("home:asset:usdt").caption)

        huntex = tap("home:hunt")
        shortcuts = {button.callback_data for row in huntex.reply_markup.inline_keyboard for button in row}
        self.assertTrue({"home:hunt:set:btc", "home:hunt:set:usdt", "home:hunt:set:usd", "home:hunt:set:gold"} <= shortcuts)
        self.assertIn("در حال پایش", tap("home:hunt:set:usd").caption)
        self.assertEqual(active_hunts(123), (Instrument.USD_FREE_MARKET,))
        tap("home:hunt:stop:btc")
        self.assertEqual(active_hunts(123), (Instrument.USD_FREE_MARKET,))

        choose = tap("home:hunt:pick")
        self.assertIsInstance(choose, EditMessageCaption)
        self.assertIn("اسم یا نماد", choose.caption)
        message = Message.model_validate({**message_data, "text": "بیت کوین"}, context=context)
        async_to_sync(router.propagate_event)(
            "message", message, bot=bot, state=state, raw_state=async_to_sync(state.get_state)(),
        )
        self.assertEqual(active_hunts(123), (Instrument.USD_FREE_MARKET, Instrument.BTC_IRAN))
        self.assertIsNone(async_to_sync(state.get_state)())
        self.assertIn("در حال پایش", session.await_args.args[1].text)

        tap("home:hunt:off")
        self.assertEqual(active_hunts(123), ())

    def test_about_shows_the_user_image_and_creator_link(self):
        session = AsyncMock()
        bot = Bot("123456:test-token", session=session)
        message = Message.model_validate(
            {"message_id": 45, "date": int(NOW.timestamp()), "chat": {"id": 123, "type": "private"}, "text": "/about"},
            context={"bot": bot},
        )
        async_to_sync(router.propagate_event)("message", message, bot=bot)
        sent = session.await_args.args[1]
        self.assertIsInstance(sent, SendPhoto)
        self.assertEqual(sent.photo.path, ABOUT_IMAGE)
        self.assertTrue(ABOUT_IMAGE.is_file())
        self.assertEqual(sent.reply_markup.inline_keyboard[0][0].url, CREATOR_URL)
        for slogan in ("SCAN", "ANALYZE", "HUNT"):
            self.assertIn(slogan, sent.caption)

    @override_settings(ECOHAWK_RADAR_SOURCE="mock")
    def test_watchlist_buttons_save_remove_and_show_radar_for_its_chat(self):
        store_demo_snapshot(NOW - timedelta(days=1), with_crypto=True)
        QuoteObservation.objects.filter(instrument_id=Instrument.BTC_IRAN).update(price=Decimal("6200000000"))
        store_demo_snapshot(NOW, with_crypto=True)
        configure_hunt(123, Instrument.BTC_IRAN)
        session = AsyncMock()
        bot = Bot("123456:test-token", session=session)
        state = FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=bot.id, chat_id=123, user_id=123))
        message = {
            "message_id": 45,
            "date": int(NOW.timestamp()),
            "chat": {"id": 123, "type": "private"},
            "photo": [{"file_id": "test", "file_unique_id": "unique", "width": 1, "height": 1}],
        }

        def tap(action):
            event = CallbackQuery.model_validate(
                {
                    "id": "test-callback",
                    "from": {"id": 123, "is_bot": False, "first_name": "Test"},
                    "chat_instance": "test-chat",
                    "data": action,
                    "message": message,
                },
                context={"bot": bot},
            )
            async_to_sync(router.propagate_event)("callback_query", event, bot=bot, state=state)
            return session.await_args.args[1]

        with patch("ecohawk.market.telegram.timezone.now", return_value=NOW):
            card = tap("home:asset:btc")
            add = card.reply_markup.inline_keyboard[1][0].callback_data
            updated = tap(add)
            tap(add)
            self.assertEqual(watchlist_instruments(123), (Instrument.BTC_IRAN,))
            self.assertEqual(watchlist_instruments(456), ())

            watchlist = tap("watch:open")
            self.assertIsInstance(watchlist, EditMessageMedia)
            self.assertEqual(watchlist.media.media.path, WATCHLIST_IMAGE)
            self.assertIn("🎯 <b>بیت‌کوین</b>", watchlist.media.caption)
            self.assertIn("6,500,000,000", watchlist.media.caption)
            self.assertIn("+4.84٪", watchlist.media.caption)
            self.assertIn("15:30 تهران", watchlist.media.caption)
            self.assertEqual(tap("watch:exit").media.media.path, WELCOME_IMAGE)
            with self.settings(ECOHAWK_RADAR_SOURCE="arzhaam"):
                self.assertEqual(watchlist_instruments(123), ())
                self.assertEqual(active_hunts(123), ())

            set_watched(123, Instrument.USDT_IRAN, True)
            both_rows = tap("watch:page:1").reply_markup.inline_keyboard
            changed = tap(both_rows[1][1].callback_data)
            self.assertEqual(active_hunts(123), (Instrument.BTC_IRAN, Instrument.USDT_IRAN))
            self.assertIn("🎯 <b>تتر</b>", changed.caption)
            self.assertIn("🎯 <b>بیت‌کوین</b>", changed.caption)
            stopped = tap(changed.reply_markup.inline_keyboard[0][1].callback_data)
            self.assertEqual(active_hunts(123), (Instrument.USDT_IRAN,))
            self.assertNotIn("🎯 <b>بیت‌کوین</b>", stopped.caption)
            self.assertIn("🎯 <b>تتر</b>", stopped.caption)
            tap(updated.reply_markup.inline_keyboard[1][0].callback_data)
            self.assertEqual(watchlist_instruments(123), (Instrument.USDT_IRAN,))
            set_watched(123, Instrument.USDT_IRAN, False)
            self.assertEqual(watchlist_instruments(123), ())
            self.assertIn("از صفحهٔ هر دارایی", tap("watch:page:1").caption)

    @override_settings(ECOHAWK_RADAR_SOURCE="mock")
    def test_watchlist_command_sends_radar_and_paginates_long_lists(self):
        for instrument in Instrument:
            set_watched(123, instrument, True)
        session = AsyncMock()
        bot = Bot("123456:test-token", session=session)
        message = Message.model_validate(
            {
                "message_id": 45, "date": int(NOW.timestamp()),
                "chat": {"id": 123, "type": "private"}, "text": "/watchlist",
            },
            context={"bot": bot},
        )
        async_to_sync(router.propagate_event)("message", message, bot=bot)
        sent = session.await_args.args[1]
        self.assertIsInstance(sent, SendPhoto)
        self.assertEqual(sent.photo.path, WATCHLIST_IMAGE)
        self.assertLess(len(sent.caption), 1024)
        self.assertEqual(sent.reply_markup.inline_keyboard[6][0].callback_data, "watch:page:2")

    def test_telegram_asset_button_edits_the_radar_and_keeps_mock_label(self):
        store_demo_snapshot(NOW)
        session = AsyncMock()
        bot = Bot("123456:test-token", session=session)
        message = Message.model_validate(
            {
                "message_id": 45,
                "date": int(NOW.timestamp()),
                "chat": {"id": 123, "type": "private"},
                "text": "/radar",
            },
            context={"bot": bot},
        )
        with patch("ecohawk.market.services.timezone.now", return_value=NOW):
            async_to_sync(router.propagate_event)("message", message, bot=bot)
            sent = session.await_args.args[1]
            asset_button = sent.reply_markup.inline_keyboard[0][0]
            callback = CallbackQuery.model_validate(
                {
                    "id": "test-callback",
                    "from": {"id": 123, "is_bot": False, "first_name": "Test"},
                    "chat_instance": "test-chat",
                    "data": asset_button.callback_data,
                    "message": message.model_dump(),
                },
                context={"bot": bot},
            )
            async_to_sync(router.propagate_event)("callback_query", callback, bot=bot)

        calls = [call.args[1] for call in session.await_args_list]
        self.assertEqual(len(calls), 3)
        self.assertIsInstance(calls[1], AnswerCallbackQuery)
        edit = calls[2]
        self.assertIsInstance(edit, EditMessageText)
        self.assertEqual((edit.chat_id, edit.message_id), (123, 45))
        self.assertEqual(edit.parse_mode, "HTML")
        self.assertIn("طلای ۱۸ عیار", edit.text)
        self.assertIn("داده‌های آزمایشی", edit.text)
        self.assertIn("زمان ثبت نرخ‌ها", edit.text)
        self.assertNotIn("سکهٔ امامی", edit.text)
        self.assertEqual(edit.reply_markup.inline_keyboard[0][0].callback_data, "radar:overview")

    def test_scan_alert_commands_and_buttons_change_the_private_chat_subscription(self):
        session = AsyncMock()
        bot = Bot("123456:test-token", session=session)
        chat = {"id": 123, "type": "private"}
        message_data = {"message_id": 45, "date": int(NOW.timestamp()), "chat": chat}
        context = {"bot": bot}

        for command, enabled, action in (
            ("/scanalert", False, "scanalert:on"),
            ("/scanalert_on", True, "scanalert:off"),
            ("/scanalert_off", False, "scanalert:on"),
            ("/scanalert on", True, "scanalert:off"),
        ):
            with self.subTest(command=command):
                message = Message.model_validate({**message_data, "text": command}, context=context)
                async_to_sync(router.propagate_event)("message", message, bot=bot)
                sent = session.await_args.args[1]
                self.assertIsInstance(sent, SendMessage)
                self.assertEqual(sent.reply_markup.inline_keyboard[0][0].callback_data, action)
                self.assertEqual(scan_alert_enabled(chat["id"]), enabled)

        for enabled, next_action in ((False, "scanalert:on"), (True, "scanalert:off")):
            button = sent.reply_markup.inline_keyboard[0][0]
            callback = CallbackQuery.model_validate(
                {
                    "id": "test-callback",
                    "from": {"id": chat["id"], "is_bot": False, "first_name": "Test"},
                    "chat_instance": "test-chat",
                    "data": button.callback_data,
                    "message": {**message_data, "text": sent.text},
                },
                context=context,
            )
            async_to_sync(router.propagate_event)("callback_query", callback, bot=bot)

            acknowledged, sent = (call.args[1] for call in session.await_args_list[-2:])
            self.assertIsInstance(acknowledged, AnswerCallbackQuery)
            self.assertIsInstance(sent, EditMessageText)
            self.assertEqual(sent.reply_markup.inline_keyboard[0][0].callback_data, next_action)
            self.assertEqual(scan_alert_enabled(chat["id"]), enabled)

    def test_telegram_handles_missing_quotes(self):
        message = AsyncMock()
        async_to_sync(radar)(message)

        message.answer.assert_awaited_once()
        self.assertIn("قیمت بازار · —", message.answer.await_args.args[0])

    @override_settings(ECOHAWK_RADAR_SOURCE="mock")
    def test_summary_command_shows_latest_prices_and_marks_old_and_missing_rates(self):
        store_demo_snapshot(NOW - timedelta(minutes=7), with_crypto=True)
        store_demo_snapshot(NOW)
        store_demo_snapshot(NOW + timedelta(minutes=1), with_crypto=True)
        session = AsyncMock()
        bot = Bot("123456:test-token", session=session)
        message = Message.model_validate(
            {
                "message_id": 45,
                "date": int(NOW.timestamp()),
                "chat": {"id": 123, "type": "private"},
                "text": "/summary",
            },
            context={"bot": bot},
        )
        with patch("ecohawk.market.telegram.timezone.now", return_value=NOW):
            async_to_sync(router.propagate_event)("message", message, bot=bot)

        session.assert_awaited_once()
        sent = session.await_args.args[1]
        self.assertIsInstance(sent, SendMessage)
        self.assertLess(len(sent.text), 4096)
        self.assertIn("داده‌های آزمایشی", sent.text)
        self.assertIn("طلای ۱۸ عیار · 6,300,000 تومان / گرم · 2026-12-07 15:30", sent.text.splitlines())
        self.assertIn("بیت‌کوین · 6,500,000,000 تومان · 2026-12-07 15:23 · قدیمی", sent.text.splitlines())
        self.assertIn("یورو · ناموجود", sent.text.splitlines())
        self.assertIn("آلت‌کوین‌ها", sent.text.splitlines())

    def test_telegram_crypto_panel_does_not_mix_demo_and_provider_quotes(self):
        call_command("seed_demo", at=NOW.isoformat(), with_crypto=True, stdout=StringIO())
        with patch("ecohawk.market.services.timezone.now", return_value=NOW):
            message = AsyncMock()
            async_to_sync(radar)(message)
            keyboard = message.answer.await_args.kwargs["reply_markup"]
            self.assertIn("radar:crypto", [button.callback_data for row in keyboard.inline_keyboard for button in row])

            demo = async_to_sync(panel_text)("crypto")
            with self.settings(ECOHAWK_RADAR_SOURCE="arzhaam"):
                live = async_to_sync(panel_text)("crypto")

        self.assertIn("داده‌های آزمایشی", demo)
        self.assertIn("<b>81,000</b>", demo)
        self.assertIn("BTC", demo)
        self.assertIn("LTC", demo)
        self.assertNotIn("<b>81,000</b>", live)
        self.assertIn("قیمت · —", live)


class ConcurrentIngestionTests(TransactionTestCase):
    @skipUnless(connection.vendor == "postgresql", "Checks PostgreSQL concurrent writers")
    def test_concurrent_retries_result_in_one_snapshot(self):
        def seed():
            try:
                return store_demo_snapshot(NOW)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(seed)
            second = executor.submit(seed)
            self.assertEqual(sorted([first.result(), second.result()]), [0, 4])
        self.assertEqual(QuoteObservation.objects.count(), 4)

    @skipUnless(connection.vendor == "postgresql", "Checks PostgreSQL concurrent writers")
    def test_only_one_live_worker_polls_the_upstream_per_interval(self):
        barrier = Barrier(2, timeout=5)
        payload = provider_payload(datetime.now(UTC) - timedelta(seconds=1))

        def poll():
            try:
                with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload))) as client:
                    barrier.wait()
                    return poll_arzhaam(client, "test-key").status
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(poll)
            second = executor.submit(poll)
            self.assertEqual(sorted([first.result(), second.result()]), ["deferred", "ok"])
        self.assertEqual(IngestionRun.objects.count(), 1)
        self.assertEqual(QuoteObservation.objects.count(), 4)


def provider_payload(at=NOW):
    return {
        "meta": {"currency": "toman", "source": "live", "cacheAgeMs": 120000},
        "rates": [
            {"assetId": asset, "price": price, "updatedAt": at.isoformat()}
            for asset, price in (
                ("gold_xau", 248827814.4),
                ("usd", 80000),
                ("gold_18", 6300000),
                ("coin_emami", 62000000),
            )
        ],
    }


def native_provider_payload(at=NOW, *, ounce=3110.34768):
    payload = provider_payload(at)
    payload["meta"]["currency"] = None
    payload["rates"][0]["price"] = ounce
    payload["rates"][3]["price"] = 62000
    return payload


def gold_api_response(at=NOW, *, currency="USD"):
    return httpx.Response(200, json={"symbol": "XAU", "currency": currency, "price": 3110.34768, "updatedAt": at.isoformat()})


class ArzhaamClientTests(SimpleTestCase):
    def setUp(self):
        provider_clock = self.enterContext(patch("ecohawk.market.arzhaam.datetime", wraps=datetime))
        provider_clock.now.return_value = NOW

    def test_requests_documented_assets_and_maps_prices_with_decimal_precision(self):
        def responder(request):
            self.assertEqual((request.method, request.url.host, request.url.path), ("GET", "arzhaam.ir", "/api/rates/latest"))
            self.assertEqual(request.headers["X-App-Key"], "test-key")
            self.assertEqual(set(request.url.params["assets"].split(",")), {"gold_xau", "usd", "gold_18", "coin_emami"})
            payload = provider_payload()
            payload["meta"]["cacheAgeMs"] = 120000.5
            return httpx.Response(200, json=payload)

        with httpx.Client(transport=httpx.MockTransport(responder)) as client:
            quotes = fetch_quotes(client, "test-key")

        self.assertEqual(quotes[0].instrument, Instrument.XAU_SPOT)
        self.assertEqual(quotes[0].currency, "toman")
        self.assertEqual(quotes[0].price, Decimal("248827814.4"))
        self.assertFalse(any(quote.is_mock for quote in quotes))

    def test_normalizes_native_units_when_currency_tag_is_null_or_absent(self):
        null_currency = native_provider_payload()
        missing_currency = native_provider_payload()
        del missing_currency["meta"]["currency"]

        for payload in (null_currency, missing_currency):
            with self.subTest(meta=payload["meta"]):
                transport = httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
                with httpx.Client(transport=transport) as client:
                    ounce, usd, gold, coin = fetch_quotes(client, "test-key")
                self.assertEqual((ounce.currency, ounce.price), ("USD", Decimal("3110.34768")))
                self.assertEqual((usd.currency, usd.price), ("toman", Decimal("80000")))
                self.assertEqual((gold.currency, gold.price), ("toman", Decimal("6300000")))
                self.assertEqual((coin.currency, coin.price), ("toman", Decimal("62000000")))

    def test_rejects_wrong_currency_invalid_prices_and_future_timestamps(self):
        wrong_currency = provider_payload()
        wrong_currency["meta"]["currency"] = "irr"
        string_price = provider_payload()
        string_price["rates"][0]["price"] = "248827814.4"
        duplicate = provider_payload()
        duplicate["rates"].append(duplicate["rates"][0])
        future = provider_payload(NOW + timedelta(days=365))
        for payload in (wrong_currency, string_price, duplicate, future):
            with self.subTest(payload=payload):
                transport = httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
                with httpx.Client(transport=transport) as client, self.assertRaisesRegex(ArzhaamError, "invalid_payload"):
                    fetch_quotes(client, "test-key")

    def test_retries_a_transient_timeout_only_once(self):
        attempts = 0

        def responder(request):
            nonlocal attempts
            attempts += 1
            raise httpx.ReadTimeout("sensitive response text", request=request)

        with (
            httpx.Client(transport=httpx.MockTransport(responder)) as client,
            patch("ecohawk.market.arzhaam.sleep") as delay,
            self.assertRaisesRegex(ArzhaamError, "^provider_unavailable$"),
        ):
            fetch_quotes(client, "test-key")

        self.assertEqual(attempts, 2)
        delay.assert_called_once_with(1)

    def test_does_not_follow_redirects_or_send_credentials_to_another_host(self):
        hosts = []

        def responder(request):
            hosts.append(request.url.host)
            return httpx.Response(302, headers={"Location": "https://example.test/other"})

        with httpx.Client(transport=httpx.MockTransport(responder), follow_redirects=True) as client:
            with self.assertRaisesRegex(ArzhaamError, "provider_unavailable"):
                fetch_quotes(client, "test-key")
        self.assertEqual(hosts, ["arzhaam.ir"])


@override_settings(ECOHAWK_RADAR_SOURCE="arzhaam")
class LiveRadarTests(TestCase):
    def poll(self, response, at=NOW, *, fallback_response=None):
        def responder(request):
            if request.url.host == "arzhaam.ir":
                self.assertEqual(request.headers["X-App-Key"], "test-key")
                return response
            self.assertEqual((request.url.host, request.url.path), ("api.gold-api.com", "/price/XAU"))
            self.assertNotIn("X-App-Key", request.headers)
            self.assertIsNotNone(fallback_response, "Unexpected request to the fallback provider")
            return fallback_response

        transport = httpx.MockTransport(responder)
        with (
            httpx.Client(transport=transport) as client,
            patch("ecohawk.market.ingestion.timezone.now", return_value=at),
            patch("ecohawk.market.arzhaam.datetime", wraps=datetime) as provider_clock,
            patch("ecohawk.market.gold_api.datetime", wraps=datetime) as fallback_clock,
        ):
            provider_clock.now.return_value = at
            fallback_clock.now.return_value = at
            return poll_arzhaam(client, "test-key")

    def get_gold(self, at=NOW):
        with patch("ecohawk.market.services.timezone.now", return_value=at):
            return self.client.get(reverse("gold-valuation"))

    def test_live_mode_never_uses_demo_values(self):
        store_demo_snapshot(NOW)

        response = self.get_gold()

        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.json()["is_mock"])
        self.assertNotIn("last_quote", response.json())

    def test_ingestion_replay_is_idempotent_and_same_timestamp_revision_is_retained(self):
        payload = provider_payload()
        self.assertEqual(self.poll(httpx.Response(200, json=payload)).new_quotes, 4)
        self.assertEqual(self.poll(httpx.Response(200, json=payload), NOW + timedelta(minutes=3)).new_quotes, 0)
        payload["rates"][2]["price"] = 6420000
        revised_at = NOW + timedelta(minutes=6)
        self.assertEqual(self.poll(httpx.Response(200, json=payload), revised_at).new_quotes, 1)

        self.assertEqual(QuoteObservation.objects.count(), 5)
        last_gold = self.get_gold(revised_at).json()
        self.assertEqual(last_gold["valuation_basis"], "local_currency_ounce")
        self.assertEqual(len(last_gold["quotes"]), 2)
        self.assertEqual(Decimal(last_gold["market_price"]), Decimal("6420000"))
        self.assertEqual(Decimal(last_gold["intrinsic_value"]), Decimal("6000000"))
        self.assertEqual(Decimal(self.get_gold(NOW).json()["market_price"]), Decimal("6300000"))

    def test_stale_or_missing_batches_leave_last_good_prices_unvalued(self):
        self.poll(httpx.Response(200, json=provider_payload()))
        bad_payloads = []
        stale = provider_payload()
        stale["meta"]["source"] = "stale"
        bad_payloads.append((stale, "provider_stale"))
        old_cache = provider_payload()
        old_cache["meta"]["cacheAgeMs"] = 300001
        bad_payloads.append((old_cache, "provider_stale"))
        missing = provider_payload()
        missing["rates"].pop()
        bad_payloads.append((missing, "provider_missing_quotes"))

        for minutes, (payload, code) in enumerate(bad_payloads, start=1):
            at = NOW + timedelta(minutes=3 * minutes)
            self.assertEqual(self.poll(httpx.Response(200, json=payload), at).status, code)
            response = self.get_gold(at)
            self.assertEqual(response.status_code, 503)
            self.assertIn("no-store", response.headers["Cache-Control"])
            self.assertEqual(response.json()["code"], code)
            self.assertNotIn("intrinsic_value", response.json())
            self.assertEqual(response.json()["last_quote"]["retrieved_at"], NOW.isoformat())
        self.assertEqual(QuoteObservation.objects.count(), 4)

    def test_live_valuation_uses_market_timestamps_even_if_the_provider_cache_is_fresh(self):
        market_time = NOW - timedelta(minutes=16)
        result = self.poll(httpx.Response(200, json=provider_payload(market_time)))
        self.assertEqual(result.status, "ok")

        response = self.get_gold()

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["code"], "stale_quotes")

    def test_native_oz_is_converted_using_the_free_market_usd_quote(self):
        self.assertEqual(self.poll(httpx.Response(200, json=native_provider_payload())).status, "ok")

        gold_response = self.get_gold()

        self.assertEqual(gold_response.status_code, 200)
        gold = gold_response.json()
        self.assertEqual(gold["valuation_basis"], "usd_ounce_with_fx")
        self.assertEqual(len(gold["quotes"]), 3)
        self.assertEqual(Decimal(gold["intrinsic_value"]), Decimal("6000000"))

    def test_zero_ounce_and_backup_failure_preserve_rates_but_block_valuation(self):
        self.poll(httpx.Response(200, json=native_provider_payload()))
        at = NOW + timedelta(minutes=3)
        incomplete = native_provider_payload(at, ounce=0)
        incomplete["rates"][0]["updatedAt"] = None

        result = self.poll(httpx.Response(200, json=incomplete), at, fallback_response=httpx.Response(503))

        self.assertEqual((result.status, result.new_quotes), ("gold_api_unavailable", 3))
        self.assertEqual(QuoteObservation.objects.filter(instrument_id=Instrument.XAU_SPOT).count(), 1)
        self.assertEqual(QuoteObservation.objects.count(), 7)
        response = self.get_gold(at)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["code"], "gold_api_unavailable")
        self.assertEqual(response.json()["last_quote"]["observed_at"], at.isoformat())
        self.assertNotIn("intrinsic_value", response.json())

    def test_gold_api_supplies_only_the_missing_ounce_and_its_source_is_reported(self):
        partial = httpx.Response(200, json=native_provider_payload(ounce=0))
        result = self.poll(partial, fallback_response=gold_api_response())

        self.assertEqual((result.status, result.new_quotes, result.fallback_provider), ("ok", 4, "gold-api"))
        run = IngestionRun.objects.get()
        self.assertEqual(run.fallback_ounce.provider_id, "gold-api")
        self.assertEqual(QuoteObservation.objects.filter(provider_id="arzhaam").count(), 3)
        self.assertEqual(QuoteObservation.objects.filter(provider_id="gold-api").count(), 1)
        with patch("ecohawk.market.services.timezone.now", return_value=NOW):
            gold = self.client.get(reverse("gold-valuation"))
            coin = self.client.get(reverse("coin-valuation"))
        for response in (gold, coin):
            self.assertEqual(response.status_code, 200)
            payload = response.json()
            self.assertEqual(payload["valuation_basis"], "usd_ounce_with_fx")
            self.assertFalse(payload["is_mock"])
            self.assertEqual([quote["provider"] for quote in payload["quotes"]], ["gold-api", "arzhaam", "arzhaam"])
        self.assertEqual(Decimal(gold.json()["intrinsic_value"]), Decimal("6000000"))

    def test_live_summary_uses_fallback_ounce_and_separate_freshness_limits(self):
        store_demo_snapshot(NOW, with_crypto=True)
        self.poll(httpx.Response(200, json=native_provider_payload(ounce=0)), fallback_response=gold_api_response())
        message = AsyncMock()
        with patch("ecohawk.market.telegram.timezone.now", return_value=NOW + timedelta(minutes=16)):
            async_to_sync(market_summary)(message)

        lines = message.answer.await_args.args[0].splitlines()
        self.assertNotIn("🧪 داده‌های آزمایشی", lines)
        self.assertIn("اونس جهانی طلا · 3,110.34768 دلار / اونس تروا · 2026-12-07 15:30 · gold-api · قدیمی", lines)
        self.assertIn("دلار بازار آزاد · 80,000 تومان · 2026-12-07 15:30", lines)
        self.assertIn("بیت‌کوین · ناموجود", lines)

    def test_stale_primary_uses_backup_then_recovers_to_Arzhaam(self):
        old_primary = provider_payload()
        old_primary["rates"][0]["updatedAt"] = (NOW - timedelta(minutes=16)).isoformat()
        backup = self.poll(httpx.Response(200, json=old_primary), fallback_response=gold_api_response())
        self.assertEqual(backup.fallback_provider, "gold-api")

        recovered_at = NOW + timedelta(minutes=3)
        recovery = self.poll(httpx.Response(200, json=provider_payload(recovered_at)), recovered_at)

        self.assertEqual(recovery.status, "ok")
        self.assertIsNone(recovery.fallback_provider)
        self.assertEqual(self.get_gold(recovered_at).json()["quotes"][0]["provider"], "arzhaam")
        self.assertEqual(self.get_gold(NOW).json()["quotes"][0]["provider"], "gold-api")

    def test_stale_or_non_usd_backup_is_not_stored(self):
        partial = httpx.Response(200, json=native_provider_payload(ounce=0))
        stale = gold_api_response(NOW - timedelta(minutes=16))
        result = self.poll(partial, fallback_response=stale)
        self.assertEqual(result.status, "gold_api_stale")
        self.assertEqual(result.new_quotes, 3)

        at = NOW + timedelta(minutes=3)
        wrong_currency = gold_api_response(at, currency="EUR")
        result = self.poll(partial, at, fallback_response=wrong_currency)

        self.assertEqual(result.status, "gold_api_invalid_payload")
        self.assertFalse(QuoteObservation.objects.filter(provider_id="gold-api").exists())
        self.assertEqual(self.get_gold(at).status_code, 503)

    def test_fallback_still_enforces_alignment_with_local_rate_timestamps(self):
        old_local = native_provider_payload(NOW - timedelta(minutes=12), ounce=0)
        result = self.poll(httpx.Response(200, json=old_local), fallback_response=gold_api_response())
        self.assertEqual(result.fallback_provider, "gold-api")

        response = self.get_gold()

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["code"], "unsynchronized_quotes")

    def test_rate_limit_blocks_requests_until_retry_after_even_across_runs(self):
        response = httpx.Response(429, headers={"Retry-After": "600"})
        with patch("ecohawk.market.arzhaam.sleep") as sleep:
            result = self.poll(response)
        sleep.assert_not_called()
        self.assertEqual(result.status, "provider_rate_limited")
        self.assertEqual(result.next_attempt_at, NOW + timedelta(minutes=10))

        with patch("ecohawk.market.ingestion.fetch_quotes") as fetch:
            deferred = self.poll(httpx.Response(200), NOW + timedelta(minutes=3))
        fetch.assert_not_called()
        self.assertEqual(deferred.status, "deferred")
        self.assertEqual(IngestionRun.objects.count(), 1)

    def test_live_telegram_uses_ounce_basis_and_coin_reference(self):
        self.poll(httpx.Response(200, json=provider_payload()))
        message = AsyncMock()
        with patch("ecohawk.market.services.timezone.now", return_value=NOW):
            coin = self.client.get(reverse("coin-valuation"))
            async_to_sync(radar)(message)

        self.assertEqual(coin.status_code, 200)
        self.assertEqual(coin.json()["coin_spec"]["weight_grams"], "8.136")
        self.assertFalse(coin.json()["coin_spec"]["is_mock"])
        text = message.answer.await_args.args[0]
        self.assertIn("قیمت اونس به تومان", text)
        self.assertNotIn("آزمایشی", text)
        self.assertIn("arzhaam", text)

    def test_missing_api_key_exits_before_claiming_a_run(self):
        with patch.dict("os.environ", {"ARZHAM_API_KEY": ""}):
            with self.assertRaisesRegex(CommandError, "Set ARZHAM_API_KEY"):
                call_command("ingest_arzhaam")
        self.assertFalse(IngestionRun.objects.exists())

    def test_ingest_command_reports_the_invalid_field_without_echoing_input(self):
        payload = provider_payload()
        payload["rates"][0]["updatedAt"] = "private-upstream-value"
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
        client = httpx.Client(transport=transport)
        self.addCleanup(client.close)
        with (
            patch.dict("os.environ", {"ARZHAM_API_KEY": "private-test-key"}),
            patch("ecohawk.market.management.commands.ingest_arzhaam.httpx.Client", return_value=client),
            self.assertRaises(CommandError) as error,
        ):
            call_command("ingest_arzhaam")

        message = str(error.exception)
        self.assertIn("gold_xau.updatedAt", message)
        self.assertNotIn("private-upstream-value", message)
        self.assertNotIn("private-test-key", message)
        self.assertFalse(QuoteObservation.objects.exists())
