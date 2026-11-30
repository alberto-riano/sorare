"""Propuestas de venta para las cartas In-Season.

Para cada carta In-Season propia decide si merece la pena ponerla a la venta y a
qué precio. La decisión es una suma de puntos con motivos legibles, de forma que
el panel pueda explicar cada propuesta:

* Múltiplo de mercado (sólo rojas y azules): suelo In-Season de su rareza frente
  al suelo In-Season de la rareza inferior (amarillas para rojas, rojas para
  azules). Cuanto más cara está la rareza respecto a la inferior, más interesa.
* Nivel de la carta: una carta de nivel alto pierde valor de juego al venderla.
* Primer propietario: ser el primer dueño da rayos de colección que se pierden.
* Precio de compra (si está en el historial): evita vender con pérdidas.

El precio propuesto queda siempre un poco por debajo del suelo actual de su
rareza para que la carta se venda. Sólo se consultan datos; no se publica nada.
"""

from __future__ import annotations

import math
import time
from datetime import datetime
from typing import Callable

RARITIES = ("limited", "rare", "super_rare")
RARITY_LABELS = {"limited": "Amarilla", "rare": "Roja", "super_rare": "Azul"}
# Rareza con la que se compara cada carta para saber si está "cara".
REFERENCE_RARITY = {"rare": "limited", "super_rare": "rare"}

# Porcentaje por debajo del suelo actual al que se propone vender.
UNDERCUT = 0.03
# Si nadie más vende esa rareza, se propone este múltiplo de la rareza inferior.
TARGET_MULTIPLE_WITHOUT_FLOOR = 5.0
# (múltiplo mínimo, puntos, texto). Se aplica el primer tramo que se cumpla.
MULTIPLE_STEPS = (
    (6.0, 3, "muy por encima"),
    (4.5, 2, "bastante por encima"),
    (3.5, 1, "algo por encima"),
)
LOW_MULTIPLE_POINTS = -2
PROFIT_MARGIN_BONUS = 1.25

SELL_THRESHOLD = 2
DOUBT_THRESHOLD = 0

VERDICT_ORDER = {"sell": 0, "doubt": 1, "keep": 2, "no_data": 3, "blocked": 4}
VERDICT_LABELS = {
    "sell": "Vender",
    "doubt": "Dudosa",
    "keep": "No vender",
    "no_data": "Sin datos",
    "blocked": "No vendible",
}


def _round_price(value: float) -> float:
    """Redondea hacia abajo a céntimos."""
    return math.floor(value * 100 + 1e-9) / 100


def undercut_price(floor: float) -> float:
    """Precio un poco por debajo del suelo, siempre al menos un céntimo menos."""
    price = _round_price(floor * (1 - UNDERCUT))
    if price >= floor:
        price = _round_price(floor - 0.01)
    return max(price, 0.01)


def market_floors(offers: list[dict], own_asset_ids: set[str], rates=None, to_eur_cents=None) -> dict:
    """Suelo In-Season por rareza a partir de las ofertas activas de un jugador.

    Sólo cuenta ofertas de una única carta In-Season que no sean nuestras.
    Devuelve ``{rareza: {"floor": float|None, "count": int}}``.
    """
    if to_eur_cents is None:
        from sorare_utils import to_eur_cents as _to_eur_cents
        to_eur_cents = _to_eur_cents
    prices: dict[str, list[float]] = {rarity: [] for rarity in RARITIES}
    for offer in offers or []:
        cards = (offer.get("senderSide") or {}).get("anyCards") or []
        if len(cards) != 1:
            continue
        card = cards[0]
        rarity = str(card.get("rarityTyped") or "").lower()
        if rarity not in prices or not card.get("inSeasonEligible"):
            continue
        if card.get("assetId") in own_asset_ids:
            continue
        cents = to_eur_cents((offer.get("receiverSide") or {}).get("amounts"), rates)
        if cents is None or cents == float("inf") or cents <= 0:
            continue
        prices[rarity].append(int(cents) / 100)
    return {
        rarity: {"floor": round(min(values), 2) if values else None, "count": len(values)}
        for rarity, values in prices.items()
    }


def purchase_prices(movements: list[dict]) -> dict[str, dict]:
    """Último precio pagado por cada carta comprada sola (historial de movimientos)."""
    purchases: dict[str, dict] = {}
    for movement in movements or []:
        if (movement.get("cash_direction") or movement.get("direction")) != "purchase":
            continue
        cards = movement.get("received_cards") or movement.get("cards") or []
        if len(cards) != 1:
            continue
        asset_id = cards[0].get("asset_id")
        eur = movement.get("gross_eur") or 0
        if not asset_id or eur <= 0:
            continue
        occurred_at = str(movement.get("occurred_at") or "")
        previous = purchases.get(asset_id)
        if previous and previous["date"] >= occurred_at:
            continue
        purchases[asset_id] = {"eur": round(float(eur), 2), "date": occurred_at}
    return purchases


def _grade_points(grade: int) -> tuple[int, str]:
    if grade <= 1:
        return 1, f"Nivel {grade}: apenas pierdes progreso"
    if grade <= 3:
        return 0, f"Nivel {grade}: nivel medio"
    if grade <= 5:
        return -1, f"Nivel {grade}: ya tiene un nivel alto"
    return -2, f"Nivel {grade}: nivel muy alto"


def _first_owner_points(first_owner) -> tuple[int, str]:
    if first_owner is True:
        return -2, "Eres el primer propietario"
    if first_owner is False:
        return 1, "No eres el primer propietario"
    return 0, "No se sabe si eres el primer propietario"


def _fmt(value: float) -> str:
    return f"{value:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".") + " €"


def evaluate_card(card: dict, floors: dict, purchase: dict | None = None) -> dict:
    """Puntúa una carta y propone precio. ``floors`` viene de ``market_floors``."""
    rarity = card.get("rarity")
    grade = int(card.get("grade") or 0)
    own = (floors or {}).get(rarity) or {}
    floor = own.get("floor")
    reference_rarity = REFERENCE_RARITY.get(rarity)
    reference = ((floors or {}).get(reference_rarity) or {}).get("floor") if reference_rarity else None

    result = {
        **card,
        "floor": floor,
        "floor_count": own.get("count", 0),
        "reference_rarity": reference_rarity,
        "reference_label": RARITY_LABELS.get(reference_rarity, ""),
        "reference_floor": reference,
        "multiple": None,
        "proposed_price": None,
        "purchase_eur": (purchase or {}).get("eur"),
        "score": 0,
        "reasons": [],
    }

    if card.get("blocked"):
        result.update(verdict="blocked", reasons=[{"points": 0, "text": card.get("blocked_reason") or "No vendible"}])
        return _finish(result)

    reasons: list[dict] = []

    def add(points: int, text: str) -> None:
        reasons.append({"points": points, "text": text})

    if floor is not None:
        proposed = undercut_price(floor)
        add(0, f"Suelo actual {_fmt(floor)} ({own.get('count', 0)} a la venta): propuesta un {round(UNDERCUT * 100)} % por debajo")
    elif reference is not None:
        proposed = _round_price(reference * TARGET_MULTIPLE_WITHOUT_FLOOR)
        add(1, f"Nadie más la vende: propuesta {TARGET_MULTIPLE_WITHOUT_FLOOR:g}× la {RARITY_LABELS[reference_rarity].lower()} ({_fmt(reference)})")
    else:
        result.update(verdict="no_data", reasons=[{"points": 0, "text": "No hay ofertas In-Season de este jugador con las que calcular precio"}])
        return _finish(result)
    result["proposed_price"] = proposed

    if reference_rarity:
        label = RARITY_LABELS[reference_rarity].lower()
        if reference is None:
            add(0, f"No hay {label}s In-Season a la venta para comparar")
        elif floor is not None:
            multiple = round(floor / reference, 1)
            result["multiple"] = multiple
            for minimum, points, text in MULTIPLE_STEPS:
                if multiple >= minimum:
                    add(points, f"El suelo está {multiple:g}× la {label} ({_fmt(reference)}): {text}")
                    break
            else:
                add(LOW_MULTIPLE_POINTS, f"El suelo sólo está {multiple:g}× la {label} ({_fmt(reference)})")
        else:
            result["multiple"] = TARGET_MULTIPLE_WITHOUT_FLOOR

    add(*_grade_points(grade))
    add(*_first_owner_points(card.get("first_owner")))

    purchase_eur = result["purchase_eur"]
    if purchase_eur:
        if proposed < purchase_eur:
            add(-1, f"La compraste por {_fmt(purchase_eur)}: perderías {_fmt(purchase_eur - proposed)}")
        elif proposed >= purchase_eur * PROFIT_MARGIN_BONUS:
            add(1, f"La compraste por {_fmt(purchase_eur)}: ganarías {_fmt(proposed - purchase_eur)}")
        else:
            add(0, f"La compraste por {_fmt(purchase_eur)}: margen pequeño")

    score = sum(reason["points"] for reason in reasons)
    result["score"] = score
    result["reasons"] = reasons
    if score >= SELL_THRESHOLD:
        result["verdict"] = "sell"
    elif score >= DOUBT_THRESHOLD:
        result["verdict"] = "doubt"
    else:
        result["verdict"] = "keep"
    return _finish(result)


def _finish(result: dict) -> dict:
    result["verdict_label"] = VERDICT_LABELS[result["verdict"]]
    result["rarity_label"] = RARITY_LABELS.get(result.get("rarity"), result.get("rarity") or "")
    return result


def sort_proposals(rows: list[dict]) -> list[dict]:
    return sorted(
        rows,
        key=lambda row: (
            VERDICT_ORDER.get(row.get("verdict"), 9),
            -(row.get("score") or 0),
            -(row.get("proposed_price") or 0),
            str(row.get("player") or ""),
        ),
    )


def normalize_owned_card(card: dict, lineup_slugs: set[str]) -> dict:
    """Pasa una carta de ``fetch_cards_and_lineups`` al formato de propuestas."""
    player = card.get("anyPlayer") or {}
    team = card.get("anyTeam") or {}
    collection_cards = card.get("cardCollectionCards") or []
    first_owner = None
    if collection_cards:
        breakdown = collection_cards[0].get("scoreBreakdown") or {}
        if "firstOwner" in breakdown and breakdown.get("firstOwner") is not None:
            first_owner = bool(breakdown.get("firstOwner"))
    reasons = []
    if card.get("slug") in lineup_slugs:
        reasons.append("En lineup")
    if (card.get("tradeableStatus") or "YES") != "YES":
        reasons.append("En vault")
    if (card.get("liveSingleSaleOffer") or {}).get("id"):
        reasons.append("Ya está a la venta")
    return {
        "asset_id": card.get("assetId") or "",
        "card_slug": card.get("slug") or "",
        "player": player.get("displayName") or card.get("name") or "Jugador",
        "player_slug": player.get("slug") or "",
        "player_picture_url": player.get("squaredPictureUrl") or "",
        "team": team.get("name") or "-",
        "team_picture_url": team.get("pictureUrl") or "",
        "rarity": str(card.get("rarityTyped") or "").lower(),
        "serial_number": card.get("serialNumber"),
        "grade": int(card.get("grade") or 0),
        "first_owner": first_owner,
        "blocked": bool(reasons),
        "blocked_reason": " · ".join(reasons),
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


def collect_sale_proposals(
    *,
    movements: list[dict] | None = None,
    progress: Callable[[int, int, str], None] | None = None,
) -> dict:
    """Descarga las cartas In-Season y el mercado de sus jugadores y puntúa cada una."""
    from cartas_para_vender import fetch_cards_and_lineups
    from sorare_utils import build_headers, fetch_exchange_rates, get_live_single_sale_offers

    headers = build_headers()
    rates = fetch_exchange_rates()
    owned: list[dict] = []
    own_asset_ids: set[str] = set()
    for rarity in RARITIES:
        if progress:
            progress(0, 0, f"Descargando tus cartas {RARITY_LABELS[rarity].lower()}s")
        cards, lineup_slugs = _with_retries(fetch_cards_and_lineups, headers, rarity=rarity)
        for card in cards:
            if card.get("assetId"):
                own_asset_ids.add(card["assetId"])
            if card.get("inSeasonEligible"):
                owned.append(normalize_owned_card(card, lineup_slugs))

    players = sorted({card["player_slug"] for card in owned if card["player_slug"] and not card["blocked"]})
    names = {card["player_slug"]: card["player"] for card in owned}
    floors_by_player: dict[str, dict] = {}
    failed_players: list[str] = []
    for index, slug in enumerate(players, start=1):
        try:
            offers = _with_retries(get_live_single_sale_offers, slug, headers=headers)
            floors_by_player[slug] = market_floors(offers, own_asset_ids, rates)
        except Exception:  # noqa: BLE001 - un jugador fallido no debe tumbar el cálculo
            failed_players.append(names.get(slug, slug))
        if progress:
            progress(index, len(players), names.get(slug, slug))
        time.sleep(0.15)

    purchases = purchase_prices(movements or [])
    rows = [
        evaluate_card(card, floors_by_player.get(card["player_slug"], {}), purchases.get(card["asset_id"]))
        for card in owned
    ]
    rows = sort_proposals(rows)
    return {
        "cards": rows,
        "failed_players": failed_players,
        "computed_at": datetime.now().isoformat(timespec="seconds"),
    }
