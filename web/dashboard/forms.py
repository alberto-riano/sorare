from __future__ import annotations

import json

from django import forms

NOTIFY_MODE_CHOICES = [
    ("all", "All"),
    ("edge", "Edge"),
    ("drop", "Drop"),
]

RARITY_CHOICES = [
    ("limited", "Limited (amarillas)"),
    ("rare", "Rare (rojas)"),
    ("super_rare", "Super Rare (azules)"),
    ("unique", "Unique"),
]


class TelegramSettingsForm(forms.Form):
    auction_alert_enabled = forms.BooleanField(required=False)
    auction_alert_minutes = forms.IntegerField(min_value=1, max_value=180, initial=3)
    auction_alert_min_saving_percent = forms.DecimalField(
        min_value=0, max_value=95, decimal_places=1, max_digits=4, initial=20,
    )
    auction_alert_rarities = forms.MultipleChoiceField(
        choices=(("rare", "Rare · rojas"), ("super_rare", "Super Rare · azules")),
        widget=forms.CheckboxSelectMultiple,
        initial=("rare", "super_rare"),
    )
    market_alert_enabled = forms.BooleanField(required=False)
    market_alert_min_saving_percent = forms.DecimalField(
        min_value=0, max_value=95, decimal_places=1, max_digits=4, initial=25,
    )
    market_alert_min_limited_value_eur = forms.DecimalField(
        min_value=0, max_value=10000, decimal_places=2, max_digits=8, initial=1,
    )
    market_alert_min_comparables = forms.IntegerField(min_value=0, max_value=10, initial=0)
    limited_max_multiple = forms.DecimalField(
        min_value=1, max_value=20, decimal_places=1, max_digits=3, initial=4.5, required=False,
    )
    limited_strong_multiple = forms.DecimalField(
        min_value=1, max_value=20, decimal_places=1, max_digits=3, initial=2.5, required=False,
    )
    big_club_saving_bonus = forms.DecimalField(
        min_value=0, max_value=30, decimal_places=1, max_digits=3, initial=10, required=False,
    )
    bargain_alert_enabled = forms.BooleanField(required=False)
    bargain_alert_min_saving_percent = forms.DecimalField(
        min_value=0, max_value=95, decimal_places=1, max_digits=4, initial=40,
    )
    bargain_alert_auction_minutes = forms.IntegerField(min_value=1, max_value=180, initial=10)
    valuation_sales_weight = forms.IntegerField(min_value=0, max_value=10, initial=3)
    valuation_parity_weight = forms.IntegerField(min_value=0, max_value=10, initial=2)
    valuation_floor_weight = forms.IntegerField(min_value=0, max_value=10, initial=1)
    notify_mode = forms.ChoiceField(choices=NOTIFY_MODE_CHOICES)
    notify_drop_eur = forms.DecimalField(min_value=0, decimal_places=2, max_digits=8)
    send_all_offers_below_threshold = forms.BooleanField(required=False)
    send_run_start_message = forms.BooleanField(required=False)
    send_single_message = forms.BooleanField(required=False)
    include_player_preview = forms.BooleanField(required=False)
    rarity = forms.ChoiceField(choices=RARITY_CHOICES)
    season_year = forms.IntegerField(required=False, min_value=2020, max_value=2100)
    in_season_year = forms.IntegerField(required=False, min_value=2020, max_value=2100)
    classic_players = forms.CharField(widget=forms.Textarea(attrs={"rows": 10}))
    in_season_players = forms.CharField(widget=forms.Textarea(attrs={"rows": 8}), required=False)

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("bargain_alert_enabled"):
            strong = cleaned.get("bargain_alert_min_saving_percent")
            base = max(
                cleaned.get("auction_alert_min_saving_percent") or 0,
                cleaned.get("market_alert_min_saving_percent") or 0,
            )
            if strong is not None and strong < base:
                self.add_error(
                    "bargain_alert_min_saving_percent",
                    "Debe ser igual o superior al umbral de los avisos normales.",
                )
        strong_multiple = cleaned.get("limited_strong_multiple")
        max_multiple = cleaned.get("limited_max_multiple")
        if strong_multiple and max_multiple and strong_multiple >= max_multiple:
            self.add_error("limited_strong_multiple", "Debe ser menor que el múltiplo máximo.")
        if sum((
            cleaned.get("valuation_sales_weight") or 0,
            cleaned.get("valuation_parity_weight") or 0,
            cleaned.get("valuation_floor_weight") or 0,
        )) == 0:
            self.add_error("valuation_sales_weight", "Activa al menos una referencia para calcular el valor.")
        return cleaned


class BidScheduleForm(forms.Form):
    identifier = forms.CharField(max_length=500)
    euros = forms.DecimalField(min_value=0.01, decimal_places=2, max_digits=8)
    hora = forms.CharField(max_length=8, required=False, help_text="HH:MM o HH:MM:SS")
    now = forms.BooleanField(required=False)
    sniper = forms.BooleanField(required=False)
    background = forms.BooleanField(required=False)
    use_credit = forms.BooleanField(required=False, initial=True)
    currency = forms.ChoiceField(
        choices=(("EUR", "EUR"), ("ETH", "Ethereum")), initial="EUR", required=False,
    )

    def clean(self):
        cleaned_data = super().clean()
        now = bool(cleaned_data.get("now"))
        sniper = bool(cleaned_data.get("sniper"))
        hora = str(cleaned_data.get("hora") or "").strip()

        if not now and not sniper and not hora:
            raise forms.ValidationError("Debes indicar hora o activar now/sniper.")
        cleaned_data["currency"] = cleaned_data.get("currency") or "EUR"
        return cleaned_data


class InlineBidForm(forms.Form):
    auction_id = forms.CharField(max_length=200, widget=forms.HiddenInput)
    euros = forms.DecimalField(min_value=0.01, decimal_places=2, max_digits=8)
    use_credit = forms.BooleanField(required=False, initial=True)
    currency = forms.ChoiceField(choices=(("EUR", "EUR"), ("ETH", "ETH")), initial="EUR")
    confirm = forms.BooleanField(required=True, error_messages={"required": "Confirma la puja antes de enviarla."})

    def clean_auction_id(self):
        auction_id = self.cleaned_data["auction_id"].strip()
        if not auction_id.startswith("EnglishAuction:"):
            raise forms.ValidationError("Identificador de subasta no válido.")
        return auction_id


class BatchBidForm(forms.Form):
    bids = forms.CharField(widget=forms.HiddenInput)
    confirm = forms.BooleanField(required=True)

    def clean_bids(self):
        try:
            raw_bids = json.loads(self.cleaned_data["bids"])
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise forms.ValidationError("El resumen de pujas no es válido.") from exc
        if not isinstance(raw_bids, list) or not 1 <= len(raw_bids) <= 20:
            raise forms.ValidationError("Selecciona entre 1 y 20 pujas.")

        bids = []
        for raw_bid in raw_bids:
            if not isinstance(raw_bid, dict):
                raise forms.ValidationError("Hay una puja no válida.")
            form = InlineBidForm({
                "auction_id": raw_bid.get("auction_id", ""),
                "euros": raw_bid.get("euros", ""),
                "use_credit": raw_bid.get("use_credit", False),
                "currency": raw_bid.get("currency", "EUR"),
                "confirm": True,
            })
            if not form.is_valid():
                raise forms.ValidationError("Revisa los identificadores y los importes de las pujas.")
            bids.append(form.cleaned_data)
        return bids


class BatchSaleForm(forms.Form):
    sales = forms.CharField(widget=forms.HiddenInput)
    confirm = forms.BooleanField(required=True)

    def clean_sales(self):
        try:
            raw_sales = json.loads(self.cleaned_data["sales"])
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise forms.ValidationError("El resumen de ventas no es válido.") from exc
        if not isinstance(raw_sales, list) or not 1 <= len(raw_sales) <= 50:
            raise forms.ValidationError("Selecciona entre 1 y 50 cartas.")

        sales = []
        for raw_sale in raw_sales:
            if not isinstance(raw_sale, dict):
                raise forms.ValidationError("Hay una venta no válida.")
            asset_id = str(raw_sale.get("asset_id") or "").strip()
            try:
                euros = forms.DecimalField(min_value=0.01, max_digits=8, decimal_places=2).clean(
                    str(raw_sale.get("euros") or "").replace(",", ".")
                )
                duration_days = forms.IntegerField(min_value=1, max_value=30).clean(raw_sale.get("duration_days", 7))
                raw_minimum = str(raw_sale.get("minimum_offer_eur") or "").strip().replace(",", ".")
                minimum_offer_eur = (
                    forms.DecimalField(min_value=0.01, max_digits=8, decimal_places=2).clean(raw_minimum)
                    if raw_minimum else None
                )
            except forms.ValidationError as exc:
                raise forms.ValidationError("Revisa el precio, la oferta mínima y los días de las ventas.") from exc
            if not asset_id or len(asset_id) > 200:
                raise forms.ValidationError("Hay una carta sin identificador válido.")
            if minimum_offer_eur is not None and minimum_offer_eur > euros:
                raise forms.ValidationError("La oferta mínima no puede superar el precio de venta.")
            sales.append({
                "asset_id": asset_id,
                "euros": euros,
                "minimum_offer_eur": minimum_offer_eur,
                "duration_days": duration_days,
            })
        return sales


class BatchDelistForm(forms.Form):
    listings = forms.CharField(widget=forms.HiddenInput)
    confirm = forms.BooleanField(required=True)

    def clean_listings(self):
        try:
            raw_listings = json.loads(self.cleaned_data["listings"])
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise forms.ValidationError("El resumen de retiradas no es válido.") from exc
        if not isinstance(raw_listings, list) or not 1 <= len(raw_listings) <= 500:
            raise forms.ValidationError("Selecciona entre 1 y 500 cartas.")

        listings = []
        seen_assets = set()
        for raw_listing in raw_listings:
            if not isinstance(raw_listing, dict):
                raise forms.ValidationError("Hay una publicación no válida.")
            asset_id = str(raw_listing.get("asset_id") or "").strip()
            offer_id = str(raw_listing.get("offer_id") or "").strip()
            if not asset_id or len(asset_id) > 200 or len(offer_id) > 200:
                raise forms.ValidationError("Hay una publicación sin identificador válido.")
            if asset_id in seen_assets:
                raise forms.ValidationError("La misma carta aparece más de una vez.")
            seen_assets.add(asset_id)
            listings.append({"asset_id": asset_id, "offer_id": offer_id})
        return listings
