from __future__ import annotations

import json
import re
import secrets
import sys
import uuid
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from io import BytesIO
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from django.views.decorators.csrf import csrf_exempt
from django.http import Http404, HttpResponse, JsonResponse

from django.contrib import messages
from django.core.cache import cache
from django.core.paginator import Paginator
from django.db import transaction
from django.http import FileResponse
from django.shortcuts import redirect, render
from django.templatetags.static import static
from django.utils import timezone
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from web_services.config_files import SorarePaths, load_telegram_alert_payload, save_telegram_alert_payload
from web_services.process_runner import BidRequest, run_auction_value_alert, run_bid_scheduler, run_market_listing_alert, run_telegram_alert
from web_services.card_valuation import card_ledger, ledger_counts, ledger_value
from web_services.movement_history import build_crafting_history, build_trade_cycles, competition_rarities_from_market
from web_services.sales_inventory import collection_display_name
from .forms import BatchBidForm, BatchDelistForm, BatchSaleForm, BidScheduleForm, InlineBidForm, TelegramSettingsForm
from .models import (
    MovementShareLink,
    AuctionFilterPreset, AuctionRefreshJob, BidBatchItem, BidBatchJob, FavoritePlayer,
    DelistBatchItem, DelistBatchJob,
    InstantPurchaseRefreshJob, InstantPurchaseSnapshot, MovementSnapshot, MovementSyncJob,
    PublicRewardSnapshot, PublicRewardSyncJob,
    CardValuationJob, OpportunityRefreshJob, OpportunitySnapshot, SaleBatchItem, SaleBatchJob, SaleProposalJob,
    LineupInventory, LineupRefreshJob, SalesInventory, SalesRefreshJob,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
PATHS = SorarePaths(repo_root=REPO_ROOT)
SALES_SELECTED_RARITY_SESSION_KEY = "sales_selected_rarity"
PUBLIC_REWARD_MANAGER_SLUG = "blasco93"
DEFAULT_MOVEMENT_START_DATE = date(2026, 8, 12)

# Añadir el directorio src al path para importar listar_subastas
sys.path.insert(0, str(REPO_ROOT / 'src'))

from web_services import token_service  # noqa: E402  (requiere src en sys.path)
from web_services.lineup_assistant import attach_odds, fetch_lineup_cards, load_odds, normalize, propose_lineups  # noqa: E402


def healthz(_request):
    """Sonda interna para systemd/deploy; no consulta ni expone la cuenta."""
    return HttpResponse("ok", content_type="text/plain")


def _to_bool_text(value: bool) -> str:
    return "true" if value else "false"


def index(request):
    cards = [
        {
            "title": "Alertas Telegram",
            "icon": "fas fa-bell",
            "description": "Configura players, umbrales y ejecuta alertas sin tocar archivos.",
            "url": "telegram_alerts",
            "status": "Disponible",
        },
        {
            "title": "Programar Puja",
            "icon": "fas fa-gavel",
            "description": "Lanza pujas now, sniper o por hora con formulario guiado.",
            "url": "bid_scheduler",
            "status": "Disponible",
        },
        {
            "title": "Exportar Cartas",
            "icon": "fas fa-tag",
            "description": "Exporta por rareza, edita precios y procesa ventas desde la web.",
            "url": "sales_workbench",
            "status": "Disponible",
        },
        {
            "title": "Subastas La Liga",
            "icon": "fas fa-gavel",
            "description": "Visualiza las subastas activas de La Liga en tiempo real.",
            "url": "auctions_list",
            "status": "Disponible",
        },
        {
            "title": "Oportunidades",
            "icon": "fas fa-gem",
            "description": "Compara suelos y ventas reales Limited/Rare para detectar desajustes de precio.",
            "url": "opportunities",
            "status": "Disponible",
        },
        {
            "title": "Compras instantáneas",
            "icon": "fas fa-cart-shopping",
            "description": "Compara las Rare In-Season a la venta con su mercado y sus referencias Limited.",
            "url": "instant_purchases",
            "status": "Disponible",
        },
        {
            "title": "Ofertas Recibidas",
            "icon": "fas fa-envelope-open-text",
            "description": "Consulta las ofertas pendientes que has recibido por tus cartas.",
            "url": "offers_received",
            "status": "Disponible",
        },
        {
            "title": "Movimientos",
            "icon": "fas fa-chart-pie",
            "description": "Analiza compras, ventas, comisiones y recompensas de tu cuenta.",
            "url": "movements",
            "status": "Disponible",
        },
        {
            "title": "Renovar Token",
            "icon": "fas fa-key",
            "description": "Renueva el JWT con tu MFA cuando caduque, sin tocar archivos.",
            "url": "refresh_token",
            "status": "Disponible",
        },
        {
            "title": "Lineup Helper",
            "icon": "fas fa-users",
            "description": "Prepara cuatro alineaciones In-Season con medias y cuotas.",
            "url": "lineup_helper",
            "status": "Disponible",
        },
    ]
    return render(request, "dashboard/index.html", {"cards": cards})


def lineup_helper(request):
    inventory, _ = LineupInventory.objects.get_or_create(user=request.user)
    # Limpia instantáneamente fotografías anteriores a este filtro: no deben
    # reaparecer Common/Limited aunque el usuario aún no haya refrescado.
    cards = [
        # Estar en una alineación de Sorare no impide valorarla en esta
        # herramienta: aquí sólo se preparan opciones, no se envía ninguna.
        {**card, "is_in_season": card.get("is_in_season") is True, "in_lineup": False}
        for card in (inventory.cards or [])
        if (
            str(card.get("rarity") or "").casefold() == "rare"
            and card.get("is_laliga") is True
        )
    ]
    proposal = None
    starter_min = 0
    lineup_count = 4

    if request.method == "POST":
        action = request.POST.get("action")
        try:
            starter_min = min(max(int(request.POST.get("starter_min") or 0), 0), 100)
        except ValueError:
            starter_min = 0
        try:
            lineup_count = min(max(int(request.POST.get("lineup_count") or 4), 1), 4)
        except ValueError:
            lineup_count = 4
        if action != "refresh":
            candidate_ids = {
                value.strip() for value in str(request.POST.get("candidate_asset_ids", "")).split(",") if value.strip()
            }
            # Combinaciones que deben ir juntas: "id+id;id+id" (sólo candidatas).
            combo_of = {}
            for group in str(request.POST.get("combos", "")).split(";"):
                members = [value.strip() for value in group.split("+") if value.strip() in candidate_ids]
                if len(members) > 1:
                    number = len(set(combo_of.values())) + 1
                    combo_of.update({member: number for member in members})
            fixed_ids = {
                value.strip() for value in str(request.POST.get("fixed", "")).split(",") if value.strip() in candidate_ids
            }
            updated = []
            for card in cards:
                asset_id = str(card.get("asset_id") or "")
                card["candidate"] = asset_id in candidate_ids
                card["fixed"] = asset_id in fixed_ids
                if asset_id in combo_of:
                    card["combo"] = combo_of[asset_id]
                else:
                    card.pop("combo", None)
                updated.append(card)
            cards = updated
            inventory.cards = cards
            inventory.save(update_fields=("cards",))
            if action == "generate":
                # El filtro de titularidad también limita las cartas que entran
                # en la propuesta; sin % publicado no se pueden garantizar.
                pool = [
                    card for card in cards
                    if not starter_min or (card.get("starter_percent") is not None and card["starter_percent"] >= starter_min)
                ]
                proposal = propose_lineups(pool, count=lineup_count)
                # Candidatas que no entran en ninguna alineación, con el motivo.
                used = {str(card.get("asset_id")) for lineup in proposal["lineups"] for card in lineup["cards"]}
                pool_ids = {str(card.get("asset_id")) for card in pool}
                left_out = []
                for card in cards:
                    if not card.get("candidate") or str(card.get("asset_id")) in used:
                        continue
                    if str(card.get("asset_id")) not in pool_ids:
                        reason = f"Titularidad < {starter_min}%"
                    elif card.get("average") is None:
                        reason = "Sin media"
                    elif not card.get("position"):
                        reason = "Sin posición"
                    elif card.get("fixed"):
                        reason = "Fija, pero no cabe"
                    elif card.get("combo"):
                        reason = "Su combinación no cabe"
                    else:
                        reason = "No cabe"
                    left_out.append({**card, "left_reason": reason})
                left_out.sort(key=lambda card: -float(card.get("average") or 0))
                proposal["left_out"] = left_out
                if len(proposal["lineups"]) < lineup_count:
                    messages.warning(request, f"No se han podido completar {lineup_count} alineaciones con las cartas y medias seleccionadas.")
                else:
                    messages.success(request, f"Propuesta de {lineup_count} alineaciones actualizada.")
            elif action == "clear":
                messages.success(request, "Candidatas eliminadas.")
            else:
                messages.success(request, "Candidatos guardados.")

    position_sort = {"GK": 0, "DEF": 1, "MID": 2, "FWD": 3}
    cards = sorted(cards, key=lambda card: (position_sort.get(card.get("position"), 9), str(card.get("player") or "").casefold()))
    summary = {
        "total": sum(card.get("is_in_season") is True for card in cards),
        "with_average": sum(float(card.get("average") or 0) > 0 for card in cards),
        "in_lineup": sum(bool(card.get("in_lineup")) for card in cards),
        "selected": sum(bool(card.get("candidate")) for card in cards),
    }
    candidate_groups = {position: [] for position in position_sort}
    for card in cards:
        if card.get("candidate") and card.get("position") in candidate_groups:
            candidate_groups[card["position"]].append(card)
    team_pictures = {
        str(card.get("team") or ""): str(card.get("team_picture_url") or "")
        for card in cards if card.get("team")
    }
    # Las cartas propias no cubren necesariamente los 20 equipos. Reutilizamos
    # el catálogo del mercado para no perder el escudo del rival (por ejemplo,
    # si no tienes ninguna carta del Alavés).
    opportunity_snapshot = OpportunitySnapshot.objects.filter(market_key="laliga-2026").first()
    for catalog_team in _opportunity_team_catalog(opportunity_snapshot):
        name = str(catalog_team.get("name") or "")
        picture = str(catalog_team.get("picture_url") or "")
        if name and picture:
            team_pictures.setdefault(name, picture)
    normalized_team_pictures = {
        normalize(team): picture for team, picture in team_pictures.items() if picture
    }

    def team_picture(team_name):
        if team_name in team_pictures:
            return team_pictures[team_name]
        target = normalize(team_name)
        if target in normalized_team_pictures:
            return normalized_team_pictures[target]
        # The odds provider sometimes uses just "Alavés" while Sorare keeps
        # "Deportivo Alavés". A contained normalized name is safe here because
        # we are resolving only the 20 clubs of a single matchday.
        for name, picture in normalized_team_pictures.items():
            if target and (target in name or name in target):
                return picture
        # "Celta Vigo" (cuotas) frente a "RC Celta" (Sorare) no se contienen:
        # usamos los mismos alias que el cruce de cuotas.
        try:
            from lineup_helper import _match_odds_team

            alias = _match_odds_team(team_name, list(team_pictures))
        except Exception:
            alias = None
        return team_pictures.get(alias, "") if alias else ""

    matches = []
    spanish_weekdays = ("lun", "mar", "mié", "jue", "vie", "sáb", "dom")
    for match in inventory.matches or []:
        row = dict(match)
        home_probability = float(row.get("home_prob") or 0)
        away_probability = float(row.get("away_prob") or 0)
        row.update({
            "home_percent": round(home_probability * 100),
            "away_percent": round(away_probability * 100),
            "home_favorite": home_probability > away_probability,
            "away_favorite": away_probability > home_probability,
            "home_picture_url": team_picture(str(row.get("home") or "")),
            "away_picture_url": team_picture(str(row.get("away") or "")),
        })
        try:
            kickoff = datetime.fromisoformat(str(row.get("commence") or "").replace("Z", "+00:00")).astimezone(ZoneInfo("Europe/Madrid"))
            row["kickoff_label"] = f"{spanish_weekdays[kickoff.weekday()]} {kickoff.day} · {kickoff:%H:%M}"
        except (ValueError, TypeError):
            row["kickoff_label"] = ""
        matches.append(row)
    return render(request, "dashboard/lineup_helper.html", {
        "inventory": inventory,
        "cards": cards,
        "proposal": proposal,
        "starter_min": starter_min,
        "starter_steps": range(10, 101, 10),
        "summary": summary,
        "candidate_groups": candidate_groups,
        "matches": matches,
        "position_lanes": (("GK", "POR"), ("DEF", "DEF"), ("MID", "MED"), ("FWD", "DEL"), ("CLASSIC", "Classic")),
        "active_refresh": LineupRefreshJob.objects.filter(
            user=request.user, status__in=(LineupRefreshJob.Status.QUEUED, LineupRefreshJob.Status.RUNNING),
        ).order_by("-created_at").first(),
    })


@require_POST
def enqueue_lineup_refresh(request):
    active = LineupRefreshJob.objects.filter(
        user=request.user, status__in=(LineupRefreshJob.Status.QUEUED, LineupRefreshJob.Status.RUNNING),
    ).order_by("-created_at").first()
    job = active or LineupRefreshJob.objects.create(user=request.user, progress_label="En cola para consultar tus cartas")
    return JsonResponse({"job_id": job.id, "status": job.status}, status=202)


@require_GET
def lineup_refresh_status(request):
    jobs = LineupRefreshJob.objects.filter(user=request.user).order_by("-created_at")[:5]
    return JsonResponse({"jobs": [{
        "id": job.id,
        "status": job.status,
        "processed_count": job.processed_count,
        "total_count": job.total_count,
        "card_count": job.card_count,
        "progress_label": job.progress_label,
        "error": job.error,
    } for job in jobs]})


def _opportunity_team_catalog(snapshot=None, latest_job=None):
    picture_overrides = {
        "deportivo-la-coruna-a-coruna": static("dashboard/deportivo-coruna-2026.png"),
    }
    by_slug = {}

    def merge(team):
        slug = str(team.get("slug") or "").strip()
        name = str(team.get("name") or "").strip()
        if not slug or not name:
            return
        current = by_slug.setdefault(slug, {
            "slug": slug, "name": name, "picture_url": picture_overrides.get(slug, ""),
        })
        current["name"] = name
        if slug in picture_overrides:
            current["picture_url"] = picture_overrides[slug]
        else:
            current["picture_url"] = team.get("picture_url") or current["picture_url"]

    for team in ((snapshot.metadata if snapshot else {}) or {}).get("team_catalog") or []:
        merge(team)
    if latest_job:
        for team in latest_job.team_catalog or []:
            merge(team)
    for row in (snapshot.rows if snapshot else []) or []:
        merge({
            "slug": row.get("team_slug"), "name": row.get("team"),
            "picture_url": row.get("team_picture_url"),
        })
    try:
        import listar_subastas

        cached_rows = (listar_subastas.load_auction_cache() or {}).get("auctions") or []
        for row in cached_rows:
            merge({
                "slug": row.get("team_slug"), "name": row.get("team"),
                "picture_url": row.get("team_picture_url"),
            })
    except Exception:
        pass
    catalog = list(by_slug.values())
    return sorted(
        [team for team in catalog if team.get("slug") and team.get("name")],
        key=lambda team: str(team.get("name") or "").casefold(),
    )


def opportunities(request):
    snapshot = OpportunitySnapshot.objects.filter(market_key="laliga-2026", source_version=1).first()
    latest_refresh = OpportunityRefreshJob.objects.order_by("-created_at").first()
    active_refresh = OpportunityRefreshJob.objects.filter(
        status__in=(OpportunityRefreshJob.Status.QUEUED, OpportunityRefreshJob.Status.RUNNING),
    ).order_by("-created_at").first()

    all_rows = list(snapshot.rows if snapshot else [])
    team_catalog = _opportunity_team_catalog(snapshot, latest_refresh)
    known_team_slugs = {team["slug"] for team in team_catalog}
    selected_team_slugs = list(dict.fromkeys(
        slug for slug in request.GET.getlist("teams")
        if slug in known_team_slugs
    ))
    selected_team_set = set(selected_team_slugs)
    position_filter = request.GET.get("position", "").strip()
    focus_rarity = request.GET.get("focus", "rare").strip().lower()
    focus_rarity = focus_rarity if focus_rarity in {"limited", "rare"} else "rare"

    rows = []
    for row in all_rows:
        if selected_team_set and row.get("team_slug") not in selected_team_set:
            continue
        if position_filter and row.get("position") != position_filter:
            continue
        rows.append(row)

    sort = request.GET.get("sort", "discount")
    sort = sort if sort in {"floor", "discount", "player"} else "discount"
    if sort == "player":
        rows.sort(key=lambda row: str(row.get("player") or "").casefold())
    elif sort == "floor":
        rows.sort(key=lambda row: (
            float((row.get(focus_rarity) or {}).get("floor") or 10**9),
            str(row.get("player") or "").casefold(),
        ))
    else:
        rows.sort(key=lambda row: (
            row.get("recommended_rarity") == focus_rarity,
            float(row.get("discount_percent") or 0),
        ), reverse=True)
    per_page = 50
    page_obj = Paginator(rows, per_page).get_page(request.GET.get("page", 1))
    pagination_params = request.GET.copy()
    pagination_params.pop("page", None)
    metadata = snapshot.metadata if snapshot else {}
    return render(request, "dashboard/opportunities.html", {
        "snapshot": snapshot,
        "metadata": metadata,
        "active_refresh": active_refresh,
        "refresh_team_catalog": team_catalog,
        "selected_team_slugs": selected_team_set,
        "refresh_all_teams": not selected_team_set or selected_team_set == known_team_slugs,
        "refreshed_team_slugs": set(metadata.get("refreshed_team_slugs") or []),
        "team_updated_at": metadata.get("team_updated_at") or {},
        "page_obj": page_obj,
        "total_market_rows": len(all_rows),
        "filtered_count": len(rows),
        "available_positions": sorted({row.get("position") for row in all_rows if row.get("position")}),
        "selected_position": position_filter,
        "focus_rarity": focus_rarity,
        "sort": sort,
        "per_page": per_page,
        "pagination_query": pagination_params.urlencode(),
    })


@require_POST
def enqueue_opportunity_refresh(request):
    active = OpportunityRefreshJob.objects.filter(
        status__in=(OpportunityRefreshJob.Status.QUEUED, OpportunityRefreshJob.Status.RUNNING),
    ).order_by("-created_at").first()
    if active:
        return JsonResponse({"job_id": active.id, "status": active.status}, status=202)
    try:
        payload = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "Selección de equipos no válida"}, status=400)
    raw_team_slugs = payload.get("teams") or []
    if not isinstance(raw_team_slugs, list):
        return JsonResponse({"error": "Selección de equipos no válida"}, status=400)
    team_slugs = list(dict.fromkeys(str(slug).strip() for slug in raw_team_slugs if str(slug).strip()))
    if len(team_slugs) > 20 or any(not re.fullmatch(r"[a-z0-9-]{1,180}", slug) for slug in team_slugs):
        return JsonResponse({"error": "Selección de equipos no válida"}, status=400)
    known_catalog = _opportunity_team_catalog(
        OpportunitySnapshot.objects.filter(market_key="laliga-2026").first(),
        OpportunityRefreshJob.objects.order_by("-created_at").first(),
    )
    known_slugs = {team["slug"] for team in known_catalog}
    if known_slugs and set(team_slugs).difference(known_slugs):
        return JsonResponse({"error": "Alguno de los equipos ya no pertenece a LaLiga"}, status=400)
    job = OpportunityRefreshJob.objects.create(user=request.user, target_team_slugs=team_slugs)
    return JsonResponse({"job_id": job.id, "status": job.status, "teams": team_slugs}, status=202)


@require_GET
def opportunity_refresh_status(request):
    jobs = OpportunityRefreshJob.objects.order_by("-created_at")[:5]
    return JsonResponse({"jobs": [{
        "id": job.id,
        "status": job.status,
        "processed_count": job.processed_count,
        "total_count": job.total_count,
        "percent": round(job.processed_count / job.total_count * 100) if job.total_count else 0,
        "player_count": job.player_count,
        "opportunity_count": job.opportunity_count,
        "target_team_slugs": job.target_team_slugs,
        "team_catalog": job.team_catalog,
        "progress_label": job.progress_label,
        "error": job.error,
    } for job in jobs]})


def instant_purchases(request):
    snapshot = InstantPurchaseSnapshot.objects.filter(
        market_key="laliga-rare-2026", source_version=2,
    ).first()
    latest_refresh = InstantPurchaseRefreshJob.objects.order_by("-created_at").first()
    active_refresh = InstantPurchaseRefreshJob.objects.filter(
        status__in=(InstantPurchaseRefreshJob.Status.QUEUED, InstantPurchaseRefreshJob.Status.RUNNING),
    ).order_by("-created_at").first()
    all_rows = list(snapshot.rows if snapshot else [])
    player_filter = request.GET.get("player", "").strip().casefold()
    team_filter = request.GET.get("team", "").strip()
    position_filter = request.GET.get("position", "").strip()
    favorable_only = request.GET.get("favorable_only") == "1"
    confidence_filter = request.GET.get("confidence", "").strip()
    rows = [
        row for row in all_rows
        if (not player_filter or player_filter in str(row.get("player") or "").casefold())
        and (not team_filter or row.get("team") == team_filter)
        and (not position_filter or row.get("position") == position_filter)
        and (not favorable_only or row.get("is_favorable"))
        and (not confidence_filter or row.get("confidence") == confidence_filter)
    ]
    sort = request.GET.get("sort", "saving")
    if sort == "price":
        rows.sort(key=lambda row: float(row.get("price_eur") or 0))
    elif sort == "percent":
        rows.sort(key=lambda row: row.get("saving_percent") if row.get("saving_percent") is not None else -10**9, reverse=True)
    elif sort == "player":
        rows.sort(key=lambda row: str(row.get("player") or "").casefold())
    else:
        rows.sort(key=lambda row: row.get("saving_eur") if row.get("saving_eur") is not None else -10**9, reverse=True)
    page_obj = Paginator(rows, 50).get_page(request.GET.get("page", 1))
    pagination_params = request.GET.copy()
    pagination_params.pop("page", None)
    metadata = snapshot.metadata if snapshot else {}
    selected_refresh_team_slugs = set(active_refresh.target_team_slugs or []) if active_refresh else set()
    return render(request, "dashboard/instant_purchases.html", {
        "snapshot": snapshot,
        "metadata": metadata,
        "active_refresh": active_refresh,
        "refresh_team_catalog": _opportunity_team_catalog(snapshot, latest_refresh),
        "selected_refresh_team_slugs": selected_refresh_team_slugs,
        "refresh_all_teams": not selected_refresh_team_slugs,
        "refreshed_team_slugs": set(metadata.get("refreshed_team_slugs") or []),
        "page_obj": page_obj,
        "filtered_count": len(rows),
        "available_teams": sorted({row.get("team") for row in all_rows if row.get("team")}),
        "available_positions": sorted({row.get("position") for row in all_rows if row.get("position")}),
        "player_filter": request.GET.get("player", "").strip(),
        "selected_team": team_filter,
        "selected_position": position_filter,
        "favorable_only": favorable_only,
        "selected_confidence": confidence_filter,
        "sort": sort,
        "pagination_query": pagination_params.urlencode(),
    })


@require_POST
def enqueue_instant_purchase_refresh(request):
    active = InstantPurchaseRefreshJob.objects.filter(
        status__in=(InstantPurchaseRefreshJob.Status.QUEUED, InstantPurchaseRefreshJob.Status.RUNNING),
    ).order_by("-created_at").first()
    if active:
        return JsonResponse({"job_id": active.id, "status": active.status}, status=202)
    try:
        payload = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "Selección de equipos no válida"}, status=400)
    raw_team_slugs = payload.get("teams") or []
    if not isinstance(raw_team_slugs, list):
        return JsonResponse({"error": "Selección de equipos no válida"}, status=400)
    team_slugs = list(dict.fromkeys(str(slug).strip() for slug in raw_team_slugs if str(slug).strip()))
    if len(team_slugs) > 20 or any(not re.fullmatch(r"[a-z0-9-]{1,180}", slug) for slug in team_slugs):
        return JsonResponse({"error": "Selección de equipos no válida"}, status=400)
    job = InstantPurchaseRefreshJob.objects.create(user=request.user, target_team_slugs=team_slugs)
    return JsonResponse({"job_id": job.id, "status": job.status, "teams": team_slugs}, status=202)


@require_GET
def instant_purchase_refresh_status(request):
    jobs = InstantPurchaseRefreshJob.objects.order_by("-created_at")[:5]
    return JsonResponse({"jobs": [{
        "id": job.id,
        "status": job.status,
        "processed_count": job.processed_count,
        "total_count": job.total_count,
        "percent": round(job.processed_count / job.total_count * 100) if job.total_count else 0,
        "listing_count": job.listing_count,
        "favorable_count": job.favorable_count,
        "target_team_slugs": job.target_team_slugs,
        "progress_label": job.progress_label,
        "error": job.error,
    } for job in jobs]})


def _movement_datetime(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def _movement_main_cards(row):
    """Cartas que definen la naturaleza económica de una operación.

    En un intercambio, las cartas recibidas como contraprestación no cambian
    el tipo de la carta vendida, y viceversa.
    """
    cash_direction = row.get("cash_direction") or row.get("direction")
    if cash_direction == "sale":
        return row.get("sent_cards") or row.get("cards") or []
    if cash_direction == "purchase":
        return row.get("received_cards") or row.get("cards") or []
    return row.get("cards") or []


_REWARD_MARKET_NOISE = re.compile(
    r"^(GW\s*\d+|Jornada\s+\d+|Puesto\s+\d+|Recompensa( de jornada)?|Premio monetario)$",
    re.IGNORECASE,
)


REWARD_MODES = {"pro": "Pro", "arena": "Arena", "common": "Common", "other": "Otros"}


def _reward_mode(row):
    """Modo de juego del premio: Pro (tableros de niveles), Arena (jornada) u otros."""
    market = str(row.get("market") or "").strip()
    if row.get("essence_source") or market == "Promoción":
        return "other"
    if market.startswith("Modo Pro ·"):
        return "pro"
    if market.startswith("Hot Streaks"):
        return "common"
    if not market or market == "Premio monetario":
        return "other"
    return "arena"


def _reward_competition(row):
    """Competición del premio a partir de «GW22 · All Star – Rare · Puesto 1151»."""
    market = str(row.get("market") or "").strip()
    if market.startswith("Modo Pro ·"):
        return re.sub(r"\s*·\s*Nivel\s+\d+\s*$", "", market.removeprefix("Modo Pro ·")).strip()
    if market == "Premio monetario":
        return ""
    if market.startswith("Hot Streaks"):
        return "Hot Streaks"
    parts = [
        part.strip() for part in str(row.get("market") or "").split("·")
        if part.strip() and not _REWARD_MARKET_NOISE.match(part.strip())
    ]
    if not parts:
        return ""
    return re.split(r"\s+[–-]\s+", parts[0], maxsplit=1)[0].strip()


def _movement_seasonality(row):
    cards = _movement_main_cards(row)
    if cards and all(bool(card.get("in_season")) for card in cards):
        return "inseason"
    if cards and all(not bool(card.get("in_season")) for card in cards):
        return "classic"
    return "mixed"


def _requested_history_start(value, *, fallback=DEFAULT_MOVEMENT_START_DATE):
    try:
        parsed = date.fromisoformat(str(value or ""))
    except ValueError:
        return fallback
    if parsed < date(2018, 1, 1) or parsed > date.today():
        return fallback
    return parsed


def _purchase_price(row):
    """Precio completo de una compra: lo pagado más lo cubierto con créditos."""
    if row.get("list_price_eur") is not None:
        return Decimal(str(row.get("list_price_eur") or 0))
    return Decimal(str(row.get("gross_eur") or 0))


SALE_FEE_RATE = Decimal("0.05")


def _unvalued_note(value: dict | None) -> str:
    count = int((value or {}).get("unvalued") or 0) + int((value or {}).get("missing") or 0)
    return f"{count} sin valorar" if count else ""


def _result_waterfall(steps):
    """Pasos del resultado con su barra (inicio y ancho en % de la escala)."""
    running = Decimal("0")
    points = [running]
    rows = []
    for label, amount, icon, note in steps:
        start = running
        running += amount
        points.append(running)
        rows.append({"label": label, "amount": amount, "icon": icon, "note": note, "start": start, "end": running})
    low, high = min(points), max(points)
    span = (high - low) or Decimal("1")
    def pct(value):
        return float((value - low) * 100 / span)
    for row in rows:
        left, right = sorted((pct(row["start"]), pct(row["end"])))
        row.update({"left": round(left, 2), "width": round(max(right - left, 0.4), 2), "positive": row["amount"] >= 0})
    zero = pct(Decimal("0"))
    end_left, end_right = sorted((zero, pct(running)))
    rows.append({
        "label": "Resultado", "amount": running, "icon": "fa-equals", "note": "", "total": True,
        "left": round(end_left, 2), "width": round(max(end_right - end_left, 0.4), 2), "positive": running >= 0,
    })
    for row in rows:
        row["zero"] = round(zero, 2)
    return rows


def _card_valuation_payload(job):
    if not job:
        return None
    return {
        "id": job.id,
        "status": job.status,
        "processed_count": job.processed_count,
        "total_count": job.total_count,
        "percent": round(job.processed_count * 100 / job.total_count) if job.total_count else 0,
        "progress_label": job.progress_label,
        "error": job.error,
    }


def _valuation_manager(value) -> str:
    return PUBLIC_REWARD_MANAGER_SLUG if str(value or "") == PUBLIC_REWARD_MANAGER_SLUG else ""


@require_POST
def enqueue_card_valuation(request):
    manager_slug = _valuation_manager(request.POST.get("manager"))
    active = CardValuationJob.objects.filter(
        user=request.user,
        manager_slug=manager_slug,
        status__in=(CardValuationJob.Status.QUEUED, CardValuationJob.Status.RUNNING),
    ).first()
    job = active or CardValuationJob.objects.create(user=request.user, manager_slug=manager_slug)
    return JsonResponse(_card_valuation_payload(job), status=202)


@require_GET
def card_valuation_status(request):
    jobs = CardValuationJob.objects.filter(user=request.user, manager_slug=_valuation_manager(request.GET.get("manager")))
    job_id = str(request.GET.get("id", ""))
    job = jobs.filter(pk=job_id).first() if job_id.isdigit() else None
    job = job or jobs.order_by("-created_at").first()
    return JsonResponse({"job": _card_valuation_payload(job)})


def movements(request, shared=False):
    category = request.GET.get("category", "all")
    if category not in {"laliga_inseason", "trading", "crafting", "reward", "other", "all"}:
        category = "all"
    selected_manager = request.GET.get("manager", "me")
    if selected_manager not in {"me", PUBLIC_REWARD_MANAGER_SLUG}:
        selected_manager = "me"
    public_rewards = selected_manager == PUBLIC_REWARD_MANAGER_SLUG
    requested_date_from = request.GET.get("date_from")
    date_from = "2026-08-12" if requested_date_from is None else requested_date_from.strip()
    requested_start_date = _requested_history_start(date_from)

    if public_rewards:
        stored_snapshot = PublicRewardSnapshot.objects.filter(manager_slug=selected_manager).first()
        snapshot = stored_snapshot if stored_snapshot and stored_snapshot.source_version >= 6 else None
        active_sync = PublicRewardSyncJob.objects.filter(
            manager_slug=selected_manager,
            status__in=(PublicRewardSyncJob.Status.QUEUED, PublicRewardSyncJob.Status.RUNNING),
        ).order_by("-created_at").first()
        if not snapshot and not active_sync and not shared:
            active_sync = PublicRewardSyncJob.objects.create(
                user=request.user,
                manager_slug=selected_manager,
                requested_start_date=requested_start_date,
                progress_label="En cola para reconstruir el historial",
            )
        manager_nickname = snapshot.manager_nickname if snapshot else "Blasco93"
    else:
        stored_snapshot = MovementSnapshot.objects.filter(user=request.user).first()
        snapshot = stored_snapshot if stored_snapshot and stored_snapshot.source_version >= 17 else None
        active_sync = MovementSyncJob.objects.filter(
            user=request.user,
            status__in=(MovementSyncJob.Status.QUEUED, MovementSyncJob.Status.RUNNING),
        ).order_by("-created_at").first()
        if not snapshot and not active_sync and not shared:
            active_sync = MovementSyncJob.objects.create(
                user=request.user,
                requested_start_date=requested_start_date,
                progress_label="En cola para reconstruir el historial",
            )
        manager_nickname = "burguis"

    all_movements = list(snapshot.movements if snapshot else [])
    direction = request.GET.get("direction", "")
    if category in {"reward", "trading", "crafting"} or direction not in {"", "purchase", "sale", "trade"}:
        direction = ""
    allowed_rarities = {"limited", "rare", "super_rare", "unique"}
    rarity = request.GET.get("rarity", "")
    if rarity not in allowed_rarities:
        rarity = ""
    # En Recompensas la rareza es la de la competición y se pueden marcar varias.
    reward_rarities: list[str] = []
    if category == "reward":
        reward_rarities = list(dict.fromkeys(
            value for value in request.GET.getlist("rarity") if value in allowed_rarities | {"common"}
        ))
        rarity = ""
    reward_type = request.GET.get("reward_type", "")
    if category != "reward" or reward_type not in {"money", "essence", "card", "item"}:
        reward_type = ""
    competition = request.GET.get("competition", "").strip() if category == "reward" else ""
    modes = list(dict.fromkeys(
        value for value in request.GET.getlist("mode") if value in REWARD_MODES
    )) if category == "reward" else []
    seasonality = request.GET.get("seasonality", "")
    if category == "reward" or seasonality not in {"inseason", "classic"}:
        seasonality = ""
    date_to = request.GET.get("date_to", "").strip()
    history_start_date = snapshot.history_start_date if snapshot else requested_start_date
    history_rebuild_needed = bool(
        snapshot and date_from and requested_start_date < history_start_date
    )

    prepared_rows = []
    rarities = set()
    for raw in all_movements:
        row = dict(raw)
        cards = row.get("cards") or []
        rarities.update(card.get("rarity") for card in cards if card.get("rarity") in allowed_rarities)
        essence = row.get("essence") or []
        rarities.update(item.get("rarity") for item in essence if item.get("rarity") in allowed_rarities)
        if row.get("direction") == "reward":
            row["reward_type"] = row.get("reward_type") or (
                "money" if row.get("gross_eur") or row.get("eth")
                else "essence" if row.get("essence_quantity")
                else "card" if cards
                else ""
            )
            row["reward_rarity"] = row.get("reward_rarity") or (
                str((essence[0] if essence else {}).get("rarity") or "")
                or str((cards[0] if cards else {}).get("rarity") or "")
            )
            row["reward_competition"] = _reward_competition(row)
            row["reward_mode"] = _reward_mode(row)
            if "competition_rarities" not in row:
                row["competition_rarities"] = (
                    [] if row.get("reward_mode") == "other"
                    else competition_rarities_from_market(row.get("market") or "")
                )
        occurred_at = _movement_datetime(row.get("occurred_at"))
        row["occurred_at_dt"] = occurred_at
        prepared_rows.append(row)

    crafting_by_id = {
        str(row.get("id") or ""): row
        for row in build_crafting_history(prepared_rows)
    }
    prepared_rows = [
        crafting_by_id.get(str(row.get("id") or ""), row)
        for row in prepared_rows
    ]
    # Rareza → modo → competición: cada desplegable solo ofrece lo que tiene premios
    # con lo elegido antes; lo que deja de pertenecer se descarta.
    def matches_reward_rarity(row):
        # Sin rareza concreta (p. ej. un tablero Pro de liga) encaja con cualquiera.
        competition_rarities = row.get("competition_rarities") or []
        return not reward_rarities or not competition_rarities or bool(set(competition_rarities) & set(reward_rarities))

    def matches_reward_mode(row):
        return not modes or row.get("reward_mode") in modes

    reward_rows = [row for row in prepared_rows if row.get("direction") == "reward"]
    available_reward_rarities = [
        value for value in ("common", "limited", "rare", "super_rare", "unique")
        if any(value in (row.get("competition_rarities") or []) for row in reward_rows)
    ]
    rarity_rewards = [row for row in reward_rows if matches_reward_rarity(row)]
    available_modes = [
        (key, label) for key, label in REWARD_MODES.items()
        if any(row.get("reward_mode") == key for row in rarity_rewards)
    ]
    modes = [value for value in modes if value in {key for key, _label in available_modes}]
    available_competitions = sorted(
        {
            row.get("reward_competition") for row in rarity_rewards
            if row.get("reward_competition") and matches_reward_mode(row)
        },
        key=str.casefold,
    )
    if competition not in available_competitions:
        competition = ""

    def in_selected_window(row):
        occurred_at = row.get("occurred_at_dt")
        local_occurred_at = occurred_at.astimezone(ZoneInfo("Europe/Madrid")) if occurred_at else None
        iso_date = local_occurred_at.date().isoformat() if local_occurred_at else ""
        if date_from and iso_date < date_from:
            return False
        if date_to and iso_date > date_to:
            return False
        return True

    # El inicio del intervalo es el estado de partida: una adquisición anterior
    # no debe arrastrar su coste ni formar un ciclo con movimientos posteriores.
    cycle_source_rows = [row for row in prepared_rows if in_selected_window(row)]

    rows = []
    for row in prepared_rows:
        cards = row.get("cards") or []
        main_cards = _movement_main_cards(row)
        essence = row.get("essence") or []
        occurred_at = row.get("occurred_at_dt")
        if category == "all" and row.get("category") in {"reward", "crafting", "essence_spent"}:
            continue
        if row.get("category") == "essence_spent":
            continue
        if category == "trading":
            continue
        if category != "all" and row.get("category") != category:
            continue
        if direction and row.get("direction") != direction and row.get("cash_direction") != direction:
            continue
        if reward_type and row.get("reward_type") != reward_type:
            continue
        if row.get("direction") == "reward" and not (matches_reward_mode(row) and matches_reward_rarity(row)):
            continue
        if competition and row.get("reward_competition") != competition:
            continue
        if rarity and not (
            any(card.get("rarity") == rarity for card in main_cards)
            or any(item.get("rarity") == rarity for item in essence)
        ):
            continue
        if seasonality == "inseason" and _movement_seasonality(row) != "inseason":
            continue
        if seasonality == "classic" and _movement_seasonality(row) != "classic":
            continue
        if not in_selected_window(row):
            continue
        rows.append(row)

    cycles = []
    if not direction and category not in {"reward", "crafting"}:
        for cycle in build_trade_cycles(cycle_source_rows):
            cycle_cards = [cycle.get("purchase_card") or {}, cycle.get("sale_card") or {}] + [
                part.get("sale_card") or {} for part in cycle.get("joint_parts") or []
            ]
            cycle_at = _movement_datetime(cycle.get("occurred_at"))
            if category not in {"all", "trading"} and cycle.get("category") != category:
                continue
            if rarity and not any(card.get("rarity") == rarity for card in cycle_cards):
                continue
            principal_card = cycle.get("sale_card") or cycle.get("purchase_card") or {}
            if seasonality == "inseason" and not bool(principal_card.get("in_season")):
                continue
            if seasonality == "classic" and bool(principal_card.get("in_season")):
                continue
            local_cycle_at = cycle_at.astimezone(ZoneInfo("Europe/Madrid")) if cycle_at else None
            cycle_date = local_cycle_at.date().isoformat() if local_cycle_at else ""
            if date_from and cycle_date < date_from:
                continue
            if date_to and cycle_date > date_to:
                continue
            cycles.append(cycle)

    consumed_movement_ids = set()
    for cycle in cycles:
        cycle["row_type"] = "cycle"
        cycle["purchase_at_dt"] = _movement_datetime(cycle.get("purchase_at"))
        for part in cycle.get("joint_parts") or []:
            part["purchase_at_dt"] = _movement_datetime(part.get("purchase_at"))
        cycle["sale_at_dt"] = _movement_datetime(cycle.get("sale_at"))
        cycle["occurred_at_dt"] = _movement_datetime(cycle.get("occurred_at"))
        consumed_movement_ids.update(str(value) for value in cycle.get("movement_ids") or [] if value)
    for row in rows:
        row["row_type"] = "craft" if row.get("category") == "crafting" else "movement"
        if row["row_type"] == "craft":
            row["sale_at_dt"] = _movement_datetime(row.get("sale_at"))

    display_rows = cycles + [
        row for row in rows
        if str(row.get("id") or "") not in consumed_movement_ids
    ]
    display_rows.sort(
        key=lambda row: row.get("occurred_at_dt") or datetime.min.replace(tzinfo=ZoneInfo("UTC")),
        reverse=True,
    )

    summary_rows_by_id = {str(row.get("id") or id(row)): row for row in rows}
    prepared_rows_by_id = {str(row.get("id") or ""): row for row in cycle_source_rows if row.get("id")}
    for movement_id in consumed_movement_ids:
        if movement_id in prepared_rows_by_id:
            summary_rows_by_id[movement_id] = prepared_rows_by_id[movement_id]
    summary_rows = list(summary_rows_by_id.values())

    purchases = [
        row for row in summary_rows
        if (row.get("cash_direction") or row.get("direction")) == "purchase"
        and row.get("direction") != "reward"
    ]
    sales = [
        row for row in summary_rows
        if (row.get("cash_direction") or row.get("direction")) == "sale"
    ]
    trades = [row for row in summary_rows if row.get("direction") == "trade"]
    rewards = [row for row in summary_rows if row.get("direction") == "reward"]
    crafts = [row for row in summary_rows if row.get("category") == "crafting"]
    trade_cash_in = sum(
        Decimal(str(row.get("net_eur") or 0)) for row in trades if row.get("cash_direction") == "sale"
    )
    trade_cash_out = sum(
        Decimal(str(row.get("net_eur") or 0)) for row in trades if row.get("cash_direction") == "purchase"
    )

    purchases_inseason = [row for row in purchases if _movement_seasonality(row) == "inseason"]
    purchases_classic = [row for row in purchases if _movement_seasonality(row) == "classic"]
    purchases_mixed = [row for row in purchases if _movement_seasonality(row) == "mixed"]
    sales_inseason = [row for row in sales if _movement_seasonality(row) == "inseason"]
    sales_classic = [row for row in sales if _movement_seasonality(row) == "classic"]
    sales_mixed = [row for row in sales if _movement_seasonality(row) == "mixed"]
    essence_totals = {"limited": 0, "rare": 0, "super_rare": 0}
    for reward in rewards:
        essence_items = reward.get("essence") or []
        if essence_items:
            for item in essence_items:
                item_rarity = str(item.get("rarity") or "")
                if item_rarity in essence_totals:
                    essence_totals[item_rarity] += int(item.get("quantity") or 0)
        elif reward.get("essence_quantity"):
            reward_rarity = str(reward.get("reward_rarity") or "")
            if reward_rarity in essence_totals:
                essence_totals[reward_rarity] += int(reward.get("essence_quantity") or 0)
    reward_money_in_window = sum(
        Decimal(str(row.get("gross_eur") or 0))
        for row in prepared_rows
        if row.get("direction") == "reward"
        and row.get("reward_type") == "money"
        and matches_reward_mode(row)
        and matches_reward_rarity(row)
        and (not competition or row.get("reward_competition") == competition)
        and in_selected_window(row)
        and (
            not rarity
            or row.get("reward_rarity") == rarity
            or any(card.get("rarity") == rarity for card in row.get("cards") or [])
        )
    )
    pending_trading_cards = {}
    for cycle in cycles:
        for card in cycle.get("pending_received_cards") or []:
            key = str(card.get("asset_id") or "") or "|".join((
                str(card.get("player_slug") or card.get("player") or ""),
                str(card.get("rarity") or ""),
                str(card.get("serial_number") or ""),
            ))
            pending_trading_cards[key] = card
    pending_trading_card_rows = sorted(
        pending_trading_cards.values(),
        key=lambda card: str(card.get("player") or "").casefold(),
    )
    pending_trading_value = sum(
        Decimal(str(card.get("market_floor_eur") or 0))
        for card in pending_trading_card_rows
    )
    pending_trading_unvalued = sum(
        card.get("market_floor_eur") is None
        for card in pending_trading_card_rows
    )
    essence_spent_other = {"limited": 0, "rare": 0, "super_rare": 0}
    for row in prepared_rows:
        if row.get("category") == "essence_spent" and in_selected_window(row):
            spent_rarity = str(row.get("essence_spent_rarity") or "")
            if spent_rarity in essence_spent_other:
                essence_spent_other[spent_rarity] += int(row.get("essence_spent") or 0)
    totals = {
        "essence_spent_other_limited": essence_spent_other["limited"],
        "essence_spent_other_rare": essence_spent_other["rare"],
        "essence_spent_other_super_rare": essence_spent_other["super_rare"],
        "essence_spent_other": sum(essence_spent_other.values()),
        "purchases": sum(_purchase_price(row) for row in purchases),
        "sales_gross": sum(Decimal(str(row.get("gross_eur") or 0)) for row in sales),
        "sales_net": sum(Decimal(str(row.get("net_eur") or 0)) for row in sales),
        "fees": sum(Decimal(str(row.get("fee_eur") or 0)) for row in summary_rows),
        "purchase_count": len(purchases),
        # Lo que Sorare no cobró de la puja o el precio (créditos de conversión).
        "purchase_credits": sum(Decimal(str(row.get("credits_eur") or 0)) for row in purchases),
        "purchases_inseason": sum(_purchase_price(row) for row in purchases_inseason),
        "purchases_classic": sum(_purchase_price(row) for row in purchases_classic),
        "purchases_mixed": sum(_purchase_price(row) for row in purchases_mixed),
        "sales_inseason": sum(Decimal(str(row.get("net_eur") or 0)) for row in sales_inseason),
        "sales_classic": sum(Decimal(str(row.get("net_eur") or 0)) for row in sales_classic),
        "sales_mixed": sum(Decimal(str(row.get("net_eur") or 0)) for row in sales_mixed),
        "sale_count": len(sales),
        "trade_count": len(trades),
        "movement_count": len(summary_rows),
        "trade_cash_in": trade_cash_in,
        "trade_cash_out": trade_cash_out,
        "rewards": len(rewards),
        "reward_money": sum(Decimal(str(row.get("gross_eur") or 0)) for row in rewards if row.get("reward_type") == "money"),
        "reward_money_in_window": reward_money_in_window,
        # Un premio puede traer dinero o esencia y además cartas: se cuentan todas.
        "reward_cards": sum(len(row.get("cards") or []) for row in rewards),
        "essence_limited": essence_totals["limited"],
        "essence_rare": essence_totals["rare"],
        "essence_super_rare": essence_totals["super_rare"],
        "craft_total": len(crafts),
        "craft_held": sum(row.get("craft_status") == "held" for row in crafts),
        "craft_sold": sum(row.get("craft_status") in {"sold", "exchanged"} for row in crafts),
        "craft_unknown": sum(row.get("craft_status") == "unknown" for row in crafts),
        "craft_received": sum(
            Decimal(str(row.get("sale_net_eur") or 0))
            for row in crafts if row.get("sale_net_eur") is not None
        ),
        "trading_balance": sum(
            Decimal(str(cycle.get("balance_eur") or 0))
            for cycle in cycles if cycle.get("balance_eur") is not None
        ),
        "trading_pending_cards": len(pending_trading_cards),
        "trading_pending_card_rows": pending_trading_card_rows,
        "trading_pending_value": pending_trading_value,
        "trading_pending_unvalued": pending_trading_unvalued,
        "trading_consideration_cards": sum(
            len(cycle.get("trade_sent_cards") or []) for cycle in cycles
        ),
        "trading_consideration_cycles": sum(
            bool(cycle.get("trade_sent_cards")) for cycle in cycles
        ),
        "balance": (
            sum(Decimal(str(row.get("net_eur") or 0)) for row in sales)
            - sum(Decimal(str(row.get("gross_eur") or 0)) for row in purchases)
        ),
    }
    # Saldo de cartas del periodo y su valor según la última valoración guardada.
    ledger = card_ledger([
        row for row in cycle_source_rows if row.get("category") != "essence_spent"
    ]) if (
        category == "all" and not (direction or rarity or seasonality)
    ) else {"gained": [], "lost": []}
    valuation_job = None
    active_valuation = None
    valuation_manager = selected_manager if public_rewards else ""
    valuation_job = CardValuationJob.objects.filter(
        user=request.user, manager_slug=valuation_manager, status=CardValuationJob.Status.SUCCEEDED,
    ).order_by("-finished_at").first()
    active_valuation = CardValuationJob.objects.filter(
        user=request.user,
        manager_slug=valuation_manager,
        status__in=(CardValuationJob.Status.QUEUED, CardValuationJob.Status.RUNNING),
    ).order_by("-created_at").first()
    card_summary = None
    if ledger["gained"] or ledger["lost"]:
        values = dict(valuation_job.values) if valuation_job else {}
        gained_value = ledger_value(ledger["gained"], values) if valuation_job else None
        lost_value = ledger_value(ledger["lost"], values) if valuation_job else None
        for cards in (ledger["gained"], ledger["lost"]):
            for card in cards:
                card["valuation"] = values.get(card["key"])
        result = None
        waterfall = []
        if valuation_job:
            paid = sum(Decimal(str(row.get("gross_eur") or 0)) for row in purchases)
            received = sum(Decimal(str(row.get("net_eur") or 0)) for row in sales)
            prizes = Decimal(str(totals["reward_money_in_window"] or 0))
            gained_total = Decimal(str(gained_value["total"]))
            lost_total = Decimal(str(lost_value["total"]))
            result = totals["balance"] + prizes + gained_total - lost_total
            waterfall = _result_waterfall([
                ("Compras pagadas", -paid, "fa-cart-shopping", f"Sin los {totals['purchase_credits']:.2f} € de créditos".replace(".", ",") if totals["purchase_credits"] else ""),
                ("Ventas e intercambios", received, "fa-tag", "Ya descontado el 5 % de comisión"),
                ("Premios en dinero", prizes, "fa-trophy", ""),
                ("Cartas que tienes ahora", gained_total, "fa-layer-group", _unvalued_note(gained_value)),
                ("Cartas que ya no tienes", -lost_total, "fa-box-open", _unvalued_note(lost_value)),
            ])
        card_summary = {
            "gained": ledger["gained"],
            "lost": ledger["lost"],
            "gained_counts": ledger_counts(ledger["gained"]),
            "lost_counts": ledger_counts(ledger["lost"]),
            "gained_value": gained_value,
            "lost_value": lost_value,
            "result": result,
            "result_if_sold": (
                result - Decimal(str(gained_value["total"])) * SALE_FEE_RATE if result is not None else None
            ),
            "cash_balance": totals["balance"],
            "waterfall": waterfall,
        }

    try:
        per_page = int(request.GET.get("per_page", 25))
    except ValueError:
        per_page = 25
    per_page = per_page if per_page in {25, 50, 100} else 25
    page_obj = Paginator(display_rows, per_page).get_page(request.GET.get("page", 1))
    query = request.GET.copy()
    query.pop("page", None)
    query.pop("grouped", None)
    swap_query = request.GET.copy()
    swap_query["manager"] = PUBLIC_REWARD_MANAGER_SLUG if selected_manager == "me" else "me"
    swap_query["category"] = category
    swap_query.pop("page", None)
    tab_queries = {}
    for target_category in ("all", "trading", "crafting", "reward"):
        tab_query = request.GET.copy()
        tab_query["category"] = target_category
        tab_query["manager"] = selected_manager
        tab_query.pop("page", None)
        if target_category == "reward":
            tab_query.pop("seasonality", None)
            tab_query.pop("direction", None)
        elif target_category in {"trading", "crafting"}:
            tab_query.pop("direction", None)
            tab_query.pop("reward_type", None)
            tab_query.pop("competition", None)
            tab_query.pop("mode", None)
        else:
            tab_query.pop("reward_type", None)
            tab_query.pop("competition", None)
            tab_query.pop("mode", None)
        tab_queries[target_category] = tab_query.urlencode()

    share_link = None if shared else MovementShareLink.objects.filter(user=request.user, revoked_at__isnull=True).first()
    return render(request, "dashboard/movements.html", {
        "shared_view": shared,
        "share_link": share_link,
        "share_url": request.build_absolute_uri(reverse("shared_movements", args=[share_link.token])) if share_link else "",
        "snapshot": snapshot,
        "active_sync": active_sync,
        "page_obj": page_obj,
        "total_rows": len(display_rows),
        "all_count": sum(row.get("category") not in {"reward", "crafting", "essence_spent"} for row in all_movements),
        "laliga_count": sum(row.get("category") == "laliga_inseason" for row in all_movements),
        "reward_count": sum(row.get("category") == "reward" for row in all_movements),
        "other_count": sum(row.get("category") == "other" for row in all_movements),
        "trading_count": len(build_trade_cycles(all_movements)),
        "crafting_count": sum(row.get("category") == "crafting" for row in all_movements),
        "totals": totals,
        "available_rarities": sorted(rarities),
        "selected_category": category,
        "selected_direction": direction,
        "selected_rarity": rarity,
        "selected_reward_type": reward_type,
        "selected_competition": competition,
        "available_competitions": available_competitions,
        "selected_modes": modes,
        "selected_reward_rarities": reward_rarities,
        "available_reward_rarities": available_reward_rarities,
        "available_modes": available_modes,
        "selected_seasonality": seasonality,
        "selected_manager": selected_manager,
        "manager_nickname": manager_nickname,
        "public_rewards": public_rewards,
        "public_manager": public_rewards,
        "date_from": date_from,
        "date_to": date_to,
        "per_page": per_page,
        "query_without_page": query.urlencode(),
        "manager_swap_query": swap_query.urlencode(),
        "tab_query_all": tab_queries["all"],
        "tab_query_trading": tab_queries["trading"],
        "tab_query_crafting": tab_queries["crafting"],
        "tab_query_reward": tab_queries["reward"],
        "card_summary": card_summary,
        "valuation_job": valuation_job,
        "active_valuation": active_valuation,
        "history_start_date": history_start_date,
        "history_rebuild_needed": history_rebuild_needed,
        "requested_start_date": requested_start_date,
    })


def movement_analytics(request):
    snapshot = MovementSnapshot.objects.filter(user=request.user, source_version__gte=17).first()
    if not snapshot:
        return render(request, "dashboard/movement_analytics.html", {"snapshot": None})

    today = date.today()
    preset = request.GET.get("preset", "season")
    preset_dates = {
        "season": date(2026, 8, 12),
        "7d": today - timedelta(days=6),
        "30d": today - timedelta(days=29),
        "month": today.replace(day=1),
    }
    requested_from = request.GET.get("date_from")
    if requested_from is not None:
        date_from = requested_from.strip()
        preset = "custom"
    else:
        date_from = preset_dates.get(preset, preset_dates["season"]).isoformat()
        if preset not in preset_dates:
            preset = "season"
    date_to = request.GET.get("date_to", "").strip()
    seasonality = request.GET.get("seasonality", "")
    if seasonality not in {"", "inseason", "classic"}:
        seasonality = ""
    rarity = request.GET.get("rarity", "")
    if rarity not in {"", "limited", "rare", "super_rare", "unique"}:
        rarity = ""
    category = request.GET.get("category", "all")
    if category not in {"all", "laliga_inseason", "other"}:
        category = "all"
    market = request.GET.get("market", "").strip()
    grouping = request.GET.get("grouping", "day")
    if grouping not in {"day", "week", "month"}:
        grouping = "day"

    base_rows = []
    prepared = []
    markets = set()
    for raw in snapshot.movements or []:
        if raw.get("direction") == "reward" or raw.get("category") == "reward":
            continue
        row = dict(raw)
        occurred_at = _movement_datetime(row.get("occurred_at"))
        if not occurred_at:
            continue
        row["occurred_at_dt"] = occurred_at
        local_date = occurred_at.astimezone(ZoneInfo("Europe/Madrid")).date()
        row["local_date"] = local_date
        if row.get("market"):
            markets.add(str(row["market"]))
        if date_from and local_date.isoformat() < date_from:
            continue
        if date_to and local_date.isoformat() > date_to:
            continue
        if category != "all" and row.get("category") != category:
            continue
        main_cards = _movement_main_cards(row)
        if seasonality and _movement_seasonality(row) != seasonality:
            continue
        if rarity and not any(card.get("rarity") == rarity for card in main_cards):
            continue
        base_rows.append(row)
        if not market or row.get("market") == market:
            prepared.append(row)

    purchases = [
        row for row in prepared
        if (row.get("cash_direction") or row.get("direction")) == "purchase"
    ]
    sales = [
        row for row in prepared
        if (row.get("cash_direction") or row.get("direction")) == "sale"
    ]
    purchase_total = sum(Decimal(str(row.get("gross_eur") or 0)) for row in purchases)
    sales_total = sum(Decimal(str(row.get("net_eur") or 0)) for row in sales)
    fees_total = sum(Decimal(str(row.get("fee_eur") or 0)) for row in prepared)

    cycles = build_trade_cycles(base_rows)
    realized_cycles = [
        cycle for cycle in cycles
        if cycle.get("is_complete") and cycle.get("balance_eur") is not None
        and (
            not market
            or (cycle.get("purchase") or {}).get("market") == market
            or (cycle.get("sale") or {}).get("market") == market
        )
    ]
    realized_profit = sum(Decimal(str(cycle["balance_eur"])) for cycle in realized_cycles)
    realized_cost = sum(Decimal(str(cycle.get("purchase_cost_eur") or 0)) for cycle in realized_cycles)
    realized_roi = (
        realized_profit * Decimal("100") / realized_cost
        if realized_cost else None
    )

    # Capital con coste conocido: compras individuales del intervalo que aún
    # no han tenido una salida exacta. Las cartas recibidas como pago no se
    # valoran artificialmente.
    held = {}
    for row in sorted(base_rows, key=lambda item: item["occurred_at_dt"]):
        received = row.get("received_cards") or (
            row.get("cards") or [] if row.get("direction") == "purchase" else []
        )
        sent = row.get("sent_cards") or (
            row.get("cards") or [] if row.get("direction") == "sale" else []
        )
        cash_direction = row.get("cash_direction") or row.get("direction")
        if (
            cash_direction == "purchase" and len(received) == 1 and not sent
            and (not market or row.get("market") == market)
        ):
            card = received[0]
            asset_id = str(card.get("asset_id") or "")
            if asset_id:
                held[asset_id] = {
                    "card": card,
                    "cost": Decimal(str(row.get("gross_eur") or 0)),
                }
        for card in sent:
            asset_id = str(card.get("asset_id") or "")
            if asset_id:
                held.pop(asset_id, None)
    invested_total = sum(item["cost"] for item in held.values())

    breakdown = []
    for value, label in (("inseason", "In-Season"), ("classic", "Classic")):
        typed_purchases = [row for row in purchases if _movement_seasonality(row) == value]
        typed_sales = [row for row in sales if _movement_seasonality(row) == value]
        typed_cycles = [
            cycle for cycle in realized_cycles
            if bool((cycle.get("purchase_card") or cycle.get("sale_card") or {}).get("in_season"))
            == (value == "inseason")
        ]
        typed_held = [
            item for item in held.values()
            if bool(item["card"].get("in_season")) == (value == "inseason")
        ]
        spent = sum(Decimal(str(row.get("gross_eur") or 0)) for row in typed_purchases)
        received = sum(Decimal(str(row.get("net_eur") or 0)) for row in typed_sales)
        breakdown.append({
            "key": value,
            "label": label,
            "spent": spent,
            "received": received,
            "balance": received - spent,
            "realized": sum(Decimal(str(cycle["balance_eur"])) for cycle in typed_cycles),
            "invested": sum(item["cost"] for item in typed_held),
            "held_count": len(typed_held),
        })

    timeline = defaultdict(lambda: {"purchases": Decimal("0"), "sales": Decimal("0")})
    for row in purchases + sales:
        row_date = row["local_date"]
        if grouping == "month":
            key = row_date.replace(day=1)
            label = key.strftime("%m/%Y")
        elif grouping == "week":
            key = row_date - timedelta(days=row_date.weekday())
            label = f"Semana {key.strftime('%d/%m')}"
        else:
            key = row_date
            label = key.strftime("%d/%m")
        bucket = timeline[(key, label)]
        cash_direction = row.get("cash_direction") or row.get("direction")
        if cash_direction == "purchase":
            bucket["purchases"] += Decimal(str(row.get("gross_eur") or 0))
        elif cash_direction == "sale":
            bucket["sales"] += Decimal(str(row.get("net_eur") or 0))
    timeline_rows = []
    scale = max(
        [abs(values["sales"] - values["purchases"]) for values in timeline.values()] or [Decimal("1")]
    ) or Decimal("1")
    for (key, label), values in sorted(timeline.items()):
        balance = values["sales"] - values["purchases"]
        timeline_rows.append({
            "label": label,
            "purchases": values["purchases"],
            "sales": values["sales"],
            "balance": balance,
            "balance_width": float(abs(balance) * 50 / scale),
        })

    totals = {
        "purchases": purchase_total,
        "purchase_count": len(purchases),
        "sales": sales_total,
        "sale_count": len(sales),
        "balance": sales_total - purchase_total,
        "fees": fees_total,
        "realized_profit": realized_profit,
        "realized_count": len(realized_cycles),
        "realized_roi": realized_roi,
        "invested": invested_total,
        "held_count": len(held),
    }
    return render(request, "dashboard/movement_analytics.html", {
        "snapshot": snapshot,
        "totals": totals,
        "breakdown": breakdown,
        "timeline": timeline_rows,
        "markets": sorted(markets),
        "selected_preset": preset,
        "selected_category": category,
        "selected_seasonality": seasonality,
        "selected_rarity": rarity,
        "selected_market": market,
        "selected_grouping": grouping,
        "date_from": date_from,
        "date_to": date_to,
    })


def _enqueue_public_reward_sync(user, manager_slug, requested_value=None):
    snapshot = PublicRewardSnapshot.objects.filter(manager_slug=manager_slug).first()
    fallback = snapshot.history_start_date if snapshot else DEFAULT_MOVEMENT_START_DATE
    requested_start_date = _requested_history_start(requested_value, fallback=fallback)
    requested_start_date = min(requested_start_date, fallback)
    active = PublicRewardSyncJob.objects.filter(
        manager_slug=manager_slug,
        status__in=(PublicRewardSyncJob.Status.QUEUED, PublicRewardSyncJob.Status.RUNNING),
    ).order_by("created_at").first()
    if active and active.requested_start_date <= requested_start_date:
        return active
    if active and active.status == PublicRewardSyncJob.Status.QUEUED:
        active.requested_start_date = requested_start_date
        active.save(update_fields=("requested_start_date",))
        return active
    return PublicRewardSyncJob.objects.create(
        user=user,
        manager_slug=manager_slug,
        requested_start_date=requested_start_date,
        progress_label="En cola para actualizar movimientos",
    )


def _enqueue_private_movement_sync(user, requested_value=None):
    snapshot = MovementSnapshot.objects.filter(user=user).first()
    fallback = snapshot.history_start_date if snapshot else DEFAULT_MOVEMENT_START_DATE
    requested_start_date = _requested_history_start(requested_value, fallback=fallback)
    requested_start_date = min(requested_start_date, fallback)
    active = MovementSyncJob.objects.filter(
        user=user,
        status__in=(MovementSyncJob.Status.QUEUED, MovementSyncJob.Status.RUNNING),
    ).order_by("created_at").first()
    if active and active.requested_start_date <= requested_start_date:
        return active
    if active and active.status == MovementSyncJob.Status.QUEUED:
        active.requested_start_date = requested_start_date
        active.save(update_fields=("requested_start_date",))
        return active
    return MovementSyncJob.objects.create(
        user=user,
        requested_start_date=requested_start_date,
        progress_label="En cola para actualizar movimientos",
    )


@require_POST
def enqueue_movements_sync(request):
    """Actualiza a la vez tus movimientos y los de blasco93; la fecha pedida solo
    se aplica al historial que se está viendo."""
    selected_manager = request.GET.get("manager", "me")
    requested_value = request.POST.get("start_date") or request.GET.get("start_date")
    viewing_public = selected_manager == PUBLIC_REWARD_MANAGER_SLUG
    public_job = _enqueue_public_reward_sync(
        request.user, PUBLIC_REWARD_MANAGER_SLUG, requested_value if viewing_public else None,
    )
    private_job = _enqueue_private_movement_sync(request.user, None if viewing_public else requested_value)
    job = public_job if viewing_public else private_job
    return JsonResponse({"job_id": job.id, "status": job.status}, status=202)


@require_GET
def movements_sync_status(request):
    selected_manager = request.GET.get("manager", "me")
    requested_job_id = request.GET.get("job_id")
    if selected_manager == PUBLIC_REWARD_MANAGER_SLUG:
        jobs = PublicRewardSyncJob.objects.filter(manager_slug=selected_manager)
        if requested_job_id and str(requested_job_id).isdigit():
            jobs = jobs.filter(pk=int(requested_job_id))
        job = jobs.order_by("-created_at").first()
        snapshot = PublicRewardSnapshot.objects.filter(manager_slug=selected_manager).first()
    else:
        jobs = MovementSyncJob.objects.filter(user=request.user)
        if requested_job_id and str(requested_job_id).isdigit():
            jobs = jobs.filter(pk=int(requested_job_id))
        job = jobs.order_by("-created_at").first()
        snapshot = MovementSnapshot.objects.filter(user=request.user).first()
    if not job:
        return JsonResponse({"job": None})
    snapshot_start = snapshot.history_start_date if snapshot else None
    return JsonResponse({"job": {
        "id": job.id,
        "status": job.status,
        "movement_count": job.movement_count,
        "processed_count": job.processed_count,
        "progress_label": job.progress_label,
        "error": job.error,
        "requested_start_date": job.requested_start_date.isoformat(),
        "snapshot_start_date": snapshot_start.isoformat() if snapshot_start else None,
        "coverage_ready": bool(snapshot_start and snapshot_start <= job.requested_start_date),
        "finished_at": job.finished_at.isoformat() if job.finished_at else None,
    }})


def telegram_alerts(request):
    initial_source = load_telegram_alert_payload(PATHS)
    initial = {
        "auction_alert_enabled": initial_source["AUCTION_ALERT_ENABLED"].lower() == "true",
        "auction_alert_minutes": initial_source["AUCTION_ALERT_MINUTES"],
        "auction_alert_min_saving_percent": initial_source["AUCTION_ALERT_MIN_SAVING_PERCENT"],
        "auction_alert_rarities": [
            rarity.strip() for rarity in initial_source["AUCTION_ALERT_RARITIES"].split(",") if rarity.strip()
        ],
        "market_alert_enabled": initial_source["MARKET_ALERT_ENABLED"].lower() == "true",
        "market_alert_min_saving_percent": initial_source["MARKET_ALERT_MIN_SAVING_PERCENT"],
        "market_alert_min_limited_value_eur": initial_source["MARKET_ALERT_MIN_LIMITED_VALUE_EUR"],
        "market_alert_min_comparables": initial_source["MARKET_ALERT_MIN_COMPARABLES"],
        "limited_max_multiple": initial_source["LIMITED_MAX_MULTIPLE"],
        "limited_strong_multiple": initial_source["LIMITED_STRONG_MULTIPLE"],
        "big_club_saving_bonus": initial_source["BIG_CLUB_SAVING_BONUS"],
        "bargain_alert_enabled": initial_source["BARGAIN_ALERT_ENABLED"].lower() == "true",
        "bargain_alert_min_saving_percent": initial_source["BARGAIN_ALERT_MIN_SAVING_PERCENT"],
        "bargain_alert_auction_minutes": initial_source["BARGAIN_ALERT_AUCTION_MINUTES"],
        "valuation_sales_weight": initial_source["VALUATION_SALES_WEIGHT"],
        "valuation_parity_weight": initial_source["VALUATION_PARITY_WEIGHT"],
        "valuation_floor_weight": initial_source["VALUATION_FLOOR_WEIGHT"],
        "notify_mode": initial_source["NOTIFY_MODE"],
        "notify_drop_eur": initial_source["NOTIFY_DROP_EUR"],
        "send_all_offers_below_threshold": initial_source["SEND_ALL_OFFERS_BELOW_THRESHOLD"].lower() == "true",
        "send_run_start_message": initial_source["SEND_RUN_START_MESSAGE"].lower() == "true",
        "send_single_message": initial_source["SEND_SINGLE_MESSAGE"].lower() == "true",
        "include_player_preview": initial_source["INCLUDE_PLAYER_PREVIEW"].lower() == "true",
        "rarity": initial_source["RARITY"],
        "season_year": initial_source["SEASON_YEAR"],
        "in_season_year": initial_source["IN_SEASON_YEAR"],
        "classic_players": initial_source["classic_players"],
        "in_season_players": initial_source["in_season_players"],
    }

    script_result = None
    if request.method == "POST":
        form = TelegramSettingsForm(request.POST)
        if form.is_valid():
            data = form.cleaned_data
            save_telegram_alert_payload(
                PATHS,
                {
                    "AUCTION_ALERT_ENABLED": _to_bool_text(bool(data["auction_alert_enabled"])),
                    "AUCTION_ALERT_MINUTES": str(data["auction_alert_minutes"]),
                    "AUCTION_ALERT_MIN_SAVING_PERCENT": str(data["auction_alert_min_saving_percent"]),
                    "AUCTION_ALERT_RARITIES": ",".join(data["auction_alert_rarities"]),
                    "MARKET_ALERT_ENABLED": _to_bool_text(bool(data["market_alert_enabled"])),
                    "MARKET_ALERT_MIN_SAVING_PERCENT": str(data["market_alert_min_saving_percent"]),
                    "MARKET_ALERT_MIN_LIMITED_VALUE_EUR": str(data["market_alert_min_limited_value_eur"]),
                    "MARKET_ALERT_MIN_COMPARABLES": str(data["market_alert_min_comparables"]),
                    "LIMITED_MAX_MULTIPLE": str(data.get("limited_max_multiple") or "4.5"),
                    "LIMITED_STRONG_MULTIPLE": str(data.get("limited_strong_multiple") or "2.5"),
                    "BIG_CLUB_SAVING_BONUS": str(data["big_club_saving_bonus"] if data.get("big_club_saving_bonus") is not None else "10"),
                    "BARGAIN_ALERT_ENABLED": _to_bool_text(bool(data["bargain_alert_enabled"])),
                    "BARGAIN_ALERT_MIN_SAVING_PERCENT": str(data["bargain_alert_min_saving_percent"]),
                    "BARGAIN_ALERT_AUCTION_MINUTES": str(data["bargain_alert_auction_minutes"]),
                    "VALUATION_SALES_WEIGHT": str(data["valuation_sales_weight"]),
                    "VALUATION_PARITY_WEIGHT": str(data["valuation_parity_weight"]),
                    "VALUATION_FLOOR_WEIGHT": str(data["valuation_floor_weight"]),
                    "NOTIFY_MODE": data["notify_mode"],
                    "NOTIFY_DROP_EUR": str(data["notify_drop_eur"]),
                    "SEND_ALL_OFFERS_BELOW_THRESHOLD": _to_bool_text(bool(data["send_all_offers_below_threshold"])),
                    "SEND_RUN_START_MESSAGE": _to_bool_text(bool(data["send_run_start_message"])),
                    "SEND_SINGLE_MESSAGE": _to_bool_text(bool(data["send_single_message"])),
                    "INCLUDE_PLAYER_PREVIEW": _to_bool_text(bool(data["include_player_preview"])),
                    "RARITY": data["rarity"],
                    "SEASON_YEAR": str(data["season_year"] or ""),
                    "IN_SEASON_YEAR": str(data["in_season_year"] or ""),
                    "classic_players": data["classic_players"],
                    "in_season_players": data["in_season_players"],
                },
            )

            action = request.POST.get("action")
            if action == "check_auctions":
                script_result = run_auction_value_alert(PATHS)
                if script_result.exit_code == 0:
                    messages.success(request, "Configuración guardada y subastas comprobadas.")
                else:
                    messages.error(request, "Configuración guardada, pero falló la comprobación de subastas.")
            elif action == "check_market":
                script_result = run_market_listing_alert(PATHS)
                if script_result.exit_code == 0:
                    messages.success(request, "Configuración guardada y nuevas ventas comprobadas.")
                else:
                    messages.error(request, "Configuración guardada, pero falló la comprobación de nuevas ventas.")
            elif action == "save_and_run":
                script_result = run_telegram_alert(PATHS)
                if script_result.exit_code == 0:
                    messages.success(request, "Configuracion guardada y alerta ejecutada.")
                else:
                    messages.error(request, "Configuracion guardada, pero la ejecucion fallo.")
            elif action == "dry_run":
                script_result = run_telegram_alert(PATHS, dry_run=True)
                if script_result.exit_code == 0:
                    messages.success(request, "Dry run ejecutado correctamente.")
                else:
                    messages.error(request, "Dry run con errores.")
            else:
                messages.success(request, "Configuracion de alertas guardada.")

            if action == "save_only":
                return redirect("telegram_alerts")
        else:
            messages.error(request, "Revisa el formulario, hay campos invalidos.")
    else:
        form = TelegramSettingsForm(initial=initial)

    alert_status = {}
    try:
        alert_status = json.loads((REPO_ROOT / "output" / "auction_value_alert_state.json").read_text(encoding="utf-8"))
        last_run = datetime.fromisoformat(str(alert_status.get("last_run_at") or "").replace("Z", "+00:00"))
        alert_status["last_run_display"] = last_run.astimezone(ZoneInfo("Europe/Madrid")).strftime("%d/%m/%Y %H:%M:%S")
    except (OSError, ValueError, TypeError):
        alert_status = {}

    market_alert_status = {}
    try:
        market_alert_status = json.loads((REPO_ROOT / "output" / "market_listing_alert_state.json").read_text(encoding="utf-8"))
        last_run = datetime.fromisoformat(str(market_alert_status.get("last_run_at") or "").replace("Z", "+00:00"))
        market_alert_status["last_run_display"] = last_run.astimezone(ZoneInfo("Europe/Madrid")).strftime("%d/%m/%Y %H:%M:%S")
    except (OSError, ValueError, TypeError):
        pass
    try:
        error_at = datetime.fromisoformat(str(market_alert_status.get("last_error_at") or "").replace("Z", "+00:00"))
        market_alert_status["last_error_display"] = error_at.astimezone(ZoneInfo("Europe/Madrid")).strftime("%d/%m/%Y %H:%M")
    except (ValueError, TypeError):
        pass

    return render(
        request,
        "dashboard/telegram.html",
        {
            "form": form,
            "script_result": script_result,
            "alert_status": alert_status,
            "market_alert_status": market_alert_status,
        },
    )


def bid_scheduler(request):
    script_result = None
    if request.method == "POST":
        form = BidScheduleForm(request.POST)
        if form.is_valid():
            payload = form.cleaned_data
            script_result = run_bid_scheduler(
                PATHS,
                BidRequest(
                    identifier=payload["identifier"],
                    euros=str(payload["euros"]),
                    hora=str(payload.get("hora") or ""),
                    now=bool(payload.get("now")),
                    sniper=bool(payload.get("sniper")),
                    background=bool(payload.get("background")),
                    use_credit=bool(payload.get("use_credit")),
                    currency=payload["currency"],
                ),
            )
            if script_result.exit_code == 0:
                messages.success(request, "Puja ejecutada/programada correctamente.")
            else:
                messages.error(request, "La puja devolvio error. Revisa el log abajo.")
    else:
        form = BidScheduleForm()

    return render(
        request,
        "dashboard/bid.html",
        {
            "form": form,
            "script_result": script_result,
        },
    )


def _normalize_sales_rarity(rarity: str | None) -> str:
    key = str(rarity or "").strip().lower()
    if key in {"limited", "amarillas"}:
        return "limited"
    if key in {"rare", "rojas"}:
        return "rare"
    if key in {"super_rare", "azules"}:
        return "super_rare"
    return "super_rare"


def _sales_price_filter(value: str | None) -> Decimal | None:
    raw = str(value or "").strip().replace(",", ".")
    if not raw:
        return None
    try:
        amount = Decimal(raw)
    except InvalidOperation:
        return None
    return amount if amount >= 0 else None


def sales_workbench(request):
    selected_rarity = _normalize_sales_rarity(
        request.GET.get("rarity")
        or request.session.get(SALES_SELECTED_RARITY_SESSION_KEY)
    )
    request.session[SALES_SELECTED_RARITY_SESSION_KEY] = selected_rarity
    inventory = SalesInventory.objects.filter(rarity=selected_rarity).first()
    all_cards = list(inventory.cards if inventory else [])
    for card in all_cards:
        card["collection_display_name"] = collection_display_name(card.get("collection_name"))
    available_teams = sorted({card.get("team", "-") for card in all_cards})
    available_positions = sorted({card.get("position", "-") for card in all_cards})
    available_seasons = sorted(
        {card.get("season", "-") for card in all_cards},
        reverse=True,
    )

    player_filter = request.GET.get("player", "").strip().casefold()
    teams = [value for value in request.GET.getlist("teams") if value]
    positions = [value for value in request.GET.getlist("positions") if value]
    season = request.GET.get("season", "").strip()
    in_season = request.GET.get("in_season", "").strip()
    classic_price_from = _sales_price_filter(request.GET.get("classic_price_from"))
    inseason_price_from = _sales_price_filter(request.GET.get("inseason_price_from"))
    show_blocked = request.GET.get("show_blocked") == "1"

    cards = []
    for card in all_cards:
        if card.get("blocked") and not show_blocked:
            continue
        if player_filter and player_filter not in str(card.get("player", "")).casefold():
            continue
        if teams and card.get("team") not in teams:
            continue
        if positions and card.get("position") not in positions:
            continue
        if season and card.get("season") != season:
            continue
        if in_season == "yes" and not card.get("in_season"):
            continue
        if in_season == "no" and card.get("in_season"):
            continue
        classic_price = card.get("min_price_classic")
        if classic_price_from is not None and (
            classic_price is None or Decimal(str(classic_price)) < classic_price_from
        ):
            continue
        inseason_price = card.get("min_price_inseason")
        if inseason_price_from is not None and (
            inseason_price is None or Decimal(str(inseason_price)) < inseason_price_from
        ):
            continue
        cards.append(card)

    try:
        per_page = int(request.GET.get("per_page", 20))
    except ValueError:
        per_page = 20
    per_page = per_page if per_page in {20, 50, 100} else 20
    page_obj = Paginator(cards, per_page).get_page(request.GET.get("page", 1))
    active_refresh = SalesRefreshJob.objects.filter(
        rarity=selected_rarity,
        status__in=(SalesRefreshJob.Status.QUEUED, SalesRefreshJob.Status.RUNNING),
    ).order_by("-created_at").first()

    return render(
        request,
        "dashboard/sales.html",
        {
            "selected_rarity": selected_rarity,
            "selected_rarity_label": {
                "limited": "amarillas", "rare": "rojas", "super_rare": "azules",
            }[selected_rarity],
            "inventory": inventory,
            "total_cards": len(all_cards),
            "blocked_cards": sum(1 for card in all_cards if card.get("blocked")),
            "page_obj": page_obj,
            "available_teams": available_teams,
            "available_positions": available_positions,
            "available_seasons": available_seasons,
            "selected_teams": teams,
            "selected_positions": positions,
            "selected_season": season,
            "selected_in_season": in_season,
            "classic_price_from": request.GET.get("classic_price_from", ""),
            "inseason_price_from": request.GET.get("inseason_price_from", ""),
            "show_blocked": show_blocked,
            "per_page": per_page,
            "active_refresh": active_refresh,
        },
    )


def sales_download_excel(request):
    selected_rarity = _normalize_sales_rarity(request.session.get(SALES_SELECTED_RARITY_SESSION_KEY))
    inventory = SalesInventory.objects.filter(rarity=selected_rarity).first()
    if not inventory:
        return HttpResponse("Primero actualiza las cartas de esta rareza.", status=404)
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Mis cartas"
    sheet.append([
        "Jugador", "Equipo", "Rareza", "Temporada", "Posición", "Liga", "Nivel",
        "In season", "Estado", "Colección", "Rayos colección", "Rayos carta",
        "Rayos tras venta", "Mínimo classic (€)", "Mínimo in-season (€)", "assetId",
    ])
    for card in inventory.cards:
        sheet.append([
            card.get("player"), card.get("team"), card.get("rarity"), card.get("season"),
            card.get("position"), card.get("league"), card.get("grade"),
            "Sí" if card.get("in_season") else "No", card.get("blocked_reason") or "Disponible",
            card.get("collection_name"), card.get("collection_rays"), card.get("card_rays"),
            card.get("rays_after_sale"), card.get("min_price_classic"),
            card.get("min_price_inseason"), card.get("asset_id"),
        ])
    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    return FileResponse(output, as_attachment=True, filename=f"mis_cartas_{selected_rarity}.xlsx")


SALE_PROPOSAL_VERDICTS = (
    ("sell", "Vender"),
    ("doubt", "Dudosas"),
    ("keep", "No vender"),
    ("no_data", "Sin datos"),
    ("blocked", "No vendibles"),
)


def _sale_proposal_job_payload(job):
    if not job:
        return None
    return {
        "id": job.id,
        "status": job.status,
        "processed_count": job.processed_count,
        "total_count": job.total_count,
        "percent": round(job.processed_count * 100 / job.total_count) if job.total_count else 0,
        "progress_label": job.progress_label,
        "error": job.error,
    }


def sale_proposals(request):
    active_job = SaleProposalJob.objects.filter(
        status__in=(SaleProposalJob.Status.QUEUED, SaleProposalJob.Status.RUNNING),
    ).order_by("-created_at").first()
    latest = SaleProposalJob.objects.filter(status=SaleProposalJob.Status.SUCCEEDED).order_by("-finished_at").first()
    last_failed = SaleProposalJob.objects.filter(status=SaleProposalJob.Status.FAILED).order_by("-created_at").first()
    if last_failed and latest and last_failed.created_at < latest.created_at:
        last_failed = None
    cards = list(latest.cards if latest else [])

    allowed_verdicts = {value for value, _label in SALE_PROPOSAL_VERDICTS}
    selected_verdict = request.GET.get("verdict", "")
    if selected_verdict not in allowed_verdicts:
        selected_verdict = ""
    selected_rarity = request.GET.get("rarity", "")
    if selected_rarity not in {"limited", "rare", "super_rare"}:
        selected_rarity = ""

    counts = {value: 0 for value in allowed_verdicts}
    for card in cards:
        if not selected_rarity or card.get("rarity") == selected_rarity:
            counts[card.get("verdict")] = counts.get(card.get("verdict"), 0) + 1
    visible = [
        card for card in cards
        if (not selected_rarity or card.get("rarity") == selected_rarity)
        and (not selected_verdict or card.get("verdict") == selected_verdict)
    ]
    return render(request, "dashboard/sale_proposals.html", {
        "latest": latest,
        "active_job": active_job,
        "active_job_payload": _sale_proposal_job_payload(active_job),
        "last_failed": last_failed,
        "cards": visible,
        "total_cards": sum(counts.values()),
        "verdicts": [(value, label, counts.get(value, 0)) for value, label in SALE_PROPOSAL_VERDICTS],
        "selected_verdict": selected_verdict,
        "selected_rarity": selected_rarity,
    })


@require_POST
def enqueue_sale_proposals(request):
    active = SaleProposalJob.objects.filter(
        status__in=(SaleProposalJob.Status.QUEUED, SaleProposalJob.Status.RUNNING),
    ).first()
    job = active or SaleProposalJob.objects.create(user=request.user)
    return JsonResponse(_sale_proposal_job_payload(job), status=202)


@require_POST
def enqueue_proposal_sales(request):
    """Pone a la venta las propuestas marcadas, al precio que haya escrito el usuario."""
    form = BatchSaleForm(request.POST)
    if not form.is_valid():
        errors = form.errors.get("sales") or ["Revisa las ventas marcadas."]
        return JsonResponse({"error": str(errors[0])}, status=400)
    try:
        request_key = uuid.UUID(request.POST.get("request_key", ""))
    except ValueError:
        return JsonResponse({"error": "La solicitud de venta no es válida."}, status=400)
    existing = SaleBatchJob.objects.filter(user=request.user, request_key=request_key).first()
    if existing:
        return JsonResponse({"job_id": existing.id, "status": existing.status, "total": existing.total_count}, status=202)

    latest = SaleProposalJob.objects.filter(status=SaleProposalJob.Status.SUCCEEDED).order_by("-finished_at").first()
    if not latest:
        return JsonResponse({"error": "Primero calcula las propuestas."}, status=409)
    requested = form.cleaned_data["sales"]
    cards_by_asset = {card.get("asset_id"): card for card in latest.cards if card.get("asset_id")}
    response = _create_sale_batch(
        request.user, request_key, requested, cards_by_asset,
        missing_error="Una carta ya no está en las últimas propuestas. Vuelve a calcularlas.",
    )
    if response.status_code == 202:
        sent = {sale["asset_id"]: sale["euros"] for sale in requested}
        cards = latest.cards
        for card in cards:
            if card.get("asset_id") in sent:
                card.update({
                    "blocked": True,
                    "blocked_reason": f"Enviada a la venta por {str(sent[card['asset_id']]).replace('.', ',')} €",
                    "verdict": "blocked",
                    "verdict_label": "No vendible",
                    "sent_to_sale": True,
                })
        latest.cards = cards
        latest.save(update_fields=("cards",))
    return response


@require_GET
def sale_proposals_status(request):
    job = SaleProposalJob.objects.filter(pk=request.GET.get("id") or 0).first() if str(request.GET.get("id", "")).isdigit() else None
    job = job or SaleProposalJob.objects.order_by("-created_at").first()
    return JsonResponse({"job": _sale_proposal_job_payload(job)})


@require_POST
def enqueue_sales_refresh(request):
    rarity = _normalize_sales_rarity(request.POST.get("rarity"))
    active = SalesRefreshJob.objects.filter(
        rarity=rarity,
        status__in=(SalesRefreshJob.Status.QUEUED, SalesRefreshJob.Status.RUNNING),
    ).first()
    job = active or SalesRefreshJob.objects.create(user=request.user, rarity=rarity)
    return JsonResponse({"job_id": job.id, "status": job.status, "rarity": rarity}, status=202)


def _create_sale_batch(user, request_key, requested, cards_by_asset, *, missing_error="Una carta ya no está en el inventario actualizado."):
    """Valida las cartas pedidas contra ``cards_by_asset`` y encola un lote de ventas."""
    items = []
    for position, sale in enumerate(requested, start=1):
        card = cards_by_asset.get(sale["asset_id"])
        if not card:
            return JsonResponse({"error": missing_error}, status=409)
        if card.get("blocked"):
            return JsonResponse({"error": f"{card.get('player')}: {card.get('blocked_reason') or 'no se puede vender'}."}, status=409)
        items.append((position, sale, card))

    with transaction.atomic():
        job = SaleBatchJob.objects.create(
            user=user,
            request_key=request_key,
            total_count=len(items),
        )
        SaleBatchItem.objects.bulk_create([
            SaleBatchItem(
                job=job,
                position=position,
                asset_id=sale["asset_id"],
                player_name=card.get("player") or "Jugador",
                rarity=card.get("rarity") or "",
                euros=sale["euros"],
                minimum_offer_eur=sale["minimum_offer_eur"],
                duration_days=sale["duration_days"],
            )
            for position, sale, card in items
        ])
    return JsonResponse({"job_id": job.id, "status": job.status, "total": job.total_count}, status=202)


@require_POST
def enqueue_batch_sales(request):
    form = BatchSaleForm(request.POST)
    if not form.is_valid():
        return JsonResponse({"error": form.errors.get_json_data()}, status=400)
    try:
        request_key = uuid.UUID(request.POST.get("request_key", ""))
    except ValueError:
        return JsonResponse({"error": "La solicitud de venta no es válida."}, status=400)
    existing = SaleBatchJob.objects.filter(user=request.user, request_key=request_key).first()
    if existing:
        return JsonResponse({"job_id": existing.id, "status": existing.status, "total": existing.total_count}, status=202)

    requested = form.cleaned_data["sales"]
    inventories = SalesInventory.objects.all()
    cards_by_asset = {
        card.get("asset_id"): card
        for inventory in inventories
        for card in inventory.cards
        if card.get("asset_id")
    }
    return _create_sale_batch(request.user, request_key, requested, cards_by_asset)


@require_GET
def sales_jobs_status(request):
    raw_ids = [value for value in request.GET.get("ids", "").split(",") if value.isdigit()]
    raw_refresh_ids = [value for value in request.GET.get("refresh_ids", "").split(",") if value.isdigit()]
    jobs = SaleBatchJob.objects.filter(user=request.user)
    if raw_ids:
        jobs = jobs.filter(id__in=raw_ids)
    else:
        jobs = jobs.order_by("-created_at")[:10]
    refreshes = SalesRefreshJob.objects.filter(id__in=raw_refresh_ids) if raw_refresh_ids else SalesRefreshJob.objects.order_by("-created_at")[:5]
    return JsonResponse({
        "jobs": [{
            "id": job.id,
            "status": job.status,
            "total": job.total_count,
            "success": job.success_count,
            "failure": job.failure_count,
            "items": [{
                "player": item.player_name,
                "status": item.status,
                "error": item.error,
            } for item in job.items.all()],
        } for job in jobs],
        "refreshes": [{
            "id": job.id,
            "rarity": job.rarity,
            "status": job.status,
            "card_count": job.card_count,
            "processed_count": job.processed_count,
            "total_count": job.total_count,
            "percent": round(job.processed_count * 100 / job.total_count) if job.total_count else 0,
            "progress_label": job.progress_label,
            "started_at": job.started_at.isoformat() if job.started_at else None,
            "error": job.error,
        } for job in refreshes],
    })


def delist_workbench(request):
    allowed_rarities = {"limited", "rare", "super_rare"}
    allowed_types = {"in_season", "classic"}
    selected_rarities = [value for value in request.GET.getlist("rarities") if value in allowed_rarities]
    selected_types = [value for value in request.GET.getlist("card_types") if value in allowed_types]
    if not selected_rarities:
        selected_rarities = ["rare"]
    if not selected_types:
        selected_types = ["in_season"]

    inventories = {inventory.rarity: inventory for inventory in SalesInventory.objects.all()}
    listings = []
    for rarity in selected_rarities:
        inventory = inventories.get(rarity)
        if not inventory:
            continue
        for card in inventory.cards:
            card_type = "in_season" if card.get("in_season") else "classic"
            if card_type not in selected_types or not card.get("active_listing"):
                continue
            listings.append(card)
    listings.sort(key=lambda card: (str(card.get("player") or "").casefold(), card.get("serial_number") or 0))

    refreshed_at = min(
        (
            inventories[rarity].listings_refreshed_at or inventories[rarity].refreshed_at
            for rarity in selected_rarities
            if rarity in inventories and (inventories[rarity].listings_refreshed_at or inventories[rarity].refreshed_at)
        ),
        default=None,
    )
    active_refreshes = list(SalesRefreshJob.objects.filter(
        rarity__in=allowed_rarities,
        mode=SalesRefreshJob.Mode.LISTINGS,
        status__in=(SalesRefreshJob.Status.QUEUED, SalesRefreshJob.Status.RUNNING),
    ).order_by("created_at"))
    return render(request, "dashboard/delist.html", {
        "listings": listings,
        "selected_rarities": selected_rarities,
        "selected_types": selected_types,
        "missing_rarities": [rarity for rarity in selected_rarities if rarity not in inventories],
        "refreshed_at": refreshed_at,
        "active_refresh_ids": [job.pk for job in active_refreshes],
    })


@require_POST
def enqueue_delist_refresh(request):
    """Actualiza las tres rarezas usadas por la pantalla de publicaciones."""
    jobs = []
    for rarity in ("limited", "rare", "super_rare"):
        active = SalesRefreshJob.objects.filter(
            rarity=rarity,
            mode=SalesRefreshJob.Mode.LISTINGS,
            status__in=(SalesRefreshJob.Status.QUEUED, SalesRefreshJob.Status.RUNNING),
        ).order_by("created_at").first()
        jobs.append(active or SalesRefreshJob.objects.create(
            user=request.user,
            rarity=rarity,
            mode=SalesRefreshJob.Mode.LISTINGS,
        ))
    return JsonResponse({
        "jobs": [{"id": job.pk, "rarity": job.rarity, "status": job.status} for job in jobs],
    }, status=202)


@require_POST
def enqueue_batch_delists(request):
    form = BatchDelistForm(request.POST)
    if not form.is_valid():
        return JsonResponse({"error": form.errors.get_json_data()}, status=400)
    try:
        request_key = uuid.UUID(request.POST.get("request_key", ""))
    except ValueError:
        return JsonResponse({"error": "La solicitud de retirada no es válida."}, status=400)
    existing = DelistBatchJob.objects.filter(user=request.user, request_key=request_key).first()
    if existing:
        return JsonResponse({"job_id": existing.id, "status": existing.status, "total": existing.total_count}, status=202)

    cards_by_asset = {
        card.get("asset_id"): card
        for inventory in SalesInventory.objects.all()
        for card in inventory.cards
        if card.get("asset_id")
    }
    items = []
    for position, listing in enumerate(form.cleaned_data["listings"], start=1):
        card = cards_by_asset.get(listing["asset_id"])
        if not card or not card.get("active_listing"):
            return JsonResponse({"error": "Una de las cartas ya no figura a la venta. Recarga el listado."}, status=409)
        if listing["offer_id"] and card.get("active_offer_id") != listing["offer_id"]:
            return JsonResponse({"error": f"La publicación de {card.get('player') or 'una carta'} ha cambiado. Recarga el listado."}, status=409)
        items.append((position, listing, card))

    with transaction.atomic():
        job = DelistBatchJob.objects.create(user=request.user, request_key=request_key, total_count=len(items))
        DelistBatchItem.objects.bulk_create([
            DelistBatchItem(
                job=job,
                position=position,
                asset_id=listing["asset_id"],
                offer_id=listing["offer_id"],
                player_name=card.get("player") or "Jugador",
                rarity=card.get("rarity") or "",
            )
            for position, listing, card in items
        ])
    return JsonResponse({"job_id": job.id, "status": job.status, "total": job.total_count}, status=202)


@require_GET
def delist_jobs_status(request):
    raw_ids = [value for value in request.GET.get("ids", "").split(",") if value.isdigit()]
    jobs = DelistBatchJob.objects.filter(user=request.user)
    jobs = jobs.filter(id__in=raw_ids) if raw_ids else jobs.order_by("-created_at")[:10]
    return JsonResponse({"jobs": [{
        "id": job.id,
        "status": job.status,
        "total": job.total_count,
        "success": job.success_count,
        "failure": job.failure_count,
        "items": [{"player": item.player_name, "status": item.status, "error": item.error} for item in job.items.all()],
    } for job in jobs]})


def auctions_list(request):
    """Subastas Rare de LaLiga correspondientes a la temporada 2026-2027."""
    import listar_subastas
    
    auctions = []
    error = None
    loading = True

    if request.method == "POST" and request.POST.get("action") == "place_bid":
        bid_form = InlineBidForm(request.POST)
        if bid_form.is_valid():
            data = bid_form.cleaned_data
            result = run_bid_scheduler(
                PATHS,
                BidRequest(
                    identifier=data["auction_id"],
                    euros=str(data["euros"]),
                    hora="",
                    now=True,
                    sniper=False,
                    background=False,
                    use_credit=bool(data["use_credit"]),
                    currency=data["currency"],
                ),
            )
            if result.exit_code == 0:
                messages.success(request, f"Puja de {data['euros']:.2f} € enviada correctamente.")
            else:
                detail = result.stderr or result.stdout or "Error desconocido"
                messages.error(request, f"La puja no se pudo completar: {detail[-500:]}")
            return redirect(request.get_full_path())
        messages.error(request, "No se envió la puja: revisa el importe y la confirmación.")

    try:
        auctions = listar_subastas.fetch_la_liga_rare_auctions(
            team_filters=None,
            rarity="rare",
            season_year=2026,
        )
        loading = False
    except Exception as e:
        error = str(e)
        messages.error(request, f"Error al cargar subastas: {error}")
    
    cache_metadata = listar_subastas.load_auction_cache() or {}
    balance_cache = cache.get("sorare_account_balances")
    if balance_cache is None:
        try:
            from sorare_utils import build_headers, get_account_balances
            balance_cache = {"balances": get_account_balances(headers=build_headers()), "error": None}
        except (Exception, SystemExit):
            balance_cache = {"balances": None, "error": "No se pudo consultar ahora"}
        cache.set("sorare_account_balances", balance_cache, 60)
    account_balances = balance_cache["balances"]
    balance_error = balance_cache["error"]
    madrid = ZoneInfo('Europe/Madrid')

    def market_timestamp(value):
        if not value:
            return None
        timestamp = datetime.fromisoformat(value.replace('Z', '+00:00')).astimezone(madrid)
        today = datetime.now(madrid).date()
        days_ago = (today - timestamp.date()).days
        if days_ago == 0:
            return f"Hoy {timestamp:%H:%M}"
        if days_ago == 1:
            return f"Ayer {timestamp:%H:%M}"
        return timestamp.strftime('%d/%m/%Y %H:%M')

    available_teams = sorted({auction['team'] for auction in auctions})
    available_positions = sorted({auction['position'] for auction in auctions})
    filter_teams = [team.strip() for team in request.GET.getlist('teams') if team.strip()]
    filter_positions = [position.strip() for position in request.GET.getlist('positions') if position.strip()]
    filter_status = request.GET.get('status', '').strip()
    has_bid_only = request.GET.get('has_bid') == '1'
    favorites_only = request.GET.get('favorites') == '1'
    favorite_slugs = set()
    if getattr(request, "user", None) and request.user.is_authenticated:
        favorite_slugs = set(
            FavoritePlayer.objects.filter(user=request.user).values_list('player_slug', flat=True)
        )
    end_order = request.GET.get('end_order', 'asc')
    if end_order not in {'asc', 'desc'}:
        end_order = 'asc'

    auctions.sort(
        key=lambda row: datetime.fromisoformat(row['end_date'].replace('Z', '+00:00')),
        reverse=end_order == 'desc',
    )

    filtered_auctions = auctions
    if filter_teams:
        filtered_auctions = [row for row in filtered_auctions if row['team'] in set(filter_teams)]
    if filter_positions:
        filtered_auctions = [row for row in filtered_auctions if row['position'] in set(filter_positions)]
    if filter_status == 'winning':
        filtered_auctions = [row for row in filtered_auctions if row['is_winning']]
    elif filter_status == 'outbid':
        filtered_auctions = [row for row in filtered_auctions if row['is_outbid']]
    if has_bid_only:
        filtered_auctions = [row for row in filtered_auctions if row['has_bid']]
    if favorites_only:
        filtered_auctions = [row for row in filtered_auctions if row['player_slug'] in favorite_slugs]

    for auction in filtered_auctions:
        auction['is_favorite'] = auction['player_slug'] in favorite_slugs

    today_madrid = datetime.now(madrid).date()
    for auction in filtered_auctions:
        end_at = datetime.fromisoformat(auction['end_date'].replace('Z', '+00:00')).astimezone(madrid)
        days_until = (end_at.date() - today_madrid).days
        if days_until == 0:
            auction['end_date_madrid'] = f"Hoy {end_at:%H:%M}"
        elif days_until == 1:
            auction['end_date_madrid'] = f"Mañana {end_at:%H:%M}"
        else:
            auction['end_date_madrid'] = end_at.strftime('%d/%m/%Y %H:%M')

    per_page = 100
    paginator = Paginator(filtered_auctions, per_page)
    page_obj = paginator.get_page(request.GET.get('page'))
    query_params = request.GET.copy()
    query_params.pop('page', None)
    sort_query_params = query_params.copy()
    sort_query_params.pop('end_order', None)
    saved_filters = []
    if getattr(request, "user", None) and request.user.is_authenticated:
        saved_filters = AuctionFilterPreset.objects.filter(user=request.user)

    return render(
        request,
        "dashboard/auctions.html",
        {
            "auctions": page_obj.object_list,
            "page_obj": page_obj,
            "filtered_count": len(filtered_auctions),
            "available_teams": available_teams,
            "available_positions": available_positions,
            "filter_teams": filter_teams,
            "filter_positions": filter_positions,
            "filter_status": filter_status,
            "has_bid_only": has_bid_only,
            "favorites_only": favorites_only,
            "favorite_count": len(favorite_slugs),
            "end_order": end_order,
            "pagination_query": query_params.urlencode(),
            "sort_query": sort_query_params.urlencode(),
            "error": error,
            "loading": loading,
            "season_label": "2026-2027",
            "market_updated_at": market_timestamp(cache_metadata.get('updated_at')),
            "full_market_updated_at": market_timestamp(cache_metadata.get('full_refreshed_at')),
            "quick_market_updated_at": market_timestamp(cache_metadata.get('quick_refreshed_at')),
            "last_new_cards_at": market_timestamp(cache_metadata.get('last_new_cards_at')),
            "last_new_cards_count": cache_metadata.get('new_cards_count', 0),
            "account_balances": account_balances,
            "balance_error": balance_error,
            "per_page": per_page,
            "saved_filters": saved_filters,
        },
    )


@require_POST
def enqueue_auction_refresh(request):
    """Encola un refresco rápido o un barrido completo sin bloquear la página."""
    import listar_subastas

    mode = request.POST.get("mode", "quick").strip()
    if mode not in {AuctionRefreshJob.Mode.QUICK, AuctionRefreshJob.Mode.FULL}:
        return JsonResponse({"error": "Tipo de actualización no válido."}, status=400)
    if mode == AuctionRefreshJob.Mode.QUICK and not listar_subastas.load_auction_cache():
        return JsonResponse({"error": "Primero hay que realizar una búsqueda completa del mercado."}, status=409)

    active = AuctionRefreshJob.objects.filter(
        user=request.user,
        status__in=(AuctionRefreshJob.Status.QUEUED, AuctionRefreshJob.Status.RUNNING),
    ).order_by("created_at").first()
    if active and (active.mode == AuctionRefreshJob.Mode.FULL or active.mode == mode):
        job = active
    else:
        job = AuctionRefreshJob.objects.create(user=request.user, mode=mode)
    return JsonResponse({"job_id": job.id, "mode": job.mode, "status": job.status}, status=202)


@require_GET
def auction_refresh_status(request):
    try:
        job_id = int(request.GET.get("id", ""))
    except (TypeError, ValueError):
        return JsonResponse({"error": "Identificador no válido."}, status=400)
    job = AuctionRefreshJob.objects.filter(pk=job_id, user=request.user).first()
    if not job:
        return JsonResponse({"error": "Actualización no encontrada."}, status=404)
    percent = round(job.processed_count * 100 / job.total_count) if job.total_count else 0
    return JsonResponse({
        "job": {
            "id": job.id,
            "mode": job.mode,
            "status": job.status,
            "processed_count": job.processed_count,
            "total_count": job.total_count,
            "percent": min(percent, 100),
            "auction_count": job.auction_count,
            "new_cards_count": job.new_cards_count,
            "progress_label": job.progress_label,
            "error": job.error,
        },
    })


@require_POST
def save_auction_filter(request):
    from django.http import QueryDict

    name = request.POST.get("name", "").strip()
    if not 1 <= len(name) <= 60:
        messages.error(request, "Pon un nombre de entre 1 y 60 caracteres.")
        return redirect("auctions_list")
    supplied = QueryDict(request.POST.get("query", "").lstrip("?"))
    allowed = {"player", "teams", "positions", "status", "has_bid", "favorites", "per_page", "end_order"}
    clean = QueryDict("", mutable=True)
    for key in allowed:
        for value in supplied.getlist(key):
            if len(value) <= 180:
                clean.appendlist(key, value)
    AuctionFilterPreset.objects.update_or_create(user=request.user, name=name, defaults={"query_string": clean.urlencode()})
    messages.success(request, f'Filtro "{name}" guardado.')
    target = reverse("auctions_list")
    return redirect(f"{target}?{clean.urlencode()}" if clean else target)


@require_POST
def delete_auction_filter(request):
    preset = AuctionFilterPreset.objects.filter(user=request.user, id=request.POST.get("preset_id")).first()
    if preset:
        preset.delete()
        messages.success(request, "Filtro guardado eliminado.")
    next_path = request.POST.get("next", "")
    auctions_path = reverse("auctions_list")
    return redirect(next_path if next_path.startswith(auctions_path) else auctions_path)


@require_POST
def enqueue_batch_bids(request):
    """Guarda un lote para que el worker lo procese sin bloquear el navegador."""
    import listar_subastas

    form = BatchBidForm(request.POST)
    if not form.is_valid():
        return JsonResponse({"error": "Revisa los identificadores y los importes antes de confirmar."}, status=400)
    try:
        request_key = uuid.UUID(request.POST.get("request_key", ""))
    except (TypeError, ValueError, AttributeError):
        return JsonResponse({"error": "La solicitud de puja no es válida."}, status=400)
    existing = BidBatchJob.objects.filter(user=request.user, request_key=request_key).first()
    if existing:
        return JsonResponse({"job_id": existing.id, "status": existing.status, "total": existing.total_count}, status=202)
    cached_market = listar_subastas.load_auction_cache() or {}
    player_by_auction = {row.get("auction_id"): row.get("player", "Jugador desconocido") for row in cached_market.get("auctions", [])}
    bids = form.cleaned_data["bids"]
    with transaction.atomic():
        job = BidBatchJob.objects.create(user=request.user, request_key=request_key, total_count=len(bids))
        BidBatchItem.objects.bulk_create([
            BidBatchItem(job=job, position=index, auction_id=data["auction_id"],
                         player_name=player_by_auction.get(data["auction_id"], f"Puja {index}"),
                         euros=data["euros"], use_credit=bool(data["use_credit"]), currency=data["currency"])
            for index, data in enumerate(bids, start=1)
        ])
    return JsonResponse({"job_id": job.id, "status": job.status, "total": job.total_count}, status=202)


@require_GET
def bid_jobs_status(request):
    try:
        job_ids = list(dict.fromkeys(int(value) for value in request.GET.get("ids", "").split(",") if value.strip()))[:30]
    except ValueError:
        return JsonResponse({"error": "Identificadores no válidos."}, status=400)
    jobs = BidBatchJob.objects.filter(user=request.user, id__in=job_ids).prefetch_related("items")
    return JsonResponse({"jobs": [{
        "id": job.id, "status": job.status, "total": job.total_count,
        "successes": job.success_count, "failures": job.failure_count,
        "items": [{
            "player": item.player_name,
            "auction_id": item.auction_id,
            "status": item.status,
            "error": item.error,
            "market": item.market_status,
        } for item in job.items.all()],
    } for job in jobs]})


def toggle_favorite_player(request):
    """Añade o elimina un jugador de los favoritos del usuario autenticado."""
    import re

    if request.method != "POST":
        return JsonResponse({"error": "Método no permitido"}, status=405)
    player_slug = request.POST.get("player_slug", "").strip()
    player_name = request.POST.get("player_name", "").strip()
    if not re.fullmatch(r"[a-z0-9-]{1,180}", player_slug) or not 1 <= len(player_name) <= 180:
        return JsonResponse({"error": "Jugador no válido"}, status=400)

    favorite, created = FavoritePlayer.objects.get_or_create(
        user=request.user,
        player_slug=player_slug,
        defaults={"player_name": player_name},
    )
    if not created:
        favorite.delete()
    return JsonResponse({"favorite": created})


def _classify_token_price_deal(deal):
    """Devuelve la presentación del origen de una venta registrada por Sorare."""
    deal = deal or {}
    typename = deal.get("__typename")
    offer_type = deal.get("type")
    sender_cards = (deal.get("senderSide") or {}).get("anyCards") or []
    receiver_cards = (deal.get("receiverSide") or {}).get("anyCards") or []

    if typename == "TokenAuction":
        return "auction", "fa-gavel", "Subasta"
    if typename == "TokenPrimaryOffer":
        return "instant", "fa-bolt", "Compra instantánea"
    if typename == "TokenOffer" and sender_cards and receiver_cards:
        return "trade", "fa-right-left", "Intercambio entre managers"
    if typename == "TokenOffer" and offer_type == "SINGLE_BUY_OFFER":
        return "public", "fa-bullhorn", "Oferta pública"
    if typename == "TokenOffer" and offer_type == "SINGLE_SALE_OFFER":
        return "instant", "fa-bolt", "Compra instantánea"
    if typename == "TokenOffer" and offer_type == "DIRECT_OFFER":
        return "direct", "fa-handshake", "Oferta directa"
    if typename == "TokenOffer":
        return "direct", "fa-handshake", "Oferta entre managers"
    return "trade", "fa-right-left", "Operación entre managers"


def auction_price_history(request):
    """Últimas cinco ventas Rare 2026 del jugador solicitado."""
    import re
    from sorare_utils import build_headers, get_recent_prices

    player_slug = request.GET.get("player_slug", "").strip()
    if not re.fullmatch(r"[a-z0-9-]{1,160}", player_slug):
        return JsonResponse({"error": "Jugador no válido"}, status=400)

    try:
        prices = get_recent_prices(
            player_slug,
            rarity="rare",
            season=2026,
            first=5,
            headers=build_headers(),
        )
    except Exception as exc:
        return JsonResponse({"error": str(exc)}, status=502)

    sales = []
    for price in prices[:5]:
        deal = price.get("deal") or {}
        kind, icon, label = _classify_token_price_deal(deal)
        eur_cents = (price.get("amounts") or {}).get("eurCents")
        sales.append(
            {
                "date": price.get("date"),
                "eur": eur_cents / 100 if eur_cents is not None else None,
                "kind": kind,
                "icon": icon,
                "label": label,
            }
        )
    return JsonResponse({"sales": sales, "season": "2026-2027", "rarity": "Rare"})


@require_GET
def sales_price_history(request):
    """Últimas ventas comparables para una carta del inventario de Ventas."""
    import re
    from sorare_utils import build_headers, get_recent_prices

    player_slug = request.GET.get("player_slug", "").strip()
    rarity = request.GET.get("rarity", "").strip().lower()
    mode = request.GET.get("mode", "").strip().lower()
    try:
        season_year = int(request.GET.get("season_year", ""))
    except ValueError:
        season_year = 0
    if not re.fullmatch(r"[a-z0-9-]{1,160}", player_slug):
        return JsonResponse({"error": "Jugador no válido"}, status=400)
    if rarity not in {"limited", "rare", "super_rare"} or mode not in {"in_season", "classic"}:
        return JsonResponse({"error": "Comparación no válida"}, status=400)
    if mode == "in_season" and not 2000 <= season_year <= 2100:
        return JsonResponse({"error": "Temporada no válida"}, status=400)

    try:
        prices = get_recent_prices(
            player_slug,
            rarity=rarity,
            season=season_year if mode == "in_season" else None,
            first=5,
            season_eligibility="IN_SEASON" if mode == "in_season" else "CLASSIC",
            headers=build_headers(),
        )
    except Exception as exc:
        return JsonResponse({"error": str(exc)}, status=502)

    comparable = []
    for price in prices:
        sold_card = price.get("card") or {}
        sold_in_season = bool(sold_card.get("inSeasonEligible"))
        if (mode == "in_season") != sold_in_season:
            continue
        deal = price.get("deal") or {}
        kind, icon, label = _classify_token_price_deal(deal)
        eur_cents = (price.get("amounts") or {}).get("eurCents")
        comparable.append({
            "date": price.get("date"),
            "eur": eur_cents / 100 if eur_cents is not None else None,
            "kind": kind,
            "icon": icon,
            "label": label,
            "season_year": sold_card.get("seasonYear"),
        })
        if len(comparable) == 5:
            break

    rarity_label = {"limited": "Limited", "rare": "Rare", "super_rare": "Super Rare"}[rarity]
    return JsonResponse({
        "sales": comparable,
        "rarity": rarity_label,
        "mode": "In season" if mode == "in_season" else "Classic",
    })


@require_POST
def auction_bid_comparisons(request):
    """Última venta comparable para los jugadores incluidos en un resumen."""
    import json
    import re
    from sorare_utils import build_headers, get_latest_prices

    try:
        body = json.loads(request.body)
        raw_slugs = body.get("player_slugs", [])
    except (json.JSONDecodeError, AttributeError):
        return JsonResponse({"error": "La solicitud de comparación no es válida."}, status=400)
    if not isinstance(raw_slugs, list):
        return JsonResponse({"error": "La lista de jugadores no es válida."}, status=400)

    player_slugs = list(dict.fromkeys(str(slug).strip() for slug in raw_slugs))
    if not 1 <= len(player_slugs) <= 20 or any(
        not re.fullmatch(r"[a-z0-9-]{1,160}", slug) for slug in player_slugs
    ):
        return JsonResponse({"error": "Selecciona entre 1 y 20 jugadores válidos."}, status=400)

    cache_keys = {slug: f"auction-last-price:rare:2026:{slug}" for slug in player_slugs}
    cached = cache.get_many(cache_keys.values())
    missing = [slug for slug in player_slugs if cache_keys[slug] not in cached]
    if missing:
        try:
            latest = get_latest_prices(
                missing,
                rarity="rare",
                season=2026,
                headers=build_headers(),
            )
        except Exception as exc:
            return JsonResponse({"error": str(exc)}, status=502)
        new_cache_values = {
            cache_keys[slug]: (latest.get(slug) or {})
            for slug in missing
        }
        cache.set_many(new_cache_values, timeout=300)
        cached.update(new_cache_values)

    comparisons = {}
    for slug in player_slugs:
        price = cached.get(cache_keys[slug]) or {}
        eur_cents = (price.get("amounts") or {}).get("eurCents")
        kind, _icon, label = _classify_token_price_deal(price.get("deal"))
        comparisons[slug] = {
            "eur": eur_cents / 100 if eur_cents is not None else None,
            "date": price.get("date"),
            "kind": kind if price else None,
            "label": label if price else None,
        }
    return JsonResponse({"comparisons": comparisons})


def offers_received(request):
    """Muestra las ofertas recibidas pendientes."""
    import listar_ofertas_recibidas

    offers = []
    eth_rate = 0
    error = None
    token_expired = False
    try:
        offers, eth_rate = listar_ofertas_recibidas.fetch_pending_offers_received()
    except Exception as e:
        error = str(e)
        lowered = error.lower()
        if "signature has expired" in lowered or "unauthorized" in lowered:
            token_expired = True

    return render(
        request,
        "dashboard/offers_received.html",
        {
            "offers": offers,
            "error": error,
            "total": len(offers),
            "eth_rate": eth_rate,
            "token_expired": token_expired,
        },
    )


@csrf_exempt
def offers_market_prices(request):
    """AJAX endpoint: calcula precios mínimos de mercado para una lista de asset_ids."""
    import json
    from sorare_utils import build_headers, fetch_exchange_rates, get_all_min_prices_for_player

    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)

    try:
        body = json.loads(request.body)
        asset_ids = body.get("asset_ids", [])
    except (json.JSONDecodeError, AttributeError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    headers = build_headers()
    rates = fetch_exchange_rates()
    results = {}
    for asset_id in asset_ids:
        if not asset_id or asset_id in results:
            continue
        prices = get_all_min_prices_for_player(asset_id, headers=headers, rates=rates)
        results[asset_id] = prices

    return JsonResponse({"prices": results})


def refresh_token(request):
    """Renueva el JWT usando las credenciales privadas y un único código MFA."""
    if request.method == "POST":
        result = token_service.refresh_with_otp(request.POST.get("otp_code", ""))
        if result["status"] == "success":
            messages.success(request, "Token de Sorare renovado y guardado correctamente.")
            return redirect("refresh_token")
        messages.error(request, f"No se pudo renovar el token: {result['message']}")

    return render(
        request,
        "dashboard/token.html",
        {
            "status": token_service.token_status(),
        },
    )


@require_GET
def shared_movements(request, token):
    """Movimientos en solo lectura para quien tenga el enlace."""
    link = MovementShareLink.objects.filter(token=token, revoked_at__isnull=True).select_related("user").first()
    if not link:
        raise Http404("Enlace no válido")
    request.user = link.user
    response = movements(request, shared=True)
    response["X-Robots-Tag"] = "noindex, nofollow"
    response["Referrer-Policy"] = "no-referrer"
    return response


@require_POST
def create_movement_share(request):
    if not MovementShareLink.objects.filter(user=request.user, revoked_at__isnull=True).exists():
        MovementShareLink.objects.create(user=request.user, token=secrets.token_urlsafe(24))
    return redirect("movements")


@require_POST
def revoke_movement_share(request):
    MovementShareLink.objects.filter(user=request.user, revoked_at__isnull=True).update(revoked_at=timezone.now())
    return redirect("movements")
