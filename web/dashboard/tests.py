import json
import tempfile
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.test import RequestFactory, TestCase
from django.urls import reverse

import listar_subastas
import sorare_utils
from dashboard.forms import BatchBidForm, BatchDelistForm, BatchSaleForm, InlineBidForm
from dashboard.management.commands.process_bid_queue import process_next_job
from dashboard.management.commands.process_sales_queue import (
    process_next_auction_refresh, process_next_movement_sync, process_next_public_reward_sync,
    process_next_opportunity_refresh, process_next_refresh, process_next_sale, process_next_delist,
)
from dashboard.models import (
    AuctionFilterPreset, AuctionRefreshJob, BidBatchItem, BidBatchJob, DelistBatchItem, DelistBatchJob, FavoritePlayer,
    MovementSnapshot, MovementSyncJob, PublicRewardSnapshot, PublicRewardSyncJob,
    OpportunityRefreshJob, OpportunitySnapshot, SaleBatchItem, SaleBatchJob,
    SalesInventory, SalesRefreshJob,
)
from dashboard.views import PATHS, auction_price_history, auctions_list
from sorare_utils import get_latest_prices
from web_services.process_runner import BidRequest, ScriptResult, bid_error_message, run_bid_scheduler, run_card_delist, run_card_sale
from web_services.sales_inventory import collection_display_name
from web_services.movement_history import (
    _account_currency, _crafting_movements_from_chests, _movement_from_group,
    _public_crafting_movement,
    _is_completed_public_trade, _operation_from_trade, build_crafting_history, build_trade_cycles,
    collect_movement_history, collect_public_reward_history, enrich_pending_card_floors,
)
from web_services.opportunity_market import (
    _comparable_kind, _floor_query, _history_query, build_opportunity_rows, robust_sales_reference,
)


class LaLigaAuctionTests(TestCase):
    @patch("sorare_utils.time.sleep")
    @patch("sorare_utils.requests.post")
    def test_graphql_request_respects_rate_limit_retry_after(self, post, sleep):
        limited = Mock(status_code=429, headers={"Retry-After": "2"})
        success = Mock(status_code=200)
        success.json.return_value = {"data": {"ok": True}}
        post.side_effect = [limited, success]

        result = sorare_utils.graphql_request("query { ok }", headers={})

        self.assertEqual(result, {"ok": True})
        sleep.assert_called_once_with(2.0)
        success.raise_for_status.assert_called_once()

    @patch.object(listar_subastas, "fetch_bid_positions", return_value={})
    @patch.object(listar_subastas, "fetch_la_liga_teams", return_value={"real-madrid-madrid": "Real Madrid"})
    @patch.object(listar_subastas, "build_headers", return_value={})
    def test_cache_refresh_always_rebuilds_full_public_feed(self, _headers, _teams, _positions):
        card = self._card("new-market-card", "rare", 2026, "real-madrid-madrid")
        auction = self._auction(card)
        auction["endDate"] = "2099-08-20T12:00:00Z"
        response = {
            "currentUser": {"nickname": "burguis"},
            "tokens": {"liveAuctions": {
                "totalCount": 1, "nodes": [auction],
                "pageInfo": {"hasNextPage": False, "endCursor": None},
            }},
        }
        old_cache = {"updated_at": "2026-08-13T00:00:00+00:00", "auctions": [{"auction_id": "EnglishAuction:old", "asset_id": "old"}]}
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(listar_subastas, "CACHE_PATH", Path(directory) / "market.json"), \
             patch.object(listar_subastas, "load_auction_cache", return_value=old_cache), \
             patch.object(listar_subastas, "graphql_request", return_value=response) as request:
            payload = listar_subastas.refresh_auction_cache()

        self.assertEqual([row["asset_id"] for row in payload["auctions"]], ["new-market-card"])
        self.assertIsNone(request.call_args.args[1]["updatedAfter"])

    @patch.object(listar_subastas, "fetch_bid_positions", return_value={"EnglishAuction:known": 2})
    @patch.object(listar_subastas, "build_headers", return_value={})
    def test_quick_refresh_only_updates_known_auctions(self, _headers, _positions):
        old_cache = {
            "updated_at": "2026-08-13T00:00:00+00:00",
            "full_refreshed_at": "2026-08-13T00:00:00+00:00",
            "my_nickname": "burguis",
            "new_cards_count": 3,
            "auctions": [{
                "auction_id": "EnglishAuction:known", "asset_id": "known",
                "player": "Jugador", "end_date": "2099-08-20T12:00:00Z",
                "bid_eur": 10, "has_bid": False, "is_winning": False, "is_outbid": False,
            }],
        }
        response = {
            "currentUser": {"nickname": "burguis"},
            "tokens": {"a0": {
                "id": "EnglishAuction:known", "open": True, "endDate": "2099-08-20T12:00:00Z",
                "bestBid": {"amounts": {"eurCents": 1350}, "userBidder": {"nickname": "otro"}},
                "myLastBid": {"amounts": {"eurCents": 1200}, "maximumAmounts": {"eurCents": 1300}},
            }},
        }
        progress = []
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(listar_subastas, "CACHE_PATH", Path(directory) / "market.json"), \
             patch.object(listar_subastas, "graphql_request", return_value=response):
            listar_subastas.CACHE_PATH.write_text(json.dumps(old_cache), encoding="utf-8")
            payload = listar_subastas.refresh_cached_auction_prices(
                progress=lambda processed, total, label: progress.append((processed, total, label)),
            )

        row = payload["auctions"][0]
        self.assertEqual(row["bid_eur"], 13.5)
        self.assertEqual(row["my_bid_eur"], 13.0)
        self.assertTrue(row["is_outbid"])
        self.assertEqual(row["bid_position"], 2)
        self.assertEqual(payload["full_refreshed_at"], "2026-08-13T00:00:00+00:00")
        self.assertEqual(payload["last_refresh_mode"], "quick")
        self.assertEqual(progress[-1][:2], (1, 1))

    def test_fetch_la_liga_teams_uses_season_contestants(self):
        response = {
            "football": {
                "competition": {
                    "displayName": "LALIGA EA Sports",
                    "contestants": [
                        {"anyTeam": {"name": "Real Madrid", "slug": "real-madrid-madrid"}},
                        {"anyTeam": {"name": "FC Barcelona", "slug": "barcelona-barcelona"}},
                    ],
                }
            }
        }
        with patch.object(listar_subastas, "graphql_request", return_value=response) as request:
            teams = listar_subastas.fetch_la_liga_teams({}, season_year=2026)

        self.assertEqual(set(teams), {"real-madrid-madrid", "barcelona-barcelona"})
        self.assertEqual(request.call_args.args[1]["seasonYear"], 2026)

    def test_live_auctions_filters_rarity_season_and_laliga_team(self):
        cards = [
            self._card("wanted", "rare", 2026, "real-madrid-madrid"),
            self._card("old-season", "rare", 2025, "real-madrid-madrid"),
            self._card("wrong-rarity", "limited", 2026, "real-madrid-madrid"),
            self._card("wrong-league", "rare", 2026, "arsenal-london"),
        ]
        response = {"currentUser": {"nickname": "burguis", "buyingTokenAuctions": [self._auction(card) for card in cards]}}
        response["currentUser"]["buyingTokenAuctions"][0]["bestBid"] = {
            "amounts": {"eurCents": 1250},
            "userBidder": {"nickname": "BURGuis"},
        }
        with patch.object(listar_subastas, "graphql_request", return_value=response):
            auctions, pages, total = listar_subastas.fetch_all_live_auctions(
                {}, rarity="rare", team_slugs={"real-madrid-madrid"}, season_year=2026
            )

        self.assertEqual([auction["asset_id"] for auction in auctions], ["wanted"])
        self.assertTrue(auctions[0]["is_winning"])
        self.assertEqual((pages, total), (1, 4))

    def test_bid_position_keeps_real_winner_first(self):
        response = {
            "tokens": {
                "a0": {
                    "bestBid": {"userBidder": {"nickname": "winner"}},
                    "bids": {
                        "nodes": [
                            {"maximumAmounts": {"eurCents": 5000}, "amounts": {"eurCents": 5000}, "userBidder": {"nickname": "other"}},
                            {"maximumAmounts": {"eurCents": 3000}, "amounts": {"eurCents": 2990}, "userBidder": {"nickname": "burguis"}},
                            {"maximumAmounts": {"eurCents": 4000}, "amounts": {"eurCents": 4000}, "userBidder": {"nickname": "winner"}},
                        ]
                    },
                }
            }
        }
        with patch.object(listar_subastas, "graphql_request", return_value=response):
            positions = listar_subastas.fetch_bid_positions(
                {}, [{"auction_id": "EnglishAuction:test"}], "BURGuis"
            )
        self.assertEqual(positions["EnglishAuction:test"], 3)

    def test_market_rows_include_auctions_without_my_bid(self):
        card = self._card("market-card", "rare", 2026, "real-madrid-madrid")
        auction = self._auction(card)
        rows = listar_subastas._rows_from_live_auctions(
            [auction], {"real-madrid-madrid"}, "burguis", season_year=2026
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["player_picture_url"], "https://images.example/player.png")
        self.assertEqual(rows[0]["team_picture_url"], "https://images.example/team.png")
        self.assertFalse(rows[0]["has_bid"])
        self.assertFalse(rows[0]["is_winning"])
        self.assertFalse(rows[0]["is_outbid"])

    def test_alert_rows_can_include_super_rare_without_changing_default_market(self):
        card = self._card("blue-card", "super_rare", 2026, "real-madrid-madrid")
        auction = self._auction(card)

        default_rows = listar_subastas._rows_from_live_auctions(
            [auction], {"real-madrid-madrid"}, "burguis", season_year=2026,
        )
        alert_rows = listar_subastas._rows_from_live_auctions(
            [auction], {"real-madrid-madrid"}, "burguis", season_year=2026,
            rarities=("rare", "super_rare"),
        )

        self.assertEqual(default_rows, [])
        self.assertEqual(alert_rows[0]["rarity"], "super_rare")

    def test_winning_market_row_keeps_my_maximum_bid(self):
        card = self._card("winning-card", "rare", 2026, "real-madrid-madrid")
        auction = self._auction(card)
        auction["bestBid"] = {
            "amounts": {"eurCents": 1250},
            "userBidder": {"nickname": "BURGuis"},
        }
        auction["myLastBid"] = {
            "amounts": {"eurCents": 1250},
            "maximumAmounts": {"eurCents": 2500},
        }
        rows = listar_subastas._rows_from_live_auctions(
            [auction], {"real-madrid-madrid"}, "burguis", season_year=2026
        )
        self.assertTrue(rows[0]["is_winning"])
        self.assertEqual(rows[0]["my_bid_eur"], 25.0)

    @staticmethod
    def _card(asset_id, rarity, season, team_slug):
        card = {
            "assetId": asset_id,
            "rarityTyped": rarity,
            "seasonYear": season,
            "serialNumber": 1,
            "anyPlayer": {"displayName": "Jugador", "slug": "jugador", "squaredPictureUrl": "https://images.example/player.png"},
            "anyTeam": {"name": "Equipo", "slug": team_slug, "pictureUrl": "https://images.example/team.png"},
            "anyPositions": ["Defender"],
        }
        return card

    @staticmethod
    def _auction(card):
        return {
            "id": f"EnglishAuction:{card['assetId']}",
            "currentPrice": "0",
            "endDate": "2026-08-12T12:00:00Z",
            "open": True,
            "bestBid": None,
            "anyCards": [card],
        }


class AuctionActionsTests(TestCase):
    @patch("listar_subastas.fetch_la_liga_rare_auctions", return_value=[])
    def test_auction_page_uses_compact_controls(self, _fetch):
        user = get_user_model().objects.create_user(username="compact-auctions")
        self.client.force_login(user)
        response = self.client.get(reverse("auctions_list"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Guardar filtro")
        self.assertNotContains(response, "Buscar jugador")
        self.assertNotContains(response, "Por página")
        self.assertNotContains(response, "Últimas 5")
        self.assertNotContains(response, "Páginas de subastas")

    @patch("dashboard.views.render")
    @patch("listar_subastas.load_auction_cache")
    @patch("listar_subastas.fetch_la_liga_rare_auctions", return_value=[])
    def test_market_sync_metadata_is_shown_in_madrid_time(self, _fetch, load_cache, render):
        load_cache.return_value = {
            "updated_at": "2026-08-12T08:30:00+00:00",
            "last_new_cards_at": "2026-08-12T08:20:00+00:00",
            "new_cards_count": 4,
        }
        render.side_effect = lambda request, template, context: context

        context = auctions_list(RequestFactory().get("/ofertas/"))

        self.assertTrue(context["market_updated_at"].endswith("10:30"))
        self.assertTrue(context["last_new_cards_at"].endswith("10:20"))
        self.assertEqual(context["last_new_cards_count"], 4)

    def test_bid_error_message_keeps_sorare_detail_and_redacts_secrets(self):
        result = ScriptResult(
            "mock", 2, "[10:00:00] Error al pujar (exit code: 2)",
            "❌ Errores preparando la puja:\nLa puja mínima es 12,50 €\nBearer secret-token",
        )
        detail = bid_error_message(result)
        self.assertIn("La puja mínima es 12,50 €", detail)
        self.assertNotIn("secret-token", detail)
        self.assertIn("[oculto]", detail)

    @patch("dashboard.views.run_bid_scheduler")
    @patch("listar_subastas.load_auction_cache")
    def test_batch_bid_is_queued_without_running_in_web_request(self, load_cache, run_bid):
        user = get_user_model().objects.create_user(username="bid-error-user")
        self.client.force_login(user)
        load_cache.return_value = {"auctions": [{"auction_id": "EnglishAuction:test", "player": "Oyarzabal"}]}
        bids = json.dumps([{"auction_id": "EnglishAuction:test", "euros": "12.50", "use_credit": True, "currency": "ETH"}])

        response = self.client.post(reverse("enqueue_batch_bids"), {
            "bids": bids, "confirm": "on", "request_key": "39ed4b7a-28cd-44d4-8e45-a009ac9db384",
        })

        self.assertEqual(response.status_code, 202)
        run_bid.assert_not_called()
        job = BidBatchJob.objects.get(id=response.json()["job_id"])
        self.assertEqual(job.status, BidBatchJob.Status.QUEUED)
        self.assertEqual(job.items.get().player_name, "Oyarzabal")
        self.assertEqual(job.items.get().currency, "ETH")

    @patch("dashboard.management.commands.process_bid_queue.run_bid_scheduler")
    def test_worker_preserves_detailed_bid_failure(self, run_bid):
        user = get_user_model().objects.create_user(username="worker-user")
        job = BidBatchJob.objects.create(user=user, total_count=1)
        BidBatchItem.objects.create(
            job=job, position=1, auction_id="EnglishAuction:test",
            player_name="Oyarzabal", euros="12.50", currency="ETH",
        )
        run_bid.return_value = ScriptResult("mock", 2, "", "❌ La puja mínima es 15,00 €")

        process_next_job()

        job.refresh_from_db()
        item = job.items.get()
        self.assertEqual(job.status, BidBatchJob.Status.FAILED)
        self.assertEqual(item.error, "La puja mínima es 15,00 €")
        self.assertEqual(run_bid.call_args.args[1].currency, "ETH")

    @patch("dashboard.management.commands.process_bid_queue.time.sleep")
    @patch("dashboard.management.commands.process_bid_queue.listar_subastas.refresh_cached_auction_ids")
    @patch("dashboard.management.commands.process_bid_queue.run_bid_scheduler")
    def test_worker_refreshes_successful_bid_status(self, run_bid, refresh_auctions, sleep):
        user = get_user_model().objects.create_user(username="worker-refresh-user")
        job = BidBatchJob.objects.create(user=user, total_count=2)
        BidBatchItem.objects.create(
            job=job, position=1, auction_id="EnglishAuction:first",
            player_name="Jugador ganador", euros="12.50",
        )
        BidBatchItem.objects.create(
            job=job, position=2, auction_id="EnglishAuction:second",
            player_name="Jugador superado", euros="18.00",
        )
        run_bid.return_value = ScriptResult("mock", 0, "Puja enviada", "")
        refresh_auctions.return_value = {
            "EnglishAuction:first": {
                "has_bid": True, "is_winning": True, "is_outbid": False,
                "bid_position": 1, "bid_eur": 12.5, "my_bid_eur": 15.0,
            },
            "EnglishAuction:second": {
                "has_bid": True, "is_winning": False, "is_outbid": True,
                "bid_position": 2, "bid_eur": 19.0, "my_bid_eur": 18.0,
            },
        }

        process_next_job()

        job.refresh_from_db()
        first, second = list(job.items.all())
        self.assertEqual(job.status, BidBatchJob.Status.SUCCEEDED)
        self.assertTrue(first.market_status["is_winning"])
        self.assertEqual(second.market_status["bid_position"], 2)
        refresh_auctions.assert_called_once_with([
            "EnglishAuction:first", "EnglishAuction:second",
        ])
        sleep.assert_called_once_with(1)

    @patch("dashboard.management.commands.process_bid_queue.time.sleep")
    @patch("dashboard.management.commands.process_bid_queue.listar_subastas.refresh_cached_auction_ids")
    @patch("dashboard.management.commands.process_bid_queue.run_bid_scheduler")
    def test_refresh_failure_does_not_leave_successful_bid_running(self, run_bid, refresh_auctions, _sleep):
        user = get_user_model().objects.create_user(username="worker-refresh-timeout")
        job = BidBatchJob.objects.create(user=user, total_count=1)
        BidBatchItem.objects.create(
            job=job, position=1, auction_id="EnglishAuction:busy-cache",
            player_name="Jugador", euros="12.50",
        )
        run_bid.return_value = ScriptResult("mock", 0, "Puja enviada", "")
        refresh_auctions.side_effect = TimeoutError("El mercado se está actualizando")

        process_next_job()

        job.refresh_from_db()
        item = job.items.get()
        self.assertEqual(job.status, BidBatchJob.Status.SUCCEEDED)
        self.assertEqual(item.status, BidBatchItem.Status.SUCCEEDED)
        self.assertIn("mercado se está actualizando", item.market_status["refresh_error"])

    def test_bid_status_includes_refreshed_market_state(self):
        user = get_user_model().objects.create_user(username="job-status-user")
        job = BidBatchJob.objects.create(
            user=user, total_count=1, success_count=1, status=BidBatchJob.Status.SUCCEEDED,
        )
        BidBatchItem.objects.create(
            job=job, position=1, auction_id="EnglishAuction:status",
            player_name="Oyarzabal", euros="12.50", status=BidBatchItem.Status.SUCCEEDED,
            market_status={"is_winning": False, "is_outbid": True, "bid_position": 3},
        )
        self.client.force_login(user)

        response = self.client.get(reverse("bid_jobs_status"), {"ids": str(job.id)})

        item = response.json()["jobs"][0]["items"][0]
        self.assertEqual(item["auction_id"], "EnglishAuction:status")
        self.assertEqual(item["market"]["bid_position"], 3)

    def test_bid_status_does_not_expose_another_users_jobs(self):
        owner = get_user_model().objects.create_user(username="job-owner")
        viewer = get_user_model().objects.create_user(username="job-viewer")
        job = BidBatchJob.objects.create(user=owner, total_count=1)
        self.client.force_login(viewer)
        response = self.client.get(reverse("bid_jobs_status"), {"ids": str(job.id)})
        self.assertEqual(response.json()["jobs"], [])

    def test_favorite_toggle_is_persisted_per_user(self):
        user = get_user_model().objects.create_user(username="favorites-user", password="test-password")
        self.client.force_login(user)
        url = reverse("toggle_favorite_player")

        added = self.client.post(url, {"player_slug": "jugador-prueba", "player_name": "Jugador Prueba"})
        self.assertEqual(added.status_code, 200)
        self.assertTrue(added.json()["favorite"])
        self.assertTrue(FavoritePlayer.objects.filter(user=user, player_slug="jugador-prueba").exists())

        removed = self.client.post(url, {"player_slug": "jugador-prueba", "player_name": "Jugador Prueba"})
        self.assertFalse(removed.json()["favorite"])
        self.assertFalse(FavoritePlayer.objects.filter(user=user, player_slug="jugador-prueba").exists())

    def test_saved_filter_is_private_and_keeps_multiple_teams(self):
        user = get_user_model().objects.create_user(username="preset-user")
        self.client.force_login(user)
        query = "teams=Real+Madrid&teams=FC+Barcelona&positions=Defender&positions=Forward&favorites=1&per_page=50&page=8"
        response = self.client.post(reverse("save_auction_filter"), {"name": "Grandes", "query": query})
        preset = AuctionFilterPreset.objects.get(user=user, name="Grandes")
        self.assertEqual(response.status_code, 302)
        self.assertIn("teams=Real+Madrid", preset.query_string)
        self.assertIn("teams=FC+Barcelona", preset.query_string)
        self.assertIn("positions=Defender", preset.query_string)
        self.assertIn("positions=Forward", preset.query_string)
        self.assertNotIn("page=8", preset.query_string)

    def test_batch_bid_requires_final_confirmation_and_validates_every_bid(self):
        bids = json.dumps([
            {"auction_id": "EnglishAuction:first", "euros": "12.50", "use_credit": True, "currency": "EUR"},
            {"auction_id": "EnglishAuction:second", "euros": "8.25", "use_credit": False, "currency": "ETH"},
        ])
        unconfirmed = BatchBidForm({"bids": bids})
        self.assertFalse(unconfirmed.is_valid())
        self.assertIn("confirm", unconfirmed.errors)

        confirmed = BatchBidForm({"bids": bids, "confirm": "on"})
        self.assertTrue(confirmed.is_valid())
        self.assertEqual(len(confirmed.cleaned_data["bids"]), 2)
        self.assertTrue(confirmed.cleaned_data["bids"][0]["use_credit"])
        self.assertFalse(confirmed.cleaned_data["bids"][1]["use_credit"])
        self.assertEqual(confirmed.cleaned_data["bids"][1]["currency"], "ETH")

    @patch("listar_subastas.load_auction_cache", return_value={"auctions": []})
    def test_market_refresh_is_queued_and_exposes_progress(self, _cache):
        user = get_user_model().objects.create_user(username="market-refresh-user")
        self.client.force_login(user)
        response = self.client.post(reverse("enqueue_auction_refresh"), {"mode": "quick"})

        self.assertEqual(response.status_code, 202)
        job = AuctionRefreshJob.objects.get(pk=response.json()["job_id"])
        self.assertEqual(job.mode, AuctionRefreshJob.Mode.QUICK)
        job.status = AuctionRefreshJob.Status.RUNNING
        job.processed_count = 25
        job.total_count = 100
        job.progress_label = "Pujas revisadas: 25/100"
        job.save()

        status = self.client.get(reverse("auction_refresh_status"), {"id": job.id}).json()["job"]
        self.assertEqual(status["percent"], 25)
        self.assertEqual(status["progress_label"], "Pujas revisadas: 25/100")

    @patch("listar_subastas.refresh_cached_auction_prices")
    def test_market_worker_processes_quick_refresh(self, refresh_prices):
        user = get_user_model().objects.create_user(username="market-worker-user")
        job = AuctionRefreshJob.objects.create(user=user, mode=AuctionRefreshJob.Mode.QUICK)

        def complete(progress):
            progress(4, 4, "Pujas revisadas: 4/4")
            return {"auctions": [{}, {}, {}], "new_cards_count": 0}

        refresh_prices.side_effect = complete
        process_next_auction_refresh()

        job.refresh_from_db()
        self.assertEqual(job.status, AuctionRefreshJob.Status.SUCCEEDED)
        self.assertEqual(job.processed_count, 4)
        self.assertEqual(job.total_count, 4)
        self.assertEqual(job.auction_count, 3)

    @patch("dashboard.views.render")
    @patch("listar_subastas.fetch_la_liga_rare_auctions")
    def test_auctions_show_up_to_one_hundred_and_use_madrid_time(self, fetch_auctions, render):
        fetch_auctions.return_value = [
            {
                "player": f"Jugador {index}", "team": "Equipo", "position": "Forward",
                "player_slug": f"jugador-{index}",
                "bid_eur": 10, "is_winning": False, "is_outbid": False, "has_bid": index == 23,
                "end_date": f"2026-08-12T{hour:02d}:00:00Z",
            }
            for index, hour in enumerate(list(range(23, -1, -1)) + [23])
        ]
        render.side_effect = lambda request, template, context: context
        context = auctions_list(RequestFactory().get("/ofertas/"))

        self.assertEqual(len(context["auctions"]), 25)
        self.assertEqual(context["page_obj"].paginator.per_page, 100)
        self.assertEqual(context["auctions"][0]["end_date"], "2026-08-12T00:00:00Z")
        end_at = datetime.fromisoformat("2026-08-12T00:00:00+00:00").astimezone(ZoneInfo("Europe/Madrid"))
        days_until = (end_at.date() - datetime.now(ZoneInfo("Europe/Madrid")).date()).days
        expected_end = f"Hoy {end_at:%H:%M}" if days_until == 0 else f"Mañana {end_at:%H:%M}" if days_until == 1 else end_at.strftime("%d/%m/%Y %H:%M")
        self.assertEqual(context["auctions"][0]["end_date_madrid"], expected_end)

        descending = auctions_list(RequestFactory().get("/ofertas/?end_order=desc"))
        self.assertEqual(descending["end_order"], "desc")
        self.assertEqual(descending["page_obj"].number, 1)
        self.assertEqual(descending["auctions"][0]["end_date"], "2026-08-12T23:00:00Z")

        fifty_per_page = auctions_list(RequestFactory().get("/ofertas/?per_page=50"))
        self.assertEqual(fifty_per_page["page_obj"].paginator.per_page, 100)
        self.assertEqual(len(fifty_per_page["auctions"]), 25)

        multiple_values = auctions_list(RequestFactory().get("/ofertas/?teams=Equipo&teams=Otro&positions=Forward&positions=Goalkeeper"))
        self.assertEqual(multiple_values["filter_teams"], ["Equipo", "Otro"])
        self.assertEqual(multiple_values["filter_positions"], ["Forward", "Goalkeeper"])
        self.assertEqual(multiple_values["filtered_count"], 25)

        user = get_user_model().objects.create_user(username="filter-user")
        FavoritePlayer.objects.create(user=user, player_slug="jugador-23", player_name="Jugador 23")
        favorite_request = RequestFactory().get("/ofertas/?favorites=1")
        favorite_request.user = user
        favorites = auctions_list(favorite_request)
        self.assertEqual(favorites["filtered_count"], 1)
        self.assertEqual(favorites["auctions"][0]["player_slug"], "jugador-23")

        participated = auctions_list(RequestFactory().get("/ofertas/?has_bid=1"))
        self.assertEqual(participated["filtered_count"], 1)
        self.assertEqual(participated["auctions"][0]["player_slug"], "jugador-23")

    def test_inline_bid_requires_explicit_confirmation(self):
        form = InlineBidForm({"auction_id": "EnglishAuction:test", "euros": "12.50"})
        self.assertFalse(form.is_valid())
        self.assertIn("confirm", form.errors)

    @patch("web_services.process_runner._run_command")
    def test_inline_bid_builds_now_command_without_executing_real_bid(self, run_command):
        run_command.return_value = ScriptResult("mock", 0, "", "")
        run_bid_scheduler(
            self._paths(),
            BidRequest("EnglishAuction:test", "12.50", "", True, False, False, True),
        )
        command = run_command.call_args.args[0]
        self.assertIn("--now", command)
        self.assertIn("--use-credit", command)
        self.assertEqual(command[-2:], ["--currency", "EUR"])
        self.assertEqual(command[2:4], ["EnglishAuction:test", "12.50"])

        run_bid_scheduler(
            self._paths(),
            BidRequest("EnglishAuction:test", "12.50", "", True, False, False, False, "ETH"),
        )
        eth_command = run_command.call_args.args[0]
        self.assertNotIn("--use-credit", eth_command)
        self.assertEqual(eth_command[-2:], ["--currency", "ETH"])

    @patch("sorare_utils.build_headers", return_value={})
    @patch("sorare_utils.get_recent_prices")
    def test_history_classifies_sale_types(self, get_prices, _headers):
        get_prices.return_value = [
            {"amounts": {"eurCents": 1234}, "date": "2026-08-01T10:00:00Z", "deal": {"__typename": "TokenAuction"}},
            {"amounts": {"eurCents": 1500}, "date": "2026-08-02T10:00:00Z", "deal": {"__typename": "TokenPrimaryOffer"}},
            {
                "amounts": {"eurCents": 361},
                "date": "2026-08-02T11:00:00Z",
                "deal": {
                    "__typename": "TokenOffer", "type": "SINGLE_BUY_OFFER",
                    "senderSide": {"anyCards": []},
                    "receiverSide": {"anyCards": [{"assetId": "oriol-rey-card"}]},
                },
            },
            {
                "amounts": {"eurCents": 750},
                "date": "2026-08-02T12:00:00Z",
                "deal": {
                    "__typename": "TokenOffer", "type": "DIRECT_OFFER",
                    "senderSide": {"anyCards": [{"assetId": "a"}]},
                    "receiverSide": {"anyCards": []},
                },
            },
            {
                "amounts": {"eurCents": 900},
                "date": "2026-08-03T10:00:00Z",
                "deal": {
                    "__typename": "TokenOffer",
                    "type": "DIRECT_OFFER",
                    "senderSide": {"anyCards": [{"assetId": "a"}]},
                    "receiverSide": {"anyCards": [{"assetId": "b"}]},
                },
            },
        ]
        response = auction_price_history(RequestFactory().get("/", {"player_slug": "test-player"}))
        payload = json.loads(response.content)
        self.assertEqual(
            [sale["kind"] for sale in payload["sales"]],
            ["auction", "instant", "public", "direct", "trade"],
        )
        self.assertEqual(payload["sales"][2]["label"], "Oferta pública")

    @patch("sorare_utils.build_headers", return_value={})
    @patch("sorare_utils.get_latest_prices")
    def test_bid_review_comparisons_return_latest_sale_for_each_player(self, get_latest, _headers):
        user = get_user_model().objects.create_user(username="comparison-user")
        self.client.force_login(user)
        get_latest.return_value = {
            "oriol-rey-erenas": {
                "amounts": {"eurCents": 718},
                "date": "2026-08-14T06:19:48Z",
                "deal": {"__typename": "TokenAuction"},
            }
        }
        response = self.client.post(
            reverse("auction_bid_comparisons"),
            data=json.dumps({"player_slugs": ["oriol-rey-erenas"]}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        comparison = response.json()["comparisons"]["oriol-rey-erenas"]
        self.assertEqual(comparison["eur"], 7.18)
        self.assertEqual(comparison["label"], "Subasta")

    @patch("sorare_utils.graphql_request")
    def test_latest_prices_are_batched_in_one_graphql_request(self, graphql_request):
        graphql_request.return_value = {
            "tokens": {
                "p0": [{"amounts": {"eurCents": 718}}],
                "p1": [{"amounts": {"eurCents": 1234}}],
            }
        }
        prices = get_latest_prices(
            ["oriol-rey-erenas", "otro-jugador"],
            rarity="rare", season=2026, headers={},
        )
        self.assertEqual(graphql_request.call_count, 1)
        self.assertEqual(prices["oriol-rey-erenas"]["amounts"]["eurCents"], 718)
        query, variables = graphql_request.call_args.args[:2]
        self.assertIn("p0: tokenPrices", query)
        self.assertIn("p1: tokenPrices", query)
        self.assertEqual(variables["playerSlug1"], "otro-jugador")

    @staticmethod
    def _paths():
        from pathlib import Path
        from web_services.config_files import SorarePaths

        return SorarePaths(repo_root=Path(__file__).resolve().parents[2])


class SalesWorkbenchTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="sales-user")
        self.client.force_login(self.user)
        self.available = self._card("available", "Jugador disponible")
        self.blocked = self._card("blocked", "Jugador en lineup", in_lineup=True)
        SalesInventory.objects.create(rarity="rare", cards=[self.available, self.blocked])

    def test_sales_page_hides_blocked_cards_until_requested(self):
        response = self.client.get(reverse("sales_workbench"), {"rarity": "rare"})
        self.assertContains(response, "Jugador disponible")
        self.assertNotContains(response, "Jugador en lineup")

        response = self.client.get(reverse("sales_workbench"), {"rarity": "rare", "show_blocked": "1"})
        self.assertContains(response, "Jugador en lineup")
        self.assertContains(response, "En lineup")

    def test_sales_page_filters_market_minimum_prices(self):
        response = self.client.get(reverse("sales_workbench"), {
            "rarity": "rare", "classic_price_from": "4,01",
        })
        self.assertNotContains(response, "Jugador disponible")

        response = self.client.get(reverse("sales_workbench"), {
            "rarity": "rare", "classic_price_from": "4,00",
        })
        self.assertContains(response, "Jugador disponible")
        self.assertNotContains(response, "Media ventas")

    def test_batch_sale_is_queued_and_rejects_blocked_cards(self):
        blocked = json.dumps([{"asset_id": "blocked", "euros": "4,50", "duration_days": 5}])
        response = self.client.post(reverse("enqueue_batch_sales"), {
            "sales": blocked, "confirm": "on", "request_key": "e5701b64-7728-4f0e-8afb-2209c8785f59",
        })
        self.assertEqual(response.status_code, 409)

        valid = json.dumps([{
            "asset_id": "available", "euros": "4.50",
            "minimum_offer_eur": "3.25", "duration_days": 5,
        }])
        response = self.client.post(reverse("enqueue_batch_sales"), {
            "sales": valid, "confirm": "on", "request_key": "68df42b8-9703-437d-9d83-904ca8d2d3ad",
        })
        self.assertEqual(response.status_code, 202)
        item = SaleBatchItem.objects.get(job_id=response.json()["job_id"])
        self.assertEqual(item.duration_days, 5)
        self.assertEqual(str(item.euros), "4.50")
        self.assertEqual(str(item.minimum_offer_eur), "3.25")

    def test_sale_form_defaults_to_seven_days(self):
        form = BatchSaleForm({
            "sales": json.dumps([{"asset_id": "available", "euros": "4.50"}]),
            "confirm": "on",
        })
        self.assertTrue(form.is_valid())
        self.assertEqual(form.cleaned_data["sales"][0]["duration_days"], 7)
        self.assertIsNone(form.cleaned_data["sales"][0]["minimum_offer_eur"])

    def test_sale_form_rejects_minimum_above_listing_price(self):
        form = BatchSaleForm({
            "sales": json.dumps([{
                "asset_id": "available", "euros": "4.50", "minimum_offer_eur": "5.00",
            }]),
            "confirm": "on",
        })
        self.assertFalse(form.is_valid())

    def test_collection_label_hides_redundant_rarity_and_season(self):
        self.assertEqual(
            collection_display_name("Real Club Celta de Vigo Super Rare 2021-22"),
            "Real Club Celta de Vigo",
        )

    @patch("sorare_utils.build_headers", return_value={})
    @patch("sorare_utils.get_recent_prices")
    def test_sales_history_filters_classic_and_in_season(self, get_prices, _headers):
        get_prices.return_value = [
            {"amounts": {"eurCents": 1000}, "date": "2026-08-17T10:00:00Z", "card": {"seasonYear": 2026, "inSeasonEligible": True}},
            {"amounts": {"eurCents": 800}, "date": "2026-08-16T10:00:00Z", "card": {"seasonYear": 2021, "inSeasonEligible": False}},
        ]
        classic = self.client.get(reverse("sales_price_history"), {
            "player_slug": "denis-suarez", "rarity": "super_rare",
            "mode": "classic", "season_year": 2021,
        })
        self.assertEqual([sale["eur"] for sale in classic.json()["sales"]], [8.0])
        self.assertIsNone(get_prices.call_args.kwargs["season"])
        self.assertEqual(get_prices.call_args.kwargs["season_eligibility"], "CLASSIC")

        in_season = self.client.get(reverse("sales_price_history"), {
            "player_slug": "denis-suarez", "rarity": "super_rare",
            "mode": "in_season", "season_year": 2026,
        })
        self.assertEqual([sale["eur"] for sale in in_season.json()["sales"]], [10.0])
        self.assertEqual(get_prices.call_args.kwargs["season"], 2026)
        self.assertEqual(get_prices.call_args.kwargs["season_eligibility"], "IN_SEASON")

    @patch("dashboard.management.commands.process_sales_queue.run_card_sale")
    def test_sale_worker_uses_duration_and_marks_cached_card_as_listed(self, run_sale):
        run_sale.return_value = ScriptResult("mock", 0, "Oferta creada", "")
        job = SaleBatchJob.objects.create(user=self.user, total_count=1)
        SaleBatchItem.objects.create(
            job=job, position=1, asset_id="available", player_name="Jugador disponible",
            rarity="rare", euros="4.50", minimum_offer_eur="3.25", duration_days=7,
        )

        process_next_sale()

        run_sale.assert_called_once()
        self.assertEqual(run_sale.call_args.kwargs["duration_days"], 7)
        self.assertEqual(run_sale.call_args.kwargs["minimum_offer_eur"], "3.25")
        job.refresh_from_db()
        self.assertEqual(job.status, SaleBatchJob.Status.SUCCEEDED)
        cached = SalesInventory.objects.get(rarity="rare").cards[0]
        self.assertTrue(cached["active_listing"])
        self.assertTrue(cached["blocked"])

    @patch("web_services.process_runner._run_command")
    def test_card_sale_passes_private_trade_minimum_in_cents(self, run_command):
        from web_services.config_files import SorarePaths

        paths = SorarePaths(repo_root=Path(__file__).resolve().parents[2])
        run_card_sale(
            paths,
            asset_id="asset-1",
            euros="4.50",
            minimum_offer_eur="3.25",
            duration_days=7,
        )
        command = run_command.call_args.args[0]
        self.assertEqual(command[3:6], ["450", "7", "325"])

    def test_card_sale_uses_private_minimum_mutation(self):
        script = (Path(__file__).resolve().parents[2] / "javascript" / "vender_carta.js").read_text()
        self.assertIn("isPrivate: true", script)
        self.assertIn("privateMinPrices", script)

    def test_sales_review_allows_removing_an_item(self):
        response = self.client.get(reverse("sales_workbench"), {"rarity": "rare"})
        self.assertContains(response, "Quitar esta venta")

    @patch("dashboard.management.commands.process_sales_queue.collect_sales_inventory")
    def test_refresh_replaces_only_the_selected_rarity_inventory(self, collect):
        collect.return_value = [self._card("fresh", "Carta nueva")]
        job = SalesRefreshJob.objects.create(user=self.user, rarity="rare")

        process_next_refresh()

        job.refresh_from_db()
        self.assertEqual(job.status, SalesRefreshJob.Status.SUCCEEDED)
        self.assertEqual(job.card_count, 1)
        self.assertEqual(SalesInventory.objects.get(rarity="rare").cards[0]["asset_id"], "fresh")

    def test_refresh_status_returns_real_percentage(self):
        job = SalesRefreshJob.objects.create(
            user=self.user, rarity="rare", status=SalesRefreshJob.Status.RUNNING,
            processed_count=3, total_count=12, progress_label="Oriol Rey",
        )
        response = self.client.get(reverse("sales_jobs_status"))
        progress = next(item for item in response.json()["refreshes"] if item["id"] == job.id)
        self.assertEqual(progress["percent"], 25)
        self.assertEqual(progress["processed_count"], 3)
        self.assertEqual(progress["progress_label"], "Oriol Rey")

    def test_navigating_to_another_page_does_not_cancel_refresh(self):
        job = SalesRefreshJob.objects.create(
            user=self.user, rarity="super_rare", status=SalesRefreshJob.Status.RUNNING,
            processed_count=2, total_count=8,
        )
        response = self.client.get(reverse("index"))
        self.assertContains(response, "globalSalesProgress")
        job.refresh_from_db()
        self.assertEqual(job.status, SalesRefreshJob.Status.RUNNING)

    def test_delist_page_defaults_to_rare_in_season_and_only_shows_active_listings(self):
        inventory = SalesInventory.objects.get(rarity="rare")
        cards = inventory.cards
        cards[0].update({"active_listing": True, "active_offer_id": "offer-1", "active_offer_eur": 8.5})
        inventory.cards = cards
        inventory.save(update_fields=("cards",))

        response = self.client.get(reverse("delist_workbench"))

        self.assertContains(response, "Jugador disponible")
        self.assertNotContains(response, "Jugador en lineup")
        self.assertContains(response, "Retirar seleccionadas")
        self.assertContains(response, 'value="rare" checked')
        self.assertContains(response, 'value="in_season" checked')

    def test_delist_enqueue_revalidates_offer_and_is_idempotent(self):
        inventory = SalesInventory.objects.get(rarity="rare")
        cards = inventory.cards
        cards[0].update({"active_listing": True, "active_offer_id": "offer-1"})
        inventory.cards = cards
        inventory.save(update_fields=("cards",))
        payload = json.dumps([{"asset_id": "available", "offer_id": "offer-1"}])
        data = {"listings": payload, "confirm": "on", "request_key": "b0c2fe5b-161b-49bd-8d94-1af0e776704b"}

        response = self.client.post(reverse("enqueue_batch_delists"), data)
        repeated = self.client.post(reverse("enqueue_batch_delists"), data)

        self.assertEqual(response.status_code, 202)
        self.assertEqual(repeated.json()["job_id"], response.json()["job_id"])
        self.assertEqual(DelistBatchItem.objects.get().offer_id, "offer-1")

        wrong = self.client.post(reverse("enqueue_batch_delists"), {
            "listings": json.dumps([{"asset_id": "available", "offer_id": "offer-new"}]),
            "confirm": "on", "request_key": "8a005f91-6e8b-47a8-8aea-3f778fe70bc4",
        })
        self.assertEqual(wrong.status_code, 409)

    @patch("dashboard.management.commands.process_sales_queue.run_card_delist")
    def test_delist_worker_cancels_expected_offer_and_updates_cache(self, run_delist):
        inventory = SalesInventory.objects.get(rarity="rare")
        cards = inventory.cards
        cards[0].update({"active_listing": True, "active_offer_id": "offer-1", "active_offer_eur": 8.5, "blocked": True, "blocked_reason": "Ya está a la venta"})
        inventory.cards = cards
        inventory.save(update_fields=("cards",))
        job = DelistBatchJob.objects.create(user=self.user, total_count=1)
        DelistBatchItem.objects.create(job=job, position=1, asset_id="available", offer_id="offer-1", player_name="Jugador disponible", rarity="rare")
        run_delist.return_value = ScriptResult("mock", 0, "Publicación retirada", "")

        process_next_delist()

        run_delist.assert_called_once_with(PATHS, asset_id="available", expected_offer_id="offer-1")
        job.refresh_from_db()
        self.assertEqual(job.status, DelistBatchJob.Status.SUCCEEDED)
        cached = SalesInventory.objects.get(rarity="rare").cards[0]
        self.assertFalse(cached["active_listing"])
        self.assertFalse(cached["blocked"])

    @patch("web_services.process_runner._run_command")
    def test_card_delist_uses_cancel_mode_and_expected_offer(self, run_command):
        from web_services.config_files import SorarePaths
        paths = SorarePaths(repo_root=Path(__file__).resolve().parents[2])
        run_card_delist(paths, asset_id="asset-1", expected_offer_id="offer-1")
        self.assertEqual(run_command.call_args.args[0][-3:], ["--cancel-offer", "asset-1", "offer-1"])

    @staticmethod
    def _card(asset_id, player, *, in_lineup=False):
        blocked = in_lineup
        return {
            "asset_id": asset_id, "player": player, "player_slug": player.lower().replace(" ", "-"),
            "player_picture_url": "", "team": "Equipo", "team_picture_url": "",
            "rarity": "rare", "season": "2026-27", "position": "Defender", "league": "LaLiga",
            "grade": 2, "in_season": True, "collection_name": "Colección",
            "collection_rays": 100, "card_rays": 10, "rays_after_sale": 90,
            "avg_price": 5.0, "recent_sales_count": 5, "min_price_classic": 4.0,
            "min_price_inseason": 6.0, "in_lineup": in_lineup, "in_vault": False,
            "active_listing": False, "blocked": blocked,
            "blocked_reason": "En lineup" if blocked else "",
        }


from web_services.movement_history import MANUAL_PUBLIC_REWARDS  # noqa: E402

BLASCO93_MANUAL_REWARDS = list(MANUAL_PUBLIC_REWARDS["blasco93"])


class MovementHistoryTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="burguis", password="test")
        self.client.force_login(self.user)
        # Los premios apuntados a mano solo entran en el test que los comprueba.
        manual_rewards = patch.dict("web_services.movement_history.MANUAL_PUBLIC_REWARDS", clear=True)
        manual_rewards.start()
        self.addCleanup(manual_rewards.stop)
        # Sin red en los tests: tipos de cambio fijos.
        rates = patch("web_services.movement_history.fetch_exchange_rates", return_value=(0.87, 1.15, 3000.0))
        rates.start()
        self.addCleanup(rates.stop)

    @staticmethod
    def _api_card(*, player="Carles Aleñá", rarity="rare", in_season=True, league="laliga-ea-sports"):
        return {
            "assetId": f"asset-{player}", "slug": player.lower(), "name": player,
            "rarityTyped": rarity, "seasonYear": 2026, "inSeasonEligible": in_season,
            "pictureUrl": "", "anyPlayer": {"slug": player.lower(), "displayName": player, "squaredPictureUrl": "player.png"},
            "anyTeam": {"name": "Deportivo Alavés", "pictureUrl": "team.png", "domesticLeague": {"slug": league, "displayName": "LALIGA EA SPORTS" if "laliga" in league else "J1 League"}},
        }

    def test_sale_reports_buyer_price_received_amount_and_fee(self):
        card = self._api_card()
        operation = {
            "__typename": "TokenOffer", "id": "offer-1", "transactionDate": "2026-08-20T10:00:00Z",
            "type": "SINGLE_BUY_OFFER", "settlementCurrencies": ["EUR"],
            "userBuyer": {"slug": "other"}, "userSeller": {"slug": "burguis"},
            "marketFeeAmounts": {"eurCents": 500, "referenceCurrency": "EUR"},
            "senderSide": {"amounts": {"eurCents": 0}, "anyCards": [card]},
            "receiverSide": {"amounts": {"eurCents": 10000, "referenceCurrency": "EUR"}, "anyCards": []},
        }
        movement = _movement_from_group([{
            "id": "entry-1", "date": "2026-08-20T10:00:00Z", "entryType": "PAYMENT",
            "amounts": {"eurCents": 9500, "referenceCurrency": "EUR"}, "tokenOperation": operation,
        }], "burguis")
        self.assertEqual(movement["direction"], "sale")
        self.assertEqual(movement["market"], "Oferta pública")
        self.assertEqual((movement["gross_eur"], movement["net_eur"], movement["fee_eur"]), (100.0, 95.0, 5.0))
        self.assertEqual(movement["category"], "laliga_inseason")

    def test_public_offer_is_identified_by_the_seller_accepting_it(self):
        card = self._api_card(player="Mathew Ryan")
        operation = {
            "__typename": "TokenOffer", "id": "offer-mathew", "transactionDate": "2026-08-20T07:01:00Z",
            "type": "SINGLE_SALE_OFFER", "userAcceptor": {"slug": "burguis"},
            "userBuyer": {"slug": "buyer"}, "userSeller": {"slug": "burguis"},
            "marketFeeAmounts": {"eurCents": 415, "referenceCurrency": "EUR"},
            "senderSide": {"amounts": {"eurCents": 0}, "anyCards": [card]},
            "receiverSide": {"amounts": {"eurCents": 8300, "referenceCurrency": "EUR"}, "anyCards": []},
        }

        movement = _movement_from_group([{
            "id": "offer-mathew", "date": operation["transactionDate"], "entryType": "PAYMENT",
            "amounts": operation["receiverSide"]["amounts"], "tokenOperation": operation,
        }], "burguis")

        self.assertEqual(movement["market"], "Oferta pública")

    def test_instant_buy_is_identified_by_the_buyer_accepting_it(self):
        card = self._api_card(player="Venta de mercado")
        operation = {
            "__typename": "TokenOffer", "id": "offer-listing", "transactionDate": "2026-08-20T07:01:00Z",
            "type": "SINGLE_SALE_OFFER", "userAcceptor": {"slug": "buyer"},
            "userBuyer": {"slug": "buyer"}, "userSeller": {"slug": "burguis"},
            "marketFeeAmounts": {"eurCents": 50, "referenceCurrency": "EUR"},
            "senderSide": {"amounts": {"eurCents": 0}, "anyCards": [card]},
            "receiverSide": {"amounts": {"eurCents": 1000, "referenceCurrency": "EUR"}, "anyCards": []},
        }

        movement = _movement_from_group([{
            "id": "offer-listing", "date": operation["transactionDate"], "entryType": "PAYMENT",
            "amounts": operation["receiverSide"]["amounts"], "tokenOperation": operation,
        }], "burguis")

        self.assertEqual(movement["market"], "Compra instantánea")

    def test_cash_and_card_offer_separates_sent_and_received_cards(self):
        sivera = self._api_card(player="Sivera")
        sivera["assetId"], sivera["serialNumber"] = "sivera-asset", 10
        dituro = self._api_card(player="Matías Dituro")
        dituro["assetId"], dituro["serialNumber"] = "dituro-asset", 14
        operation = {
            "__typename": "TokenOffer", "id": "swap-1", "transactionDate": "2026-08-19T11:02:00Z",
            "type": "DIRECT_OFFER", "userBuyer": {"slug": "other"}, "userSeller": {"slug": "burguis"},
            "sender": {"slug": "burguis"}, "receiver": {"slug": "other"},
            "marketFeeAmounts": {"eurCents": 225, "referenceCurrency": "EUR"},
            "senderSide": {"amounts": {"eurCents": 0}, "anyCards": [sivera]},
            "receiverSide": {"amounts": {"eurCents": 4500, "referenceCurrency": "EUR"}, "anyCards": [dituro]},
        }
        movement = _movement_from_group([{
            "id": "swap-1", "date": operation["transactionDate"], "entryType": "PAYMENT",
            "amounts": operation["receiverSide"]["amounts"], "tokenOperation": operation,
        }], "burguis")
        self.assertEqual(movement["direction"], "trade")
        self.assertEqual(movement["cash_direction"], "sale")
        self.assertEqual([card["player"] for card in movement["sent_cards"]], ["Sivera"])
        self.assertEqual([card["player"] for card in movement["received_cards"]], ["Matías Dituro"])
        self.assertEqual((movement["gross_eur"], movement["net_eur"]), (45.0, 42.75))

    def test_mixed_trade_stays_in_laliga_when_one_card_is_relevant(self):
        yangel = self._api_card(player="Yangel Herrera")
        classic = self._api_card(player="Carta Classic", in_season=False, league="j1-league")
        operation = {
            "__typename": "TokenOffer", "id": "yangel-trade", "transactionDate": "2026-08-20T21:44:44Z",
            "type": "DIRECT_OFFER", "userBuyer": {"slug": "other"}, "userSeller": {"slug": "burguis"},
            "sender": {"slug": "burguis"}, "receiver": {"slug": "other"},
            "marketFeeAmounts": {"eurCents": 22, "referenceCurrency": "EUR"},
            "senderSide": {"amounts": {"eurCents": 0}, "anyCards": [yangel]},
            "receiverSide": {"amounts": {"eurCents": 448, "referenceCurrency": "EUR"}, "anyCards": [classic]},
        }

        movement = _movement_from_group([{
            "id": "yangel-trade", "date": operation["transactionDate"], "entryType": "PAYMENT",
            "amounts": operation["receiverSide"]["amounts"], "tokenOperation": operation,
        }], "burguis")

        self.assertEqual(movement["category"], "laliga_inseason")

    def test_classic_card_goes_to_other_movements(self):
        card = self._api_card(player="Take", in_season=False, league="j1-league")
        operation = {
            "__typename": "TokenBid", "id": "bid-1", "createdAt": "2026-08-19T10:00:00Z",
            "fiatPayment": True, "amounts": {"eurCents": 650, "referenceCurrency": "EUR"},
            "conversionCredit": None, "auction": {"transactionDate": "2026-08-19T10:00:00Z", "currency": "EUR", "anyCards": [card]},
        }
        movement = _movement_from_group([{
            "id": "entry-2", "date": "2026-08-19T10:00:00Z", "entryType": "PAYMENT",
            "amounts": {"eurCents": -650, "referenceCurrency": "EUR"}, "tokenOperation": operation,
        }], "burguis")
        self.assertEqual(movement["category"], "other")
        self.assertEqual(movement["gross_eur"], 6.5)

    def test_classic_laliga_offer_is_kept_in_laliga_movements(self):
        camavinga = self._api_card(player="Eduardo Camavinga", in_season=False)
        camavinga["assetId"] = "camavinga-73"
        camavinga["seasonYear"] = 2021
        camavinga["serialNumber"] = 73
        operation = {
            "__typename": "TokenOffer",
            "id": "SingleBuyOffer:4dbebfb2-abfd-4d9a-92fb-b2d3077b8227",
            "transactionDate": "2026-08-23T08:19:25Z", "type": "SINGLE_BUY_OFFER",
            "paymentCurrency": "", "settlementCurrencies": ["WEI"],
            "userAcceptor": {"slug": "marcel09"}, "userBuyer": {"slug": "burguis"},
            "userSeller": {"slug": "marcel09"}, "sender": {"slug": "burguis"},
            "receiver": {"slug": "marcel09"},
            "senderSide": {"amounts": {"eurCents": 552, "wei": "2700000000000000", "referenceCurrency": "WEI"}, "anyCards": []},
            "receiverSide": {"amounts": {"eurCents": 0, "wei": "0", "referenceCurrency": "WEI"}, "anyCards": [camavinga]},
            "marketFeeAmounts": {"eurCents": 20, "wei": "100000000000000", "referenceCurrency": "WEI"},
        }

        movement = _movement_from_group([{
            "id": operation["id"], "date": operation["transactionDate"], "entryType": "PAYMENT",
            "amounts": operation["senderSide"]["amounts"], "tokenOperation": operation,
        }], "burguis")

        self.assertEqual(movement["direction"], "purchase")
        self.assertEqual(movement["cards"][0]["player"], "Eduardo Camavinga")
        self.assertFalse(movement["cards"][0]["in_season"])
        self.assertEqual(movement["category"], "laliga_inseason")
        # settlementCurrencies=WEI only describes how the offer can settle;
        # without the user's confirmed account entry it does not prove how it was paid.
        self.assertEqual(movement["currency"], "")

    def test_open_bid_is_not_a_completed_movement(self):
        operation = {
            "__typename": "TokenBid", "id": "live-bid", "createdAt": "2026-08-21T10:00:00Z",
            "amounts": {"eurCents": 577, "wei": "3000000000000000", "referenceCurrency": "WEI"},
            "conversionCredit": None,
            "auction": {"id": "auction-live", "transactionDate": None, "anyCards": [self._api_card()]},
        }
        movement = _movement_from_group([{
            "id": "provisional", "date": "2026-08-21T10:00:00Z",
            "entryType": "PAYMENT", "amounts": operation["amounts"], "tokenOperation": operation,
        }], "burguis")
        self.assertIsNone(movement)

    def test_completed_auction_uses_full_price_without_credit_estimates(self):
        trade = {
            "__typename": "TokenAuction", "id": "auction-won", "transactionDate": "2026-08-20T10:00:00Z",
            "currency": "EUR",
            "anyCards": [self._api_card()],
            "bestBid": {
                "id": "winning-bid", "fiatPayment": False,
                "amounts": {
                    "eurCents": 650, "wei": "3900000000000000",
                    "referenceCurrency": "WEI",
                },
                "conversionCredit": {
                    "id": "rodrygo-credit", "status": "USED",
                    "purchase": {"__typename": "TokenAuction", "id": "auction-won"},
                    "totalDiscount": {"eurCents": 100, "referenceCurrency": "EUR"},
                },
            },
        }
        operation = _operation_from_trade(trade)
        operation["paymentCurrency"] = "EUR"
        movement = _movement_from_group([{
            "id": "winning-bid", "date": trade["transactionDate"], "entryType": "PAYMENT",
            "amounts": operation["amounts"], "tokenOperation": operation,
        }], "burguis")
        self.assertEqual(movement["gross_eur"], 6.5)
        self.assertEqual(movement["credits_eur"], 0)
        self.assertEqual(movement["net_eur"], 6.5)
        self.assertEqual(movement["currency"], "EUR")

    def test_completed_auction_ignores_incomplete_credit_metadata(self):
        operation = {
            "__typename": "TokenBid", "id": "credits-bid", "createdAt": "2026-08-20T10:00:00Z",
            "fiatPayment": True, "paymentCurrency": "EUR", "paidEur": 7,
            "amounts": {"eurCents": 1000, "referenceCurrency": "EUR"},
            "conversionCredit": None,
            "conversionCredits": [
                {"id": "credit-a", "totalDiscount": {"eurCents": 200, "referenceCurrency": "EUR"}},
                {"id": "credit-b", "totalDiscount": {"eurCents": 100, "referenceCurrency": "EUR"}},
            ],
            "auction": {"transactionDate": "2026-08-20T10:00:00Z", "anyCards": [self._api_card()]},
        }

        movement = _movement_from_group([{
            "id": "credits-bid", "date": operation["createdAt"], "entryType": "PAYMENT",
            "amounts": operation["amounts"], "tokenOperation": operation,
        }], "burguis")

        self.assertEqual(movement["gross_eur"], 10)
        self.assertEqual(movement["credits_eur"], 0)
        self.assertEqual(movement["net_eur"], 10)

        operation.pop("paidEur")
        operation["auction"]["id"] = "auction-credits"
        operation["conversionCredits"] = [
            {
                "id": "used-on-this-auction", "status": "USED",
                "purchase": {"__typename": "TokenAuction", "id": "auction-credits"},
                "totalDiscount": {"eurCents": 200, "referenceCurrency": "EUR"},
            },
            {
                "id": "used-elsewhere", "status": "USED",
                "purchase": {"__typename": "TokenAuction", "id": "another-auction"},
                "totalDiscount": {"eurCents": 74261, "referenceCurrency": "EUR"},
            },
        ]
        movement = _movement_from_group([{
            "id": "credits-bid", "date": operation["createdAt"], "entryType": "PAYMENT",
            "amounts": operation["amounts"], "tokenOperation": operation,
        }], "burguis")
        self.assertEqual(movement["credits_eur"], 0)
        self.assertEqual(movement["net_eur"], 10)

        operation["conversionCredits"] = [{
            "id": "reusable-credit",
            "totalDiscount": {"eurCents": 74261, "referenceCurrency": "EUR"},
        }]
        movement = _movement_from_group([{
            "id": "credits-bid", "date": operation["createdAt"], "entryType": "PAYMENT",
            "amounts": operation["amounts"], "tokenOperation": operation,
        }], "burguis")
        self.assertEqual(movement["credits_eur"], 0)
        self.assertEqual(movement["net_eur"], 10)

    def test_completed_crypto_auction_reports_eth(self):
        operation = {
            "__typename": "TokenBid", "id": "crypto-bid", "createdAt": "2026-08-20T10:00:00Z",
            "fiatPayment": False,
            "paymentCurrency": "ETH",
            "amounts": {
                "eurCents": 650, "wei": "3900000000000000",
                "referenceCurrency": "WEI",
            },
            "conversionCredit": None,
            "auction": {"transactionDate": "2026-08-20T10:00:00Z", "currency": "WEI", "anyCards": [self._api_card()]},
        }

        movement = _movement_from_group([{
            "id": "crypto-bid", "date": "2026-08-20T10:00:00Z", "entryType": "PAYMENT",
            "amounts": operation["amounts"], "tokenOperation": operation,
        }], "burguis")

        self.assertEqual(movement["currency"], "ETH")

    def test_payment_account_identifies_wallet_currency_without_using_reference_currency(self):
        fiat_entry = {
            "account": {"accountable": {"__typename": "FiatWalletAccount", "currency": "EUR"}},
        }
        eth_entry = {
            "account": {"accountable": {"__typename": "StarkwareAccount"}},
        }

        self.assertEqual(_account_currency(fiat_entry), "EUR")
        self.assertEqual(_account_currency(eth_entry), "ETH")

    def test_essence_reward_reports_quantity_instead_of_card_or_eur(self):
        operation = {
            "__typename": "So5Reward", "id": "essence-reward", "amount": None,
            "rewardCards": [],
            "rewards": [{
                "__typename": "CardShardsReward", "quantity": 20, "rarity": "rare",
            }],
            "rewardConfigs": [],
            "so5Fixture": {"gameWeek": 5, "shortDisplayName": "GW5"},
            "so5Leaderboard": {"displayName": "LALIGA – Rare"},
            "so5Ranking": {"ranking": 194},
        }
        movement = _movement_from_group([{
            "id": "essence-entry", "date": "2026-08-18T20:00:00Z", "entryType": "REWARD",
            "amounts": {}, "tokenOperation": operation,
        }], "burguis")
        movement["market"] = "Recompensa de jornada · GW5 · LALIGA – Rare · Puesto 194"

        self.assertEqual(movement["essence_quantity"], 20)
        self.assertEqual(movement["essence_description"], "Rare")
        self.assertEqual(movement["reward_type"], "essence")
        self.assertEqual(movement["reward_rarity"], "rare")
        self.assertEqual(movement["currency"], "")

        MovementSnapshot.objects.create(user=self.user, movements=[movement], source_version=17)
        response = self.client.get(reverse("movements"), {"category": "reward", "reward_type": "essence"})
        self.assertContains(response, "+20 Esencia")
        self.assertContains(response, "reward-kind reward-essence rarity-rare")
        self.assertNotContains(response, ">Carta<")

    def test_trade_cycles_match_exact_card_and_calculate_balance(self):
        card = {"asset_id": "mathew-asset", "player": "Mathew Ryan", "player_slug": "mathew-ryan", "rarity": "rare", "season_year": 2026, "in_season": True, "serial_number": 11}
        purchase = {"id": "buy", "occurred_at": "2026-08-14T10:35:00Z", "direction": "purchase", "cash_direction": "purchase", "market": "Subasta", "cards": [card], "received_cards": [card], "sent_cards": [], "net_eur": 71.76, "credits_eur": 0}
        sale = {"id": "sell", "occurred_at": "2026-08-20T07:01:00Z", "direction": "sale", "cash_direction": "sale", "market": "Compra instantánea", "cards": [card], "received_cards": [], "sent_cards": [card], "gross_eur": 83, "net_eur": 78.85, "fee_eur": 4.15}
        cycles = build_trade_cycles([sale, purchase])
        self.assertEqual(len(cycles), 1)
        self.assertTrue(cycles[0]["exact_card"])
        self.assertEqual(cycles[0]["balance_eur"], Decimal("7.09"))

    def test_crafting_chest_creates_an_owned_card_movement(self):
        card = self._api_card(player="Canales", rarity="limited")
        card.update({
            "assetId": "crafted-canales-165",
            "serialNumber": 165,
            "ownerSince": "2026-08-26T10:00:00Z",
            "ownershipHistory": [{
                "from": "2026-08-26T10:00:00Z", "transferType": "MINT",
                "user": {"slug": "burguis"},
            }],
            "tokenOwner": {"from": "2026-08-26T10:00:00Z", "user": {"slug": "burguis"}},
            "lowestPriceCard": {
                "assetId": "floor-canales",
                "liveSingleSaleOffer": {
                    "receiverSide": {"amounts": {"eurCents": 1234, "referenceCurrency": "EUR"}},
                },
            },
        })

        movements = _crafting_movements_from_chests([{
            "id": "chest-canales", "rarity": "limited", "cardShardsCount": 1000,
            "poolKeyShardsCounts": [
                {"slug": "laliga", "displayName": "LaLiga", "count": 500, "logoUrl": "laliga.png"},
                {"slug": "champions", "displayName": "Champions", "count": 500, "logoUrl": "champions.png"},
            ],
            "card": card,
        }], "burguis")

        self.assertEqual(len(movements), 1)
        self.assertEqual(movements[0]["category"], "crafting")
        self.assertEqual(movements[0]["essence_spent"], 1000)
        self.assertEqual(
            [(item["label"], item["count"]) for item in movements[0]["essence_breakdown"]],
            [("LaLiga", 500), ("Champions", 500)],
        )
        self.assertEqual(movements[0]["craft_floor_eur"], 12.34)
        self.assertTrue(movements[0]["craft_owned_by_me"])
        self.assertEqual(movements[0]["occurred_at"], "2026-08-26T10:00:00Z")
        self.assertEqual(movements[0]["cards"][0]["asset_id"], "crafted-canales-165")

    def test_crafting_history_links_the_exact_card_to_its_later_sale(self):
        card = {
            "asset_id": "crafted-canales-165", "player": "Canales", "rarity": "limited",
            "in_season": True, "serial_number": 165,
        }
        crafted = {
            "id": "craft:canales", "occurred_at": "2026-08-26T10:00:00Z",
            "direction": "craft", "category": "crafting", "cards": [card],
            "craft_owned_by_me": False, "essence_spent": 20,
        }
        sale = {
            "id": "sale:canales", "occurred_at": "2026-08-27T06:19:00Z",
            "direction": "sale", "cash_direction": "sale", "market": "Compra instantánea",
            "category": "laliga_inseason", "cards": [card], "sent_cards": [card],
            "received_cards": [], "net_eur": 6.27, "fee_eur": .33,
        }

        row = build_crafting_history([sale, crafted])[0]

        self.assertEqual(row["craft_status"], "sold")
        self.assertEqual(row["sale_market"], "Compra instantánea")
        self.assertEqual(row["sale_net_eur"], Decimal("6.27"))
        self.assertEqual(row["sale_fee_eur"], Decimal("0.33"))

    def test_crafting_history_keeps_owned_cards_without_a_disposal(self):
        card = {"asset_id": "crafted-owned", "player": "Carta abierta", "rarity": "rare"}
        crafted = {
            "id": "craft:owned", "occurred_at": "2026-08-25T10:00:00Z",
            "direction": "craft", "category": "crafting", "cards": [card],
            "craft_owned_by_me": True,
        }

        row = build_crafting_history([crafted])[0]

        self.assertEqual(row["craft_status"], "held")

    def test_trade_cycles_warn_when_matching_a_different_serial(self):
        bought = {"asset_id": "zakaria-16", "player": "Zakaria Eddahchouri", "player_slug": "zakaria", "rarity": "rare", "season_year": 2026, "in_season": True, "serial_number": 16}
        sold = dict(bought, asset_id="zakaria-10", serial_number=10)
        purchase = {"id": "buy-z", "occurred_at": "2026-08-10T10:00:00Z", "direction": "purchase", "cash_direction": "purchase", "market": "Oferta directa", "cards": [bought], "received_cards": [bought], "sent_cards": [], "net_eur": 7.56}
        sale = {"id": "sell-z", "occurred_at": "2026-08-20T10:00:00Z", "direction": "sale", "cash_direction": "sale", "market": "Venta", "cards": [sold], "received_cards": [], "sent_cards": [sold], "gross_eur": 5.4, "net_eur": 5.4, "fee_eur": 0}
        cycle = build_trade_cycles([purchase, sale])[0]
        self.assertFalse(cycle["exact_card"])
        self.assertIn("compra #16 · venta #10", cycle["notes"][0])

    def test_trade_cycles_can_group_a_repurchase_after_the_sale(self):
        bought = {"asset_id": "zakaria-19", "player": "Zakaria Eddahchouri", "player_slug": "zakaria", "rarity": "rare", "season_year": 2026, "in_season": True, "serial_number": 19}
        sold = dict(bought, asset_id="zakaria-16", serial_number=16)
        sale = {"id": "sell-z", "occurred_at": "2026-08-20T00:00:00Z", "direction": "sale", "cash_direction": "sale", "market": "Oferta pública", "cards": [sold], "received_cards": [], "sent_cards": [sold], "gross_eur": 7.56, "net_eur": 7.2, "fee_eur": .36}
        purchase = {"id": "buy-z", "occurred_at": "2026-08-20T00:20:00Z", "direction": "purchase", "cash_direction": "purchase", "market": "Subasta", "cards": [bought], "received_cards": [bought], "sent_cards": [], "net_eur": 5.4}

        cycle = build_trade_cycles([purchase, sale])[0]

        self.assertTrue(cycle["purchase_after_sale"])
        self.assertEqual(cycle["balance_eur"], Decimal("1.80"))
        self.assertIn("compra #19 · venta #16", cycle["notes"][0])
        self.assertIn("compra es posterior", cycle["notes"][1])

    def test_trade_cycle_includes_later_sales_of_received_cards(self):
        yangel = {
            "asset_id": "yangel-23", "player": "Yangel Herrera", "player_slug": "yangel-herrera",
            "team": "Girona FC", "rarity": "rare", "season_year": 2026, "in_season": True,
            "is_laliga": True, "serial_number": 23,
        }
        hugo = {
            "asset_id": "hugo-17", "player": "Hugo Cuenca", "player_slug": "hugo-cuenca",
            "team": "Genoa", "rarity": "rare", "season_year": 2026, "in_season": True,
            "is_laliga": False, "serial_number": 17,
        }
        ruben = {
            "asset_id": "ruben-110", "player": "Rubén Sánchez", "player_slug": "ruben-sanchez",
            "team": "Espanyol", "rarity": "limited", "season_year": 2026, "in_season": True,
            "is_laliga": True, "serial_number": 110,
        }
        purchase = {
            "id": "yangel-buy", "occurred_at": "2026-08-20T20:21:25Z", "direction": "purchase",
            "cash_direction": "purchase", "market": "Subasta", "category": "laliga_inseason",
            "cards": [yangel], "received_cards": [yangel], "sent_cards": [], "net_eur": 20,
        }
        trade = {
            "id": "yangel-trade", "occurred_at": "2026-08-20T21:44:44Z", "direction": "trade",
            "cash_direction": "sale", "market": "Intercambio + dinero", "category": "laliga_inseason",
            "cards": [yangel, hugo, ruben], "received_cards": [hugo, ruben], "sent_cards": [yangel],
            "gross_eur": 4.48, "net_eur": 4.26, "fee_eur": .22,
        }
        hugo_sale = {
            "id": "hugo-sale", "occurred_at": "2026-08-22T10:00:00Z", "direction": "sale",
            "cash_direction": "sale", "market": "Oferta pública", "category": "other",
            "cards": [hugo], "received_cards": [], "sent_cards": [hugo], "gross_eur": 3.2,
            "net_eur": 3.04, "fee_eur": .16,
        }

        cycles = build_trade_cycles([purchase, trade, hugo_sale])

        self.assertEqual(len(cycles), 1)
        self.assertEqual(cycles[0]["sale_card"]["player"], "Yangel Herrera")
        self.assertEqual(cycles[0]["realized_proceeds_eur"], Decimal("7.30"))
        self.assertEqual(cycles[0]["balance_eur"], Decimal("-12.70"))
        self.assertEqual([item["card"]["player"] for item in cycles[0]["derived_sales"]], ["Hugo Cuenca"])
        self.assertEqual([card["player"] for card in cycles[0]["pending_received_cards"]], ["Rubén Sánchez"])
        self.assertEqual(set(cycles[0]["movement_ids"]), {"yangel-buy", "yangel-trade", "hugo-sale"})
        self.assertFalse(cycles[0]["is_complete"])

    def test_trade_cycle_treats_cash_and_sent_cards_as_acquisition_cost(self):
        nico = {
            "asset_id": "nico-rare", "player": "Nico Williams", "player_slug": "nico-williams",
            "team": "Athletic Club", "rarity": "rare", "season_year": 2026,
            "in_season": True, "is_laliga": True, "serial_number": 18,
        }
        blind = {
            "asset_id": "blind-classic", "player": "Daley Blind", "player_slug": "daley-blind",
            "rarity": "rare", "season_year": 2024, "in_season": False,
            "is_laliga": False, "serial_number": 40,
        }
        tsygankov = {
            "asset_id": "tsygankov-classic", "player": "Viktor Tsygankov",
            "player_slug": "viktor-tsygankov", "rarity": "rare", "season_year": 2024,
            "in_season": False, "is_laliga": False, "serial_number": 55,
        }
        acquisition = {
            "id": "nico-trade", "occurred_at": "2026-08-20T10:00:00Z",
            "direction": "trade", "cash_direction": "purchase",
            "market": "Intercambio + dinero", "category": "laliga_inseason",
            "cards": [nico, blind, tsygankov], "received_cards": [nico],
            "sent_cards": [blind, tsygankov], "gross_eur": 53.10, "net_eur": 53.10,
        }
        sale = {
            "id": "nico-sale", "occurred_at": "2026-08-25T10:00:00Z",
            "direction": "sale", "cash_direction": "sale", "market": "Oferta pública",
            "category": "laliga_inseason", "cards": [nico], "received_cards": [],
            "sent_cards": [nico], "gross_eur": 78, "net_eur": 74.10, "fee_eur": 3.90,
        }

        cycles = build_trade_cycles([acquisition, sale])

        self.assertEqual(len(cycles), 1)
        self.assertEqual(cycles[0]["purchase_card"]["player"], "Nico Williams")
        self.assertEqual(cycles[0]["purchase_cost_eur"], Decimal("53.1"))
        self.assertEqual(cycles[0]["balance_eur"], Decimal("21.00"))
        self.assertEqual(
            [card["player"] for card in cycles[0]["trade_sent_cards"]],
            ["Daley Blind", "Viktor Tsygankov"],
        )

    @staticmethod
    def _joint_trade_movements():
        frutos = {
            "asset_id": "frutos-3", "player": "De Frutos", "player_slug": "de-frutos",
            "team": "Rayo Vallecano", "rarity": "super_rare", "season_year": 2026,
            "in_season": True, "is_laliga": True, "serial_number": 3,
        }
        lemar = {
            "asset_id": "lemar-3", "player": "Thomas Lemar", "player_slug": "thomas-lemar",
            "team": "Elche CF", "rarity": "super_rare", "season_year": 2026,
            "in_season": True, "is_laliga": True, "serial_number": 3,
        }
        tigrao = {
            "asset_id": "tigrao-cl", "player": "Gabriel Tigrão", "player_slug": "gabriel-tigrao",
            "team": "Equipo", "rarity": "super_rare", "season_year": 2025,
            "in_season": False, "is_laliga": False, "serial_number": 7,
        }
        return [
            {"id": "frutos-buy", "occurred_at": "2026-10-08T05:26:00Z", "direction": "purchase", "cash_direction": "purchase", "market": "Subasta", "category": "laliga_inseason", "cards": [frutos], "received_cards": [frutos], "sent_cards": [], "gross_eur": 16.96, "net_eur": 16.96},
            {"id": "lemar-buy", "occurred_at": "2026-09-03T12:14:00Z", "direction": "purchase", "cash_direction": "purchase", "market": "Subasta", "category": "laliga_inseason", "cards": [lemar], "received_cards": [lemar], "sent_cards": [], "gross_eur": 30.51, "net_eur": 30.51},
            {"id": "joint-trade", "occurred_at": "2026-11-18T22:43:00Z", "direction": "trade", "cash_direction": "sale", "market": "Intercambio + dinero", "category": "laliga_inseason", "cards": [frutos, lemar, tigrao], "received_cards": [tigrao], "sent_cards": [frutos, lemar], "gross_eur": 82.0, "net_eur": 77.9, "fee_eur": 4.1},
        ]

    def test_cards_sent_together_form_one_operation_with_total_cost_and_profit(self):
        cycles = build_trade_cycles(self._joint_trade_movements())

        self.assertEqual(len(cycles), 1)
        cycle = cycles[0]
        self.assertEqual([part["sale_card"]["player"] for part in cycle["joint_parts"]], ["Thomas Lemar", "De Frutos"])
        self.assertEqual(cycle["purchase_cost_eur"], Decimal("47.47"))
        self.assertEqual(cycle["sale_net_eur"], Decimal("77.9"))
        self.assertEqual(cycle["balance_eur"], Decimal("30.43"))
        self.assertEqual([card["player"] for card in cycle["pending_received_cards"]], ["Gabriel Tigrão"])
        self.assertEqual(set(cycle["movement_ids"]), {"frutos-buy", "lemar-buy", "joint-trade"})
        self.assertNotIn("Venta conjunta: no se puede repartir el importe con precisión entre las cartas", cycle["notes"])

    def test_joint_trade_cost_is_unknown_when_a_sent_card_has_no_purchase(self):
        movements = [row for row in self._joint_trade_movements() if row["id"] != "lemar-buy"]

        cycle = build_trade_cycles(movements)[0]

        self.assertEqual(cycle["sale_net_eur"], Decimal("77.9"))
        self.assertIsNone(cycle["purchase_cost_eur"])
        self.assertIsNone(cycle["balance_eur"])
        self.assertIn("1 de las 2 cartas entregadas no tiene compra registrada; coste total indeterminado", cycle["notes"])

    @patch("web_services.movement_history.graphql_request")
    def test_pending_trade_cards_are_enriched_with_the_current_floor(self, request):
        bought = {
            "asset_id": "bought", "player": "Jugador vendido", "rarity": "rare",
            "in_season": True, "serial_number": 1,
        }
        received = {
            "asset_id": "received", "player": "Carta pendiente", "rarity": "limited",
            "in_season": False, "serial_number": 20,
        }
        movements = [
            {
                "id": "buy", "occurred_at": "2026-08-20T10:00:00Z",
                "direction": "purchase", "cash_direction": "purchase",
                "cards": [bought], "received_cards": [bought], "sent_cards": [],
                "gross_eur": 5,
            },
            {
                "id": "trade", "occurred_at": "2026-08-21T10:00:00Z",
                "direction": "trade", "cash_direction": "sale",
                "cards": [bought, received], "sent_cards": [bought], "received_cards": [received],
                "net_eur": 6,
            },
        ]
        request.return_value = {"tokens": {"anyCards": [{
            "assetId": "received",
            "lowestPriceCard": {"liveSingleSaleOffer": {"receiverSide": {"amounts": {
                "eurCents": 1234, "wei": "0", "referenceCurrency": "EUR",
            }}}},
        }]}}

        enriched = enrich_pending_card_floors(movements, headers={"Authorization": "test"})

        self.assertEqual(enriched, 1)
        self.assertEqual(received["market_floor_eur"], 12.34)
        self.assertEqual(request.call_args.args[1], {"assetIds": ["received"]})

    @patch("web_services.movement_history.graphql_request")
    def test_collector_uses_completed_trades_and_discards_open_auctions(self, request):
        card = self._api_card()
        completed = {
            "__typename": "TokenAuction", "id": "auction-completed",
            "transactionDate": "2026-08-20T10:00:00Z", "currency": "EUR",
            "anyCards": [{"assetId": card["assetId"]}],
            "bestBid": {"id": "bid-completed", "fiatPayment": True, "amounts": {"eurCents": 650, "referenceCurrency": "EUR"}, "conversionCredit": None},
        }
        open_auction = dict(completed, id="auction-open", transactionDate=None)

        def response(query, variables, headers=None):
            if "CompletedTrades" in query:
                return {"currentUser": {"slug": "burguis", "trades": {"nodes": [open_auction, completed], "pageInfo": {"hasNextPage": False}}}}
            if "MovementConversionCredits" in query:
                return {"currentUser": {"sportConversionCredits": {"nodes": [{
                    "id": "rodrygo-credit", "status": "USED",
                    "totalDiscount": {"eurCents": 100, "referenceCurrency": "EUR"},
                    "purchase": {"__typename": "TokenAuction", "id": "auction-completed"},
                }], "pageInfo": {"hasNextPage": False}}}}
            if "MovementPaymentAccounts" in query:
                if variables.get("currencies") != ["EUR"]:
                    return {"currentUser": {"accountEntries": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}
                return {"currentUser": {"accountEntries": {"nodes": [{
                    "id": "payment-entry", "provisional": False, "aasmState": "CONFIRMED",
                    "account": {"accountable": {"__typename": "FiatWalletAccount", "currency": "EUR"}},
                    "amounts": {"eurCents": 650, "referenceCurrency": "EUR"},
                    "tokenOperation": {"__typename": "TokenBid", "id": "bid-completed"},
                }], "pageInfo": {"hasNextPage": False}}}}
            if "GameweekRewards" in query:
                return {"so5": {"allSo5Fixtures": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}
            if "CraftedCards" in query:
                return {"currentUser": {"slug": "burguis", "cardShardsChests": []}}
            if "MovementCards" in query:
                return {"tokens": {"anyCards": [card]}}
            return {"currentUser": {"accountEntries": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}

        request.side_effect = response
        movements = collect_movement_history(headers={"Authorization": "test"})
        self.assertEqual([movement["id"] for movement in movements], ["bid-completed"])
        self.assertEqual(movements[0]["currency"], "EUR")
        self.assertEqual(movements[0]["credits_eur"], 0)
        self.assertEqual(movements[0]["net_eur"], 6.5)

    @patch("web_services.movement_history.graphql_request")
    def test_collector_uses_amount_actually_paid_for_auctions(self, request):
        rodrygo = self._api_card(player="Rodrygo")
        rodrygo.update({"assetId": "rodrygo-16", "seasonYear": 2026, "serialNumber": 16})
        rioja = self._api_card(player="L. Rioja")
        rioja.update({"assetId": "rioja-9", "seasonYear": 2026, "serialNumber": 9})
        trades = [
            {
                "__typename": "TokenAuction",
                "id": "EnglishAuction:569601ec-31de-49b9-9500-8e30e05632f5",
                "transactionDate": "2026-08-13T21:49:11Z",
                "anyCards": [{"assetId": "rodrygo-16"}],
                "bestBid": {
                    "id": "Bid:bfa83679-3fe7-4be5-a8d6-ce8ff4196900",
                    "fiatPayment": False,
                    "amounts": {"eurCents": 2403, "wei": "14700000000000000", "referenceCurrency": "WEI"},
                    "conversionCredit": None,
                    "conversionCredits": [],
                },
            },
            {
                "__typename": "TokenAuction",
                "id": "EnglishAuction:ae63cf9d-ca4c-4579-b813-bb5d487e4045",
                "transactionDate": "2026-08-12T19:40:36Z",
                "anyCards": [{"assetId": "rioja-9"}],
                "bestBid": {
                    "id": "Bid:9be628bf-e169-4905-91e5-8830f1a519e4",
                    "fiatPayment": False,
                    "amounts": {"eurCents": 1901, "wei": "11600000000000000", "referenceCurrency": "WEI"},
                    "conversionCredit": None,
                    "conversionCredits": [],
                },
            },
        ]
        eur_entries = [
            {
                "id": "rodrygo-eur-payment", "provisional": False, "aasmState": "CONFIRMED",
                "amounts": {"eurCents": 1202, "referenceCurrency": "EUR"},
                "account": {"accountable": {"__typename": "CommonAccount"}},
                "tokenOperation": {"__typename": "TokenBid", "id": trades[0]["bestBid"]["id"]},
            },
            {
                "id": "rioja-eur-payment", "provisional": False, "aasmState": "CONFIRMED",
                "amounts": {"eurCents": 950, "referenceCurrency": "EUR"},
                "account": {"accountable": {"__typename": "CommonAccount"}},
                "tokenOperation": {"__typename": "TokenBid", "id": trades[1]["bestBid"]["id"]},
            },
        ]

        def response(query, variables, headers=None):
            if "CompletedTrades" in query:
                return {"currentUser": {"slug": "burguis", "trades": {"nodes": trades, "pageInfo": {"hasNextPage": False}}}}
            if "MovementConversionCredits" in query:
                return {"currentUser": {"sportConversionCredits": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}
            if "MovementPaymentAccounts" in query:
                nodes = eur_entries if variables.get("currencies") == ["EUR"] else []
                return {"currentUser": {"accountEntries": {"nodes": nodes, "pageInfo": {"hasNextPage": False}}}}
            if "GameweekRewards" in query:
                return {"so5": {"allSo5Fixtures": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}
            if "RewardEntries" in query:
                return {"currentUser": {"accountEntries": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}
            if "CraftedCards" in query:
                return {"currentUser": {"slug": "burguis", "cardShardsChests": []}}
            if "MovementCards" in query:
                return {"tokens": {"anyCards": [rodrygo, rioja]}}
            raise AssertionError("Consulta inesperada")

        request.side_effect = response
        movements = collect_movement_history(headers={"Authorization": "test"})
        by_player = {movement["cards"][0]["player"]: movement for movement in movements}

        # Lo que salió de la cuenta manda: la diferencia con la puja es descuento.
        self.assertEqual(by_player["Rodrygo"]["currency"], "EUR")
        self.assertEqual(by_player["Rodrygo"]["credits_eur"], 12.01)
        self.assertEqual(by_player["Rodrygo"]["net_eur"], 12.02)
        self.assertEqual(by_player["Rodrygo"]["list_price_eur"], 24.03)
        self.assertEqual(by_player["L. Rioja"]["currency"], "EUR")
        self.assertEqual(by_player["L. Rioja"]["credits_eur"], 9.51)
        self.assertEqual(by_player["L. Rioja"]["net_eur"], 9.5)

    @patch("dashboard.management.commands.process_sales_queue.collect_movement_history")
    def test_background_sync_replaces_snapshot_only_after_success(self, collect):
        collect.return_value = [{"id": "movement-1", "category": "laliga_inseason"}]
        job = MovementSyncJob.objects.create(user=self.user)
        process_next_movement_sync()
        job.refresh_from_db()
        self.assertEqual(job.status, MovementSyncJob.Status.SUCCEEDED)
        snapshot = MovementSnapshot.objects.get(user=self.user)
        self.assertEqual(snapshot.movements[0]["id"], "movement-1")
        self.assertEqual(snapshot.source_version, 23)

    @patch("web_services.movement_history.graphql_request")
    def test_collector_adds_confirmed_gameweek_rewards(self, request):
        card = self._api_card(player="Premio de jornada")
        reward_operation = {
            "__typename": "So5Reward", "id": "reward-1", "slug": "reward-1",
            "amount": {"eurCents": 500, "referenceCurrency": "EUR"},
            "rewardCards": [{"anyCard": {"assetId": card["assetId"]}}],
            "so5Fixture": {
                "gameWeek": 12, "shortDisplayName": "GW 12",
                "rewardsDeliveryDate": "2026-08-20T12:00:00Z",
            },
            "so5Leaderboard": {"displayName": "Rare"},
            "so5Ranking": {"ranking": 25},
        }

        def response(query, _variables, headers=None):
            if "CompletedTrades" in query:
                return {"currentUser": {"slug": "burguis", "trades": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}
            if "MovementConversionCredits" in query:
                return {"currentUser": {"sportConversionCredits": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}
            if "MovementPaymentAccounts" in query:
                return {"currentUser": {"accountEntries": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}
            if "GameweekRewards" in query:
                return {"so5": {"allSo5Fixtures": {"nodes": [{
                    "id": "fixture-12", "mySo5Rewards": [reward_operation],
                }], "pageInfo": {"hasNextPage": False}}}}
            if "RewardEntries" in query:
                return {"currentUser": {"accountEntries": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}
            if "CraftedCards" in query:
                return {"currentUser": {"slug": "burguis", "cardShardsChests": []}}
            if "MovementCards" in query:
                return {"tokens": {"anyCards": [card]}}
            raise AssertionError("Consulta inesperada")

        request.side_effect = response
        movements = collect_movement_history(headers={"Authorization": "test"})

        self.assertEqual(len(movements), 1)
        self.assertEqual(movements[0]["direction"], "reward")
        self.assertEqual(movements[0]["category"], "reward")
        self.assertEqual(movements[0]["market"], "GW 12 · Rare · Puesto 25")
        self.assertEqual(movements[0]["gross_eur"], 5.0)

    @patch("web_services.movement_history.graphql_request")
    def test_collector_reads_daily_tournaments_and_paid_amount_by_auction(self, request):
        card = self._api_card(player="Comprada con descuento")
        daily_card = self._api_card(player="Premio diario")
        daily_card["assetId"] = "daily-card"
        auction = {
            "__typename": "TokenAuction", "id": "auction-card", "transactionDate": "2026-08-20T10:00:00Z",
            "anyCards": [{"assetId": card["assetId"]}],
            "bestBid": {"id": "bid-card", "fiatPayment": True, "amounts": {"eurCents": 4069, "referenceCurrency": "EUR"}},
        }
        daily_reward = {
            "__typename": "So5Reward", "id": "daily-reward", "slug": "daily-reward", "amount": None,
            "rewardCards": [{"anyCard": {"assetId": "daily-card"}}],
            "so5Fixture": {"gameWeek": 3, "shortDisplayName": "Diario 3", "rewardsDeliveryDate": "2026-08-21T12:00:00Z"},
            "so5Leaderboard": {"displayName": "Daily"},
            "conversionCredit": {"percentageDiscount": 0.5, "maxDiscount": {"eurCents": 2000}},
        }
        # El apunte lleva otro Bid distinto del bestBid, pero la misma subasta.
        payment = {
            "id": "payment", "provisional": False, "aasmState": "CONFIRMED",
            "amounts": {"eurCents": -2034, "referenceCurrency": "EUR"},
            "tokenOperation": {"__typename": "TokenBid", "id": "other-bid", "auction": {"id": "auction-card"}},
        }
        shards = {
            "id": "shards-payment", "date": "2026-12-17T11:32:24Z", "provisional": False, "aasmState": "CONFIRMED",
            "amounts": {"eurCents": -3995, "referenceCurrency": "EUR"},
            "tokenOperation": {"__typename": "TokenPrimaryOffer", "id": "TokenPrimaryOffer:shards"},
        }
        promo_card = self._api_card(player="Carlos López")
        promo_card["assetId"] = "promo-card"
        empty_entries = {"currentUser": {"accountEntries": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}

        def response(query, variables, headers=None):
            if "CompletedTrades" in query:
                return {"currentUser": {"slug": "burguis", "trades": {"nodes": [auction], "pageInfo": {"hasNextPage": False}}}}
            if "MovementPaymentAccounts" in query:
                nodes = [payment, shards] if variables.get("currencies") == ["EUR"] else []
                return {"currentUser": {"accountEntries": {"nodes": nodes, "pageInfo": {"hasNextPage": False}}}}
            if "MovementOwnedSinceCards" in query:
                return {"currentUser": {"cards": {"nodes": [
                    {"assetId": card["assetId"], "ownershipHistory": [{"from": "2026-08-20T10:00:00Z", "transferType": "ENGLISH_AUCTION", "user": {"slug": "burguis"}}]},
                    {"assetId": "promo-card", "ownershipHistory": [{"from": "2026-10-16T09:06:40Z", "transferType": "REWARD", "user": {"slug": "burguis"}}]},
                ], "pageInfo": {"hasNextPage": False}}}}
            if "GameweekRewards" in query:
                rewards = [daily_reward] if variables["eventType"] == "DAILY" else []
                return {"so5": {"allSo5Fixtures": {"nodes": [{"id": "f", "mySo5Rewards": rewards}], "pageInfo": {"hasPreviousPage": False}}}}
            if "CraftedCards" in query:
                return {"currentUser": {"slug": "burguis", "cardShardsChests": []}}
            if "MovementCards" in query:
                return {"tokens": {"anyCards": [card, daily_card, promo_card]}}
            return empty_entries

        request.side_effect = response
        movements = {movement["id"]: movement for movement in collect_movement_history(headers={"Authorization": "test"})}

        shard_purchase = movements["TokenPrimaryOffer:shards"]
        self.assertEqual((shard_purchase["market"], shard_purchase["cash_direction"], shard_purchase["gross_eur"]), ("Compra de shards", "purchase", 39.95))
        promo = movements["promo:promo-card"]
        self.assertEqual((promo["market"], promo["reward_type"], promo["cards"][0]["player"]), ("Promoción", "card", "Carlos López"))

        purchase = movements["bid-card"]
        self.assertEqual((purchase["gross_eur"], purchase["list_price_eur"], purchase["credits_eur"]), (20.34, 40.69, 20.35))
        self.assertEqual(purchase["currency"], "EUR")
        daily = movements["daily-reward"]
        self.assertEqual(daily["reward_type"], "card")
        self.assertEqual(daily["market"], "Diario 3 · Daily")
        self.assertIn("Crédito de conversión 50% (hasta 20,00 €)", daily["reward_item_label"])
        self.assertEqual(
            [call.args[1]["eventType"] for call in request.call_args_list if "GameweekRewards" in call.args[0]],
            ["CLASSIC", "DAILY", "RANDOMIZED", "MEDIA_LEAGUE"],
        )

    def test_pro_level_essence_takes_rarity_and_amount_actually_credited(self):
        from web_services.movement_history import _essence_movements, _reconcile_pro_essence
        pro = [{
            "id": "task-1", "completed_at": "2026-10-11T16:17:00Z", "label": "Modo Pro · LALIGA EA SPORTS · Nivel 1",
            "essence": [{"__typename": "CardShardsReward", "quantity": 950, "rarity": "limited"}],
        }]
        credits = [
            {"id": "step", "source": "TaskSource", "date": "2026-10-11T16:24:00Z", "label": "Step 1",
             "description": "Mission", "quantity": 237, "rarity": "rare"},
            {"id": "daily", "source": "TaskSource", "date": "2026-10-11T16:30:00Z", "label": "Interception - All Matches",
             "description": "Daily Mission", "quantity": 50, "rarity": "limited"},
            {"id": "wheel", "source": "ProbabilisticBundleSource", "date": "2026-10-12T10:00:00Z", "label": "Wheel Reward",
             "description": "", "quantity": 100, "rarity": "rare"},
            {"id": "gw", "source": "So5RewardSource", "date": "2026-10-12T10:00:00Z", "label": "GW1",
             "description": "", "quantity": 300, "rarity": "rare"},
        ]
        debits = [
            {"id": "craft", "source": "CardSource", "date": "2026-10-13T10:00:00Z", "label": "Craft", "description": "", "quantity": 1000, "rarity": "rare"},
            {"id": "clue", "source": "InGameCurrencySource", "date": "2026-10-13T10:00:00Z", "label": "Rare Country Craft Clue", "description": "", "quantity": 1000, "rarity": "rare"},
        ]

        used = _reconcile_pro_essence(pro, credits)
        extra = {movement["id"]: movement for movement in _essence_movements(credits, debits, used)}

        self.assertEqual(used, {"step"})
        self.assertEqual(pro[0]["essence"], [{"__typename": "CardShardsReward", "quantity": 237, "rarity": "rare"}])
        self.assertEqual(set(extra), {"essence:daily", "essence:wheel", "essence-out:clue"})
        self.assertEqual(extra["essence:daily"]["market"], "Misión diaria · Interception - All Matches")
        self.assertEqual((extra["essence:wheel"]["reward_type"], extra["essence:wheel"]["essence_quantity"]), ("essence", 100))
        self.assertEqual((extra["essence-out:clue"]["category"], extra["essence-out:clue"]["essence_spent"]), ("essence_spent", 1000))

    def test_monetary_reward_of_a_gameweek_prize_is_not_a_second_prize(self):
        from web_services.movement_history import _drop_monetary_rewards_of_gameweek_prizes
        entries = [
            {"id": "gameweek:So5Reward:b19e", "entryType": "REWARD", "tokenOperation": {"__typename": "So5Reward", "id": "So5Reward:b19e"}},
            {"id": "pay-dup", "entryType": "PAYMENT", "tokenOperation": {"__typename": "TokenMonetaryReward", "id": "MonetaryReward:1", "rewardId": "b19e"}},
            {"id": "pay-pro", "entryType": "PAYMENT", "tokenOperation": {"__typename": "TokenMonetaryReward", "id": "MonetaryReward:2", "rewardId": "other"}},
        ]
        _drop_monetary_rewards_of_gameweek_prizes(entries)
        self.assertEqual([entry["id"] for entry in entries], ["gameweek:So5Reward:b19e", "pay-pro"])

    @patch("web_services.movement_history.graphql_request")
    def test_collector_adds_pro_mode_levels_and_their_payments(self, request):
        payment = {
            "id": "pro-payment", "date": "2026-10-18T14:00:46Z", "entryType": "PAYMENT",
            "provisional": False, "aasmState": "CONFIRMED",
            "amounts": {"eurCents": 788, "wei": "3700000000000000", "referenceCurrency": "WEI"},
            "tokenOperation": {"__typename": "TokenMonetaryReward", "id": "MonetaryReward:1", "rewardId": "r1"},
        }
        trade_payment = {
            "id": "trade-payment", "date": "2026-10-18T15:00:00Z", "entryType": "PAYMENT",
            "provisional": False, "aasmState": "CONFIRMED", "amounts": {"eurCents": 500},
            "tokenOperation": {"__typename": "TokenBid", "id": "bid-1"},
        }
        boards = [{
            "__typename": "CareerBoard", "id": "board-laliga", "title": "LALIGA EA SPORTS",
            "configSlug": "football-pro-27-spain", "rarities": ["limited", "rare"],
            "steps": [
                {"__typename": "CareerProStep", "id": "step-0", "level": 0, "state": "CLAIMED",
                 "rewardConfigs": [{"__typename": "CardShardRewardConfig", "quantity": 500, "rarity": "limited"}],
                 "myTask": {"__typename": "ThresholdPickerTask", "id": "task-0", "aasmState": "CLAIMED",
                            "completedAt": "2026-10-17T16:16:58Z", "taskLineups": [
                                {"aasmState": "CANCELLED", "rewardMultiplier": 1.7},
                                {"aasmState": "SUCCESSFUL", "rewardMultiplier": 1.9},
                            ]}},
                {"__typename": "CareerProStep", "id": "step-1", "level": 1, "state": "CLAIMED",
                 "rewardConfigs": [{"__typename": "MonetaryRewardConfig", "amount": {"usdCents": 500}}],
                 "myTask": {"__typename": "ThresholdPickerTask", "id": "task-1", "aasmState": "CLAIMED",
                            "completedAt": "2026-10-18T13:59:01Z", "taskLineups": [
                                {"aasmState": "SUCCESSFUL", "rewardMultiplier": 1.75},
                            ]}},
                {"__typename": "CareerProStep", "id": "step-2", "level": 2, "state": "PLAYABLE",
                 "rewardConfigs": [{"__typename": "MonetaryRewardConfig", "amount": {"usdCents": 5000}}],
                 "myTask": {"__typename": "ThresholdPickerTask", "id": "task-2", "aasmState": "READY",
                            "completedAt": None, "taskLineups": []}},
            ],
        }]

        def response(query, variables, headers=None):
            if "CompletedTrades" in query:
                return {"currentUser": {"slug": "burguis", "trades": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}
            if "MovementConversionCredits" in query:
                return {"currentUser": {"sportConversionCredits": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}
            if "MovementPaymentAccounts" in query:
                return {"currentUser": {"accountEntries": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}
            if "GameweekRewards" in query:
                return {"so5": {"allSo5Fixtures": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}
            if "RewardEntries" in query:
                self.assertIn("PAYMENT", query)
                return {"currentUser": {"accountEntries": {
                    "nodes": [payment, trade_payment], "pageInfo": {"hasNextPage": False},
                }}}
            if "ProModeBoards" in query:
                return {"currentUser": {"boards": boards}}
            if "ProLevelNotifications" in query:
                return {"currentUser": {"anyNotifications": {"nodes": [
                    {"__typename": "TaskNotification", "createdAt": "2026-10-17T16:16:58Z", "name": "task_completed",
                     "body": "LALIGA EA SPORTS: Te has pasado el nivel 1. ¡Avanza al siguiente desafío!\n🎁 950 Limited essences desbloqueado",
                     "task": {"id": "task-0"}},
                    {"__typename": "TaskNotification", "createdAt": "2026-10-05T20:44:50Z", "name": "task_completed",
                     "body": "European Champions: Te has pasado el nivel 1. ¡Avanza al siguiente desafío!\n🎁 500 Rare essences desbloqueado",
                     "task": {"id": "old-run-task"}},
                    {"__typename": "TaskNotification", "createdAt": "2026-10-05T19:00:00Z", "name": "task_canceled",
                     "body": "Inferno: No te quedan vidas.", "task": {"id": "other"}},
                    {"__typename": "OfferNotification", "createdAt": "2026-09-20T10:00:00Z"},
                ], "pageInfo": {"hasNextPage": True, "endCursor": "next"}}}}
            if "CraftedCards" in query:
                return {"currentUser": {"slug": "burguis", "cardShardsChests": []}}
            raise AssertionError("Consulta inesperada")

        request.side_effect = response
        movements = collect_movement_history(start_date=date(2026, 10, 1), headers={"Authorization": "test"})

        self.assertEqual(len(movements), 3)
        money, essence, old_run = movements
        self.assertEqual(money["direction"], "reward")
        self.assertEqual(money["reward_type"], "money")
        self.assertEqual(money["gross_eur"], 7.88)
        self.assertEqual(money["market"], "Modo Pro · LALIGA EA SPORTS · Nivel 2")
        self.assertEqual(essence["reward_type"], "essence")
        self.assertEqual(essence["essence_quantity"], 950)
        self.assertEqual(essence["reward_rarity"], "limited")
        self.assertEqual(essence["market"], "Modo Pro · LALIGA EA SPORTS · Nivel 1")
        self.assertEqual(old_run["market"], "Modo Pro · European Champions · Nivel 1")
        self.assertEqual(old_run["essence_quantity"], 500)
        self.assertEqual(old_run["reward_rarity"], "rare")
        self.assertEqual(money["competition_rarities"], ["limited", "rare"])
        self.assertEqual(essence["competition_rarities"], ["limited", "rare"])
        self.assertEqual(old_run["competition_rarities"], [])

    def test_money_level_from_notification_only_labels_its_payment(self):
        from web_services.movement_history import _apply_pro_mode_rewards, _pro_mode_notification_rewards

        notifications = [{
            "__typename": "TaskNotification", "createdAt": "2026-10-11T16:17:54Z", "name": "task_completed",
            "body": "LALIGA EA SPORTS: Te has pasado el nivel 2. ¡Avanza al siguiente desafío!\n🎁 $8.75 desbloqueado",
            "task": {"id": "old-run-level-2"},
        }]
        levels = _pro_mode_notification_rewards(notifications, datetime.fromisoformat("2026-10-01T00:00:00+00:00"))
        self.assertEqual(levels[0]["essence"], [])

        without_payment: list[dict] = []
        _apply_pro_mode_rewards(without_payment, levels)
        self.assertEqual(without_payment, [])

        payment = {
            "id": "payment-1", "date": "2026-10-11T16:19:30Z", "entryType": "PAYMENT",
            "amounts": {"eurCents": 750, "wei": "3500000000000000", "referenceCurrency": "WEI"},
            "tokenOperation": {"__typename": "TokenMonetaryReward", "id": "MonetaryReward:9"},
        }
        late_payment = {
            "id": "payment-2", "date": "2026-10-11T17:00:00Z", "entryType": "PAYMENT",
            "amounts": {"eurCents": 100, "wei": "500000000000000", "referenceCurrency": "WEI"},
            "tokenOperation": {"__typename": "TokenMonetaryReward", "id": "MonetaryReward:10"},
        }
        entries = [payment, late_payment]
        _apply_pro_mode_rewards(entries, levels)
        self.assertEqual(len(entries), 2)
        self.assertEqual(payment["tokenOperation"]["_market"], "Modo Pro · LALIGA EA SPORTS · Nivel 2")
        self.assertNotIn("_market", late_payment["tokenOperation"])

    def test_pro_level_essence_comes_from_notification_when_board_is_already_multiplied(self):
        from web_services.movement_history import _merge_pro_mode_rewards, _pro_mode_notification_rewards, _pro_mode_rewards

        cutoff = datetime.fromisoformat("2026-10-01T00:00:00+00:00")
        boards = [{
            "title": "LALIGA EA SPORTS", "rarities": ["limited", "rare"],
            "steps": [{"level": 0, "rewardConfigs": [{"__typename": "CardShardRewardConfig", "quantity": 950, "rarity": "limited"}],
                       "myTask": {"id": "task-0", "aasmState": "CLAIMED", "completedAt": "2026-10-17T16:16:58Z",
                                  "taskLineups": [{"aasmState": "SUCCESSFUL", "rewardMultiplier": 1.9}]}}],
        }]
        notifications = [{
            "__typename": "TaskNotification", "createdAt": "2026-10-17T16:16:58Z", "name": "task_completed",
            "body": "LALIGA EA SPORTS: Te has pasado el nivel 1. ¡Avanza al siguiente desafío!\n🎁 950 Limited essences desbloqueado",
            "task": {"id": "task-0"},
        }]

        merged = _merge_pro_mode_rewards(
            _pro_mode_rewards(boards, cutoff), _pro_mode_notification_rewards(notifications, cutoff, boards),
        )

        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["essence"], [{"__typename": "CardShardsReward", "quantity": 950, "rarity": "limited"}])
        self.assertEqual(merged[0]["rarities"], ["limited", "rare"])

    @patch("web_services.movement_history.graphql_request")
    def test_pro_level_notifications_stop_paginating_at_the_cutoff(self, request):
        notification_pages = []

        def response(query, variables, headers=None):
            if "ProLevelNotifications" in query:
                notification_pages.append(variables.get("after"))
                return {"currentUser": {"anyNotifications": {"nodes": [
                    {"__typename": "OfferNotification", "createdAt": "2026-10-19T10:00:00Z"},
                    {"__typename": "OfferNotification", "createdAt": "2026-10-16T10:00:00Z"},
                ], "pageInfo": {"hasNextPage": True, "endCursor": "older"}}}}
            if "CompletedTrades" in query:
                return {"currentUser": {"slug": "burguis", "trades": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}
            if "MovementConversionCredits" in query:
                return {"currentUser": {"sportConversionCredits": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}
            if "MovementPaymentAccounts" in query or "RewardEntries" in query:
                return {"currentUser": {"accountEntries": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}
            if "GameweekRewards" in query:
                return {"so5": {"allSo5Fixtures": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}
            if "ProModeBoards" in query:
                return {"currentUser": {"boards": []}}
            if "CraftedCards" in query:
                return {"currentUser": {"slug": "burguis", "cardShardsChests": []}}
            raise AssertionError("Consulta inesperada")

        request.side_effect = response
        collect_movement_history(start_date=date(2026, 10, 18), headers={"Authorization": "test"})

        self.assertEqual(notification_pages, [None])

    def test_in_game_currency_rewards_are_shown_as_xp_and_clues(self):
        from web_services.movement_history import _movement_from_group

        movement = _movement_from_group([{
            "id": "gw19", "date": "2026-10-06T18:00:00Z", "entryType": "REWARD",
            "tokenOperation": {
                "__typename": "So5Reward", "id": "So5Reward:1", "amount": None, "rewardCards": [],
                "rewards": [
                    {"__typename": "InGameCurrencyReward", "coinAmount": 0, "config": {"amount": 1, "currency": "RARE_COUNTRY_CRAFT_CLUE"}},
                    {"__typename": "InGameCurrencyReward", "coinAmount": 0, "config": {"amount": 1000, "currency": "RARE_XP"}},
                ],
                "rewardConfigs": [],
            },
        }], "burguis", {})

        self.assertEqual(movement["reward_type"], "item")
        self.assertEqual(movement["reward_rarity"], "rare")
        self.assertEqual(movement["reward_item_label"], "1 pista de crafteo (país) · 1000 XP")

    @patch.dict("web_services.movement_history.MANUAL_PUBLIC_REWARDS", {"blasco93": BLASCO93_MANUAL_REWARDS})
    @patch("web_services.movement_history.fetch_exchange_rates", return_value=(0.9, 1.1, 2000.0))
    @patch("web_services.movement_history.graphql_request")
    def test_public_rewards_include_pro_levels_from_public_boards(self, request, _rates):
        boards = [{
            "__typename": "CareerBoard", "title": "LALIGA EA SPORTS", "rarities": ["limited", "rare"],
            "steps": [
                {"level": 0, "rewardConfigs": [{"__typename": "CardShardRewardConfig", "quantity": 875, "rarity": "limited"}],
                 "myTask": {"id": "task-0", "aasmState": "CLAIMED", "completedAt": "2026-10-18T21:08:14Z",
                            "taskLineups": [{"aasmState": "SUCCESSFUL", "rewardMultiplier": 1.75}]}},
                {"level": 1, "rewardConfigs": [{"__typename": "MonetaryRewardConfig", "amount": {"usdCents": 1000}}],
                 "myTask": {"id": "task-1", "aasmState": "CLAIMED", "completedAt": "2026-10-19T20:00:00Z",
                            "taskLineups": [{"aasmState": "SUCCESSFUL", "rewardMultiplier": 1.5}]}},
                {"level": 2, "rewardConfigs": [{"__typename": "MonetaryRewardConfig", "amount": {"usdCents": 5000}}],
                 "myTask": {"id": "task-2", "aasmState": "READY", "completedAt": None, "taskLineups": []}},
            ],
        }]

        def response(query, variables, headers=None):
            if "PublicCompletedTrades" in query:
                return {"user": {"slug": "blasco93", "nickname": "Blasco93", "trades": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}
            if "PublicCraftingCards" in query or "cards(" in query:
                return {"user": {"slug": "blasco93", "cards": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}
            if "PublicManagerRewards" in query:
                return {"user": {"slug": "blasco93", "nickname": "Blasco93"}, "so5": {"allSo5Fixtures": {"nodes": [], "pageInfo": {"hasPreviousPage": False}}}}
            if "PublicProModeBoards" in query:
                self.assertEqual(variables, {"managerSlug": "blasco93"})
                return {"user": {"boards": boards}}
            raise AssertionError(f"Consulta inesperada: {query[:60]}")

        request.side_effect = response
        result = collect_public_reward_history("blasco93", start_date=date(2026, 10, 1), headers={"Authorization": "test"})
        rewards = {movement["market"]: movement for movement in result["movements"] if movement["direction"] == "reward"}

        self.assertEqual(set(rewards), {
            "Modo Pro · LALIGA EA SPORTS · Nivel 1", "Modo Pro · LALIGA EA SPORTS · Nivel 2", "Hot Streaks · Paso 5",
        })
        manual = [movement for movement in result["movements"] if movement.get("manual")]
        self.assertEqual(sorted(movement["reward_type"] for movement in manual), ["essence", "money"])
        manual_money = next(movement for movement in manual if movement["reward_type"] == "money")
        self.assertEqual(manual_money["gross_eur"], 100.12)
        self.assertEqual(manual_money["occurred_at"][:10], "2026-10-25")
        self.assertEqual(manual_money["competition_rarities"], ["common"])
        manual_essence = next(movement for movement in manual if movement["reward_type"] == "essence")
        self.assertEqual((manual_essence["essence_quantity"], manual_essence["reward_rarity"]), (1000, "limited"))
        # Una actualización incremental (solo los últimos días) también los trae.
        later = collect_public_reward_history("blasco93", start_date=date(2026, 11, 1), headers={"Authorization": "test"})
        self.assertEqual(len([movement for movement in later["movements"] if movement.get("manual")]), 2)
        essence = rewards["Modo Pro · LALIGA EA SPORTS · Nivel 1"]
        self.assertEqual(essence["essence_quantity"], 875)
        self.assertEqual(essence["competition_rarities"], ["limited", "rare"])
        money = rewards["Modo Pro · LALIGA EA SPORTS · Nivel 2"]
        self.assertEqual(money["reward_type"], "money")
        self.assertEqual(money["gross_eur"], 9.0)

    @patch("web_services.movement_history.graphql_request")
    def test_collector_adds_hot_streak_steps_and_labels_their_payment(self, request):
        hot_streak = {
            "__typename": "CareerBoard", "id": "board-hot", "title": "Hot Streaks",
            "configSlug": "football-glitch-chapter-1", "rarities": ["common"],
            "steps": [
                {"__typename": "CareerStep", "level": 3, "state": "CLAIMED", "title": "Chapter 1 - Step 4",
                 "rewardConfigs": [{"__typename": "InGameCurrencyRewardConfig", "amount": 30, "currency": "COMMON_GEM"}],
                 "myTask": {"id": "hot-4", "aasmState": "CLAIMED", "completedAt": "2026-10-21T21:01:57Z", "taskLineups": []}},
                {"__typename": "CareerStep", "level": 4, "state": "CLAIMED", "title": "Chapter 1 - Step 5",
                 "rewardConfigs": [
                     {"__typename": "MonetaryRewardConfig", "amount": {"usdCents": 10000}},
                     {"__typename": "CardShardRewardConfig", "quantity": 1000, "rarity": "limited"},
                 ],
                 "myTask": {"id": "hot-5", "aasmState": "CLAIMED", "completedAt": "2026-10-25T22:07:05Z", "taskLineups": []}},
            ],
        }
        payment = {
            "id": "hot-payment", "date": "2026-10-25T22:14:48Z", "entryType": "PAYMENT",
            "provisional": False, "aasmState": "CONFIRMED",
            "amounts": {"eurCents": 10012, "wei": "48200000000000000", "referenceCurrency": "WEI"},
            "tokenOperation": {"__typename": "TokenMonetaryReward", "id": "MonetaryReward:hot", "rewardId": "r"},
        }
        chapters = []

        def response(query, variables, headers=None):
            if "HotStreakBoard" in query:
                chapters.append(variables["configSlug"])
                if variables["configSlug"] == "football-glitch-chapter-1":
                    return {"currentUser": {"board": hot_streak}}
                raise RuntimeError("GraphQL errors: (=) not found")
            if "CompletedTrades" in query:
                return {"currentUser": {"slug": "burguis", "trades": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}
            if "MovementConversionCredits" in query:
                return {"currentUser": {"sportConversionCredits": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}
            if "MovementPaymentAccounts" in query:
                return {"currentUser": {"accountEntries": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}
            if "RewardEntries" in query:
                return {"currentUser": {"accountEntries": {"nodes": [payment], "pageInfo": {"hasNextPage": False}}}}
            if "GameweekRewards" in query:
                return {"so5": {"allSo5Fixtures": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}
            if "ProModeBoards" in query:
                return {"currentUser": {"boards": []}}
            if "ProLevelNotifications" in query:
                return {"currentUser": {"anyNotifications": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}
            if "CraftedCards" in query:
                return {"currentUser": {"slug": "burguis", "cardShardsChests": []}}
            raise AssertionError("Consulta inesperada")

        request.side_effect = response
        movements = collect_movement_history(start_date=date(2026, 10, 20), headers={"Authorization": "test"})
        by_market = {}
        for movement in movements:
            by_market.setdefault(movement["market"], []).append(movement)

        self.assertEqual(chapters, ["football-glitch-chapter-1", "football-glitch-chapter-2"])
        step5 = by_market["Hot Streaks · Paso 5"]
        self.assertEqual(sorted(movement["reward_type"] for movement in step5), ["essence", "money"])
        money = next(movement for movement in step5 if movement["reward_type"] == "money")
        essence = next(movement for movement in step5 if movement["reward_type"] == "essence")
        self.assertEqual(money["gross_eur"], 100.12)
        self.assertEqual(essence["essence_quantity"], 1000)
        self.assertEqual(essence["competition_rarities"], ["common"])
        gems = by_market["Hot Streaks · Paso 4"][0]
        self.assertEqual(gems["reward_type"], "item")
        self.assertEqual(gems["reward_item_label"], "30 gemas")

        MovementSnapshot.objects.create(user=self.user, source_version=21, movements=movements)
        response = self.client.get(reverse("movements"), {"category": "reward", "mode": "common"})
        self.assertIn(("common", "Common"), response.context["available_modes"])
        self.assertEqual(response.context["available_competitions"], ["Hot Streaks"])
        self.assertEqual(response.context["total_rows"], 3)
        common = self.client.get(reverse("movements"), {"category": "reward", "rarity": "common"})
        self.assertEqual(common.context["total_rows"], 3)

    @patch("web_services.movement_history.fetch_exchange_rates", return_value=(0.87, 1.15, 3000.0))
    def test_pro_level_payment_is_matched_by_amount_when_claimed_hours_later(self, _rates):
        from web_services.movement_history import _apply_pro_mode_rewards

        def payment(entry_id, date_value, eur_cents, usd_cents=None):
            amounts = {"eurCents": eur_cents, "wei": "1", "referenceCurrency": "WEI"}
            if usd_cents:
                amounts["usdCents"] = usd_cents
            return {"id": entry_id, "date": date_value, "entryType": "PAYMENT", "amounts": amounts,
                    "tokenOperation": {"__typename": "TokenMonetaryReward", "id": f"MonetaryReward:{entry_id}", "amounts": amounts}}

        level2_payment = payment("n2", "2026-11-08T17:20:00Z", 779)
        other_payment = payment("other", "2026-11-08T19:00:00Z", 9386)
        level3_payment = payment("n3", "2026-11-08T20:25:00Z", 1661)
        entries = [level2_payment, other_payment, level3_payment]
        levels = [
            {"id": "n2", "completed_at": "2026-11-08T17:18:00Z", "label": "Modo Pro · LALIGA EA SPORTS · Nivel 2",
             "rarities": ["limited", "rare"], "monetary": True, "usd_cents": 875, "essence": [], "items": []},
            # Superado a las 18:30 y reclamado (cobrado) casi dos horas después.
            {"id": "n3", "completed_at": "2026-11-08T18:30:00Z", "label": "Modo Pro · LALIGA EA SPORTS · Nivel 3",
             "rarities": ["limited", "rare"], "monetary": True, "usd_cents": 1900, "essence": [], "items": []},
        ]

        _apply_pro_mode_rewards(entries, levels)

        self.assertEqual(level2_payment["tokenOperation"]["_market"], "Modo Pro · LALIGA EA SPORTS · Nivel 2")
        self.assertEqual(level3_payment["tokenOperation"]["_market"], "Modo Pro · LALIGA EA SPORTS · Nivel 3")
        self.assertNotIn("_market", other_payment["tokenOperation"])

    def test_dollar_prize_is_read_from_the_level_notification(self):
        from web_services.movement_history import _pro_mode_notification_rewards

        levels = _pro_mode_notification_rewards([{
            "__typename": "TaskNotification", "createdAt": "2026-11-08T18:30:00Z", "name": "task_completed",
            "body": "LALIGA EA SPORTS: Te has pasado el nivel 3. ¡Avanza al siguiente desafío!\n🎁 $19.00 desbloqueado",
            "task": {"id": "n3"},
        }], datetime.fromisoformat("2026-11-01T00:00:00+00:00"))

        self.assertEqual(levels[0]["usd_cents"], 1900)

    def test_update_button_refreshes_both_my_history_and_blasco93(self):
        from dashboard.models import PublicRewardSyncJob

        response = self.client.post(reverse("enqueue_movements_sync") + "?manager=me")
        self.assertEqual(response.status_code, 202)
        private_job = MovementSyncJob.objects.get(user=self.user)
        public_job = PublicRewardSyncJob.objects.get(manager_slug="blasco93")
        self.assertEqual(response.json()["job_id"], private_job.id)

        again = self.client.post(reverse("enqueue_movements_sync") + "?manager=blasco93")
        self.assertEqual(again.json()["job_id"], public_job.id)
        self.assertEqual(MovementSyncJob.objects.filter(user=self.user).count(), 1)
        self.assertEqual(PublicRewardSyncJob.objects.filter(manager_slug="blasco93").count(), 1)

    def test_gameweek_money_paid_as_payment_is_not_counted_twice(self):
        from web_services.movement_history import _apply_pro_mode_rewards

        gameweek = {
            "id": "gameweek:So5Reward:1", "date": "2026-10-13T18:00:00Z", "entryType": "REWARD",
            "amounts": {"eurCents": 9386, "wei": "42000000000000000", "referenceCurrency": "WEI"},
            "tokenOperation": {"__typename": "So5Reward", "id": "So5Reward:1"},
        }
        duplicated_payment = {
            "id": "payment-1", "date": "2026-10-13T18:08:48Z", "entryType": "PAYMENT",
            "amounts": {"eurCents": 9373, "wei": "42000000000000000", "referenceCurrency": "WEI"},
            "tokenOperation": {"__typename": "TokenMonetaryReward", "id": "MonetaryReward:1"},
        }
        other_payment = {
            "id": "payment-2", "date": "2026-10-14T10:00:00Z", "entryType": "PAYMENT",
            "amounts": {"eurCents": 500, "wei": "2000000000000000", "referenceCurrency": "WEI"},
            "tokenOperation": {"__typename": "TokenMonetaryReward", "id": "MonetaryReward:2"},
        }
        entries = [gameweek, duplicated_payment, other_payment]

        _apply_pro_mode_rewards(entries, [])

        self.assertEqual([entry["id"] for entry in entries], ["gameweek:So5Reward:1", "payment-2"])

    @patch("web_services.movement_history.graphql_request")
    def test_public_reward_collector_reads_another_managers_actual_rewards(self, request):
        card = self._api_card(player="Carta pública")
        reward = {
            "__typename": "So5Reward", "id": "public-reward", "slug": "public-reward",
            "aasmState": "claimed", "amount": None, "rewardCards": [],
            "rewards": [{"__typename": "CardShardsReward", "quantity": 510, "rarity": "rare"}],
            "rewardConfigs": [],
            "so5Fixture": {"gameWeek": 5, "shortDisplayName": "GW5", "rewardsDeliveryDate": "2026-08-18T20:00:00Z"},
            "so5Leaderboard": {"displayName": "Champ. – Rare"},
            "so5Ranking": {"ranking": 66},
        }

        def response(query, _variables, headers=None):
            if "PublicCompletedTrades" in query:
                return {
                    "user": {"slug": "blasco93", "nickname": "Blasco93"},
                    "trades": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}},
                }
            if "PublicCraftingCards" in query:
                return {"user": {"cards": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}
            if "PublicManagerRewards" in query:
                return {
                    "user": {"slug": "blasco93", "nickname": "Blasco93"},
                    "so5": {"allSo5Fixtures": {
                        "nodes": [{
                            "__typename": "So5Fixture", "endDate": "2026-08-18T13:59:59Z",
                            "rewardsDeliveryDate": "2026-08-18T20:00:00Z",
                            "userFixtureResults": {"eligibleOrSo5Rewards": [reward]},
                        }],
                        "pageInfo": {"hasPreviousPage": False, "startCursor": None},
                    }},
                }
            if "MovementCards" in query:
                return {"tokens": {"anyCards": [card]}}
            raise AssertionError("Consulta inesperada")

        request.side_effect = response
        result = collect_public_reward_history("blasco93", headers={"Authorization": "test"})

        self.assertEqual(result["manager_nickname"], "Blasco93")
        self.assertEqual(len(result["movements"]), 1)
        self.assertEqual(result["movements"][0]["essence_quantity"], 510)
        self.assertEqual(result["movements"][0]["market"], "GW5 · Champ. – Rare · Puesto 66")

    @patch("web_services.movement_history.graphql_request")
    def test_public_collector_includes_completed_trades_without_guessing_wallet(self, request):
        card = self._api_card(player="Canales")
        trade = {
            "__typename": "TokenAuction", "id": "auction-public",
            "transactionDate": "2026-08-27T10:30:00Z", "dealStatus": "SETTLED",
            "anyCards": [{"assetId": card["assetId"]}],
            "bestBid": {
                "id": "bid-public", "fiatPayment": False,
                "amounts": {"eurCents": 498, "wei": "2400000000000000", "referenceCurrency": "WEI"},
            },
        }

        def response(query, _variables, headers=None):
            if "PublicCompletedTrades" in query:
                return {
                    "user": {
                        "slug": "blasco93", "nickname": "Blasco93",
                        "trades": {"nodes": [trade], "pageInfo": {"hasNextPage": False, "endCursor": None}},
                    },
                }
            if "PublicCraftingCards" in query:
                return {"user": {"cards": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}
            if "PublicManagerRewards" in query:
                return {
                    "user": {"slug": "blasco93", "nickname": "Blasco93"},
                    "so5": {"allSo5Fixtures": {"nodes": [], "pageInfo": {"hasPreviousPage": False}}},
                }
            if "MovementCards" in query:
                return {"tokens": {"anyCards": [card]}}
            raise AssertionError("Consulta inesperada")

        request.side_effect = response
        result = collect_public_reward_history("blasco93", headers={"Authorization": "test"})

        movement = result["movements"][0]
        self.assertEqual(movement["direction"], "purchase")
        self.assertEqual(movement["market"], "Subasta")
        self.assertEqual(movement["gross_eur"], 4.98)
        self.assertEqual(movement["currency"], "")
        self.assertEqual(movement["cards"][0]["player"], "Canales")

    @patch("web_services.movement_history.graphql_request")
    def test_public_collector_keeps_anonymized_offer_sales_and_builds_cycle(self, request):
        card = self._api_card(player="Rodrigo Riquelme")
        purchase = {
            "__typename": "TokenAuction", "id": "auction-riquelme",
            # El endpoint público real devuelve UNKNOWN para esta subasta
            # antigua aunque figure entre las transacciones completadas.
            "transactionDate": "2026-08-11T08:22:44Z", "dealStatus": "UNKNOWN",
            "anyCards": [{"assetId": card["assetId"]}],
            "bestBid": {
                "id": "bid-riquelme", "fiatPayment": True,
                "amounts": {"eurCents": 904, "wei": "0", "referenceCurrency": "EUR"},
            },
        }
        sale = {
            "__typename": "TokenOffer", "id": "sale-riquelme",
            "transactionDate": "2026-08-21T08:00:00Z", "dealStatus": "UNKNOWN",
            "type": "SINGLE_SALE_OFFER", "settlementCurrencies": ["EUR"],
            "marketFeeAmounts": {"eurCents": 78, "wei": "0", "referenceCurrency": "EUR"},
            "sender": {"__typename": "User", "slug": "blasco93"},
            "receiver": {"__typename": "User", "slug": "buyer"},
            "userAcceptor": {"slug": "buyer"},
            "userBuyer": {"slug": "buyer"}, "userSeller": {"slug": "blasco93"},
            "senderSide": {
                "amounts": {"eurCents": 0, "wei": "0", "referenceCurrency": "EUR"},
                "anyCards": [{"assetId": card["assetId"]}],
            },
            "receiverSide": {
                "amounts": {"eurCents": 1550, "wei": "0", "referenceCurrency": "EUR"},
                "anyCards": [],
            },
        }

        def response(query, _variables, headers=None):
            if "PublicCompletedTrades" in query:
                return {
                    "user": {
                        "slug": "blasco93", "nickname": "Blasco93",
                        "trades": {
                            "nodes": [sale, purchase],
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                        },
                    },
                }
            if "PublicCraftingCards" in query:
                return {"user": {"cards": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}
            if "PublicManagerRewards" in query:
                return {
                    "user": {"slug": "blasco93", "nickname": "Blasco93"},
                    "so5": {"allSo5Fixtures": {"nodes": [], "pageInfo": {"hasPreviousPage": False}}},
                }
            if "MovementCards" in query:
                return {"tokens": {"anyCards": [card]}}
            raise AssertionError("Consulta inesperada")

        request.side_effect = response
        result = collect_public_reward_history("blasco93", headers={"Authorization": "test"})

        self.assertTrue(_is_completed_public_trade(sale))
        self.assertTrue(_is_completed_public_trade(purchase))
        self.assertEqual([row["direction"] for row in result["movements"]], ["sale"])
        self.assertEqual(build_trade_cycles(result["movements"]), [])

        expanded = collect_public_reward_history(
            "blasco93", start_date=date(2026, 8, 1), headers={"Authorization": "test"},
        )
        expanded_cycles = build_trade_cycles(expanded["movements"])
        self.assertEqual(len(expanded_cycles), 1)
        self.assertEqual(expanded_cycles[0]["sale"]["id"], "sale-riquelme")
        self.assertEqual(expanded_cycles[0]["balance_eur"], Decimal("5.68"))

    @patch("dashboard.management.commands.process_sales_queue.collect_public_reward_history")
    def test_public_reward_sync_saves_snapshot_in_background(self, collect):
        collect.return_value = {
            "manager_slug": "blasco93", "manager_nickname": "Blasco93",
            "movements": [{"id": "reward-1", "category": "reward"}],
        }
        job = PublicRewardSyncJob.objects.create(user=self.user, manager_slug="blasco93")

        process_next_public_reward_sync()

        job.refresh_from_db()
        self.assertEqual(job.status, PublicRewardSyncJob.Status.SUCCEEDED)
        snapshot = PublicRewardSnapshot.objects.get(manager_slug="blasco93")
        self.assertEqual(snapshot.movements[0]["id"], "reward-1")
        self.assertEqual(snapshot.source_version, 6)

    @patch("dashboard.management.commands.process_sales_queue.collect_public_reward_history")
    def test_public_sync_respects_and_persists_requested_history_start(self, collect):
        collect.return_value = {
            "manager_slug": "blasco93", "manager_nickname": "Blasco93", "movements": [],
        }
        requested = date(2026, 8, 1)
        job = PublicRewardSyncJob.objects.create(
            user=self.user, manager_slug="blasco93", requested_start_date=requested,
        )

        process_next_public_reward_sync()

        collect.assert_called_once()
        self.assertEqual(collect.call_args.kwargs["start_date"], requested)
        snapshot = PublicRewardSnapshot.objects.get(manager_slug="blasco93")
        self.assertEqual(snapshot.history_start_date, requested)

    def test_public_history_offers_recalculation_when_filter_precedes_coverage(self):
        PublicRewardSnapshot.objects.create(
            manager_slug="blasco93", manager_nickname="Blasco93", source_version=6,
            history_start_date=date(2026, 8, 12), movements=[],
        )

        response = self.client.get(reverse("movements"), {
            "category": "trading", "manager": "blasco93", "date_from": "2026-08-01",
        })

        self.assertTrue(response.context["history_rebuild_needed"])
        self.assertContains(response, "Falta reconstruir el tramo anterior")
        self.assertContains(response, "Recalcular desde 01/08")
        self.assertContains(response, "date_from=2026-08-01")

    def test_recalculation_job_can_expand_public_history_coverage(self):
        PublicRewardSnapshot.objects.create(
            manager_slug="blasco93", manager_nickname="Blasco93", source_version=6,
            history_start_date=date(2026, 8, 12), movements=[],
        )

        response = self.client.post(
            reverse("enqueue_movements_sync") + "?manager=blasco93",
            {"start_date": "2026-08-01"},
        )

        self.assertEqual(response.status_code, 202)
        job = PublicRewardSyncJob.objects.get(pk=response.json()["job_id"])
        self.assertEqual(job.requested_start_date, date(2026, 8, 1))

    def test_public_recalculation_status_tracks_exact_job_and_coverage(self):
        PublicRewardSnapshot.objects.create(
            manager_slug="blasco93", manager_nickname="Blasco93", source_version=6,
            history_start_date=date(2026, 8, 12), movements=[],
        )
        old_job = PublicRewardSyncJob.objects.create(
            user=self.user, manager_slug="blasco93",
            requested_start_date=date(2026, 8, 12),
            status=PublicRewardSyncJob.Status.SUCCEEDED,
        )
        rebuild = PublicRewardSyncJob.objects.create(
            user=self.user, manager_slug="blasco93",
            requested_start_date=date(2026, 8, 1),
            status=PublicRewardSyncJob.Status.RUNNING,
        )

        response = self.client.get(
            reverse("movements_sync_status"),
            {"manager": "blasco93", "job_id": rebuild.pk},
        )

        payload = response.json()["job"]
        self.assertNotEqual(payload["id"], old_job.pk)
        self.assertEqual(payload["id"], rebuild.pk)
        self.assertEqual(payload["requested_start_date"], "2026-08-01")
        self.assertEqual(payload["snapshot_start_date"], "2026-08-12")
        self.assertFalse(payload["coverage_ready"])

        snapshot = PublicRewardSnapshot.objects.get(manager_slug="blasco93")
        snapshot.history_start_date = date(2026, 8, 1)
        snapshot.save(update_fields=("history_start_date",))
        rebuild.status = PublicRewardSyncJob.Status.SUCCEEDED
        rebuild.save(update_fields=("status",))
        payload = self.client.get(
            reverse("movements_sync_status"),
            {"manager": "blasco93", "job_id": rebuild.pk},
        ).json()["job"]
        self.assertTrue(payload["coverage_ready"])

    def test_reward_manager_selector_uses_cached_public_rewards(self):
        PublicRewardSnapshot.objects.create(
            manager_slug="blasco93", manager_nickname="Blasco93", source_version=6,
            movements=[{
                "id": "blasco-reward", "occurred_at": "2026-08-18T20:00:00Z",
                "direction": "reward", "cash_direction": "reward", "category": "reward",
                "market": "GW5 · Champ. – Rare · Puesto 66", "reward_type": "essence",
                "reward_rarity": "rare", "essence": [{"quantity": 510, "rarity": "rare"}],
                "essence_quantity": 510, "cards": [], "gross_eur": 0, "eth": 0, "currency": "",
            }],
        )

        response = self.client.get(reverse("movements"), {"category": "reward", "manager": "blasco93"})

        self.assertEqual(response.context["selected_manager"], "blasco93")
        self.assertContains(response, "Recompensas de Blasco93")
        self.assertContains(response, "+510 Esencia")
        self.assertContains(response, "Cambiar a burguis")

    def test_public_crafting_is_detected_from_shards_ownership(self):
        card = self._api_card(player="Carta de Blasco")
        card.update({
            "ownershipHistory": [{
                "from": "2026-08-25T21:19:10Z", "transferType": "SHARDS",
                "user": {"slug": "blasco93"},
            }],
            "tokenOwner": {
                "from": "2026-08-25T21:19:10Z", "transferType": "SHARDS",
                "user": {"slug": "blasco93"},
            },
            "lowestPriceCard": {"liveSingleSaleOffer": {
                "receiverSide": {"amounts": {"eurCents": 725, "referenceCurrency": "EUR"}},
            }},
        })

        movement = _public_crafting_movement(
            card, "blasco93", datetime(2026, 8, 11, 22, tzinfo=ZoneInfo("UTC")),
        )

        self.assertEqual(movement["category"], "crafting")
        self.assertEqual(movement["cards"][0]["player"], "Carta de Blasco")
        self.assertTrue(movement["craft_owned_by_me"])
        self.assertEqual(movement["craft_floor_eur"], 7.25)
        self.assertIsNone(movement["essence_spent"])

    def test_manager_selector_applies_to_all_movements_and_shows_public_balance(self):
        PublicRewardSnapshot.objects.create(
            manager_slug="blasco93", manager_nickname="Blasco93", source_version=6,
            movements=[{
                "id": "public-purchase", "occurred_at": "2026-08-27T10:30:00Z",
                "direction": "purchase", "cash_direction": "purchase", "category": "laliga_inseason",
                "market": "Subasta", "cards": [{
                    "asset_id": "asset-canales", "player": "Canales", "player_slug": "canales",
                    "player_picture_url": "player.png", "team": "Real Betis",
                    "team_picture_url": "team.png", "rarity": "rare", "serial_number": 12,
                    "in_season": True, "is_laliga": True,
                }],
                "gross_eur": 4.98, "net_eur": 4.98, "fee_eur": 0, "eth": 0, "currency": "",
            }],
        )

        response = self.client.get(reverse("movements"), {"category": "all", "manager": "blasco93"})

        self.assertEqual(response.context["selected_manager"], "blasco93")
        self.assertContains(response, "Movimientos de Blasco93")
        self.assertContains(response, "Canales")
        self.assertContains(response, "−4,98 €")

    def test_trading_excludes_sales_whose_acquisition_is_outside_the_period(self):
        PublicRewardSnapshot.objects.create(
            manager_slug="blasco93", manager_nickname="Blasco93", source_version=6,
            movements=[{
                "id": "public-opening-sale", "occurred_at": "2026-08-28T18:20:00Z",
                "direction": "sale", "cash_direction": "sale", "category": "other",
                "market": "Oferta directa", "cards": [{
                    "asset_id": "asset-kvara", "player": "Khvicha Kvaratskhelia",
                    "player_slug": "khvicha-kvaratskhelia", "team": "Paris Saint-Germain",
                    "rarity": "rare", "serial_number": 21, "in_season": True,
                    "is_laliga": False,
                }],
                "sent_cards": [{
                    "asset_id": "asset-kvara", "player": "Khvicha Kvaratskhelia",
                    "player_slug": "khvicha-kvaratskhelia", "team": "Paris Saint-Germain",
                    "rarity": "rare", "serial_number": 21, "in_season": True,
                    "is_laliga": False,
                }],
                "received_cards": [], "gross_eur": 300, "net_eur": 285.08,
                "fee_eur": 14.92, "eth": 0, "currency": "",
            }],
        )

        all_response = self.client.get(
            reverse("movements"), {"category": "all", "manager": "blasco93"},
        )
        trading_response = self.client.get(
            reverse("movements"), {"category": "trading", "manager": "blasco93"},
        )

        self.assertContains(all_response, "Khvicha Kvaratskhelia")
        self.assertEqual(trading_response.context["total_rows"], 0)
        self.assertNotContains(trading_response, "Inventario inicial")

    def test_public_manager_crafting_is_available_and_uses_third_person_copy(self):
        PublicRewardSnapshot.objects.create(
            manager_slug="blasco93", manager_nickname="Blasco93", source_version=6,
            movements=[{
                "id": "public-craft:one", "occurred_at": "2026-08-25T21:19:10Z",
                "direction": "craft", "cash_direction": "other", "category": "crafting",
                "market": "Crafting con esencia", "cards": [{
                    "asset_id": "crafted-one", "player": "Carta abierta", "team": "Real Betis",
                    "rarity": "rare", "in_season": True, "serial_number": 8,
                }],
                "received_cards": [], "sent_cards": [], "gross_eur": 0, "net_eur": 0,
                "fee_eur": 0, "currency": "", "eth": 0, "craft_owned_by_me": True,
                "craft_floor_eur": 8.5,
            }],
        )

        response = self.client.get(reverse("movements"), {"category": "crafting", "manager": "blasco93"})

        self.assertContains(response, "Crafting de Blasco93")
        self.assertContains(response, "Carta abierta")
        self.assertContains(response, "En su galería")

    def test_all_movements_summary_includes_money_rewards_for_selected_period(self):
        MovementSnapshot.objects.create(user=self.user, source_version=17, movements=[
            {
                "id": "purchase", "occurred_at": "2026-08-20T10:00:00Z",
                "direction": "purchase", "cash_direction": "purchase", "category": "laliga_inseason",
                "market": "Subasta", "cards": [], "gross_eur": 10, "net_eur": 10,
                "fee_eur": 0, "currency": "EUR", "eth": 0,
            },
            {
                "id": "money-reward", "occurred_at": "2026-08-21T20:00:00Z",
                "direction": "reward", "cash_direction": "reward", "category": "reward",
                "market": "GW5", "reward_type": "money", "cards": [], "gross_eur": 22.46,
                "net_eur": 22.46, "fee_eur": 0, "currency": "EUR", "eth": 0,
            },
        ])

        response = self.client.get(reverse("movements"), {"category": "all"})

        self.assertEqual(response.context["totals"]["reward_money_in_window"], Decimal("22.46"))
        self.assertContains(response, "Premios en dinero")
        self.assertContains(response, "+22,46 €")

    def test_first_public_reward_visit_enqueues_background_sync(self):
        response = self.client.get(reverse("movements"), {"category": "reward", "manager": "blasco93"})

        self.assertEqual(response.status_code, 200)
        self.assertTrue(PublicRewardSyncJob.objects.filter(manager_slug="blasco93", status="queued").exists())
        self.assertContains(response, "Cargando los movimientos de Blasco93")

    def test_reward_filter_separates_money_essence_and_cards(self):
        base = {
            "occurred_at": "2026-08-18T20:00:00Z", "direction": "reward",
            "cash_direction": "reward", "market": "GW5", "category": "reward",
            "gross_eur": 0, "eth": 0, "currency": "", "cards": [],
            "essence": [], "essence_quantity": 0,
        }
        money = dict(base, id="money", reward_type="money", gross_eur=22.46, currency="ETH")
        essence = dict(base, id="essence", reward_type="essence", reward_rarity="super_rare",
                       essence=[{"quantity": 10, "rarity": "super_rare"}], essence_quantity=10)
        card_data = {"asset_id": "reward-card", "player": "Carta premio", "team": "Equipo", "rarity": "limited"}
        card = dict(base, id="card", reward_type="card", reward_rarity="limited", cards=[card_data])
        MovementSnapshot.objects.create(user=self.user, movements=[money, essence, card], source_version=17)

        response = self.client.get(reverse("movements"), {"category": "reward", "reward_type": "essence"})

        self.assertEqual(response.context["total_rows"], 1)
        self.assertContains(response, "+10 Esencia")
        self.assertContains(response, "rarity-super_rare")
        self.assertNotContains(response, "22,46 €")
        self.assertNotContains(response, "Carta premio")

    def test_reward_kpis_sum_money_essence_by_rarity_and_cards(self):
        base = {
            "occurred_at": "2026-08-18T20:00:00Z", "direction": "reward",
            "cash_direction": "reward", "market": "GW5", "category": "reward",
            "gross_eur": 0, "eth": 0, "currency": "", "cards": [],
            "essence": [], "essence_quantity": 0,
        }
        limited = dict(base, id="limited", reward_type="essence", reward_rarity="limited",
                       essence=[{"quantity": 12, "rarity": "limited"}], essence_quantity=12)
        rare = dict(base, id="rare", reward_type="essence", reward_rarity="rare",
                    essence=[{"quantity": 20, "rarity": "rare"}], essence_quantity=20)
        super_rare = dict(base, id="super-rare", reward_type="essence", reward_rarity="super_rare",
                          essence=[{"quantity": 4, "rarity": "super_rare"}], essence_quantity=4)
        money = dict(base, id="money", reward_type="money", gross_eur=22.46, currency="ETH")
        cards = dict(base, id="cards", reward_type="card", cards=[{"player": "Uno"}, {"player": "Dos"}])
        MovementSnapshot.objects.create(
            user=self.user, source_version=17,
            movements=[limited, rare, super_rare, money, cards],
        )

        response = self.client.get(reverse("movements"), {"category": "reward"})

        self.assertEqual(response.context["totals"]["reward_money"], Decimal("22.46"))
        self.assertEqual(response.context["totals"]["essence_limited"], 12)
        self.assertEqual(response.context["totals"]["essence_rare"], 20)
        self.assertEqual(response.context["totals"]["essence_super_rare"], 4)
        self.assertEqual(response.context["totals"]["reward_cards"], 2)
        self.assertContains(response, "Dinero recibido")
        self.assertContains(response, "Esencia recibida")
        self.assertContains(response, "Cartas recibidas")

    def test_rewards_can_be_filtered_by_competition(self):
        MovementSnapshot.objects.create(user=self.user, source_version=17, movements=[
            {"id": "laliga", "occurred_at": "2026-10-13T18:00:00Z", "direction": "reward", "category": "reward", "reward_type": "money", "market": "GW21 · LALIGA – Rare · Puesto 14", "gross_eur": 93.86, "net_eur": 93.86, "cards": []},
            {"id": "allstar", "occurred_at": "2026-10-16T18:00:00Z", "direction": "reward", "category": "reward", "reward_type": "essence", "market": "GW22 · All Star – Rare · Puesto 1151", "essence_quantity": 105, "essence": [{"quantity": 105, "rarity": "rare"}], "cards": []},
            {"id": "plain", "occurred_at": "2026-10-16T18:00:00Z", "direction": "reward", "category": "reward", "reward_type": "essence", "market": "Recompensa de jornada · GW22 · Rare · Puesto 21", "essence_quantity": 3150, "essence": [{"quantity": 3150, "rarity": "rare"}], "cards": []},
        ])

        response = self.client.get(reverse("movements"), {"category": "reward"})
        self.assertEqual(response.context["available_competitions"], ["All Star", "LALIGA", "Rare"])
        self.assertContains(response, "Competición")

        laliga = self.client.get(reverse("movements"), {"category": "reward", "competition": "LALIGA"})
        self.assertEqual(laliga.context["total_rows"], 1)
        self.assertEqual(laliga.context["totals"]["reward_money"], Decimal("93.86"))
        self.assertEqual(laliga.context["totals"]["essence_rare"], 0)

        all_star = self.client.get(reverse("movements"), {"category": "reward", "competition": "All Star"})
        self.assertEqual(all_star.context["total_rows"], 1)
        self.assertEqual(all_star.context["totals"]["essence_rare"], 105)

    def test_rewards_filter_by_competition_rarity_mode_and_competition(self):
        MovementSnapshot.objects.create(user=self.user, source_version=20, movements=[
            {"id": "pro-2", "occurred_at": "2026-10-18T14:00:46Z", "direction": "reward", "category": "reward", "reward_type": "money", "market": "Modo Pro · LALIGA EA SPORTS · Nivel 2", "competition_rarities": ["limited", "rare"], "gross_eur": 7.88, "net_eur": 7.88, "cards": []},
            {"id": "pro-1", "occurred_at": "2026-10-17T16:16:58Z", "direction": "reward", "category": "reward", "reward_type": "essence", "market": "Modo Pro · LALIGA EA SPORTS · Nivel 1", "competition_rarities": ["limited", "rare"], "essence_quantity": 950, "essence": [{"quantity": 950, "rarity": "limited"}], "cards": []},
            {"id": "inferno", "occurred_at": "2026-10-18T18:30:04Z", "direction": "reward", "category": "reward", "reward_type": "essence", "market": "Modo Pro · Inferno Rare · Nivel 1", "competition_rarities": ["rare"], "essence_quantity": 500, "essence": [{"quantity": 500, "rarity": "rare"}], "cards": []},
            {"id": "champions", "occurred_at": "2026-09-08T21:03:21Z", "direction": "reward", "category": "reward", "reward_type": "essence", "market": "Modo Pro · European Champions · Nivel 1", "competition_rarities": [], "essence_quantity": 500, "essence": [{"quantity": 500, "rarity": "rare"}], "cards": []},
            {"id": "laliga", "occurred_at": "2026-10-13T18:00:00Z", "direction": "reward", "category": "reward", "reward_type": "money", "market": "GW21 · LALIGA – Rare · Puesto 14", "gross_eur": 93.86, "net_eur": 93.86, "cards": []},
            {"id": "champ-limited", "occurred_at": "2026-10-13T18:00:00Z", "direction": "reward", "category": "reward", "reward_type": "essence", "market": "GW21 · Champ. – Limited · Puesto 3391", "essence_quantity": 255, "essence": [{"quantity": 255, "rarity": "limited"}], "cards": []},
            {"id": "sr", "occurred_at": "2026-10-13T18:00:00Z", "direction": "reward", "category": "reward", "reward_type": "essence", "market": "GW21 · Champ. – SR · Puesto 80", "essence_quantity": 100, "essence": [{"quantity": 100, "rarity": "super_rare"}], "cards": []},
            {"id": "money", "occurred_at": "2026-10-13T18:08:48Z", "direction": "reward", "category": "reward", "reward_type": "money", "market": "Premio monetario", "gross_eur": 5.0, "net_eur": 5.0, "cards": []},
        ])
        url = reverse("movements")

        response = self.client.get(url, {"category": "reward"})
        self.assertEqual(response.context["available_modes"], [("pro", "Pro"), ("arena", "Arena"), ("other", "Otros")])
        self.assertEqual(response.context["available_reward_rarities"], ["limited", "rare", "super_rare"])
        self.assertEqual(response.context["total_rows"], 8)
        self.assertContains(response, 'class="filter-chip filter-chip-card filter-chip-limited" title="Limited"')

        def ids(response):
            return sorted(row["id"] for row in response.context["page_obj"].object_list)

        limited = self.client.get(url, {"category": "reward", "rarity": "limited"})
        self.assertEqual(ids(limited), ["champ-limited", "champions", "money", "pro-1", "pro-2"])
        self.assertNotIn("Inferno Rare", limited.context["available_competitions"])

        rare = self.client.get(url, {"category": "reward", "rarity": "rare"})
        self.assertEqual(ids(rare), ["champions", "inferno", "laliga", "money", "pro-1", "pro-2"])

        several = self.client.get(url + "?category=reward&rarity=limited&rarity=super_rare")
        self.assertEqual(several.context["selected_reward_rarities"], ["limited", "super_rare"])
        self.assertEqual(ids(several), ["champ-limited", "champions", "money", "pro-1", "pro-2", "sr"])

        pro_and_arena = self.client.get(url + "?category=reward&mode=pro&mode=arena")
        self.assertEqual(pro_and_arena.context["selected_modes"], ["pro", "arena"])
        self.assertNotIn("money", ids(pro_and_arena))
        self.assertEqual(pro_and_arena.context["total_rows"], 7)

        pro_limited = self.client.get(url + "?category=reward&mode=pro&rarity=limited")
        self.assertEqual(ids(pro_limited), ["champions", "pro-1", "pro-2"])
        self.assertEqual(pro_limited.context["available_competitions"], ["European Champions", "LALIGA EA SPORTS"])
        self.assertEqual(pro_limited.context["totals"]["reward_money"], Decimal("7.88"))
        self.assertEqual(pro_limited.context["totals"]["essence_limited"], 950)

        pro_laliga_rare = self.client.get(url + "?category=reward&mode=pro&rarity=rare&competition=LALIGA+EA+SPORTS")
        self.assertEqual(ids(pro_laliga_rare), ["pro-1", "pro-2"])

        arena_inferno = self.client.get(url + "?category=reward&mode=arena&competition=Inferno+Rare")
        self.assertEqual(arena_inferno.context["selected_competition"], "")

    def test_default_history_starts_on_current_season_date_but_can_be_cleared(self):
        MovementSnapshot.objects.create(user=self.user, source_version=17, movements=[
            {"id": "before", "occurred_at": "2026-08-11T21:59:00Z", "direction": "purchase", "category": "other", "cards": [{"player": "Antes de temporada"}]},
            {"id": "current", "occurred_at": "2026-08-11T22:00:00Z", "direction": "purchase", "category": "other", "cards": [{"player": "Temporada actual"}]},
        ])

        default_response = self.client.get(reverse("movements"), {"category": "other"})
        all_response = self.client.get(reverse("movements"), {"category": "other", "date_from": ""})

        self.assertEqual(default_response.context["date_from"], "2026-08-12")
        self.assertNotContains(default_response, "Antes de temporada")
        self.assertContains(default_response, "Temporada actual")
        self.assertContains(all_response, "Antes de temporada")

    def test_date_from_is_the_opening_position_and_rewards_stay_separate(self):
        carvalho = {"asset_id": "carvalho", "player": "Vítor Carvalho", "rarity": "rare", "in_season": False}
        espino = {"asset_id": "espino", "player": "Alfonso Espino", "rarity": "super_rare", "in_season": False}
        moncayola = {"asset_id": "moncayola", "player": "Moncayola", "rarity": "super_rare", "in_season": False}
        MovementSnapshot.objects.create(user=self.user, source_version=17, movements=[
            {"id": "carvalho-buy", "occurred_at": "2026-01-29T18:20:00Z", "direction": "purchase", "cash_direction": "purchase", "category": "other", "cards": [carvalho], "received_cards": [carvalho], "gross_eur": 2.36, "net_eur": 0, "credits_eur": 2.36},
            {"id": "carvalho-trade", "occurred_at": "2026-05-27T11:13:00Z", "direction": "trade", "cash_direction": "other", "category": "other", "cards": [carvalho, espino], "sent_cards": [carvalho], "received_cards": [espino], "gross_eur": 0, "net_eur": 0},
            {"id": "espino-trade", "occurred_at": "2026-08-19T09:57:00Z", "direction": "trade", "cash_direction": "other", "category": "other", "cards": [espino, moncayola], "sent_cards": [espino], "received_cards": [moncayola], "gross_eur": 0, "net_eur": 0},
            {"id": "reward", "occurred_at": "2026-08-20T18:00:00Z", "direction": "reward", "category": "reward", "reward_type": "money", "gross_eur": 10, "net_eur": 10, "cards": []},
        ])

        response = self.client.get(reverse("movements"), {"category": "all"})

        self.assertEqual(response.context["total_rows"], 1)
        self.assertEqual(response.context["totals"]["purchase_count"], 0)
        self.assertEqual(response.context["totals"]["trade_count"], 1)
        self.assertContains(response, "Alfonso Espino")
        self.assertContains(response, "Moncayola")
        self.assertNotContains(response, "Vítor Carvalho")
        self.assertNotContains(response, "Premio recibido")
        self.assertNotContains(response, "Origen sin identificar")

        reward_response = self.client.get(reverse("movements"), {"category": "reward"})
        self.assertContains(reward_response, "Premio recibido")
        self.assertContains(reward_response, "Origen sin identificar")

    def test_page_filters_category_rarity_and_calculates_totals(self):
        MovementSnapshot.objects.create(user=self.user, refreshed_at=datetime.now(tz=ZoneInfo("Europe/Madrid")), movements=[
            {"id": "buy", "occurred_at": "2026-08-18T10:00:00Z", "direction": "purchase", "market": "Subasta", "category": "laliga_inseason", "cards": [{"player": "Carles Aleñá", "rarity": "rare", "in_season": True}], "gross_eur": 10, "net_eur": 8, "credits_eur": 2, "fee_eur": 0, "currency": "EUR", "eth": 0},
            {"id": "other", "occurred_at": "2026-08-17T10:00:00Z", "direction": "purchase", "market": "Subasta", "category": "other", "cards": [{"player": "Take", "rarity": "limited", "in_season": False}], "gross_eur": 6.5, "net_eur": 6.5, "credits_eur": 0, "fee_eur": 0, "currency": "ETH", "eth": 0.0039},
        ])
        response = self.client.get(reverse("movements"), {"category": "laliga_inseason", "rarity": "rare"})
        self.assertContains(response, "Carles Aleñá")
        self.assertNotContains(response, ">Take<")
        self.assertEqual(response.context["totals"]["purchases"], Decimal("10"))
        self.assertEqual(response.context["totals"]["purchases_inseason"], Decimal("10"))
        self.assertEqual(response.context["totals"]["purchases_classic"], Decimal("0"))
        self.assertContains(response, "season-mark is-inseason")
        self.assertNotContains(response, "Créditos usados")
        self.assertNotContains(response, "2,00 € créditos")

        inseason_response = self.client.get(reverse("movements"), {
            "category": "all", "seasonality": "inseason", "date_from": "",
        })
        self.assertContains(inseason_response, "Carles Aleñá")
        self.assertNotContains(inseason_response, ">Take<")
        self.assertEqual(inseason_response.context["selected_seasonality"], "inseason")

        classic_response = self.client.get(reverse("movements"), {
            "category": "all", "seasonality": "classic", "date_from": "",
        })
        self.assertContains(classic_response, "Take")
        self.assertNotContains(classic_response, "Carles Aleñá")
        self.assertNotContains(classic_response, "name=\"player\"")
        self.assertContains(classic_response, "0,0039 ETH")
        self.assertNotContains(classic_response, "0,003900 ETH")

    def test_rarity_filter_hides_common_and_custom_series(self):
        MovementSnapshot.objects.create(user=self.user, movements=[
            {"id": "rare", "occurred_at": "2026-08-18T10:00:00Z", "direction": "purchase", "category": "other", "cards": [{"player": "Rare", "rarity": "rare", "in_season": True}]},
            {"id": "common", "occurred_at": "2026-08-18T09:00:00Z", "direction": "reward", "category": "reward", "cards": [{"player": "Common", "rarity": "common", "in_season": True}]},
            {"id": "custom", "occurred_at": "2026-08-18T08:00:00Z", "direction": "reward", "category": "reward", "cards": [{"player": "Custom", "rarity": "custom_series", "in_season": False}]},
        ])

        response = self.client.get(reverse("movements"), {"category": "all"})

        self.assertEqual(response.context["available_rarities"], ["rare"])
        self.assertNotContains(response, 'value="common"')
        self.assertNotContains(response, 'value="custom_series"')

    def test_default_page_includes_classic_purchases_and_rarity_indicator(self):
        camavinga = {
            "asset_id": "camavinga-73", "player": "Eduardo Camavinga", "player_slug": "eduardo-camavinga",
            "team": "Real Madrid", "rarity": "rare", "season_year": 2021, "in_season": False,
            "is_laliga": True, "serial_number": 73,
        }
        MovementSnapshot.objects.create(user=self.user, source_version=17, movements=[{
            "id": "camavinga-buy", "occurred_at": "2026-08-23T08:19:25Z", "direction": "purchase",
            "cash_direction": "purchase", "market": "Oferta pública", "category": "laliga_inseason",
            "cards": [camavinga], "received_cards": [camavinga], "sent_cards": [],
            "gross_eur": 5.52, "net_eur": 5.52, "currency": "EUR",
        }])

        response = self.client.get(reverse("movements"))

        self.assertEqual(response.context["selected_category"], "all")
        self.assertContains(response, "Eduardo Camavinga")
        self.assertContains(response, "Classic")
        self.assertContains(response, "card-rarity-dot rarity-rare")
        self.assertContains(response, "season-mark is-classic")
        self.assertEqual(response.context["totals"]["purchases_classic"], Decimal("5.52"))
        self.assertEqual(response.context["totals"]["purchases_inseason"], Decimal("0"))

        laliga_response = self.client.get(reverse("movements"), {"category": "laliga_inseason"})
        self.assertContains(laliga_response, "Eduardo Camavinga")

    def test_page_inlines_purchase_sale_cycles_and_keeps_unmatched_movements(self):
        mathew = {
            "asset_id": "mathew-11", "player": "Mathew Ryan", "player_slug": "mathew-ryan",
            "team": "Levante UD", "rarity": "rare", "season_year": 2026,
            "in_season": True, "serial_number": 11,
        }
        zakaria_bought = {
            "asset_id": "zakaria-16", "player": "Zakaria Eddahchouri", "player_slug": "zakaria",
            "team": "RC Deportivo", "rarity": "rare", "season_year": 2026,
            "in_season": True, "serial_number": 16,
        }
        zakaria_sold = dict(zakaria_bought, asset_id="zakaria-10", serial_number=10)
        MovementSnapshot.objects.create(user=self.user, movements=[
            {"id": "mathew-buy", "occurred_at": "2026-08-14T10:35:00Z", "direction": "purchase", "cash_direction": "purchase", "market": "Subasta", "category": "laliga_inseason", "cards": [mathew], "received_cards": [mathew], "sent_cards": [], "gross_eur": 71.76, "net_eur": 71.76, "credits_eur": 0},
            {"id": "mathew-sale", "occurred_at": "2026-08-20T07:01:00Z", "direction": "sale", "cash_direction": "sale", "market": "Compra instantánea", "category": "laliga_inseason", "cards": [mathew], "received_cards": [], "sent_cards": [mathew], "gross_eur": 83, "net_eur": 78.85, "fee_eur": 4.15},
            {"id": "zakaria-buy", "occurred_at": "2026-08-10T10:00:00Z", "direction": "purchase", "cash_direction": "purchase", "market": "Subasta", "category": "laliga_inseason", "cards": [zakaria_bought], "received_cards": [zakaria_bought], "sent_cards": [], "gross_eur": 5.4, "net_eur": 5.4},
            {"id": "zakaria-sale", "occurred_at": "2026-08-20T02:07:00Z", "direction": "sale", "cash_direction": "sale", "market": "Oferta directa", "category": "laliga_inseason", "cards": [zakaria_sold], "received_cards": [], "sent_cards": [zakaria_sold], "gross_eur": 7.56, "net_eur": 7.56, "fee_eur": 0},
            {"id": "unmatched", "occurred_at": "2026-08-19T12:00:00Z", "direction": "purchase", "cash_direction": "purchase", "market": "Subasta", "category": "laliga_inseason", "cards": [{"asset_id": "unmatched", "player": "Jugador sin vender", "player_slug": "sin-vender", "team": "Equipo", "rarity": "rare", "season_year": 2026, "in_season": True, "serial_number": 20}], "received_cards": [{"asset_id": "unmatched", "player": "Jugador sin vender", "player_slug": "sin-vender", "team": "Equipo", "rarity": "rare", "season_year": 2026, "in_season": True, "serial_number": 20}], "sent_cards": [], "gross_eur": 6, "net_eur": 6},
        ])

        response = self.client.get(reverse("movements"), {"category": "laliga_inseason", "date_from": ""})

        self.assertContains(response, "3 movimientos")
        self.assertContains(response, 'class="movement-grouped-row"', count=2)
        self.assertContains(response, "Misma carta")
        self.assertContains(response, "+7,09 €")
        self.assertContains(response, "Cartas distintas: compra #16 · venta #10")
        self.assertContains(response, "Jugador sin vender")
        self.assertNotContains(response, "Compraventas agrupadas")

    def test_page_shows_joint_trade_as_one_row_with_profit_and_received_card(self):
        MovementSnapshot.objects.create(user=self.user, movements=MovementHistoryTests._joint_trade_movements())

        response = self.client.get(reverse("movements"), {"category": "laliga_inseason", "date_from": ""})

        self.assertContains(response, 'class="movement-grouped-row"', count=1)
        self.assertContains(response, "2 cartas en el mismo intercambio")
        self.assertContains(response, "−47,47 €")
        self.assertContains(response, "+77,90 €")
        self.assertContains(response, "+30,43 €")
        self.assertContains(response, "Gabriel Tigrão")
        self.assertNotContains(response, "no se puede repartir el importe")

    def test_trading_shortcut_only_shows_completed_purchase_sale_cycles(self):
        canales = {
            "asset_id": "canales-165", "player": "Canales", "team": "Racing",
            "rarity": "limited", "in_season": True, "serial_number": 165,
        }
        pending = {
            "asset_id": "pending", "player": "Aún en galería", "team": "Racing",
            "rarity": "rare", "in_season": True, "serial_number": 20,
        }
        lejeune = {
            "asset_id": "lejeune", "player": "Florian Lejeune", "team": "Rayo Vallecano",
            "rarity": "limited", "in_season": False, "serial_number": 42,
            "market_floor_eur": 3.45,
        }
        MovementSnapshot.objects.create(user=self.user, source_version=17, movements=[
            {
                "id": "canales-buy", "occurred_at": "2026-08-26T12:33:00Z",
                "direction": "purchase", "cash_direction": "purchase", "market": "Oferta pública",
                "category": "laliga_inseason", "cards": [canales], "received_cards": [canales],
                "sent_cards": [], "gross_eur": 4.98, "net_eur": 4.98,
            },
            {
                "id": "canales-sale", "occurred_at": "2026-08-27T06:19:00Z",
                "direction": "trade", "cash_direction": "sale", "market": "Intercambio + dinero",
                "category": "laliga_inseason", "cards": [canales, lejeune], "received_cards": [lejeune],
                "sent_cards": [canales], "gross_eur": 6.60, "net_eur": 6.27, "fee_eur": .33,
            },
            {
                "id": "pending-buy", "occurred_at": "2026-08-27T08:00:00Z",
                "direction": "purchase", "cash_direction": "purchase", "market": "Subasta",
                "category": "laliga_inseason", "cards": [pending], "received_cards": [pending],
                "sent_cards": [], "gross_eur": 5, "net_eur": 5,
            },
        ])

        response = self.client.get(reverse("movements"), {"category": "trading", "date_from": ""})

        self.assertEqual(response.context["total_rows"], 1)
        self.assertEqual(response.context["trading_count"], 1)
        self.assertContains(response, "Compraventas")
        self.assertContains(response, "Canales")
        self.assertContains(response, "+1,29 €")
        self.assertEqual(response.context["totals"]["trading_balance"], Decimal("1.29"))
        self.assertEqual(response.context["totals"]["trading_pending_cards"], 1)
        self.assertEqual(response.context["totals"]["trading_pending_value"], Decimal("3.45"))
        self.assertContains(response, "1 carta")
        self.assertContains(response, "Florian Lejeune")
        self.assertContains(response, "3,45 €")
        self.assertContains(response, "Valor observable")
        self.assertNotContains(response, "operaciones contabilizadas")
        self.assertNotContains(response, ">Compras<")
        self.assertNotContains(response, "Aún en galería")

    def test_crafting_shortcut_shows_held_and_sold_cards_with_the_exit_method(self):
        held = {
            "asset_id": "crafted-held", "player": "Carta conservada", "team": "Racing",
            "rarity": "rare", "in_season": True, "serial_number": 8,
        }
        sold = {
            "asset_id": "crafted-sold", "player": "Carta vendida", "team": "Racing",
            "rarity": "limited", "in_season": True, "serial_number": 165,
        }
        MovementSnapshot.objects.create(user=self.user, source_version=17, movements=[
            {
                "id": "craft:held", "occurred_at": "2026-08-25T10:00:00Z",
                "direction": "craft", "cash_direction": "other", "market": "Crafting con esencia",
                "category": "crafting", "cards": [held], "received_cards": [held], "sent_cards": [],
                "craft_owned_by_me": True, "essence_spent": 1000, "craft_floor_eur": 12.34,
                "essence_breakdown": [
                    {"slug": "laliga", "label": "LaLiga", "count": 500, "logo_url": ""},
                    {"slug": "champions", "label": "Champions", "count": 500, "logo_url": ""},
                ],
            },
            {
                "id": "craft:sold", "occurred_at": "2026-08-24T10:00:00Z",
                "direction": "craft", "cash_direction": "other", "market": "Crafting con esencia",
                "category": "crafting", "cards": [sold], "received_cards": [sold], "sent_cards": [],
                "craft_owned_by_me": False, "essence_spent": 1000, "craft_floor_eur": 9.87,
                "essence_breakdown": [],
            },
            {
                "id": "crafted-sale", "occurred_at": "2026-08-27T06:19:00Z",
                "direction": "sale", "cash_direction": "sale", "market": "Compra instantánea",
                "category": "laliga_inseason", "cards": [sold], "received_cards": [],
                "sent_cards": [sold], "gross_eur": 6.60, "net_eur": 6.27, "fee_eur": .33,
            },
        ])

        response = self.client.get(reverse("movements"), {"category": "crafting", "date_from": ""})

        self.assertEqual(response.context["total_rows"], 2)
        self.assertEqual(response.context["crafting_count"], 2)
        self.assertEqual(response.context["totals"]["craft_held"], 1)
        self.assertEqual(response.context["totals"]["craft_sold"], 1)
        self.assertContains(response, "Carta conservada")
        self.assertContains(response, "La sigues teniendo")
        self.assertContains(response, "Carta vendida")
        self.assertContains(response, "Compra instantánea")
        self.assertContains(response, "+6,27 €")
        self.assertContains(response, "500")
        self.assertContains(response, "LaLiga")
        self.assertContains(response, "Champions")
        self.assertContains(response, "12,34 €")
        self.assertContains(response, "9,87 €")
        self.assertNotContains(response, "1000 esencia")

    def test_cash_and_card_trade_shows_gross_net_and_commission(self):
        sivera = {"asset_id": "sivera-10", "player": "Sivera", "team": "D. Alavés", "rarity": "rare", "serial_number": 10}
        dituro = {"asset_id": "dituro-14", "player": "Matías Dituro", "team": "Elche CF", "rarity": "rare", "serial_number": 14}
        MovementSnapshot.objects.create(user=self.user, movements=[{
            "id": "swap", "occurred_at": "2026-08-19T11:02:00Z", "direction": "trade",
            "cash_direction": "sale", "market": "Intercambio + dinero", "category": "laliga_inseason",
            "cards": [sivera, dituro], "sent_cards": [sivera], "received_cards": [dituro],
            "gross_eur": 45, "net_eur": 42.75, "fee_eur": 2.25, "credits_eur": 0,
            "currency": "EUR", "eth": 0,
        }])

        response = self.client.get(reverse("movements"), {"category": "laliga_inseason"})

        self.assertContains(response, "Importe")
        self.assertContains(response, "45,00 €")
        self.assertContains(response, "42,75 €")
        self.assertContains(response, "−2,25 € comisión")

    def test_yangel_chain_is_one_row_and_summary_includes_later_card_sale(self):
        yangel = {
            "asset_id": "yangel-23", "player": "Yangel Herrera", "player_slug": "yangel-herrera",
            "team": "Girona FC", "rarity": "rare", "season_year": 2026, "in_season": True,
            "is_laliga": True, "serial_number": 23,
        }
        hugo = {
            "asset_id": "hugo-17", "player": "Hugo Cuenca", "player_slug": "hugo-cuenca",
            "team": "Genoa", "rarity": "rare", "season_year": 2026, "in_season": True,
            "is_laliga": False, "serial_number": 17,
        }
        ruben = {
            "asset_id": "ruben-110", "player": "Rubén Sánchez", "player_slug": "ruben-sanchez",
            "team": "Espanyol", "rarity": "limited", "season_year": 2026, "in_season": True,
            "is_laliga": True, "serial_number": 110,
        }
        MovementSnapshot.objects.create(user=self.user, source_version=17, movements=[
            {"id": "yangel-buy", "occurred_at": "2026-08-20T20:21:25Z", "direction": "purchase", "cash_direction": "purchase", "market": "Subasta", "category": "laliga_inseason", "cards": [yangel], "received_cards": [yangel], "sent_cards": [], "gross_eur": 20, "net_eur": 20},
            {"id": "yangel-trade", "occurred_at": "2026-08-20T21:44:44Z", "direction": "trade", "cash_direction": "sale", "market": "Intercambio + dinero", "category": "laliga_inseason", "cards": [yangel, hugo, ruben], "received_cards": [hugo, ruben], "sent_cards": [yangel], "gross_eur": 4.48, "net_eur": 4.26, "fee_eur": .22},
            {"id": "hugo-sale", "occurred_at": "2026-08-22T10:00:00Z", "direction": "sale", "cash_direction": "sale", "market": "Oferta pública", "category": "other", "cards": [hugo], "received_cards": [], "sent_cards": [hugo], "gross_eur": 3.2, "net_eur": 3.04, "fee_eur": .16},
            {"id": "unrelated", "occurred_at": "2026-08-21T10:00:00Z", "direction": "purchase", "cash_direction": "purchase", "market": "Subasta", "category": "other", "cards": [{"asset_id": "other", "player": "Otro jugador", "rarity": "limited"}], "received_cards": [{"asset_id": "other", "player": "Otro jugador", "rarity": "limited"}], "sent_cards": [], "gross_eur": 100, "net_eur": 100},
        ])

        response = self.client.get(reverse("movements"), {
            "category": "laliga_inseason", "date_from": "",
        })

        self.assertEqual(response.context["total_rows"], 1)
        self.assertContains(response, "Yangel Herrera")
        self.assertContains(response, "Hugo Cuenca")
        self.assertContains(response, "Rubén Sánchez")
        self.assertContains(response, "Ventas posteriores")
        self.assertContains(response, "+7,30 €")
        self.assertContains(response, "Balance actual")
        self.assertNotContains(response, "€ netos")
        self.assertNotContains(response, "Otro jugador")
        self.assertEqual(response.context["totals"]["purchases"], Decimal("20"))
        self.assertEqual(response.context["totals"]["trade_cash_in"], Decimal("4.26"))
        self.assertEqual(response.context["totals"]["sales_net"], Decimal("7.30"))
        self.assertEqual(response.context["totals"]["sales_inseason"], Decimal("7.30"))
        self.assertEqual(response.context["totals"]["sales_classic"], Decimal("0"))
        self.assertEqual(response.context["totals"]["balance"], Decimal("-12.70"))

        classic_only = self.client.get(reverse("movements"), {
            "category": "laliga_inseason", "seasonality": "classic", "date_from": "",
        })
        self.assertNotContains(classic_only, "Yangel Herrera")
        self.assertEqual(classic_only.context["total_rows"], 0)

    def test_trade_type_follows_the_card_bought_or_sold_not_the_payment_cards(self):
        juan = {
            "asset_id": "juan-is", "player": "Juan Iglesias", "rarity": "rare",
            "season_year": 2026, "in_season": True,
        }
        lejeune = {
            "asset_id": "lejeune-classic", "player": "Florian Lejeune", "rarity": "limited",
            "season_year": 2024, "in_season": False,
        }
        classic_target = {
            "asset_id": "classic-target", "player": "Objetivo Classic", "rarity": "rare",
            "season_year": 2023, "in_season": False,
        }
        inseason_payment = {
            "asset_id": "is-payment", "player": "Pago In-Season", "rarity": "limited",
            "season_year": 2026, "in_season": True,
        }
        MovementSnapshot.objects.create(user=self.user, source_version=17, movements=[
            {
                "id": "juan-sale", "occurred_at": "2026-08-23T10:00:00Z",
                "direction": "trade", "cash_direction": "sale", "market": "Intercambio + dinero",
                "category": "laliga_inseason", "cards": [juan, lejeune],
                "sent_cards": [juan], "received_cards": [lejeune],
                "gross_eur": 16.76, "net_eur": 15.92, "fee_eur": .84,
            },
            {
                "id": "classic-buy", "occurred_at": "2026-08-23T11:00:00Z",
                "direction": "trade", "cash_direction": "purchase", "market": "Intercambio + dinero",
                "category": "other", "cards": [classic_target, inseason_payment],
                "sent_cards": [inseason_payment], "received_cards": [classic_target],
                "gross_eur": 5, "net_eur": 5, "fee_eur": 0,
            },
        ])

        response = self.client.get(reverse("movements"), {"category": "all", "date_from": ""})
        self.assertEqual(response.context["totals"]["sales_inseason"], Decimal("15.92"))
        self.assertEqual(response.context["totals"]["sales_classic"], Decimal("0"))
        self.assertEqual(response.context["totals"]["purchases_inseason"], Decimal("0"))
        self.assertEqual(response.context["totals"]["purchases_classic"], Decimal("5"))

        analytics = self.client.get(reverse("movement_analytics"), {"date_from": "2026-08-12"})
        self.assertEqual(analytics.status_code, 200)
        by_type = {row["key"]: row for row in analytics.context["breakdown"]}
        self.assertEqual(by_type["inseason"]["received"], Decimal("15.92"))
        self.assertEqual(by_type["classic"]["spent"], Decimal("5"))
        self.assertEqual(analytics.context["timeline"][0]["balance"], Decimal("10.92"))
        self.assertContains(analytics, "Capital aún invertido")
        self.assertContains(analytics, "Beneficio realizado")

        classic_only = self.client.get(reverse("movements"), {
            "category": "all", "seasonality": "classic", "date_from": "",
        })
        self.assertNotContains(classic_only, "Juan Iglesias")
        self.assertContains(classic_only, "Objetivo Classic")

    def test_first_visit_enqueues_background_sync(self):
        response = self.client.get(reverse("movements"))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(MovementSyncJob.objects.filter(user=self.user, status="queued").exists())

    def test_old_provisional_snapshot_is_hidden_and_rebuilt(self):
        MovementSnapshot.objects.create(
            user=self.user, source_version=1,
            movements=[{"id": "live-bid", "category": "laliga_inseason", "cards": [{"player": "Puja abierta"}]}],
        )
        response = self.client.get(reverse("movements"))
        self.assertNotContains(response, "Puja abierta")
        self.assertContains(response, "Cargando tu historial")
        self.assertTrue(MovementSyncJob.objects.filter(user=self.user, status="queued").exists())


class OpportunityMarketTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="opportunity-user", password="test-pass")
        self.client.force_login(self.user)

    def test_robust_reference_rejects_extreme_sale_and_prioritizes_recent_data(self):
        summary = robust_sales_reference([
            {"eur": 10, "date": "2026-08-25T10:00:00Z"},
            {"eur": 11, "date": "2026-08-24T10:00:00Z"},
            {"eur": 12, "date": "2026-08-23T10:00:00Z"},
            {"eur": 11.5, "date": "2026-08-22T10:00:00Z"},
            {"eur": 95, "date": "2026-08-21T10:00:00Z"},
        ], now=datetime(2026, 8, 26, tzinfo=ZoneInfo("UTC")))

        self.assertLess(summary["value"], 13)
        self.assertEqual(len(summary["sales"]), 4)
        self.assertIn(summary["confidence"], {"medium", "high"})

    def test_only_completed_public_offers_are_comparable(self):
        self.assertEqual(
            _comparable_kind({"deal": {"__typename": "TokenOffer", "type": "SINGLE_BUY_OFFER"}}),
            ("public", "Oferta pública"),
        )
        self.assertEqual(_comparable_kind({"deal": {"__typename": "TokenAuction"}}), (None, None))
        self.assertEqual(_comparable_kind({"deal": {"__typename": "TokenPrimaryOffer"}}), (None, None))

    def test_floor_query_uses_only_one_player_root_field(self):
        query, variables = _floor_query({"player_slug": "player-one"})

        self.assertEqual(query.count("anyPlayer("), 1)
        self.assertEqual(query.count("anyCards("), 2)
        self.assertIn("gbpCents", query)
        self.assertIn("usdCents", query)
        self.assertEqual(variables, {"slug": "player-one"})

    def test_history_query_respects_sorare_twenty_item_limit(self):
        query, variables = _history_query(["player-one", "player-two"])

        self.assertNotIn("first: 30", query)
        self.assertEqual(query.count("first: 20"), 4)
        self.assertIn("gbpCents", query)
        self.assertIn("usdCents", query)
        self.assertEqual(variables["slug0"], "player-one")

    def test_sales_can_estimate_value_without_an_active_floor(self):
        rows, _ = build_opportunity_rows([{
            "player": "Jugador sin suelo", "player_slug": "jugador-sin-suelo",
            "limited": {"sales": [
                {"eur": 10, "date": "2026-08-25T10:00:00Z", "kind": "public", "label": "Oferta pública"},
                {"eur": 12, "date": "2026-08-24T10:00:00Z", "kind": "public", "label": "Oferta pública"},
            ]},
            "rare": {"sales": []},
        }])

        self.assertIsNone(rows[0]["limited"].get("floor"))
        self.assertEqual(rows[0]["limited"]["market_value"], rows[0]["limited"]["sales_reference"])
        self.assertIsNone(rows[0]["recommended_rarity"])

    def test_market_value_is_capped_by_floor_and_cross_rarity_detects_bargain(self):
        sales = lambda values: [
            {"eur": value, "date": f"2026-08-{20 + index:02d}T10:00:00Z", "kind": "public", "label": "Oferta pública"}
            for index, value in enumerate(values)
        ]
        players = [{
            "player": "Jugador ganga", "player_slug": "jugador-ganga",
            "limited": {"floor": 20, "sales": sales([18, 20, 19, 21, 20])},
            "rare": {"floor": 38, "sales": sales([70, 75, 72, 74, 71])},
        }]

        rows, metadata = build_opportunity_rows(players)

        self.assertEqual(rows[0]["limited"]["market_value"], 20)
        self.assertEqual(rows[0]["rare"]["market_value"], 38)
        self.assertEqual(metadata["ratio_source"], "fallback")
        self.assertEqual(rows[0]["recommended_rarity"], "rare")
        self.assertGreater(rows[0]["discount_percent"], 20)

    def test_page_filters_cached_opportunities_without_calling_sorare(self):
        OpportunitySnapshot.objects.create(
            rows=[{
                "player": "Oportunidad Roja", "player_slug": "oportunidad-roja",
                "team": "Real Madrid", "position": "Forward", "recommended_rarity": "rare",
                "discount_percent": 31.5, "confidence": "high", "player_picture_url": "",
                "team_picture_url": "",
                "limited": {"floor": 5, "market_value": 5, "sales_reference": 6, "sales": [], "parity_reference": 5, "reference_value": 5},
                "rare": {"floor": 18, "market_value": 18, "sales_reference": 25, "sales": [], "parity_reference": 22.5, "reference_value": 24},
            }, {
                "player": "Sin señal", "player_slug": "sin-senal", "team": "Sevilla FC",
                "position": "Defender", "recommended_rarity": None, "discount_percent": 0,
                "confidence": "low", "limited": {}, "rare": {},
            }],
            metadata={"rare_limited_ratio": 4.4, "ratio_source": "learned", "ratio_sample": 20, "players_analyzed": 2, "active_listings": 3, "opportunities": 1},
        )

        response = self.client.get(reverse("opportunities"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["page_obj"].paginator.per_page, 50)
        self.assertContains(response, "Oportunidad Roja")
        self.assertContains(response, "Sin señal")
        self.assertContains(response, "Las subastas no se incluyen")
        self.assertContains(response, "compras instantáneas")
        self.assertNotContains(response, "Buscar jugador")
        self.assertNotContains(response, "Descuento mínimo</span>")
        self.assertNotContains(response, "Por página")
        self.assertNotContains(response, "Solo oportunidades")
        self.assertNotContains(response, "Universo")
        self.assertEqual(response.context["focus_rarity"], "rare")
        self.assertEqual(response.context["sort"], "discount")
        self.assertEqual(response.context["page_obj"][0]["player"], "Oportunidad Roja")
        self.assertContains(response, "Operar")
        self.assertContains(response, "Compra instantánea")
        self.assertContains(response, "Ofertas recibidas")
        self.assertContains(response, "Configuración")
        self.assertContains(response, "Token de Sorare")

        rare_focus = self.client.get(reverse("opportunities"), {"focus": "rare"})
        content = rare_focus.content.decode()
        self.assertLess(content.index('class="rarity-rare is-focus"'), content.index('class="rarity-limited"'))

    def test_shields_filter_teams_and_focused_rarity_orders_its_floor(self):
        OpportunitySnapshot.objects.create(
            rows=[{
                "player": "Rare cara", "player_slug": "rare-cara", "team": "Real Madrid",
                "team_slug": "real-madrid-madrid", "position": "Forward",
                "recommended_rarity": None, "discount_percent": 0,
                "limited": {"floor": 2}, "rare": {"floor": 20},
            }, {
                "player": "Rare barata", "player_slug": "rare-barata", "team": "FC Barcelona",
                "team_slug": "barcelona-barcelona", "position": "Midfielder",
                "recommended_rarity": None, "discount_percent": 0,
                "limited": {"floor": 6}, "rare": {"floor": 10},
            }],
            metadata={"team_catalog": [
                {"slug": "real-madrid-madrid", "name": "Real Madrid"},
                {"slug": "barcelona-barcelona", "name": "FC Barcelona"},
            ]},
        )

        focused = self.client.get(reverse("opportunities"), {"focus": "rare", "sort": "floor"})
        self.assertEqual([row["player"] for row in focused.context["page_obj"]], ["Rare barata", "Rare cara"])

        filtered = self.client.get(reverse("opportunities"), {
            "focus": "rare", "teams": ["real-madrid-madrid"],
        })
        self.assertContains(filtered, "Rare cara")
        self.assertNotContains(filtered, "Rare barata")
        self.assertEqual(filtered.context["selected_team_slugs"], {"real-madrid-madrid"})
        self.assertContains(filtered, 'value="real-madrid-madrid" form="opportunityFilters" checked')
        self.assertNotContains(filtered, 'opportunity-all-teams is-active')

    def test_team_selector_uses_club_shields_and_accessible_names(self):
        OpportunitySnapshot.objects.create(
            rows=[{
                "player": "Jugador", "player_slug": "jugador", "team": "Real Club Deportivo de La Coruña",
                "team_slug": "deportivo-la-coruna-a-coruna", "team_picture_url": "",
                "position": "Forward", "recommended_rarity": None, "discount_percent": 0,
                "confidence": "low", "limited": {}, "rare": {},
            }],
            metadata={"team_catalog": [{
                "slug": "deportivo-la-coruna-a-coruna", "name": "Real Club Deportivo de La Coruña",
            }]},
        )

        response = self.client.get(reverse("opportunities"))

        self.assertContains(response, "dashboard/deportivo-coruna-2026.png")
        self.assertContains(response, 'title="Real Club Deportivo de La Coruña"')
        self.assertContains(response, 'name="teams" value="deportivo-la-coruna-a-coruna"')
        self.assertContains(response, 'id="showAllTeams"')
        self.assertContains(response, 'opportunity-all-teams is-active')
        self.assertNotContains(response, "Seleccionar todos")

    @patch("web_services.opportunity_market.collect_opportunity_market")
    def test_worker_persists_snapshot_and_finishes_job(self, collect):
        collect.return_value = {
            "rows": [{"player": "Prueba"}],
            "metadata": {"players_analyzed": 1, "opportunities": 1},
        }
        job = OpportunityRefreshJob.objects.create(user=self.user, target_team_slugs=["real-madrid-madrid"])

        processed = process_next_opportunity_refresh()

        job.refresh_from_db()
        self.assertEqual(processed.pk, job.pk)
        self.assertEqual(job.status, OpportunityRefreshJob.Status.SUCCEEDED)
        self.assertEqual(job.player_count, 1)
        self.assertEqual(OpportunitySnapshot.objects.get().rows[0]["player"], "Prueba")
        self.assertEqual(collect.call_args.kwargs["team_slugs"], ["real-madrid-madrid"])

    def test_first_visit_waits_for_team_selection(self):
        response = self.client.get(reverse("opportunities"))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(OpportunityRefreshJob.objects.filter(status="queued").exists())
        self.assertContains(response, "Elige por dónde empezar")

    def test_refresh_can_be_enqueued_for_selected_teams(self):
        response = self.client.post(
            reverse("enqueue_opportunity_refresh"),
            data=json.dumps({"teams": ["real-madrid-madrid", "barcelona-barcelona"]}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 202)
        job = OpportunityRefreshJob.objects.get(pk=response.json()["job_id"])
        self.assertEqual(job.target_team_slugs, ["real-madrid-madrid", "barcelona-barcelona"])

    @patch("web_services.opportunity_market.collect_opportunity_market")
    def test_selected_team_refresh_preserves_other_teams(self, collect):
        OpportunitySnapshot.objects.create(rows=[
            {"player": "Antiguo Madrid", "player_slug": "old-madrid", "team_slug": "real-madrid-madrid", "limited": {}, "rare": {}},
            {"player": "Jugador Barça", "player_slug": "barca-player", "team_slug": "barcelona-barcelona", "limited": {}, "rare": {}},
        ])
        collect.return_value = {
            "rows": [{"player": "Nuevo Madrid", "player_slug": "new-madrid", "team_slug": "real-madrid-madrid", "limited": {}, "rare": {}}],
            "metadata": {
                "players_analyzed": 1, "opportunities": 0,
                "refreshed_team_slugs": ["real-madrid-madrid"],
                "team_catalog": [
                    {"slug": "real-madrid-madrid", "name": "Real Madrid"},
                    {"slug": "barcelona-barcelona", "name": "FC Barcelona"},
                ],
            },
        }
        OpportunityRefreshJob.objects.create(user=self.user, target_team_slugs=["real-madrid-madrid"])

        process_next_opportunity_refresh()

        players = {row["player"] for row in OpportunitySnapshot.objects.get().rows}
        self.assertEqual(players, {"Nuevo Madrid", "Jugador Barça"})
