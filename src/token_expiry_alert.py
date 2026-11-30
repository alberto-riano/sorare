#!/usr/bin/env python3
"""Avisa por Telegram cuando el token de Sorare va a caducar o ya no sirve.

Se ejecuta cada hora desde un timer de systemd. Tiene en cuenta dos cosas:

* La fecha de caducidad que lleva el propio JWT (claim ``exp``).
* Si Sorare lo rechaza aunque esa fecha no haya llegado (por ejemplo, si se
  ha revocado al iniciar sesión en otro sitio). Para eso hace una consulta
  mínima a la API; si la red falla no se avisa, porque no sabemos nada.

Para no repetir avisos guarda el último estado notificado en
``output/token_alert_state.json``: avisa una vez cuando faltan menos de
``WARN_HOURS`` horas, otra cuando caduca (y lo recuerda cada
``EXPIRED_REMINDER_HOURS`` horas) y una última cuando vuelve a estar bien.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import renovar_token  # noqa: E402
from sorare_utils import redact_secrets  # noqa: E402

STATE_PATH = ROOT / "output" / "token_alert_state.json"
SORARE_API_URL = "https://api.sorare.com/graphql"
WARN_HOURS = 24
EXPIRED_REMINDER_HOURS = 12
PANEL_HINT = "Entra al panel → menú de usuario → «Token de Sorare» y renuévalo con el código MFA."

AUTH_ERROR_HINTS = ("signature has expired", "unauthorized", "unauthenticated", "not authenticated", "invalid token", "jwt")


def load_state(path: Path = STATE_PATH) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}


def _save_state(state: dict, path: Path = STATE_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def _parse_date(value):
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def check_token_with_api(config: dict) -> bool | None:
    """True si Sorare acepta el token, False si lo rechaza, None si no se sabe."""
    token = config.get("JWT_TOKEN")
    if not token:
        return False
    headers = {
        "content-type": "application/json",
        "Authorization": f"Bearer {token}",
        "JWT-AUD": config.get("JWT_AUD", "myapp"),
    }
    api_key = config.get("APIKEY") or config.get("API_KEY")
    if api_key:
        headers["APIKEY"] = api_key
    try:
        response = requests.post(
            SORARE_API_URL, json={"query": "query TokenCheck { currentUser { slug } }"},
            headers=headers, timeout=20,
        )
    except requests.RequestException:
        return None
    if response.status_code in (401, 403):
        return False
    if response.status_code >= 400:
        return None
    try:
        body = response.json()
    except ValueError:
        return None
    if body.get("errors"):
        text = json.dumps(body["errors"]).lower()
        return False if any(hint in text for hint in AUTH_ERROR_HINTS) else None
    return bool(((body.get("data") or {}).get("currentUser") or {}).get("slug"))


def classify(status: dict, api_ok: bool | None, warn_hours: float = WARN_HOURS) -> str:
    """Devuelve ``ok``, ``soon`` o ``expired``."""
    if status.get("expired") or api_ok is False:
        return "expired"
    seconds_left = status.get("seconds_left")
    if seconds_left is not None and seconds_left <= warn_hours * 3600:
        return "soon"
    return "ok"


def build_message(stage: str, status: dict, api_ok: bool | None) -> str:
    if stage == "expired":
        if not status.get("expired") and api_ok is False:
            reason = "Sorare lo rechaza aunque su fecha de caducidad no ha llegado (puede que se haya revocado)."
        else:
            reason = "Ha caducado."
        return (
            "⚠️ <b>Token de Sorare sin validez</b>\n"
            f"{reason} Hasta que lo renueves no funcionan pujas, ventas, relistados ni alertas.\n\n"
            f"{PANEL_HINT}"
        )
    if stage == "soon":
        hours = max((status.get("seconds_left") or 0) / 3600, 0)
        expires = ""
        if status.get("expires_at"):
            expires = datetime.fromtimestamp(status["expires_at"], tz=timezone.utc).astimezone().strftime(" (%d/%m %H:%M)")
        return (
            "⏳ <b>El token de Sorare caduca pronto</b>\n"
            f"Quedan unas {hours:.0f} h{expires}.\n\n{PANEL_HINT}"
        )
    return "✅ <b>Token de Sorare renovado</b>\nVuelve a funcionar todo con normalidad."


def should_notify(stage: str, state: dict, status: dict, now: datetime) -> bool:
    previous = state.get("notified_stage")
    same_token = state.get("notified_expires_at") == status.get("expires_at")
    if stage == "ok":
        # Solo avisamos de la recuperación si antes avisamos de un problema.
        return previous in {"soon", "expired"}
    if stage == "soon":
        return not (previous in {"soon", "expired"} and same_token)
    # expired
    if previous != "expired" or not same_token:
        return True
    notified_at = _parse_date(state.get("notified_at"))
    return not notified_at or now - notified_at >= timedelta(hours=EXPIRED_REMINDER_HOURS)


def send_telegram(config: dict, text: str) -> None:
    bot_token = config.get("TELEGRAM_BOT_TOKEN")
    chat_id = config.get("TELEGRAM_CHAT_ID")
    if not bot_token or not chat_id:
        raise RuntimeError("Faltan TELEGRAM_BOT_TOKEN o TELEGRAM_CHAT_ID en config.txt")
    response = requests.post(
        f"https://api.telegram.org/bot{bot_token}/sendMessage",
        json={"chat_id": chat_id, "text": text, "parse_mode": "HTML"}, timeout=20,
    )
    response.raise_for_status()
    if not response.json().get("ok"):
        raise RuntimeError("Telegram rechazó el mensaje")


def run(*, dry_run: bool = False, now: datetime | None = None, config: dict | None = None,
        state_path: Path = STATE_PATH) -> int:
    now = now or datetime.now(timezone.utc)
    config = config if config is not None else renovar_token.read_config()
    status = renovar_token.get_token_status(config.get("JWT_TOKEN", ""))
    api_ok = None if status.get("expired") else check_token_with_api(config)
    stage = classify(status, api_ok)
    state = load_state(state_path)
    notify = should_notify(stage, state, status, now)
    message = build_message(stage, status, api_ok) if notify else ""

    if notify:
        if dry_run:
            print(message)
        else:
            send_telegram(config, message)
        if stage == "ok":
            state.pop("notified_stage", None)
            state.pop("notified_at", None)
            state.pop("notified_expires_at", None)
        else:
            state.update({
                "notified_stage": stage, "notified_at": now.isoformat(),
                "notified_expires_at": status.get("expires_at"),
            })

    state.update({
        "checked_at": now.isoformat(), "stage": stage, "api_ok": api_ok,
        "expires_at": status.get("expires_at"),
    })
    if not dry_run:
        _save_state(state, state_path)
    print(f"Token: {stage} (API: {'ok' if api_ok else 'rechazado' if api_ok is False else 'sin comprobar'}); "
          f"{'aviso ' + ('simulado' if dry_run else 'enviado') if notify else 'sin aviso'}.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="Muestra el aviso sin enviarlo ni guardar estado")
    args = parser.parse_args()
    try:
        return run(dry_run=args.dry_run)
    except Exception as exc:  # noqa: BLE001 - que el timer deje rastro sin romper
        print(f"Error comprobando el token: {redact_secrets(exc)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
