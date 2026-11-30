#!/usr/bin/env python3
"""
Módulo de utilidades para interactuar con la API de Sorare.
Funciones reutilizables para: autenticación, consultas GraphQL,
obtención de precios, conversión de divisas, etc.
"""

import requests
import sys
import os
import re
import time

SORARE_API_URL = "https://api.sorare.com/graphql"
DEFAULT_CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'config', 'config.txt')


# ---------------------------------------------------------------------------
# Configuración y autenticación
# ---------------------------------------------------------------------------

_TELEGRAM_TOKEN_RE = re.compile(r"bot\d+:[A-Za-z0-9_-]+")


def redact_secrets(text):
    """Oculta el token del bot de Telegram en mensajes de error antes de guardarlos."""
    return _TELEGRAM_TOKEN_RE.sub("bot<oculto>", str(text))


def read_config(config_path=None):
    """Lee las variables del archivo config.txt."""
    if config_path is None:
        config_path = DEFAULT_CONFIG_PATH
    config = {}
    with open(config_path, 'r', encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if line and '=' in line:
                key, value = line.split('=', 1)
                config[key.strip()] = value.strip()
    return config


def build_headers(config=None):
    """Construye los headers de autenticación a partir de la config."""
    if config is None:
        config = read_config()
    jwt_token = config.get('JWT_TOKEN')
    jwt_aud = config.get('JWT_AUD', 'myapp')
    if not jwt_token:
        print("Error: JWT_TOKEN no encontrado en config.txt")
        sys.exit(1)
    headers = {
        'content-type': 'application/json',
        'Authorization': f'Bearer {jwt_token}',
        'JWT-AUD': jwt_aud,
    }
    api_key = config.get('APIKEY') or config.get('API_KEY')
    if api_key:
        headers['APIKEY'] = api_key
    return headers


# ---------------------------------------------------------------------------
# Peticiones GraphQL
# ---------------------------------------------------------------------------

def graphql_request(query, variables=None, headers=None):
    """Ejecuta una petición GraphQL contra la API de Sorare."""
    if headers is None:
        headers = build_headers()
    payload = {'query': query}
    if variables:
        payload['variables'] = variables
    resp = None
    for attempt in range(4):
        resp = requests.post(SORARE_API_URL, json=payload, headers=headers, timeout=30)
        if resp.status_code != 429 or attempt == 3:
            break
        try:
            retry_after = float(resp.headers.get("Retry-After") or 5)
        except (TypeError, ValueError):
            retry_after = 5
        time.sleep(max(1, min(retry_after, 60)))
    resp.raise_for_status()
    data = resp.json()
    if 'errors' in data:
        raise RuntimeError(f"GraphQL errors: {data['errors']}")
    return data['data']


def get_account_balances(headers=None):
    """Devuelve los saldos disponibles de la cuenta autenticada."""
    query = '''
    query AccountBalances {
      config { exchangeRate { ethRates { eurCents } } }
      currentUser {
        availableBalances {
          eurCents { eurCents }
          wei { wei }
        }
        conversionCreditsMaxDiscount(sport: FOOTBALL) { eurCents }
      }
    }
    '''
    data = graphql_request(query, headers=headers)
    current_user = (data.get('currentUser') or {})
    eth_rate_cents = int(((((data.get('config') or {}).get('exchangeRate') or {}).get('ethRates') or {}).get('eurCents')) or 0)
    available = current_user.get('availableBalances') or {}
    eur_cents = ((available.get('eurCents') or {}).get('eurCents') or 0)
    wei = ((available.get('wei') or {}).get('wei') or 0)
    credit_cents = ((current_user.get('conversionCreditsMaxDiscount') or {}).get('eurCents') or 0)
    return {
        'eur': int(eur_cents) / 100,
        'eth': int(wei) / 1e18,
        'credits_eur': int(credit_cents) / 100,
        'eth_eur_cents_rate': eth_rate_cents,
    }


def search_players_by_name(query_text, headers=None):
    """Busca jugadores por nombre usando `searchPlayers`.

    Devuelve la identidad suficiente para distinguir jugadores homónimos.
    """
    query = '''
    query SearchPlayers($query: String!) {
      searchPlayers(query: $query) {
        hits {
          __typename
          ... on ComposeTeamBenchCommonPlayer {
            player {
              slug
              displayName
              squaredPictureUrl
              activeClub {
                name
                slug
                pictureUrl
              }
            }
          }
        }
      }
    }
    '''

    data = graphql_request(query, {'query': query_text}, headers=headers)
    hits = (data.get('searchPlayers') or {}).get('hits') or []
    results = []
    for hit in hits:
        player = hit.get('player') if isinstance(hit, dict) else None
        if not player:
            continue
        slug = player.get('slug')
        display_name = player.get('displayName')
        if slug and display_name:
            club = player.get('activeClub') or {}
            results.append({
                'slug': slug,
                'displayName': display_name,
                'pictureUrl': player.get('squaredPictureUrl') or '',
                'team': club.get('name') or '',
                'teamSlug': club.get('slug') or '',
                'teamPictureUrl': club.get('pictureUrl') or '',
            })

    # Sorare mezcla coincidencias exactas con nombres que solo contienen los
    # términos buscados. Las exactas van primero, manteniendo el orden del API.
    normalized_query = ' '.join(str(query_text or '').casefold().split())
    return sorted(
        results,
        key=lambda result: ' '.join(result['displayName'].casefold().split()) != normalized_query,
    )


# ---------------------------------------------------------------------------
# Consultas de cartas y ofertas
# ---------------------------------------------------------------------------

def get_card_info(asset_id, headers=None):
    """Obtiene la info de una carta a partir de su assetId."""
    query = '''
    query GetCardByAssetId($assetId: String!) {
      tokens {
        anyCard(assetId: $assetId) {
          name
          slug
          assetId
          rarityTyped
          seasonYear
          serialNumber
          anyPlayer {
            slug
            displayName
          }
          anyTeam {
            name
          }
          liveSingleSaleOffer {
            senderSide {
              amounts {
                eurCents
                wei
              }
            }
          }
          publicMinPrices {
            eurCents
            wei
          }
          privateMinPrices {
            eurCents
            wei
          }
        }
      }
    }
    '''
    data = graphql_request(query, {'assetId': asset_id}, headers=headers)
    return data['tokens']['anyCard']


def get_live_single_sale_offers(player_slug, headers=None):
    """Obtiene todas las ofertas de venta activas para un jugador."""
    all_offers = []
    cursor = None

    query = '''
    query GetLiveSaleOffers($playerSlug: String, $first: Int!, $after: String) {
      tokens {
        liveSingleSaleOffers(playerSlug: $playerSlug, sport: FOOTBALL, first: $first, after: $after) {
          nodes {
            id
            startDate
            endDate
            sender {
              ... on User {
                slug
                nickname
              }
            }
            senderSide {
              amounts {
                eurCents
                usdCents
                gbpCents
                wei
              }
              anyCards {
                name
                slug
                assetId
                rarityTyped
                seasonYear
                serialNumber
                grade
                inSeasonEligible
                pictureUrl
                anyPlayer {
                  slug
                  displayName
                }
                anyTeam {
                  name
                }
              }
            }
            receiverSide {
              amounts {
                eurCents
                usdCents
                gbpCents
                wei
              }
            }
          }
          pageInfo {
            hasNextPage
            endCursor
          }
          totalCount
        }
      }
    }
    '''

    while True:
        variables = {
            'playerSlug': player_slug,
            'first': 50,
            'after': cursor,
        }
        data = graphql_request(query, variables, headers=headers)
        connection = data['tokens']['liveSingleSaleOffers']
        all_offers.extend(connection['nodes'])

        if not connection['pageInfo']['hasNextPage']:
            break
        cursor = connection['pageInfo']['endCursor']

    return all_offers


def get_recent_prices(
    player_slug,
    rarity,
    season=None,
    headers=None,
    first=10,
    season_eligibility=None,
):
    """Obtiene precios recientes de ventas realizadas para un jugador y rareza."""
    query = '''
    query GetTokenPrices(
      $playerSlug: String!
      $rarity: Rarity!
      $season: Int
      $seasonEligibility: SeasonEligibility
      $first: Int!
    ) {
      tokens {
        tokenPrices(
          playerSlug: $playerSlug
          rarity: $rarity
          season: $season
          seasonEligibility: $seasonEligibility
          first: $first
        ) {
          amounts {
            eurCents
            wei
          }
          date
          card {
            name
            serialNumber
            seasonYear
            grade
            inSeasonEligible
          }
          deal {
            __typename
            ... on TokenOffer {
              type
              senderSide { anyCards { assetId } }
              receiverSide { anyCards { assetId } }
            }
          }
        }
      }
    }
    '''
    variables = {
        'playerSlug': player_slug,
        'rarity': rarity,
        'first': first,
    }
    if season is not None:
        variables['season'] = season
    if season_eligibility is not None:
        variables['seasonEligibility'] = season_eligibility
    data = graphql_request(query, variables, headers=headers)
    return data['tokens']['tokenPrices']


def get_latest_prices(player_slugs, rarity, season=None, headers=None):
    """Obtiene la última venta comparable de varios jugadores en una petición.

    La consulta por alias evita lanzar una petición GraphQL por cada jugador al
    abrir el resumen de pujas.
    """
    clean_slugs = list(dict.fromkeys(str(slug).strip() for slug in player_slugs))
    if not 1 <= len(clean_slugs) <= 20:
        raise ValueError("Selecciona entre 1 y 20 jugadores.")
    if any(not re.fullmatch(r"[a-z0-9-]{1,160}", slug) for slug in clean_slugs):
        raise ValueError("Hay un jugador no válido.")

    definitions = ["$rarity: Rarity!", "$season: Int"]
    fields = []
    variables = {"rarity": rarity, "season": season}
    for index, slug in enumerate(clean_slugs):
        variable = f"playerSlug{index}"
        definitions.append(f"${variable}: String!")
        variables[variable] = slug
        fields.append(f'''
          p{index}: tokenPrices(playerSlug: ${variable}, rarity: $rarity, season: $season, first: 1) {{
            amounts {{ eurCents wei }}
            date
            deal {{
              __typename
              ... on TokenOffer {{
                type
                senderSide {{ anyCards {{ assetId }} }}
                receiverSide {{ anyCards {{ assetId }} }}
              }}
            }}
          }}
        ''')

    query = "query GetLatestTokenPrices(" + ", ".join(definitions) + ") { tokens {" + "".join(fields) + "} }"
    data = graphql_request(query, variables, headers=headers)
    token_prices = data["tokens"]
    return {
        slug: (token_prices.get(f"p{index}") or [None])[0]
        for index, slug in enumerate(clean_slugs)
    }


# ---------------------------------------------------------------------------
# Tasas de cambio
# ---------------------------------------------------------------------------

def fetch_exchange_rates():
    """Obtiene tasas de cambio actuales desde APIs gratuitas.
    Devuelve (usd_to_eur, gbp_to_eur, eth_to_eur).
    """
    usd_to_eur = 0.92
    gbp_to_eur = 1.17
    eth_to_eur = 1800.0

    try:
        r = requests.get('https://open.er-api.com/v6/latest/EUR', timeout=5)
        r.raise_for_status()
        rates = r.json()['rates']
        usd_to_eur = 1 / rates['USD']
        gbp_to_eur = 1 / rates['GBP']
    except (requests.RequestException, KeyError, ValueError, TypeError) as e:
        print(f"  Aviso: No se pudieron obtener tasas fiat, usando valores por defecto ({e})")

    try:
        r = requests.get('https://api.coingecko.com/api/v3/simple/price?ids=ethereum&vs_currencies=eur', timeout=5)
        r.raise_for_status()
        eth_to_eur = r.json()['ethereum']['eur']
    except (requests.RequestException, KeyError, ValueError, TypeError) as e:
        print(f"  Aviso: No se pudo obtener precio ETH, usando valor por defecto ({e})")

    return usd_to_eur, gbp_to_eur, eth_to_eur


# ---------------------------------------------------------------------------
# Conversión y formateo de precios
# ---------------------------------------------------------------------------

def to_eur_cents(amounts, rates=None):
    """Convierte cualquier moneda a eurCents aproximados. Devuelve None si no hay datos.
    rates = (usd_to_eur, gbp_to_eur, eth_to_eur)
    """
    if amounts is None:
        return None
    if rates is None:
        rates = (0.92, 1.17, 1800.0)
    usd_to_eur, gbp_to_eur, eth_to_eur = rates

    eur = amounts.get('eurCents')
    if eur is not None:
        return eur
    usd = amounts.get('usdCents')
    if usd is not None:
        return int(usd * usd_to_eur)
    gbp = amounts.get('gbpCents')
    if gbp is not None:
        return int(gbp * gbp_to_eur)
    wei = amounts.get('wei')
    if wei and wei != '0':
        return int(int(wei) / 1e18 * eth_to_eur * 100)
    return None


def format_price(amounts):
    """Formatea el precio en su moneda original."""
    if amounts is None:
        return "N/A"
    eur_cents = amounts.get('eurCents')
    if eur_cents is not None:
        return f"{eur_cents / 100:.2f}€"
    usd_cents = amounts.get('usdCents')
    if usd_cents is not None:
        return f"${usd_cents / 100:.2f}"
    gbp_cents = amounts.get('gbpCents')
    if gbp_cents is not None:
        return f"£{gbp_cents / 100:.2f}"
    wei = amounts.get('wei')
    if wei and wei != '0':
        eth = int(wei) / 1e18
        return f"{eth:.6f} ETH"
    return "N/A"


def format_eur_equiv(amounts, rates=None):
    """Devuelve el precio convertido a EUR como string."""
    eur = to_eur_cents(amounts, rates)
    if eur is None:
        return "N/A"
    return f"{eur / 100:.2f}€"


def format_eur(eur_cents):
    """Formatea eurCents como string."""
    if eur_cents is None:
        return "N/A"
    return f"{eur_cents / 100:.2f}€"


# ---------------------------------------------------------------------------
# Funciones de alto nivel
# ---------------------------------------------------------------------------

def get_matching_offers(asset_id, headers=None, rates=None):
    """Obtiene las ofertas de venta filtradas por misma rareza que la carta dada.
    Devuelve una lista de dicts ordenada por precio (de menor a mayor).
    """
    card = get_card_info(asset_id, headers=headers)
    player_slug = card['anyPlayer']['slug']
    rarity = card['rarityTyped']

    offers = get_live_single_sale_offers(player_slug, headers=headers)

    matching = []
    for offer in offers:
        cards_in_offer = offer['senderSide']['anyCards']
        for c in cards_in_offer:
            if c['rarityTyped'] == rarity:
                amounts = offer['receiverSide']['amounts']
                sort_price = to_eur_cents(amounts, rates)
                if sort_price is None:
                    sort_price = float('inf')
                matching.append({
                    'name': c['name'],
                    'slug': c.get('slug'),
                    'serial': c['serialNumber'],
                    'season': c['seasonYear'],
                    'grade': c['grade'],
                    'in_season_eligible': c.get('inSeasonEligible', False),
                    'team': c['anyTeam']['name'] if c['anyTeam'] else 'N/A',
                    'amounts': amounts,
                    'sort_price': sort_price,
                    'asset_id': c['assetId'],
                })

    matching.sort(key=lambda x: x['sort_price'])
    return card, matching


def get_all_min_prices_for_player(asset_id, headers=None, rates=None):
    """Devuelve dict con 4 precios mínimos para el jugador de la carta:
    limited_classic, limited_inseason, rare_classic, rare_inseason.
    Cada valor es float (EUR) o None.
    """
    try:
        card = get_card_info(asset_id, headers=headers)
        player_slug = card['anyPlayer']['slug']
        offers = get_live_single_sale_offers(player_slug, headers=headers)
        if rates is None:
            rates = (0.92, 1.17, 1800.0)

        buckets = {
            'limited_classic': [], 'limited_inseason': [],
            'rare_classic': [], 'rare_inseason': [],
        }
        for offer in offers:
            for c in offer['senderSide']['anyCards']:
                rarity = c.get('rarityTyped', '').lower()
                if rarity not in ('limited', 'rare'):
                    continue
                in_season = c.get('inSeasonEligible', False)
                amounts = offer['receiverSide']['amounts']
                price = to_eur_cents(amounts, rates)
                if price is None or price == float('inf'):
                    continue
                key = f"{rarity}_{'inseason' if in_season else 'classic'}"
                buckets[key].append(price / 100)

        result = {}
        for key, prices in buckets.items():
            result[key] = round(min(prices), 2) if prices else None
        return result
    except Exception:
        return {'limited_classic': None, 'limited_inseason': None, 'rare_classic': None, 'rare_inseason': None}


def get_min_price_eur(asset_id, headers=None, rates=None):
    """Devuelve el precio mínimo en EUR (como float) de las ofertas de venta
    para cartas de la misma rareza y jugador. Devuelve None si no hay ofertas.
    """
    try:
        _card, matching = get_matching_offers(asset_id, headers=headers, rates=rates)
        if not matching:
            return None
        cheapest_eur_cents = matching[0]['sort_price']
        if cheapest_eur_cents == float('inf'):
            return None
        return cheapest_eur_cents / 100
    except (requests.RequestException, RuntimeError, KeyError, ValueError, TypeError) as e:
        print(f"  Error consultando precio para {asset_id[:20]}...: {e}")
        return None


def get_min_prices_eur(asset_id, headers=None, rates=None):
    """Devuelve (min_classic_eur, min_inseason_eur) separando ofertas classic e in-season.
    Cada valor es float o None si no hay ofertas de ese tipo.
    """
    try:
        _card, matching = get_matching_offers(asset_id, headers=headers, rates=rates)
        classic = [m for m in matching if not m.get('in_season_eligible', False)]
        inseason = [m for m in matching if m.get('in_season_eligible', False)]

        def _cheapest(offers):
            if not offers:
                return None
            price = offers[0]['sort_price']
            return None if price == float('inf') else price / 100

        return _cheapest(classic), _cheapest(inseason)
    except (requests.RequestException, RuntimeError, KeyError, ValueError, TypeError) as e:
        print(f"  Error consultando precios para {asset_id[:20]}...: {e}")
        return None, None
