from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from discovery_api.lead_purchase import (
    ChangedOffer,
    protect_notification,
    register_purchase_callbacks,
    render,
)


class PurchaseCardTests(TestCase):
    def setUp(self):
        self.original = {
            "text": "Новый лид: @author",
            "buttons": [
                [
                    {
                        "text": "Открыть карточку",
                        "url": "https://leadochka.f5tech.ru/leads?leadId=42",
                    },
                    {"text": "Написать", "url": "https://t.me/author"},
                ]
            ],
        }
        self.preview = dict(
            text="Нужен дизайн",
            purchased=False,
            available=True,
            price=10,
            balance=100,
            projectId=1,
            quote_id="11111111-1111-4111-8111-111111111111",
            canSpend=True,
            canTopUp=True,
        )

    @patch("discovery_api.lead_purchase.load")
    def test_locked_replaces_original_text_and_links(self, load):
        load.return_value = self.preview
        card = protect_notification(17, self.original)
        self.assertNotIn("author", str(card))
        self.assertIn("Купить лид", str(card))
        self.assertIn("lead:quote:42", str(card))
        load.assert_called_once_with(17, 42)

    @patch("discovery_api.lead_purchase.load", side_effect=OSError("offline"))
    def test_failure_or_group_message_never_exposes_sender(self, load):
        for target in (17, -123):
            card = protect_notification(target, self.original)
            self.assertNotIn("author", str(card))
            self.assertNotIn("Написать", str(card))
        self.assertEqual(load.call_count, 1)

    @patch("discovery_api.lead_purchase.load")
    def test_private_callback_quotes_then_buys(self, load):
        bot = Mock()
        handlers = []
        bot.callback_query_handler.return_value = lambda fn: handlers.append(fn)
        register_purchase_callbacks(bot, lambda rows: rows)
        query = SimpleNamespace(
            id="test",
            from_user=SimpleNamespace(id=17),
            message=SimpleNamespace(
                chat=SimpleNamespace(type="private", id=17), message_id=5
            ),
        )
        load.return_value = self.preview
        query.data = "lead:quote:42"
        handlers[0](query)
        self.assertIn(
            "Купить за 10 кредитов", str(bot.edit_message_text.call_args)
        )
        self.assertIn("Лид №42", str(bot.edit_message_text.call_args))
        self.assertIn("+10 баллов", str(bot.edit_message_text.call_args))
        self.assertNotIn("Написать", str(bot.edit_message_text.call_args))
        load.return_value = dict(
            self.preview,
            purchased=True,
            authorUrl="https://t.me/author",
            channel="Источник",
        )
        query.data = "lead:buy:42:11111111111141118111111111111111"
        handlers[0](query)
        load.assert_called_with(17, 42, "buy", self.preview["quote_id"])
        self.assertIn("Написать автору", str(bot.edit_message_text.call_args))
        query.from_user.id = 31
        load.reset_mock()
        handlers[0](query)
        load.assert_not_called()

    @patch("discovery_api.lead_purchase.load")
    def test_stale_button_shows_fresh_price_before_retry(self, load):
        bot = Mock()
        handlers = []
        bot.callback_query_handler.return_value = lambda fn: handlers.append(fn)
        register_purchase_callbacks(bot, lambda rows: rows)
        query = SimpleNamespace(id="again", from_user=SimpleNamespace(id=17),
            message=SimpleNamespace(chat=SimpleNamespace(type="private", id=17), message_id=5),
            data="lead:buy:42:22222222222242228222222222222222")
        load.side_effect = [ChangedOffer("Цена изменилась"), self.preview]
        handlers[0](query)
        self.assertEqual(load.call_count, 2)
        load.assert_called_with(17, 42)
        self.assertIn("lead:buy:42:11111111111141118111111111111111", str(bot.edit_message_text.call_args))

    def test_zero_cost_receipt_shows_points_only_for_purchase(self):
        bought = dict(self.preview, purchased=True, charged=0)
        self.assertIn("0 кредитов · +10 баллов", render(42, bought, receipt=True)["text"])
        self.assertNotIn("+10 баллов", render(42, bought)["text"])

    def test_insufficient_funds_show_wallet_without_confirmation(self):
        card = render(
            42, dict(self.preview, balance=0, text="<b>Запрос</b>"), confirm=True
        )
        self.assertIn("Пополнить баланс", str(card["buttons"]))
        self.assertNotIn("lead:buy:", str(card["buttons"]))
        self.assertEqual(card["parse_mode"], "HTML")
        self.assertNotIn("<b>", card["text"])

    def test_rights_apply_to_buttons_and_stale_quotes(self):
        for confirm in (False, True):
            buttons = render(42, dict(self.preview, canSpend=False), confirm)["buttons"]
            self.assertNotIn("lead:buy:", str(buttons))
            self.assertNotIn("lead:quote:", str(buttons))
        buttons = render(42, dict(self.preview, balance=0, canTopUp=False), True)["buttons"]
        self.assertNotIn("Пополнить баланс", str(buttons))
        self.assertNotIn("lead:buy:", str(buttons))

class AccountWalletTests(TestCase):
    def test_project_limit_blocks_confirmation_even_with_money(self):
        card = render(42, dict(text="Лид", purchased=False, available=True, canSpend=True,
            price=24, balance=640, projectId=3, problem="Не хватает лимита проекта"), True)
        self.assertNotIn("lead:buy:", str(card["buttons"]))
        self.assertIn("Не хватает лимита проекта", card["text"])

    @patch("discovery_api.lead_purchase.load")
    def test_inaccessible_delivery_is_not_sent(self, load):
        from discovery_api.lead_purchase import InaccessibleLead
        load.side_effect = InaccessibleLead("Лид недоступен")
        event = {"buttons": [[{"url":"https://example.invalid/leads?leadId=42"}]]}
        self.assertIsNone(protect_notification(17, event))
