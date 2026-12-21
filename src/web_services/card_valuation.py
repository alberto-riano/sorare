"""Saldo de cartas de un periodo y su valor de mercado prudente.

El saldo dice qué cartas tienes ahora que no tenías al empezar el periodo y cuáles
tenías y ya no. El valor de cada carta es el menor de tres precios, para no
sobrevalorar nunca:

* El suelo: la venta activa más barata de esa misma carta (jugador, rareza,
  temporada y si es In-Season o Classic).
* 4,5 veces el suelo de la rareza anterior del mismo jugador (amarilla para roja,
  roja para azul, azul para única).
* La más baja de las 3 últimas ofertas públicas completadas del último mes.

Si no hay ninguna referencia, la carta queda sin valorar. Solo se leen datos.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Callable

RARITY_ORDER = ("limited", "rare", "super_rare", "unique")
RARITY_LABELS = {"limited": "amarillas", "rare": "rojas", "super_rare": "azules", "unique": "únicas"}
LOWER_RARITY = {"rare": "limited", "super_rare": "rare", "unique": "super_rare"}
LOWER_RARITY_MULTIPLE = 4.5
RECENT_PUBLIC_OFFERS = 3
RECENT_PUBLIC_OFFERS_DAYS = 30


def _timestamp(value) -> str:
    return str(value or "")


def _card_key(card: dict) -> str:
    return str(card.get("asset_id") or "") or "|".join((
        str(card.get("player_slug") or card.get("player") or ""),
        str(card.get("rarity") or ""),
        str(card.get("serial_number") or ""),
        str(card.get("season_year") or ""),
    ))


def _card_events(movement: dict) -> list[tuple[int, dict]]:
    """(+1 entra / −1 sale, carta) de un movimiento."""
    direction = movement.get("direction")
    cash_direction = movement.get("cash_direction") or direction
    if direction in {"reward", "craft"}:
        return [(1, card) for card in movement.get("received_cards") or movement.get("cards") or []]
    if movement.get("sent_cards") or movement.get("received_cards"):
        return (
            [(-1, card) for card in movement.get("sent_cards") or []]
            + [(1, card) for card in movement.get("received_cards") or []]
        )
    if cash_direction == "sale":
        return [(-1, card) for card in movement.get("cards") or []]
    if cash_direction == "purchase":
        return [(1, card) for card in movement.get("cards") or []]
    return []


def card_ledger(movements: list[dict]) -> dict:
    """Cartas ganadas y perdidas en los movimientos dados (ya filtrados por periodo).

    Una carta que entra y vuelve a salir en el periodo, o que sale y vuelve a
    entrar, no cambia el saldo. Devuelve ``{"gained": [...], "lost": [...]}``.
    """
    events: dict[str, list[tuple[str, int, dict]]] = {}
    for movement in movements or []:
        when = _timestamp(movement.get("occurred_at"))
        for sign, card in _card_events(movement):
            key = _card_key(card)
            if key:
                events.setdefault(key, []).append((when, sign, card))
    gained, lost = [], []
    for key, items in events.items():
        items.sort(key=lambda item: (item[0], item[1]))
        first, last = items[0][1], items[-1][1]
        card = dict(items[-1][2])
        card["key"] = key
        if first > 0 and last > 0:
            gained.append(card)
        elif first < 0 and last < 0:
            lost.append(card)
    order = {rarity: index for index, rarity in enumerate(RARITY_ORDER)}
    for cards in (gained, lost):
        cards.sort(key=lambda card: (order.get(card.get("rarity"), 9), str(card.get("player") or "").casefold()))
    return {"gained": gained, "lost": lost}


def ledger_counts(cards: list[dict]) -> list[dict]:
    """Recuento por rareza, separado en In-Season y Classic."""
    rows = []
    for rarity in RARITY_ORDER:
        same = [card for card in cards if card.get("rarity") == rarity]
        if not same:
            continue
        rows.append({
            "rarity": rarity,
            "label": RARITY_LABELS[rarity],
            "count": len(same),
            "in_season": sum(bool(card.get("in_season")) for card in same),
            "classic": sum(not card.get("in_season") for card in same),
        })
    return rows


def _season_key(card: dict) -> tuple:
    in_season = bool(card.get("in_season"))
    # In-Season es siempre la temporada actual; en Classic cada temporada tiene su mercado.
    return (in_season, None if in_season else card.get("season_year"))


def market_floors(offers: list[dict], exclude_asset_ids: set[str], to_eur_cents) -> dict:
    """Suelo por (rareza, In-Season, temporada) a partir de las ventas activas de un jugador."""
    floors: dict[tuple, float] = {}
    for offer in offers or []:
        cards = (offer.get("senderSide") or {}).get("anyCards") or []
        if len(cards) != 1:
            continue
        card = cards[0]
        if str(card.get("assetId") or "") in exclude_asset_ids:
            continue
        cents = to_eur_cents((offer.get("receiverSide") or {}).get("amounts"))
        if cents is None or cents <= 0:
            continue
        in_season = bool(card.get("inSeasonEligible"))
        key = (str(card.get("rarityTyped") or "").lower(), in_season, None if in_season else card.get("seasonYear"))
        floors[key] = min(floors.get(key, float("inf")), int(cents) / 100)
    return floors


def _parse_date(value) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def recent_public_offer_price(
    prices: list[dict], to_eur_cents, *, now: datetime | None = None,
) -> tuple[float | None, list[float]]:
    """La más baja de las 3 últimas ofertas públicas completadas (SINGLE_BUY_OFFER) del último mes."""
    since = (now or datetime.now(timezone.utc)) - timedelta(days=RECENT_PUBLIC_OFFERS_DAYS)
    values = []
    for price in sorted(prices or [], key=lambda item: str(item.get("date") or ""), reverse=True):
        deal = price.get("deal") or {}
        if deal.get("__typename") != "TokenOffer" or deal.get("type") != "SINGLE_BUY_OFFER":
            continue
        when = _parse_date(price.get("date"))
        if when is None or when < since:
            continue
        cents = to_eur_cents(price.get("amounts"))
        if cents is None or cents <= 0:
            continue
        values.append(round(int(cents) / 100, 2))
        if len(values) == RECENT_PUBLIC_OFFERS:
            break
    return (min(values) if values else None), values


def value_card(card: dict, floors: dict, recent: float | None, recent_values: list[float] | None = None) -> dict:
    """Valor prudente de una carta: el menor de sus referencias disponibles."""
    rarity = str(card.get("rarity") or "")
    in_season, season = _season_key(card)
    references = {}
    floor = floors.get((rarity, in_season, season))
    if floor is not None and floor != float("inf"):
        references["floor"] = round(floor, 2)
    lower = LOWER_RARITY.get(rarity)
    lower_floor = floors.get((lower, in_season, season)) if lower else None
    if lower_floor is not None and lower_floor != float("inf"):
        references["lower_multiple"] = round(lower_floor * LOWER_RARITY_MULTIPLE, 2)
    if recent is not None:
        references["public_offers"] = recent
    value = min(references.values()) if references else None
    return {
        "value": value,
        "references": references,
        "recent_public_offers": list(recent_values or []),
        "basis": min(references, key=references.get) if references else "",
    }


def _with_retries(call: Callable, *args, **kwargs):
    delays = (5, 15, 30)
    for attempt in range(len(delays) + 1):
        try:
            return call(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - la API devuelve errores variados
            if "429" in str(exc) and attempt < len(delays):
                time.sleep(delays[attempt])
                continue
            raise


def collect_card_values(
    cards: list[dict],
    *,
    progress: Callable[[int, int, str], None] | None = None,
) -> dict:
    """Valora una lista de cartas consultando el mercado jugador a jugador."""
    from sorare_utils import (
        build_headers, fetch_exchange_rates, get_live_single_sale_offers, get_recent_prices, to_eur_cents,
    )

    headers = build_headers()
    rates = fetch_exchange_rates()

    def eur_cents(amounts):
        return to_eur_cents(amounts, rates)

    by_player: dict[str, list[dict]] = {}
    for card in cards or []:
        slug = str(card.get("player_slug") or "")
        if slug and card.get("rarity") in RARITY_ORDER:
            by_player.setdefault(slug, []).append(card)
    own_assets = {str(card.get("asset_id") or "") for card in cards or [] if card.get("asset_id")}
    values: dict[str, dict] = {}
    failed: list[str] = []
    players = sorted(by_player)
    for index, slug in enumerate(players, start=1):
        player_cards = by_player[slug]
        name = str(player_cards[0].get("player") or slug)
        try:
            offers = _with_retries(get_live_single_sale_offers, slug, headers=headers)
            floors = market_floors(offers, own_assets, eur_cents)
            recent_cache: dict[tuple, tuple] = {}
            for card in player_cards:
                rarity = str(card.get("rarity"))
                in_season, season = _season_key(card)
                cache_key = (rarity, in_season, season)
                if cache_key not in recent_cache:
                    prices = _with_retries(
                        get_recent_prices, slug, rarity,
                        season=None if in_season else card.get("season_year"),
                        headers=headers, first=20,
                        season_eligibility="IN_SEASON" if in_season else "CLASSIC",
                    )
                    recent_cache[cache_key] = recent_public_offer_price(prices, eur_cents)
                recent, recent_values = recent_cache[cache_key]
                values[_card_key(card)] = value_card(card, floors, recent, recent_values)
        except Exception:  # noqa: BLE001 - un jugador fallido no debe tumbar el cálculo
            failed.append(name)
        if progress:
            progress(index, len(players), name)
        time.sleep(0.15)
    return {
        "values": values,
        "failed_players": failed,
        "computed_at": datetime.now().isoformat(timespec="seconds"),
    }


def valuation_cards(movements: list[dict]) -> list[dict]:
    """Todas las cartas distintas que aparecen en el historial, para valorarlas una vez."""
    seen: dict[str, dict] = {}
    for movement in movements or []:
        for _sign, card in _card_events(movement):
            key = _card_key(card)
            if key and key not in seen:
                seen[key] = card
    return list(seen.values())


def ledger_value(cards: list[dict], values: dict[str, dict]) -> dict:
    """Suma el valor de unas cartas con la última valoración guardada."""
    total = 0.0
    unvalued = 0
    missing = 0
    for card in cards:
        valuation = values.get(card.get("key") or _card_key(card))
        if valuation is None:
            missing += 1
            continue
        if valuation.get("value") is None:
            unvalued += 1
            continue
        total += float(valuation["value"])
    return {"total": round(total, 2), "unvalued": unvalued, "missing": missing}
