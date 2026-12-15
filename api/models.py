import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone
from .storage import PrivateCreatorIdentityStorage, PrivatePodcastStorage


class UserProfile(models.Model):
    class AccountType(models.TextChoices):
        LISTENER = "listener", "Listener"
        CREATOR = "creator", "Creator"
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="profile")
    date_of_birth = models.DateField(null=True, blank=True)
    bio = models.CharField(max_length=500, blank=True)
    country = models.CharField(max_length=80, blank=True)
    account_type = models.CharField(max_length=16, choices=AccountType.choices, default=AccountType.LISTENER)
    private_session = models.BooleanField(default=False)
    share_activity = models.BooleanField(default=False)
    email_news = models.BooleanField(default=True)
    email_recommendations = models.BooleanField(default=True)
    release_notifications = models.BooleanField(default=True)
    autoplay = models.BooleanField(default=True)
    allow_explicit = models.BooleanField(default=True)
    fade_duration = models.PositiveSmallIntegerField(default=0)

    def __str__(self):
        return f"Profile for {self.user.get_username()}"


class AccountSubscription(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="subscription")
    plan_name = models.CharField(max_length=80, default="Free")
    expires_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.user} · {self.plan_name}"


class RedeemCode(models.Model):
    code = models.CharField(max_length=32, unique=True)
    plan_name = models.CharField(max_length=80, default="Scooobi Premium")
    duration_days = models.PositiveIntegerField(default=30)
    enabled = models.BooleanField(default=True)
    max_redemptions = models.PositiveIntegerField(default=1)
    starts_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    def save(self, *args, **kwargs):
        self.code = self.code.strip().upper()
        super().save(*args, **kwargs)

    def __str__(self):
        return self.code


class RedeemCodeUse(models.Model):
    code = models.ForeignKey(RedeemCode, on_delete=models.PROTECT, related_name="uses")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="redeemed_codes")
    redeemed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("code", "user"), name="unique_redeem_code_user")]


class SubscriptionPlan(models.Model):
    code = models.SlugField(max_length=48, unique=True)
    name = models.CharField(max_length=100)
    amount = models.PositiveIntegerField()
    currency = models.CharField(max_length=3, default="UGX")
    period_days = models.PositiveSmallIntegerField(default=30)
    features = models.JSONField(default=list, blank=True)
    entitlements = models.JSONField(default=dict, blank=True)
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("amount", "name")

    def __str__(self):
        return self.name


class PromotionCode(models.Model):
    code = models.CharField(max_length=32, unique=True)
    discount_percent = models.PositiveSmallIntegerField()
    max_redemptions = models.PositiveIntegerField(default=100)
    active = models.BooleanField(default=True)
    starts_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="created_promotion_codes",
    )
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.code


class SubscriptionPayment(models.Model):
    class Provider(models.TextChoices):
        IOTEC = "iotec", "ioTec Pay"
        FLUTTERWAVE = "flutterwave", "Flutterwave"

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        SUCCESS = "success", "Success"
        FAILED = "failed", "Failed"
        CANCELLED = "cancelled", "Cancelled"

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="subscription_payments")
    plan = models.ForeignKey(SubscriptionPlan, on_delete=models.PROTECT, related_name="payments")
    promotion_code = models.ForeignKey(
        PromotionCode,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="payments",
    )
    discount_amount = models.PositiveIntegerField(default=0)
    reference = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    provider = models.CharField(max_length=20, choices=Provider.choices)
    country = models.CharField(max_length=2)
    currency = models.CharField(max_length=3)
    amount = models.PositiveIntegerField()
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING)
    payer_phone = models.CharField(max_length=32, blank=True)
    provider_transaction_id = models.CharField(max_length=100, blank=True, db_index=True)
    provider_request_id = models.CharField(max_length=100, blank=True)
    checkout_url = models.URLField(blank=True)
    provider_message = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at",)

    def __str__(self):
        return f"{self.reference} · {self.plan.name} · {self.status}"


class ListenerPlaylist(models.Model):
    class Kind(models.TextChoices):
        PLAYLIST = "Playlist", "Playlist"
        MIXED = "Mixed Playlist", "Mixed Playlist"
        BLEND = "Blend", "Blend"
        FOLDER = "Folder", "Folder"

    class Visibility(models.TextChoices):
        PRIVATE = "private", "Private"
        PENDING = "pending", "Pending review"
        PUBLIC = "public", "Public"
        REJECTED = "rejected", "Rejected"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="listener_playlists")
    client_id = models.CharField(max_length=80, blank=True)
    name = models.CharField(max_length=100)
    description = models.CharField(max_length=500, blank=True)
    kind = models.CharField(max_length=24, choices=Kind.choices, default=Kind.PLAYLIST)
    visibility = models.CharField(max_length=12, choices=Visibility.choices, default=Visibility.PRIVATE)
    review_note = models.CharField(max_length=500, blank=True)
    color = models.CharField(max_length=16, default="#7c3aed")
    cover = models.FileField(upload_to="playlists/covers/", blank=True)
    folder = models.ForeignKey("self", null=True, blank=True, on_delete=models.SET_NULL, related_name="contained_playlists")
    crossfade_seconds = models.PositiveSmallIntegerField(default=0)
    is_deleted = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("-updated_at",)
        constraints = [models.UniqueConstraint(fields=("owner", "client_id"), condition=~models.Q(client_id=""), name="unique_owner_playlist_client_id")]
        indexes = [models.Index(fields=("visibility", "kind", "updated_at"), name="api_listene_visibil_8b46aa_idx")]

    def __str__(self):
        return f"{self.name} · {self.owner}"


class ListenerPlaylistEntry(models.Model):
    playlist = models.ForeignKey(ListenerPlaylist, on_delete=models.CASCADE, related_name="entries")
    track_id = models.CharField(max_length=120)
    position = models.PositiveIntegerField(default=0)
    added_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ("position", "added_at")
        constraints = [models.UniqueConstraint(fields=("playlist", "track_id"), name="unique_playlist_track_id")]


class PlaylistCollaborator(models.Model):
    class Role(models.TextChoices):
        OWNER = "owner", "Owner"
        EDITOR = "editor", "Editor"

    playlist = models.ForeignKey(ListenerPlaylist, on_delete=models.CASCADE, related_name="collaborators")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="playlist_collaborations")
    role = models.CharField(max_length=12, choices=Role.choices, default=Role.EDITOR)
    joined_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("playlist", "user"), name="unique_playlist_collaborator")]


class PlaylistInvite(models.Model):
    token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    playlist = models.ForeignKey(ListenerPlaylist, on_delete=models.CASCADE, related_name="invites")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="playlist_invites")
    active = models.BooleanField(default=True)
    max_uses = models.PositiveSmallIntegerField(default=9)
    use_count = models.PositiveSmallIntegerField(default=0)
    expires_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)


class PlatformSettings(models.Model):
    registration_fee_ugx = models.PositiveIntegerField(default=30000)
    stream_rate_ugx = models.PositiveIntegerField(default=4)
    minimum_payout_ugx = models.PositiveIntegerField(default=20000)
    require_review = models.BooleanField(default=True)
    uploads_enabled = models.BooleanField(default=True)
    signups_open = models.BooleanField(default=True)
    max_upload_mb = models.PositiveIntegerField(default=500)
    min_stream_seconds = models.PositiveSmallIntegerField(default=30)
    extra_config = models.JSONField(default=dict, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    @classmethod
    def current(cls):
        return cls.objects.get_or_create(pk=1)[0]

    def __str__(self):
        return "Platform settings"


class CreatorPayment(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        SUCCEEDED = "succeeded", "Succeeded"
        FAILED = "failed", "Failed"
        REFUNDED = "refunded", "Refunded"

    class Method(models.TextChoices):
        MTN = "mtn_momo", "MTN Mobile Money"
        AIRTEL = "airtel_money", "Airtel Money"
        CARD = "card", "Card"
        CARD_DEMO = "card_demo", "Card (legacy demo)"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="creator_payments")
    provider = models.CharField(max_length=32, default="demo")
    method = models.CharField(max_length=24, choices=Method.choices)
    amount_ugx = models.PositiveIntegerField()
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.SUCCEEDED)
    reference = models.CharField(max_length=40, unique=True)
    payout_number = models.CharField(max_length=32, blank=True)
    artist_name = models.CharField(max_length=100, blank=True)
    country = models.CharField(max_length=80, blank=True)
    identity_document = models.FileField(
        upload_to="",
        storage=PrivateCreatorIdentityStorage(),
        blank=True,
    )
    provider_request_id = models.CharField(max_length=100, blank=True)
    provider_transaction_id = models.CharField(max_length=100, blank=True, db_index=True)
    checkout_url = models.URLField(blank=True)
    provider_message = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"{self.reference} · {self.get_status_display()}"


class CreatorProfile(models.Model):
    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        REVIEW = "review", "Under review"
        SUSPENDED = "suspended", "Suspended"

    class IdentityStatus(models.TextChoices):
        REQUIRED = "required", "Required"
        PENDING = "pending", "Pending review"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="creator_profile")
    payment = models.OneToOneField(CreatorPayment, on_delete=models.PROTECT, related_name="creator_profile")
    artist_name = models.CharField(max_length=100, unique=True)
    bio = models.TextField(blank=True, max_length=1200)
    country = models.CharField(max_length=80, default="Uganda")
    full_name = models.CharField(max_length=150, blank=True)
    contact_email = models.EmailField(max_length=254, blank=True)
    phone = models.CharField(max_length=32, blank=True)
    address = models.CharField(max_length=255, blank=True)
    city = models.CharField(max_length=100, blank=True)
    postal_code = models.CharField(max_length=20, blank=True)
    tax_id = models.CharField(max_length=100, blank=True)
    identity_document = models.FileField(
        upload_to="",
        storage=PrivateCreatorIdentityStorage(),
        blank=True,
    )
    identity_status = models.CharField(max_length=12, choices=IdentityStatus.choices, default=IdentityStatus.REQUIRED)
    identity_review_note = models.CharField(max_length=500, blank=True)
    identity_submitted_at = models.DateTimeField(null=True, blank=True)
    payout_method = models.CharField(max_length=24, choices=CreatorPayment.Method.choices, default=CreatorPayment.Method.MTN)
    payout_number = models.CharField(max_length=32, blank=True)
    avatar = models.FileField(upload_to="creators/avatars/", blank=True)
    banner = models.FileField(upload_to="creators/banners/", blank=True)
    instagram = models.URLField(blank=True)
    x_url = models.URLField(blank=True)
    youtube = models.URLField(blank=True)
    website = models.URLField(blank=True)
    radio_enabled = models.BooleanField(default=True)
    radio_title = models.CharField(max_length=100, blank=True)
    radio_description = models.TextField(blank=True, max_length=500)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.ACTIVE)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.artist_name


class CreatorRecordLabel(models.Model):
    creator = models.OneToOneField(
        CreatorProfile,
        on_delete=models.CASCADE,
        related_name="record_label",
    )
    name = models.CharField(max_length=150)
    legal_name = models.CharField(max_length=150, blank=True)
    registration_number = models.CharField(max_length=100, blank=True)
    tax_id = models.CharField(max_length=100, blank=True)
    country = models.CharField(max_length=80, blank=True)
    address = models.CharField(max_length=255, blank=True)
    city = models.CharField(max_length=100, blank=True)
    postal_code = models.CharField(max_length=20, blank=True)
    email = models.EmailField(max_length=254, blank=True)
    phone = models.CharField(max_length=32, blank=True)
    website = models.URLField(max_length=255, blank=True)
    description = models.TextField(max_length=1200, blank=True)
    logo = models.FileField(upload_to="creators/labels/", blank=True)
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.name


class CreatorFollow(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="creator_follows")
    creator = models.ForeignKey(CreatorProfile, on_delete=models.CASCADE, related_name="followers")
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("user", "creator"), name="unique_user_creator_follow")]
        ordering = ("-created_at",)


class ListenerFollow(models.Model):
    follower = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="listener_follows")
    followed = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="listener_followers")
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("follower", "followed"), name="unique_listener_follow"),
            models.CheckConstraint(condition=~models.Q(follower=models.F("followed")), name="listener_cannot_follow_self"),
        ]
        ordering = ("-created_at",)


class StudioAlbum(models.Model):
    class Kind(models.TextChoices):
        ALBUM = "Album", "Album"
        EP = "EP", "EP"
        SINGLE = "Single", "Single"

    class Visibility(models.TextChoices):
        DRAFT = "draft", "Draft"
        PRIVATE = "private", "Private"
        PUBLIC = "public", "Public"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    creator = models.ForeignKey(CreatorProfile, on_delete=models.CASCADE, related_name="albums")
    title = models.CharField(max_length=120)
    description = models.TextField(blank=True, max_length=1200)
    kind = models.CharField(max_length=12, choices=Kind.choices, default=Kind.ALBUM)
    cover = models.FileField(upload_to="music/covers/", blank=True)
    release_date = models.DateField(null=True, blank=True)
    visibility = models.CharField(max_length=12, choices=Visibility.choices, default=Visibility.DRAFT)
    songs = models.ManyToManyField("StudioSong", blank=True, related_name="albums")
    label = models.CharField(max_length=120, blank=True)
    upc = models.CharField(max_length=32, blank=True)
    credits = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.title} · {self.creator.artist_name}"


class PodcastShow(models.Model):
    class Review(models.TextChoices):
        DRAFT = "draft", "Draft"
        PENDING = "pending", "Pending review"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    creator = models.ForeignKey(CreatorProfile, on_delete=models.CASCADE, related_name="podcast_shows")
    title = models.CharField(max_length=120)
    description = models.TextField(blank=True, max_length=1200)
    category = models.CharField(max_length=64)
    language = models.CharField(max_length=64, default="English")
    explicit = models.BooleanField(default=False)
    cover = models.FileField(upload_to="covers/", storage=PrivatePodcastStorage(), blank=True)
    review_status = models.CharField(max_length=12, choices=Review.choices, default=Review.DRAFT)
    review_note = models.CharField(max_length=1000, blank=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    approved_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("-created_at",)
        indexes = [models.Index(fields=("creator", "review_status"))]

    def __str__(self):
        return f"{self.title} · {self.creator.artist_name}"


class PodcastEpisode(models.Model):
    class Review(models.TextChoices):
        DRAFT = "draft", "Draft"
        PENDING = "pending", "Pending review"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    show = models.ForeignKey(PodcastShow, on_delete=models.CASCADE, related_name="episodes")
    title = models.CharField(max_length=120)
    description = models.TextField(blank=True, max_length=1200)
    audio_file = models.FileField(upload_to="episodes/", storage=PrivatePodcastStorage(), blank=True)
    duration = models.PositiveIntegerField(default=0)
    release_date = models.DateField(null=True, blank=True)
    review_status = models.CharField(max_length=12, choices=Review.choices, default=Review.DRAFT)
    review_note = models.CharField(max_length=1000, blank=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    approved_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("-release_date", "-created_at")
        indexes = [models.Index(fields=("show", "review_status"))]

    def __str__(self):
        return f"{self.title} · {self.show.title}"


class ListenerPodcastFollow(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="podcast_follows")
    show = models.ForeignKey(PodcastShow, on_delete=models.CASCADE, related_name="listener_follows")
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ("-created_at",)
        constraints = [models.UniqueConstraint(fields=("user", "show"), name="unique_listener_podcast_follow")]


class ListenerPodcastEpisodeSave(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="saved_podcast_episodes")
    episode = models.ForeignKey(PodcastEpisode, on_delete=models.CASCADE, related_name="listener_saves")
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ("-created_at",)
        constraints = [models.UniqueConstraint(fields=("user", "episode"), name="unique_listener_podcast_episode_save")]


class StudioSong(models.Model):
    class Review(models.TextChoices):
        DRAFT = "draft", "Draft"
        PENDING = "pending", "Pending review"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    class MediaType(models.TextChoices):
        AUDIO = "audio", "Audio"
        VIDEO = "video", "Video"
        AUDIO_VIDEO = "audio_video", "Audio + video"

    class Visibility(models.TextChoices):
        DRAFT = "draft", "Draft"
        PRIVATE = "private", "Private"
        PUBLIC = "public", "Public"
        SCHEDULED = "scheduled", "Scheduled"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    creator = models.ForeignKey(CreatorProfile, on_delete=models.CASCADE, related_name="songs")
    title = models.CharField(max_length=120, default="Untitled song")
    description = models.TextField(blank=True, max_length=1200)
    background = models.TextField(blank=True, max_length=3000)
    genre = models.CharField(max_length=64, default="Afrobeats")
    language = models.CharField(max_length=64, default="English")
    explicit = models.BooleanField(default=False)
    release_date = models.DateField(null=True, blank=True)
    visibility = models.CharField(max_length=12, choices=Visibility.choices, default=Visibility.DRAFT)
    requested_visibility = models.CharField(max_length=12, choices=Visibility.choices, default=Visibility.PUBLIC)
    publish_at = models.DateTimeField(null=True, blank=True)
    cover = models.FileField(upload_to="music/covers/", blank=True)
    audio_file = models.FileField(upload_to="music/audio/", blank=True)
    video_file = models.FileField(upload_to="music/video/", blank=True)
    audio_duration = models.PositiveIntegerField(default=0)
    video_duration = models.PositiveIntegerField(default=0)
    video_offset = models.FloatField(default=0)
    media_type = models.CharField(max_length=16, choices=MediaType.choices, default=MediaType.AUDIO)
    aligned = models.BooleanField(default=False)
    lyrics = models.JSONField(default=list, blank=True)
    credits = models.JSONField(default=list, blank=True)
    splits = models.JSONField(default=list, blank=True)
    isrc = models.CharField(max_length=20, blank=True)
    master_owner = models.CharField(max_length=200, blank=True)
    pline = models.CharField(max_length=200, blank=True)
    license = models.CharField(max_length=100, default="All rights reserved")
    rights_confirmed = models.BooleanField(default=False)
    review_status = models.CharField(max_length=12, choices=Review.choices, default=Review.DRAFT)
    review_note = models.TextField(blank=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    takedown = models.BooleanField(default=False)
    radio_enabled = models.BooleanField(default=True)
    tags = models.JSONField(default=list, blank=True)
    live_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("-created_at",)
        indexes = [models.Index(fields=("visibility", "review_status", "live_at"))]

    def __str__(self):
        return f"{self.title} · {self.creator.artist_name}"


class StudioSplitAgreement(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending acceptance"
        ACTIVE = "active", "Active"
        SUPERSEDED = "superseded", "Superseded"
        REJECTED = "rejected", "Rejected"

    song = models.ForeignKey(StudioSong, on_delete=models.CASCADE, related_name="split_agreements")
    proposed_by = models.ForeignKey(CreatorProfile, on_delete=models.PROTECT, related_name="proposed_split_agreements")
    version = models.PositiveIntegerField()
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING)
    effective_from = models.DateField(null=True, blank=True)
    effective_until = models.DateField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ("-version",)
        constraints = [
            models.UniqueConstraint(fields=("song", "version"), name="unique_song_split_version"),
        ]

    def __str__(self):
        return f"{self.song.title} · split v{self.version}"


class StudioSplitShare(models.Model):
    agreement = models.ForeignKey(StudioSplitAgreement, on_delete=models.CASCADE, related_name="shares")
    recipient = models.ForeignKey(CreatorProfile, on_delete=models.PROTECT, related_name="song_split_shares")
    name = models.CharField(max_length=100)
    email = models.EmailField(max_length=254)
    role = models.CharField(max_length=40)
    percentage = models.DecimalField(max_digits=5, decimal_places=2)
    accepted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("email",)
        constraints = [
            models.UniqueConstraint(fields=("agreement", "email"), name="unique_agreement_split_email"),
            models.CheckConstraint(condition=models.Q(percentage__gte=0.01, percentage__lte=100), name="split_share_pct_range"),
        ]
        indexes = [models.Index(fields=("recipient", "accepted_at"), name="split_share_recipient_idx")]


class SongMetric(models.Model):
    song = models.ForeignKey(StudioSong, on_delete=models.CASCADE, related_name="metrics")
    day = models.DateField()
    streams = models.PositiveIntegerField(default=0)
    stream_rate_ugx = models.PositiveIntegerField(null=True, blank=True)
    listener_seconds = models.PositiveBigIntegerField(default=0)
    likes = models.PositiveIntegerField(default=0)
    shares = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("song", "day"), name="unique_song_metric_day")]


class CountedStream(models.Model):
    song = models.ForeignKey(StudioSong, on_delete=models.CASCADE, related_name="counted_streams")
    listener_key = models.CharField(max_length=64)
    day = models.DateField()
    listened_seconds = models.PositiveIntegerField(default=0)
    personalization_allowed = models.BooleanField(default=False)
    counted_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("song", "listener_key", "day"), name="unique_listener_song_day")]


class ListenerStreamSession(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    song = models.ForeignKey(StudioSong, on_delete=models.CASCADE, related_name="listener_stream_sessions")
    listened_seconds = models.PositiveIntegerField(default=0)
    private_session = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        indexes = [models.Index(fields=("created_at",), name="api_streamsession_created_idx")]


class ListenerTrackAffinity(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="track_affinities")
    song = models.ForeignKey(StudioSong, on_delete=models.CASCADE, related_name="listener_affinities")
    play_count = models.PositiveIntegerField(default=0)
    liked = models.BooleanField(default=False)
    first_played_at = models.DateTimeField(null=True, blank=True)
    last_played_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("user", "song"), name="unique_listener_song_affinity")]
        indexes = [models.Index(fields=("user", "last_played_at"), name="api_affinity_user_last_idx")]

    def __str__(self):
        return f"{self.user} · {self.song}"


class ListenerAlbumSave(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="saved_listener_albums")
    album = models.ForeignKey("StudioAlbum", on_delete=models.CASCADE, related_name="listener_saves")
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ("-created_at",)
        constraints = [models.UniqueConstraint(fields=("user", "album"), name="unique_listener_album_save")]

    def __str__(self):
        return f"{self.album} · {self.user}"


class ListenerLibraryActivity(models.Model):
    class Kind(models.TextChoices):
        SEARCH_QUERY = "search_query", "Search query"
        SEARCH_SONG = "search_song", "Song search"
        SEARCH_ARTIST = "search_artist", "Artist search"
        VIDEO_PLAY = "video_play", "Video play"

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="library_activity")
    kind = models.CharField(max_length=24, choices=Kind.choices)
    query = models.CharField(max_length=120, blank=True)
    song = models.ForeignKey(StudioSong, null=True, blank=True, on_delete=models.SET_NULL, related_name="listener_activity")
    creator = models.ForeignKey(CreatorProfile, null=True, blank=True, on_delete=models.SET_NULL, related_name="listener_activity")
    play_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ("-created_at",)
        indexes = [models.Index(fields=("user", "kind", "-created_at"), name="api_libact_user_kind_idx")]
        constraints = [
            models.UniqueConstraint(
                fields=("user", "song"),
                condition=models.Q(kind="video_play", song__isnull=False),
                name="unique_listener_video_history",
            ),
        ]

    def __str__(self):
        return f"{self.get_kind_display()} · {self.user}"


class ListenerNotification(models.Model):
    class Kind(models.TextChoices):
        RELEASE = "release", "New release"
        ADMIN = "admin", "Platform notice"

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="listener_notifications")
    source_key = models.CharField(max_length=100)
    kind = models.CharField(max_length=16, choices=Kind.choices, default=Kind.RELEASE)
    title = models.CharField(max_length=180)
    body = models.CharField(max_length=180)
    target_url = models.CharField(max_length=300)
    image_id = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    read_at = models.DateTimeField(null=True, blank=True)
    dismissed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at",)
        constraints = [
            models.UniqueConstraint(fields=("user", "source_key"), name="unique_listener_notification_source"),
        ]
        indexes = [models.Index(fields=("user", "dismissed_at", "created_at"), name="api_notif_user_dismissed_idx")]

    def __str__(self):
        return f"{self.title} · {self.user}"


class ListenerSearchCache(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="listener_search_cache")
    normalized_query = models.CharField(max_length=120)
    query = models.CharField(max_length=120)
    results = models.JSONField(default=dict, blank=True)
    hit_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("-updated_at",)
        constraints = [
            models.UniqueConstraint(fields=("user", "normalized_query"), name="unique_listener_search_cache"),
        ]
        indexes = [models.Index(fields=("user", "-updated_at"), name="api_searchcache_user_time_idx")]

    def __str__(self):
        return f"{self.query} · {self.user}"


class ListenerMix(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="personalized_mixes")
    mix_key = models.SlugField(max_length=80)
    name = models.CharField(max_length=100)
    genre = models.CharField(max_length=64)
    description = models.CharField(max_length=240)
    color = models.CharField(max_length=16, default="#7c3aed")
    track_ids = models.JSONField(default=list, blank=True)
    algorithm_version = models.PositiveSmallIntegerField(default=1)
    generated_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("name",)
        constraints = [models.UniqueConstraint(fields=("user", "mix_key"), name="unique_listener_mix_key")]

    def __str__(self):
        return f"{self.name} · {self.user}"


class CreatorPayoutRequest(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        APPROVED = "approved", "Approved"
        PAID = "paid", "Paid"
        HELD = "held", "Held"
        REJECTED = "rejected", "Rejected"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    creator = models.ForeignKey(CreatorProfile, on_delete=models.PROTECT, related_name="payout_requests")
    amount_ugx = models.PositiveIntegerField()
    payout_number = models.CharField(max_length=32)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING)
    review_note = models.TextField(blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    processed_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"{self.creator.artist_name} · UGX {self.amount_ugx}"


class PlatformActivity(models.Model):
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="platform_activities")
    actor_label = models.CharField(max_length=255, blank=True)
    kind = models.CharField(max_length=64, db_index=True)
    target_type = models.CharField(max_length=64, blank=True)
    target_id = models.CharField(max_length=64, blank=True)
    target_label = models.CharField(max_length=255, blank=True)
    description = models.CharField(max_length=500)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ("-created_at",)

    def __str__(self):
        return f"{self.kind}: {self.description}"


class AdminManagedRecord(models.Model):
    category = models.CharField(max_length=32)
    record_id = models.CharField(max_length=80)
    data = models.JSONField(default=dict)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="created_admin_records",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="updated_admin_records",
    )
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("category", "created_at")
        constraints = [
            models.UniqueConstraint(fields=("category", "record_id"), name="unique_admin_record_category_id"),
        ]


class PromotionRedemption(models.Model):
    code = models.ForeignKey(PromotionCode, on_delete=models.PROTECT, related_name="redemptions")
    payment = models.OneToOneField(SubscriptionPayment, on_delete=models.CASCADE, related_name="promotion_redemption")
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ("-created_at",)


class ModerationReport(models.Model):
    class Kind(models.TextChoices):
        SONG = "song", "Song"

    class Reason(models.TextChoices):
        COPYRIGHT = "copyright", "Copyright or ownership"
        HARMFUL = "harmful", "Harmful or inappropriate"
        MISLEADING = "misleading", "Misleading information"
        OTHER = "other", "Other"

    class Status(models.TextChoices):
        OPEN = "open", "Open"
        ACTIONED = "actioned", "Actioned"
        DISMISSED = "dismissed", "Dismissed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    reporter = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="moderation_reports",
    )
    kind = models.CharField(max_length=16, choices=Kind.choices, default=Kind.SONG)
    target_id = models.CharField(max_length=64)
    target_name = models.CharField(max_length=180)
    reason = models.CharField(max_length=32, choices=Reason.choices)
    detail = models.TextField(blank=True)
    severity = models.CharField(max_length=8, choices=(("low", "Low"), ("medium", "Medium"), ("high", "High")), default="medium")
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.OPEN)
    resolution = models.TextField(blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("-created_at",)
        constraints = [
            models.UniqueConstraint(
                fields=("reporter", "kind", "target_id"),
                condition=models.Q(status="open"),
                name="unique_open_report_per_target",
            ),
        ]
