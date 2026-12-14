import json
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.test import SimpleTestCase

import market_listing_alert
from dashboard.forms import TelegramSettingsForm
from web_services.process_runner import run_market_listing_alert
from web_services.config_files import SorarePaths


NOW = datetime(2026, 9, 5, 10, 0, tzinfo=ZoneInfo("UTC"))


def card(rarity="rare", *, slug="mbappe-2026-rare-1"):
    return {
        "assetId": f"asset-{rarity}", "slug": slug, "rarityTyped": rarity,
        "seasonYear": 2026, "serialNumber": 1, "inSeasonEligible": True,
        "anyPlayer": {"slug": "kylian-mbappe", "displayName": "Kylian Mbappé", "squaredPictureUrl": "player.png"},
        "anyTeam": {"name": "Real Madrid"},
    }


def offer(offer_id="offer-new", rarity="rare", price=60300):
    return {
        "id": offer_id, "receiverSide": {"amounts": {"eurCents": price}},
        "senderSide": {"anyCards": [card(rarity)]},
    }


def history(price, typename="TokenAuction", offer_type=None):
    deal = {"__typename": typename}
    if offer_type:
        deal["type"] = offer_type
    return {
        "amounts": {"eurCents": price}, "date": "2026-09-04T10:00:00Z",
        "card": {"seasonYear": 2026, "inSeasonEligible": True}, "deal": deal,
    }


class MarketListingAlertTests(SimpleTestCase):
    def test_alert_configuration_is_adjustable(self):
        form = TelegramSettingsForm({
            "auction_alert_minutes": 3, "auction_alert_min_saving_percent": 20,
            "auction_alert_rarities": ["rare"],
            "market_alert_min_saving_percent": "27.5",
            "market_alert_min_limited_value_eur": "2.25",
            "market_alert_min_comparables": "3",
            "bargain_alert_enabled": "on", "bargain_alert_min_saving_percent": "40", "bargain_alert_auction_minutes": "10",
            "valuation_sales_weight": "3", "valuation_parity_weight": "2", "valuation_floor_weight": "1",
            "notify_mode": "all", "notify_drop_eur": "1", "rarity": "rare",
            "classic_players": "Jugador 10", "in_season_players": "",
        })
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(str(form.cleaned_data["market_alert_min_saving_percent"]), "27.5")
        self.assertEqual(form.cleaned_data["market_alert_min_comparables"], 3)

    def test_strong_bargain_threshold_cannot_be_lower_than_normal_alerts(self):
        form = TelegramSettingsForm({
            "auction_alert_minutes": 3, "auction_alert_min_saving_percent": 20,
            "auction_alert_rarities": ["rare"],
            "market_alert_min_saving_percent": "27.5",
            "market_alert_min_limited_value_eur": "2.25",
            "market_alert_min_comparables": "3",
            "bargain_alert_enabled": "on", "bargain_alert_min_saving_percent": "25", "bargain_alert_auction_minutes": "10",
            "valuation_sales_weight": "3", "valuation_parity_weight": "2", "valuation_floor_weight": "1",
            "notify_mode": "all", "notify_drop_eur": "1", "rarity": "rare",
            "classic_players": "Jugador 10", "in_season_players": "",
        })
        self.assertFalse(form.is_valid())
        self.assertIn("bargain_alert_min_saving_percent", form.errors)

    def test_bargain_message_uses_rarity_icon_and_explains_limited_ratio(self):
        message = market_listing_alert._message(
            offer(), 603, {"fair_value": 900, "limited_value": 250, "ratio": 4}, 33, premium=True,
        )
        self.assertIn("🔴 <b>Kylian Mbappé</b>", message)
        self.assertIn("equiv. Rare por Limited 250.00 € × 4.00 = 1000.00 €", message)

    def test_same_price_is_suppressed_for_48_hours_but_lower_price_is_new(self):
        notified = {}
        market_listing_alert._remember_price_alert(notified, "market", offer(), 603, NOW)
        self.assertTrue(market_listing_alert._repeat_price_alert(notified, "market", offer(), 603, NOW + timedelta(hours=2)))
        self.assertFalse(market_listing_alert._repeat_price_alert(notified, "market", offer(), 602, NOW + timedelta(hours=2)))
        self.assertFalse(market_listing_alert._repeat_price_alert(notified, "market", offer(), 603, NOW + timedelta(hours=49)))

    @patch("web_services.process_runner._run_command")
    def test_runner_uses_market_listing_script(self, run_command):
        paths = SorarePaths(repo_root=Path(__file__).resolve().parents[2])
        run_market_listing_alert(paths, dry_run=True)
        command = run_command.call_args.args[0]
        self.assertTrue(command[1].endswith("market_listing_alert.py"))
        self.assertEqual(command[-1], "--dry-run")

    def test_only_laliga_rare_inseason_candidates_are_kept(self):
        roster = {"kylian-mbappe": {}}
        self.assertTrue(market_listing_alert._matching_listing(offer(), roster))
        self.assertFalse(market_listing_alert._matching_listing(offer(rarity="limited"), roster))
        self.assertFalse(market_listing_alert._matching_listing(offer(), {"other-player": {}}))

    def test_price_change_creates_a_new_listing_version(self):
        self.assertNotEqual(
            market_listing_alert._offer_version_key(offer(price=60300)),
            market_listing_alert._offer_version_key(offer(price=55000)),
        )

    def test_history_uses_auctions_and_public_offers_but_not_instant_sales(self):
        prices = [
            history(85000),
            history(90000, "TokenOffer", "SINGLE_BUY_OFFER"),
            history(60000, "TokenOffer", "SINGLE_SALE_OFFER"),
        ]
        rows = market_listing_alert._comparable_sales(prices, (1, 1, 2000), NOW)
        self.assertEqual([row["eur"] for row in rows], [850.0, 900.0])

    @patch("market_listing_alert.graphql_request")
    @patch("market_listing_alert.get_live_single_sale_offers")
    def test_fair_value_excludes_new_listing_from_floor(self, live_offers, graphql):
        live_offers.return_value = [
            offer("offer-new", "rare", 60300), offer("rare-peer", "rare", 100000),
            offer("limited-floor", "limited", 25000),
        ]
        graphql.return_value = {"tokens": {
            "rare": [history(85000), history(90000)],
            "limited": [history(24000, "TokenOffer", "SINGLE_BUY_OFFER")],
        }}
        valuation = market_listing_alert._player_valuation(
            offer(), {}, (1, 1, 2000), NOW, ratio=4, ratio_source="learned",
        )
        self.assertEqual(valuation["rare_peer_floor"], 1000)
        self.assertEqual(valuation["limited_value"], 240)
        self.assertGreaterEqual(valuation["fair_value"], 880)
        self.assertLessEqual(valuation["fair_value"], 930)
        saving = (valuation["fair_value"] - 603) / valuation["fair_value"] * 100
        self.assertGreater(saving, 25)

    @patch("market_listing_alert.time.sleep")
    @patch("market_listing_alert.graphql_request", return_value={"tokens": {"rare": [], "limited": []}})
    @patch("market_listing_alert.get_live_single_sale_offers")
    def test_cached_opportunity_values_fill_sparse_live_data(self, live_offers, _graphql, _sleep):
        live_offers.return_value = [offer("offer-new", "rare", 8000), offer("rare-peer", "rare", 12000)]
        snapshot_row = {
            "limited": {"market_value": 25, "sales_reference": 24, "sales": [{"eur": 24}]},
            "rare": {"sales_reference": 100, "confidence": "medium", "sales": [{"eur": 100}]},
        }
        valuation = market_listing_alert._player_valuation(
            offer(price=8000), {}, (1, 1, 2000), NOW, 4, "learned", snapshot_row,
        )
        self.assertEqual(valuation["limited_value"], 25)
        self.assertEqual(valuation["rare_sales_reference"], 100)
        self.assertIsNotNone(valuation["fair_value"])

    @patch("market_listing_alert.time.sleep")
    @patch("market_listing_alert._send_telegram")
    @patch("market_listing_alert._player_valuation")
    @patch("market_listing_alert._fetch_recent_listings")
    @patch("market_listing_alert.fetch_exchange_rates", return_value=(1, 1, 2000))
    @patch("market_listing_alert.build_headers", return_value={})
    @patch("market_listing_alert.read_config", return_value={"TELEGRAM_BOT_TOKEN": "token", "TELEGRAM_CHAT_ID": "chat"})
    @patch("market_listing_alert._opportunity_context", return_value=({"kylian-mbappe": {"limited": {"market_value": 250}}}, 4, "learned"))
    @patch("market_listing_alert.parse_key_value_file", return_value={
        "MARKET_ALERT_ENABLED": "true", "MARKET_ALERT_MIN_SAVING_PERCENT": "25",
        "MARKET_ALERT_MIN_LIMITED_VALUE_EUR": "1", "MARKET_ALERT_MIN_COMPARABLES": "1",
    })
    def test_run_alerts_once_and_remembers_offer(self, _settings, _context, _config, _headers, _rates, fetch, valuation, send, _sleep):
        same_price_after_refresh = offer()
        same_price_after_refresh["updatedAt"] = "2026-09-05T10:30:00Z"
        fetch.side_effect = [[offer()], [same_price_after_refresh]]
        valuation.return_value = {
            "fair_value": 900, "limited_value": 250, "rare_sales_count": 2,
            "rare_peer_floor": 1000, "rare_sales_reference": 875, "ratio": 4,
        }
        with tempfile.TemporaryDirectory() as temporary:
            state_path = Path(temporary) / "state.json"
            with patch.object(market_listing_alert, "STATE_PATH", state_path):
                self.assertEqual(market_listing_alert.run(now=NOW), 0)
                self.assertEqual(market_listing_alert.run(now=NOW), 0)
                state = json.loads(state_path.read_text())
        send.assert_called_once()
        self.assertEqual(valuation.call_count, 1)
        self.assertTrue(any(key.startswith("offer-new:") for key in state["seen"]))

    def test_limited_floor_cap_by_rarity(self):
        from web_services.opportunity_market import limited_floor_cap
        self.assertEqual(limited_floor_cap("rare", 1.6), 7.2)
        self.assertEqual(limited_floor_cap("rare", 2, 4), 8)
        self.assertEqual(limited_floor_cap("super_rare", 1), 25)
        self.assertIsNone(limited_floor_cap("rare", None))

    def test_alert_channels_never_alert_without_saving(self):
        from web_services.opportunity_market import alert_channels
        rules = {"min_saving": 25, "bargain_min_saving": 40, "strong_multiple": 2.5}
        # 14 € con valor 10 €: aunque vaya a x1,4 del suelo Limited, no se avisa.
        self.assertEqual(alert_channels(0, 1.4, **rules), (False, False))
        self.assertEqual(alert_channels(10, 3, **rules), (False, False))
        self.assertEqual(alert_channels(30, 3, **rules), (True, False))
        self.assertEqual(alert_channels(45, 3, **rules), (True, True))
        # Barata frente al suelo Limited: basta el ahorro normal para ser ganga.
        self.assertEqual(alert_channels(30, 2.2, **rules), (True, True))
        self.assertEqual(alert_channels(20, 2.2, **rules), (False, False))
        # Sin ninguna referencia Rare real, nunca va a gangas.
        self.assertEqual(alert_channels(60, 2, has_rare_reference=False, **rules), (True, False))

    def test_big_clubs_need_less_saving(self):
        from web_services.opportunity_market import alert_channels, is_big_club
        self.assertTrue(is_big_club("Atlético de Madrid"))
        self.assertTrue(is_big_club("Real Madrid"))
        self.assertTrue(is_big_club("FC Barcelona"))
        self.assertFalse(is_big_club("RCD Espanyol de Barcelona"))
        self.assertFalse(is_big_club("Rayo Vallecano"))
        rules = {"min_saving": 25, "bargain_min_saving": 40, "big_club_bonus": 10}
        self.assertEqual(alert_channels(32, big_club=True, **rules), (True, True))
        self.assertEqual(alert_channels(32, big_club=False, **rules), (True, False))
        self.assertEqual(alert_channels(18, big_club=True, **rules), (True, False))

    @patch("market_listing_alert.time.sleep")
    @patch("market_listing_alert._send_telegram")
    @patch("market_listing_alert._player_valuation")
    @patch("market_listing_alert._fetch_recent_listings")
    @patch("market_listing_alert.fetch_exchange_rates", return_value=(1, 1, 2000))
    @patch("market_listing_alert.build_headers", return_value={})
    @patch("market_listing_alert.read_config", return_value={
        "TELEGRAM_BOT_TOKEN": "token", "TELEGRAM_CHAT_ID": "chat", "TELEGRAM_BARGAIN_CHAT_ID": "gangas",
    })
    @patch("market_listing_alert._opportunity_context", return_value=({"kylian-mbappe": {}}, 4, "learned"))
    @patch("market_listing_alert.parse_key_value_file", return_value={
        "MARKET_ALERT_ENABLED": "true", "MARKET_ALERT_MIN_SAVING_PERCENT": "25",
        "BARGAIN_ALERT_ENABLED": "true", "BARGAIN_ALERT_MIN_SAVING_PERCENT": "40",
    })
    def test_rare_close_to_limited_floor_goes_to_both_channels(self, _settings, _context, _config, _headers, _rates, fetch, valuation, send, _sleep):
        fetch.return_value = [offer(price=2200)]
        # Ahorro del 27 % (no llega al 40 %), pero cuesta x2,2 el suelo Limited.
        valuation.return_value = {
            "fair_value": 30, "limited_value": 10, "limited_floor": 10, "rare_sales_count": 3,
            "rare_peer_floor": 30, "rare_sales_reference": 24, "ratio": 4,
        }
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(market_listing_alert, "STATE_PATH", Path(temporary) / "state.json"):
                self.assertEqual(market_listing_alert.run(now=NOW), 0)
        self.assertEqual([call.args[1] for call in send.call_args_list], ["chat", "gangas"])
        self.assertIn("x2.2 suelo Limited", send.call_args_list[0].args[2])

    @patch("market_listing_alert.time.sleep")
    @patch("market_listing_alert._send_telegram")
    @patch("market_listing_alert._player_valuation")
    @patch("market_listing_alert._fetch_recent_listings")
    @patch("market_listing_alert.fetch_exchange_rates", return_value=(1, 1, 2000))
    @patch("market_listing_alert.build_headers", return_value={})
    @patch("market_listing_alert.read_config", return_value={"TELEGRAM_BOT_TOKEN": "token", "TELEGRAM_CHAT_ID": "chat"})
    @patch("market_listing_alert._opportunity_context", return_value=({"kylian-mbappe": {}}, 4, "learned"))
    @patch("market_listing_alert.parse_key_value_file", return_value={
        "MARKET_ALERT_ENABLED": "true", "MARKET_ALERT_MIN_SAVING_PERCENT": "25",
    })
    def test_high_saving_above_limited_multiple_is_not_alerted(self, _settings, _context, _config, _headers, _rates, fetch, valuation, send, _sleep):
        fetch.return_value = [offer(price=4700)]
        # El valor justo dice 40 % de ahorro, pero cuesta x4,7 el suelo Limited.
        valuation.return_value = {
            "fair_value": 78, "limited_value": 10, "limited_floor": 10, "rare_sales_count": 0,
            "rare_peer_floor": None, "parity_reference": 45, "ratio": 4.5,
        }
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(market_listing_alert, "STATE_PATH", Path(temporary) / "state.json"):
                self.assertEqual(market_listing_alert.run(now=NOW), 0)
        send.assert_not_called()

    @patch("market_listing_alert.time.sleep")
    @patch("market_listing_alert._send_telegram")
    @patch("market_listing_alert._player_valuation")
    @patch("market_listing_alert._fetch_recent_listings")
    @patch("market_listing_alert.fetch_exchange_rates", return_value=(1, 1, 2000))
    @patch("market_listing_alert.build_headers", return_value={})
    @patch("market_listing_alert.read_config", return_value={"TELEGRAM_BOT_TOKEN": "token", "TELEGRAM_CHAT_ID": "chat"})
    @patch("market_listing_alert._opportunity_context", return_value=({"kylian-mbappe": {}}, 4, "learned"))
    @patch("market_listing_alert.parse_key_value_file", return_value={
        "MARKET_ALERT_ENABLED": "true", "MARKET_ALERT_MIN_SAVING_PERCENT": "25",
    })
    def test_price_above_value_is_never_alerted_even_close_to_limited_floor(self, _settings, _context, _config, _headers, _rates, fetch, valuation, send, _sleep):
        fetch.return_value = [offer(price=1400)]
        # x1,4 el suelo Limited, pero 14 € frente a un valor de 10 €: no es ganga.
        valuation.return_value = {
            "fair_value": 10, "limited_value": 10, "limited_floor": 10, "rare_sales_count": 0,
            "rare_peer_floor": None, "parity_reference": 45, "ratio": 4.5,
        }
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(market_listing_alert, "STATE_PATH", Path(temporary) / "state.json"):
                self.assertEqual(market_listing_alert.run(now=NOW), 0)
        send.assert_not_called()

    @patch("market_listing_alert.time.sleep")
    @patch("market_listing_alert._send_telegram")
    @patch("market_listing_alert._player_valuation")
    @patch("market_listing_alert._fetch_recent_listings")
    @patch("market_listing_alert.fetch_exchange_rates", return_value=(1, 1, 2000))
    @patch("market_listing_alert.build_headers", return_value={})
    @patch("market_listing_alert.read_config", return_value={"TELEGRAM_BOT_TOKEN": "token", "TELEGRAM_CHAT_ID": "chat"})
    @patch("market_listing_alert._opportunity_context", return_value=({"kylian-mbappe": {}}, 4.64, "learned"))
    @patch("market_listing_alert.parse_key_value_file", return_value={
        "MARKET_ALERT_ENABLED": "true", "MARKET_ALERT_MIN_SAVING_PERCENT": "25",
        "MARKET_ALERT_MIN_LIMITED_VALUE_EUR": "1", "MARKET_ALERT_MIN_COMPARABLES": "0",
    })
    def test_rare_far_above_limited_floor_is_not_alerted(self, _settings, _context, _config, _headers, _rates, fetch, valuation, send, _sleep):
        fetch.return_value = [offer(price=1000)]
        valuation.return_value = {
            "fair_value": 171.62, "limited_value": 1.6, "limited_floor": 1.6, "rare_sales_count": 0,
            "rare_peer_floor": 500, "parity_reference": 7.42, "ratio": 4.64,
        }
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(market_listing_alert, "STATE_PATH", Path(temporary) / "state.json"):
                self.assertEqual(market_listing_alert.run(now=NOW), 0)
        send.assert_not_called()


class MarketListingFetchLimitsTests(SimpleTestCase):
    def test_fetch_keeps_only_matching_offers_page_by_page(self):
        pages = [
            {"tokens": {"liveSingleSaleOffers": {"nodes": [{"id": "1"}, {"id": "2"}], "pageInfo": {"hasNextPage": True, "endCursor": "c"}}}},
            {"tokens": {"liveSingleSaleOffers": {"nodes": [{"id": "3"}], "pageInfo": {"hasNextPage": False}}}},
        ]
        stats = {}
        with patch("market_listing_alert.graphql_request", side_effect=pages), patch("market_listing_alert.time.sleep"):
            rows = market_listing_alert._fetch_recent_listings(
                {}, datetime.now(ZoneInfo("UTC")), keep=lambda offer: offer["id"] != "2", stats=stats,
            )
        self.assertEqual([row["id"] for row in rows], ["1", "3"])
        self.assertEqual(stats["scanned"], 3)

    def test_old_last_run_does_not_fetch_days_of_listings(self):
        self.assertLessEqual(market_listing_alert.MAX_LOOKBACK, timedelta(hours=6))

    def test_errors_never_store_the_telegram_bot_token(self):
        from sorare_utils import redact_secrets
        text = redact_secrets("502 for url: https://api.telegram.org/bot123456:AAH-secret_x/sendMessage")
        self.assertNotIn("AAH-secret_x", text)
        self.assertIn("bot<oculto>", text)
