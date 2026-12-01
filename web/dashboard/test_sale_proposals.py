from unittest import mock

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from dashboard.management.commands.process_sales_queue import process_next_sale_proposal
import json
import uuid

from dashboard.models import MovementSnapshot, SaleBatchJob, SaleProposalJob
from web_services.sale_proposals import (
    evaluate_card,
    market_floors,
    normalize_owned_card,
    purchase_prices,
    sort_proposals,
    undercut_price,
)


def _offer(rarity, eur, *, asset="other", in_season=True, cards=1):
    card = {"assetId": asset, "rarityTyped": rarity, "inSeasonEligible": in_season}
    return {
        "senderSide": {"anyCards": [card] * cards},
        "receiverSide": {"amounts": {"eurCents": int(eur * 100)}},
    }


def _card(**overrides):
    card = {
        "asset_id": "mine", "player": "Jugador", "player_slug": "jugador", "rarity": "rare",
        "grade": 1, "first_owner": False, "blocked": False, "blocked_reason": "",
    }
    card.update(overrides)
    return card


def _floors(limited=None, rare=None, super_rare=None):
    return {
        "limited": {"floor": limited, "count": 1 if limited else 0},
        "rare": {"floor": rare, "count": 1 if rare else 0},
        "super_rare": {"floor": super_rare, "count": 1 if super_rare else 0},
    }


class SaleProposalRulesTests(SimpleTestCase):
    def test_first_owner_high_level_and_low_multiple_is_not_worth_selling(self):
        result = evaluate_card(_card(grade=5, first_owner=True), _floors(limited=5, rare=15))

        self.assertEqual(result["verdict"], "keep")
        self.assertEqual(result["multiple"], 3.0)
        self.assertLess(result["score"], 0)

    def test_bought_low_level_card_with_high_multiple_is_worth_selling(self):
        result = evaluate_card(_card(grade=1, first_owner=False), _floors(limited=5, rare=35))

        self.assertEqual(result["verdict"], "sell")
        self.assertEqual(result["multiple"], 7.0)
        self.assertEqual(result["proposed_price"], 33.95)
        self.assertLess(result["proposed_price"], 35)

    def test_super_rare_compares_against_rare(self):
        result = evaluate_card(_card(rarity="super_rare"), _floors(limited=1, rare=20, super_rare=130))

        self.assertEqual(result["reference_rarity"], "rare")
        self.assertEqual(result["multiple"], 6.5)

    def test_limited_price_is_always_below_current_floor(self):
        result = evaluate_card(_card(rarity="limited"), _floors(limited=4))

        self.assertIsNone(result["reference_rarity"])
        self.assertLess(result["proposed_price"], 4)

    def test_without_own_floor_uses_multiple_of_lower_rarity(self):
        result = evaluate_card(_card(), _floors(limited=6))

        self.assertEqual(result["proposed_price"], 30.0)

    def test_without_market_data_or_blocked(self):
        self.assertEqual(evaluate_card(_card(), _floors())["verdict"], "no_data")
        blocked = evaluate_card(_card(blocked=True, blocked_reason="En lineup"), _floors(limited=5, rare=40))
        self.assertEqual(blocked["verdict"], "blocked")

    def test_selling_below_purchase_price_penalises(self):
        cheap = evaluate_card(_card(), _floors(limited=5, rare=35), {"eur": 50})
        profit = evaluate_card(_card(), _floors(limited=5, rare=35), {"eur": 20})

        self.assertEqual(profit["score"] - cheap["score"], 2)

    def test_undercut_never_reaches_floor(self):
        self.assertEqual(undercut_price(0.1), 0.09)
        self.assertEqual(undercut_price(0.02), 0.01)

    def test_sort_puts_best_sales_first(self):
        rows = sort_proposals([
            {"verdict": "blocked", "score": 0}, {"verdict": "sell", "score": 2},
            {"verdict": "keep", "score": -3}, {"verdict": "sell", "score": 5},
        ])
        self.assertEqual([(row["verdict"], row["score"]) for row in rows], [
            ("sell", 5), ("sell", 2), ("keep", -3), ("blocked", 0),
        ])


class SaleProposalMarketTests(SimpleTestCase):
    def test_floors_ignore_own_bundles_and_classic_cards(self):
        floors = market_floors([
            _offer("rare", 30), _offer("rare", 10, asset="mine"), _offer("rare", 5, in_season=False),
            _offer("rare", 2, cards=2), _offer("limited", 4), _offer("limited", 6),
        ], {"mine"})

        self.assertEqual(floors["rare"], {"floor": 30.0, "count": 1})
        self.assertEqual(floors["limited"], {"floor": 4.0, "count": 2})
        self.assertEqual(floors["super_rare"], {"floor": None, "count": 0})

    def test_purchase_prices_use_latest_single_card_purchase(self):
        card = {"asset_id": "a1"}
        purchases = purchase_prices([
            {"direction": "purchase", "cash_direction": "purchase", "cards": [card], "received_cards": [card], "gross_eur": 10, "occurred_at": "2026-09-01"},
            {"direction": "purchase", "cash_direction": "purchase", "cards": [card], "received_cards": [card], "gross_eur": 14, "occurred_at": "2026-10-01"},
            {"direction": "sale", "cash_direction": "sale", "cards": [card], "gross_eur": 99, "occurred_at": "2026-11-01"},
            {"direction": "purchase", "cash_direction": "purchase", "cards": [card, {"asset_id": "a2"}], "gross_eur": 50, "occurred_at": "2026-11-02"},
        ])
        self.assertEqual(purchases, {"a1": {"eur": 14.0, "date": "2026-10-01"}})

    def test_normalize_reads_first_owner_and_blocks(self):
        raw = {
            "assetId": "x", "slug": "card-x", "rarityTyped": "rare", "grade": 2,
            "anyPlayer": {"slug": "p", "displayName": "P"}, "tradeableStatus": "YES",
            "cardCollectionCards": [{"scoreBreakdown": {"firstOwner": 10}}],
        }
        self.assertTrue(normalize_owned_card(raw, set())["first_owner"])
        raw["cardCollectionCards"] = [{"scoreBreakdown": {"firstOwner": 0}}]
        card = normalize_owned_card(raw, {"card-x"})
        self.assertFalse(card["first_owner"])
        self.assertEqual(card["blocked_reason"], "En lineup")
        raw["cardCollectionCards"] = []
        self.assertIsNone(normalize_owned_card(raw, set())["first_owner"])


class SaleProposalViewTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="burguis")
        self.client.force_login(self.user)

    def test_sales_page_links_to_proposals(self):
        response = self.client.get(reverse("sales_workbench"))
        self.assertContains(response, reverse("sale_proposals"))
        self.assertContains(response, "Calcular propuestas")

    def test_enqueue_reuses_active_job(self):
        first = self.client.post(reverse("enqueue_sale_proposals"))
        second = self.client.post(reverse("enqueue_sale_proposals"))

        self.assertEqual(first.status_code, 202)
        self.assertEqual(first.json()["id"], second.json()["id"])
        self.assertEqual(SaleProposalJob.objects.count(), 1)

    def test_page_shows_latest_results_and_filters(self):
        sell = evaluate_card(_card(player="Vendible"), _floors(limited=5, rare=35))
        keep = evaluate_card(_card(player="Guardar", asset_id="b", grade=5, first_owner=True), _floors(limited=5, rare=15))
        SaleProposalJob.objects.create(user=self.user, status=SaleProposalJob.Status.SUCCEEDED, cards=[sell, keep])

        response = self.client.get(reverse("sale_proposals"))
        self.assertContains(response, "Vendible")
        self.assertContains(response, 'value="33,95"')
        self.assertContains(response, "proposal-info")
        self.assertContains(response, "Guardar")

        filtered = self.client.get(reverse("sale_proposals"), {"verdict": "sell"})
        self.assertContains(filtered, "Vendible")
        self.assertNotContains(filtered, "Guardar")

    def test_worker_stores_results_and_passes_purchase_history(self):
        MovementSnapshot.objects.create(user=self.user, movements=[{"id": "m"}])
        job = SaleProposalJob.objects.create(user=self.user)
        fake = {"cards": [evaluate_card(_card(), _floors(limited=5, rare=35))], "failed_players": ["X"], "computed_at": ""}
        with mock.patch(
            "dashboard.management.commands.process_sales_queue.collect_sale_proposals", return_value=fake,
        ) as collect:
            process_next_sale_proposal()

        job.refresh_from_db()
        self.assertEqual(job.status, SaleProposalJob.Status.SUCCEEDED)
        self.assertEqual(len(job.cards), 1)
        self.assertEqual(job.failed_players, ["X"])
        self.assertEqual(collect.call_args.kwargs["movements"], [{"id": "m"}])

    def test_worker_records_failure(self):
        job = SaleProposalJob.objects.create(user=self.user)
        with mock.patch(
            "dashboard.management.commands.process_sales_queue.collect_sale_proposals",
            side_effect=RuntimeError("Signature has expired"),
        ):
            process_next_sale_proposal()
        job.refresh_from_db()
        self.assertEqual(job.status, SaleProposalJob.Status.FAILED)
        self.assertIn("Signature has expired", job.error)


class ProposalSaleTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="burguis")
        self.client.force_login(self.user)
        sell = evaluate_card(_card(asset_id="a1", player="Vendible"), _floors(limited=5, rare=35))
        locked = evaluate_card(_card(asset_id="a2", player="Bloqueada", blocked=True, blocked_reason="En lineup"), _floors())
        self.job = SaleProposalJob.objects.create(user=self.user, status=SaleProposalJob.Status.SUCCEEDED, cards=[sell, locked])

    def _post(self, sales, key=None):
        return self.client.post(reverse("enqueue_proposal_sales"), {
            "sales": json.dumps(sales), "confirm": "on", "request_key": str(key or uuid.uuid4()),
        })

    def test_marked_proposals_are_queued_at_the_edited_price(self):
        key = uuid.uuid4()
        response = self._post([{"asset_id": "a1", "euros": "31,50", "duration_days": 5}], key)

        self.assertEqual(response.status_code, 202)
        item = SaleBatchJob.objects.get().items.get()
        self.assertEqual((item.asset_id, str(item.euros), item.duration_days, item.rarity), ("a1", "31.50", 5, "rare"))
        self.job.refresh_from_db()
        card = next(card for card in self.job.cards if card["asset_id"] == "a1")
        self.assertTrue(card["blocked"])
        self.assertEqual(card["blocked_reason"], "Enviada a la venta por 31,50 €")

        again = self._post([{"asset_id": "a1", "euros": "31,50", "duration_days": 5}], key)
        self.assertEqual(again.json()["job_id"], response.json()["job_id"])
        self.assertEqual(SaleBatchJob.objects.count(), 1)

    def test_blocked_or_unknown_cards_are_rejected(self):
        self.assertEqual(self._post([{"asset_id": "a2", "euros": "10"}]).status_code, 409)
        self.assertEqual(self._post([{"asset_id": "zz", "euros": "10"}]).status_code, 409)
        self.assertEqual(self._post([{"asset_id": "a1", "euros": "0"}]).status_code, 400)
        self.assertFalse(SaleBatchJob.objects.exists())

    def test_sent_card_cannot_be_sold_twice(self):
        self._post([{"asset_id": "a1", "euros": "30"}])
        self.assertEqual(self._post([{"asset_id": "a1", "euros": "30"}]).status_code, 409)
