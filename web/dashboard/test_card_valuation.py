from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from dashboard.management.commands.process_sales_queue import process_next_card_valuation
from dashboard.models import CardValuationJob, MovementShareLink, MovementSnapshot, MovementSyncJob, PublicRewardSnapshot, PublicRewardSyncJob
from web_services.card_valuation import (
    card_ledger, ledger_counts, market_floors, recent_public_offer_price, value_card,
)


def card(asset_id, rarity="rare", in_season=True, player=None, slug=None):
    return {
        "asset_id": asset_id, "rarity": rarity, "in_season": in_season, "season_year": 2026,
        "player": player or asset_id.title(), "player_slug": slug or asset_id,
    }


def eur(amounts):
    return (amounts or {}).get("eurCents")


class CardLedgerTests(TestCase):
    def test_ledger_keeps_only_cards_whose_ownership_changed_in_the_period(self):
        bought, sold_before, flipped, crafted = card("bought"), card("old", "limited"), card("flip"), card("craft", "super_rare", False)
        movements = [
            {"occurred_at": "2026-09-01T10:00:00Z", "direction": "purchase", "cash_direction": "purchase", "cards": [bought], "received_cards": [bought]},
            {"occurred_at": "2026-09-02T10:00:00Z", "direction": "sale", "cash_direction": "sale", "cards": [sold_before], "sent_cards": [sold_before]},
            {"occurred_at": "2026-09-03T10:00:00Z", "direction": "purchase", "cash_direction": "purchase", "cards": [flipped], "received_cards": [flipped]},
            {"occurred_at": "2026-09-04T10:00:00Z", "direction": "sale", "cash_direction": "sale", "cards": [flipped], "sent_cards": [flipped]},
            {"occurred_at": "2026-09-05T10:00:00Z", "direction": "craft", "cash_direction": "other", "cards": [crafted], "received_cards": [crafted]},
        ]

        ledger = card_ledger(movements)

        self.assertEqual([item["asset_id"] for item in ledger["gained"]], ["bought", "craft"])
        self.assertEqual([item["asset_id"] for item in ledger["lost"]], ["old"])
        self.assertEqual(ledger_counts(ledger["gained"]), [
            {"rarity": "rare", "label": "rojas", "count": 1, "in_season": 1, "classic": 0},
            {"rarity": "super_rare", "label": "azules", "count": 1, "in_season": 0, "classic": 1},
        ])

    def test_value_is_the_lowest_of_floor_lower_rarity_multiple_and_public_offers(self):
        offers = [
            {"senderSide": {"anyCards": [{"assetId": "a", "rarityTyped": "limited", "inSeasonEligible": True}]}, "receiverSide": {"amounts": {"eurCents": 100}}},
            {"senderSide": {"anyCards": [{"assetId": "b", "rarityTyped": "rare", "inSeasonEligible": True}]}, "receiverSide": {"amounts": {"eurCents": 730}}},
            {"senderSide": {"anyCards": [{"assetId": "mine", "rarityTyped": "rare", "inSeasonEligible": True}]}, "receiverSide": {"amounts": {"eurCents": 200}}},
        ]
        floors = market_floors(offers, {"mine"}, eur)
        prices = [
            {"date": "2026-12-01", "amounts": {"eurCents": 900}, "deal": {"__typename": "TokenOffer", "type": "SINGLE_BUY_OFFER"}},
            {"date": "2026-12-03", "amounts": {"eurCents": 520}, "deal": {"__typename": "TokenOffer", "type": "SINGLE_BUY_OFFER"}},
            {"date": "2026-12-04", "amounts": {"eurCents": 100}, "deal": {"__typename": "TokenAuction"}},
            {"date": "2026-12-02", "amounts": {"eurCents": 600}, "deal": {"__typename": "TokenOffer", "type": "SINGLE_BUY_OFFER"}},
            {"date": "2026-11-01", "amounts": {"eurCents": 50}, "deal": {"__typename": "TokenOffer", "type": "SINGLE_BUY_OFFER"}},
        ]
        recent, values = recent_public_offer_price(prices, eur, now=datetime(2026, 12, 10, tzinfo=timezone.utc))

        result = value_card(card("mine"), floors, recent, values)

        # Suelo 7,30 · 4,5 × 1,00 = 4,50 · más baja de 5,20/6,00/9,00 = 5,20 (la de 0,50 es de hace más de un mes) → 4,50.
        self.assertEqual(values, [5.2, 6.0, 9.0])
        self.assertEqual(result["references"], {"floor": 7.3, "lower_multiple": 4.5, "public_offers": 5.2})
        self.assertEqual((result["value"], result["basis"]), (4.5, "lower_multiple"))
        self.assertEqual(value_card(card("x", "limited"), floors, None)["value"], 1.0)
        self.assertIsNone(value_card(card("y", "limited", False), floors, None)["value"])

    def test_classic_pools_every_classic_season_and_counts_instant_buys(self):
        # Camavinga Rare Classic: la temporada 2021 no tiene ventas recientes,
        # pero las Classic de otras temporadas sí (como muestra Sorare).
        offers = [
            {"senderSide": {"anyCards": [{"assetId": "l", "rarityTyped": "limited", "inSeasonEligible": False, "seasonYear": 2021}]}, "receiverSide": {"amounts": {"eurCents": 1560}}},
            {"senderSide": {"anyCards": [{"assetId": "r", "rarityTyped": "rare", "inSeasonEligible": False, "seasonYear": 2023}]}, "receiverSide": {"amounts": {"eurCents": 7000}}},
        ]
        floors = market_floors(offers, set(), eur)
        prices = [
            {"date": "2026-12-14T10:00:00Z", "amounts": {"eurCents": 747}, "deal": {"__typename": "TokenOffer", "type": "SINGLE_BUY_OFFER"}},
            {"date": "2026-12-12T10:00:00Z", "amounts": {"eurCents": 100}, "deal": {"__typename": "TokenOffer", "type": "DIRECT_OFFER"}},
            {"date": "2026-12-11T10:00:00Z", "amounts": {"eurCents": 603}, "deal": {"__typename": "TokenOffer", "type": "SINGLE_SALE_OFFER"}},
            {"date": "2026-12-11T09:00:00Z", "amounts": {"eurCents": 606}, "deal": {"__typename": "TokenOffer", "type": "SINGLE_SALE_OFFER"}},
        ]
        recent, values = recent_public_offer_price(prices, eur, now=datetime(2026, 12, 21, tzinfo=timezone.utc))
        classic = dict(card("cama", "rare", False), season_year=2021)

        result = value_card(classic, floors, recent, values)

        self.assertEqual(values, [7.47, 6.03, 6.06])
        self.assertEqual(result["references"], {"floor": 70.0, "lower_multiple": 70.2, "public_offers": 6.03})
        self.assertEqual((result["value"], result["basis"]), (6.03, "public_offers"))


class CardValuationViewTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="burguis", password="test")
        self.client.force_login(self.user)
        self.bought = card("bought", player="Pedri")
        self.old = card("old", "limited", player="Nico")
        MovementSnapshot.objects.create(
            user=self.user, source_version=23, refreshed_at=datetime.now(tz=ZoneInfo("Europe/Madrid")),
            movements=[
                {"id": "buy", "occurred_at": "2026-09-01T10:00:00Z", "direction": "purchase", "cash_direction": "purchase", "category": "other",
                 "cards": [self.bought], "received_cards": [self.bought], "gross_eur": 8.0, "net_eur": 8.0, "credits_eur": 2.0, "list_price_eur": 10.0},
                {"id": "sell", "occurred_at": "2026-09-02T10:00:00Z", "direction": "sale", "cash_direction": "sale", "category": "other",
                 "cards": [self.old], "sent_cards": [self.old], "gross_eur": 3.0, "net_eur": 3.0},
            ],
        )

    def test_purchases_show_full_price_and_credits_while_balance_uses_cash(self):
        response = self.client.get(reverse("movements"), {"category": "all"})
        totals = response.context["totals"]
        self.assertEqual(totals["purchases"], Decimal("10.0"))
        self.assertEqual(totals["purchase_credits"], Decimal("2.0"))
        self.assertEqual(totals["balance"], Decimal("-5.0"))
        self.assertContains(response, "*2,00 € con créditos")

    def test_summary_adds_value_of_cards_gained_and_subtracts_cards_lost(self):
        CardValuationJob.objects.create(
            user=self.user, status=CardValuationJob.Status.SUCCEEDED, finished_at=datetime.now(tz=ZoneInfo("Europe/Madrid")),
            values={"bought": {"value": 12.5, "references": {}}, "old": {"value": 1.5, "references": {}}},
        )
        response = self.client.get(reverse("movements"), {"category": "all"})
        summary = response.context["card_summary"]
        self.assertEqual(summary["gained_value"]["total"], 12.5)
        self.assertEqual(summary["lost_value"]["total"], 1.5)
        self.assertEqual(summary["result"], Decimal("6.0"))
        self.assertEqual(summary["result_if_sold"], Decimal("5.375"))
        self.assertEqual(
            [(step["label"], step["amount"]) for step in summary["waterfall"]],
            [("Compras pagadas", Decimal("-8.0")), ("Ventas e intercambios", Decimal("3.0")), ("Premios en dinero", Decimal("0")),
             ("Cartas que tienes ahora", Decimal("12.5")), ("Cartas que ya no tienes", Decimal("-1.5")), ("Resultado", Decimal("6.0"))],
        )
        self.assertContains(response, "Resultado del periodo")
        self.assertContains(response, "+1 rojas")
        self.assertContains(response, "−1 amarillas")

    def test_summary_without_valuation_offers_the_button(self):
        response = self.client.get(reverse("movements"), {"category": "all"})
        self.assertIsNone(response.context["card_summary"]["result"])
        self.assertContains(response, "Calcular valor")

    @patch("dashboard.management.commands.process_sales_queue.collect_card_values")
    def test_button_queues_a_background_valuation_of_history_cards(self, collect):
        collect.return_value = {"values": {"bought": {"value": 3.0}}, "failed_players": [], "computed_at": "x"}
        response = self.client.post(reverse("enqueue_card_valuation"))
        self.assertEqual(response.status_code, 202)
        again = self.client.post(reverse("enqueue_card_valuation"))
        self.assertEqual(again.json()["id"], response.json()["id"])

        job = process_next_card_valuation()

        self.assertEqual(job.status, CardValuationJob.Status.SUCCEEDED)
        self.assertEqual({item["asset_id"] for item in collect.call_args.args[0]}, {"bought", "old"})
        self.assertEqual(job.values, {"bought": {"value": 3.0}})
        status = self.client.get(reverse("card_valuation_status"), {"id": job.id}).json()["job"]
        self.assertEqual(status["status"], "succeeded")

    @patch("dashboard.management.commands.process_sales_queue.collect_card_values")
    def test_public_manager_view_has_its_own_ledger_and_valuation(self, collect):
        rival = card("rival", player="Isco")
        PublicRewardSnapshot.objects.create(
            manager_slug="blasco93", manager_nickname="blasco93", source_version=23,
            refreshed_at=datetime.now(tz=ZoneInfo("Europe/Madrid")),
            movements=[{"id": "rbuy", "occurred_at": "2026-09-03T10:00:00Z", "direction": "purchase", "cash_direction": "purchase",
                        "category": "other", "cards": [rival], "gross_eur": 4.0, "net_eur": 4.0}],
        )
        collect.return_value = {"values": {"rival": {"value": 6.0, "references": {}}}, "failed_players": [], "computed_at": "x"}

        response = self.client.post(reverse("enqueue_card_valuation"), {"manager": "blasco93"})
        job = process_next_card_valuation()

        self.assertEqual(job.id, response.json()["id"])
        self.assertEqual(job.manager_slug, "blasco93")
        self.assertEqual({item["asset_id"] for item in collect.call_args.args[0]}, {"rival"})
        page = self.client.get(reverse("movements"), {"category": "all", "manager": "blasco93"})
        summary = page.context["card_summary"]
        self.assertEqual([item["key"] for item in summary["gained"]], ["rival"])
        self.assertEqual(summary["gained_value"]["total"], 6.0)
        self.assertContains(page, "En otro manager el balance es aproximado")
        own = self.client.get(reverse("movements"), {"category": "all"})
        self.assertIsNone(own.context["card_summary"]["result"])


class MovementShareLinkTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="burguis", password="test")
        MovementSnapshot.objects.create(
            user=self.user, source_version=23, refreshed_at=datetime.now(tz=ZoneInfo("Europe/Madrid")),
            movements=[{"id": "buy", "occurred_at": "2026-09-01T10:00:00Z", "direction": "purchase", "cash_direction": "purchase",
                        "category": "other", "cards": [card("bought", player="Pedri")], "gross_eur": 8.0, "net_eur": 8.0}],
        )

    def test_owner_creates_and_revokes_a_read_only_link(self):
        self.client.force_login(self.user)
        self.client.post(reverse("create_movement_share"))
        link = MovementShareLink.objects.get(user=self.user)
        page = self.client.get(reverse("movements"))
        self.assertContains(page, f"/compartido/{link.token}/")

        self.client.logout()
        shared = self.client.get(reverse("shared_movements", args=[link.token]), {"category": "all"})
        self.assertEqual(shared.status_code, 200)
        self.assertContains(shared, "Vista compartida de solo lectura")
        self.assertContains(shared, "Pedri")
        self.assertNotContains(shared, 'id="syncMovements"')
        self.assertNotContains(shared, 'id="valueCards"')
        self.assertNotContains(shared, reverse("telegram_alerts"))
        self.assertNotContains(shared, "Compartir en solo lectura")
        self.assertEqual(shared["X-Robots-Tag"], "noindex, nofollow")
        self.assertEqual(self.client.post(reverse("shared_movements", args=[link.token])).status_code, 405)
        self.assertEqual(self.client.get(reverse("movements")).status_code, 302)
        self.assertEqual(self.client.post(reverse("enqueue_movements_sync")).status_code, 302)

        self.client.force_login(self.user)
        self.client.post(reverse("revoke_movement_share"))
        self.client.logout()
        self.assertEqual(self.client.get(reverse("shared_movements", args=[link.token])).status_code, 404)

    def test_shared_view_never_queues_a_sync(self):
        MovementSnapshot.objects.all().delete()
        link = MovementShareLink.objects.create(user=self.user, token="abc")
        response = self.client.get(reverse("shared_movements", args=["abc"]), {"manager": "blasco93"})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(MovementSyncJob.objects.exists())
        self.assertFalse(PublicRewardSyncJob.objects.exists())
        self.assertEqual(self.client.get(reverse("shared_movements", args=["nope"])).status_code, 404)
        self.assertTrue(link.pk)
