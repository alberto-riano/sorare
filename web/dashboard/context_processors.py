"""Datos que necesitan todas las páginas del panel."""

from __future__ import annotations

from datetime import datetime, timezone

from django.core.cache import cache

import renovar_token
import token_expiry_alert

WARN_SECONDS = token_expiry_alert.WARN_HOURS * 3600


def token_alert(request):
    """Aviso global cuando el token de Sorare caduca pronto o ya no sirve.

    Lee la fecha del propio JWT (sin llamar a Sorare) y el último resultado del
    timer horario, que sí comprueba si Sorare lo rechaza antes de tiempo.
    """
    if not getattr(request, "user", None) or not request.user.is_authenticated:
        return {}
    alert = cache.get("token_alert_banner")
    if alert is None:
        alert = _build_alert() or {}
        cache.set("token_alert_banner", alert, 60)
    return {"token_alert": alert} if alert else {}


def _build_alert():
    try:
        status = renovar_token.get_token_status()
    except OSError:
        return None
    state = token_expiry_alert.load_state()
    rejected = (
        state.get("api_ok") is False
        and state.get("expires_at") == status.get("expires_at")
        and not status.get("expired")
    )
    if status.get("expired"):
        return {"level": "error", "text": "El token de Sorare ha caducado: pujas, ventas y alertas no funcionan hasta que lo renueves."}
    if rejected:
        return {"level": "error", "text": "Sorare rechaza el token aunque no ha llegado su fecha de caducidad. Renuévalo para que todo vuelva a funcionar."}
    seconds_left = status.get("seconds_left")
    if seconds_left is not None and seconds_left <= WARN_SECONDS:
        expires = datetime.fromtimestamp(status["expires_at"], tz=timezone.utc).astimezone()
        hours = max(seconds_left / 3600, 0)
        return {
            "level": "warning",
            "text": f"El token de Sorare caduca en unas {hours:.0f} h ({expires:%d/%m %H:%M}).",
        }
    return None
