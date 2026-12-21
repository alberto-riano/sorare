"""Auditoría de Movimientos: busca premios y gastos de Sorare que el panel no recoge.

Solo lee de la API (no compra, no vende, no reclama nada). Compara lo que Sorare
registra en sus propios históricos con lo que reconstruye ``collect_movement_history``
y escribe un informe en pantalla y en ``auditoria_movimientos.json``.

Uso (desde la raíz del repo, con config/config.txt válido):
    python src/auditar_movimientos.py [AAAA-MM-DD]
"""
from __future__ import annotations

import json
import os
import sys
import traceback
from collections import Counter, defaultdict
from datetime import date, datetime, time, timezone
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from sorare_utils import build_headers, graphql_request  # noqa: E402
from web_services.movement_history import collect_movement_history  # noqa: E402

MONEY = "amounts { eurCents usdCents wei referenceCurrency }"

ALL_ACCOUNT_ENTRIES_QUERY = """
query AuditAccountEntries($first: Int!, $after: String, $startDate: ISO8601DateTime) {
  currentUser {
    accountEntries(first: $first, after: $after, startDate: $startDate, sortType: DESC) {
      nodes {
        id date entryType provisional internal aasmState label
        amounts { eurCents usdCents wei referenceCurrency }
        tokenOperation {
          __typename
          ... on TokenBid { id }
          ... on TokenOffer { id }
          ... on TokenPrimaryOffer { id }
          ... on So5Reward { id }
          ... on TokenMonetaryReward { id }
        }
      }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""

FIXTURE_REWARDS_QUERY = """
query AuditFixtureRewards($eventType: So5FixtureEvent!, $last: Int!, $before: String) {
  so5 {
    allSo5Fixtures(last: $last, before: $before, eventType: $eventType, sport: FOOTBALL, future: false) {
      nodes {
        ... on So5Fixture {
          slug endDate rewardsDeliveryDate shortDisplayName
          mySo5Rewards {
            id aasmState coinAmount
            amount { eurCents usdCents wei referenceCurrency }
            rewardCards { anyCard { assetId slug } }
            rewards { __typename aasmState }
            conversionCredit { percentageDiscount maxDiscount { eurCents } }
            probabilisticBundle { id opened config { name rarity } }
            deliverableItems { quantity }
            rewardShopItems { quantity shopItem { name } }
            so5Leaderboard { displayName(short: true, withSeasonality: false) }
          }
        }
      }
      pageInfo { hasPreviousPage startCursor }
    }
  }
}
"""

ESSENCE_HISTORY_QUERY = """
query AuditEssence($rarity: Rarity!, $filterBy: CardShardsHistoryTransactionFilter, $first: Int!, $after: String) {
  currentUser {
    cardShardsHistoryTransactions(
      rarity: $rarity, sport: FOOTBALL, filterBy: $filterBy, first: $first, after: $after, orderBy: DESC
    ) {
      nodes { __typename id date label description totalQuantity }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""

CARD_OWNERSHIP_QUERY = """
query AuditCards($first: Int!, $after: String, $ownedSinceAfter: ISO8601DateTime, $transferredOutAfter: ISO8601DateTime) {
  currentUser {
    slug
    cards(first: $first, after: $after, sport: FOOTBALL,
          ownedSinceAfter: $ownedSinceAfter, transferredOutAfter: $transferredOutAfter) {
      nodes {
        assetId slug rarityTyped
        ownershipHistory { from transferType user { slug } amounts { eurCents wei referenceCurrency } }
      }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""

CONVERSION_CREDITS_QUERY = """
query AuditConversionCredits($first: Int!, $after: String) {
  currentUser {
    sportConversionCredits(first: $first, after: $after, sport: FOOTBALL, includeUsing: true) {
      nodes {
        id status endDate percentageDiscount singleUse
        maxDiscount { eurCents }
        totalDiscount { eurCents wei referenceCurrency }
        purchase { __typename ... on TokenAuction { id } ... on TokenPrimaryOffer { id } }
      }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""

EXTRAS_QUERY = """
query AuditExtras {
  currentUser {
    unclaimedSo5Rewards(sport: FOOTBALL) {
      id amount { eurCents } rewardCards { id } rewards { __typename }
      so5Fixture { shortDisplayName } so5Leaderboard { displayName(short: true, withSeasonality: false) }
    }
    cardsReferralRewards(first: 50, sport: FOOTBALL) {
      nodes { id claimableAt claimableState anyCard { assetId slug } conversionCredit { id } }
    }
    packs(first: 50, sport: FOOTBALL) { nodes { id buyingDate claimed cards { assetId slug } } }
    probabilisticBundles(first: 50, sport: FOOTBALL) {
      nodes { id opened openedAt config { name rarity } so5Reward { id } }
    }
    myWheelRewards(first: 50, sport: FOOTBALL) {
      nodes { __typename id aasmState probabilisticBundle { id openedAt config { name } } }
    }
    commonGemHistoryTransactions(first: 100) { nodes { id createdAt amount currency label } }
    inGameCurrencyBalances(sport: FOOTBALL) { currency amount }
  }
}
"""

# Origen de la carta en Sorare → ¿qué parte del panel debería tenerla?
COVERED_TRANSFERS = {
    "ENGLISH_AUCTION": "compras", "BUNDLED_ENGLISH_AUCTION": "compras",
    "DIRECT_OFFER": "compras/intercambios", "INSTANT_BUY": "compras",
    "SINGLE_BUY_OFFER": "compras", "SINGLE_SALE_OFFER": "compras",
    "SHARDS": "crafting", "REWARD": "recompensas",
}


def _ts(value) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _eur(amounts) -> float:
    return abs(int((amounts or {}).get("eurCents") or 0)) / 100


def _pages(query, path, variables, headers, *, stop=None, max_pages=60):
    cursor = None
    for _ in range(max_pages):
        data = graphql_request(query, {**variables, "after": cursor}, headers=headers)
        connection = data
        for key in path:
            connection = (connection or {}).get(key) or {}
        nodes = connection.get("nodes") or []
        yield from nodes
        info = connection.get("pageInfo") or {}
        if not info.get("hasNextPage") or (stop and stop(nodes)):
            return
        cursor = info.get("endCursor")


def section(report, name):
    def decorator(fn):
        def run(*args):
            print(f"\n=== {name} ===")
            try:
                report[name] = fn(*args)
            except Exception as exc:  # una sección rota no debe tapar las demás
                report[name] = {"error": str(exc)}
                print(f"  ERROR: {exc}")
                traceback.print_exc(limit=1)
        return run
    return decorator


def main() -> None:
    start = date.fromisoformat(sys.argv[1]) if len(sys.argv) > 1 else date(2026, 8, 12)
    cutoff = datetime.combine(start, time.min, tzinfo=ZoneInfo("Europe/Madrid")).astimezone(timezone.utc)
    cutoff_iso = cutoff.isoformat().replace("+00:00", "Z")
    headers = build_headers()
    report: dict = {"desde": start.isoformat()}

    print(f"Reconstruyendo Movimientos desde {start} (igual que el panel)…")
    movements = collect_movement_history(start_date=start, headers=headers)
    movement_ids = {str(m.get("id")) for m in movements}
    auction_ids = {str(m.get("auction_id")) for m in movements if m.get("auction_id")}
    panel_assets = defaultdict(set)
    for m in movements:
        for card in m.get("received_cards") or m.get("cards") or []:
            if card.get("asset_id"):
                panel_assets[str(card["asset_id"])].add(m.get("category") or "")
    panel_essence = Counter()
    for m in movements:
        if m.get("direction") == "reward":
            for item in m.get("essence") or []:
                panel_essence[item.get("rarity")] += int(item.get("quantity") or 0)
    panel_craft_spent = sum(int(m.get("essence_spent") or 0) for m in movements if m.get("category") == "crafting")
    print(f"  {len(movements)} movimientos en el panel")

    @section(report, "1. Apuntes de la cuenta (dinero)")
    def account_entries():
        groups = defaultdict(lambda: {"n": 0, "eur": 0.0, "fuera_del_panel": 0, "ejemplos": []})
        for entry in _pages(ALL_ACCOUNT_ENTRIES_QUERY, ["currentUser", "accountEntries"],
                            {"first": 100, "startDate": cutoff_iso}, headers):
            if entry.get("aasmState") != "CONFIRMED" or entry.get("provisional"):
                continue
            operation = entry.get("tokenOperation") or {}
            key = f"{entry.get('entryType')} / {operation.get('__typename') or '—'}"
            group = groups[key]
            group["n"] += 1
            group["eur"] += _eur(entry.get("amounts"))
            in_panel = str(operation.get("id") or "") in movement_ids | auction_ids
            if not in_panel:
                group["fuera_del_panel"] += 1
                if len(group["ejemplos"]) < 5:
                    group["ejemplos"].append({
                        "fecha": entry.get("date"), "eur": _eur(entry.get("amounts")),
                        "label": entry.get("label"), "operacion": operation.get("id"),
                    })
        for key, group in sorted(groups.items()):
            group["eur"] = round(group["eur"], 2)
            print(f"  {key:45} {group['n']:4} apuntes {group['eur']:10.2f} € · fuera del panel: {group['fuera_del_panel']}")
        return groups
    account_entries()

    @section(report, "2. Premios de jornada por tipo de competición")
    def fixture_rewards():
        result = {}
        for event_type in ("CLASSIC", "DAILY", "MEDIA_LEAGUE", "RANDOMIZED"):
            rows, cursor = [], None
            for _ in range(20):
                data = graphql_request(FIXTURE_REWARDS_QUERY, {"eventType": event_type, "last": 25, "before": cursor}, headers=headers)
                connection = (data.get("so5") or {}).get("allSo5Fixtures") or {}
                dates = []
                for fixture in connection.get("nodes") or []:
                    when = _ts(fixture.get("rewardsDeliveryDate") or fixture.get("endDate"))
                    if when:
                        dates.append(when)
                    if when and when < cutoff:
                        continue
                    for reward in fixture.get("mySo5Rewards") or []:
                        extras = []
                        if reward.get("conversionCredit"):
                            extras.append(f"crédito de conversión {reward['conversionCredit'].get('percentageDiscount')}")
                        if reward.get("probabilisticBundle"):
                            extras.append(f"caja {((reward['probabilisticBundle'].get('config') or {}).get('name'))}")
                        if reward.get("deliverableItems"):
                            extras.append(f"{len(reward['deliverableItems'])} objetos físicos")
                        if reward.get("rewardShopItems"):
                            extras.append("objetos de tienda: " + ", ".join((i.get("shopItem") or {}).get("name", "") for i in reward["rewardShopItems"]))
                        if reward.get("coinAmount"):
                            extras.append(f"{reward['coinAmount']} monedas")
                        types = sorted({r.get("__typename") for r in reward.get("rewards") or []}
                                       - {"CardShardsReward", "InGameCurrencyReward", "AnyCardReward", "MonetaryReward"})
                        if types:
                            extras.append("tipos no leídos: " + ", ".join(types))
                        rows.append({
                            "jornada": fixture.get("shortDisplayName"), "fecha": fixture.get("rewardsDeliveryDate"),
                            "competicion": (reward.get("so5Leaderboard") or {}).get("displayName"),
                            "eur": _eur(reward.get("amount")), "cartas": len(reward.get("rewardCards") or []),
                            "en_panel": str(reward.get("id")) in movement_ids, "sin_leer": extras,
                        })
                info = connection.get("pageInfo") or {}
                if (dates and min(dates) < cutoff) or not info.get("hasPreviousPage"):
                    break
                cursor = info.get("startCursor")
            missing = [r for r in rows if not r["en_panel"]]
            extra = [r for r in rows if r["sin_leer"]]
            print(f"  {event_type:13} {len(rows):3} premios · fuera del panel: {len(missing)} · con contenido sin leer: {len(extra)}")
            for row in (missing + extra)[:8]:
                print(f"     - {row['jornada']} · {row['competicion']} · {row['eur']} € · {row['cartas']} cartas · {'; '.join(row['sin_leer'])}")
            result[event_type] = {"premios": len(rows), "fuera_del_panel": missing, "contenido_sin_leer": extra}
        return result
    fixture_rewards()

    @section(report, "3. Esencia: entradas y gastos según Sorare")
    def essence():
        result = {}
        for rarity in ("limited", "rare", "super_rare", "unique"):
            per_source = {}
            for direction in ("CREDIT", "DEBIT"):
                stop = lambda nodes: any((_ts(n.get("date")) or cutoff) < cutoff for n in nodes)  # noqa: E731
                totals = defaultdict(lambda: {"n": 0, "cantidad": 0, "ejemplos": []})
                for node in _pages(ESSENCE_HISTORY_QUERY, ["currentUser", "cardShardsHistoryTransactions"],
                                   {"rarity": rarity, "filterBy": direction, "first": 100}, headers, stop=stop):
                    if (_ts(node.get("date")) or cutoff) < cutoff:
                        continue
                    key = node.get("__typename")
                    totals[key]["n"] += 1
                    totals[key]["cantidad"] += int(node.get("totalQuantity") or 0)
                    if len(totals[key]["ejemplos"]) < 3:
                        totals[key]["ejemplos"].append(f"{node.get('date', '')[:10]} {node.get('label')} · {node.get('description') or ''}".strip())
                per_source[direction] = totals
                for key, value in totals.items():
                    print(f"  {rarity:10} {direction:6} {key:28} {value['n']:4} × {value['cantidad']:6}  ej.: {value['ejemplos'][:1]}")
            credit = sum(v["cantidad"] for v in per_source["CREDIT"].values())
            print(f"  {rarity:10} → Sorare: +{credit} · panel (recompensas): +{panel_essence.get(rarity, 0)}")
            result[rarity] = {**per_source, "credito_sorare": credit, "credito_panel": panel_essence.get(rarity, 0)}
        debit = sum(sum(v["cantidad"] for v in r["DEBIT"].values()) for r in result.values())
        print(f"  Gastada en crafteo → Sorare: {debit} · panel: {panel_craft_spent}")
        result["gastada"] = {"sorare": debit, "panel": panel_craft_spent}
        return result
    essence()

    @section(report, "4. Cartas que entraron o salieron y no están en el panel")
    def cards():
        seen, origins, missing = set(), Counter(), []
        slug = ""
        for variables in ({"ownedSinceAfter": cutoff_iso}, {"transferredOutAfter": cutoff_iso}):
            for card in _pages(CARD_OWNERSHIP_QUERY, ["currentUser", "cards"], {"first": 100, **variables}, headers):
                asset = str(card.get("assetId") or "")
                if not asset or asset in seen:
                    continue
                seen.add(asset)
                if not slug:
                    slug = graphql_request("query { currentUser { slug } }", {}, headers=headers)["currentUser"]["slug"].casefold()
                for owner in card.get("ownershipHistory") or []:
                    if str(((owner.get("user") or {}).get("slug") or "")).casefold() != slug:
                        continue
                    when = _ts(owner.get("from"))
                    if not when or when < cutoff:
                        continue
                    transfer = str(owner.get("transferType") or "")
                    origins[transfer] += 1
                    if asset not in panel_assets:
                        missing.append({"carta": card.get("slug"), "tipo": transfer, "fecha": owner.get("from"),
                                        "eur": _eur(owner.get("amounts")),
                                        "deberia_estar_en": COVERED_TRANSFERS.get(transfer, "NINGUNA PARTE")})
        print("  Entradas por origen:", dict(origins))
        print(f"  {len(missing)} entradas sin movimiento en el panel")
        for row in missing[:25]:
            print(f"     - {row['fecha'][:10]} {row['tipo']:24} {row['carta']} {row['eur']} € (→ {row['deberia_estar_en']})")
        return {"origenes": dict(origins), "fuera_del_panel": missing}
    cards()

    @section(report, "5. Créditos de conversión (descuentos)")
    def credits():
        rows = []
        for credit in _pages(CONVERSION_CREDITS_QUERY, ["currentUser", "sportConversionCredits"], {"first": 50}, headers):
            purchase = credit.get("purchase") or {}
            rows.append({
                "estado": credit.get("status"), "porcentaje": credit.get("percentageDiscount"),
                "max_eur": _eur(credit.get("maxDiscount")), "descuento_eur": _eur(credit.get("totalDiscount")),
                "compra": purchase.get("id"), "caduca": credit.get("endDate"),
            })
        used = [r for r in rows if r["estado"] in {"USED", "USING"}]
        print(f"  {len(rows)} créditos · usados: {len(used)} · descuento total usado {sum(r['descuento_eur'] for r in used):.2f} €")
        for row in used:
            print(f"     - {row['porcentaje']} → {row['descuento_eur']} € en {row['compra']}")
        return rows
    credits()

    @section(report, "6. Otros: pendientes de reclamar, referidos, packs, cajas, ruleta, gemas")
    def extras():
        user = graphql_request(EXTRAS_QUERY, {}, headers=headers).get("currentUser") or {}
        summary = {
            "premios_sin_reclamar": user.get("unclaimedSo5Rewards") or [],
            "referidos": ((user.get("cardsReferralRewards") or {}).get("nodes") or []),
            "packs": ((user.get("packs") or {}).get("nodes") or []),
            "cajas": ((user.get("probabilisticBundles") or {}).get("nodes") or []),
            "ruleta": ((user.get("myWheelRewards") or {}).get("nodes") or []),
            "gemas": ((user.get("commonGemHistoryTransactions") or {}).get("nodes") or []),
            "saldos_en_juego": user.get("inGameCurrencyBalances") or [],
        }
        for key, value in summary.items():
            print(f"  {key:22} {len(value)}")
        for reward in summary["premios_sin_reclamar"]:
            print(f"     sin reclamar: {(reward.get('so5Fixture') or {}).get('shortDisplayName')} · "
                  f"{(reward.get('so5Leaderboard') or {}).get('displayName')} · {_eur(reward.get('amount'))} €")
        return summary
    extras()

    path = os.path.join(os.getcwd(), "auditoria_movimientos.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2, default=str)
    print(f"\nInforme completo en {path}")


if __name__ == "__main__":
    main()
