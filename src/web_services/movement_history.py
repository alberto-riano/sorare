from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Callable
from zoneinfo import ZoneInfo

from sorare_utils import build_headers, fetch_exchange_rates, graphql_request


CARD_FIELDS = """
  assetId slug name rarityTyped seasonYear serialNumber inSeasonEligible pictureUrl
  anyPlayer { slug displayName squaredPictureUrl }
  anyTeam {
    name pictureUrl
    ... on Club { domesticLeague { slug displayName } }
  }
"""

CARD_DETAILS_QUERY = f"""
query MovementCards($assetIds: [String!]!) {{
  tokens {{ anyCards(assetIds: $assetIds) {{ {CARD_FIELDS} }} }}
}}
"""

PENDING_CARD_FLOORS_QUERY = """
query MovementPendingFloors($assetIds: [String!]!) {
  tokens {
    anyCards(assetIds: $assetIds) {
      assetId
      lowestPriceCard {
        liveSingleSaleOffer {
          receiverSide { amounts { eurCents wei referenceCurrency } }
        }
      }
    }
  }
}
"""

COMPLETED_TRADES_QUERY = """
query CompletedTrades($first: Int!, $after: String) {
  currentUser {
    slug
    trades(first: $first, after: $after, sortByEndDate: DESC, sport: [FOOTBALL]) {
      nodes {
        __typename
        ... on TokenAuction {
          id transactionDate dealStatus
          anyCards { assetId }
          bestBid {
            id fiatPayment
            amounts { eurCents wei referenceCurrency }
          }
        }
        ... on TokenOffer {
          id transactionDate dealStatus type settlementCurrencies cardPaymentProvider
          marketFeeAmounts { eurCents wei referenceCurrency }
          sender { __typename ... on User { slug } }
          receiver { __typename ... on User { slug } }
          userAcceptor { slug } userBuyer { slug } userSeller { slug }
          senderSide { amounts { eurCents wei referenceCurrency } anyCards { assetId } }
          receiverSide { amounts { eurCents wei referenceCurrency } anyCards { assetId } }
        }
        ... on TokenPrimaryOffer {
          id transactionDate dealStatus cardPaymentProvider
          price { eurCents wei referenceCurrency }
          anyCards { assetId }
          userBuyer { slug } userSeller { slug }
        }
      }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""

PUBLIC_COMPLETED_TRADES_QUERY = """
query PublicCompletedTrades($managerSlug: String!, $first: Int!, $after: String) {
  user(slug: $managerSlug) {
    slug nickname
    trades(first: $first, after: $after, sortByEndDate: DESC, sport: [FOOTBALL]) {
      nodes {
        __typename
        ... on TokenAuction {
          id transactionDate dealStatus
          anyCards { assetId }
          bestBid {
            id fiatPayment
            amounts { eurCents wei referenceCurrency }
          }
        }
        ... on TokenOffer {
          id transactionDate dealStatus type settlementCurrencies cardPaymentProvider
          marketFeeAmounts { eurCents wei referenceCurrency }
          sender { __typename ... on User { slug } }
          receiver { __typename ... on User { slug } }
          userAcceptor { slug } userBuyer { slug } userSeller { slug }
          senderSide { amounts { eurCents wei referenceCurrency } anyCards { assetId } }
          receiverSide { amounts { eurCents wei referenceCurrency } anyCards { assetId } }
        }
        ... on TokenPrimaryOffer {
          id transactionDate dealStatus cardPaymentProvider
          price { eurCents wei referenceCurrency }
          anyCards { assetId }
          userBuyer { slug } userSeller { slug }
        }
      }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""

PAYMENT_HISTORY_START = "2026-08-11T22:00:00Z"  # 12/08/2026 00:00 en Madrid

PAYMENT_ACCOUNTS_QUERY = """
query MovementPaymentAccounts(
  $first: Int!
  $after: String
  $currencies: [SupportedCurrency!]
  $startDate: ISO8601DateTime
) {
  currentUser {
    accountEntries(
      first: $first
      after: $after
      entryType: [PAYMENT]
      currencies: $currencies
      startDate: $startDate
      sortType: DESC
    ) {
      nodes {
        id date provisional aasmState amounts { eurCents wei referenceCurrency }
        account {
          accountable {
            __typename
            ... on FiatWalletAccount { currency }
          }
        }
        tokenOperation {
          __typename
          ... on TokenBid { id auction { id } }
          ... on TokenOffer { id }
          ... on TokenPrimaryOffer { id }
        }
      }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""

REWARD_ENTRIES_QUERY = """
query RewardEntries($first: Int!, $after: String, $startDate: ISO8601DateTime) {
  currentUser {
    accountEntries(first: $first, after: $after, entryType: [REWARD, PAYMENT], startDate: $startDate, sortType: DESC) {
      nodes {
        id date entryType provisional aasmState
        amounts { eurCents wei referenceCurrency }
        tokenOperation {
          __typename
          ... on So5Reward {
            id slug amount { eurCents wei referenceCurrency }
            rewardCards { anyCard { assetId } }
            rewards {
              __typename
              ... on CardShardsReward {
                quantity rarity
              }
              ... on InGameCurrencyReward { coinAmount config { ... on InGameCurrencyRewardConfig { amount currency } } }
            }
            rewardConfigs {
              __typename
              ... on CardShardRewardConfig {
                quantity rarity
              }
            }
            coinAmount
            conversionCredit { percentageDiscount maxDiscount { eurCents } }
            probabilisticBundle { id config { name } }
            rewardShopItems { quantity shopItem { name } }
            deliverableItems { quantity }
            so5Fixture { gameWeek shortDisplayName }
            so5Leaderboard { displayName(short: true, withSeasonality: false) }
            so5Ranking { ranking }
          }
          ... on TokenMonetaryReward {
            id rewardId sport amounts { eurCents usdCents wei referenceCurrency }
          }
        }
      }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""

# Créditos de conversión (descuentos en compras), con la compra en la que se usaron.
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

# Historial de esencia de Sorare: es la fuente exacta de toda la esencia que entra
# (premios, misiones, ruleta, compras…) y de la que se gasta fuera de los crafteos.
ESSENCE_HISTORY_QUERY = """
query MovementEssenceHistory($rarity: Rarity!, $filterBy: CardShardsHistoryTransactionFilter, $first: Int!, $after: String) {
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
ESSENCE_RARITIES = ("limited", "rare", "super_rare", "unique")
ESSENCE_SOURCE_LABELS = {
    "TaskSource": "Misión",
    "ProbabilisticBundleSource": "Ruleta y cajas",
    "PrimaryOfferSource": "Esencia por compra",
    "EnglishAuctionSource": "Esencia por subasta",
    "BidSource": "Esencia por puja",
    "PackSource": "Esencia de pack",
    "CardPullSource": "Devolución de crafteo",
    "InGameCurrencySource": "Canje",
    "PrintablePlayerSource": "Esencia",
    "UnknownSource": "Esencia",
}
ESSENCE_SPENT_LABELS = {
    "InGameCurrencySource": "Pistas de crafteo",
    "So5LeaderboardEntryItemSource": "Entrada a torneo",
    "RejectedCraftSource": "Crafteo rechazado",
}
PRO_ESSENCE_MATCH_WINDOW = timedelta(days=14)
PRO_ESSENCE_FALLBACK_WINDOW = timedelta(hours=24)

# Cartas que entraron como recompensa fuera de las jornadas (p. ej. promociones).
OWNED_SINCE_CARDS_QUERY = """
query MovementOwnedSinceCards($first: Int!, $after: String, $ownedSinceAfter: ISO8601DateTime) {
  currentUser {
    cards(first: $first, after: $after, sport: FOOTBALL, ownedSinceAfter: $ownedSinceAfter) {
      nodes { assetId ownershipHistory { from transferType user { slug } } }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""

# Además de las jornadas clásicas hay torneos diarios, aleatorios y de ligas de
# creadores: sus premios en cartas o esencia no pasan por los apuntes de la cuenta.
GAMEWEEK_EVENT_TYPES = ("CLASSIC", "DAILY", "RANDOMIZED", "MEDIA_LEAGUE")

GAMEWEEK_REWARDS_QUERY = """
query GameweekRewards($last: Int!, $before: String, $eventType: So5FixtureEvent!) {
  so5 {
    allSo5Fixtures(
      last: $last
      before: $before
      eventType: $eventType
      sport: FOOTBALL
      future: false
    ) {
      nodes {
        ... on So5Fixture {
          id endDate rewardsDeliveryDate
          mySo5Rewards {
            __typename id slug aasmState amount { eurCents wei referenceCurrency }
            rewardCards { anyCard { assetId } }
            rewards {
              __typename
              ... on CardShardsReward {
                quantity rarity
              }
              ... on InGameCurrencyReward { coinAmount config { ... on InGameCurrencyRewardConfig { amount currency } } }
            }
            rewardConfigs {
              __typename
              ... on CardShardRewardConfig {
                quantity rarity
              }
            }
            coinAmount
            conversionCredit { percentageDiscount maxDiscount { eurCents } }
            probabilisticBundle { id config { name } }
            rewardShopItems { quantity shopItem { name } }
            deliverableItems { quantity }
            so5Fixture { gameWeek shortDisplayName rewardsDeliveryDate }
            so5Leaderboard { displayName(short: true, withSeasonality: false) }
            so5Ranking { ranking }
          }
        }
      }
      pageInfo { hasPreviousPage startCursor }
    }
  }
}
"""

CAREER_BOARD_FIELDS = """
      __typename id title
      ... on CareerBoard {
        configSlug rarities
        steps {
          __typename id level state
          rewardConfigs {
            __typename
            ... on CardShardRewardConfig { quantity rarity }
            ... on MonetaryRewardConfig { amount { usdCents eurCents wei referenceCurrency } }
            ... on InGameCurrencyRewardConfig { amount currency }
          }
          ... on CareerProStep {
            myTask {
              __typename id aasmState completedAt
              ... on ThresholdPickerTask { taskLineups { aasmState rewardMultiplier } }
            }
          }
          ... on CareerStep {
            title
            myTask {
              __typename id aasmState completedAt
              ... on ThresholdPickerTask { taskLineups { aasmState rewardMultiplier } }
            }
          }
        }
      }
"""

PRO_MODE_BOARDS_QUERY = """
query ProModeBoards {
  currentUser {
    boards(mode: CAREER, sport: FOOTBALL, engaged: true) {""" + CAREER_BOARD_FIELDS + """    }
  }
}
"""

# Hot Streaks (cartas common) no sale en ``boards``: solo el capítulo en curso por
# ``setBoard`` y los ya cerrados por su configSlug.
HOT_STREAK_CONFIG_SLUG = "football-glitch-chapter-{chapter}"
HOT_STREAK_MAX_CHAPTERS = 12

HOT_STREAK_BOARD_QUERY = """
query HotStreakBoard($configSlug: String!) {
  currentUser {
    board(configSlug: $configSlug) {""" + CAREER_BOARD_FIELDS + """    }
  }
}
"""

PUBLIC_PRO_MODE_BOARDS_QUERY = PRO_MODE_BOARDS_QUERY.replace(
    "query ProModeBoards {\n  currentUser {", "query PublicProModeBoards($managerSlug: String!) {\n  user(slug: $managerSlug) {",
)
PUBLIC_HOT_STREAK_BOARD_QUERY = HOT_STREAK_BOARD_QUERY.replace(
    "query HotStreakBoard($configSlug: String!) {\n  currentUser {",
    "query PublicHotStreakBoard($managerSlug: String!, $configSlug: String!) {\n  user(slug: $managerSlug) {",
)

PRO_REWARD_PAYMENT_WINDOW = timedelta(minutes=15)
# El abono llega al reclamar el premio, que puede ser horas o días después de superar
# el nivel: si se conoce el importe, se busca por importe en este margen.
PRO_REWARD_CLAIM_WINDOW = timedelta(days=14)
PRO_REWARD_AMOUNT_TOLERANCE = 0.12
PRO_DUPLICATE_PAYOUT_WINDOW = timedelta(days=2)

PRO_LEVEL_NOTIFICATIONS_QUERY = """
query ProLevelNotifications($first: Int!, $after: String) {
  currentUser {
    anyNotifications(first: $first, after: $after, sports: [FOOTBALL]) {
      nodes {
        __typename
        ... on TaskNotification { createdAt name body task { id } }
        ... on NotificationInterface { createdAt }
      }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""

# «LALIGA EA SPORTS: Te has pasado el nivel 3. ¡Avanza…!\n🎁 $19.00 desbloqueado»
_PRO_LEVEL_NOTIFICATION = re.compile(
    r"^(?P<board>[^:\n]+):[^\n]*?\b(?:nivel|level)\s+(?P<level>\d+)[\s\S]*?🎁\s*(?P<prize>[^\n]+)",
    re.IGNORECASE,
)
_PRO_ESSENCE_PRIZE = re.compile(
    r"(?P<quantity>[\d.,]+)\s+(?P<rarity>limited|rare|super rare|unique)\s+essences?", re.IGNORECASE,
)

PUBLIC_MANAGER_REWARDS_QUERY = """
query PublicManagerRewards($managerSlug: String!, $last: Int!, $before: String) {
  user(slug: $managerSlug) { slug nickname }
  so5 {
    allSo5Fixtures(
      last: $last
      before: $before
      eventType: CLASSIC
      sport: FOOTBALL
      future: false
    ) {
      nodes {
        __typename
        ... on So5Fixture {
          endDate rewardsDeliveryDate gameWeek shortDisplayName
          userFixtureResults(userSlug: $managerSlug) {
            eligibleOrSo5Rewards {
              __typename
              ... on So5Reward {
                id slug aasmState amount { eurCents wei referenceCurrency }
                rewardCards { anyCard { assetId } }
                rewards {
                  __typename
                  ... on CardShardsReward { quantity rarity }
                  ... on InGameCurrencyReward { coinAmount config { ... on InGameCurrencyRewardConfig { amount currency } } }
                }
                rewardConfigs {
                  __typename
                  ... on CardShardRewardConfig { quantity rarity }
                }
                so5Fixture { gameWeek shortDisplayName rewardsDeliveryDate }
                so5Leaderboard { displayName(short: true, withSeasonality: false) }
                so5Ranking { ranking }
              }
            }
          }
        }
      }
      pageInfo { hasPreviousPage startCursor }
    }
  }
}
"""

PUBLIC_CRAFTING_CARDS_QUERY = f"""
query PublicCraftingCards(
  $managerSlug: String!
  $first: Int!
  $after: String
  $ownedSinceAfter: ISO8601DateTime
  $transferredOutAfter: ISO8601DateTime
) {{
  user(slug: $managerSlug) {{
    cards(
      first: $first
      after: $after
      ownedSinceAfter: $ownedSinceAfter
      transferredOutAfter: $transferredOutAfter
    ) {{
      nodes {{
        {CARD_FIELDS}
        ownerSince
        ownershipHistory {{ from transferType user {{ slug }} }}
        tokenOwner {{ from transferType user {{ slug }} }}
        lowestPriceCard {{
          liveSingleSaleOffer {{ receiverSide {{ amounts {{ eurCents wei referenceCurrency }} }} }}
        }}
      }}
      pageInfo {{ hasNextPage endCursor }}
    }}
  }}
}}
"""

CRAFTED_CARDS_QUERY = f"""
query CraftedCards {{
  currentUser {{
    slug
    cardShardsChests(
      rarities: [limited, rare, super_rare, unique]
      spent: true
      sport: FOOTBALL
    ) {{
      id rarity cardShardsCount
      poolKeyShardsCounts {{ count displayName slug logoUrl }}
      card {{
        {CARD_FIELDS}
        ownerSince
        ownershipHistory {{ from transferType user {{ slug }} }}
        tokenOwner {{ from user {{ slug }} }}
        lowestPriceCard {{
          assetId
          liveSingleSaleOffer {{
            receiverSide {{ amounts {{ eurCents wei referenceCurrency }} }}
          }}
        }}
      }}
    }}
  }}
}}
"""


def _decimal(value) -> Decimal:
    try:
        return Decimal(str(value or 0))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal("0")


def _money(amounts: dict | None) -> dict:
    amounts = amounts or {}
    cents = _decimal(amounts.get("eurCents"))
    wei = _decimal(amounts.get("wei"))
    return {
        "eur": float(abs(cents) / 100),
        "eth": float(abs(wei) / Decimal(10**18)),
        "currency": "ETH" if amounts.get("referenceCurrency") == "WEI" else "EUR",
    }


def _account_currency(entry: dict) -> str:
    accountable = ((entry.get("account") or {}).get("accountable") or {})
    typename = str(accountable.get("__typename") or "")
    if typename == "FiatWalletAccount":
        currency = str(accountable.get("currency") or "").upper()
        return currency if currency in {"EUR", "GBP", "USD"} else ""
    if typename in {"EthereumAccount", "StarkwareAccount", "LoomAccount"}:
        return "ETH"
    return ""


def _essence_from_operation(operation: dict) -> list[dict]:
    rewards = [
        reward for reward in operation.get("rewards") or []
        if reward.get("__typename") == "CardShardsReward"
    ]
    if rewards:
        return [{
            "quantity": int(reward.get("quantity") or 0),
            "rarity": str(reward.get("rarity") or "").lower(),
        } for reward in rewards]
    return [{
        "quantity": int(config.get("quantity") or 0),
        "rarity": str(config.get("rarity") or "").lower(),
    } for config in operation.get("rewardConfigs") or [] if config.get("__typename") == "CardShardRewardConfig"]


_IN_GAME_RARITY_PREFIXES = (
    ("SUPER_RARE_", "super_rare"), ("LIMITED_", "limited"), ("RARE_", "rare"),
    ("UNIQUE_", "unique"), ("COMMON_", ""),
)
_IN_GAME_CLUE_LABELS = {
    "BEST_STAR_RANK": "mejor estrella", "COMPETITION": "competición", "COUNTRY": "país",
    "DIVISION": "división", "FIFTY_FIFTY": "50/50", "POSITION": "posición",
    "SPECIAL_EVENT": "evento especial",
}


def _in_game_item(currency: str, amount: int) -> dict:
    """XP, pistas de crafteo, energía o tickets: premios que no son dinero, esencia ni cartas."""
    currency = str(currency or "").upper()
    rarity, kind = "", currency
    for prefix, value in _IN_GAME_RARITY_PREFIXES:
        if currency.startswith(prefix):
            rarity, kind = value, currency[len(prefix):]
            break
    if kind == "XP":
        label = f"{amount} XP"
    elif kind.endswith("_CRAFT_CLUE"):
        clue = _IN_GAME_CLUE_LABELS.get(kind.removesuffix("_CRAFT_CLUE"), kind.removesuffix("_CRAFT_CLUE").lower())
        label = f"{amount} pista{'s' if amount != 1 else ''} de crafteo ({clue})"
    elif kind == "GEM":
        label = f"{amount} gema{'s' if amount != 1 else ''}"
    elif kind == "ENERGY":
        label = f"{amount} de energía"
    elif kind.endswith("WHEEL_TICKET"):
        label = f"{amount} ticket{'s' if amount != 1 else ''} de ruleta{' dorada' if 'GOLDEN' in kind else ''}"
    else:
        label = f"{amount} {kind.replace('_', ' ').lower()}"
    return {"currency": currency, "amount": amount, "rarity": rarity, "label": label}


def _in_game_items_from_operation(operation: dict) -> list[dict]:
    items = []
    for reward in operation.get("rewards") or []:
        if reward.get("__typename") != "InGameCurrencyReward":
            continue
        config = reward.get("config") or {}
        amount = int(config.get("amount") or reward.get("coinAmount") or 0)
        if amount:
            items.append(_in_game_item(str(config.get("currency") or ""), amount))
    # Contenidos del premio que no son dinero, esencia ni cartas y que antes se perdían.
    credit = operation.get("conversionCredit") or {}
    if credit:
        percentage = float(credit.get("percentageDiscount") or 0)
        percentage = percentage * 100 if percentage <= 1 else percentage
        max_eur = abs(int(((credit.get("maxDiscount") or {}).get("eurCents")) or 0)) / 100
        label = f"Crédito de conversión {percentage:g}%"
        if max_eur:
            label += f" (hasta {max_eur:.2f} €)".replace(".", ",")
        items.append({"currency": "CONVERSION_CREDIT", "amount": 1, "rarity": "", "label": label})
    bundle = operation.get("probabilisticBundle") or {}
    if bundle:
        name = str((bundle.get("config") or {}).get("name") or "").strip()
        items.append({"currency": "BUNDLE", "amount": 1, "rarity": "", "label": f"Caja {name}".strip()})
    for shop_item in operation.get("rewardShopItems") or []:
        quantity = int(shop_item.get("quantity") or 1)
        name = str((shop_item.get("shopItem") or {}).get("name") or "objeto de tienda")
        items.append({
            "currency": "SHOP_ITEM", "amount": quantity, "rarity": "",
            "label": f"{quantity} × {name}" if quantity != 1 else name,
        })
    deliverables = sum(int(item.get("quantity") or 1) for item in operation.get("deliverableItems") or [])
    if deliverables:
        items.append({
            "currency": "DELIVERABLE", "amount": deliverables, "rarity": "",
            "label": f"{deliverables} objeto{'s' if deliverables != 1 else ''} físico{'s' if deliverables != 1 else ''}",
        })
    coins = int(operation.get("coinAmount") or 0)
    if coins and not any(item["currency"].endswith("COIN") for item in items):
        items.append({"currency": "COIN", "amount": coins, "rarity": "", "label": f"{coins} monedas"})
    return items


def _card(card: dict) -> dict:
    player = card.get("anyPlayer") or {}
    team = card.get("anyTeam") or {}
    league = team.get("domesticLeague") or {}
    league_slug = str(league.get("slug") or "").casefold()
    league_name = str(league.get("displayName") or "")
    is_laliga = "laliga" in league_slug or "laliga" in league_name.casefold()
    return {
        "asset_id": card.get("assetId") or "",
        "card_slug": card.get("slug") or "",
        "player": player.get("displayName") or card.get("name") or "Carta",
        "player_slug": player.get("slug") or "",
        "player_picture_url": player.get("squaredPictureUrl") or card.get("pictureUrl") or "",
        "team": team.get("name") or "—",
        "team_picture_url": team.get("pictureUrl") or "",
        "rarity": str(card.get("rarityTyped") or "unknown").lower(),
        "season_year": card.get("seasonYear"),
        "serial_number": card.get("serialNumber"),
        "in_season": bool(card.get("inSeasonEligible")),
        "league": league_name or "—",
        "is_laliga": is_laliga,
    }


def _raw_cards_from_operation(operation: dict) -> list[dict]:
    typename = operation.get("__typename")
    raw_cards: list[dict] = []
    if typename == "TokenBid":
        raw_cards = ((operation.get("auction") or {}).get("anyCards") or [])
    elif typename == "TokenOffer":
        raw_cards = (
            ((operation.get("senderSide") or {}).get("anyCards") or [])
            + ((operation.get("receiverSide") or {}).get("anyCards") or [])
        )
    elif typename == "TokenPrimaryOffer":
        raw_cards = operation.get("anyCards") or []
    elif typename == "So5Reward":
        raw_cards = [item.get("anyCard") for item in operation.get("rewardCards") or [] if item.get("anyCard")]
    return [card for card in raw_cards if card]


def _cards_from_operation(operation: dict, card_by_asset: dict[str, dict] | None = None) -> list[dict]:
    card_by_asset = card_by_asset or {}
    raw_cards = _raw_cards_from_operation(operation)
    return [_card(card_by_asset.get(str(card.get("assetId"))) or card) for card in raw_cards]


def _crafting_movements_from_chests(chests: list[dict], current_slug: str) -> list[dict]:
    """Normaliza las cartas confirmadas obtenidas al gastar esencia."""
    movements = []
    seen_assets: set[str] = set()
    own_slug = str(current_slug or "").casefold()
    for chest in chests or []:
        raw_card = chest.get("card") or {}
        asset_id = str(raw_card.get("assetId") or "")
        if not asset_id or asset_id in seen_assets:
            continue
        seen_assets.add(asset_id)
        card = _card(raw_card)
        owner_slug = str(
            ((((raw_card.get("tokenOwner") or {}).get("user") or {}).get("slug")) or "")
        )
        own_ownerships = [
            ownership for ownership in raw_card.get("ownershipHistory") or []
            if str(((ownership.get("user") or {}).get("slug") or "")).casefold() == own_slug
            and ownership.get("from")
        ]
        crafted_at = min(
            (str(ownership["from"]) for ownership in own_ownerships),
            default=(
                str((raw_card.get("tokenOwner") or {}).get("from") or raw_card.get("ownerSince") or "")
                if owner_slug.casefold() == own_slug else ""
            ),
        )
        essence_breakdown = [
            {
                "slug": str(item.get("slug") or ""),
                "label": str(item.get("displayName") or item.get("slug") or "Esencia"),
                "count": int(item.get("count") or 0),
                "logo_url": str(item.get("logoUrl") or ""),
            }
            for item in chest.get("poolKeyShardsCounts") or []
            if int(item.get("count") or 0) > 0
        ]
        floor_offer = (
            ((raw_card.get("lowestPriceCard") or {}).get("liveSingleSaleOffer") or {})
            .get("receiverSide") or {}
        )
        floor_eur = _money(floor_offer.get("amounts") or {}).get("eur") or None
        movements.append({
            "id": f"craft:{chest.get('id') or asset_id}",
            "occurred_at": crafted_at or None,
            "direction": "craft",
            "cash_direction": "other",
            "market": "Crafting con esencia",
            "category": "crafting",
            "cards": [card],
            "sent_cards": [],
            "received_cards": [card],
            "gross_eur": 0,
            "net_eur": 0,
            "fee_eur": 0,
            "currency": "",
            "eth": 0,
            "essence_spent": int(chest.get("cardShardsCount") or 0),
            "essence_breakdown": essence_breakdown,
            "craft_floor_eur": floor_eur,
            "craft_rarity": str(chest.get("rarity") or card.get("rarity") or "").lower(),
            "craft_owner_slug": owner_slug,
            "craft_owned_by_me": bool(owner_slug and owner_slug.casefold() == own_slug),
        })
    return movements


def _public_crafting_movement(raw_card: dict, manager_slug: str, cutoff: datetime) -> dict | None:
    """Normaliza una carta cuyo historial público acredita una apertura con esencia."""
    manager_key = str(manager_slug or "").casefold()
    origins = [
        ownership for ownership in raw_card.get("ownershipHistory") or []
        if str(((ownership.get("user") or {}).get("slug") or "")).casefold() == manager_key
        and str(ownership.get("transferType") or "").upper() == "SHARDS"
        and _movement_timestamp({"occurred_at": ownership.get("from")}) >= cutoff
    ]
    if not origins:
        return None
    origin = min(origins, key=lambda item: _movement_timestamp({"occurred_at": item.get("from")}))
    card = _card(raw_card)
    owner_slug = str((((raw_card.get("tokenOwner") or {}).get("user") or {}).get("slug")) or "")
    floor_offer = (
        ((raw_card.get("lowestPriceCard") or {}).get("liveSingleSaleOffer") or {})
        .get("receiverSide") or {}
    )
    return {
        "id": f"public-craft:{card.get('asset_id')}",
        "occurred_at": origin.get("from"),
        "direction": "craft",
        "cash_direction": "other",
        "market": "Crafting con esencia",
        "category": "crafting",
        "cards": [card],
        "sent_cards": [],
        "received_cards": [card],
        "gross_eur": 0,
        "net_eur": 0,
        "fee_eur": 0,
        "currency": "",
        "eth": 0,
        "essence_spent": None,
        "essence_breakdown": [],
        "craft_floor_eur": _money(floor_offer.get("amounts") or {}).get("eur") or None,
        "craft_rarity": card.get("rarity") or "",
        "craft_owner_slug": owner_slug,
        "craft_owned_by_me": bool(owner_slug and owner_slug.casefold() == manager_key),
        "public_crafting": True,
    }


def _operation_from_trade(trade: dict) -> dict | None:
    """Adapta una transacción completada a la forma común del normalizador."""
    typename = trade.get("__typename")
    if not trade.get("transactionDate"):
        return None
    if typename in {"TokenOffer", "TokenPrimaryOffer"}:
        return trade
    if typename == "TokenAuction":
        best_bid = trade.get("bestBid") or {}
        if not best_bid.get("id"):
            return None
        return {
            "__typename": "TokenBid",
            "id": best_bid["id"],
            "createdAt": trade.get("transactionDate"),
            "fiatPayment": best_bid.get("fiatPayment"),
            "amounts": best_bid.get("amounts") or {},
            "auction": {
                "id": trade.get("id"),
                "transactionDate": trade.get("transactionDate"),
                "anyCards": trade.get("anyCards") or [],
            },
        }
    return None


def _is_completed_public_trade(trade: dict) -> bool:
    """Valida una fila del historial público sin perder ofertas anonimizadas.

    En ``user.trades`` Sorare puede devolver ``UNKNOWN`` tanto para ofertas
    como para subastas antiguas ya ejecutadas. ``transactionDate`` confirma
    que la fila pertenece al histórico completado y, para una subasta, además
    exigimos el ``bestBid`` ganador que necesita el normalizador.
    """
    if not trade.get("transactionDate"):
        return False
    if trade.get("__typename") == "TokenAuction":
        return bool((trade.get("bestBid") or {}).get("id"))
    return trade.get("__typename") in {"TokenOffer", "TokenPrimaryOffer"}


def _cash_side(operation: dict) -> dict:
    sides = [operation.get("senderSide") or {}, operation.get("receiverSide") or {}]
    money_only = [side for side in sides if not (side.get("anyCards") or [])]
    candidates = money_only or sides
    return max(candidates, key=lambda side: _money(side.get("amounts"))["eur"])


def _unique_cards(cards: list[dict]) -> list[dict]:
    seen: set[str] = set()
    result = []
    for card in cards:
        key = str(card.get("asset_id") or card.get("card_slug") or id(card))
        if key in seen:
            continue
        seen.add(key)
        result.append(card)
    return result


def _movement_from_group(
    entries: list[dict],
    current_slug: str,
    card_by_asset: dict[str, dict] | None = None,
) -> dict | None:
    operation = next((entry.get("tokenOperation") for entry in entries if entry.get("tokenOperation")), None)
    if not operation:
        return None
    typename = operation.get("__typename") or ""
    if typename == "TokenBid" and not (operation.get("auction") or {}).get("transactionDate"):
        return None
    if typename in {"TokenOffer", "TokenPrimaryOffer"} and not operation.get("transactionDate"):
        return None
    cards = _cards_from_operation(operation, card_by_asset)
    sent_cards: list[dict] = []
    received_cards: list[dict] = []
    occurred_at = (
        operation.get("transactionDate")
        or (operation.get("auction") or {}).get("transactionDate")
        or operation.get("createdAt")
        or entries[0].get("date")
    )
    direction = "other"
    cash_direction = "other"
    market = "Movimiento"
    gross = _money(entries[0].get("amounts"))
    fee = {"eur": 0.0, "eth": 0.0, "currency": gross["currency"]}
    credits_eur = 0.0
    essence = []

    if typename == "TokenBid":
        direction, market = "purchase", "Subasta"
        cash_direction = direction
        gross = _money(operation.get("amounts"))
        gross["currency"] = str(operation.get("paymentCurrency") or "")
        if not gross["currency"] and operation.get("fiatPayment") is True:
            gross["currency"] = "EUR"
        received_cards = cards
    elif typename == "TokenPrimaryOffer":
        direction, market = "purchase", "Compra instantánea"
        cash_direction = direction
        gross = _money(operation.get("price"))
        gross["currency"] = str(operation.get("paymentCurrency") or "")
        received_cards = cards
    elif typename == "TokenOffer":
        buyer = str((operation.get("userBuyer") or {}).get("slug") or "").casefold()
        seller = str((operation.get("userSeller") or {}).get("slug") or "").casefold()
        acceptor = str((operation.get("userAcceptor") or {}).get("slug") or "").casefold()
        own_slug = current_slug.casefold()
        direction = "sale" if seller == own_slug else "purchase" if buyer == own_slug else "other"
        cash_direction = direction
        if operation.get("type") == "DIRECT_OFFER":
            market = "Oferta directa"
        elif acceptor and acceptor == seller:
            market = "Oferta pública"
        elif acceptor and acceptor == buyer:
            market = "Compra instantánea"
        else:
            market = {
                "SINGLE_BUY_OFFER": "Oferta pública",
                "SINGLE_SALE_OFFER": "Compra instantánea",
            }.get(operation.get("type"), "Oferta")
        gross = _money(_cash_side(operation).get("amounts"))
        gross["currency"] = str(operation.get("paymentCurrency") or "")
        fee = _money(operation.get("marketFeeAmounts"))
        sender_cards = _cards_from_operation({
            "__typename": "TokenPrimaryOffer",
            "anyCards": (operation.get("senderSide") or {}).get("anyCards") or [],
        }, card_by_asset)
        receiver_cards = _cards_from_operation({
            "__typename": "TokenPrimaryOffer",
            "anyCards": (operation.get("receiverSide") or {}).get("anyCards") or [],
        }, card_by_asset)
        sender_slug = str((operation.get("sender") or {}).get("slug") or "").casefold()
        receiver_slug = str((operation.get("receiver") or {}).get("slug") or "").casefold()
        if sender_slug == own_slug:
            sent_cards, received_cards = sender_cards, receiver_cards
        elif receiver_slug == own_slug:
            sent_cards, received_cards = receiver_cards, sender_cards
        elif direction == "sale":
            if sender_cards:
                sent_cards, received_cards = sender_cards, receiver_cards
            else:
                sent_cards, received_cards = receiver_cards, sender_cards
        elif direction == "purchase":
            if sender_cards:
                received_cards, sent_cards = sender_cards, receiver_cards
            else:
                received_cards, sent_cards = receiver_cards, sender_cards
        cards = _unique_cards(sent_cards + received_cards)
        if sent_cards and received_cards:
            direction = "trade"
            market = "Intercambio + dinero" if gross["eur"] else "Intercambio"
    elif typename in {"So5Reward", "TokenMonetaryReward"}:
        direction, market = "reward", "Recompensa"
        cash_direction = direction
        gross = _money(operation.get("amount") or operation.get("amounts") or entries[0].get("amounts"))
        received_cards = cards
        essence = _essence_from_operation(operation)
        if not gross["eur"] and not gross["eth"]:
            gross["currency"] = ""
    else:
        return None
    reward_items = _in_game_items_from_operation(operation) if direction == "reward" else []

    gross_eur = gross["eur"]
    fee_eur = fee["eur"] if cash_direction == "sale" else 0.0
    if cash_direction == "sale":
        net_eur = max(gross_eur - fee_eur, 0.0)
        fee_eur = max(gross_eur - net_eur, fee_eur)
    else:
        net_eur = gross_eur
    category = (
        "reward"
        if direction == "reward"
        else "laliga_inseason"
        if cards and any(card["is_laliga"] for card in cards)
        else "other"
    )
    operation_id = operation.get("id") or entries[0].get("id")
    auction_id = str((operation.get("auction") or {}).get("id") or "") if typename == "TokenBid" else ""
    essence_quantity = sum(item["quantity"] for item in essence)
    essence_labels = []
    for item in essence:
        label = item["rarity"].replace("_", " ").title()
        if label and label not in essence_labels:
            essence_labels.append(label)
    reward_type = ""
    reward_rarity = ""
    if direction == "reward":
        if gross["eur"] or gross["eth"]:
            reward_type = "money"
        elif essence_quantity:
            reward_type = "essence"
            reward_rarity = str((essence[0] if essence else {}).get("rarity") or "")
        elif cards:
            reward_type = "card"
            reward_rarity = str((cards[0] if cards else {}).get("rarity") or "")
        elif reward_items:
            reward_type = "item"
            reward_rarity = reward_items[0]["rarity"]
    return {
        "id": str(operation_id),
        "auction_id": auction_id,
        "occurred_at": occurred_at,
        "direction": direction,
        "cash_direction": cash_direction,
        "market": market,
        "category": category,
        "cards": cards,
        "sent_cards": sent_cards,
        "received_cards": received_cards,
        "gross_eur": round(gross_eur, 2),
        "net_eur": round(net_eur, 2),
        "fee_eur": round(fee_eur, 2),
        "credits_eur": round(credits_eur, 2),
        "currency": gross["currency"],
        "eth": gross["eth"],
        "essence": essence,
        "essence_quantity": essence_quantity,
        "essence_description": " / ".join(essence_labels),
        "reward_type": reward_type,
        "reward_rarity": reward_rarity,
        "reward_items": reward_items,
        "reward_item_label": " · ".join(item["label"] for item in reward_items),
        "entry_types": sorted({entry.get("entryType") for entry in entries if entry.get("entryType")}),
    }


_COMPETITION_RARITY_WORDS = (
    ("super rare", "super_rare"), ("sr", "super_rare"), ("limited", "limited"),
    ("rare", "rare"), ("unique", "unique"),
)


def competition_rarities_from_market(market: str) -> list[str]:
    """Rareza de la competición a partir de su texto («GW22 · All Star – Rare · Puesto 1»).

    Una lista vacía significa que la competición no tiene una rareza concreta
    (p. ej. un tablero Pro de liga, que admite cartas de todos los colores).
    """
    text = re.sub(r"\bpuesto\s+\d+|\bnivel\s+\d+", "", str(market or ""), flags=re.IGNORECASE).casefold()
    for word, rarity in _COMPETITION_RARITY_WORDS:
        if re.search(rf"(?<![\w-]){re.escape(word)}(?![\w-])", text):
            return [rarity]
    return []


def _is_hot_streak_board(board: dict) -> bool:
    return "glitch" in str(board.get("configSlug") or "") or str(board.get("title") or "").casefold() == "hot streaks"


def _hot_streak_boards(query: str, variables: dict, owner: str, headers: dict | None) -> list[dict]:
    """Capítulos de Hot Streaks del usuario, del 1 en adelante hasta el primero que no exista."""
    boards = []
    for chapter in range(1, HOT_STREAK_MAX_CHAPTERS + 1):
        try:
            data = graphql_request(query, {
                **variables, "configSlug": HOT_STREAK_CONFIG_SLUG.format(chapter=chapter),
            }, headers=headers)
        except Exception:  # Un capítulo que aún no existe responde «not found».
            break
        board = ((data.get(owner) or {}).get("board"))
        if not board:
            break
        boards.append(board)
    return boards


def _pro_mode_rewards(boards: list[dict], cutoff: datetime) -> list[dict]:
    """Niveles superados en el modo Pro (tableros de carrera) desde ``cutoff``.

    Sorare no expone el premio entregado, solo su configuración: el premio real
    es la configuración por el multiplicador de la alineación que superó el nivel.
    """
    rewards = []
    for board in boards or []:
        title = str(board.get("title") or "Modo Pro")
        board_rarities = [str(rarity).lower() for rarity in board.get("rarities") or []]
        rarities = [rarity.replace("_", " ").title() for rarity in board_rarities]
        board_label = title
        if title.casefold() == "inferno" and len(rarities) == 1:
            board_label = f"{title} {rarities[0]}"
        for step in board.get("steps") or []:
            task = step.get("myTask") or {}
            completed_at = task.get("completedAt")
            if not completed_at or str(task.get("aasmState") or "") not in {"COMPLETED", "CLAIMED"}:
                continue
            if _movement_timestamp({"occurred_at": completed_at}) < cutoff:
                continue
            # Sorare devuelve el premio de un nivel ya reclamado con el multiplicador
            # aplicado; solo se multiplica lo que aún no se ha reclamado.
            multiplier = 1.0 if task.get("aasmState") == "CLAIMED" else next((
                float(lineup.get("rewardMultiplier") or 1)
                for lineup in task.get("taskLineups") or []
                if lineup.get("aasmState") == "SUCCESSFUL"
            ), 1.0)
            configs = step.get("rewardConfigs") or []
            level = int(step.get("level") or 0) + 1
            label = (
                f"Hot Streaks · Paso {level}" if _is_hot_streak_board(board)
                else f"Modo Pro · {board_label} · Nivel {level}"
            )
            rewards.append({
                "id": str(task.get("id") or step.get("id")),
                "completed_at": completed_at,
                "label": label,
                "items": [{
                    "__typename": "InGameCurrencyReward",
                    "coinAmount": 0,
                    "config": {"amount": int(config.get("amount") or 0), "currency": str(config.get("currency") or "")},
                } for config in configs if config.get("__typename") == "InGameCurrencyRewardConfig"],
                "rarities": board_rarities,
                "monetary": any(config.get("__typename") == "MonetaryRewardConfig" for config in configs),
                "usd_cents": int(round(sum(
                    int(((config.get("amount") or {}).get("usdCents")) or 0)
                    for config in configs if config.get("__typename") == "MonetaryRewardConfig"
                ) * multiplier)),
                "eur_cents": int(round(sum(
                    int(((config.get("amount") or {}).get("eurCents")) or 0)
                    for config in configs if config.get("__typename") == "MonetaryRewardConfig"
                ) * multiplier)),
                "essence": [{
                    "__typename": "CardShardsReward",
                    "quantity": int(round(int(config.get("quantity") or 0) * multiplier)),
                    "rarity": str(config.get("rarity") or "").lower(),
                } for config in configs if config.get("__typename") == "CardShardRewardConfig"],
            })
    rewards.sort(key=lambda reward: reward["completed_at"])
    return rewards


def _usd_cents_from_prize(prize: str) -> int:
    match = re.search(r"\$\s*([\d.,]+)", str(prize or ""))
    if not match:
        return 0
    try:
        return int(round(float(match.group(1).replace(",", "")) * 100))
    except ValueError:
        return 0


def _pro_mode_notification_rewards(
    notifications: list[dict], cutoff: datetime, boards: list[dict] | None = None,
) -> list[dict]:
    """Niveles Pro sacados de las notificaciones «Te has pasado el nivel N».

    Los tableros solo muestran la partida en curso: si se reinician (sin vidas o
    al empezar de nuevo), los niveles de partidas anteriores solo quedan aquí.
    """
    rarities_by_title: dict[str, set[tuple[str, ...]]] = {}
    for board in boards or []:
        rarities_by_title.setdefault(str(board.get("title") or "").casefold(), set()).add(
            tuple(str(rarity).lower() for rarity in board.get("rarities") or [])
        )
    rewards = []
    for notification in notifications or []:
        if notification.get("__typename") != "TaskNotification" or notification.get("name") != "task_completed":
            continue
        created_at = notification.get("createdAt")
        match = _PRO_LEVEL_NOTIFICATION.match(str(notification.get("body") or ""))
        if not created_at or not match or _movement_timestamp({"occurred_at": created_at}) < cutoff:
            continue
        prize = match.group("prize")
        essence = []
        for essence_match in _PRO_ESSENCE_PRIZE.finditer(prize):
            quantity = re.sub(r"[.,]", "", essence_match.group("quantity"))
            essence.append({
                "__typename": "CardShardsReward",
                "quantity": int(quantity or 0),
                "rarity": essence_match.group("rarity").lower().replace(" ", "_"),
            })
        board = match.group("board").strip()
        known_rarities = rarities_by_title.get(board.casefold(), set())
        rarities = list(next(iter(known_rarities))) if len(known_rarities) == 1 else []
        if board.casefold() == "inferno" and len({item["rarity"] for item in essence}) == 1:
            rarities = [essence[0]["rarity"]]
            board = f"{board} {essence[0]['rarity'].replace('_', ' ').title()}"
        rewards.append({
            "id": str((notification.get("task") or {}).get("id") or created_at),
            "completed_at": created_at,
            "label": f"Modo Pro · {board} · Nivel {int(match.group('level'))}",
            "rarities": rarities,
            "monetary": "$" in prize or "€" in prize,
            "usd_cents": _usd_cents_from_prize(prize),
            "essence": essence,
        })
    return rewards


def _merge_pro_mode_rewards(board_rewards: list[dict], notification_rewards: list[dict]) -> list[dict]:
    """Une tableros y notificaciones sin repetir el mismo nivel.

    La esencia de la notificación es la desbloqueada de verdad: el tablero a veces
    da la configuración base y otras la ya multiplicada, así que si hay notificación
    del mismo nivel manda su cantidad.
    """
    merged = [dict(reward) for reward in board_rewards]
    by_id = {reward["id"]: reward for reward in merged}
    by_level = {(reward["label"], reward["completed_at"]): reward for reward in merged}
    for reward in notification_rewards:
        existing = by_id.get(reward["id"]) or by_level.get((reward["label"], reward["completed_at"]))
        if existing:
            if reward["essence"]:
                existing["essence"] = reward["essence"]
            continue
        merged.append(reward)
        by_id[reward["id"]] = reward
        by_level[(reward["label"], reward["completed_at"])] = reward
    merged.sort(key=lambda reward: reward["completed_at"])
    return merged


# Premios de otros mánagers que Sorare ya no expone (p. ej. un tablero reiniciado antes
# de capturarlo) y que se apuntan a mano. Se añaden siempre a su historial público.
MANUAL_PUBLIC_REWARDS: dict[str, list[dict]] = {
    "blasco93": [
        {
            # Mismo día y premio que el paso 5 de Hot Streaks de burguis (25/10/2026).
            "id": "manual:blasco93:hot-streaks-chapter-1-step-5:money",
            "date": "2026-10-25T22:07:05Z",
            "market": "Hot Streaks · Paso 5",
            "competition_rarities": ["common"],
            "amount": {"eurCents": 10012, "referenceCurrency": "EUR"},
            "essence": [],
        },
        {
            "id": "manual:blasco93:hot-streaks-chapter-1-step-5:essence",
            "date": "2026-10-25T22:07:05Z",
            "market": "Hot Streaks · Paso 5",
            "competition_rarities": ["common"],
            "amount": None,
            "essence": [{"__typename": "CardShardsReward", "quantity": 1000, "rarity": "limited"}],
        },
    ],
}


def _manual_public_reward_entries(manager_slug: str) -> list[dict]:
    entries = []
    # Sin filtro de fecha: una actualización incremental (últimos días) también debe
    # traerlos, porque Sorare nunca los devolverá; la vista ya filtra por fechas.
    for reward in MANUAL_PUBLIC_REWARDS.get(str(manager_slug or "").casefold(), []):
        entries.append({
            "id": reward["id"],
            "date": reward["date"],
            "entryType": "REWARD",
            "provisional": False,
            "aasmState": "CLAIMED",
            "amounts": reward["amount"] or {},
            "tokenOperation": {
                "__typename": "So5Reward",
                "id": reward["id"],
                "amount": reward["amount"],
                "rewardCards": [],
                "rewards": list(reward["essence"]),
                "rewardConfigs": [],
                "_market": reward["market"],
                "_competition_rarities": list(reward["competition_rarities"]),
            },
        })
    return entries


def _public_pro_mode_entries(pro_rewards: list[dict]) -> list[dict]:
    """Premios de niveles Pro de otro mánager a partir de sus tableros públicos.

    De otro usuario no se ven sus abonos ni sus notificaciones: el dinero se pasa
    de dólares a euros con el cambio actual y solo salen los niveles de la partida
    en curso de cada tablero.
    """
    entries = []
    usd_to_eur = None
    for reward in pro_rewards:
        amount = None
        if reward.get("eur_cents"):
            amount = {"eurCents": int(reward["eur_cents"]), "referenceCurrency": "EUR"}
        elif reward.get("usd_cents"):
            if usd_to_eur is None:
                usd_to_eur = fetch_exchange_rates()[0]
            amount = {"eurCents": int(round(reward["usd_cents"] * usd_to_eur)), "referenceCurrency": "EUR"}
        if not amount and not reward["essence"] and not reward.get("items"):
            continue
        entry_id = f"public-pro:{reward['id']}"
        entries.append({
            "id": entry_id,
            "date": reward["completed_at"],
            "entryType": "REWARD",
            "provisional": False,
            "aasmState": "CLAIMED",
            "amounts": amount or {},
            "tokenOperation": {
                "__typename": "So5Reward",
                "id": entry_id,
                "amount": amount,
                "rewardCards": [],
                "rewards": reward["essence"] + list(reward.get("items") or []),
                "rewardConfigs": [],
                "_market": reward["label"],
                "_competition_rarities": list(reward.get("rarities") or []),
            },
        })
    return entries


def _apply_pro_mode_rewards(reward_entries: list[dict], pro_rewards: list[dict]) -> None:
    """Etiqueta los abonos de dinero del modo Pro y añade la esencia ganada."""
    monetary_entries = sorted(
        (
            entry for entry in reward_entries
            if (entry.get("tokenOperation") or {}).get("__typename") == "TokenMonetaryReward"
            and entry.get("date")
        ),
        key=lambda entry: entry["date"],
    )
    matched: set[int] = set()
    usd_to_eur = None
    for reward in sorted(pro_rewards, key=lambda item: item["completed_at"]):
        if reward["monetary"]:
            completed = _movement_timestamp({"occurred_at": reward["completed_at"]})
            candidates = [
                entry for entry in monetary_entries
                if id(entry) not in matched
                and completed <= _movement_timestamp({"occurred_at": entry["date"]}) <= completed + PRO_REWARD_CLAIM_WINDOW
            ]
            expected_usd = int(reward.get("usd_cents") or 0)
            best = None
            if expected_usd:
                scored = []
                for entry in candidates:
                    amounts = entry.get("amounts") or {}
                    operation_amounts = (entry.get("tokenOperation") or {}).get("amounts") or {}
                    usd = operation_amounts.get("usdCents") or amounts.get("usdCents")
                    if usd:
                        difference = abs(int(usd) - expected_usd) / expected_usd
                    else:
                        eur = operation_amounts.get("eurCents") or amounts.get("eurCents")
                        if not eur:
                            continue
                        if usd_to_eur is None:
                            usd_to_eur = fetch_exchange_rates()[0]
                        difference = abs(abs(int(eur)) - expected_usd * usd_to_eur) / (expected_usd * usd_to_eur)
                    if difference <= PRO_REWARD_AMOUNT_TOLERANCE:
                        scored.append((difference, entry["date"], entry))
                if scored:
                    best = min(scored, key=lambda item: (item[0], item[1]))[2]
            if best is None:
                # Sin importe compatible (o sin importe conocido): el abono inmediato de siempre.
                best = next((
                    entry for entry in candidates
                    if _movement_timestamp({"occurred_at": entry["date"]}) - completed <= PRO_REWARD_PAYMENT_WINDOW
                ), None)
            if best is not None:
                matched.add(id(best))
                best["tokenOperation"]["_market"] = reward["label"]
                best["tokenOperation"]["_competition_rarities"] = list(reward.get("rarities") or [])
        if reward["essence"] or reward.get("items"):
            reward_entries.append({
                "id": f"pro:{reward['id']}",
                "date": reward["completed_at"],
                "entryType": "REWARD",
                "provisional": False,
                "aasmState": "CONFIRMED",
                "amounts": {},
                "tokenOperation": {
                    "__typename": "So5Reward",
                    "id": f"pro:{reward['id']}",
                    "amount": None,
                    "rewardCards": [],
                    "rewards": reward["essence"] + list(reward.get("items") or []),
                    "rewardConfigs": [],
                    "_market": reward["label"],
                    "_competition_rarities": list(reward.get("rarities") or []),
                },
            })

    # Un premio de jornada en dinero también llega como PAYMENT con TokenMonetaryReward:
    # si no es de un nivel Pro y coincide con un So5Reward ya recogido, sobra.
    gameweek_payouts = [
        (_movement_timestamp({"occurred_at": entry["date"]}), str((entry.get("amounts") or {}).get("wei") or ""))
        for entry in reward_entries
        if (entry.get("tokenOperation") or {}).get("__typename") == "So5Reward"
        and entry.get("date") and (entry.get("amounts") or {}).get("wei")
    ]
    duplicated = {
        id(entry) for entry in monetary_entries
        if id(entry) not in matched and entry.get("entryType") == "PAYMENT"
        and any(
            wei == str((entry.get("amounts") or {}).get("wei") or "")
            and abs(_movement_timestamp({"occurred_at": entry["date"]}) - delivered) <= PRO_DUPLICATE_PAYOUT_WINDOW
            for delivered, wei in gameweek_payouts
        )
    }
    reward_entries[:] = [entry for entry in reward_entries if id(entry) not in duplicated]


def _reward_competition_rarities(operation: dict, market: str) -> list[str]:
    if "_competition_rarities" in operation:
        return list(operation["_competition_rarities"] or [])
    if market == "Premio monetario":
        return []
    return competition_rarities_from_market(market)


def _reward_market(operation: dict) -> str:
    if operation.get("_market"):
        return str(operation["_market"])
    if operation.get("__typename") != "So5Reward":
        return "Premio monetario"
    fixture = operation.get("so5Fixture") or {}
    leaderboard = operation.get("so5Leaderboard") or {}
    parts = []
    if fixture.get("shortDisplayName"):
        parts.append(str(fixture["shortDisplayName"]))
    elif fixture.get("gameWeek") is not None:
        parts.append(f"Jornada {fixture['gameWeek']}")
    if leaderboard.get("displayName"):
        parts.append(str(leaderboard["displayName"]))
    ranking = (operation.get("so5Ranking") or {}).get("ranking")
    if ranking is not None:
        parts.append(f"Puesto {ranking}")
    return " · ".join(parts) or "Jornada"


def _movement_timestamp(movement: dict) -> datetime:
    value = movement.get("occurred_at")
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return datetime.min.replace(tzinfo=timezone.utc)


def _player_card_key(card: dict) -> tuple:
    return (
        card.get("player_slug") or str(card.get("player") or "").casefold(),
        card.get("rarity"),
        card.get("season_year"),
        bool(card.get("in_season")),
    )


JOINT_SALE_NOTE = "Venta conjunta: no se puede repartir el importe con precisión entre las cartas"


def _merge_joint_disposals(cycles: list[dict]) -> list[dict]:
    """Une en una sola operación las cartas que salieron juntas en el mismo intercambio.

    Sorare no reparte el dinero de un intercambio entre las cartas entregadas, pero
    sí se conoce el total recibido y lo que costó cada carta. El beneficio se calcula
    sobre la operación completa: dinero recibido (neto de comisión) − coste total.
    """
    groups: dict[str, list[int]] = {}
    for index, cycle in enumerate(cycles):
        sale_id = str((cycle.get("sale") or {}).get("id") or "")
        if sale_id and int(cycle.get("sent_count") or 0) > 1:
            groups.setdefault(sale_id, []).append(index)
    if not groups:
        return cycles

    joint_by_first_index: dict[int, dict] = {}
    merged_indexes: set[int] = set()
    for sale_id, indexes in groups.items():
        parts = sorted(
            (cycles[index] for index in indexes),
            key=lambda part: _movement_timestamp({"occurred_at": part.get("purchase_at")}),
        )
        first = parts[0]
        sale = first.get("sale") or {}
        sent_count = int(first.get("sent_count") or len(parts))
        missing = max(sent_count - len(parts), 0)
        costs = [part.get("purchase_cost_eur") for part in parts]
        total_cost = (
            sum((Decimal(str(cost)) for cost in costs), Decimal("0"))
            if not missing and all(cost is not None for cost in costs)
            else None
        )
        sale_net = (
            Decimal(str(sale.get("net_eur") or 0))
            if first.get("sale_cash_direction") == "sale"
            else None
        )
        notes: list[str] = []
        for part in parts:
            for note in part.get("notes") or []:
                if note != JOINT_SALE_NOTE and note not in notes:
                    notes.append(note)
        notes.append(
            f"Venta conjunta de {sent_count} cartas: el beneficio se calcula con el coste total de todas"
        )
        if missing:
            notes.append(
                f"{missing} de las {sent_count} cartas entregadas no tiene compra registrada; coste total indeterminado"
            )
        consideration: list[dict] = []
        for part in parts:
            consideration.extend(part.get("trade_sent_cards") or [])
        received_in_trade = list(first.get("trade_received_cards") or [])
        joint = dict(first)
        joint.update({
            "id": f"cycle:joint:{sale_id}",
            "occurred_at": max(
                _movement_timestamp({"occurred_at": part.get("occurred_at")}) for part in parts
            ).isoformat(),
            "purchase_at": first.get("purchase_at"),
            "exact_card": all(part.get("exact_card") for part in parts),
            "purchase_after_sale": any(part.get("purchase_after_sale") for part in parts),
            "purchase_cost_eur": total_cost,
            "trade_sent_cards": _unique_cards(consideration) if consideration else [],
            "sale_net_eur": sale_net,
            "balance_eur": sale_net - total_cost if sale_net is not None and total_cost is not None else None,
            "category": (
                "laliga_inseason"
                if any(part.get("category") == "laliga_inseason" for part in parts)
                else "other"
            ),
            "movement_ids": list(dict.fromkeys(
                movement_id for part in parts for movement_id in part.get("movement_ids") or []
            )),
            "realized_proceeds_eur": sale_net,
            "pending_received_cards": received_in_trade,
            "has_unknown_proceeds": sale_net is None,
            "is_complete": not received_in_trade and sale_net is not None,
            "notes": notes,
            "joint_parts": parts,
            "joint_missing_count": missing,
        })
        joint_by_first_index[min(indexes)] = joint
        merged_indexes.update(indexes)

    result = []
    for index, cycle in enumerate(cycles):
        if index in joint_by_first_index:
            result.append(joint_by_first_index[index])
        elif index not in merged_indexes:
            result.append(cycle)
    return result


def build_trade_cycles(movements: list[dict]) -> list[dict]:
    """Empareja compras y ventas, priorizando la carta exacta y la cercanía temporal."""
    acquisitions: list[dict] = []
    disposals: list[dict] = []
    cycles: list[dict] = []
    for movement in movements:
        direction = movement.get("direction")
        movement_cash_direction = movement.get("cash_direction") or direction
        sent_cards = movement.get("sent_cards") or (
            movement.get("cards") or [] if direction == "sale" else []
        )
        received_cards = movement.get("received_cards") or (
            movement.get("cards") or [] if direction == "purchase" else []
        )

        # Las cartas de premios y crafting tienen ``received_cards`` para poder
        # representar su origen, pero no son una compra. Solo compras e
        # intercambios pueden abrir un ciclo de compraventa.
        if direction not in {"purchase", "trade"}:
            received_cards = []
        if direction not in {"sale", "trade"}:
            sent_cards = []

        for received_card in received_cards:
            purchase_price = movement.get("gross_eur")
            if purchase_price is None:
                purchase_price = movement.get("net_eur") or 0
            known_cost = Decimal(str(purchase_price)) if (
                len(received_cards) == 1 and movement_cash_direction == "purchase"
            ) else None
            acquisitions.append({
                "card": received_card,
                "movement": movement,
                "cost_eur": known_cost,
                "consideration_cards": list(sent_cards) if movement_cash_direction == "purchase" else [],
                "timestamp": _movement_timestamp(movement),
            })

        # Si el intercambio se utiliza para adquirir una carta pagando efectivo
        # y otras cartas, estas últimas son la contraprestación de esa compra.
        # No deben abrir además ciclos de venta independientes.
        disposal_cards = [] if (
            direction == "trade" and movement_cash_direction == "purchase" and received_cards
        ) else sent_cards
        for sold_card in disposal_cards:
            sale_cash_direction = movement.get("cash_direction") or movement.get("direction")
            disposals.append({
                "card": sold_card,
                "movement": movement,
                "net_eur": (
                    Decimal(str(movement.get("net_eur") or 0))
                    if len(sent_cards) == 1 and sale_cash_direction == "sale"
                    else None
                ),
                "sent_count": len(sent_cards),
                "timestamp": _movement_timestamp(movement),
            })

    unused_acquisitions = set(range(len(acquisitions)))

    def closest_candidate(indexes: list[int], sale_at: datetime) -> int | None:
        if not indexes:
            return None
        previous = [index for index in indexes if acquisitions[index]["timestamp"] <= sale_at]
        if previous:
            return max(previous, key=lambda index: acquisitions[index]["timestamp"])
        return min(indexes, key=lambda index: acquisitions[index]["timestamp"])

    for disposal in sorted(disposals, key=lambda item: item["timestamp"]):
        sold_card = disposal["card"]
        sold_asset = str(sold_card.get("asset_id") or "")
        exact_candidates = [
            index for index in unused_acquisitions
            if sold_asset and str(acquisitions[index]["card"].get("asset_id") or "") == sold_asset
        ]
        match_index = closest_candidate(exact_candidates, disposal["timestamp"])
        if match_index is None:
            sold_key = _player_card_key(sold_card)
            equivalent_candidates = [
                index for index in unused_acquisitions
                if _player_card_key(acquisitions[index]["card"]) == sold_key
            ]
            match_index = closest_candidate(equivalent_candidates, disposal["timestamp"])
        if match_index is None:
            continue

        unused_acquisitions.remove(match_index)
        purchase = acquisitions[match_index]
        exact_card = bool(
            sold_asset
            and str(purchase["card"].get("asset_id") or "") == sold_asset
        )
        purchase_after_sale = purchase["timestamp"] > disposal["timestamp"]
        movement = disposal["movement"]
        purchase_cost = purchase.get("cost_eur")
        consideration_cards = purchase.get("consideration_cards") or []
        sale_net = disposal.get("net_eur")
        balance = sale_net - purchase_cost if sale_net is not None and purchase_cost is not None else None
        notes = []
        if not exact_card:
            buy_serial = purchase["card"].get("serial_number")
            sell_serial = sold_card.get("serial_number")
            notes.append(f"Cartas distintas: compra #{buy_serial or '—'} · venta #{sell_serial or '—'}")
        if purchase_after_sale:
            notes.append("La compra es posterior a la venta; se agrupan por jugador, rareza y temporada")
        received_in_trade = movement.get("received_cards") or []
        if received_in_trade:
            names = ", ".join(card.get("player") or "Carta" for card in received_in_trade)
            notes.append(f"El intercambio incluyó recibir {names}")
        if disposal["sent_count"] > 1:
            notes.append(JOINT_SALE_NOTE)
        if purchase_cost is None:
            notes.append("Coste de adquisición no determinable porque la carta llegó en un intercambio o lote")

        cycles.append({
            "id": f"cycle:{purchase['movement'].get('id')}:{movement.get('id')}:{sold_asset}",
            "occurred_at": max(purchase["timestamp"], disposal["timestamp"]).isoformat(),
            "purchase_at": purchase["movement"].get("occurred_at"),
            "sale_at": movement.get("occurred_at"),
            "purchase": purchase["movement"],
            "sale": movement,
            "purchase_card": purchase["card"],
            "sale_card": sold_card,
            "exact_card": exact_card,
            "purchase_after_sale": purchase_after_sale,
            "purchase_cost_eur": purchase_cost,
            "trade_sent_cards": list(consideration_cards),
            "sale_net_eur": sale_net,
            "balance_eur": balance,
            "category": (
                "laliga_inseason"
                if "laliga_inseason" in {
                    purchase["movement"].get("category"),
                    movement.get("category"),
                } or any(
                    bool(card.get("is_laliga"))
                    for card in (purchase["card"], sold_card)
                )
                else "other"
            ),
            "movement_ids": list(dict.fromkeys(filter(None, (
                str(purchase["movement"].get("id") or ""),
                str(movement.get("id") or ""),
            )))),
            "trade_received_cards": list(received_in_trade),
            "derived_sales": [],
            "derived_sale_net_eur": Decimal("0"),
            "realized_proceeds_eur": sale_net,
            "pending_received_cards": list(received_in_trade),
            "has_unknown_proceeds": sale_net is None,
            "is_complete": not received_in_trade and sale_net is not None,
            "notes": notes,
            "sent_count": disposal["sent_count"],
            "sale_cash_direction": movement.get("cash_direction") or movement.get("direction"),
        })

    cycles = _merge_joint_disposals(cycles)

    child_cycle_by_origin: dict[tuple[str, str], int] = {}
    for index, cycle in enumerate(cycles):
        for part in cycle.get("joint_parts") or []:
            if not part.get("exact_card"):
                continue
            part_movement_id = str((part.get("purchase") or {}).get("id") or "")
            part_asset_id = str((part.get("purchase_card") or {}).get("asset_id") or "")
            if part_movement_id and part_asset_id:
                child_cycle_by_origin[(part_movement_id, part_asset_id)] = index
        if cycle.get("joint_parts"):
            continue
        # A downstream sale belongs to the original operation only when the exact
        # card received in the trade is the one disposed of later. Player-level
        # fallback matching is useful for standalone summaries, but would
        # otherwise attribute a different serial's proceeds to this chain.
        if not cycle.get("exact_card"):
            continue
        purchase_movement_id = str((cycle.get("purchase") or {}).get("id") or "")
        purchase_asset_id = str((cycle.get("purchase_card") or {}).get("asset_id") or "")
        if purchase_movement_id and purchase_asset_id:
            child_cycle_by_origin[(purchase_movement_id, purchase_asset_id)] = index

    merged_cycle_indexes: set[int] = set()
    enriched_cycle_indexes: set[int] = set()

    def enrich_cycle(index: int, ancestry: set[int] | None = None) -> dict:
        cycle = cycles[index]
        if index in enriched_cycle_indexes:
            return cycle
        ancestry = set(ancestry or ())
        if index in ancestry:
            return cycle
        ancestry.add(index)

        immediate = cycle.get("sale_net_eur")
        realized = immediate if immediate is not None else Decimal("0")
        unknown = immediate is None
        pending = []
        derived_sales = []
        latest_timestamp = _movement_timestamp({"occurred_at": cycle.get("occurred_at")})
        sale_movement_id = str((cycle.get("sale") or {}).get("id") or "")

        for received_card in cycle.get("trade_received_cards") or []:
            received_asset_id = str(received_card.get("asset_id") or "")
            child_index = child_cycle_by_origin.get((sale_movement_id, received_asset_id))
            if child_index is None or child_index in ancestry:
                pending.append(received_card)
                continue

            child = enrich_cycle(child_index, ancestry)
            merged_cycle_indexes.add(child_index)
            child_net = child.get("sale_net_eur")
            child_sale_at = child.get("sale_at")
            derived_sales.append({
                "card": child.get("sale_card") or received_card,
                "occurred_at": child_sale_at,
                "market": (child.get("sale") or {}).get("market") or "Venta",
                "net_eur": child_net,
                "received_cards": child.get("trade_received_cards") or [],
            })
            derived_sales.extend(child.get("derived_sales") or [])
            child_realized = child.get("realized_proceeds_eur")
            if child_realized is not None:
                realized += Decimal(str(child_realized))
            unknown = unknown or bool(child.get("has_unknown_proceeds"))
            pending.extend(child.get("pending_received_cards") or [])
            cycle["movement_ids"] = list(dict.fromkeys(
                (cycle.get("movement_ids") or []) + (child.get("movement_ids") or [])
            ))
            child_timestamp = _movement_timestamp({"occurred_at": child.get("occurred_at")})
            latest_timestamp = max(latest_timestamp, child_timestamp)

        cycle["derived_sales"] = derived_sales
        cycle["derived_sale_net_eur"] = realized - (immediate if immediate is not None else Decimal("0"))
        cycle["realized_proceeds_eur"] = realized
        cycle["pending_received_cards"] = pending
        cycle["has_unknown_proceeds"] = unknown
        cycle["is_complete"] = not pending and not unknown
        purchase_cost = cycle.get("purchase_cost_eur")
        cycle["balance_eur"] = realized - purchase_cost if purchase_cost is not None else None
        cycle["occurred_at"] = latest_timestamp.isoformat()
        if pending:
            cycle["notes"].append(
                f"{len(pending)} carta{'s' if len(pending) != 1 else ''} recibida"
                f"{'s' if len(pending) != 1 else ''} sigue{'n' if len(pending) != 1 else ''} sin venta contabilizada"
            )
        enriched_cycle_indexes.add(index)
        return cycle

    for cycle_index in range(len(cycles)):
        enrich_cycle(cycle_index)

    result = [cycle for index, cycle in enumerate(cycles) if index not in merged_cycle_indexes]
    result.sort(key=lambda cycle: str(cycle.get("occurred_at") or ""), reverse=True)
    return result


def build_crafting_history(movements: list[dict]) -> list[dict]:
    """Enlaza cada carta creada con esencia con su salida posterior, si existe."""
    disposals: dict[str, list[dict]] = {}
    for movement in movements:
        if movement.get("category") == "crafting":
            continue
        sent_cards = movement.get("sent_cards") or (
            movement.get("cards") or [] if movement.get("direction") == "sale" else []
        )
        for card in sent_cards:
            asset_id = str(card.get("asset_id") or "")
            if asset_id:
                disposals.setdefault(asset_id, []).append(movement)

    history = []
    for source in movements:
        if source.get("category") != "crafting":
            continue
        row = dict(source)
        card = (row.get("cards") or [{}])[0]
        asset_id = str(card.get("asset_id") or "")
        crafted_at = _movement_timestamp(row)
        candidates = [
            movement for movement in disposals.get(asset_id, [])
            if _movement_timestamp(movement) >= crafted_at
        ]
        disposition = min(candidates, key=_movement_timestamp) if candidates else None
        if disposition:
            sent_cards = disposition.get("sent_cards") or disposition.get("cards") or []
            cash_direction = disposition.get("cash_direction") or disposition.get("direction")
            row["craft_status"] = "exchanged" if disposition.get("direction") == "trade" else "sold"
            row["disposition"] = disposition
            row["sale_at"] = disposition.get("occurred_at")
            row["sale_market"] = disposition.get("market") or "Salida"
            row["sale_net_eur"] = (
                Decimal(str(disposition.get("net_eur") or 0))
                if len(sent_cards) == 1 and cash_direction == "sale"
                else None
            )
            row["sale_fee_eur"] = Decimal(str(disposition.get("fee_eur") or 0))
            row["sale_received_cards"] = disposition.get("received_cards") or []
        elif row.get("craft_owned_by_me"):
            row["craft_status"] = "held"
        else:
            row["craft_status"] = "unknown"
        history.append(row)
    history.sort(key=lambda row: str(row.get("occurred_at") or ""), reverse=True)
    return history


def enrich_pending_card_floors(
    movements: list[dict],
    *,
    headers: dict,
    progress: Callable[[int, str], None] | None = None,
) -> int:
    """Guarda el suelo actual solo para las cartas recibidas aún no vendidas."""
    pending_by_asset: dict[str, dict] = {}
    for cycle in build_trade_cycles(movements):
        for card in cycle.get("pending_received_cards") or []:
            asset_id = str(card.get("asset_id") or "")
            if asset_id:
                pending_by_asset[asset_id] = card
    if not pending_by_asset:
        return 0

    floors: dict[str, float | None] = {}
    asset_ids = sorted(pending_by_asset)
    for start in range(0, len(asset_ids), 20):
        chunk = asset_ids[start:start + 20]
        data = graphql_request(PENDING_CARD_FLOORS_QUERY, {"assetIds": chunk}, headers=headers)
        for raw_card in (data.get("tokens") or {}).get("anyCards") or []:
            asset_id = str((raw_card or {}).get("assetId") or "")
            if not asset_id:
                continue
            offer = (((raw_card or {}).get("lowestPriceCard") or {}).get("liveSingleSaleOffer") or {})
            amounts = ((offer.get("receiverSide") or {}).get("amounts") or {})
            floors[asset_id] = _money(amounts).get("eur") or None
        if progress:
            progress(len(movements), f"Valorando cartas pendientes {min(start + 20, len(asset_ids))}/{len(asset_ids)}")

    for movement in movements:
        for field in ("cards", "sent_cards", "received_cards"):
            for card in movement.get(field) or []:
                asset_id = str(card.get("asset_id") or "")
                if asset_id in pending_by_asset:
                    card["market_floor_eur"] = floors.get(asset_id)
    return len(asset_ids)


def collect_public_reward_history(
    manager_slug: str,
    *,
    start_date: date = date(2026, 8, 12),
    progress: Callable[[int, str], None] | None = None,
    headers: dict | None = None,
) -> dict:
    """Reconstruye operaciones completadas y premios públicos de un manager."""
    headers = headers or build_headers()
    trades: list[dict] = []
    reward_entries: list[dict] = []
    manager_nickname = manager_slug
    public_user: dict = {}
    cutoff = datetime.combine(start_date, time.min, tzinfo=ZoneInfo("Europe/Madrid")).astimezone(timezone.utc)

    cursor = None
    page = 0
    while True:
        page += 1
        data = graphql_request(PUBLIC_COMPLETED_TRADES_QUERY, {
            "managerSlug": manager_slug,
            "first": 50,
            "after": cursor,
        }, headers=headers)
        public_user = data.get("user") or {}
        manager_nickname = str(public_user.get("nickname") or manager_nickname)
        connection = public_user.get("trades") or {}
        page_dates: list[datetime] = []
        for trade in connection.get("nodes") or []:
            if trade.get("transactionDate"):
                page_dates.append(_movement_timestamp({"occurred_at": trade.get("transactionDate")}))
            if not _is_completed_public_trade(trade):
                continue
            occurred_at = _movement_timestamp({"occurred_at": trade.get("transactionDate")})
            if occurred_at >= cutoff:
                trades.append(trade)
        if progress:
            progress(len(trades), f"{len(trades)} transacciones públicas · página {page}")
        page_info = connection.get("pageInfo") or {}
        reached_start = bool(page_dates and min(page_dates) < cutoff)
        if reached_start or not page_info.get("hasNextPage"):
            break
        cursor = page_info.get("endCursor")

    operations = [operation for trade in trades if (operation := _operation_from_trade(trade))]
    # El histórico público aporta el equivalente en euros, pero no permite
    # asegurar qué monedero ni qué créditos usó otro manager.
    for operation in operations:
        operation["paymentCurrency"] = ""

    public_crafting_by_asset: dict[str, dict] = {}
    cutoff_iso = cutoff.isoformat().replace("+00:00", "Z")
    for mode, date_filter in (("conservadas", "ownedSinceAfter"), ("transferidas", "transferredOutAfter")):
        cursor = None
        craft_page = 0
        while True:
            craft_page += 1
            variables = {
                "managerSlug": manager_slug,
                "first": 20,
                "after": cursor,
                "ownedSinceAfter": cutoff_iso if date_filter == "ownedSinceAfter" else None,
                "transferredOutAfter": cutoff_iso if date_filter == "transferredOutAfter" else None,
            }
            data = graphql_request(PUBLIC_CRAFTING_CARDS_QUERY, variables, headers=headers)
            public_user = data.get("user") or public_user
            connection = public_user.get("cards") or {}
            for raw_card in connection.get("nodes") or []:
                movement = _public_crafting_movement(raw_card, manager_slug, cutoff)
                if movement:
                    public_crafting_by_asset[str((movement.get("cards") or [{}])[0].get("asset_id") or "")] = movement
            if progress:
                progress(
                    len(trades),
                    f"{len(public_crafting_by_asset)} cartas de crafting públicas · {mode} {craft_page}",
                )
            page_info = connection.get("pageInfo") or {}
            if not page_info.get("hasNextPage"):
                break
            cursor = page_info.get("endCursor")

    cursor = None
    page = 0

    while True:
        page += 1
        data = graphql_request(PUBLIC_MANAGER_REWARDS_QUERY, {
            "managerSlug": manager_slug,
            "last": 25,
            "before": cursor,
        }, headers=headers)
        public_user = data.get("user") or public_user
        manager_nickname = str(public_user.get("nickname") or manager_nickname)
        connection = ((data.get("so5") or {}).get("allSo5Fixtures") or {})
        fixture_dates: list[date] = []

        for fixture in connection.get("nodes") or []:
            if fixture.get("__typename") != "So5Fixture":
                continue
            fixture_end = _movement_timestamp({"occurred_at": fixture.get("endDate")})
            if fixture.get("endDate"):
                fixture_dates.append(fixture_end.date())
                if fixture_end.date() < start_date:
                    continue
            results = fixture.get("userFixtureResults") or {}
            for reward in results.get("eligibleOrSo5Rewards") or []:
                if reward.get("__typename") != "So5Reward":
                    continue
                reward_fixture = reward.get("so5Fixture") or {}
                reward_entries.append({
                    "id": f"public:{reward.get('id')}",
                    "date": (
                        reward_fixture.get("rewardsDeliveryDate")
                        or fixture.get("rewardsDeliveryDate")
                        or fixture.get("endDate")
                    ),
                    "entryType": "REWARD",
                    "provisional": False,
                    "aasmState": str(reward.get("aasmState") or "").upper(),
                    "amounts": reward.get("amount") or {},
                    "tokenOperation": reward,
                })

        if progress:
            progress(len(reward_entries), f"{len(reward_entries)} recompensas públicas · página {page}")
        page_info = connection.get("pageInfo") or {}
        reached_start = bool(fixture_dates and min(fixture_dates) < start_date)
        if reached_start or not page_info.get("hasPreviousPage"):
            break
        cursor = page_info.get("startCursor")

    try:
        boards_data = graphql_request(PUBLIC_PRO_MODE_BOARDS_QUERY, {"managerSlug": manager_slug}, headers=headers)
        public_boards = ((boards_data.get("user") or {}).get("boards") or [])
    except Exception:  # El modo Pro es un extra: si falla, no se pierde el resto.
        public_boards = []
    public_boards = list({
        str(board.get("id") or index): board
        for index, board in enumerate(public_boards + _hot_streak_boards(
            PUBLIC_HOT_STREAK_BOARD_QUERY, {"managerSlug": manager_slug}, "user", headers,
        ))
    }.values())
    public_pro_rewards = _pro_mode_rewards(public_boards, cutoff)
    reward_entries.extend(_public_pro_mode_entries(public_pro_rewards))
    reward_entries.extend(_manual_public_reward_entries(manager_slug))
    if progress:
        progress(len(reward_entries), f"{len(public_pro_rewards)} niveles públicos del modo Pro")

    reward_operations = [entry.get("tokenOperation") or {} for entry in reward_entries]
    asset_ids = sorted({
        str(card.get("assetId"))
        for operation in operations + reward_operations
        for card in _raw_cards_from_operation(operation)
        if card.get("assetId")
    })
    card_by_asset: dict[str, dict] = {}
    for start in range(0, len(asset_ids), 100):
        chunk = asset_ids[start:start + 100]
        data = graphql_request(CARD_DETAILS_QUERY, {"assetIds": chunk}, headers=headers)
        for card in (data.get("tokens") or {}).get("anyCards") or []:
            if card and card.get("assetId"):
                card_by_asset[str(card["assetId"])] = card
        if progress:
            progress(len(reward_entries), f"Cargando cartas {min(start + 100, len(asset_ids))}/{len(asset_ids)}")

    movements = [
        movement
        for operation in operations
        if (movement := _movement_from_group([{
            "id": operation.get("id"),
            "date": operation.get("transactionDate") or (operation.get("auction") or {}).get("transactionDate"),
            "entryType": "PAYMENT",
            "amounts": operation.get("amounts") or operation.get("price") or {},
            "tokenOperation": operation,
        }], manager_slug, card_by_asset))
    ]
    known_ids: set[str] = set()
    known_ids.update(str(movement.get("id") or "") for movement in movements)
    for entry in reward_entries:
        reward = _movement_from_group([entry], manager_slug, card_by_asset)
        if not reward or reward["id"] in known_ids:
            continue
        reward["market"] = _reward_market(entry.get("tokenOperation") or {})
        reward["competition_rarities"] = _reward_competition_rarities(entry.get("tokenOperation") or {}, reward["market"])
        if str(reward["id"]).startswith("manual:"):
            reward["manual"] = True
        movements.append(reward)
        known_ids.add(reward["id"])
    movements.extend(public_crafting_by_asset.values())

    minimum = datetime.min.replace(tzinfo=timezone.utc).isoformat()
    movements.sort(key=lambda movement: movement.get("occurred_at") or minimum, reverse=True)
    enrich_pending_card_floors(movements, headers=headers, progress=progress)
    if progress:
        progress(len(movements), f"{len(movements)} movimientos públicos guardados")
    return {
        "manager_slug": str(public_user.get("slug") or manager_slug),
        "manager_nickname": manager_nickname,
        "movements": movements,
    }


def _collect_essence_history(cutoff: datetime, headers: dict | None) -> tuple[list[dict], list[dict]]:
    """Entradas y salidas de esencia desde ``cutoff`` según el historial de Sorare."""
    credits: list[dict] = []
    debits: list[dict] = []
    for rarity in ESSENCE_RARITIES:
        for direction, target in (("CREDIT", credits), ("DEBIT", debits)):
            cursor = None
            while True:
                data = graphql_request(ESSENCE_HISTORY_QUERY, {
                    "rarity": rarity, "filterBy": direction, "first": 100, "after": cursor,
                }, headers=headers)
                connection = ((data.get("currentUser") or {}).get("cardShardsHistoryTransactions") or {})
                reached_start = False
                for node in connection.get("nodes") or []:
                    when = _movement_timestamp({"occurred_at": node.get("date")})
                    if when < cutoff:
                        reached_start = True
                        continue
                    target.append({
                        "id": str(node.get("id") or ""),
                        "source": str(node.get("__typename") or ""),
                        "date": node.get("date"),
                        "label": str(node.get("label") or "").strip(),
                        "description": str(node.get("description") or "").strip(),
                        "quantity": abs(int(node.get("totalQuantity") or 0)),
                        "rarity": rarity,
                    })
                page_info = connection.get("pageInfo") or {}
                if reached_start or not page_info.get("hasNextPage"):
                    break
                cursor = page_info.get("endCursor")
    return credits, debits


def _reconcile_pro_essence(pro_rewards: list[dict], credits: list[dict]) -> set[str]:
    """Corrige la esencia de los niveles Pro con lo que Sorare abonó de verdad.

    El tablero y la notificación dan la configuración del nivel, pero Sorare puede
    abonarla en otra rareza y cantidad (p. ej. 950 limited → 237 rare). El abono es
    una misión («Step N») poco después de superar el nivel.
    """
    used: set[str] = set()
    tasks = sorted(
        (credit for credit in credits if credit["source"] == "TaskSource"),
        key=lambda credit: credit["date"] or "",
    )
    for reward in sorted(pro_rewards, key=lambda item: item["completed_at"]):
        essence = [item for item in reward.get("essence") or [] if item.get("rarity") in ESSENCE_RARITIES]
        if not essence:
            continue
        completed = _movement_timestamp({"occurred_at": reward["completed_at"]})

        def in_window(credit, window):
            when = _movement_timestamp({"occurred_at": credit["date"]})
            return credit["id"] not in used and completed - timedelta(minutes=5) <= when <= completed + window

        def distance(credit):
            return abs(_movement_timestamp({"occurred_at": credit["date"]}) - completed)

        exact = [
            credit for credit in tasks
            if in_window(credit, PRO_ESSENCE_MATCH_WINDOW)
            and any(credit["rarity"] == item["rarity"] and credit["quantity"] == int(item.get("quantity") or 0) for item in essence)
        ]
        step = [
            credit for credit in tasks
            if in_window(credit, PRO_ESSENCE_FALLBACK_WINDOW) and credit["label"].casefold().startswith("step")
        ]
        match = min(exact or step, key=distance, default=None)
        if match is None:
            continue
        used.add(match["id"])
        reward["essence"] = [
            item for item in reward["essence"] if item.get("rarity") not in ESSENCE_RARITIES
        ] + [{"__typename": "CardShardsReward", "quantity": match["quantity"], "rarity": match["rarity"]}]
    return used


def _essence_movements(credits: list[dict], debits: list[dict], used: set[str]) -> list[dict]:
    """Esencia que no llega por premios de jornada ni niveles Pro, y la gastada fuera de crafteos."""
    movements = []
    for credit in credits:
        if credit["source"] == "So5RewardSource" or credit["id"] in used or not credit["quantity"]:
            continue
        kind = ESSENCE_SOURCE_LABELS.get(credit["source"], "Esencia")
        if credit["source"] == "TaskSource" and "daily" in credit["description"].casefold():
            kind = "Misión diaria"
        detail = " · ".join(part for part in (credit["label"],) if part)
        movements.append({
            "id": f"essence:{credit['id']}",
            "occurred_at": credit["date"],
            "direction": "reward",
            "cash_direction": "reward",
            "market": f"{kind} · {detail}" if detail else kind,
            "category": "reward",
            "cards": [], "sent_cards": [], "received_cards": [],
            "gross_eur": 0.0, "net_eur": 0.0, "fee_eur": 0.0, "credits_eur": 0.0,
            "currency": "", "eth": 0.0,
            "essence": [{"quantity": credit["quantity"], "rarity": credit["rarity"]}],
            "essence_quantity": credit["quantity"],
            "essence_description": credit["rarity"].replace("_", " ").title(),
            "reward_type": "essence",
            "reward_rarity": credit["rarity"],
            "reward_items": [], "reward_item_label": "",
            "entry_types": [],
            "competition_rarities": [],
            "essence_source": credit["source"],
        })
    for debit in debits:
        # Los crafteos completados ya salen en Crafting con su carta.
        if debit["source"] == "CardSource" or not debit["quantity"]:
            continue
        kind = ESSENCE_SPENT_LABELS.get(debit["source"], "Esencia gastada")
        movements.append({
            "id": f"essence-out:{debit['id']}",
            "occurred_at": debit["date"],
            "direction": "essence_spent",
            "cash_direction": "other",
            "market": f"{kind} · {debit['label']}" if debit["label"] else kind,
            "category": "essence_spent",
            "cards": [], "sent_cards": [], "received_cards": [],
            "gross_eur": 0.0, "net_eur": 0.0, "fee_eur": 0.0, "credits_eur": 0.0,
            "currency": "", "eth": 0.0,
            "essence_spent": debit["quantity"],
            "essence_spent_rarity": debit["rarity"],
            "essence_source": debit["source"],
        })
    return movements


def _drop_monetary_rewards_of_gameweek_prizes(reward_entries: list[dict]) -> None:
    """Un premio de jornada en dinero también llega como MonetaryReward con su rewardId.

    Si ese rewardId es el de un So5Reward ya recogido, es el mismo premio: se quita
    antes de emparejar abonos con niveles Pro/Hot Streaks, para que no se etiquete
    como otro nivel ni se cuente dos veces.
    """
    so5_ids = {
        str((entry.get("tokenOperation") or {}).get("id") or "").split(":")[-1]
        for entry in reward_entries
        if (entry.get("tokenOperation") or {}).get("__typename") == "So5Reward"
    }
    so5_ids.discard("")
    reward_entries[:] = [
        entry for entry in reward_entries
        if not (
            (entry.get("tokenOperation") or {}).get("__typename") == "TokenMonetaryReward"
            and str((entry.get("tokenOperation") or {}).get("rewardId") or "").split(":")[-1] in so5_ids
        )
    ]


def _shard_purchases(primary_payments: dict[str, list[dict]], known_ids: set[str]) -> list[dict]:
    """Compras a Sorare sin cartas (packs de shards de la tienda): no salen en ``trades``."""
    movements = []
    for operation_id, entries in primary_payments.items():
        if operation_id in known_ids:
            continue
        eur = round(sum(abs(int(((entry.get("amounts") or {}).get("eurCents")) or 0)) for entry in entries) / 100, 2)
        if not eur:
            continue
        money = _money(entries[0].get("amounts"))
        movements.append({
            "id": operation_id,
            "occurred_at": min(str(entry.get("date") or "") for entry in entries) or None,
            "direction": "purchase",
            "cash_direction": "purchase",
            "market": "Compra de shards",
            "category": "other",
            "cards": [], "sent_cards": [], "received_cards": [],
            "gross_eur": eur, "net_eur": eur, "fee_eur": 0.0, "credits_eur": 0.0,
            "currency": money["currency"], "eth": money["eth"],
            "essence": [], "essence_quantity": 0, "essence_description": "",
            "reward_type": "", "reward_rarity": "", "reward_items": [], "reward_item_label": "",
            "entry_types": ["PAYMENT"],
        })
    return movements


def _promotion_reward_cards(
    cutoff_iso: str, current_slug: str, known_assets: set[str], headers: dict | None,
) -> list[tuple[str, str]]:
    """(assetId, fecha) de cartas recibidas como recompensa que no vienen de ningún premio leído."""
    own = str(current_slug or "").casefold()
    found = []
    cursor = None
    while True:
        data = graphql_request(OWNED_SINCE_CARDS_QUERY, {
            "first": 100, "after": cursor, "ownedSinceAfter": cutoff_iso,
        }, headers=headers)
        connection = ((data.get("currentUser") or {}).get("cards") or {})
        for card in connection.get("nodes") or []:
            asset_id = str(card.get("assetId") or "")
            if not asset_id or asset_id in known_assets:
                continue
            for owner in card.get("ownershipHistory") or []:
                if (
                    str(owner.get("transferType") or "") == "REWARD"
                    and str(((owner.get("user") or {}).get("slug") or "")).casefold() == own
                    and str(owner.get("from") or "") >= cutoff_iso
                ):
                    found.append((asset_id, str(owner.get("from"))))
                    break
        page_info = connection.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            break
        cursor = page_info.get("endCursor")
    return found


def _apply_paid_amounts(movements: list[dict], paid_cents_by_id: dict[str, int | None]) -> None:
    """Subastas y compras a Sorare: el coste es lo que salió de la cuenta, no el precio.

    Sorare puede cobrar menos que la puja o el precio (p. ej. con un crédito de
    conversión). El apunte de pago es lo real; la diferencia queda en ``credits_eur``.
    """
    for movement in movements:
        paid_cents = paid_cents_by_id.get(str(movement.get("id") or ""))
        if paid_cents is None or movement.get("cash_direction") != "purchase":
            continue
        listed = float(movement.get("gross_eur") or 0)
        paid = round(paid_cents / 100, 2)
        if not paid or paid >= listed:
            continue
        movement["list_price_eur"] = round(listed, 2)
        movement["credits_eur"] = round(listed - paid, 2)
        movement["gross_eur"] = paid
        movement["net_eur"] = paid


def _collect_gameweek_rewards(
    reward_entries: list[dict],
    event_type: str,
    cutoff: datetime,
    headers: dict | None,
    progress: Callable[[int, str], None] | None,
    trade_count: int,
) -> None:
    """Premios propios de las jornadas de un tipo de torneo desde ``cutoff``."""
    seen = {str(entry.get("id")) for entry in reward_entries}
    cursor = None
    fixture_page = 0
    while True:
        fixture_page += 1
        data = graphql_request(GAMEWEEK_REWARDS_QUERY, {"last": 25, "before": cursor, "eventType": event_type}, headers=headers)
        connection = ((data.get("so5") or {}).get("allSo5Fixtures") or {})
        fixture_dates = []
        for fixture in connection.get("nodes") or []:
            fixture_date = fixture.get("rewardsDeliveryDate") or fixture.get("endDate")
            if fixture_date:
                fixture_dates.append(_movement_timestamp({"occurred_at": fixture_date}))
            for reward in fixture.get("mySo5Rewards") or []:
                reward_fixture = reward.get("so5Fixture") or {}
                delivered_at = reward_fixture.get("rewardsDeliveryDate")
                if delivered_at:
                    fixture_dates.append(_movement_timestamp({"occurred_at": delivered_at}))
                    if _movement_timestamp({"occurred_at": delivered_at}) < cutoff:
                        continue
                if f"gameweek:{reward.get('id')}" in seen:
                    continue
                seen.add(f"gameweek:{reward.get('id')}")
                reward_entries.append({
                    "id": f"gameweek:{reward.get('id')}",
                    "date": reward_fixture.get("rewardsDeliveryDate"),
                    "entryType": "REWARD",
                    "provisional": False,
                    "aasmState": "CONFIRMED",
                    "amounts": reward.get("amount") or {},
                    "tokenOperation": reward,
                })
        if progress:
            progress(trade_count, f"{len(reward_entries)} premios de jornada ({event_type}) · página {fixture_page}")
        page_info = connection.get("pageInfo") or {}
        reached_start = bool(fixture_dates and min(fixture_dates) < cutoff)
        if reached_start or not page_info.get("hasPreviousPage"):
            break
        cursor = page_info.get("startCursor")


def collect_movement_history(
    *,
    start_date: date = date(2026, 8, 12),
    progress: Callable[[int, str], None] | None = None,
    headers: dict | None = None,
) -> list[dict]:
    """Descarga únicamente transacciones completadas y recompensas reclamadas."""
    headers = headers or build_headers()
    trades: list[dict] = []
    current_slug = ""
    cutoff = datetime.combine(start_date, time.min, tzinfo=ZoneInfo("Europe/Madrid")).astimezone(timezone.utc)
    cutoff_iso = cutoff.isoformat().replace("+00:00", "Z")
    cursor = None
    page = 0
    while True:
        page += 1
        data = graphql_request(COMPLETED_TRADES_QUERY, {"first": 100, "after": cursor}, headers=headers)
        current_user = data.get("currentUser") or {}
        current_slug = current_slug or str(current_user.get("slug") or "")
        connection = current_user.get("trades") or {}
        page_dates = [
            _movement_timestamp({"occurred_at": trade.get("transactionDate")})
            for trade in connection.get("nodes") or [] if trade.get("transactionDate")
        ]
        trades.extend(
            trade for trade in connection.get("nodes") or []
            if trade.get("transactionDate")
            and _movement_timestamp({"occurred_at": trade.get("transactionDate")}) >= cutoff
        )
        if progress:
            progress(len(trades), f"{len(trades)} transacciones completadas · página {page}")
        page_info = connection.get("pageInfo") or {}
        if (page_dates and min(page_dates) < cutoff) or not page_info.get("hasNextPage"):
            break
        cursor = page_info.get("endCursor")

    operations = [operation for trade in trades if (operation := _operation_from_trade(trade))]

    payment_currencies: dict[str, set[str]] = {}
    # Lo que de verdad salió de la cuenta en cada compra (EUR + ETH en euros).
    paid_cents: dict[str, int] = {}
    primary_payments: dict[str, list[dict]] = {}
    # ``account.accountable`` puede ser CommonAccount y no identifica la
    # divisa. Consultar la conexión una vez por moneda sí lo hace: Sorare solo
    # devuelve en cada pasada los apuntes que realmente se pagaron con ese
    # saldo. Esto también corrige subastas denominadas en ETH pero abonadas con
    # EUR (fiatPayment puede ser false en esos casos).
    for api_currency, display_currency in (("EUR", "EUR"), ("WEI", "ETH")):
        cursor = None
        payment_page = 0
        while True:
            payment_page += 1
            data = graphql_request(PAYMENT_ACCOUNTS_QUERY, {
                "first": 100,
                "after": cursor,
                "currencies": [api_currency],
                "startDate": cutoff_iso,
            }, headers=headers)
            connection = ((data.get("currentUser") or {}).get("accountEntries") or {})
            for entry in connection.get("nodes") or []:
                token_operation = entry.get("tokenOperation") or {}
                operation_id = str(token_operation.get("id") or "")
                if (
                    operation_id
                    and not entry.get("provisional")
                    and entry.get("aasmState") == "CONFIRMED"
                ):
                    # El Bid del apunte no siempre es el bestBid de la subasta: se
                    # guarda también por subasta, que sí coincide siempre.
                    auction_id = str((token_operation.get("auction") or {}).get("id") or "")
                    cents = abs(int(((entry.get("amounts") or {}).get("eurCents")) or 0))
                    for key in {operation_id, f"auction:{auction_id}" if auction_id else operation_id}:
                        payment_currencies.setdefault(key, set()).add(display_currency)
                        paid_cents[key] = paid_cents.get(key, 0) + cents
                    if token_operation.get("__typename") == "TokenPrimaryOffer":
                        primary_payments.setdefault(operation_id, []).append(entry)
            if progress:
                progress(
                    len(trades),
                    f"Verificando pagos en {display_currency} · página {payment_page}",
                )
            page_info = connection.get("pageInfo") or {}
            if not page_info.get("hasNextPage"):
                break
            cursor = page_info.get("endCursor")
    def payment_key(operation: dict) -> str:
        auction_id = str((operation.get("auction") or {}).get("id") or "")
        if operation.get("__typename") == "TokenBid" and f"auction:{auction_id}" in payment_currencies:
            return f"auction:{auction_id}"
        return str(operation.get("id") or "")

    for operation in operations:
        currencies = payment_currencies.get(payment_key(operation), set())
        payment_currency = next(iter(currencies)) if len(currencies) == 1 else ""
        operation["paymentCurrency"] = payment_currency

    reward_entries: list[dict] = []
    for event_type in GAMEWEEK_EVENT_TYPES:
        try:
            _collect_gameweek_rewards(reward_entries, event_type, cutoff, headers, progress, len(trades))
        except Exception as exc:
            # Las jornadas clásicas son el núcleo; los demás torneos son un extra.
            if event_type == "CLASSIC":
                raise
            if progress:
                progress(len(trades), f"No se pudieron leer los premios {event_type}: {exc}")

    cursor = None
    reward_page = 0
    while True:
        reward_page += 1
        data = graphql_request(REWARD_ENTRIES_QUERY, {
            "first": 100, "after": cursor, "startDate": cutoff_iso,
        }, headers=headers)
        connection = ((data.get("currentUser") or {}).get("accountEntries") or {})
        reward_entries.extend(
            entry for entry in connection.get("nodes") or []
            if not entry.get("provisional")
            and entry.get("aasmState") == "CONFIRMED"
            and (entry.get("tokenOperation") or {}).get("__typename") in {"So5Reward", "TokenMonetaryReward"}
        )
        if progress:
            progress(len(trades), f"{len(reward_entries)} recompensas confirmadas · página {reward_page}")
        page_info = connection.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            break
        cursor = page_info.get("endCursor")

    try:
        boards_data = graphql_request(PRO_MODE_BOARDS_QUERY, {}, headers=headers)
        boards = ((boards_data.get("currentUser") or {}).get("boards") or [])
    except Exception:  # El modo Pro es un extra: si falla, no se pierde el resto.
        boards = []
    boards = list({
        str(board.get("id") or index): board
        for index, board in enumerate(boards + _hot_streak_boards(HOT_STREAK_BOARD_QUERY, {}, "currentUser", headers))
    }.values())
    notifications: list[dict] = []
    cursor = None
    try:
        while True:
            data = graphql_request(PRO_LEVEL_NOTIFICATIONS_QUERY, {"first": 100, "after": cursor}, headers=headers)
            connection = ((data.get("currentUser") or {}).get("anyNotifications") or {})
            nodes = connection.get("nodes") or []
            # Solo interesan los niveles superados; el resto (ofertas, pujas…) solo marca la fecha.
            notifications.extend(
                node for node in nodes
                if node.get("__typename") == "TaskNotification" and node.get("name") == "task_completed"
            )
            dates = [node["createdAt"] for node in nodes if node.get("createdAt")]
            page_info = connection.get("pageInfo") or {}
            if not page_info.get("hasNextPage") or (dates and _movement_timestamp({"occurred_at": min(dates)}) < cutoff):
                break
            cursor = page_info.get("endCursor")
    except Exception as exc:  # Igual que los tableros: un extra que no debe tumbar el historial.
        if progress:
            progress(len(trades), f"No se pudieron leer las notificaciones de niveles Pro: {exc}")
    pro_rewards = _merge_pro_mode_rewards(
        _pro_mode_rewards(boards, cutoff),
        _pro_mode_notification_rewards(notifications, cutoff, boards),
    )
    try:
        essence_credits, essence_debits = _collect_essence_history(cutoff, headers)
    except Exception as exc:  # Extra: si falla, se mantiene la esencia de premios y niveles.
        essence_credits, essence_debits = [], []
        if progress:
            progress(len(trades), f"No se pudo leer el historial de esencia: {exc}")
    used_essence = _reconcile_pro_essence(pro_rewards, essence_credits)
    _drop_monetary_rewards_of_gameweek_prizes(reward_entries)
    _apply_pro_mode_rewards(reward_entries, pro_rewards)
    if progress:
        progress(len(trades), f"{len(pro_rewards)} niveles del modo Pro superados")

    crafted_data = graphql_request(CRAFTED_CARDS_QUERY, {}, headers=headers)
    crafted_user = crafted_data.get("currentUser") or {}
    current_slug = current_slug or str(crafted_user.get("slug") or "")
    crafting_movements = _crafting_movements_from_chests(
        crafted_user.get("cardShardsChests") or [], current_slug,
    )
    if progress:
        progress(len(trades), f"{len(crafting_movements)} cartas abiertas con esencia")

    known_assets = {
        str(card.get("assetId"))
        for operation in operations + [entry.get("tokenOperation") or {} for entry in reward_entries]
        for card in _raw_cards_from_operation(operation)
        if card.get("assetId")
    } | {
        str(card.get("asset_id"))
        for movement in crafting_movements
        for card in movement.get("cards") or []
        if card.get("asset_id")
    }
    try:
        promotion_cards = _promotion_reward_cards(cutoff_iso, current_slug, known_assets, headers)
    except Exception as exc:  # Extra: no debe tumbar el historial.
        promotion_cards = []
        if progress:
            progress(len(trades), f"No se pudieron revisar las cartas de promociones: {exc}")
    for asset_id, received_at in promotion_cards:
        # P. ej. la promoción que regalaba esencia o una carta al comprar al instante.
        reward_entries.append({
            "id": f"promo:{asset_id}",
            "date": received_at,
            "entryType": "REWARD",
            "provisional": False,
            "aasmState": "CONFIRMED",
            "amounts": {},
            "tokenOperation": {
                "__typename": "So5Reward",
                "id": f"promo:{asset_id}",
                "amount": None,
                "rewardCards": [{"anyCard": {"assetId": asset_id}}],
                "rewards": [],
                "rewardConfigs": [],
                "_market": "Promoción",
                "_competition_rarities": [],
            },
        })

    reward_operations = [entry.get("tokenOperation") or {} for entry in reward_entries]
    asset_ids = sorted({
        str(card.get("assetId"))
        for operation in operations + reward_operations
        for card in _raw_cards_from_operation(operation)
        if card.get("assetId")
    })
    card_by_asset: dict[str, dict] = {}
    for start in range(0, len(asset_ids), 100):
        chunk = asset_ids[start:start + 100]
        data = graphql_request(CARD_DETAILS_QUERY, {"assetIds": chunk}, headers=headers)
        for card in (data.get("tokens") or {}).get("anyCards") or []:
            if card and card.get("assetId"):
                card_by_asset[str(card["assetId"])] = card
        if progress:
            progress(len(trades), f"Cargando cartas {min(start + 100, len(asset_ids))}/{len(asset_ids)}")

    movements = [
        movement
        for operation in operations
        if (movement := _movement_from_group([{
            "id": operation.get("id"),
            "date": operation.get("transactionDate") or (operation.get("auction") or {}).get("transactionDate"),
            "entryType": "PAYMENT",
            "amounts": operation.get("amounts") or operation.get("price") or {},
            "tokenOperation": operation,
        }], current_slug, card_by_asset))
    ]
    movements.extend(_shard_purchases(
        primary_payments, {str(operation.get("id") or "") for operation in operations},
    ))
    _apply_paid_amounts(movements, {
        str(operation.get("id") or ""): paid_cents.get(payment_key(operation))
        for operation in operations
        if operation.get("__typename") in {"TokenBid", "TokenPrimaryOffer"}
    })

    reward_groups: dict[str, list[dict]] = {}
    for entry in reward_entries:
        operation = entry.get("tokenOperation") or {}
        key = str(operation.get("id") or entry.get("id"))
        reward_groups.setdefault(key, []).append(entry)
    known_ids = {movement["id"] for movement in movements}
    for entries in reward_groups.values():
        reward = _movement_from_group(entries, current_slug, card_by_asset)
        if not reward or reward["id"] in known_ids:
            continue
        reward["market"] = _reward_market(entries[0].get("tokenOperation") or {})
        reward["competition_rarities"] = _reward_competition_rarities(entries[0].get("tokenOperation") or {}, reward["market"])
        movements.append(reward)
        known_ids.add(reward["id"])
    movements.extend(crafting_movements)
    if essence_credits or essence_debits:
        movements.extend(_essence_movements(essence_credits, essence_debits, used_essence))
    movements = [
        movement for movement in movements
        if _movement_timestamp(movement) >= cutoff
    ]
    enrich_pending_card_floors(movements, headers=headers, progress=progress)
    if progress:
        progress(len(trades), f"{len(movements)} movimientos completados y recompensas")

    minimum = datetime.min.replace(tzinfo=timezone.utc).isoformat()
    movements.sort(key=lambda movement: movement.get("occurred_at") or minimum, reverse=True)
    return movements
