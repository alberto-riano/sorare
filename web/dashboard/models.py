from datetime import date

from django.conf import settings
from django.db import models
import uuid


class FavoritePlayer(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="favorite_sorare_players")
    player_slug = models.SlugField(max_length=180)
    player_name = models.CharField(max_length=180)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("user", "player_slug"), name="unique_user_favorite_player"),
        ]
        ordering = ("player_name",)

    def __str__(self):
        return f"{self.user}: {self.player_name}"


class AuctionFilterPreset(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="sorare_auction_filters")
    name = models.CharField(max_length=60)
    query_string = models.CharField(max_length=1500)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("name",)
        constraints = [models.UniqueConstraint(fields=("user", "name"), name="unique_user_auction_filter_name")]


class AuctionRefreshJob(models.Model):
    class Mode(models.TextChoices):
        QUICK = "quick", "Actualizar pujas"
        FULL = "full", "Buscar nuevas subastas"

    class Status(models.TextChoices):
        QUEUED = "queued", "En cola"
        RUNNING = "running", "Actualizando"
        SUCCEEDED = "succeeded", "Completada"
        FAILED = "failed", "Fallida"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="sorare_auction_refresh_jobs",
    )
    mode = models.CharField(max_length=8, choices=Mode.choices)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.QUEUED, db_index=True)
    processed_count = models.PositiveIntegerField(default=0)
    total_count = models.PositiveIntegerField(default=0)
    auction_count = models.PositiveIntegerField(default=0)
    new_cards_count = models.PositiveIntegerField(default=0)
    progress_label = models.CharField(max_length=180, blank=True)
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("created_at",)


class OpportunitySnapshot(models.Model):
    """Último análisis cacheado del mercado fijo LaLiga Limited/Rare."""

    market_key = models.CharField(max_length=40, unique=True, default="laliga-2026")
    rows = models.JSONField(default=list)
    metadata = models.JSONField(default=dict)
    refreshed_at = models.DateTimeField(null=True, blank=True)
    source_version = models.PositiveSmallIntegerField(default=1)


class OpportunityRefreshJob(models.Model):
    class Status(models.TextChoices):
        QUEUED = "queued", "En cola"
        RUNNING = "running", "Analizando"
        SUCCEEDED = "succeeded", "Completada"
        FAILED = "failed", "Fallida"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="sorare_opportunity_refresh_jobs",
    )
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.QUEUED, db_index=True)
    processed_count = models.PositiveIntegerField(default=0)
    total_count = models.PositiveIntegerField(default=0)
    player_count = models.PositiveIntegerField(default=0)
    opportunity_count = models.PositiveIntegerField(default=0)
    target_team_slugs = models.JSONField(default=list)
    team_catalog = models.JSONField(default=list)
    progress_label = models.CharField(max_length=180, blank=True)
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("created_at",)


class InstantPurchaseSnapshot(models.Model):
    """Último análisis de compras instantáneas Rare In-Season de LaLiga."""

    market_key = models.CharField(max_length=40, unique=True, default="laliga-rare-2026")
    rows = models.JSONField(default=list)
    metadata = models.JSONField(default=dict)
    refreshed_at = models.DateTimeField(null=True, blank=True)
    source_version = models.PositiveSmallIntegerField(default=2)


class InstantPurchaseRefreshJob(models.Model):
    class Status(models.TextChoices):
        QUEUED = "queued", "En cola"
        RUNNING = "running", "Analizando"
        SUCCEEDED = "succeeded", "Completada"
        FAILED = "failed", "Fallida"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="sorare_instant_purchase_refresh_jobs",
    )
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.QUEUED, db_index=True)
    processed_count = models.PositiveIntegerField(default=0)
    total_count = models.PositiveIntegerField(default=0)
    listing_count = models.PositiveIntegerField(default=0)
    favorable_count = models.PositiveIntegerField(default=0)
    target_team_slugs = models.JSONField(default=list)
    team_catalog = models.JSONField(default=list)
    progress_label = models.CharField(max_length=180, blank=True)
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("created_at",)


class BidBatchJob(models.Model):
    class Status(models.TextChoices):
        QUEUED = "queued", "En cola"
        RUNNING = "running", "Procesando"
        SUCCEEDED = "succeeded", "Completada"
        PARTIAL = "partial", "Parcial"
        FAILED = "failed", "Fallida"

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="sorare_bid_jobs")
    request_key = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.QUEUED, db_index=True)
    total_count = models.PositiveSmallIntegerField(default=0)
    success_count = models.PositiveSmallIntegerField(default=0)
    failure_count = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("created_at",)


class BidBatchItem(models.Model):
    class Status(models.TextChoices):
        QUEUED = "queued", "En cola"
        RUNNING = "running", "Procesando"
        SUCCEEDED = "succeeded", "Completada"
        FAILED = "failed", "Fallida"

    job = models.ForeignKey(BidBatchJob, on_delete=models.CASCADE, related_name="items")
    position = models.PositiveSmallIntegerField()
    auction_id = models.CharField(max_length=200)
    player_name = models.CharField(max_length=180)
    euros = models.DecimalField(max_digits=8, decimal_places=2)
    use_credit = models.BooleanField(default=True)
    currency = models.CharField(max_length=3, choices=(("EUR", "EUR"), ("ETH", "ETH")), default="EUR")
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.QUEUED)
    error = models.TextField(blank=True)
    market_status = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ("position",)
        constraints = [models.UniqueConstraint(fields=("job", "position"), name="unique_bid_job_position")]


class SalesInventory(models.Model):
    """Última fotografía completa de las cartas de una rareza."""

    rarity = models.CharField(max_length=16, unique=True)
    cards = models.JSONField(default=list)
    refreshed_at = models.DateTimeField(null=True, blank=True)
    listings_refreshed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name_plural = "sales inventories"


class LineupInventory(models.Model):
    """Fotografía ligera de las cartas In-Season usada por el ayudante."""
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="sorare_lineup_inventory")
    cards = models.JSONField(default=list)
    odds = models.JSONField(default=dict)
    matches = models.JSONField(default=list)
    refreshed_at = models.DateTimeField(null=True, blank=True)
    odds_refreshed_at = models.DateTimeField(null=True, blank=True)


class LineupRefreshJob(models.Model):
    """Refresco asíncrono del inventario que usa el ayudante de alineaciones."""

    class Status(models.TextChoices):
        QUEUED = "queued", "En cola"
        RUNNING = "running", "Actualizando"
        SUCCEEDED = "succeeded", "Completada"
        FAILED = "failed", "Fallida"

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="sorare_lineup_refresh_jobs")
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.QUEUED, db_index=True)
    processed_count = models.PositiveIntegerField(default=0)
    total_count = models.PositiveIntegerField(default=0)
    card_count = models.PositiveIntegerField(default=0)
    progress_label = models.CharField(max_length=180, blank=True)
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("created_at",)


class MovementSnapshot(models.Model):
    """Copia local del historial económico normalizado de una cuenta."""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="sorare_movement_snapshot",
    )
    movements = models.JSONField(default=list)
    history_start_date = models.DateField(default=date(2026, 8, 12))
    refreshed_at = models.DateTimeField(null=True, blank=True)
    source_version = models.PositiveSmallIntegerField(default=17)


class MovementSyncJob(models.Model):
    class Status(models.TextChoices):
        QUEUED = "queued", "En cola"
        RUNNING = "running", "Actualizando"
        SUCCEEDED = "succeeded", "Completada"
        FAILED = "failed", "Fallida"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="sorare_movement_sync_jobs",
    )
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.QUEUED, db_index=True)
    movement_count = models.PositiveIntegerField(default=0)
    processed_count = models.PositiveIntegerField(default=0)
    requested_start_date = models.DateField(default=date(2026, 8, 12))
    progress_label = models.CharField(max_length=180, blank=True)
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("created_at",)


class PublicRewardSnapshot(models.Model):
    """Copia local de los movimientos y recompensas públicas de otro manager."""

    manager_slug = models.SlugField(max_length=180, unique=True)
    manager_nickname = models.CharField(max_length=180)
    movements = models.JSONField(default=list)
    history_start_date = models.DateField(default=date(2026, 8, 12))
    refreshed_at = models.DateTimeField(null=True, blank=True)
    source_version = models.PositiveSmallIntegerField(default=1)


class PublicRewardSyncJob(models.Model):
    class Status(models.TextChoices):
        QUEUED = "queued", "En cola"
        RUNNING = "running", "Actualizando"
        SUCCEEDED = "succeeded", "Completada"
        FAILED = "failed", "Fallida"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="sorare_public_reward_sync_jobs",
    )
    manager_slug = models.SlugField(max_length=180, db_index=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.QUEUED, db_index=True)
    movement_count = models.PositiveIntegerField(default=0)
    processed_count = models.PositiveIntegerField(default=0)
    requested_start_date = models.DateField(default=date(2026, 8, 12))
    progress_label = models.CharField(max_length=180, blank=True)
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("created_at",)


class SalesRefreshJob(models.Model):
    class Mode(models.TextChoices):
        FULL = "full", "Inventario completo"
        LISTINGS = "listings", "Sólo publicaciones"

    class Status(models.TextChoices):
        QUEUED = "queued", "En cola"
        RUNNING = "running", "Actualizando"
        SUCCEEDED = "succeeded", "Completada"
        FAILED = "failed", "Fallida"

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="sorare_sales_refresh_jobs")
    rarity = models.CharField(max_length=16)
    mode = models.CharField(max_length=12, choices=Mode.choices, default=Mode.FULL, db_index=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.QUEUED, db_index=True)
    card_count = models.PositiveIntegerField(default=0)
    processed_count = models.PositiveIntegerField(default=0)
    total_count = models.PositiveIntegerField(default=0)
    progress_label = models.CharField(max_length=180, blank=True)
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("created_at",)


class SaleProposalJob(models.Model):
    """Cálculo asíncrono de propuestas de venta para las cartas In-Season."""

    class Status(models.TextChoices):
        QUEUED = "queued", "En cola"
        RUNNING = "running", "Calculando"
        SUCCEEDED = "succeeded", "Completado"
        FAILED = "failed", "Fallido"

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="sorare_sale_proposal_jobs")
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.QUEUED, db_index=True)
    processed_count = models.PositiveIntegerField(default=0)
    total_count = models.PositiveIntegerField(default=0)
    progress_label = models.CharField(max_length=180, blank=True)
    cards = models.JSONField(default=list, blank=True)
    failed_players = models.JSONField(default=list, blank=True)
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("created_at",)


class CardValuationJob(models.Model):
    """Valoración bajo demanda de las cartas del historial de movimientos."""

    class Status(models.TextChoices):
        QUEUED = "queued", "En cola"
        RUNNING = "running", "Calculando"
        SUCCEEDED = "succeeded", "Completado"
        FAILED = "failed", "Fallido"

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="sorare_card_valuation_jobs")
    # Vacío = tus propias cartas; si no, el manager público cuya vista se valora.
    manager_slug = models.CharField(max_length=180, blank=True, default="", db_index=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.QUEUED, db_index=True)
    processed_count = models.PositiveIntegerField(default=0)
    total_count = models.PositiveIntegerField(default=0)
    card_count = models.PositiveIntegerField(default=0)
    progress_label = models.CharField(max_length=180, blank=True)
    values = models.JSONField(default=dict, blank=True)
    failed_players = models.JSONField(default=list, blank=True)
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("created_at",)


class SaleBatchJob(models.Model):
    class Status(models.TextChoices):
        QUEUED = "queued", "En cola"
        RUNNING = "running", "Procesando"
        SUCCEEDED = "succeeded", "Completada"
        PARTIAL = "partial", "Parcial"
        FAILED = "failed", "Fallida"

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="sorare_sale_jobs")
    request_key = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.QUEUED, db_index=True)
    total_count = models.PositiveSmallIntegerField(default=0)
    success_count = models.PositiveSmallIntegerField(default=0)
    failure_count = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("created_at",)


class SaleBatchItem(models.Model):
    class Status(models.TextChoices):
        QUEUED = "queued", "En cola"
        RUNNING = "running", "Procesando"
        SUCCEEDED = "succeeded", "Completada"
        FAILED = "failed", "Fallida"

    job = models.ForeignKey(SaleBatchJob, on_delete=models.CASCADE, related_name="items")
    position = models.PositiveSmallIntegerField()
    asset_id = models.CharField(max_length=200)
    player_name = models.CharField(max_length=180)
    rarity = models.CharField(max_length=16)
    euros = models.DecimalField(max_digits=8, decimal_places=2)
    minimum_offer_eur = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    duration_days = models.PositiveSmallIntegerField(default=7)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.QUEUED)
    error = models.TextField(blank=True)

    class Meta:
        ordering = ("position",)
        constraints = [models.UniqueConstraint(fields=("job", "position"), name="unique_sale_job_position")]


class DelistBatchJob(models.Model):
    class Status(models.TextChoices):
        QUEUED = "queued", "En cola"
        RUNNING = "running", "Procesando"
        SUCCEEDED = "succeeded", "Completada"
        PARTIAL = "partial", "Parcial"
        FAILED = "failed", "Fallida"

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="sorare_delist_jobs")
    request_key = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.QUEUED, db_index=True)
    total_count = models.PositiveSmallIntegerField(default=0)
    success_count = models.PositiveSmallIntegerField(default=0)
    failure_count = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("created_at",)


class DelistBatchItem(models.Model):
    class Status(models.TextChoices):
        QUEUED = "queued", "En cola"
        RUNNING = "running", "Procesando"
        SUCCEEDED = "succeeded", "Completada"
        FAILED = "failed", "Fallida"

    job = models.ForeignKey(DelistBatchJob, on_delete=models.CASCADE, related_name="items")
    position = models.PositiveSmallIntegerField()
    asset_id = models.CharField(max_length=200)
    offer_id = models.CharField(max_length=200)
    player_name = models.CharField(max_length=180)
    rarity = models.CharField(max_length=16)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.QUEUED)
    error = models.TextField(blank=True)

    class Meta:
        ordering = ("position",)
        constraints = [models.UniqueConstraint(fields=("job", "position"), name="unique_delist_job_position")]


class MovementShareLink(models.Model):
    """Enlace secreto de solo lectura a Movimientos."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="movement_share_links")
    token = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
