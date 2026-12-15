from django.contrib import admin
from django.conf import settings

from .models import (UserProfile, AccountSubscription, RedeemCode, RedeemCodeUse, SubscriptionPlan, SubscriptionPayment, PlatformSettings, CreatorPayment, CreatorProfile, CreatorRecordLabel, CreatorFollow,
    ListenerPlaylist, ListenerPlaylistEntry, PlaylistCollaborator, PlaylistInvite,
    StudioAlbum, StudioSong, PodcastShow, PodcastEpisode, SongMetric, CountedStream, ListenerTrackAffinity, ListenerAlbumSave, ListenerLibraryActivity,
    ListenerSearchCache, ListenerMix, CreatorPayoutRequest, PlatformActivity)


class RestrictedAdminSite(admin.AdminSite):
    site_header = "Scooobi administration"
    site_title = "Scooobi admin"

    def has_permission(self, request):
        user = request.user
        configured_email = settings.SUPERADMIN_EMAIL.strip().lower()
        return bool(
            configured_email
            and super().has_permission(request)
            and user.is_superuser
            and user.email.lower() == configured_email
        )


@admin.register(UserProfile)
class UserProfileAdmin(admin.ModelAdmin):
    list_display = ("user", "date_of_birth", "country", "account_type")
    search_fields = ("user__username", "user__email", "user__first_name")


@admin.register(AccountSubscription)
class AccountSubscriptionAdmin(admin.ModelAdmin):
    list_display = ("user", "plan_name", "expires_at", "updated_at")
    search_fields = ("user__email", "user__username", "plan_name")


@admin.register(RedeemCode)
class RedeemCodeAdmin(admin.ModelAdmin):
    list_display = ("code", "plan_name", "duration_days", "enabled", "max_redemptions", "redeemed_count", "expires_at")
    list_filter = ("enabled", "plan_name")
    search_fields = ("code", "plan_name")
    readonly_fields = ("created_at",)
    def redeemed_count(self, obj): return obj.uses.count()


@admin.register(RedeemCodeUse)
class RedeemCodeUseAdmin(admin.ModelAdmin):
    list_display = ("code", "user", "redeemed_at")
    search_fields = ("code__code", "user__email")
    readonly_fields = ("code", "user", "redeemed_at")


@admin.register(SubscriptionPlan)
class SubscriptionPlanAdmin(admin.ModelAdmin):
    list_display = ("name", "code", "amount", "currency", "period_days", "active")
    list_filter = ("active", "currency")
    search_fields = ("name", "code")


@admin.register(SubscriptionPayment)
class SubscriptionPaymentAdmin(admin.ModelAdmin):
    list_display = ("reference", "user", "plan", "provider", "amount", "currency", "status", "created_at")
    list_filter = ("provider", "status", "country", "currency")
    search_fields = ("reference", "user__email", "provider_transaction_id")
    readonly_fields = ("reference", "created_at", "updated_at", "completed_at", "provider_transaction_id", "provider_request_id", "checkout_url")


class PlaylistEntryInline(admin.TabularInline):
    model = ListenerPlaylistEntry
    extra = 0


@admin.register(ListenerPlaylist)
class ListenerPlaylistAdmin(admin.ModelAdmin):
    list_display = ("name", "owner", "kind", "visibility", "is_deleted", "updated_at")
    list_filter = ("kind", "visibility", "is_deleted")
    search_fields = ("name", "owner__email", "owner__username")
    readonly_fields = ("id", "created_at", "updated_at")
    inlines = (PlaylistEntryInline,)


@admin.register(PlaylistCollaborator)
class PlaylistCollaboratorAdmin(admin.ModelAdmin):
    list_display = ("playlist", "user", "role", "joined_at")
    search_fields = ("playlist__name", "user__email")


@admin.register(PlaylistInvite)
class PlaylistInviteAdmin(admin.ModelAdmin):
    list_display = ("playlist", "created_by", "active", "use_count", "max_uses", "expires_at")
    list_filter = ("active",)
    search_fields = ("playlist__name", "created_by__email")
    readonly_fields = ("token", "use_count", "created_at")


@admin.register(ListenerTrackAffinity)
class ListenerTrackAffinityAdmin(admin.ModelAdmin):
    list_display = ("user", "song", "play_count", "liked", "last_played_at")
    list_filter = ("liked", "updated_at")
    search_fields = ("user__username", "user__email", "song__title", "song__creator__artist_name")
    readonly_fields = ("user", "song", "play_count", "liked", "first_played_at", "last_played_at", "updated_at")
    def has_add_permission(self, request): return False
    def has_change_permission(self, request, obj=None): return False
    def has_delete_permission(self, request, obj=None): return False


@admin.register(ListenerAlbumSave)
class ListenerAlbumSaveAdmin(admin.ModelAdmin):
    list_display = ("user", "album", "created_at")
    search_fields = ("user__username", "user__email", "album__title", "album__creator__artist_name")
    readonly_fields = ("user", "album", "created_at")
    def has_add_permission(self, request): return False
    def has_change_permission(self, request, obj=None): return False
    def has_delete_permission(self, request, obj=None): return False


@admin.register(ListenerLibraryActivity)
class ListenerLibraryActivityAdmin(admin.ModelAdmin):
    list_display = ("user", "kind", "activity_item", "play_count", "created_at")
    list_filter = ("kind", "created_at")
    search_fields = ("user__username", "user__email", "query", "song__title", "creator__artist_name")
    readonly_fields = ("user", "kind", "query", "song", "creator", "play_count", "created_at")
    def activity_item(self, obj):
        return obj.song or obj.creator or obj.query or "—"
    def has_add_permission(self, request): return False
    def has_change_permission(self, request, obj=None): return False
    def has_delete_permission(self, request, obj=None): return False


@admin.register(ListenerSearchCache)
class ListenerSearchCacheAdmin(admin.ModelAdmin):
    list_display = ("user", "query", "hit_count", "updated_at")
    search_fields = ("user__username", "user__email", "query", "normalized_query")
    readonly_fields = ("user", "query", "normalized_query", "results", "hit_count", "created_at", "updated_at")
    def has_add_permission(self, request): return False
    def has_change_permission(self, request, obj=None): return False
    def has_delete_permission(self, request, obj=None): return False


@admin.register(ListenerMix)
class ListenerMixAdmin(admin.ModelAdmin):
    list_display = ("name", "genre", "user", "track_count", "algorithm_version", "generated_at")
    list_filter = ("genre", "algorithm_version", "generated_at")
    search_fields = ("name", "genre", "user__username", "user__email")
    readonly_fields = ("id", "user", "mix_key", "name", "genre", "description", "color", "track_ids",
        "algorithm_version", "generated_at", "updated_at")
    def track_count(self, obj): return len(obj.track_ids)
    def has_add_permission(self, request): return False
    def has_change_permission(self, request, obj=None): return False
    def has_delete_permission(self, request, obj=None): return False


@admin.register(PlatformSettings)
class PlatformSettingsAdmin(admin.ModelAdmin):
    list_display = ("registration_fee_ugx", "stream_rate_ugx", "minimum_payout_ugx", "require_review", "uploads_enabled", "signups_open")
    def has_add_permission(self, request): return not PlatformSettings.objects.exists()
    def has_delete_permission(self, request, obj=None): return False


@admin.register(CreatorPayment)
class CreatorPaymentAdmin(admin.ModelAdmin):
    list_display = ("reference", "user", "amount_ugx", "method", "provider", "status", "created_at")
    list_filter = ("provider", "method", "status", "created_at")
    search_fields = ("reference", "user__email")
    readonly_fields = ("reference", "created_at", "completed_at")


@admin.register(CreatorProfile)
class CreatorProfileAdmin(admin.ModelAdmin):
    list_display = ("artist_name", "user", "status", "country", "created_at")
    list_filter = ("status", "country", "created_at")
    search_fields = ("artist_name", "user__email")


@admin.register(CreatorRecordLabel)
class CreatorRecordLabelAdmin(admin.ModelAdmin):
    list_display = ("name", "creator", "country", "active", "updated_at")
    list_filter = ("active", "country")
    search_fields = ("name", "legal_name", "creator__artist_name", "email")


@admin.register(CreatorFollow)
class CreatorFollowAdmin(admin.ModelAdmin):
    list_display = ("creator", "user", "created_at")
    list_filter = ("created_at",)
    search_fields = ("creator__artist_name", "user__email", "user__username")
    readonly_fields = ("user", "creator", "created_at")
    def has_add_permission(self, request): return False
    def has_change_permission(self, request, obj=None): return False


@admin.register(StudioSong)
class StudioSongAdmin(admin.ModelAdmin):
    list_display = ("title", "creator", "review_status", "visibility", "takedown", "created_at")
    list_filter = ("review_status", "visibility", "genre", "takedown")
    search_fields = ("title", "creator__artist_name", "creator__user__email", "isrc")
    readonly_fields = ("created_at", "updated_at", "live_at")


@admin.register(StudioAlbum)
class StudioAlbumAdmin(admin.ModelAdmin):
    list_display = ("title", "creator", "kind", "visibility", "release_date")
    list_filter = ("kind", "visibility")
    search_fields = ("title", "creator__artist_name")


@admin.register(PodcastShow)
class PodcastShowAdmin(admin.ModelAdmin):
    list_display = ("title", "creator", "category", "review_status", "submitted_at", "created_at")
    list_filter = ("review_status", "category", "language", "explicit")
    search_fields = ("title", "creator__artist_name", "creator__user__email")
    readonly_fields = ("created_at", "updated_at", "submitted_at", "approved_at")


@admin.register(PodcastEpisode)
class PodcastEpisodeAdmin(admin.ModelAdmin):
    list_display = ("title", "show", "review_status", "duration", "submitted_at", "created_at")
    list_filter = ("review_status", "release_date")
    search_fields = ("title", "show__title", "show__creator__artist_name", "show__creator__user__email")
    readonly_fields = ("created_at", "updated_at", "submitted_at", "approved_at")


@admin.register(SongMetric)
class SongMetricAdmin(admin.ModelAdmin):
    list_display = ("song", "day", "streams", "listener_seconds", "likes", "shares")
    list_filter = ("day",)


@admin.register(CountedStream)
class CountedStreamAdmin(admin.ModelAdmin):
    list_display = ("song", "day", "listened_seconds", "counted_at")
    list_filter = ("day",)
    readonly_fields = ("listener_key",)


@admin.register(CreatorPayoutRequest)
class CreatorPayoutRequestAdmin(admin.ModelAdmin):
    list_display = ("creator", "amount_ugx", "status", "created_at", "processed_at")
    list_filter = ("status", "created_at")
    search_fields = ("creator__artist_name", "creator__user__email")


@admin.register(PlatformActivity)
class PlatformActivityAdmin(admin.ModelAdmin):
    list_display = ("created_at", "kind", "actor_label", "target_label", "description")
    list_filter = ("kind", "created_at")
    search_fields = ("actor_label", "target_label", "description")
    readonly_fields = ("actor", "actor_label", "kind", "target_type", "target_id", "target_label", "description", "metadata", "created_at")
    def has_add_permission(self, request): return False
    def has_change_permission(self, request, obj=None): return False
