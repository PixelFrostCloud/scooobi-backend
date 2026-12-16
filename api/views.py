import json
import logging
import math
import mimetypes
import re
from decimal import Decimal, InvalidOperation, ROUND_FLOOR
from functools import wraps
from datetime import date, timedelta
from pathlib import Path

from django.contrib.auth import authenticate, get_user_model, login as auth_login, logout as auth_logout, update_session_auth_hash
from django.contrib.auth.models import Group
from django.contrib.auth.hashers import check_password
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator, validate_email
from django.db import IntegrityError, transaction
from django.db.models import Q, Sum, Count, F, Prefetch
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.core.signing import Signer, BadSignature
from django.middleware.csrf import get_token
from django.core.files.uploadedfile import UploadedFile
from django.core.exceptions import ObjectDoesNotExist
import secrets
import uuid
from django.http import FileResponse, HttpResponse, JsonResponse
from django.conf import settings
from django.views.decorators.csrf import ensure_csrf_cookie, csrf_exempt
from django.views.decorators.http import require_GET, require_POST
from django.views.decorators.http import require_http_methods

from hachoir.metadata import extractMetadata
from hachoir.parser import createParser
from mutagen import File as MutagenFile
from mutagen import MutagenError

from .models import (AdminManagedRecord, ModerationReport, UserProfile, AccountSubscription, RedeemCode, RedeemCodeUse, PromotionCode, PromotionRedemption, PlatformSettings, CreatorPayment, CreatorProfile, CreatorRecordLabel, CreatorFollow,
    SubscriptionPlan, SubscriptionPayment, ListenerPlaylist, ListenerPlaylistEntry, PlaylistCollaborator, PlaylistInvite,
    StudioAlbum, StudioSong, PodcastShow, PodcastEpisode, ListenerPodcastFollow, ListenerPodcastEpisodeSave, SongMetric, CountedStream, ListenerTrackAffinity, ListenerFollow, ListenerAlbumSave, ListenerLibraryActivity,
    ListenerNotification, ListenerSearchCache, ListenerMix, ListenerStreamSession, CreatorPayoutRequest, PlatformActivity,
    StudioSplitAgreement, StudioSplitShare)
from .recommendations import (
    generate_listener_mixes,
    get_listener_mixes,
    get_listener_recommendations,
    get_recommended_public_playlists,
)
from .payments import (PaymentProviderError, decimal_amount_matches, iotec_currency_matches, flutterwave_configured, iotec_configured,
    flutterwave_bank_transfer_supported, start_flutterwave_checkout, start_flutterwave_creator_checkout,
    start_iotec_collection, start_iotec_creator_collection, check_iotec_collection,
    verify_flutterwave_transaction)

logger = logging.getLogger(__name__)


def _json_body(request):
    try:
        return json.loads(request.body or b"{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None


def _user_payload(user):
    return {
        "id": user.pk,
        "email": user.email,
        "username": user.get_username(),
        "display_name": user.first_name or user.get_username(),
        "is_staff": user.is_staff,
        "is_superuser": user.is_superuser,
        "admin_role": _admin_role(user),
    }


@require_GET
def health(request):
    return JsonResponse({"status": "ok", "service": "scooobi-api"})


@require_GET
@ensure_csrf_cookie
def csrf_token(request):
    return JsonResponse({"csrf": get_token(request)})


@require_GET
def current_user(request):
    if not request.user.is_authenticated:
        return JsonResponse({"authenticated": False, "user": None})
    return JsonResponse({"authenticated": True, "user": _user_payload(request.user)})


def _playlist_payload(playlist, can_edit=False, can_delete=False):
    owner_name = playlist.owner.first_name.strip() or playlist.owner.get_username()
    if "@" in owner_name: owner_name = "Scooobi listener"
    return {"id": str(playlist.id), "clientId": playlist.client_id, "name": playlist.name,
        "desc": playlist.description, "kind": playlist.kind, "public": playlist.visibility == ListenerPlaylist.Visibility.PUBLIC,
        "visibility": playlist.visibility, "reviewNote": playlist.review_note, "color": playlist.color,
        "imageId": playlist.cover.url if playlist.cover else None,
        "ownerName": owner_name,
        "createdAt": playlist.created_at.isoformat(), "canEdit": can_edit, "canDelete": can_delete,
        "tracks": list(playlist.entries.order_by("position", "added_at").values_list("track_id", flat=True)),
        "folderId": str(playlist.folder_id) if playlist.folder_id else None,
        "crossfadeSeconds": playlist.crossfade_seconds, "deleted": playlist.is_deleted,
        "updatedAt": playlist.updated_at.isoformat(),
        "collaborators": playlist.collaborators.count() if playlist.kind == ListenerPlaylist.Kind.BLEND else 1}


def _playlist_can_edit(playlist, user):
    return playlist.owner_id == user.pk or playlist.collaborators.filter(user=user, role=PlaylistCollaborator.Role.EDITOR).exists()


def _save_playlist_entries(playlist, track_ids):
    if not isinstance(track_ids, list) or len(track_ids) > 2000:
        raise ValueError("A playlist can contain up to 2,000 songs or episodes.")
    normalized = []
    for track_id in track_ids:
        track_id = str(track_id).strip()
        if not track_id or len(track_id) > 120: raise ValueError("One of the selected tracks is invalid.")
        if track_id not in normalized: normalized.append(track_id)
    if playlist.kind != ListenerPlaylist.Kind.FOLDER and normalized:
        song_ids = []
        for track_id in normalized:
            if not re.fullmatch(r"b_[0-9a-f-]{36}", track_id, re.IGNORECASE):
                raise ValueError("Only published Scooobi catalog songs can be added.")
            try: song_ids.append(uuid.UUID(track_id[2:]))
            except (TypeError, ValueError, AttributeError):
                raise ValueError("Only published Scooobi catalog songs can be added.")
        available = set(str(song_id) for song_id in StudioSong.objects.filter(
            pk__in=song_ids, creator__status=CreatorProfile.Status.ACTIVE,
            review_status=StudioSong.Review.APPROVED,
            visibility__in=(StudioSong.Visibility.PUBLIC, StudioSong.Visibility.SCHEDULED),
            takedown=False, audio_file__gt="").filter(
                Q(publish_at__isnull=True) | Q(publish_at__lte=timezone.now())).values_list("pk", flat=True))
        if any(track_id[2:].lower() not in available for track_id in normalized):
            raise ValueError("Only published Scooobi catalog songs can be added.")
    ListenerPlaylistEntry.objects.filter(playlist=playlist).delete()
    ListenerPlaylistEntry.objects.bulk_create([ListenerPlaylistEntry(playlist=playlist, track_id=track_id, position=index)
        for index, track_id in enumerate(normalized)])


@require_GET
def listener_playlists(request):
    if not request.user.is_authenticated: return JsonResponse({"error": "Log in to sync your playlists."}, status=401)
    rows = ListenerPlaylist.objects.filter(Q(owner=request.user) | Q(collaborators__user=request.user)).distinct().select_related("owner").prefetch_related("entries")
    if request.GET.get("include_deleted") != "1": rows = rows.filter(is_deleted=False)
    return JsonResponse({"playlists": [_playlist_payload(p, can_edit=True, can_delete=p.owner_id == request.user.pk) for p in rows]})


def _sync_listener_release_notifications(user):
    now = timezone.now()
    cutoff = now - timedelta(days=90)
    follows = dict(CreatorFollow.objects.filter(
        user=user,
        creator__status=CreatorProfile.Status.ACTIVE,
    ).values_list("creator_id", "created_at"))
    if not follows:
        return

    songs = StudioSong.objects.filter(
        creator_id__in=follows,
        creator__status=CreatorProfile.Status.ACTIVE,
        review_status=StudioSong.Review.APPROVED,
        visibility=StudioSong.Visibility.PUBLIC,
        takedown=False,
        audio_file__gt="",
        live_at__gte=cutoff,
        live_at__lte=now,
    ).filter(Q(publish_at__isnull=True) | Q(publish_at__lte=now)).select_related(
        "creator"
    ).prefetch_related("albums")

    releases = {}
    for song in songs:
        if song.live_at < follows[song.creator_id]:
            continue
        album = next(
            (item for item in song.albums.all() if item.visibility == StudioAlbum.Visibility.PUBLIC),
            None,
        )
        if album:
            source_key = f"album:{album.pk}"
            release = {
                "source_key": source_key,
                "kind": ListenerNotification.Kind.RELEASE,
                "title": f"New release: {album.title}",
                "body": f"{song.creator.artist_name} · {album.kind}",
                "target_url": f"/album/{album.pk}",
                "image_id": (album.cover.url if album.cover else
                             song.cover.url if song.cover else
                             song.creator.avatar.url if song.creator.avatar else ""),
                "created_at": song.live_at,
            }
        else:
            source_key = f"song:{song.pk}"
            release = {
                "source_key": source_key,
                "kind": ListenerNotification.Kind.RELEASE,
                "title": f"New release: {song.title}",
                "body": f"{song.creator.artist_name} · Single",
                "target_url": f"/track/b_{song.pk}",
                "image_id": (song.cover.url if song.cover else
                             song.creator.avatar.url if song.creator.avatar else ""),
                "created_at": song.live_at,
            }
        current = releases.get(source_key)
        if current is None or release["created_at"] > current["created_at"]:
            releases[source_key] = release

    latest = sorted(releases.values(), key=lambda release: release["created_at"], reverse=True)[:100]
    ListenerNotification.objects.bulk_create(
        [ListenerNotification(user=user, **release) for release in latest],
        ignore_conflicts=True,
    )


def _listener_notification_payload(notification):
    return {
        "id": notification.pk,
        "kind": notification.kind,
        "title": notification.title,
        "body": notification.body,
        "targetUrl": notification.target_url,
        "imageId": notification.image_id or None,
        "createdAt": notification.created_at.isoformat(),
        "readAt": notification.read_at.isoformat() if notification.read_at else None,
    }


def _listener_notification_unread_count(user):
    return ListenerNotification.objects.filter(user=user, dismissed_at__isnull=True, read_at__isnull=True).count()


@require_GET
def listener_notifications(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Log in to view your notifications."}, status=401)

    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if not profile.release_notifications:
        return JsonResponse({"notifications": [], "unreadCount": 0})

    _sync_listener_release_notifications(request.user)
    rows = ListenerNotification.objects.filter(user=request.user, dismissed_at__isnull=True)[:100]
    return JsonResponse({
        "notifications": [_listener_notification_payload(row) for row in rows],
        "unreadCount": _listener_notification_unread_count(request.user),
    })


@require_POST
def listener_report_song(request, song_id):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Log in to report this release."}, status=401)
    data = _json_body(request)
    if not isinstance(data, dict):
        return JsonResponse({"error": "Invalid report request."}, status=400)
    reason = data.get("reason")
    detail = str(data.get("detail", "")).strip()
    if reason not in ModerationReport.Reason.values:
        return JsonResponse({"error": "Choose a report reason."}, status=400)
    if len(detail) > 1000:
        return JsonResponse({"error": "Report details must be 1,000 characters or fewer."}, status=400)
    song = StudioSong.objects.filter(
        pk=song_id,
        creator__status=CreatorProfile.Status.ACTIVE,
        review_status=StudioSong.Review.APPROVED,
        visibility__in=(StudioSong.Visibility.PUBLIC, StudioSong.Visibility.SCHEDULED),
        takedown=False,
        audio_file__gt="",
    ).filter(Q(publish_at__isnull=True) | Q(publish_at__lte=timezone.now())).first()
    if not song:
        return JsonResponse({"error": "This release is not available to report."}, status=404)
    try:
        report = ModerationReport.objects.create(
            reporter=request.user,
            kind=ModerationReport.Kind.SONG,
            target_id=str(song.pk),
            target_name=song.title,
            reason=reason,
            detail=detail,
        )
    except IntegrityError:
        return JsonResponse({"error": "You already have an open report for this release."}, status=409)
    _activity("listener.report_submitted", f"{request.user.get_username()} reported {song.title}",
        request.user, song, {"reason": reason, "report_id": str(report.pk)})
    return JsonResponse({"submitted": True, "report_id": str(report.pk)}, status=201)


@require_POST
def listener_notification_read(request, notification_id):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Log in to update your notifications."}, status=401)
    data = _json_body(request)
    if not isinstance(data, dict) or not isinstance(data.get("read"), bool):
        return JsonResponse({"error": "Choose whether the notification is read."}, status=400)
    notification = ListenerNotification.objects.filter(
        pk=notification_id,
        user=request.user,
        dismissed_at__isnull=True,
    ).first()
    if not notification:
        return JsonResponse({"error": "Notification not found."}, status=404)
    notification.read_at = timezone.now() if data["read"] else None
    notification.save(update_fields=["read_at"])
    return JsonResponse({
        "notification": _listener_notification_payload(notification),
        "unreadCount": _listener_notification_unread_count(request.user),
    })


@require_POST
def listener_notifications_read_all(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Log in to update your notifications."}, status=401)
    ListenerNotification.objects.filter(
        user=request.user,
        dismissed_at__isnull=True,
        read_at__isnull=True,
    ).update(read_at=timezone.now())
    return JsonResponse({"unreadCount": 0})


@require_POST
def listener_notification_dismiss(request, notification_id):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Log in to update your notifications."}, status=401)
    dismissed = ListenerNotification.objects.filter(
        pk=notification_id,
        user=request.user,
        dismissed_at__isnull=True,
    ).update(dismissed_at=timezone.now())
    if not dismissed:
        return JsonResponse({"error": "Notification not found."}, status=404)
    return JsonResponse({"dismissed": True, "unreadCount": _listener_notification_unread_count(request.user)})


@require_POST
def listener_notifications_clear(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Log in to clear your notifications."}, status=401)
    ListenerNotification.objects.filter(user=request.user, dismissed_at__isnull=True).update(
        dismissed_at=timezone.now()
    )
    return JsonResponse({"cleared": True, "unreadCount": 0})


def _listener_display_name(user):
    name = user.first_name.strip()
    if not name or "@" in name:
        return "Scooobi listener"
    return name


def _listener_activity_rows(user_ids, limit):
    if not user_ids:
        return []
    now = timezone.now()
    rows = ListenerTrackAffinity.objects.filter(
        user_id__in=user_ids,
        user__is_active=True,
        user__profile__share_activity=True,
        user__profile__private_session=False,
        play_count__gt=0,
        last_played_at__gte=now - timedelta(days=30),
        song__creator__status=CreatorProfile.Status.ACTIVE,
        song__review_status=StudioSong.Review.APPROVED,
        song__visibility__in=(StudioSong.Visibility.PUBLIC, StudioSong.Visibility.SCHEDULED),
        song__takedown=False,
        song__audio_file__gt="",
    ).filter(Q(song__publish_at__isnull=True) | Q(song__publish_at__lte=now)).select_related(
        "user", "song", "song__creator"
    ).order_by("-last_played_at")[:limit]
    return [{
        "id": f"{row.user_id}:{row.song_id}",
        "listener": {"id": row.user_id, "displayName": _listener_display_name(row.user)},
        "track": {
            "id": f"b_{row.song_id}",
            "title": row.song.title,
            "artist": row.song.creator.artist_name,
            "artistRouteId": "b-" + re.sub(r"[^a-z0-9]+", "-", row.song.creator.artist_name.lower()).strip("-"),
            "imageId": row.song.cover.url if row.song.cover else (
                row.song.creator.avatar.url if row.song.creator.avatar else None
            ),
            "playedAt": row.last_played_at.isoformat(),
        },
    } for row in rows]


@require_GET
def listener_friend_activity(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Log in to view listener activity."}, status=401)
    follows = ListenerFollow.objects.filter(follower=request.user).select_related("followed", "followed__profile")
    following = [{
        "id": follow.followed_id,
        "displayName": _listener_display_name(follow.followed),
    } for follow in follows if hasattr(follow.followed, "profile")]
    followed_ids = [item["id"] for item in following]
    activity = _listener_activity_rows(followed_ids, 100)

    query = request.GET.get("q", "").strip()
    people = []
    if len(query) >= 2:
        user_model = get_user_model()
        candidates = user_model.objects.filter(
            is_active=True,
            profile__share_activity=True,
            profile__private_session=False,
        ).exclude(pk=request.user.pk).exclude(username__contains="@").filter(
            Q(first_name__icontains=query) | Q(username__icontains=query)
        ).order_by("first_name", "username")[:20]
        following_ids = set(followed_ids)
        people = [{
            "id": person.pk,
            "displayName": _listener_display_name(person),
            "following": person.pk in following_ids,
        } for person in candidates]

    return JsonResponse({"activity": activity, "following": following, "people": people})


@require_GET
def listener_user_profile(request, user_id):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Log in to view listener profiles."}, status=401)
    user = get_user_model().objects.filter(
        pk=user_id,
        is_active=True,
        profile__share_activity=True,
        profile__private_session=False,
    ).select_related("profile").first()
    if not user:
        return JsonResponse({"error": "This listener profile is not available."}, status=404)
    following = ListenerFollow.objects.filter(follower=request.user, followed=user).exists()
    return JsonResponse({
        "user": {"id": user.pk, "displayName": _listener_display_name(user)},
        "following": following,
        "activity": _listener_activity_rows([user.pk], 30) if following else [],
    })


@require_POST
def follow_listener_user(request, user_id):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Log in to follow listeners."}, status=401)
    data = _json_body(request)
    if not isinstance(data, dict) or type(data.get("following")) is not bool:
        return JsonResponse({"error": "Choose whether to follow this listener."}, status=400)
    if request.user.pk == user_id:
        return JsonResponse({"error": "You cannot follow your own account."}, status=400)
    user_model = get_user_model()
    target = user_model.objects.filter(pk=user_id, is_active=True).first()
    if not target:
        return JsonResponse({"error": "Listener not found."}, status=404)
    if data["following"]:
        profile = UserProfile.objects.filter(user=target, share_activity=True, private_session=False).first()
        if not profile:
            return JsonResponse({"error": "This listener is not currently sharing activity."}, status=404)
        ListenerFollow.objects.get_or_create(follower=request.user, followed=target)
    else:
        ListenerFollow.objects.filter(follower=request.user, followed=target).delete()
    return JsonResponse({"following": data["following"]})


@require_GET
def listener_library(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Log in to sync Your Library."}, status=401)

    now = timezone.now()
    public_songs = StudioSong.objects.filter(
        creator__status=CreatorProfile.Status.ACTIVE,
        review_status=StudioSong.Review.APPROVED,
        visibility__in=(StudioSong.Visibility.PUBLIC, StudioSong.Visibility.SCHEDULED),
        takedown=False,
        audio_file__gt="",
    ).filter(Q(publish_at__isnull=True) | Q(publish_at__lte=now)).only("id", "cover")
    albums = ListenerAlbumSave.objects.filter(
        user=request.user,
        album__visibility=StudioAlbum.Visibility.PUBLIC,
        album__creator__status=CreatorProfile.Status.ACTIVE,
        album__songs__in=public_songs,
    ).select_related("album", "album__creator").prefetch_related(Prefetch("album__songs", queryset=public_songs)).distinct()
    artists = CreatorFollow.objects.filter(
        user=request.user, creator__status=CreatorProfile.Status.ACTIVE
    ).select_related("creator")
    likes = ListenerTrackAffinity.objects.filter(
        user=request.user,
        liked=True,
        song__in=public_songs,
    )
    recent_played = ListenerTrackAffinity.objects.filter(
        user=request.user, play_count__gt=0, song__in=public_songs,
    ).select_related("song", "song__creator").order_by("-last_played_at")[:20]
    search_filter = Q(kind=ListenerLibraryActivity.Kind.SEARCH_QUERY) | (
        Q(kind=ListenerLibraryActivity.Kind.SEARCH_SONG, song__in=public_songs)
    ) | (
        Q(kind=ListenerLibraryActivity.Kind.SEARCH_ARTIST, creator__status=CreatorProfile.Status.ACTIVE)
    )
    recent_searches = ListenerLibraryActivity.objects.filter(user=request.user).filter(search_filter).select_related(
        "song", "song__creator", "creator"
    ).order_by("-created_at")[:20]
    recent_videos = ListenerLibraryActivity.objects.filter(
        user=request.user,
        kind=ListenerLibraryActivity.Kind.VIDEO_PLAY,
        song__in=public_songs,
        song__video_file__gt="",
    ).select_related("song", "song__creator").order_by("-created_at")[:20]
    recommendations = get_listener_recommendations(request.user)
    podcast_follows = ListenerPodcastFollow.objects.filter(
        user=request.user,
        show__creator__status=CreatorProfile.Status.ACTIVE,
        show__review_status=PodcastShow.Review.APPROVED,
        show__episodes__review_status=PodcastEpisode.Review.APPROVED,
        show__episodes__audio_file__gt="",
    ).values_list("show_id", flat=True).distinct()
    saved_podcast_episodes = ListenerPodcastEpisodeSave.objects.filter(
        user=request.user,
        episode__show__creator__status=CreatorProfile.Status.ACTIVE,
        episode__show__review_status=PodcastShow.Review.APPROVED,
        episode__review_status=PodcastEpisode.Review.APPROVED,
        episode__audio_file__gt="",
    ).values_list("episode_id", flat=True).distinct()

    def song_entry(song, played_at):
        creator = song.creator
        return {
            "id": f"b_{song.pk}",
            "title": song.title,
            "artist": creator.artist_name,
            "artistRouteId": "b-" + re.sub(r"[^a-z0-9]+", "-", creator.artist_name.lower()).strip("-"),
            "imageId": song.cover.url if song.cover else (creator.avatar.url if creator.avatar else None),
            "createdAt": played_at.isoformat() if played_at else "",
        }

    search_entries = []
    for activity in recent_searches:
        if activity.kind == ListenerLibraryActivity.Kind.SEARCH_QUERY:
            search_entries.append({
                "kind": "query", "id": activity.query, "name": activity.query, "artist": "",
                "artistRouteId": "", "imageId": None, "createdAt": activity.created_at.isoformat(),
            })
        elif activity.kind == ListenerLibraryActivity.Kind.SEARCH_SONG and activity.song_id:
            entry = song_entry(activity.song, activity.created_at)
            search_entries.append({
                "kind": "song", **entry, "name": activity.song.title,
                "query": activity.query,
            })
        elif activity.kind == ListenerLibraryActivity.Kind.SEARCH_ARTIST and activity.creator_id:
            creator = activity.creator
            search_entries.append({
                "kind": "artist", "id": "b-" + re.sub(r"[^a-z0-9]+", "-", creator.artist_name.lower()).strip("-"),
                "name": creator.artist_name, "artist": creator.artist_name, "artistRouteId": "",
                "imageId": creator.avatar.url if creator.avatar else None, "query": activity.query,
                "createdAt": activity.created_at.isoformat(),
            })

    return JsonResponse({
        "artists": [{
            "id": artist.creator_id,
            "routeId": "b-" + re.sub(r"[^a-z0-9]+", "-", artist.creator.artist_name.lower()),
            "name": artist.creator.artist_name,
            "imageId": artist.creator.avatar.url if artist.creator.avatar else None,
            "createdAt": artist.created_at.isoformat(),
        } for artist in artists],
        "albums": [{
            "id": str(saved.album_id),
            "routeId": "b-" + str(saved.album_id),
            "name": saved.album.title,
            "artist": saved.album.creator.artist_name,
            "artistRouteId": "b-" + re.sub(r"[^a-z0-9]+", "-", saved.album.creator.artist_name.lower()),
            "imageId": saved.album.cover.url if saved.album.cover else next(
                (song.cover.url for song in saved.album.songs.all() if song.cover), None
            ),
            "createdAt": saved.created_at.isoformat(),
        } for saved in albums],
        "followedPodcastIds": [str(show_id) for show_id in podcast_follows],
        "savedPodcastEpisodeIds": [str(episode_id) for episode_id in saved_podcast_episodes],
        "likedTrackIds": [f"b_{song_id}" for song_id in likes.values_list("song_id", flat=True)],
        "recentlyPlayed": [{
            **song_entry(row.song, row.last_played_at),
            "playCount": row.play_count,
        } for row in recent_played],
        "recentSearches": search_entries,
        "recentVideos": [{
            **song_entry(row.song, row.created_at),
            "videoId": f"bv_{row.song_id}",
            "playCount": row.play_count,
        } for row in recent_videos],
        "recommendations": recommendations,
    })


@require_POST
def record_listener_search(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Log in to save recent searches."}, status=401)
    data = _json_body(request)
    if not isinstance(data, dict):
        return JsonResponse({"error": "Invalid recent search."}, status=400)
    kind = data.get("kind")
    query = str(data.get("query", "")).strip()[:120]
    if kind not in ("query", "song", "artist") or not query:
        return JsonResponse({"error": "Enter a search and choose a valid result type."}, status=400)

    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if profile.private_session:
        return JsonResponse({"recorded": False, "privateSession": True})

    song = None
    creator = None
    if kind == "song":
        try:
            song_id = uuid.UUID(str(data.get("targetId", "")))
        except (TypeError, ValueError, AttributeError):
            return JsonResponse({"error": "Choose a valid song result."}, status=400)
        song = StudioSong.objects.filter(
            pk=song_id,
            creator__status=CreatorProfile.Status.ACTIVE,
            review_status=StudioSong.Review.APPROVED,
            visibility__in=(StudioSong.Visibility.PUBLIC, StudioSong.Visibility.SCHEDULED),
            takedown=False,
            audio_file__gt="",
        ).filter(Q(publish_at__isnull=True) | Q(publish_at__lte=timezone.now())).first()
        if not song:
            return JsonResponse({"error": "This song is not available in the listener catalog."}, status=404)
        activity_kind = ListenerLibraryActivity.Kind.SEARCH_SONG
    elif kind == "artist":
        try:
            creator_id = int(data.get("targetId"))
        except (TypeError, ValueError):
            return JsonResponse({"error": "Choose a valid artist result."}, status=400)
        creator = CreatorProfile.objects.filter(pk=creator_id, status=CreatorProfile.Status.ACTIVE).first()
        if not creator:
            return JsonResponse({"error": "This artist is not available in the listener catalog."}, status=404)
        activity_kind = ListenerLibraryActivity.Kind.SEARCH_ARTIST
    else:
        activity_kind = ListenerLibraryActivity.Kind.SEARCH_QUERY

    now = timezone.now()
    filters = {"user": request.user, "kind": activity_kind, "query": query, "song": song, "creator": creator}
    with transaction.atomic():
        existing = ListenerLibraryActivity.objects.filter(
            **filters, created_at__gte=now - timedelta(seconds=30)
        ).first()
        if existing:
            existing.created_at = now
            existing.save(update_fields=["created_at"])
        else:
            ListenerLibraryActivity.objects.create(**filters, created_at=now)
        old_ids = list(
            ListenerLibraryActivity.objects.filter(
                user=request.user,
                kind__in=(
                    ListenerLibraryActivity.Kind.SEARCH_QUERY,
                    ListenerLibraryActivity.Kind.SEARCH_SONG,
                    ListenerLibraryActivity.Kind.SEARCH_ARTIST,
                ),
            ).order_by("-created_at").values_list("pk", flat=True)[50:]
        )
        if old_ids:
            ListenerLibraryActivity.objects.filter(pk__in=old_ids).delete()
    return JsonResponse({"recorded": True, "privateSession": False})


@require_POST
def clear_listener_searches(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Log in to clear recent searches."}, status=401)
    ListenerLibraryActivity.objects.filter(
        user=request.user,
        kind__in=(
            ListenerLibraryActivity.Kind.SEARCH_QUERY,
            ListenerLibraryActivity.Kind.SEARCH_SONG,
            ListenerLibraryActivity.Kind.SEARCH_ARTIST,
        ),
    ).delete()
    return JsonResponse({"cleared": True})


@require_POST
def record_listener_video_play(request, song_id):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Log in to save recently played videos."}, status=401)
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if profile.private_session:
        return JsonResponse({"recorded": False, "privateSession": True})

    song = StudioSong.objects.filter(
        pk=song_id,
        creator__status=CreatorProfile.Status.ACTIVE,
        review_status=StudioSong.Review.APPROVED,
        visibility__in=(StudioSong.Visibility.PUBLIC, StudioSong.Visibility.SCHEDULED),
        takedown=False,
        audio_file__gt="",
        video_file__gt="",
    ).filter(Q(publish_at__isnull=True) | Q(publish_at__lte=timezone.now())).first()
    if not song:
        return JsonResponse({"error": "This video is not available in the listener catalog."}, status=404)

    now = timezone.now()
    with transaction.atomic():
        activity, created = ListenerLibraryActivity.objects.get_or_create(
            user=request.user,
            kind=ListenerLibraryActivity.Kind.VIDEO_PLAY,
            song=song,
            defaults={"play_count": 1, "created_at": now},
        )
        if not created:
            ListenerLibraryActivity.objects.filter(pk=activity.pk).update(
                play_count=F("play_count") + 1,
                created_at=now,
            )
    return JsonResponse({"recorded": True, "privateSession": False})


@require_POST
def save_listener_album(request, album_id):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Log in to save albums to Your Library."}, status=401)
    data = _json_body(request)
    if not isinstance(data, dict) or not isinstance(data.get("saved"), bool):
        return JsonResponse({"error": "Choose whether to save this album."}, status=400)
    if data["saved"]:
        now = timezone.now()
        album = StudioAlbum.objects.filter(
            pk=album_id,
            visibility=StudioAlbum.Visibility.PUBLIC,
            creator__status=CreatorProfile.Status.ACTIVE,
            songs__review_status=StudioSong.Review.APPROVED,
            songs__visibility__in=(StudioSong.Visibility.PUBLIC, StudioSong.Visibility.SCHEDULED),
            songs__takedown=False,
            songs__audio_file__gt="",
        ).filter(Q(songs__publish_at__isnull=True) | Q(songs__publish_at__lte=now)).distinct().first()
        if not album:
            return JsonResponse({"error": "This album is not available in the listener catalog."}, status=404)
        ListenerAlbumSave.objects.get_or_create(user=request.user, album=album)
    else:
        ListenerAlbumSave.objects.filter(user=request.user, album_id=album_id).delete()
    return JsonResponse({"saved": data["saved"]})


@require_GET
def listener_public_playlists(request):
    rows = ListenerPlaylist.objects.filter(
        visibility=ListenerPlaylist.Visibility.PUBLIC,
        is_deleted=False,
        cover__gt="",
    ).exclude(kind=ListenerPlaylist.Kind.FOLDER).select_related("owner").prefetch_related("entries")[:300]
    return JsonResponse({"playlists": [_playlist_payload(p,
        can_edit=request.user.is_authenticated and _playlist_can_edit(p, request.user),
        can_delete=request.user.is_authenticated and p.owner_id == request.user.pk)
        for p in rows]})


@require_GET
def listener_recommended_playlists(request):
    user = request.user if request.user.is_authenticated else None
    recommendations = get_recommended_public_playlists(user)
    return JsonResponse({
        "playlists": [
            _playlist_payload(
                playlist,
                can_edit=user is not None and _playlist_can_edit(playlist, user),
                can_delete=user is not None and playlist.owner_id == user.pk,
            )
            for playlist in recommendations["playlists"]
        ],
        "personalized": recommendations["personalized"],
    })


@require_POST
def listener_playlist_create(request):
    if not request.user.is_authenticated: return JsonResponse({"error": "Log in to save playlists to your account."}, status=401)
    data = _json_body(request)
    if not isinstance(data, dict): return JsonResponse({"error": "Invalid playlist details."}, status=400)
    allowed = {choice for choice, _ in ListenerPlaylist.Kind.choices}
    kind = str(data.get("kind", ListenerPlaylist.Kind.PLAYLIST))
    name = str(data.get("name", "")).strip()
    desc = str(data.get("desc", "")).strip()
    if kind not in allowed: return JsonResponse({"error": "Choose a valid playlist type."}, status=400)
    if not name or len(name) > 100: return JsonResponse({"error": "Enter a name up to 100 characters."}, status=400)
    if len(desc) > 500: return JsonResponse({"error": "Descriptions can be up to 500 characters."}, status=400)
    client_id = str(data.get("client_id", "")).strip()[:80]
    existing = ListenerPlaylist.objects.filter(owner=request.user, client_id=client_id).first() if client_id else None
    if existing: return JsonResponse({"playlist": _playlist_payload(existing, can_edit=True, can_delete=True)})
    folder = None
    folder_id = data.get("folder_id")
    if folder_id:
        try: folder_id = uuid.UUID(str(folder_id))
        except (TypeError, ValueError, AttributeError): return JsonResponse({"error": "Choose a folder in your library."}, status=400)
        folder = ListenerPlaylist.objects.filter(pk=folder_id, owner=request.user, kind=ListenerPlaylist.Kind.FOLDER, is_deleted=False).first()
        if not folder: return JsonResponse({"error": "Choose a folder in your library."}, status=400)
    requested_public = bool(data.get("public", False))
    if requested_public and kind in (ListenerPlaylist.Kind.PLAYLIST, ListenerPlaylist.Kind.MIXED):
        return JsonResponse({"error": "Add a cover photo before submitting a public playlist."}, status=400)
    visibility = ListenerPlaylist.Visibility.PENDING if requested_public and kind in (ListenerPlaylist.Kind.PLAYLIST, ListenerPlaylist.Kind.MIXED) else ListenerPlaylist.Visibility.PRIVATE
    try:
        with transaction.atomic():
            playlist = ListenerPlaylist.objects.create(owner=request.user, client_id=client_id, name=name, description=desc,
                kind=kind, visibility=visibility, color=str(data.get("color", "#7c3aed"))[:16], folder=folder,
                crossfade_seconds=5 if kind == ListenerPlaylist.Kind.MIXED else 0)
            PlaylistCollaborator.objects.create(playlist=playlist, user=request.user, role=PlaylistCollaborator.Role.OWNER)
            if "track_ids" in data: _save_playlist_entries(playlist, data["track_ids"])
            if kind == ListenerPlaylist.Kind.BLEND:
                PlaylistInvite.objects.create(playlist=playlist, created_by=request.user)
    except ValueError as exc: return JsonResponse({"error": str(exc)}, status=400)
    _activity("playlist.created", f"{request.user.get_username()} created {playlist.name}", request.user, playlist,
        {"kind": kind, "visibility": visibility})
    return JsonResponse({"playlist": _playlist_payload(playlist, can_edit=True, can_delete=True)}, status=201)


@require_GET
def listener_playlist_detail(request, playlist_id):
    playlist = ListenerPlaylist.objects.filter(pk=playlist_id, is_deleted=False).first()
    if not playlist: return JsonResponse({"error": "Playlist not found."}, status=404)
    can_edit = request.user.is_authenticated and _playlist_can_edit(playlist, request.user)
    if not can_edit and (
        playlist.visibility != ListenerPlaylist.Visibility.PUBLIC or not playlist.cover
    ):
        return JsonResponse({"error": "This playlist is private or awaiting review."}, status=404)
    return JsonResponse({"playlist": _playlist_payload(playlist, can_edit=can_edit,
        can_delete=request.user.is_authenticated and playlist.owner_id == request.user.pk)})


@require_POST
def listener_playlist_update(request, playlist_id):
    if not request.user.is_authenticated: return JsonResponse({"error": "Log in to edit this playlist."}, status=401)
    playlist = ListenerPlaylist.objects.filter(pk=playlist_id, is_deleted=False).first()
    if not playlist or not _playlist_can_edit(playlist, request.user): return JsonResponse({"error": "Playlist not found."}, status=404)
    data = _json_body(request)
    if not isinstance(data, dict): return JsonResponse({"error": "Invalid playlist update."}, status=400)
    if "name" in data:
        name = str(data["name"]).strip()
        if not name or len(name) > 100: return JsonResponse({"error": "Enter a name up to 100 characters."}, status=400)
        playlist.name = name
    if "desc" in data:
        desc = str(data["desc"]).strip()
        if len(desc) > 500: return JsonResponse({"error": "Descriptions can be up to 500 characters."}, status=400)
        playlist.description = desc
    if "color" in data: playlist.color = str(data["color"])[:16]
    if "crossfade_seconds" in data:
        try: crossfade = int(data["crossfade_seconds"])
        except (TypeError, ValueError): return JsonResponse({"error": "Choose a valid transition length."}, status=400)
        if crossfade < 0 or crossfade > 12: return JsonResponse({"error": "Transition length must be between 0 and 12 seconds."}, status=400)
        playlist.crossfade_seconds = crossfade
    if "folder_id" in data:
        folder_id = data["folder_id"]
        if folder_id:
            try: folder_id = uuid.UUID(str(folder_id))
            except (TypeError, ValueError, AttributeError): return JsonResponse({"error": "Choose a valid folder."}, status=400)
            folder = ListenerPlaylist.objects.filter(pk=folder_id, owner=request.user, kind=ListenerPlaylist.Kind.FOLDER, is_deleted=False).first()
            if not folder or folder.pk == playlist.pk: return JsonResponse({"error": "Choose a valid folder."}, status=400)
            playlist.folder = folder
        else: playlist.folder = None
    if "public" in data:
        if not isinstance(data["public"], bool): return JsonResponse({"error": "Visibility must be true or false."}, status=400)
        if data["public"] and playlist.kind not in (ListenerPlaylist.Kind.PLAYLIST, ListenerPlaylist.Kind.MIXED):
            return JsonResponse({"error": "Only playlists and mixed playlists can be submitted for public listing."}, status=400)
        if data["public"] and not playlist.cover:
            return JsonResponse({"error": "Add a cover photo before submitting a public playlist."}, status=400)
        playlist.visibility = ListenerPlaylist.Visibility.PENDING if data["public"] else ListenerPlaylist.Visibility.PRIVATE
        playlist.review_note = ""
    if "track_ids" in data:
        try: _save_playlist_entries(playlist, data["track_ids"])
        except ValueError as exc: return JsonResponse({"error": str(exc)}, status=400)
    playlist.save()
    _activity("playlist.updated", f"{request.user.get_username()} updated {playlist.name}", request.user, playlist)
    return JsonResponse({"playlist": _playlist_payload(playlist, can_edit=True, can_delete=playlist.owner_id == request.user.pk)})


@require_POST
def listener_playlist_cover(request, playlist_id):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Log in to edit this playlist."}, status=401)
    playlist = ListenerPlaylist.objects.filter(pk=playlist_id, is_deleted=False).select_related("owner").first()
    if not playlist or not _playlist_can_edit(playlist, request.user):
        return JsonResponse({"error": "Playlist not found."}, status=404)

    remove = request.POST.get("remove") == "1"
    if remove:
        if playlist.visibility in (ListenerPlaylist.Visibility.PENDING, ListenerPlaylist.Visibility.PUBLIC):
            return JsonResponse({"error": "Public playlists must keep a cover photo. Make it private before removing the cover."}, status=400)
        old_cover = playlist.cover
        playlist.cover = ""
        playlist.save(update_fields=["cover", "updated_at"])
        if old_cover:
            old_cover.delete(save=False)
    else:
        media = request.FILES.get("cover")
        if not media or not (media.content_type or "").startswith("image/"):
            return JsonResponse({"error": "Choose an image file for the playlist cover."}, status=400)
        platform_limit = PlatformSettings.current().max_upload_mb * 1024 * 1024
        limit = min(8 * 1024 * 1024, platform_limit)
        if media.size > limit:
            return JsonResponse({"error": "Playlist cover images must be 8 MB or smaller."}, status=413)
        old_cover = playlist.cover
        playlist.cover = media
        playlist.save(update_fields=["cover", "updated_at"])
        if old_cover:
            old_cover.delete(save=False)

    _activity("playlist.cover_updated", f"{request.user.get_username()} updated the cover for {playlist.name}",
        request.user, playlist, {"removed": remove})
    return JsonResponse({"playlist": _playlist_payload(playlist, can_edit=True, can_delete=playlist.owner_id == request.user.pk)})


@require_POST
def listener_playlist_delete(request, playlist_id):
    if not request.user.is_authenticated: return JsonResponse({"error": "Log in to remove this playlist."}, status=401)
    playlist = ListenerPlaylist.objects.filter(pk=playlist_id, owner=request.user, is_deleted=False).first()
    if not playlist: return JsonResponse({"error": "Playlist not found."}, status=404)
    playlist.is_deleted = True
    playlist.save(update_fields=["is_deleted", "updated_at"])
    _activity("playlist.deleted", f"{request.user.get_username()} deleted {playlist.name}", request.user, playlist)
    return JsonResponse({"deleted": True})


@require_POST
def listener_playlist_restore(request, playlist_id):
    if not request.user.is_authenticated: return JsonResponse({"error": "Log in to restore playlists."}, status=401)
    playlist = ListenerPlaylist.objects.filter(pk=playlist_id, owner=request.user, is_deleted=True).first()
    if not playlist: return JsonResponse({"error": "Deleted playlist not found."}, status=404)
    playlist.is_deleted = False
    playlist.save(update_fields=["is_deleted", "updated_at"])
    return JsonResponse({"playlist": _playlist_payload(playlist, can_edit=True, can_delete=True)})


@require_POST
def listener_playlist_purge(request, playlist_id):
    if not request.user.is_authenticated: return JsonResponse({"error": "Log in to permanently delete playlists."}, status=401)
    playlist = ListenerPlaylist.objects.filter(pk=playlist_id, owner=request.user, is_deleted=True).first()
    if not playlist: return JsonResponse({"error": "Deleted playlist not found."}, status=404)
    playlist.delete()
    return JsonResponse({"deleted": True, "permanent": True})


@require_POST
def listener_blend_invite(request, playlist_id):
    if not request.user.is_authenticated: return JsonResponse({"error": "Log in to invite collaborators."}, status=401)
    playlist = ListenerPlaylist.objects.filter(pk=playlist_id, kind=ListenerPlaylist.Kind.BLEND, owner=request.user, is_deleted=False).first()
    if not playlist: return JsonResponse({"error": "Blend not found."}, status=404)
    invite = playlist.invites.filter(active=True).order_by("-created_at").first()
    if not invite or (invite.expires_at and invite.expires_at <= timezone.now()) or invite.use_count >= invite.max_uses:
        invite = PlaylistInvite.objects.create(playlist=playlist, created_by=request.user)
    return JsonResponse({"token": str(invite.token), "max_uses": invite.max_uses,
        "use_count": invite.use_count, "playlist": _playlist_payload(playlist, can_edit=True, can_delete=True)})


@require_GET
def listener_blend_invite_detail(request, token):
    invite = PlaylistInvite.objects.filter(token=token, active=True, playlist__kind=ListenerPlaylist.Kind.BLEND,
        playlist__is_deleted=False).select_related("playlist", "created_by").first()
    if not invite or (invite.expires_at and invite.expires_at <= timezone.now()) or invite.use_count >= invite.max_uses:
        return JsonResponse({"error": "This Blend invitation is no longer available."}, status=404)
    return JsonResponse({"invite": {"token": str(invite.token), "playlist": _playlist_payload(invite.playlist),
        "created_by": invite.created_by.first_name or invite.created_by.get_username()}})


def _refresh_blend_tracks(playlist):
    member_ids = list(playlist.collaborators.values_list("user_id", flat=True))
    streams = []
    for member_id in member_ids:
        member_tracks = list(ListenerPlaylistEntry.objects.filter(playlist__owner_id=member_id,
            playlist__visibility=ListenerPlaylist.Visibility.PUBLIC, playlist__is_deleted=False)
            .exclude(playlist__kind=ListenerPlaylist.Kind.FOLDER).order_by("playlist__updated_at", "position")
            .values_list("track_id", flat=True))
        streams.append(member_tracks)
    combined = []
    seen = set()
    for index in range(max((len(stream) for stream in streams), default=0)):
        for stream in streams:
            if index < len(stream) and stream[index] not in seen:
                seen.add(stream[index]); combined.append(stream[index])
    _save_playlist_entries(playlist, combined[:2000])
    playlist.save(update_fields=["updated_at"])


@require_POST
def listener_blend_join(request, token):
    if not request.user.is_authenticated: return JsonResponse({"error": "Log in before joining a Blend."}, status=401)
    with transaction.atomic():
        invite = PlaylistInvite.objects.select_for_update().filter(token=token, active=True,
            playlist__kind=ListenerPlaylist.Kind.BLEND, playlist__is_deleted=False).select_related("playlist").first()
        if not invite or (invite.expires_at and invite.expires_at <= timezone.now()) or invite.use_count >= invite.max_uses:
            return JsonResponse({"error": "This Blend invitation is no longer available."}, status=404)
        if invite.playlist.owner_id == request.user.pk:
            return JsonResponse({"playlist": _playlist_payload(invite.playlist, can_edit=True, can_delete=True), "joined": True})
        current = invite.playlist.collaborators.count()
        if current >= 10 and not invite.playlist.collaborators.filter(user=request.user).exists():
            return JsonResponse({"error": "A Blend can have up to 10 people."}, status=400)
        _, created = PlaylistCollaborator.objects.get_or_create(playlist=invite.playlist, user=request.user,
            defaults={"role": PlaylistCollaborator.Role.EDITOR})
        if created: invite.use_count += 1; invite.save(update_fields=["use_count"])
        _refresh_blend_tracks(invite.playlist)
    return JsonResponse({"playlist": _playlist_payload(invite.playlist, can_edit=True,
        can_delete=invite.playlist.owner_id == request.user.pk), "joined": True})


@require_POST
def login_view(request):
    data = _json_body(request)
    if not isinstance(data, dict):
        return JsonResponse({"error": "Invalid request body."}, status=400)
    identifier = str(data.get("identifier", "")).strip()
    password = data.get("password", "")
    if not identifier or not isinstance(password, str) or not password:
        return JsonResponse({"error": "Enter your email or username and password."}, status=400)

    User = get_user_model()
    user_record = User.objects.filter(Q(email__iexact=identifier) | Q(**{f"{User.USERNAME_FIELD}__iexact": identifier})).first()
    user = authenticate(request, username=user_record.get_username(), password=password) if user_record else None
    if user is None:
        return JsonResponse({"error": "Email/username or password is incorrect."}, status=401)

    request.session.pop("scooobi_admin_active", None)
    auth_login(request, user)
    if not data.get("remember_me", True):
        request.session.set_expiry(0)
    _activity("auth.login",f"{user.get_username()} signed in",user,user)
    return JsonResponse({"authenticated": True, "user": _user_payload(user)})


@require_POST
def register(request):
    data = _json_body(request)
    if not isinstance(data, dict):
        return JsonResponse({"error": "Invalid request body."}, status=400)

    email = str(data.get("email", "")).strip().lower()
    display_name = str(data.get("display_name", "")).strip()
    password = data.get("password", "")
    date_of_birth = data.get("date_of_birth")
    country = str(data.get("country", "")).strip()
    bio = str(data.get("bio", "")).strip()
    try:
        validate_email(email)
    except ValidationError:
        return JsonResponse({"error": "Enter a valid email address."}, status=400)
    if not display_name:
        return JsonResponse({"error": "Enter a display name."}, status=400)
    if not isinstance(password, str):
        return JsonResponse({"error": "Enter a valid password."}, status=400)
    try:
        dob = date.fromisoformat(date_of_birth) if date_of_birth else None
    except (TypeError, ValueError):
        return JsonResponse({"error": "Enter a valid date of birth."}, status=400)
    if dob:
        today = date.today()
        try:
            minimum_birth_date = today.replace(year=today.year - 13)
        except ValueError:
            minimum_birth_date = today.replace(month=2, day=28, year=today.year - 13)
        if dob > minimum_birth_date:
            return JsonResponse({"error": "You must be at least 13."}, status=400)

    User = get_user_model()
    if User.objects.filter(Q(email__iexact=email) | Q(**{f"{User.USERNAME_FIELD}__iexact": email})).exists():
        return JsonResponse({"error": "An account with this email already exists."}, status=409)
    candidate = User(username=email, email=email, first_name=display_name[:150])
    try:
        validate_password(password, user=candidate)
    except ValidationError as exc:
        return JsonResponse({"error": " ".join(exc.messages)}, status=400)

    with transaction.atomic():
        candidate.set_password(password)
        candidate.save()
        UserProfile.objects.create(user=candidate, date_of_birth=dob, country=country[:80], bio=bio[:500])
    request.session.pop("scooobi_admin_active", None)
    auth_login(request, candidate, backend="django.contrib.auth.backends.ModelBackend")
    _activity("auth.registration",f"{candidate.get_username()} created an account",candidate,candidate)
    return JsonResponse({"authenticated": True, "user": _user_payload(candidate)}, status=201)


@require_POST
def logout_view(request):
    user=request.user if request.user.is_authenticated else None
    if user: _activity("auth.logout",f"{user.get_username()} signed out",user,user)
    auth_logout(request)
    return JsonResponse({"authenticated": False, "user": None})


@require_POST
def update_profile(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Log in to update your profile."}, status=401)
    data = _json_body(request)
    if not isinstance(data, dict):
        return JsonResponse({"error": "Invalid request body."}, status=400)
    display_name = str(data.get("display_name", "")).strip()
    if not display_name:
        return JsonResponse({"error": "Enter a display name."}, status=400)
    request.user.first_name = display_name[:150]
    request.user.save(update_fields=["first_name"])
    _activity("auth.profile_updated",f"{request.user.get_username()} updated their account profile",request.user,request.user)
    return JsonResponse({"authenticated": True, "user": _user_payload(request.user)})


def _account_payload(user):
    profile, _ = UserProfile.objects.get_or_create(user=user)
    subscription, _ = AccountSubscription.objects.get_or_create(user=user)
    try: creator = user.creator_profile
    except CreatorProfile.DoesNotExist: creator = None
    if creator and creator.status == CreatorProfile.Status.ACTIVE and profile.account_type != UserProfile.AccountType.CREATOR:
        profile.account_type = UserProfile.AccountType.CREATOR
        profile.save(update_fields=["account_type"])
    if creator and creator.status == CreatorProfile.Status.ACTIVE:
        _ensure_creator_premium(subscription)
    plan = SubscriptionPlan.objects.filter(name=subscription.plan_name, active=True).first()
    entitlements = plan.entitlements if plan else FREE_ENTITLEMENTS
    return {"profile": {"display_name": user.first_name or user.get_username(), "email": user.email,
            "username": user.get_username(), "date_of_birth": profile.date_of_birth.isoformat() if profile.date_of_birth else "",
            "country": profile.country, "bio": profile.bio},
        "preferences": {"private_session": profile.private_session, "share_activity": profile.share_activity,
            "email_news": profile.email_news, "email_recommendations": profile.email_recommendations,
            "release_notifications": profile.release_notifications, "autoplay": profile.autoplay,
            "allow_explicit": profile.allow_explicit, "fade_duration": profile.fade_duration},
        "account_type": profile.account_type, "creator_status": creator.status if creator else None,
        "plan": subscription.plan_name, "plan_code": plan.code if plan else "",
        "plan_expires_at": subscription.expires_at.isoformat() if subscription.expires_at else None,
        "entitlements": entitlements}


FREE_ENTITLEMENTS = {
    "adFree": False,
    "offlineDownloads": False,
    "videos": False,
    "accounts": 1,
    "duoMix": False,
    "familyMix": False,
    "parentalControls": False,
}


@require_GET
def account_snapshot(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Log in to view account settings."}, status=401)
    return JsonResponse(_account_payload(request.user))


@require_POST
def account_profile_update(request):
    if not request.user.is_authenticated: return JsonResponse({"error": "Log in to update your profile."}, status=401)
    data = _json_body(request)
    if not isinstance(data, dict): return JsonResponse({"error": "Invalid request body."}, status=400)
    name = str(data.get("display_name", "")).strip()
    country = str(data.get("country", "")).strip()
    bio = str(data.get("bio", "")).strip()
    raw_dob = str(data.get("date_of_birth", "")).strip()
    if not name: return JsonResponse({"error": "Enter a display name."}, status=400)
    if len(name) > 150 or len(country) > 80 or len(bio) > 500: return JsonResponse({"error": "One or more profile fields are too long."}, status=400)
    try: dob = date.fromisoformat(raw_dob) if raw_dob else None
    except ValueError: return JsonResponse({"error": "Enter a valid date of birth."}, status=400)
    if dob:
        today = date.today()
        try: minimum = today.replace(year=today.year - 13)
        except ValueError: minimum = today.replace(month=2, day=28, year=today.year - 13)
        if dob > minimum: return JsonResponse({"error": "You must be at least 13."}, status=400)
        if dob < date(1900, 1, 1): return JsonResponse({"error": "Enter a valid date of birth."}, status=400)
    user = request.user
    user.first_name = name
    user.save(update_fields=["first_name"])
    profile, _ = UserProfile.objects.get_or_create(user=user)
    profile.date_of_birth, profile.country, profile.bio = dob, country, bio
    profile.save(update_fields=["date_of_birth", "country", "bio"])
    _activity("auth.profile_updated", f"{user.get_username()} updated their account profile", user, user)
    return JsonResponse(_account_payload(user))


@require_POST
def account_preferences_update(request):
    if not request.user.is_authenticated: return JsonResponse({"error": "Log in to update preferences."}, status=401)
    data = _json_body(request)
    if not isinstance(data, dict): return JsonResponse({"error": "Invalid request body."}, status=400)
    fields = {"private_session": "private_session", "share_activity": "share_activity",
        "email_news": "email_news", "email_recommendations": "email_recommendations",
        "release_notifications": "release_notifications", "autoplay": "autoplay",
        "allow_explicit": "allow_explicit", "fade_duration": "fade_duration"}
    if not data or any(key not in fields for key in data):
        return JsonResponse({"error": "Choose a valid account preference."}, status=400)
    for key, value in data.items():
        if key == "fade_duration":
            if type(value) is not int or not 0 <= value <= 12:
                return JsonResponse({"error": "Fade duration must be between 0 and 12 seconds."}, status=400)
        elif type(value) is not bool:
            return JsonResponse({"error": "Choose a valid account preference."}, status=400)
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    for key, value in data.items(): setattr(profile, fields[key], value)
    profile.save(update_fields=[fields[key] for key in data])
    return JsonResponse(_account_payload(request.user))


@require_POST
def account_type_update(request):
    if not request.user.is_authenticated: return JsonResponse({"error": "Log in to change account type."}, status=401)
    data = _json_body(request)
    kind = data.get("account_type") if isinstance(data, dict) else None
    if kind not in (UserProfile.AccountType.LISTENER, UserProfile.AccountType.CREATOR):
        return JsonResponse({"error": "Choose Listener or Creator."}, status=400)
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if kind == UserProfile.AccountType.CREATOR:
        try: creator = request.user.creator_profile
        except CreatorProfile.DoesNotExist: creator = None
        if not creator or creator.status != CreatorProfile.Status.ACTIVE:
            return JsonResponse({"error": "Subscribe to Creator Studio before switching to a Creator account."}, status=403)
    profile.account_type = kind
    profile.save(update_fields=["account_type"])
    return JsonResponse(_account_payload(request.user))


@require_POST
def account_password_update(request):
    if not request.user.is_authenticated: return JsonResponse({"error": "Log in to change your password."}, status=401)
    data = _json_body(request)
    current = data.get("current_password", "") if isinstance(data, dict) else ""
    new = data.get("new_password", "") if isinstance(data, dict) else ""
    if not isinstance(current, str) or not isinstance(new, str) or not current or not new:
        return JsonResponse({"error": "Enter your current and new passwords."}, status=400)
    if not check_password(current, request.user.password): return JsonResponse({"error": "Your current password is incorrect."}, status=400)
    try: validate_password(new, user=request.user)
    except ValidationError as exc: return JsonResponse({"error": " ".join(exc.messages)}, status=400)
    request.user.set_password(new)
    request.user.save(update_fields=["password"])
    update_session_auth_hash(request, request.user)
    _activity("auth.password_changed", f"{request.user.get_username()} changed their password", request.user, request.user)
    return JsonResponse({"success": True})


@require_POST
def redeem_account_code(request):
    if not request.user.is_authenticated: return JsonResponse({"error": "Log in to redeem a code."}, status=401)
    data = _json_body(request)
    code_text = str(data.get("code", "")).strip().upper() if isinstance(data, dict) else ""
    if not code_text: return JsonResponse({"error": "Enter a redemption code."}, status=400)
    with transaction.atomic():
        code = RedeemCode.objects.select_for_update().filter(code=code_text, enabled=True).first()
        now = timezone.now()
        if not code or (code.starts_at and code.starts_at > now) or (code.expires_at and code.expires_at <= now):
            return JsonResponse({"error": "That code is invalid or has expired."}, status=400)
        if RedeemCodeUse.objects.filter(code=code, user=request.user).exists():
            return JsonResponse({"error": "This code has already been redeemed on your account."}, status=409)
        if code.uses.count() >= code.max_redemptions:
            return JsonResponse({"error": "That code has already been fully redeemed."}, status=409)
        use = RedeemCodeUse.objects.create(code=code, user=request.user)
        subscription, _ = AccountSubscription.objects.get_or_create(user=request.user)
        base = subscription.expires_at if subscription.expires_at and subscription.expires_at > now else now
        subscription.plan_name = code.plan_name
        subscription.expires_at = base + timedelta(days=code.duration_days)
        subscription.save(update_fields=["plan_name", "expires_at", "updated_at"])
        _activity("account.code_redeemed", f"{request.user.get_username()} redeemed a plan code", request.user, use,
            {"plan": code.plan_name, "duration_days": code.duration_days})
    return JsonResponse({"message": f"{code.plan_name} is now active on your account.", **_account_payload(request.user)})


@require_GET
def billing_plans(request):
    plans = SubscriptionPlan.objects.filter(active=True)
    return JsonResponse({"plans": [{"id": p.code, "name": p.name, "amount": p.amount,
        "currency": p.currency, "period_days": p.period_days,
        "period": "month" if p.period_days == 30 else "2 months" if p.period_days == 60 else f"{p.period_days} days",
        "features": p.features, "entitlements": p.entitlements} for p in plans]})


@require_GET
def active_ad_campaigns(request):
    today = timezone.localdate()
    campaigns = []
    for record in AdminManagedRecord.objects.filter(category="ads").order_by("-updated_at"):
        data = record.data
        if data.get("status") != "active":
            continue
        try:
            start = date.fromisoformat(str(data["start"]))
            end = date.fromisoformat(str(data["end"]))
        except (KeyError, TypeError, ValueError):
            continue
        if not start <= today <= end:
            continue
        campaigns.append({
            "id": record.record_id,
            "title": str(data.get("title", "")),
            "advertiser": str(data.get("advertiser", "")),
            "body": str(data.get("body", "")),
            "audioUrl": str(data.get("audioUrl", "")),
            "imageUrl": str(data.get("imageUrl", "")),
            "destinationUrl": str(data.get("destinationUrl", "")),
            "intervalTracks": int(data.get("intervalTracks", 3)),
        })
    return JsonResponse({"campaigns": campaigns})


def _promotion_quote(plan, code_text):
    if not code_text:
        return {"code": "", "discount": 0, "amount": plan.amount}
    code = PromotionCode.objects.filter(code=code_text.upper(), active=True).first()
    now = timezone.now()
    if not code or (code.starts_at and code.starts_at > now) or (code.expires_at and code.expires_at <= now):
        return None
    uses = SubscriptionPayment.objects.filter(
        promotion_code=code,
        status__in=(SubscriptionPayment.Status.PENDING, SubscriptionPayment.Status.SUCCESS),
    ).count()
    if uses >= code.max_redemptions:
        return None
    discount = (plan.amount * code.discount_percent) // 100
    if plan.amount - discount < 1:
        return None
    return {"code": code.code, "discount": discount, "amount": plan.amount - discount}


@require_GET
def billing_quote(request):
    plan = SubscriptionPlan.objects.filter(code=request.GET.get("plan", ""), active=True).first()
    if not plan:
        return JsonResponse({"error": "Choose an available plan."}, status=404)
    quote = _promotion_quote(plan, request.GET.get("code", "").strip())
    if quote is None:
        return JsonResponse({"error": "That promotion code is invalid, expired, or fully redeemed."}, status=400)
    return JsonResponse({
        "plan": plan.code,
        "currency": plan.currency,
        "subtotal": plan.amount,
        "discount": quote["discount"],
        "amount": quote["amount"],
        "code": quote["code"],
    })


@require_GET
def billing_methods(request):
    code = request.GET.get("plan", "")
    country = request.GET.get("country", "").strip().upper()
    plan = SubscriptionPlan.objects.filter(code=code, active=True).first()
    if not plan: return JsonResponse({"error": "Choose an available plan."}, status=404)
    east_africa = {"UG", "KE", "TZ", "RW", "BI", "SS"}
    iotec_country_enabled = country == "UG" and plan.currency == "UGX"
    flw_bank_supported = flutterwave_bank_transfer_supported(country, plan.currency)
    methods = []
    if country in east_africa:
        methods.append({"id": "iotec", "name": "Mobile money", "provider": "ioTec Pay",
            "enabled": iotec_country_enabled and iotec_configured(),
            "reason": "ioTec Pay is not configured for this country and plan currency." if not iotec_country_enabled or not iotec_configured() else "Approve the payment request on your phone."})
    methods.append({"id": "flutterwave", "name": "Bank transfer", "provider": "Flutterwave",
        "enabled": flw_bank_supported and flutterwave_configured(),
        "reason": "Flutterwave bank transfer is not enabled for this country and currency." if not flw_bank_supported else "Flutterwave is not configured." if not flutterwave_configured() else "Continue to Flutterwave secure checkout."})
    return JsonResponse({"methods": methods, "country": country, "currency": plan.currency})


def _confirm_subscription_payment(payment):
    with transaction.atomic():
        locked = SubscriptionPayment.objects.select_for_update().select_related("plan", "user").get(pk=payment.pk)
        if locked.status == SubscriptionPayment.Status.SUCCESS:
            return
        locked.status = SubscriptionPayment.Status.SUCCESS
        locked.completed_at = timezone.now()
        locked.save(update_fields=["status", "completed_at", "updated_at"])
        subscription, _ = AccountSubscription.objects.select_for_update().get_or_create(user=locked.user)
        now = timezone.now()
        start = subscription.expires_at if subscription.expires_at and subscription.expires_at > now else now
        subscription.plan_name = locked.plan.name
        subscription.expires_at = start + timedelta(days=locked.plan.period_days)
        subscription.save(update_fields=["plan_name", "expires_at", "updated_at"])
        _activity("subscription.payment_succeeded", f"{locked.user.get_username()} subscribed to {locked.plan.name}",
            locked.user, locked, {"provider": locked.provider, "amount": locked.amount, "currency": locked.currency})


def _verify_flutterwave_for_payment(payment, transaction_id):
    data = verify_flutterwave_transaction(transaction_id)
    valid = (data.get("status") == "successful" and str(data.get("tx_ref")) == str(payment.reference)
        and str(data.get("currency", "")).upper() == payment.currency
        and decimal_amount_matches(data.get("amount"), payment.amount))
    if valid:
        payment.provider_transaction_id = str(data.get("id", transaction_id))
        payment.save(update_fields=["provider_transaction_id", "updated_at"])
        _confirm_subscription_payment(payment)
    elif data.get("status") in ("failed", "cancelled"):
        payment.status = SubscriptionPayment.Status.FAILED
        payment.provider_message = "Payment was not completed."
        payment.save(update_fields=["status", "provider_message", "updated_at"])
    return valid


@require_POST
def billing_checkout(request):
    if not request.user.is_authenticated: return JsonResponse({"error": "Log in before subscribing."}, status=401)
    data = _json_body(request)
    if not isinstance(data, dict): return JsonResponse({"error": "Invalid checkout request."}, status=400)
    plan = SubscriptionPlan.objects.filter(code=str(data.get("plan", "")), active=True).first()
    country = str(data.get("country", "")).strip().upper()
    provider = str(data.get("provider", ""))
    phone = str(data.get("phone", "")).strip()
    promo_text = str(data.get("promo_code", "")).strip().upper()
    if not plan: return JsonResponse({"error": "This plan is unavailable. Refresh the plans page and try again."}, status=404)
    east_africa = {"UG", "KE", "TZ", "RW", "BI", "SS"}
    if provider == SubscriptionPayment.Provider.IOTEC:
        if country not in east_africa or country != "UG" or plan.currency != "UGX":
            return JsonResponse({"error": "ioTec Pay mobile money checkout is currently available for Ugandan shillings only."}, status=400)
        if not iotec_configured(): return JsonResponse({"error": "Mobile money checkout is not configured yet. Contact Scooobi support."}, status=503)
        if not __import__("re").fullmatch(r"(?:\+?256|0)\d{9}", phone.replace(" ", "").replace("-", "")):
            return JsonResponse({"error": "Enter a valid Uganda mobile money number."}, status=400)
    elif provider == SubscriptionPayment.Provider.FLUTTERWAVE:
        supported = flutterwave_bank_transfer_supported(country, plan.currency)
        if not supported:
            return JsonResponse({"error": "Flutterwave bank-transfer checkout is not configured for this country and currency."}, status=400)
        if not flutterwave_configured(): return JsonResponse({"error": "Flutterwave checkout is not configured yet. Contact Scooobi support."}, status=503)
    else:
        return JsonResponse({"error": "Choose an available payment method."}, status=400)
    with transaction.atomic():
        promotion = None
        amount = plan.amount
        discount_amount = 0
        if promo_text:
            promotion = PromotionCode.objects.select_for_update().filter(code=promo_text, active=True).first()
            now = timezone.now()
            if not promotion or (promotion.starts_at and promotion.starts_at > now) or (promotion.expires_at and promotion.expires_at <= now):
                return JsonResponse({"error": "That promotion code is invalid or has expired."}, status=400)
            reserved = SubscriptionPayment.objects.filter(
                promotion_code=promotion,
                status__in=(SubscriptionPayment.Status.PENDING, SubscriptionPayment.Status.SUCCESS),
            ).count()
            if reserved >= promotion.max_redemptions:
                return JsonResponse({"error": "That promotion code has reached its redemption limit."}, status=409)
            discount_amount = (plan.amount * promotion.discount_percent) // 100
            amount = plan.amount - discount_amount
            if amount < 1:
                return JsonResponse({"error": "This discount cannot be applied to the selected plan."}, status=400)
        payment = SubscriptionPayment.objects.create(
            user=request.user,
            plan=plan,
            promotion_code=promotion,
            discount_amount=discount_amount,
            provider=provider,
            country=country,
            currency=plan.currency,
            amount=amount,
            payer_phone=phone if provider == "iotec" else "",
        )
        if promotion:
            PromotionRedemption.objects.create(code=promotion, payment=payment)
    try:
        if provider == SubscriptionPayment.Provider.IOTEC:
            result = start_iotec_collection(payment)
            payment.provider_request_id = result["request_id"]
            payment.provider_message = result["message"][:255]
            payment.save(update_fields=["provider_request_id", "provider_message", "updated_at"])
            return JsonResponse({"reference": str(payment.reference), "status": payment.status,
                "message": payment.provider_message, "provider": "iotec"}, status=201)
        base_url = settings.PUBLIC_APP_URL
        if not base_url:
            payment.status = SubscriptionPayment.Status.FAILED
            payment.provider_message = "Set PUBLIC_APP_URL to your public Scooobi frontend URL."
            payment.save(update_fields=["status", "provider_message", "updated_at"])
            return JsonResponse({"error": payment.provider_message}, status=503)
        redirect_url = f"{base_url}/premium/checkout?payment_ref={payment.reference}"
        link = start_flutterwave_checkout(payment, redirect_url)
        payment.checkout_url = link
        payment.save(update_fields=["checkout_url", "updated_at"])
        return JsonResponse({"reference": str(payment.reference), "status": payment.status,
            "checkout_url": link, "provider": "flutterwave"}, status=201)
    except PaymentProviderError as exc:
        payment.status = SubscriptionPayment.Status.FAILED
        payment.provider_message = str(exc)[:255]
        payment.save(update_fields=["status", "provider_message", "updated_at"])
        return JsonResponse({"error": str(exc)}, status=502)


@require_POST
def billing_payment_status(request, reference):
    if not request.user.is_authenticated: return JsonResponse({"error": "Log in to check your payment."}, status=401)
    payment = SubscriptionPayment.objects.filter(reference=reference, user=request.user).select_related("plan", "user").first()
    if not payment: return JsonResponse({"error": "Payment was not found."}, status=404)
    data = _json_body(request)
    if payment.provider == SubscriptionPayment.Provider.IOTEC and payment.status == SubscriptionPayment.Status.PENDING:
        try:
            result = check_iotec_collection(payment)
            state = str(result.get("status", "")).lower()
            if state == "success":
                valid = (str(result.get("externalId", "")) == str(payment.reference)
                    and iotec_currency_matches(result, payment.currency)
                    and decimal_amount_matches(result.get("amount"), payment.amount))
                if valid:
                    payment.provider_transaction_id = str(result.get("id", payment.provider_request_id))
                    payment.save(update_fields=["provider_transaction_id", "updated_at"])
                    _confirm_subscription_payment(payment)
            elif state in ("failed", "cancelled", "rejected", "rolledback"):
                payment.status = SubscriptionPayment.Status.FAILED
                payment.provider_message = str(result.get("statusMessage") or "Payment was not completed.")[:255]
                payment.save(update_fields=["status", "provider_message", "updated_at"])
        except PaymentProviderError:
            pass
    elif payment.provider == SubscriptionPayment.Provider.FLUTTERWAVE and payment.status == SubscriptionPayment.Status.PENDING:
        transaction_id = str(data.get("transaction_id", "")).strip() if isinstance(data, dict) else ""
        if transaction_id:
            try: _verify_flutterwave_for_payment(payment, transaction_id)
            except PaymentProviderError: pass
    payment.refresh_from_db()
    return JsonResponse({"reference": str(payment.reference), "status": payment.status,
        "message": payment.provider_message, "plan": payment.plan.name,
        "entitlements": payment.plan.entitlements,
        "expires_at": payment.user.subscription.expires_at.isoformat() if payment.status == SubscriptionPayment.Status.SUCCESS and hasattr(payment.user, "subscription") and payment.user.subscription.expires_at else None})


@csrf_exempt
@require_POST
def flutterwave_payment_webhook(request):
    secret_hash = settings.FLW_WEBHOOK_SECRET
    signature = request.headers.get("verif-hash", "")
    import hmac
    if not secret_hash or not hmac.compare_digest(signature, secret_hash): return HttpResponse(status=401)
    data = _json_body(request)
    if not isinstance(data, dict): return HttpResponse(status=400)
    event = data.get("data") or {}
    reference = str(event.get("tx_ref", ""))
    transaction_id = event.get("id")
    subscription_payment = None
    try:
        subscription_payment = SubscriptionPayment.objects.filter(
            reference=reference,
            provider=SubscriptionPayment.Provider.FLUTTERWAVE,
        ).select_related("plan", "user").first()
    except ValidationError:
        subscription_payment = None
    if subscription_payment and transaction_id and subscription_payment.status == SubscriptionPayment.Status.PENDING:
        try:
            _verify_flutterwave_for_payment(subscription_payment, transaction_id)
        except PaymentProviderError:
            return HttpResponse(status=503)
    creator_payment = CreatorPayment.objects.filter(
        reference=reference,
        provider="flutterwave",
    ).first()
    if creator_payment and transaction_id and creator_payment.status == CreatorPayment.Status.PENDING:
        try:
            _verify_flutterwave_for_creator_payment(creator_payment, transaction_id)
        except PaymentProviderError:
            return HttpResponse(status=503)
    return HttpResponse(status=200)


def _activity(kind, description, actor=None, target=None, metadata=None):
    PlatformActivity.objects.create(actor=actor, actor_label=(actor.email if actor else "Listener"),
        kind=kind, target_type=target.__class__.__name__ if target else "",
        target_id=str(target.pk) if target else "", target_label=str(target)[:255] if target else "",
        description=description[:500], metadata=metadata or {})


def _creator(request):
    if not request.user.is_authenticated:
        return None
    try:
        profile = request.user.creator_profile
        return profile if profile.status == CreatorProfile.Status.ACTIVE else None
    except CreatorProfile.DoesNotExist:
        return None


def _sync_studio_song_media_type(song):
    if song.audio_file and song.video_file:
        song.media_type = StudioSong.MediaType.AUDIO_VIDEO
    elif song.video_file:
        song.media_type = StudioSong.MediaType.VIDEO
    elif song.audio_file:
        song.media_type = StudioSong.MediaType.AUDIO
    else:
        song.media_type = StudioSong.MediaType.AUDIO


_AUDIO_DURATION_ERROR = "We couldn't read the audio duration. Upload a supported audio file and try again."
_VIDEO_DURATION_ERROR = "We couldn't read the video duration. Upload a supported video file and try again."


def _audio_duration_seconds(audio_file):
    is_uploaded_file = isinstance(audio_file, UploadedFile)
    try:
        if is_uploaded_file:
            audio_file.seek(0)
        else:
            audio_file.open()
        metadata = MutagenFile(audio_file.file)
        length = getattr(getattr(metadata, "info", None), "length", None)
        duration = float(length) if length is not None else 0
        if not math.isfinite(duration) or duration <= 0:
            logger.warning("Uploaded audio does not contain a readable duration.")
            return 0
        return min(math.ceil(duration), 86400)
    except (MutagenError, OSError, EOFError, TypeError, ValueError, OverflowError) as error:
        logger.warning("Could not read uploaded audio duration: %s", error)
        return 0
    finally:
        if is_uploaded_file:
            if not audio_file.closed:
                audio_file.seek(0)
        else:
            audio_file.close()


def _video_duration_seconds(video_file):
    is_uploaded_file = isinstance(video_file, UploadedFile)
    try:
        if is_uploaded_file:
            video_file.seek(0)
        else:
            video_file.open()
        parser = createParser(video_file.file, real_filename=video_file.name)
        metadata = extractMetadata(parser) if parser else None
        duration = metadata.get("duration") if metadata else None
        seconds = duration.total_seconds() if isinstance(duration, timedelta) else float(duration or 0)
        if not math.isfinite(seconds) or seconds <= 0:
            logger.warning("Uploaded video does not contain a readable duration.")
            return 0
        return min(math.ceil(seconds), 86400)
    except (OSError, EOFError, TypeError, ValueError, OverflowError) as error:
        logger.warning("Could not read uploaded video duration: %s", error)
        return 0
    finally:
        if is_uploaded_file:
            if not video_file.closed:
                video_file.seek(0)
        else:
            video_file.close()


def _split_agreement_payload(song):
    history = []
    for agreement in song.split_agreements.all():
        shares = list(agreement.shares.all())
        history.append({
            "version": agreement.version,
            "status": agreement.status,
            "effectiveFrom": agreement.effective_from.isoformat() if agreement.effective_from else None,
            "effectiveUntil": agreement.effective_until.isoformat() if agreement.effective_until else None,
            "createdAt": agreement.created_at.isoformat(),
            "percentageTotal": float(sum((share.percentage for share in shares), Decimal("0"))),
            "allAccepted": bool(shares) and all(share.accepted_at for share in shares),
            "shares": [{
                "id": str(share.pk),
                "name": share.name,
                "email": share.email,
                "role": share.role,
                "percentage": float(share.percentage),
                "acceptedAt": share.accepted_at.isoformat() if share.accepted_at else None,
                "payoutConfigured": bool(share.recipient.payout_number),
                "isOwner": share.recipient_id == song.creator_id,
            } for share in shares],
        })
    return history


def _song_review_issues(song, effective_date, require_effective=True):
    issues = []
    if not song.title.strip() or song.title.strip().casefold() == "untitled song":
        issues.append("Add a release title.")
    if not song.genre.strip():
        issues.append("Choose a genre.")
    if not song.language.strip():
        issues.append("Choose a language.")
    if not song.rights_confirmed:
        issues.append("The creator has not confirmed the recording and composition rights.")

    has_audio = bool(song.audio_file)
    has_video = bool(song.video_file)
    if song.media_type == StudioSong.MediaType.AUDIO:
        if not has_audio or has_video:
            issues.append("An audio release must contain one audio file and no video file.")
        if has_audio and song.audio_duration <= 0:
            issues.append("The audio duration is missing.")
    elif song.media_type == StudioSong.MediaType.VIDEO:
        if not has_video or has_audio:
            issues.append("A video-only release must contain one video file and no audio file.")
        if has_video and song.video_duration <= 0:
            issues.append("The video duration is missing.")
    elif song.media_type == StudioSong.MediaType.AUDIO_VIDEO:
        if not has_audio or not has_video:
            issues.append("An audio/video release needs both media files.")
        if has_audio and song.audio_duration <= 0:
            issues.append("The audio duration is missing.")
        if has_video and song.video_duration <= 0:
            issues.append("The video duration is missing.")
        if has_audio and has_video and not song.aligned:
            issues.append("Confirm the audio/video synchronization before approval.")
    else:
        issues.append("Choose a supported release media type.")

    agreements = [
        item for item in song.split_agreements.all()
        if item.status in (StudioSplitAgreement.Status.ACTIVE, StudioSplitAgreement.Status.SUPERSEDED)
        and item.effective_from
        and (
            not require_effective
            or (
                item.effective_from <= effective_date
                and (item.effective_until is None or effective_date < item.effective_until)
            )
        )
    ]
    agreement = max(agreements, key=lambda item: (item.effective_from, item.version), default=None)
    if not agreement:
        solo_agreements = [
            item for item in song.split_agreements.all()
            if item.status == StudioSplitAgreement.Status.ACTIVE
            and item.effective_from
            and item.effective_from > effective_date
            and _is_solo_owner_agreement(song, list(item.shares.all()))
        ]
        agreement = max(solo_agreements, key=lambda item: (item.effective_from, item.version), default=None)
    if not agreement:
        issues.append(f"No accepted 100% split agreement is effective on {effective_date.isoformat()}.")
    else:
        shares = list(agreement.shares.all())
        percentage_total = sum((share.percentage for share in shares), Decimal("0"))
        if percentage_total != Decimal("100.00"):
            issues.append("The accepted split agreement does not total exactly 100%.")
        if not shares or any(not share.accepted_at for share in shares):
            issues.append("Every rights holder must accept the split agreement.")
        if not any(share.recipient_id == song.creator_id for share in shares):
            issues.append("The song owner must be included in the split agreement.")
    return issues


def _is_solo_owner_agreement(song, shares):
    return (
        len(shares) == 1
        and shares[0].recipient_id == song.creator_id
        and shares[0].percentage == Decimal("100.00")
        and shares[0].accepted_at is not None
    )


def _song_review_date(song):
    if song.requested_visibility == StudioSong.Visibility.SCHEDULED and song.publish_at:
        return timezone.localtime(song.publish_at).date()
    return timezone.localdate()


def _song_payload(song, private=False):
    data = {"id": str(song.id), "title": song.title, "desc": song.description, "background": song.background,
        "genre": song.genre, "language": song.language, "explicit": song.explicit,
        "releaseDate": song.release_date.isoformat() if song.release_date else "", "visibility": song.visibility,
        "publishAt": song.publish_at.isoformat() if song.publish_at else "", "coverId": song.cover.url if song.cover else None,
        "audioId": song.audio_file.url if song.audio_file else None, "videoId": song.video_file.url if song.video_file else None,
        "audioName": song.audio_file.name.rsplit("/", 1)[-1] if song.audio_file else "", "videoName": song.video_file.name.rsplit("/", 1)[-1] if song.video_file else "",
        "duration": song.audio_duration, "videoDuration": song.video_duration, "offset": song.video_offset, "aligned": song.aligned,
        "mediaType": song.media_type,
        "lyrics": song.lyrics, "credits": song.credits, "splits": song.splits, "isrc": song.isrc, "owner": song.master_owner or song.creator.artist_name,
        "pline": song.pline, "license": song.license, "rightsConfirmed": song.rights_confirmed,
        "review": song.review_status if song.review_status != "draft" else "none", "reviewNote": song.review_note,
        "takedown": song.takedown, "albumId": str(song.albums.first().id) if song.albums.exists() else None, "radio": song.radio_enabled, "tags": song.tags,
        "createdAt": int(song.created_at.timestamp())}
    if private:
        data.update({
            "requestedVisibility": song.requested_visibility,
            "publishAt": song.publish_at.isoformat() if song.publish_at else "",
            "submittedAt": song.submitted_at.isoformat() if song.submitted_at else (
                song.created_at.isoformat() if song.review_status == StudioSong.Review.PENDING else None
            ),
            "reviewedAt": song.reviewed_at.isoformat() if song.reviewed_at else None,
            "splitAgreementHistory": _split_agreement_payload(song),
        })
    return data


def _creator_payload(profile):
    label = getattr(profile, "record_label", None)
    return {"id": profile.pk, "artistName": profile.artist_name, "bio": profile.bio, "country": profile.country,
        "fullName": profile.full_name, "contactEmail": profile.contact_email, "phone": profile.phone,
        "address": profile.address, "city": profile.city, "postalCode": profile.postal_code, "taxId": profile.tax_id,
        "payout": profile.payout_number, "feePaidAt": int(profile.payment.completed_at.timestamp()) if profile.payment.completed_at else None,
        "verified": profile.identity_status == CreatorProfile.IdentityStatus.APPROVED, "avatarId": profile.avatar.url if profile.avatar else None,
        "bannerId": profile.banner.url if profile.banner else None, "radioOn": profile.radio_enabled,
        "identityStatus": profile.identity_status, "identityReviewNote": profile.identity_review_note,
        "identitySubmittedAt": profile.identity_submitted_at.isoformat() if profile.identity_submitted_at else None,
        "radioTitle": profile.radio_title, "radioDesc": profile.radio_description,
        "links": {"instagram": profile.instagram, "x": profile.x_url, "youtube": profile.youtube, "website": profile.website},
        "recordLabel": _creator_record_label_payload(label) if label else None,
        "status": profile.status, "payment": {"provider": profile.payment.provider, "method": profile.payment.method,
        "amount": profile.payment.amount_ugx, "reference": profile.payment.reference, "status": profile.payment.status}}


def _creator_record_label_payload(label):
    if not label:
        return None
    return {
        "id": label.pk,
        "name": label.name,
        "legalName": label.legal_name,
        "registrationNumber": label.registration_number,
        "taxId": label.tax_id,
        "country": label.country,
        "address": label.address,
        "city": label.city,
        "postalCode": label.postal_code,
        "email": label.email,
        "phone": label.phone,
        "website": label.website,
        "description": label.description,
        "logoId": label.logo.url if label.logo else None,
        "active": label.active,
    }


def _album_payload(album):
    return {"id":str(album.id),"title":album.title,"desc":album.description,"kind":album.kind,"coverId":album.cover.url if album.cover else None,
        "releaseDate":album.release_date.isoformat() if album.release_date else "","visibility":album.visibility,
        "songIds":[str(song.id) for song in album.songs.all()],"label":album.label,"upc":album.upc,"credits":album.credits,
        "createdAt":int(album.created_at.timestamp())}


def _allocate_split_amount(amount, shares):
    allocations = []
    for share in shares:
        exact = Decimal(amount) * share.percentage / Decimal("100")
        base = int(exact.to_integral_value(rounding=ROUND_FLOOR))
        allocations.append([share.recipient_id, base, exact - base])
    remainder = amount - sum(item[1] for item in allocations)
    for item in sorted(allocations, key=lambda value: (-value[2], value[0]))[:remainder]:
        item[1] += 1
    result = {}
    for recipient_id, allocated, _fraction in allocations:
        result[recipient_id] = result.get(recipient_id, 0) + allocated
    return result


def _legacy_split_percentage(song, profile):
    splits = song.splits if isinstance(song.splits, list) else []
    if not splits:
        return Decimal("100") if song.creator_id == profile.pk else Decimal("0")
    if song.creator_id != profile.pk:
        return Decimal("0")
    percentage = Decimal("0")
    for item in splits:
        if not isinstance(item, dict) or str(item.get("name", "")).strip().casefold() != profile.artist_name.casefold():
            continue
        try:
            value = Decimal(str(item.get("pct", 0) or 0))
        except (InvalidOperation, TypeError, ValueError):
            continue
        if value.is_finite() and Decimal("0") <= value <= Decimal("100"):
            percentage += value
    return percentage


def _creator_earning_breakdown(profile, settings):
    earned = 0
    per_song = {}
    daily_by_song = {}
    recent_start = timezone.localdate() - timedelta(days=29)
    metrics = SongMetric.objects.filter(
        Q(song__creator=profile) | Q(song__split_agreements__shares__recipient=profile)
    ).distinct().select_related("song").prefetch_related("song__split_agreements__shares")
    for metric in metrics:
        amount = metric.streams * (
            metric.stream_rate_ugx if metric.stream_rate_ugx is not None else settings.stream_rate_ugx
        )
        agreements = [
            agreement for agreement in metric.song.split_agreements.all()
            if agreement.status in (StudioSplitAgreement.Status.ACTIVE, StudioSplitAgreement.Status.SUPERSEDED)
            and agreement.effective_from
            and agreement.effective_from <= metric.day
            and (agreement.effective_until is None or metric.day < agreement.effective_until)
        ]
        has_agreed_share = False
        if agreements:
            agreement = max(agreements, key=lambda item: (item.effective_from, item.version))
            shares = list(agreement.shares.all())
            amounts = _allocate_split_amount(amount, shares)
            allocated = amounts.get(profile.pk, 0)
            has_agreed_share = any(share.recipient_id == profile.pk for share in shares)
        elif metric.song.creator_id == profile.pk:
            allocated = int(Decimal(amount) * _legacy_split_percentage(metric.song, profile) / Decimal("100"))
            has_agreed_share = True
        else:
            allocated = 0
        earned += allocated
        if has_agreed_share:
            item = per_song.setdefault(str(metric.song_id), {
                "songId": str(metric.song_id),
                "title": metric.song.title,
                "streams": 0,
                "earnedUgx": 0,
                "last30DaysUgx": 0,
            })
            item["streams"] += metric.streams
            item["earnedUgx"] += allocated
            if metric.day >= recent_start:
                item["last30DaysUgx"] += allocated
            song_days = daily_by_song.setdefault(str(metric.song_id), {})
            day = metric.day.isoformat()
            song_days[day] = song_days.get(day, 0) + allocated
    return earned, list(per_song.values()), daily_by_song


def _creator_earning_totals(profile, settings):
    earned, _per_song, _daily_by_song = _creator_earning_breakdown(profile, settings)
    reserved=profile.payout_requests.exclude(status=CreatorPayoutRequest.Status.REJECTED).aggregate(amount=Sum("amount_ugx"))["amount"] or 0
    return earned,max(0,earned-reserved)


@require_GET
def studio_me(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Log in to access Creator Studio."}, status=401)
    try: profile = request.user.creator_profile
    except CreatorProfile.DoesNotExist: profile = None
    settings = PlatformSettings.current()
    if not profile:
        return JsonResponse({"creator": None, "feeUgx": settings.registration_fee_ugx})
    metrics={}
    for metric in SongMetric.objects.filter(song__creator=profile):
        metrics.setdefault(str(metric.song_id),{})[metric.day.isoformat()]={"streams":metric.streams,"watchSec":metric.listener_seconds,"shares":metric.shares,"likes":metric.likes}
    earned, split_earnings, daily_by_song = _creator_earning_breakdown(profile, settings)
    for song_id, daily_metrics in metrics.items():
        for day, metric in daily_metrics.items():
            metric["earnedUgx"] = daily_by_song.get(song_id, {}).get(day, 0)
    reserved = profile.payout_requests.exclude(status=CreatorPayoutRequest.Status.REJECTED).aggregate(amount=Sum("amount_ugx"))["amount"] or 0
    balance = max(0, earned - reserved)
    payouts=[{"id":str(p.pk),"amount":p.amount_ugx,"number":p.payout_number,"status":p.status,"created":p.created_at.isoformat(),"note":p.review_note} for p in profile.payout_requests.all()]
    split_invitations = [{
        "id": str(share.pk),
        "songId": str(share.agreement.song_id),
        "songTitle": share.agreement.song.title,
        "owner": share.agreement.song.creator.artist_name,
        "role": share.role,
        "percentage": float(share.percentage),
        "version": share.agreement.version,
        "created": share.agreement.created_at.isoformat(),
        "participants": [{
            "id": str(participant.pk),
            "name": participant.name,
            "role": participant.role,
            "percentage": float(participant.percentage),
        } for participant in share.agreement.shares.all()],
    } for share in StudioSplitShare.objects.filter(
        recipient=profile,
        accepted_at__isnull=True,
        agreement__status=StudioSplitAgreement.Status.PENDING,
    ).select_related("agreement__song", "agreement__song__creator").prefetch_related("agreement__shares")]
    return JsonResponse({"creator": _creator_payload(profile), "songs": [_song_payload(s, True) for s in profile.songs.all().prefetch_related("albums", "split_agreements__shares__recipient")],
        "albums": [_album_payload(a) for a in profile.albums.all()],
        "feeUgx": settings.registration_fee_ugx, "rateUgx": settings.stream_rate_ugx,
        "minPayoutUgx": settings.minimum_payout_ugx, "minStreamSeconds": settings.min_stream_seconds,
        "uploadsEnabled": settings.uploads_enabled,"requireReview":settings.require_review,
        "stats":metrics,"earnedUgx":earned,"availableUgx":balance,"payouts":payouts,
        "splitInvitations":split_invitations,"splitEarnings":split_earnings})


@require_POST
def creator_register(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Log in before registering as a creator."}, status=401)
    data = request.POST.dict() if request.content_type.startswith("multipart/form-data") else _json_body(request)
    if not isinstance(data, dict):
        return JsonResponse({"error": "Invalid request body."}, status=400)
    artist = str(data.get("artist_name", "")).strip()
    country = str(data.get("country", "Uganda")).strip()[:80]
    method = str(data.get("method", ""))
    payout = str(data.get("payout_number", "")).strip()[:32]
    identity_document = request.FILES.get("identity_document")
    document_error = _validate_creator_identity_document(identity_document)
    if len(artist) < 2 or not country or method not in dict(CreatorPayment.Method.choices):
        return JsonResponse({"error": "Enter an artist name, country of origin, and supported payment method."}, status=400)
    if document_error:
        return JsonResponse({"error": document_error}, status=400)
    is_mobile = method in (CreatorPayment.Method.MTN, CreatorPayment.Method.AIRTEL)
    if is_mobile and not __import__("re").fullmatch(r"(?:\+?256|0)\d{9}", payout.replace(" ", "").replace("-", "")):
        return JsonResponse({"error": "Enter a valid Uganda mobile money number."}, status=400)
    if method == CreatorPayment.Method.CARD_DEMO:
        return JsonResponse({"error": "Choose a live card or mobile money payment method."}, status=400)
    platform_settings = PlatformSettings.current()
    if not platform_settings.signups_open:
        return JsonResponse({"error": "Creator registration is currently closed."}, status=403)
    if CreatorProfile.objects.filter(user=request.user).exists():
        return JsonResponse({"error": "This account already has a creator profile."}, status=409)
    if CreatorProfile.objects.filter(artist_name__iexact=artist).exists():
        return JsonResponse({"error": "That artist name is already in use."}, status=409)
    with transaction.atomic():
        payment = CreatorPayment.objects.create(
            user=request.user,
            provider="iotec" if is_mobile else "flutterwave",
            method=method,
            amount_ugx=platform_settings.registration_fee_ugx,
            status=CreatorPayment.Status.PENDING,
            reference=f"CREATOR-{uuid.uuid4().hex[:20].upper()}",
            payout_number=payout if is_mobile else "",
            artist_name=artist,
            country=country,
        )
        payment.identity_document.save(
            f"id-{uuid.uuid4().hex}{_creator_identity_extension(identity_document)}",
            identity_document,
            save=True,
        )
    try:
        if is_mobile:
            if not iotec_configured():
                raise PaymentProviderError("Mobile money checkout is not configured yet.")
            result = start_iotec_creator_collection(payment)
            payment.provider_request_id = result["request_id"]
            payment.provider_message = result["message"][:255]
            payment.save(update_fields=["provider_request_id", "provider_message", "updated_at"])
            return JsonResponse({
                "reference": payment.reference,
                "status": payment.status,
                "message": payment.provider_message,
                "provider": "iotec",
            }, status=201)
        if not flutterwave_configured():
            raise PaymentProviderError("Card checkout is not configured yet.")
        redirect_url = f"{settings.PUBLIC_APP_URL}/studio/join?payment_ref={payment.reference}"
        checkout_url = start_flutterwave_creator_checkout(payment, redirect_url)
        payment.checkout_url = checkout_url
        payment.save(update_fields=["checkout_url", "updated_at"])
        return JsonResponse({
            "reference": payment.reference,
            "status": payment.status,
            "checkout_url": checkout_url,
            "provider": "flutterwave",
        }, status=201)
    except PaymentProviderError as exc:
        payment.status = CreatorPayment.Status.FAILED
        payment.provider_message = str(exc)[:255]
        payment.save(update_fields=["status", "provider_message", "updated_at"])
        return JsonResponse({"error": payment.provider_message}, status=502)


@require_GET
def creator_payment_methods(request):
    mobile_enabled = iotec_configured()
    card_enabled = flutterwave_configured()
    return JsonResponse({"methods": [
        {"id": CreatorPayment.Method.MTN, "name": "MTN Mobile Money", "provider": "ioTec Pay",
            "enabled": mobile_enabled,
            "reason": "Approve the payment request on your phone." if mobile_enabled else "Mobile money checkout is not configured yet."},
        {"id": CreatorPayment.Method.AIRTEL, "name": "Airtel Money", "provider": "ioTec Pay",
            "enabled": mobile_enabled,
            "reason": "Approve the payment request on your phone." if mobile_enabled else "Mobile money checkout is not configured yet."},
        {"id": CreatorPayment.Method.CARD, "name": "Card", "provider": "Flutterwave",
            "enabled": card_enabled,
            "reason": "Continue to Flutterwave secure hosted checkout." if card_enabled else "Card checkout is not configured yet."},
    ]})


def _confirm_creator_payment(payment):
    with transaction.atomic():
        locked = CreatorPayment.objects.select_for_update().get(pk=payment.pk)
        if locked.status == CreatorPayment.Status.SUCCEEDED:
            return CreatorProfile.objects.filter(user=locked.user).first()
        if locked.status != CreatorPayment.Status.PENDING:
            return None
        profile = CreatorProfile.objects.filter(user=locked.user).first()
        if profile is None:
            profile = CreatorProfile.objects.create(
                user=locked.user,
                payment=locked,
                artist_name=locked.artist_name,
                country=locked.country,
                payout_method=locked.method if locked.method in (
                    CreatorPayment.Method.MTN,
                    CreatorPayment.Method.AIRTEL,
                ) else CreatorPayment.Method.MTN,
                payout_number=locked.payout_number,
                status=CreatorProfile.Status.ACTIVE,
                identity_status=CreatorProfile.IdentityStatus.PENDING,
                identity_submitted_at=timezone.now(),
            )
            if locked.identity_document:
                locked.identity_document.open("rb")
                profile.identity_document.save(
                    locked.identity_document.name,
                    locked.identity_document,
                    save=True,
                )
                locked.identity_document.close()
        locked.status = CreatorPayment.Status.SUCCEEDED
        locked.completed_at = timezone.now()
        locked.save(update_fields=["status", "completed_at", "updated_at"])
        account_profile, _ = UserProfile.objects.get_or_create(user=locked.user)
        account_profile.account_type = UserProfile.AccountType.CREATOR
        account_profile.save(update_fields=["account_type"])
        subscription, _ = AccountSubscription.objects.get_or_create(user=locked.user)
        _ensure_creator_premium(subscription)
        _activity("creator.registration_paid", f"{locked.artist_name} completed creator registration",
            locked.user, profile, {"payment_reference": locked.reference,
                "provider": locked.provider, "amount_ugx": locked.amount_ugx})
        return profile


def _ensure_creator_premium(subscription):
    now = timezone.now()
    has_active_plan = subscription.plan_name != "Free" and (
        subscription.expires_at is None or subscription.expires_at > now
    )
    if has_active_plan:
        return
    base = subscription.expires_at if subscription.expires_at and subscription.expires_at > now else now
    subscription.plan_name = "Premium Individual"
    subscription.expires_at = base + timedelta(days=180)
    subscription.save(update_fields=["plan_name", "expires_at", "updated_at"])


def _verify_flutterwave_for_creator_payment(payment, transaction_id):
    data = verify_flutterwave_transaction(transaction_id)
    valid = (
        data.get("status") == "successful"
        and str(data.get("tx_ref")) == payment.reference
        and str(data.get("currency", "")).upper() == "UGX"
        and decimal_amount_matches(data.get("amount"), payment.amount_ugx)
    )
    if valid:
        payment.provider_transaction_id = str(data.get("id", transaction_id))
        payment.save(update_fields=["provider_transaction_id", "updated_at"])
        _confirm_creator_payment(payment)
    elif data.get("status") in ("failed", "cancelled"):
        payment.status = CreatorPayment.Status.FAILED
        payment.provider_message = "Payment was not completed."
        payment.save(update_fields=["status", "provider_message", "updated_at"])
    return valid


@require_POST
def creator_payment_status(request, reference):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Log in to check your creator payment."}, status=401)
    payment = CreatorPayment.objects.filter(reference=reference, user=request.user).first()
    if not payment:
        return JsonResponse({"error": "Payment was not found."}, status=404)
    data = _json_body(request)
    if payment.status == CreatorPayment.Status.PENDING and payment.provider == "iotec":
        try:
            result = check_iotec_collection(payment)
            state = str(result.get("status", "")).lower()
            if state == "success":
                valid = (
                    str(result.get("externalId", "")) == payment.reference
                    and iotec_currency_matches(result, "UGX")
                    and decimal_amount_matches(result.get("amount"), payment.amount_ugx)
                )
                if valid:
                    payment.provider_transaction_id = str(result.get("id", payment.provider_request_id))
                    payment.save(update_fields=["provider_transaction_id", "updated_at"])
                    _confirm_creator_payment(payment)
            elif state in ("failed", "cancelled", "rejected", "rolledback"):
                payment.status = CreatorPayment.Status.FAILED
                payment.provider_message = str(result.get("statusMessage") or "Payment was not completed.")[:255]
                payment.save(update_fields=["status", "provider_message", "updated_at"])
        except PaymentProviderError:
            return JsonResponse({"reference": payment.reference, "status": "pending",
                "message": "The payment provider is still processing this payment."})
    elif payment.status == CreatorPayment.Status.PENDING and payment.provider == "flutterwave":
        transaction_id = str(data.get("transaction_id", "")).strip() if isinstance(data, dict) else ""
        if transaction_id:
            try:
                _verify_flutterwave_for_creator_payment(payment, transaction_id)
            except PaymentProviderError:
                return JsonResponse({"reference": payment.reference, "status": "pending",
                    "message": "The payment provider is still processing this payment."})
    payment.refresh_from_db()
    creator = None
    if payment.status == CreatorPayment.Status.SUCCEEDED:
        profile = CreatorProfile.objects.filter(user=request.user, payment=payment).first()
        if profile:
            creator = _creator_payload(profile)
    return JsonResponse({"reference": payment.reference, "status": payment.status,
        "message": payment.provider_message, "creator": creator})


def _creator_identity_extension(upload):
    return Path(upload.name).suffix.lower()


def _validate_creator_identity_document(upload):
    if not upload:
        return "Upload a photo or PDF of your national ID card."
    extension = _creator_identity_extension(upload)
    if extension not in {".pdf", ".jpg", ".jpeg", ".png"}:
        return "Use a PDF, JPG, or PNG file for your national ID card."
    if upload.size > 10 * 1024 * 1024:
        return "The national ID file must be 10 MB or smaller."
    header = upload.read(8)
    upload.seek(0)
    valid_signature = (
        extension == ".pdf" and header.startswith(b"%PDF-")
        or extension in {".jpg", ".jpeg"} and header.startswith(b"\xff\xd8\xff")
        or extension == ".png" and header.startswith(b"\x89PNG\r\n\x1a\n")
    )
    if not valid_signature:
        return "The uploaded file does not match its PDF, JPG, or PNG format."
    return ""


@require_POST
def studio_identity_submit(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Log in to finish creator verification."}, status=401)
    profile = CreatorProfile.objects.filter(user=request.user, status=CreatorProfile.Status.ACTIVE).first()
    if not profile:
        return JsonResponse({"error": "An active creator profile is required."}, status=403)
    if profile.identity_status == CreatorProfile.IdentityStatus.APPROVED:
        return JsonResponse({"error": "This creator identity is already verified."}, status=409)
    upload = request.FILES.get("identity_document")
    error = _validate_creator_identity_document(upload)
    if error:
        return JsonResponse({"error": error}, status=400)
    previous_name = profile.identity_document.name
    profile.identity_document.save(f"id-{uuid.uuid4().hex}{_creator_identity_extension(upload)}", upload, save=False)
    profile.identity_status = CreatorProfile.IdentityStatus.PENDING
    profile.identity_review_note = ""
    profile.identity_submitted_at = timezone.now()
    profile.save(update_fields=["identity_document", "identity_status", "identity_review_note", "identity_submitted_at", "updated_at"])
    if previous_name and previous_name != profile.identity_document.name:
        profile.identity_document.storage.delete(previous_name)
    _activity("creator.identity_submitted", f"{profile.artist_name} submitted identity verification", request.user, profile)
    return JsonResponse({"creator": _creator_payload(profile)})


@require_POST
def studio_profile_update(request):
    profile=_creator(request)
    if not profile: return JsonResponse({"error":"An active creator account is required."},status=403)
    data=_json_body(request)
    if not isinstance(data,dict): return JsonResponse({"error":"Invalid request body."},status=400)
    try:
        _apply_creator_profile_updates(profile, data)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    except IntegrityError:
        return JsonResponse({"error":"That artist name is already in use."},status=409)
    _activity("creator.profile_updated",f"{profile.artist_name} updated the creator profile",request.user,profile)
    return JsonResponse({"creator":_creator_payload(profile)})


def _apply_creator_profile_updates(profile, data):
    fields={
        "artistName":("artist_name",100),
        "bio":("bio",1200),
        "country":("country",80),
        "fullName":("full_name",150),
        "contactEmail":("contact_email",254),
        "phone":("phone",32),
        "address":("address",255),
        "city":("city",100),
        "postalCode":("postal_code",20),
        "taxId":("tax_id",100),
        "payout":("payout_number",32),
        "instagram":("instagram",255),
        "x":("x_url",255),
        "youtube":("youtube",255),
        "website":("website",255),
        "radioOn":("radio_enabled",None),
        "radioTitle":("radio_title",100),
        "radioDesc":("radio_description",500),
    }
    for source,(target,maximum) in fields.items():
        if source not in data:
            continue
        value=data[source]
        if not isinstance(value, (str, bool)) and target != "radio_enabled":
            raise ValueError(f"{source} must be text.")
        if maximum and isinstance(value,str):
            value=value[:maximum]
        if target=="artist_name":
            value=str(value).strip()
            if not value:
                raise ValueError("Artist name is required.")
            if CreatorProfile.objects.filter(artist_name__iexact=value).exclude(pk=profile.pk).exists():
                raise IntegrityError
        if target=="contact_email" and value:
            try:
                validate_email(str(value).strip())
            except ValidationError:
                raise ValueError("Enter a valid contact email address.")
            value=str(value).strip()
        if target=="phone" and value:
            value=re.sub(r"[\s()-]+", "", str(value))
            if not re.fullmatch(r"(?:\+?256|0)\d{9}", value):
                raise ValueError("Enter a valid Uganda phone number.")
        if target=="payout_number":
            value=re.sub(r"\s+", "", str(value))
            if value and not re.fullmatch(r"(?:\+?256|0)\d{9}", value):
                raise ValueError("Enter a valid Uganda mobile money number for payouts.")
        setattr(profile,target,value)
    profile.save()


@require_POST
def studio_profile_media(request,kind):
    profile=_creator(request)
    if not profile: return JsonResponse({"error":"An active creator account is required."},status=403)
    if kind not in ("avatar","banner"): return JsonResponse({"error":"Invalid profile media type."},status=400)
    field=getattr(profile,kind)
    if request.POST.get("remove")=="1":
        if field: field.delete(save=False)
        setattr(profile,kind,"");profile.save(update_fields=[kind,"updated_at"])
    else:
        media=request.FILES.get("file")
        if not media or not (media.content_type or "").startswith("image/"): return JsonResponse({"error":"Choose an image file."},status=400)
        settings=PlatformSettings.current()
        if media.size>settings.max_upload_mb*1024*1024: return JsonResponse({"error":"Image exceeds the platform upload limit."},status=413)
        if field: field.delete(save=False)
        setattr(profile,kind,media);profile.save(update_fields=[kind,"updated_at"])
    _activity("creator.branding_updated",f"{profile.artist_name} updated their {kind}",request.user,profile,{"kind":kind,"removed":request.POST.get("remove")=="1"})
    return JsonResponse({"creator":_creator_payload(profile)})


def _apply_creator_record_label_updates(label, data):
    fields={
        "name":("name",150),
        "legalName":("legal_name",150),
        "registrationNumber":("registration_number",100),
        "taxId":("tax_id",100),
        "country":("country",80),
        "address":("address",255),
        "city":("city",100),
        "postalCode":("postal_code",20),
        "email":("email",254),
        "phone":("phone",32),
        "website":("website",255),
        "description":("description",1200),
        "active":("active",None),
    }
    for source,(target,maximum) in fields.items():
        if source not in data:
            continue
        value=data[source]
        if target=="active":
            if not isinstance(value,bool):
                raise ValueError("Label active status must be true or false.")
        elif not isinstance(value,str):
            raise ValueError(f"{source} must be text.")
        elif maximum:
            value=value[:maximum]
        if target=="name":
            value=value.strip()
            if not value:
                raise ValueError("Record label name is required.")
        if target=="email" and value:
            try:
                validate_email(value.strip())
            except ValidationError:
                raise ValueError("Enter a valid record label email address.")
            value=value.strip()
        if target=="phone" and value:
            value=re.sub(r"[\s()-]+", "", value)
            if not re.fullmatch(r"\+?\d{7,15}", value):
                raise ValueError("Enter a valid international record label phone number.")
        if target=="website" and value:
            try:
                URLValidator(schemes=("http","https"))(value.strip())
            except ValidationError:
                raise ValueError("Enter a valid record label website URL.")
            value=value.strip()
        setattr(label,target,value)
    if not label.name.strip():
        raise ValueError("Record label name is required.")
    label.save()


@require_http_methods(["GET","POST"])
def studio_record_label(request):
    profile=_creator(request)
    if not profile:
        return JsonResponse({"error":"An active creator account is required."},status=403)
    if request.method=="GET":
        label=getattr(profile,"record_label",None)
        return JsonResponse({"label":_creator_record_label_payload(label)})
    data=_json_body(request)
    if not isinstance(data,dict):
        return JsonResponse({"error":"Invalid request body."},status=400)
    label=getattr(profile,"record_label",None)
    if not label:
        label=CreatorRecordLabel(creator=profile,name=str(data.get("name","")).strip())
    try:
        _apply_creator_record_label_updates(label,data)
    except ValueError as exc:
        return JsonResponse({"error":str(exc)},status=400)
    return JsonResponse({"label":_creator_record_label_payload(label)})


@require_POST
def studio_record_label_logo(request):
    profile=_creator(request)
    if not profile:
        return JsonResponse({"error":"An active creator account is required."},status=403)
    label=getattr(profile,"record_label",None)
    if not label:
        return JsonResponse({"error":"Create your record label profile first."},status=404)
    if request.POST.get("remove")=="1":
        if label.logo:
            label.logo.delete(save=False)
        label.logo=""
        label.save(update_fields=["logo","updated_at"])
    else:
        media=request.FILES.get("file")
        if not media or not (media.content_type or "").startswith("image/"):
            return JsonResponse({"error":"Choose an image file."},status=400)
        platform=PlatformSettings.current()
        if media.size>platform.max_upload_mb*1024*1024:
            return JsonResponse({"error":"Image exceeds the platform upload limit."},status=413)
        if label.logo:
            label.logo.delete(save=False)
        label.logo=media
        label.save(update_fields=["logo","updated_at"])
    return JsonResponse({"label":_creator_record_label_payload(label)})


@require_POST
def studio_payout_request(request):
    profile=_creator(request)
    if not profile: return JsonResponse({"error":"An active creator account is required."},status=403)
    data=_json_body(request)
    try: amount=int(data.get("amount",0)) if isinstance(data,dict) else 0
    except (TypeError,ValueError): amount=0
    settings=PlatformSettings.current()
    earned,balance=_creator_earning_totals(profile,settings)
    reserved=profile.payout_requests.exclude(status=CreatorPayoutRequest.Status.REJECTED).aggregate(amount=Sum("amount_ugx"))["amount"] or 0
    if amount<settings.minimum_payout_ugx: return JsonResponse({"error":f"Minimum payout request is UGX {settings.minimum_payout_ugx:,}."},status=400)
    if amount>balance: return JsonResponse({"error":"Requested amount exceeds your available balance."},status=400)
    if not profile.payout_number: return JsonResponse({"error":"Add your mobile money payout number in Creator Studio settings first."},status=400)
    payout=CreatorPayoutRequest.objects.create(creator=profile,amount_ugx=amount,payout_number=profile.payout_number)
    _activity("creator.payout_requested",f"{profile.artist_name} requested a payout of UGX {amount:,}",request.user,payout,{"amount_ugx":amount})
    return JsonResponse({"payout":{"id":str(payout.pk),"amount":payout.amount_ugx,"number":payout.payout_number,"status":payout.status,"created":payout.created_at.isoformat()},"balance":balance-amount},status=201)


@require_POST
def studio_upload(request):
    profile = _creator(request)
    if not profile:
        return JsonResponse({"error": "An active paid creator account is required."}, status=403)
    settings = PlatformSettings.current()
    if not settings.uploads_enabled:
        return JsonResponse({"error": "Uploads are paused by the platform."}, status=403)
    audio, video = request.FILES.get("audio"), request.FILES.get("video")
    if not audio and not video:
        return JsonResponse({"error": "Select an audio or video file."}, status=400)
    limit = settings.max_upload_mb * 1024 * 1024
    if any(f.size > limit for f in (audio, video) if f):
        return JsonResponse({"error": f"Each file must be smaller than {settings.max_upload_mb} MB."}, status=413)
    if audio and not audio.content_type.startswith("audio/"):
        return JsonResponse({"error": "The audio file must use an audio format."}, status=400)
    if video and not video.content_type.startswith("video/"):
        return JsonResponse({"error": "The video file must use a video format."}, status=400)
    title = str(request.POST.get("title", "Untitled song")).strip()[:120] or "Untitled song"
    try: duration=max(0,min(int(request.POST.get("duration",0)),86400))
    except (TypeError,ValueError): duration=0
    audio_duration = duration if audio else 0
    if audio and audio_duration <= 0:
        audio_duration = _audio_duration_seconds(audio)
        if audio_duration <= 0:
            return JsonResponse({"error": _AUDIO_DURATION_ERROR}, status=400)
    video_duration = duration if video else 0
    if video and video_duration <= 0:
        video_duration = _video_duration_seconds(video)
        if video_duration <= 0:
            return JsonResponse({"error": _VIDEO_DURATION_ERROR}, status=400)
    song = StudioSong.objects.create(creator=profile, title=title, audio_file=audio, video_file=video,
        audio_duration=audio_duration,video_duration=video_duration,
        review_status=StudioSong.Review.DRAFT, rights_confirmed=False)
    _sync_studio_song_media_type(song)
    song.save(update_fields=["media_type"])
    _activity("creator.upload", f"{profile.artist_name} uploaded {song.title}", request.user, song,
        {"audio_bytes": audio.size if audio else 0, "video_bytes": video.size if video else 0})
    return JsonResponse({"song": _song_payload(song, True)}, status=201)


@require_POST
def studio_song_media(request, song_id):
    profile = _creator(request)
    if not profile: return JsonResponse({"error":"An active creator account is required."},status=403)
    try: song=profile.songs.get(pk=song_id)
    except StudioSong.DoesNotExist: return JsonResponse({"error":"Song not found."},status=404)
    kind=str(request.POST.get("kind",""));media=request.FILES.get("file")
    if kind not in ("audio","video","cover"): return JsonResponse({"error":"Select valid song media."},status=400)
    if request.POST.get("remove")=="1":
        field_name={"audio":"audio_file","video":"video_file","cover":"cover"}[kind]
        field=getattr(song,field_name)
        if field: field.delete(save=False)
        setattr(song,field_name,"")
        if kind=="audio": song.audio_duration=0;song.aligned=False
        elif kind=="video": song.video_duration=0;song.aligned=False
        _sync_studio_song_media_type(song)
        song.save()
        _activity("creator.media_removed",f"{profile.artist_name} removed {kind} media from {song.title}",request.user,song,{"kind":kind})
        return JsonResponse({"song":_song_payload(song,True)})
    if not media: return JsonResponse({"error":"Select a file to upload."},status=400)
    expected="audio/" if kind=="audio" else "video/" if kind=="video" else "image/"
    if not (media.content_type or "").startswith(expected): return JsonResponse({"error":f"The selected file must use a {kind} format."},status=400)
    settings=PlatformSettings.current()
    if media.size>settings.max_upload_mb*1024*1024: return JsonResponse({"error":f"The file must be smaller than {settings.max_upload_mb} MB."},status=413)
    try: duration=max(0,min(int(request.POST.get("duration",0)),86400))
    except (TypeError,ValueError): duration=0
    if kind=="audio" and duration<=0:
        duration=_audio_duration_seconds(media)
        if duration<=0: return JsonResponse({"error":_AUDIO_DURATION_ERROR},status=400)
    elif kind=="video" and duration<=0:
        duration=_video_duration_seconds(media)
        if duration<=0: return JsonResponse({"error":_VIDEO_DURATION_ERROR},status=400)
    field=song.audio_file if kind=="audio" else song.video_file if kind=="video" else song.cover
    if field: field.delete(save=False)
    if kind=="audio": song.audio_file=media
    elif kind=="video": song.video_file=media
    else: song.cover=media
    if kind=="audio": song.audio_duration=duration; song.aligned=False
    elif kind=="video": song.video_duration=duration; song.aligned=False
    _sync_studio_song_media_type(song)
    song.save()
    _activity("creator.media_replaced",f"{profile.artist_name} added {kind} media to {song.title}",request.user,song,{"kind":kind,"bytes":media.size})
    return JsonResponse({"song":_song_payload(song,True)})


def _activate_split_agreement(agreement):
    song = StudioSong.objects.select_for_update().get(pk=agreement.song_id)
    tomorrow = timezone.localdate() + timedelta(days=1)
    shares = list(agreement.shares.select_for_update())
    owner_only = _is_solo_owner_agreement(song, shares)
    current = StudioSplitAgreement.objects.select_for_update().filter(
        song=song,
        status=StudioSplitAgreement.Status.ACTIVE,
    ).order_by("-effective_from", "-version").first()
    effective_from = timezone.localdate() if owner_only else (
        max(tomorrow, current.effective_from) if current and current.effective_from else tomorrow
    )
    StudioSplitAgreement.objects.filter(
        song=song,
        status=StudioSplitAgreement.Status.ACTIVE,
    ).update(status=StudioSplitAgreement.Status.SUPERSEDED, effective_until=effective_from)
    agreement.status = StudioSplitAgreement.Status.ACTIVE
    agreement.effective_from = effective_from
    agreement.save(update_fields=("status", "effective_from"))
    _sync_song_splits_from_agreement(agreement)


def _sync_song_splits_from_agreement(agreement):
    song = agreement.song
    shares = list(agreement.shares.select_related("recipient").all())
    rows = song.splits if isinstance(song.splits, list) else []
    rows_by_email = {str(row.get("email", "")).strip().casefold(): row for row in rows if isinstance(row, dict)}
    for share in shares:
        row = rows_by_email.get(share.email.casefold())
        if row is not None:
            row.update({
                "name": share.name,
                "role": share.role,
                "pct": float(share.percentage),
                "email": share.email,
                "isOwner": share.recipient_id == song.creator_id,
                "status": "accepted" if share.accepted_at else "pending",
            })
    song.splits = list(rows_by_email.values())
    song.save(update_fields=("splits", "updated_at"))


@require_POST
def studio_song_split_propose(request, song_id):
    profile = _creator(request)
    if not profile:
        return JsonResponse({"error": "An active creator account is required."}, status=403)
    try:
        song = profile.songs.get(pk=song_id)
    except StudioSong.DoesNotExist:
        return JsonResponse({"error": "Song not found."}, status=404)
    data = _json_body(request)
    rows = data.get("splits") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not 1 <= len(rows) <= 25:
        return JsonResponse({"error": "Add between 1 and 25 rights holders before proposing a split."}, status=400)

    owner_email = request.user.email.strip().casefold()
    owner_rows = [row for row in rows if isinstance(row, dict) and row.get("isOwner") is True]
    if len(owner_rows) != 1:
        return JsonResponse({"error": "The proposal must include exactly one share for your creator account."}, status=400)

    normalized = []
    seen_emails = set()
    seen_recipients = set()
    total = Decimal("0")
    for row in rows:
        if not isinstance(row, dict):
            return JsonResponse({"error": "Each split entry must be an object."}, status=400)
        try:
            percentage = Decimal(str(row.get("pct", ""))).quantize(Decimal("0.01"))
        except (InvalidOperation, TypeError, ValueError):
            return JsonResponse({"error": "Enter a valid percentage for every rights holder."}, status=400)
        if not percentage.is_finite() or percentage <= 0 or percentage > 100:
            return JsonResponse({"error": "Each rights holder must receive a share greater than 0 and no more than 100%."}, status=400)
        role = str(row.get("role", "")).strip()[:40]
        if not role:
            return JsonResponse({"error": "Choose a role for every rights holder."}, status=400)

        is_owner = row.get("isOwner") is True
        if is_owner:
            recipient = profile
            email = owner_email
            name = profile.artist_name
        else:
            email = str(row.get("email", "")).strip().casefold()
            try:
                validate_email(email)
            except ValidationError:
                return JsonResponse({"error": "Enter a valid email address for each collaborator."}, status=400)
            if email == owner_email:
                return JsonResponse({"error": "Your creator account can only appear once in the split."}, status=400)
            matches = list(CreatorProfile.objects.select_related("user").filter(
                user__email__iexact=email,
                status=CreatorProfile.Status.ACTIVE,
            )[:2])
            if not matches:
                return JsonResponse({
                    "error": f"{email} needs an active Scooobi Creator account before you can propose a payable split."
                }, status=400)
            if len(matches) > 1:
                return JsonResponse({"error": f"More than one active creator account uses {email}; contact support before proposing a split."}, status=409)
            recipient = matches[0]
            name = str(row.get("name", "")).strip()[:100] or recipient.artist_name

        if email in seen_emails or recipient.pk in seen_recipients:
            return JsonResponse({"error": "Each creator account can appear only once in a split."}, status=400)
        seen_emails.add(email)
        seen_recipients.add(recipient.pk)
        total += percentage
        normalized.append({
            "recipient": recipient,
            "name": name,
            "email": email,
            "role": role,
            "percentage": percentage,
            "id": str(row.get("id", ""))[:80],
            "isOwner": is_owner,
        })

    if total != Decimal("100.00"):
        return JsonResponse({"error": "Split percentages must total exactly 100.00%."}, status=400)

    with transaction.atomic():
        song = StudioSong.objects.select_for_update().get(pk=song.pk)
        StudioSplitAgreement.objects.filter(
            song=song,
            status=StudioSplitAgreement.Status.PENDING,
        ).update(status=StudioSplitAgreement.Status.REJECTED)
        previous_version = StudioSplitAgreement.objects.filter(song=song).order_by("-version").values_list("version", flat=True).first() or 0
        agreement = StudioSplitAgreement.objects.create(
            song=song,
            proposed_by=profile,
            version=previous_version + 1,
        )
        split_rows = []
        for item in normalized:
            accepted_at = timezone.now() if item["isOwner"] else None
            share = StudioSplitShare.objects.create(
                agreement=agreement,
                recipient=item["recipient"],
                name=item["name"],
                email=item["email"],
                role=item["role"],
                percentage=item["percentage"],
                accepted_at=accepted_at,
            )
            split_rows.append({
                "id": item["id"] or str(share.pk),
                "name": item["name"],
                "role": item["role"],
                "pct": float(item["percentage"]),
                "email": item["email"],
                "isOwner": item["isOwner"],
                "status": "accepted" if accepted_at else "pending",
            })
            if not item["isOwner"]:
                ListenerNotification.objects.get_or_create(
                    user=item["recipient"].user,
                    source_key=f"split-invite:{share.pk}",
                    defaults={
                        "kind": ListenerNotification.Kind.ADMIN,
                        "title": "Song split proposal",
                        "body": f"{profile.artist_name} proposed a {item['percentage']}% share of {song.title} for you."[:180],
                        "target_url": "/studio/earn?tab=Invitations",
                    },
                )
        song.splits = split_rows
        song.save(update_fields=("splits", "updated_at"))
        if all(share.accepted_at for share in agreement.shares.all()):
            _activate_split_agreement(agreement)
    _activity("creator.split_proposed", f"{profile.artist_name} proposed splits for {song.title}", request.user, song,
        {"version": agreement.version, "shares": len(normalized)})
    return JsonResponse({
        "song": _song_payload(song, True),
        "agreement": {
            "version": agreement.version,
            "status": agreement.status,
            "effectiveFrom": agreement.effective_from.isoformat() if agreement.effective_from else None,
        },
    }, status=201)


@require_POST
def studio_split_invitation_respond(request, share_id):
    profile = _creator(request)
    if not profile:
        return JsonResponse({"error": "An active Creator account is required to accept or decline a split."}, status=403)
    data = _json_body(request)
    response = data.get("response") if isinstance(data, dict) else None
    if response not in ("accept", "decline"):
        return JsonResponse({"error": "Choose accept or decline."}, status=400)
    with transaction.atomic():
        try:
            share = StudioSplitShare.objects.select_for_update().select_related(
                "agreement", "agreement__song", "agreement__song__creator"
            ).get(pk=share_id, recipient=profile)
        except (StudioSplitShare.DoesNotExist, ValueError):
            return JsonResponse({"error": "Split invitation not found."}, status=404)
        agreement = StudioSplitAgreement.objects.select_for_update().get(pk=share.agreement_id)
        if agreement.status != StudioSplitAgreement.Status.PENDING or share.accepted_at:
            return JsonResponse({"error": "This split invitation is no longer awaiting your response."}, status=409)
        if response == "decline":
            agreement.status = StudioSplitAgreement.Status.REJECTED
            agreement.save(update_fields=("status",))
        else:
            if not profile.payout_number.strip():
                return JsonResponse({"error": "Add your personal payout number in Creator Studio settings before accepting a payable split."}, status=400)
            share.accepted_at = timezone.now()
            share.save(update_fields=("accepted_at",))
            if not agreement.shares.filter(accepted_at__isnull=True).exists():
                _activate_split_agreement(agreement)
            else:
                _sync_song_splits_from_agreement(agreement)
        ListenerNotification.objects.get_or_create(
            user=agreement.proposed_by.user,
            source_key=f"split-response:{share.pk}",
            defaults={
                "kind": ListenerNotification.Kind.ADMIN,
                "title": "Split proposal response",
                "body": f"{profile.artist_name} {'accepted' if response == 'accept' else 'declined'} the split proposal for {agreement.song.title}."[:180],
                "target_url": f"/studio/song/{agreement.song_id}?tab=Splits%20%26%20rights",
            },
        )
    return JsonResponse({
        "agreementStatus": agreement.status,
        "effectiveFrom": agreement.effective_from.isoformat() if agreement.effective_from else None,
    })


@require_POST
def studio_song_update(request, song_id):
    profile = _creator(request)
    if not profile: return JsonResponse({"error": "An active creator account is required."}, status=403)
    try: song = profile.songs.get(pk=song_id)
    except StudioSong.DoesNotExist: return JsonResponse({"error": "Song not found."}, status=404)
    data = _json_body(request)
    if not isinstance(data, dict): return JsonResponse({"error": "Invalid request body."}, status=400)
    if "splits" in data:
        return JsonResponse({"error": "Use the split proposal flow so each rights holder can accept their share."}, status=400)
    fields = {"title": ("title", 120), "desc": ("description", 1200), "background": ("background", 3000), "genre": ("genre",64), "language": ("language",64), "explicit": ("explicit",None), "isrc": ("isrc",20), "owner": ("master_owner",200), "pline": ("pline",200), "license": ("license",100), "rightsConfirmed": ("rights_confirmed",None), "radio": ("radio_enabled",None), "lyrics": ("lyrics",None), "credits": ("credits",None), "tags": ("tags",None), "offset": ("offset",None), "aligned": ("aligned",None)}
    for source, (target, maxlen) in fields.items():
        if source in data:
            value = data[source]
            if maxlen and isinstance(value, str): value = value[:maxlen]
            setattr(song, target, value)
    if "visibility" in data:
        visibility = data["visibility"]
        if visibility not in (StudioSong.Visibility.DRAFT, StudioSong.Visibility.PRIVATE) and not (
            visibility == song.visibility and song.review_status == StudioSong.Review.APPROVED
        ):
            return JsonResponse({"error":"Public releases must pass through the review workflow."},status=400)
        song.visibility=visibility
    if "albumId" in data:
        album=profile.albums.filter(pk=data["albumId"]).first() if data["albumId"] else None
        song.albums.clear()
        if album: album.songs.add(song)
    if data.get("releaseDate"):
        try: song.release_date = date.fromisoformat(data["releaseDate"])
        except (TypeError, ValueError): return JsonResponse({"error": "Enter a valid release date."}, status=400)
    if "duration" in data: song.audio_duration = max(0, min(int(data["duration"] or 0), 86400))
    if "videoDuration" in data: song.video_duration = max(0, min(int(data["videoDuration"] or 0), 86400))
    song.save()
    _activity("creator.song_updated", f"{profile.artist_name} updated {song.title}", request.user, song)
    return JsonResponse({"song": _song_payload(song, True)})


@require_POST
def studio_album_save(request,album_id=None):
    profile=_creator(request)
    if not profile: return JsonResponse({"error":"An active creator account is required."},status=403)
    data=_json_body(request)
    if not isinstance(data,dict): return JsonResponse({"error":"Invalid request body."},status=400)
    if album_id:
        album,_=StudioAlbum.objects.get_or_create(pk=album_id,defaults={"creator":profile})
        if album.creator_id!=profile.pk: return JsonResponse({"error":"Album not found."},status=404)
    else:
        requested_id=data.get("id")
        try:
            if requested_id:
                album,_=StudioAlbum.objects.get_or_create(pk=requested_id,defaults={"creator":profile})
                if album.creator_id!=profile.pk: return JsonResponse({"error":"Album not found."},status=404)
            else:
                album=StudioAlbum(creator=profile)
        except (ValueError,TypeError,ValidationError): return JsonResponse({"error":"Album ID is invalid."},status=400)
    for key,field,maxlen in (("title","title",120),("desc","description",1200),("kind","kind",12),("label","label",120),("upc","upc",32)):
        if key in data: setattr(album,field,str(data[key])[:maxlen])
    if "visibility" in data:
        if data["visibility"] not in ("draft","private","public"): return JsonResponse({"error":"Invalid album visibility."},status=400)
        album.visibility=data["visibility"]
    if "releaseDate" in data:
        try: album.release_date=date.fromisoformat(data["releaseDate"]) if data["releaseDate"] else None
        except (TypeError,ValueError): return JsonResponse({"error":"Enter a valid album release date."},status=400)
    if "credits" in data: album.credits=data["credits"] if isinstance(data["credits"],list) else []
    album.save()
    if "songIds" in data: album.songs.set(profile.songs.filter(pk__in=data["songIds"]))
    _activity("creator.album_saved",f"{profile.artist_name} saved album {album.title}",request.user,album)
    return JsonResponse({"album":_album_payload(album)})


@require_POST
def studio_album_delete(request,album_id):
    profile=_creator(request)
    if not profile: return JsonResponse({"error":"An active creator account is required."},status=403)
    try: album=profile.albums.get(pk=album_id)
    except StudioAlbum.DoesNotExist: return JsonResponse({"error":"Album not found."},status=404)
    label=album.title
    if album.cover: album.cover.delete(save=False)
    album.delete();_activity("creator.album_deleted",f"{profile.artist_name} deleted album {label}",request.user,profile,{"title":label})
    return JsonResponse({"deleted":True})


@require_POST
def studio_song_delete(request,song_id):
    profile=_creator(request)
    if not profile: return JsonResponse({"error":"An active creator account is required."},status=403)
    try: song=profile.songs.get(pk=song_id)
    except StudioSong.DoesNotExist: return JsonResponse({"error":"Song not found."},status=404)
    label=song.title
    for field in (song.audio_file,song.video_file,song.cover):
        if field: field.delete(save=False)
    song.delete()
    _activity("creator.release_deleted",f"{profile.artist_name} deleted draft {label}",request.user,profile,{"title":label})
    return JsonResponse({"deleted":True})


@require_POST
def studio_submit(request, song_id):
    profile = _creator(request)
    if not profile: return JsonResponse({"error": "An active creator account is required."}, status=403)
    settings = PlatformSettings.current()
    try: song = profile.songs.get(pk=song_id)
    except StudioSong.DoesNotExist: return JsonResponse({"error": "Song not found."}, status=404)
    data = _json_body(request)
    if not isinstance(data, dict):
        return JsonResponse({"error": "Invalid request body."}, status=400)
    visibility = data.get("visibility", "public")
    if visibility not in ("public", "private", "scheduled"): return JsonResponse({"error": "Choose a valid release visibility."}, status=400)
    if not song.audio_file and not song.video_file:
        return JsonResponse({"error": "Upload an audio or video file before submitting."}, status=400)
    if not song.rights_confirmed: return JsonResponse({"error": "Confirm your rights before submitting for review."}, status=400)
    duration_fields = []
    if song.audio_file and song.audio_duration <= 0:
        song.audio_duration = _audio_duration_seconds(song.audio_file)
        if song.audio_duration <= 0:
            return JsonResponse({"error": _AUDIO_DURATION_ERROR}, status=400)
        duration_fields.append("audio_duration")
    if song.video_file and song.video_duration <= 0:
        song.video_duration = _video_duration_seconds(song.video_file)
        if song.video_duration <= 0:
            return JsonResponse({"error": _VIDEO_DURATION_ERROR}, status=400)
        duration_fields.append("video_duration")
    if duration_fields:
        song.save(update_fields=(*duration_fields, "updated_at"))
    schedule = None
    if visibility == "scheduled":
        schedule = parse_datetime(str(data.get("publishAt", "")))
        if not schedule:
            return JsonResponse({"error": "Choose a valid scheduled release date and time."}, status=400)
        if timezone.is_naive(schedule): schedule = timezone.make_aware(schedule, timezone.get_current_timezone())
        if schedule <= timezone.now(): return JsonResponse({"error": "Scheduled release time must be in the future."}, status=400)
    release_day = schedule.date() if schedule else timezone.localdate()
    if not song.split_agreements.filter(status=StudioSplitAgreement.Status.ACTIVE).exists():
        rows = song.splits if isinstance(song.splits, list) else []
        try:
            owner_only_percentage = Decimal(str(rows[0].get("pct", 0) or 0)) if len(rows) == 1 and isinstance(rows[0], dict) else Decimal("0")
        except (InvalidOperation, TypeError, ValueError):
            owner_only_percentage = Decimal("0")
        is_owner_only = not rows or (
            len(rows) == 1
            and isinstance(rows[0], dict)
            and owner_only_percentage == Decimal("100")
            and (
                rows[0].get("isOwner") is True
                or str(rows[0].get("email", "")).strip().casefold() == request.user.email.strip().casefold()
                or str(rows[0].get("name", "")).strip().casefold() == profile.artist_name.casefold()
            )
        )
        if not is_owner_only:
            return JsonResponse({"error": "All rights holders must accept a valid 100% split before this release can be submitted."}, status=400)
        with transaction.atomic():
            agreement = StudioSplitAgreement.objects.create(
                song=song,
                proposed_by=profile,
                version=(song.split_agreements.order_by("-version").values_list("version", flat=True).first() or 0) + 1,
                status=StudioSplitAgreement.Status.ACTIVE,
                effective_from=timezone.localdate(),
            )
            StudioSplitShare.objects.create(
                agreement=agreement,
                recipient=profile,
                name=profile.artist_name,
                email=request.user.email.strip().casefold(),
                role="Performer",
                percentage=Decimal("100.00"),
                accepted_at=timezone.now(),
            )
            song.splits = [{
                "id": str(agreement.pk),
                "name": profile.artist_name,
                "role": "Performer",
                "pct": 100,
                "email": request.user.email.strip().casefold(),
                "isOwner": True,
                "status": "accepted",
            }]
            song.save(update_fields=("splits", "updated_at"))
    if visibility in ("public", "scheduled"):
        issues = _song_review_issues(song, release_day, require_effective=visibility == "scheduled")
        if issues:
            return JsonResponse({"error": issues[0], "checks": issues}, status=400)
    song.requested_visibility = visibility
    if visibility == "scheduled":
        song.publish_at = schedule
    else:
        song.publish_at = None
    needs_review = settings.require_review and song.review_status != StudioSong.Review.APPROVED
    if needs_review:
        if song.review_status != StudioSong.Review.PENDING:
            song.submitted_at = timezone.now()
            song.reviewed_at = None
            song.review_note = ""
        song.visibility = StudioSong.Visibility.DRAFT
        song.review_status = StudioSong.Review.PENDING
    else:
        if not song.submitted_at:
            song.submitted_at = timezone.now()
        song.review_status = StudioSong.Review.APPROVED
        song.visibility = visibility
        if not song.live_at:
            song.live_at = timezone.now()
    song.save()
    _activity("creator.release_submitted", f"{profile.artist_name} submitted {song.title} for release", request.user, song,
        {"visibility": visibility, "review_required": settings.require_review})
    return JsonResponse({"song": _song_payload(song, True)})


def _podcast_request_data(request):
    if request.content_type.startswith("multipart/form-data"):
        return request.POST.dict()
    return _json_body(request)


def _podcast_upload_error(upload, kind, max_bytes):
    if not upload:
        return ""
    extension = Path(upload.name).suffix.lower()
    if kind == "audio":
        valid = extension in {".mp3", ".m4a", ".aac", ".wav", ".ogg", ".opus"} and (upload.content_type or "").startswith("audio/")
        label = "audio"
    else:
        valid = extension in {".jpg", ".jpeg", ".png", ".webp"} and (upload.content_type or "").startswith("image/")
        label = "image"
    if not valid:
        return f"Choose a supported {label} file."
    if upload.size > max_bytes:
        return f"The {label} file exceeds the platform upload limit."
    return ""


def _podcast_bool(value):
    if isinstance(value, bool):
        return value
    if value in ("true", "1", 1):
        return True
    if value in ("false", "0", 0):
        return False
    return None


def _podcast_episode_payload(episode, private=False):
    payload = {
        "id": str(episode.pk), "title": episode.title, "description": episode.description,
        "audioId": episode.audio_file.url if episode.audio_file else None, "duration": episode.duration,
        "releaseDate": episode.release_date.isoformat() if episode.release_date else "",
    }
    if private:
        payload.update({
            "reviewStatus": episode.review_status, "reviewNote": episode.review_note,
            "submittedAt": episode.submitted_at.isoformat() if episode.submitted_at else None,
        })
    return payload


def _podcast_show_payload(show, private=False):
    episodes = show.episodes.all()
    if not private:
        episodes = episodes.filter(review_status=PodcastEpisode.Review.APPROVED)
    payload = {
        "id": str(show.pk), "title": show.title, "description": show.description,
        "category": show.category, "language": show.language, "explicit": show.explicit,
        "coverId": show.cover.url if show.cover else None, "creatorName": show.creator.artist_name,
        "episodes": [_podcast_episode_payload(episode, private) for episode in episodes],
    }
    if private:
        payload.update({
            "reviewStatus": show.review_status, "reviewNote": show.review_note,
            "submittedAt": show.submitted_at.isoformat() if show.submitted_at else None,
        })
    return payload


@require_GET
def studio_podcasts(request):
    profile = _creator(request)
    if not profile:
        return JsonResponse({"error": "An active creator account is required."}, status=403)
    shows = profile.podcast_shows.prefetch_related("episodes")
    return JsonResponse({"shows": [_podcast_show_payload(show, True) for show in shows]})


@require_POST
def studio_podcast_show_save(request, show_id=None):
    profile = _creator(request)
    if not profile:
        return JsonResponse({"error": "An active creator account is required."}, status=403)
    data = _podcast_request_data(request)
    if not isinstance(data, dict):
        return JsonResponse({"error": "Invalid request body."}, status=400)
    if show_id:
        show = profile.podcast_shows.filter(pk=show_id).first()
        if not show:
            return JsonResponse({"error": "Podcast show not found."}, status=404)
    else:
        show = PodcastShow(creator=profile)
    for key, maximum in (("title", 120), ("description", 1200), ("category", 64), ("language", 64)):
        if key in data:
            value = str(data[key]).strip()
            setattr(show, key, value[:maximum])
    if not show.title or not show.category or not show.language:
        return JsonResponse({"error": "Enter a show title, category, and language."}, status=400)
    if "explicit" in data:
        explicit = _podcast_bool(data["explicit"])
        if explicit is None:
            return JsonResponse({"error": "Explicit content must be true or false."}, status=400)
        show.explicit = explicit
    cover = request.FILES.get("cover")
    platform = PlatformSettings.current()
    if cover and not platform.uploads_enabled:
        return JsonResponse({"error": "Uploads are paused by the platform."}, status=403)
    upload_error = _podcast_upload_error(cover, "image", platform.max_upload_mb * 1024 * 1024)
    if upload_error:
        return JsonResponse({"error": upload_error}, status=400)
    if show.pk and show.review_status != PodcastShow.Review.DRAFT:
        show.review_status = PodcastShow.Review.DRAFT
        show.review_note = ""
        show.submitted_at = None
        show.approved_at = None
    if cover:
        if show.cover:
            show.cover.delete(save=False)
        show.cover = cover
    show.save()
    _activity("creator.podcast_show_saved", f"{profile.artist_name} saved podcast show {show.title}", request.user, show)
    return JsonResponse({"show": _podcast_show_payload(show, True)}, status=201 if not show_id else 200)


@require_POST
def studio_podcast_show_submit(request, show_id):
    profile = _creator(request)
    if not profile:
        return JsonResponse({"error": "An active creator account is required."}, status=403)
    show = profile.podcast_shows.filter(pk=show_id).first()
    if not show:
        return JsonResponse({"error": "Podcast show not found."}, status=404)
    if not show.cover:
        return JsonResponse({"error": "Add square cover art before submitting the show."}, status=400)
    if len(show.title) < 3 or len(show.description.strip()) < 20:
        return JsonResponse({"error": "Add a clear show title and a description of at least 20 characters."}, status=400)
    if show.review_status == PodcastShow.Review.PENDING:
        return JsonResponse({"error": "This show is already waiting for review."}, status=409)
    show.review_status = PodcastShow.Review.PENDING
    show.review_note = ""
    show.submitted_at = timezone.now()
    show.approved_at = None
    show.save(update_fields=["review_status", "review_note", "submitted_at", "approved_at", "updated_at"])
    _activity("creator.podcast_show_submitted", f"{profile.artist_name} submitted podcast show {show.title}", request.user, show)
    return JsonResponse({"show": _podcast_show_payload(show, True)})


@require_POST
def studio_podcast_episode_save(request, show_id, episode_id=None):
    profile = _creator(request)
    if not profile:
        return JsonResponse({"error": "An active creator account is required."}, status=403)
    show = profile.podcast_shows.filter(pk=show_id).first()
    if not show:
        return JsonResponse({"error": "Podcast show not found."}, status=404)
    data = _podcast_request_data(request)
    if not isinstance(data, dict):
        return JsonResponse({"error": "Invalid request body."}, status=400)
    if episode_id:
        episode = show.episodes.filter(pk=episode_id).first()
        if not episode:
            return JsonResponse({"error": "Podcast episode not found."}, status=404)
    else:
        episode = PodcastEpisode(show=show)
    if "title" in data:
        episode.title = str(data["title"]).strip()[:120]
    if "description" in data:
        episode.description = str(data["description"]).strip()[:1200]
    if "duration" in data:
        try:
            duration = int(data["duration"])
        except (TypeError, ValueError):
            return JsonResponse({"error": "Enter the episode duration in seconds."}, status=400)
        if duration < 0 or duration > 86400:
            return JsonResponse({"error": "Episode duration must be between 0 and 24 hours."}, status=400)
        episode.duration = duration
    if "releaseDate" in data:
        value = str(data["releaseDate"]).strip()
        try:
            release_date = date.fromisoformat(value) if value else None
        except ValueError:
            return JsonResponse({"error": "Choose a valid episode release date."}, status=400)
        episode.release_date = release_date
    if not episode.title:
        return JsonResponse({"error": "Enter an episode title."}, status=400)
    audio = request.FILES.get("audio")
    platform = PlatformSettings.current()
    if audio and not platform.uploads_enabled:
        return JsonResponse({"error": "Uploads are paused by the platform."}, status=403)
    upload_error = _podcast_upload_error(audio, "audio", platform.max_upload_mb * 1024 * 1024)
    if upload_error:
        return JsonResponse({"error": upload_error}, status=400)
    if episode.pk and episode.review_status != PodcastEpisode.Review.DRAFT:
        episode.review_status = PodcastEpisode.Review.DRAFT
        episode.review_note = ""
        episode.submitted_at = None
        episode.approved_at = None
    if audio:
        if episode.audio_file:
            episode.audio_file.delete(save=False)
        episode.audio_file = audio
    episode.save()
    _activity("creator.podcast_episode_saved", f"{profile.artist_name} saved podcast episode {episode.title}", request.user, episode)
    return JsonResponse({"episode": _podcast_episode_payload(episode, True)}, status=201 if not episode_id else 200)


@require_POST
def studio_podcast_episode_submit(request, show_id, episode_id):
    profile = _creator(request)
    if not profile:
        return JsonResponse({"error": "An active creator account is required."}, status=403)
    episode = PodcastEpisode.objects.filter(pk=episode_id, show_id=show_id, show__creator=profile).select_related("show").first()
    if not episode:
        return JsonResponse({"error": "Podcast episode not found."}, status=404)
    if episode.show.review_status != PodcastShow.Review.APPROVED:
        return JsonResponse({"error": "The show must be approved before submitting episodes."}, status=400)
    if not episode.audio_file or episode.duration <= 0 or len(episode.description.strip()) < 10:
        return JsonResponse({"error": "Add an audio file, duration, and episode description before submitting."}, status=400)
    if episode.review_status == PodcastEpisode.Review.PENDING:
        return JsonResponse({"error": "This episode is already waiting for review."}, status=409)
    episode.review_status = PodcastEpisode.Review.PENDING
    episode.review_note = ""
    episode.submitted_at = timezone.now()
    episode.approved_at = None
    episode.save(update_fields=["review_status", "review_note", "submitted_at", "approved_at", "updated_at"])
    _activity("creator.podcast_episode_submitted", f"{profile.artist_name} submitted podcast episode {episode.title}", request.user, episode)
    return JsonResponse({"episode": _podcast_episode_payload(episode, True)})


@require_GET
def listener_podcasts(request):
    shows = PodcastShow.objects.filter(
        creator__status=CreatorProfile.Status.ACTIVE,
        review_status=PodcastShow.Review.APPROVED,
        episodes__review_status=PodcastEpisode.Review.APPROVED,
    ).select_related("creator").prefetch_related("episodes").order_by("title")
    return JsonResponse({"shows": [_podcast_show_payload(show) for show in shows.distinct()]})


@require_GET
def listener_podcast_detail(request, show_id):
    show = PodcastShow.objects.filter(
        pk=show_id, creator__status=CreatorProfile.Status.ACTIVE,
        review_status=PodcastShow.Review.APPROVED,
        episodes__review_status=PodcastEpisode.Review.APPROVED,
    ).select_related("creator").prefetch_related("episodes").first()
    if not show:
        return JsonResponse({"error": "Podcast show not found."}, status=404)
    payload = _podcast_show_payload(show)
    if request.user.is_authenticated:
        payload["following"] = ListenerPodcastFollow.objects.filter(user=request.user, show=show).exists()
        saved_episode_ids = {str(episode_id) for episode_id in ListenerPodcastEpisodeSave.objects.filter(
            user=request.user, episode__show=show,
            episode__review_status=PodcastEpisode.Review.APPROVED,
            episode__audio_file__gt="",
        ).values_list("episode_id", flat=True)}
        for episode in payload["episodes"]:
            episode["saved"] = episode["id"] in saved_episode_ids
    return JsonResponse({"show": payload})


@require_POST
def listener_podcast_follow(request, show_id):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Log in to follow podcast shows."}, status=401)
    data = _json_body(request)
    if not isinstance(data, dict) or type(data.get("following")) is not bool:
        return JsonResponse({"error": "Choose whether to follow this show."}, status=400)
    show = PodcastShow.objects.filter(
        pk=show_id,
        creator__status=CreatorProfile.Status.ACTIVE,
        review_status=PodcastShow.Review.APPROVED,
        episodes__review_status=PodcastEpisode.Review.APPROVED,
        episodes__audio_file__gt="",
    ).distinct().first()
    if not show:
        return JsonResponse({"error": "Podcast show not found."}, status=404)
    if data["following"]:
        ListenerPodcastFollow.objects.get_or_create(user=request.user, show=show)
    else:
        ListenerPodcastFollow.objects.filter(user=request.user, show=show).delete()
    return JsonResponse({"following": data["following"]})


@require_POST
def listener_podcast_episode_save(request, episode_id):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Log in to save podcast episodes."}, status=401)
    data = _json_body(request)
    if not isinstance(data, dict) or type(data.get("saved")) is not bool:
        return JsonResponse({"error": "Choose whether to save this episode."}, status=400)
    episode = PodcastEpisode.objects.filter(
        pk=episode_id,
        show__creator__status=CreatorProfile.Status.ACTIVE,
        show__review_status=PodcastShow.Review.APPROVED,
        review_status=PodcastEpisode.Review.APPROVED,
        audio_file__gt="",
    ).select_related("show").first()
    if not episode:
        return JsonResponse({"error": "Podcast episode not found."}, status=404)
    if data["saved"]:
        ListenerPodcastEpisodeSave.objects.get_or_create(user=request.user, episode=episode)
    else:
        ListenerPodcastEpisodeSave.objects.filter(user=request.user, episode=episode).delete()
    return JsonResponse({"saved": data["saved"]})


@require_GET
def listener_stations(request):
    now = timezone.now()
    radio_songs = StudioSong.objects.filter(
        creator__status=CreatorProfile.Status.ACTIVE,
        review_status=StudioSong.Review.APPROVED,
        visibility__in=[StudioSong.Visibility.PUBLIC, StudioSong.Visibility.SCHEDULED],
        radio_enabled=True,
        takedown=False,
    ).exclude(audio_file="").filter(Q(publish_at__isnull=True) | Q(publish_at__lte=now)).order_by("-live_at", "title")
    creators = CreatorProfile.objects.filter(
        status=CreatorProfile.Status.ACTIVE,
        radio_enabled=True,
        songs__in=radio_songs,
    ).distinct().order_by("artist_name").prefetch_related(Prefetch("songs", queryset=radio_songs))
    rows = []
    for creator in creators:
        songs = list(creator.songs.all())
        if not songs:
            continue
        rows.append({
            "id": str(creator.pk),
            "creatorId": creator.pk,
            "name": creator.radio_title.strip() or f"{creator.artist_name} Radio",
            "artistName": creator.artist_name,
            "description": creator.radio_description.strip() or f"Radio by {creator.artist_name}",
            "avatarId": creator.avatar.url if creator.avatar else None,
            "fallbackImageId": songs[0].cover.url if songs[0].cover else None,
            "trackIds": [f"b_{song.pk}" for song in songs],
        })
    return JsonResponse({"stations": rows})


@require_GET
def listener_catalog(request):
    now = timezone.now()
    songs = list(StudioSong.objects.filter(creator__status=CreatorProfile.Status.ACTIVE, review_status=StudioSong.Review.APPROVED,
        visibility__in=[StudioSong.Visibility.PUBLIC, StudioSong.Visibility.SCHEDULED], takedown=False).filter(Q(publish_at__isnull=True)|Q(publish_at__lte=now)).select_related("creator").prefetch_related("albums").annotate(stream_total=Count("counted_streams")))
    scored=[]
    for song in songs:
        days=max(0,(now-song.live_at).total_seconds()/86400) if song.live_at else 90
        streams=song.stream_total
        score=(1/(1+days/14))*1.2 + min(1.0, streams/100)*0.35 + (0.25 if streams < 5 else 0)
        scored.append((score,song))
    # Keep every approved release in the listener catalog so newly approved songs
    # can appear on the home page even when the artist already has other releases.
    ranked=[song for _,song in sorted(scored,key=lambda pair:pair[0],reverse=True)]
    song_ids = [song.pk for song in ranked]
    creator_ids = {song.creator_id for song in ranked}
    since = timezone.localdate() - timedelta(days=29)
    recent_streams = CountedStream.objects.filter(song_id__in=song_ids, day__gte=since)
    monthly_listeners = dict(recent_streams
        .values("song__creator_id").annotate(total=Count("listener_key", distinct=True))
        .values_list("song__creator_id", "total"))
    song_listeners = dict(recent_streams
        .values("song_id").annotate(total=Count("listener_key", distinct=True))
        .values_list("song_id", "total"))
    public_albums_by_song = {}
    album_song_streams = {}
    for song in ranked:
        album = next((release for release in song.albums.all()
            if release.visibility == StudioAlbum.Visibility.PUBLIC), None)
        if album:
            public_albums_by_song[song.pk] = album
            album_song_streams[album.pk] = album_song_streams.get(album.pk, 0) + song.stream_total
    album_ids = list(album_song_streams)
    album_listeners = dict(CountedStream.objects.filter(
        song_id__in=song_ids, day__gte=since, song__albums__pk__in=album_ids,
        song__albums__visibility=StudioAlbum.Visibility.PUBLIC,
    ).values("song__albums__id").annotate(total=Count("listener_key", distinct=True))
        .values_list("song__albums__id", "total"))
    album_likes = dict(ListenerTrackAffinity.objects.filter(
        song_id__in=song_ids, liked=True, song__albums__pk__in=album_ids,
        song__albums__visibility=StudioAlbum.Visibility.PUBLIC,
    ).values("song__albums__id").annotate(total=Count("user_id", distinct=True))
        .values_list("song__albums__id", "total"))
    album_saves = dict(ListenerAlbumSave.objects.filter(album_id__in=album_ids)
        .values("album_id").annotate(total=Count("id")).values_list("album_id", "total"))
    follower_counts = dict(CreatorFollow.objects.filter(creator_id__in=creator_ids)
        .values("creator_id").annotate(total=Count("id")).values_list("creator_id", "total"))
    followed_ids = set(CreatorFollow.objects.filter(user=request.user, creator_id__in=creator_ids)
        .values_list("creator_id", flat=True)) if request.user.is_authenticated else set()
    rows = []
    for song in ranked:
        album = public_albums_by_song.get(song.pk)
        creator = song.creator
        rows.append({**_song_payload(song), "artist": creator.artist_name, "artistId": creator.pk,
            "album": album.title if album else f"{song.title} (Single)", "albumId": str(album.pk) if album else None,
            "albumInfo": {"kind": album.kind, "description": album.description,
                "releaseDate": album.release_date.isoformat() if album.release_date else "",
                "coverId": album.cover.url if album.cover else None, "label": album.label,
                "stats": {"plays": album_song_streams.get(album.pk, 0),
                    "listeners": album_listeners.get(album.pk, 0), "likes": album_likes.get(album.pk, 0),
                    "saves": album_saves.get(album.pk, 0)}} if album else None,
            "albumCredits": album.credits if album else [],
            "artistInfo": {"id": creator.pk, "bio": creator.bio, "avatarId": creator.avatar.url if creator.avatar else None,
                "bannerId": creator.banner.url if creator.banner else None,
                "verified": creator.identity_status == CreatorProfile.IdentityStatus.APPROVED,
                "monthlyListeners": monthly_listeners.get(creator.pk, 0), "followers": follower_counts.get(creator.pk, 0),
                "isFollowing": creator.pk in followed_ids,
                "links": {"instagram": creator.instagram, "x": creator.x_url, "youtube": creator.youtube, "website": creator.website}},
            "listeners": song_listeners.get(song.pk, 0),
            "plays": song.stream_total, "score": round(next((value for value, item in scored if item.pk == song.pk), 0), 4)})
    return JsonResponse({"songs": rows})


@require_GET
def listener_artist_profile(request, route_id):
    route_slug = re.sub(r"[^a-z0-9]+", "-", route_id.casefold()).strip("-")
    if route_slug.startswith("b-"):
        route_slug = route_slug[2:]
    creators = CreatorProfile.objects.filter(
        status=CreatorProfile.Status.ACTIVE,
        identity_status=CreatorProfile.IdentityStatus.APPROVED,
    )
    matching_creators = [
        creator for creator in creators
        if re.sub(r"[^a-z0-9]+", "-", creator.artist_name.casefold()).strip("-") == route_slug
    ]
    if len(matching_creators) != 1:
        return JsonResponse({"error": "This artist profile is not available."}, status=404)

    creator = matching_creators[0]
    now = timezone.now()
    since = timezone.localdate() - timedelta(days=29)
    published_songs = StudioSong.objects.filter(
        creator=creator,
        review_status=StudioSong.Review.APPROVED,
        visibility__in=(StudioSong.Visibility.PUBLIC, StudioSong.Visibility.SCHEDULED),
        takedown=False,
    ).filter(Q(publish_at__isnull=True) | Q(publish_at__lte=now))
    monthly_listeners = CountedStream.objects.filter(
        song__in=published_songs,
        day__gte=since,
    ).values("listener_key").distinct().count()
    return JsonResponse({
        "artist": {"id": creator.pk, "name": creator.artist_name},
        "profile": {
            "id": creator.pk,
            "bio": creator.bio,
            "avatarId": creator.avatar.url if creator.avatar else None,
            "bannerId": creator.banner.url if creator.banner else None,
            "verified": True,
            "monthlyListeners": monthly_listeners,
            "followers": CreatorFollow.objects.filter(creator=creator).count(),
            "isFollowing": request.user.is_authenticated and CreatorFollow.objects.filter(
                user=request.user, creator=creator
            ).exists(),
            "links": {
                "instagram": creator.instagram,
                "x": creator.x_url,
                "youtube": creator.youtube,
                "website": creator.website,
            },
        },
    })


@require_GET
def listener_top_100(request):
    period_days = {"week": 7, "month": 30}
    period = request.GET.get("period", "week")
    if period not in period_days:
        return JsonResponse({"error": "Period must be week or month."}, status=400)

    now = timezone.now()
    today = timezone.localdate()
    eligible = StudioSong.objects.filter(
        creator__status=CreatorProfile.Status.ACTIVE,
        review_status=StudioSong.Review.APPROVED,
        visibility__in=(StudioSong.Visibility.PUBLIC, StudioSong.Visibility.SCHEDULED),
        takedown=False,
    ).filter(Q(publish_at__isnull=True) | Q(publish_at__lte=now)).exclude(audio_file="")
    countries = list(eligible.exclude(creator__country="").order_by("creator__country").values_list("creator__country", flat=True).distinct())
    genres = list(eligible.exclude(genre="").order_by("genre").values_list("genre", flat=True).distinct())

    country = request.GET.get("country", "").strip()
    genre = request.GET.get("genre", "").strip()
    filtered_songs = eligible
    if country:
        filtered_songs = filtered_songs.filter(creator__country__iexact=country)
    if genre:
        filtered_songs = filtered_songs.filter(genre__iexact=genre)

    since = today - timedelta(days=period_days[period] - 1)
    ranked = list(
        CountedStream.objects.filter(song__in=filtered_songs, day__gte=since, day__lte=today)
        .values("song_id").annotate(streams=Count("id"))
        .order_by("-streams", "song_id")[:100]
    )
    song_ids = [row["song_id"] for row in ranked]
    songs = StudioSong.objects.filter(pk__in=song_ids).select_related("creator").prefetch_related("albums")
    songs_by_id = {song.pk: song for song in songs}
    listener_counts = dict(
        CountedStream.objects.filter(song_id__in=song_ids, day__gte=since, day__lte=today)
        .values("song_id").annotate(total=Count("listener_key", distinct=True))
        .values_list("song_id", "total")
    )
    rows = []
    for rank, record in enumerate(ranked, start=1):
        song = songs_by_id[record["song_id"]]
        album = next((release for release in song.albums.all()
            if release.visibility == StudioAlbum.Visibility.PUBLIC), None)
        rows.append({
            **_song_payload(song),
            "id": f"b_{song.pk}",
            "artist": song.creator.artist_name,
            "country": song.creator.country,
            "album": album.title if album else f"{song.title} (Single)",
            "albumId": str(album.pk) if album else None,
            "coverId": album.cover.url if album and album.cover else (song.cover.url if song.cover else None),
            "rank": rank,
            "streams": record["streams"],
            "listeners": listener_counts.get(song.pk, 0),
        })
    return JsonResponse({"period": period, "days": period_days[period], "country": country, "genre": genre,
        "countries": countries, "genres": genres, "songs": rows})


@require_GET
def listener_popular_artists(request):
    period_days = {"day": 1, "week": 7, "month": 30}
    period = request.GET.get("period", "week")
    if period not in period_days:
        return JsonResponse({"error": "Period must be day, week, or month."}, status=400)

    today = timezone.localdate()
    start_day = today - timedelta(days=period_days[period] - 1)
    now = timezone.now()
    ranked = list(
        CountedStream.objects.filter(
            day__gte=start_day,
            day__lte=today,
            song__creator__status=CreatorProfile.Status.ACTIVE,
            song__review_status=StudioSong.Review.APPROVED,
            song__visibility__in=(StudioSong.Visibility.PUBLIC, StudioSong.Visibility.SCHEDULED),
            song__takedown=False,
        )
        .filter(Q(song__publish_at__isnull=True) | Q(song__publish_at__lte=now))
        .exclude(song__audio_file="")
        .values("song__creator_id", "song__creator__artist_name")
        .annotate(streams=Count("id"))
        .order_by("-streams", "song__creator__artist_name")[:50]
    )
    creators = CreatorProfile.objects.filter(
        pk__in=[row["song__creator_id"] for row in ranked]
    ).in_bulk()
    return JsonResponse({
        "period": period,
        "days": period_days[period],
        "artists": [
            {
                "id": row["song__creator_id"],
                "routeId": "b-" + re.sub(r"[^a-z0-9]+", "-", row["song__creator__artist_name"].casefold()).strip("-"),
                "name": row["song__creator__artist_name"],
                "imageId": creators[row["song__creator_id"]].avatar.url
                if creators[row["song__creator_id"]].avatar else None,
                "streams": row["streams"],
            }
            for row in ranked
            if row["song__creator_id"] in creators
        ],
    })


@require_GET
def listener_search(request):
    query = " ".join(request.GET.get("q", "").split()).strip()
    if len(query) > 120:
        return JsonResponse({"error": "Search terms must be 120 characters or fewer."}, status=400)

    now = timezone.now()
    normalized_query = re.sub(r"\s+", " ", query.casefold())
    private_session = request.user.is_authenticated and UserProfile.objects.filter(
        user=request.user, private_session=True
    ).exists()
    cache = None
    if len(normalized_query) >= 2 and request.user.is_authenticated and not private_session:
        cache = ListenerSearchCache.objects.filter(
            user=request.user,
            normalized_query=normalized_query,
            updated_at__gte=now - timedelta(minutes=5),
        ).first()

    public_songs = StudioSong.objects.filter(
        creator__status=CreatorProfile.Status.ACTIVE,
        review_status=StudioSong.Review.APPROVED,
        visibility__in=(StudioSong.Visibility.PUBLIC, StudioSong.Visibility.SCHEDULED),
        takedown=False,
        audio_file__gt="",
    ).filter(Q(publish_at__isnull=True) | Q(publish_at__lte=now))
    result_ids = cache.results if cache and isinstance(cache.results, dict) else None
    cache_hit = result_ids is not None
    if len(normalized_query) < 2:
        result_ids = {"songs": [], "artists": [], "albums": [], "playlists": []}
        cache_hit = False
    elif result_ids is None:
        songs = list(
            public_songs.filter(
                Q(title__icontains=query) | Q(creator__artist_name__icontains=query) | Q(
                    albums__visibility=StudioAlbum.Visibility.PUBLIC, albums__title__icontains=query
                )
            ).select_related("creator").distinct().order_by("title")[:8]
        )
        artists = list(
            CreatorProfile.objects.filter(
                status=CreatorProfile.Status.ACTIVE,
                artist_name__icontains=query,
                songs__in=public_songs,
            ).distinct().order_by("artist_name")[:6]
        )
        albums = list(
            StudioAlbum.objects.filter(
                visibility=StudioAlbum.Visibility.PUBLIC,
                creator__status=CreatorProfile.Status.ACTIVE,
                songs__in=public_songs,
            ).filter(Q(title__icontains=query) | Q(creator__artist_name__icontains=query))
            .distinct().select_related("creator").order_by("title")[:6]
        )
        playlist_query = ListenerPlaylist.objects.filter(
            is_deleted=False,
            kind__in=(ListenerPlaylist.Kind.PLAYLIST, ListenerPlaylist.Kind.BLEND),
            visibility=ListenerPlaylist.Visibility.PUBLIC,
            cover__gt="",
        ).filter(Q(name__icontains=query))
        playlists = list(playlist_query.select_related("owner").order_by("name")[:5])
        result_ids = {
            "songs": [str(song.pk) for song in songs],
            "artists": [creator.pk for creator in artists],
            "albums": [str(album.pk) for album in albums],
            "playlists": [str(playlist.pk) for playlist in playlists],
        }
        if request.user.is_authenticated and not private_session:
            ListenerSearchCache.objects.update_or_create(
                user=request.user,
                normalized_query=normalized_query,
                defaults={"query": query, "results": result_ids, "updated_at": now},
            )
    elif cache:
        ListenerSearchCache.objects.filter(pk=cache.pk).update(
            hit_count=F("hit_count") + 1,
            updated_at=now,
        )

    song_ids = result_ids.get("songs", [])
    artist_ids = result_ids.get("artists", [])
    album_ids = result_ids.get("albums", [])
    playlist_ids = result_ids.get("playlists", [])
    albums_for_songs = StudioAlbum.objects.filter(visibility=StudioAlbum.Visibility.PUBLIC).only("id", "title")
    song_rows = list(public_songs.filter(pk__in=song_ids).select_related("creator").prefetch_related(
        Prefetch("albums", queryset=albums_for_songs, to_attr="listener_search_albums")
    ))
    songs_by_id = {str(song.pk): song for song in song_rows}
    artists_by_id = {
        creator.pk: creator
        for creator in CreatorProfile.objects.filter(
            pk__in=artist_ids,
            status=CreatorProfile.Status.ACTIVE,
            songs__in=public_songs,
        ).distinct()
    }
    album_rows = list(StudioAlbum.objects.filter(
        pk__in=album_ids,
        visibility=StudioAlbum.Visibility.PUBLIC,
        creator__status=CreatorProfile.Status.ACTIVE,
        songs__in=public_songs,
    ).distinct().select_related("creator").prefetch_related(
        Prefetch("songs", queryset=public_songs.only("id", "cover"))
    ))
    albums_by_id = {str(album.pk): album for album in album_rows}
    playlist_query = ListenerPlaylist.objects.filter(
        pk__in=playlist_ids,
        is_deleted=False,
        kind__in=(ListenerPlaylist.Kind.PLAYLIST, ListenerPlaylist.Kind.BLEND),
        visibility=ListenerPlaylist.Visibility.PUBLIC,
        cover__gt="",
    )
    playlists_by_id = {
        str(playlist.pk): playlist
        for playlist in playlist_query.select_related("owner")
    }

    songs_payload = []
    for song_id in song_ids:
        song = songs_by_id.get(str(song_id))
        if not song:
            continue
        album = next(iter(getattr(song, "listener_search_albums", [])), None)
        creator = song.creator
        songs_payload.append({
            "id": f"b_{song.pk}",
            "title": song.title,
            "artist": creator.artist_name,
            "artistId": creator.pk,
            "artistRouteId": "b-" + re.sub(r"[^a-z0-9]+", "-", creator.artist_name.lower()).strip("-"),
            "album": album.title if album else f"{song.title} (Single)",
            "albumRouteId": "b-" + str(album.pk) if album else None,
            "duration": song.audio_duration,
            "explicit": song.explicit,
            "imageId": song.cover.url if song.cover else (creator.avatar.url if creator.avatar else None),
        })

    artists_payload = [{
        "id": creator.pk,
        "routeId": "b-" + re.sub(r"[^a-z0-9]+", "-", creator.artist_name.lower()).strip("-"),
        "name": creator.artist_name,
        "imageId": creator.avatar.url if creator.avatar else None,
    } for creator_id in artist_ids if (creator := artists_by_id.get(creator_id))]
    albums_payload = []
    for album_id in album_ids:
        album = albums_by_id.get(str(album_id))
        if not album:
            continue
        first_song = next(iter(album.songs.all()), None)
        albums_payload.append({
            "id": str(album.pk),
            "routeId": "b-" + str(album.pk),
            "name": album.title,
            "artist": album.creator.artist_name,
            "artistRouteId": "b-" + re.sub(r"[^a-z0-9]+", "-", album.creator.artist_name.lower()).strip("-"),
            "imageId": album.cover.url if album.cover else (
                first_song.cover.url if first_song and first_song.cover else None
            ),
        })
    playlists_payload = [{
        "id": str(playlist.pk),
        "name": playlist.name,
        "desc": playlist.description,
        "kind": playlist.kind,
        "color": playlist.color,
        "ownerName": playlist.owner.first_name or playlist.owner.get_username(),
    } for playlist_id in playlist_ids if (playlist := playlists_by_id.get(str(playlist_id)))]
    return JsonResponse({
        "query": query,
        "cacheHit": cache_hit,
        "songs": songs_payload,
        "artists": artists_payload,
        "albums": albums_payload,
        "playlists": playlists_payload,
    })


@require_GET
def listener_mixes(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Log in to get mixes personalized for you."}, status=401)
    return JsonResponse({"mixes": get_listener_mixes(request.user)})


@require_POST
def refresh_listener_mixes(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Log in to refresh your mixes."}, status=401)
    return JsonResponse({"mixes": generate_listener_mixes(request.user)})


@require_POST
def listener_song_signal(request, song_id):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Log in to save listening signals for your mixes."}, status=401)
    data = _json_body(request)
    if not isinstance(data, dict):
        return JsonResponse({"error": "Invalid listening signal."}, status=400)
    action = data.get("action")
    if action not in ("play", "like") or (action == "like" and not isinstance(data.get("liked"), bool)):
        return JsonResponse({"error": "Choose a valid play or like signal."}, status=400)

    now = timezone.now()
    song = StudioSong.objects.filter(
        pk=song_id,
        creator__status=CreatorProfile.Status.ACTIVE,
        review_status=StudioSong.Review.APPROVED,
        visibility__in=(StudioSong.Visibility.PUBLIC, StudioSong.Visibility.SCHEDULED),
        takedown=False,
        audio_file__gt="",
    ).filter(Q(publish_at__isnull=True) | Q(publish_at__lte=now)).first()
    if not song:
        return JsonResponse({"error": "Release is not available for personalized mixes."}, status=404)

    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if profile.private_session:
        return JsonResponse({"recorded": False, "privateSession": True, "mixes": get_listener_mixes(request.user)})

    with transaction.atomic():
        UserProfile.objects.select_for_update().get(pk=profile.pk)
        if action == "play":
            affinity, created = ListenerTrackAffinity.objects.get_or_create(
                user=request.user,
                song=song,
                defaults={"play_count": 1, "first_played_at": now, "last_played_at": now},
            )
            if not created:
                ListenerTrackAffinity.objects.filter(pk=affinity.pk).update(
                    play_count=F("play_count") + 1,
                    last_played_at=now,
                )
        elif data["liked"]:
            ListenerTrackAffinity.objects.update_or_create(
                user=request.user,
                song=song,
                defaults={"liked": True},
            )
        else:
            ListenerTrackAffinity.objects.filter(user=request.user, song=song).update(liked=False)

    return JsonResponse({"recorded": True, "privateSession": False, "mixes": generate_listener_mixes(request.user)})


@require_POST
def follow_listener_artist(request, creator_id):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Log in to follow artists."}, status=401)
    data = _json_body(request)
    if not isinstance(data, dict) or not isinstance(data.get("following"), bool):
        return JsonResponse({"error": "Choose whether to follow this artist."}, status=400)
    try:
        creator = CreatorProfile.objects.get(pk=creator_id, status=CreatorProfile.Status.ACTIVE)
    except CreatorProfile.DoesNotExist:
        return JsonResponse({"error": "Artist not found."}, status=404)
    if data["following"]:
        CreatorFollow.objects.get_or_create(user=request.user, creator=creator)
    else:
        CreatorFollow.objects.filter(user=request.user, creator=creator).delete()
    return JsonResponse({"following": data["following"], "followers": creator.followers.count()})


@require_POST
def start_listener_stream(request, song_id):
    try: song=StudioSong.objects.select_related("creator").get(pk=song_id, review_status=StudioSong.Review.APPROVED,
        visibility__in=[StudioSong.Visibility.PUBLIC, StudioSong.Visibility.SCHEDULED], takedown=False)
    except StudioSong.DoesNotExist: return JsonResponse({"error":"Release is not available."},status=404)
    now = timezone.now()
    if song.visibility == StudioSong.Visibility.SCHEDULED and song.publish_at and song.publish_at > now:
        return JsonResponse({"error":"This release is not available yet."},status=404)
    private_session = request.user.is_authenticated and UserProfile.objects.filter(
        user=request.user, private_session=True
    ).exists()
    if request.user.is_authenticated and not private_session:
        listener_key=f"user:{request.user.pk}"
    else:
        if not request.session.session_key: request.session.save()
        listener_key=f"session:{request.session.session_key}"
    ListenerStreamSession.objects.filter(created_at__lt=now - timedelta(days=1)).delete()
    stream_session = ListenerStreamSession.objects.create(song=song, private_session=private_session)
    ticket=Signer(salt="scooobi-listener-stream-v1").sign_object({
        "song":str(song.pk),
        "listener":listener_key,
        "session":str(stream_session.pk),
        "issued":int(now.timestamp()),
    })
    return JsonResponse({"ticket":ticket,"minimumSeconds":PlatformSettings.current().min_stream_seconds})


@require_POST
def record_stream(request, song_id):
    try: song=StudioSong.objects.select_related("creator").get(pk=song_id, review_status=StudioSong.Review.APPROVED,
        visibility__in=[StudioSong.Visibility.PUBLIC, StudioSong.Visibility.SCHEDULED], takedown=False)
    except StudioSong.DoesNotExist: return JsonResponse({"error":"Release is not available."},status=404)
    data=_json_body(request)
    if not isinstance(data,dict): return JsonResponse({"error":"Invalid request body."},status=400)
    try:
        payload=Signer(salt="scooobi-listener-stream-v1").unsign_object(data.get("ticket",""))
        issued=int(payload.get("issued",0))
        stream_session_id=uuid.UUID(str(payload.get("session","")))
    except (BadSignature,TypeError,ValueError):
        return JsonResponse({"error":"Stream session is invalid or expired."},status=400)
    elapsed=timezone.now().timestamp()-issued
    if elapsed<0 or elapsed>86400: return JsonResponse({"error":"Stream session is invalid or expired."},status=400)
    if payload.get("song")!=str(song.pk): return JsonResponse({"error":"Stream session does not match this release."},status=400)
    if song.visibility == StudioSong.Visibility.SCHEDULED and song.publish_at and song.publish_at > timezone.now():
        return JsonResponse({"error":"This release is not available yet."},status=404)
    settings=PlatformSettings.current()
    if elapsed<settings.min_stream_seconds:
        return JsonResponse({"counted":False,"minimumSeconds":settings.min_stream_seconds})
    try:
        reported_seconds=data.get("listened_seconds", int(elapsed))
        if isinstance(reported_seconds, bool):
            raise ValueError
        seconds = max(0, min(int(reported_seconds), int(elapsed), 86400))
    except (TypeError, ValueError):
        return JsonResponse({"error":"Listening duration must be a whole number."},status=400)
    if seconds < settings.min_stream_seconds:
        return JsonResponse({"counted":False,"minimumSeconds":settings.min_stream_seconds})
    ticket_listener=payload.get("listener","")
    if not ticket_listener: return JsonResponse({"error":"Stream session has no listener identity."},status=400)
    if ticket_listener.startswith("user:") and (
        not request.user.is_authenticated or ticket_listener != f"user:{request.user.pk}"
    ):
        return JsonResponse({"error":"Stream session does not match this listener."},status=403)
    if not ticket_listener.startswith(("user:", "session:")):
        return JsonResponse({"error":"Stream session has no valid listener identity."},status=400)
    if ticket_listener.startswith("session:"):
        if not request.session.session_key: request.session.save()
        if ticket_listener != f"session:{request.session.session_key}":
            return JsonResponse({"error":"Stream session does not match this listener."},status=403)
    private_session = request.user.is_authenticated and UserProfile.objects.filter(
        user=request.user, private_session=True
    ).exists()
    with transaction.atomic():
        stream_session = ListenerStreamSession.objects.select_for_update().filter(
            pk=stream_session_id,
            song=song,
        ).first()
        if not stream_session:
            return JsonResponse({"error":"Stream session is invalid or expired."},status=400)
        if private_session:
            stream_session.private_session = True
        listener_key = ticket_listener
        if stream_session.private_session:
            if not request.session.session_key: request.session.save()
            listener_key=f"session:{request.session.session_key}"
        allow_personalization = (
            request.user.is_authenticated
            and not stream_session.private_session
            and listener_key == f"user:{request.user.pk}"
        )
        delta = max(0, seconds - stream_session.listened_seconds)
        if seconds > stream_session.listened_seconds:
            stream_session.listened_seconds = seconds
        stream_session.save(update_fields=["listened_seconds", "private_session"])

        today=timezone.localdate()
        stream,created=CountedStream.objects.get_or_create(
            song=song,
            listener_key=listener_key,
            day=today,
            defaults={
                "listened_seconds":delta,
                "personalization_allowed":allow_personalization,
            },
        )
        if not created and allow_personalization and not stream.personalization_allowed:
            CountedStream.objects.filter(pk=stream.pk).update(
                listened_seconds=delta,
                personalization_allowed=True,
            )
        elif not created and delta:
            CountedStream.objects.filter(pk=stream.pk).update(listened_seconds=F("listened_seconds")+delta)
        SongMetric.objects.get_or_create(song=song,day=today,defaults={"stream_rate_ugx":settings.stream_rate_ugx})
        updates = {"listener_seconds":F("listener_seconds")+delta}
        if created:
            updates["streams"] = F("streams")+1
            _activity("listener.stream_counted", f"A listener counted a stream for {song.title}", request.user if allow_personalization else None, song,
                {"seconds":delta,"artist":song.creator.artist_name})
        if delta:
            SongMetric.objects.filter(song=song,day=today).update(**updates)
    return JsonResponse({"counted":created,"minimumSeconds":settings.min_stream_seconds,"rateUgx":settings.stream_rate_ugx})


ADMIN_ROLE_PERMISSIONS = {
    "moderator": {"users.write", "content.write", "approvals.write", "moderation.write"},
    "finance": {"payouts.write", "finance.write"},
    "support": {"users.write", "comms.write"},
    "content": {"content.write", "approvals.write", "comms.write", "artists.write"},
}
ADMIN_RECORD_PERMISSIONS = {
    "reports": "moderation.write",
    "collections": "content.write",
    "playlists": "content.write",
    "packages": "finance.write",
    "banners": "comms.write",
    "announcements": "comms.write",
    "ads": "comms.write",
    "notifications": "comms.write",
    "promos": "finance.write",
    "notes": "admin.access",
}


def _record_is_allowed(role, category):
    permission = ADMIN_RECORD_PERMISSIONS.get(category)
    if category == "notes":
        return role == "super" or any(
            _admin_can(role, permission)
            for permission in (
                "users.write", "artists.write", "content.write", "moderation.write",
                "payouts.write", "finance.write", "comms.write",
            )
        )
    return bool(permission and _admin_can(role, permission))


def _assigned_admin_role(user):
    if _is_configured_superadmin(user):
        return "super"
    role_groups = {
        f"scooobi-admin-{role}": role
        for role in ADMIN_ROLE_PERMISSIONS
    }
    roles = {
        role_groups[name]
        for name in user.groups.filter(name__in=role_groups).values_list("name", flat=True)
    }
    return next(iter(roles)) if len(roles) == 1 else None


def _admin_role(user):
    if _is_configured_superadmin(user):
        return "super"
    if not user.is_authenticated or not user.is_active or not user.is_staff:
        return None
    return _assigned_admin_role(user)


def _admin_can(role, permission):
    return role == "super" or permission == "admin.access" or permission in ADMIN_ROLE_PERMISSIONS.get(role, set())


def admin_session_required(*permissions):
    required = permissions or ("admin.access",)

    def decorate(view):
        @wraps(view)
        def guarded(request, *args, **kwargs):
            if not request.user.is_authenticated or not request.session.get("scooobi_admin_active"):
                return JsonResponse({"error": "Admin sign-in is required."}, status=401)
            role = _admin_role(request.user)
            if not role:
                return JsonResponse({"error": "An assigned admin role is required."}, status=403)
            if not any(_admin_can(role, permission) for permission in required):
                return JsonResponse({"error": "Your admin role does not allow this action."}, status=403)
            request.admin_role = role
            return view(request, *args, **kwargs)

        return guarded

    return decorate


def _admin_record_payload(record):
    return {"id": record.record_id, **record.data}


def _moderation_report_payload(report):
    return {
        "id": str(report.pk),
        "kind": report.kind,
        "targetId": report.target_id,
        "targetName": report.target_name,
        "reason": report.get_reason_display(),
        "reporter": report.reporter.email or report.reporter.get_username(),
        "status": report.status,
        "severity": report.severity,
        "t": int(report.created_at.timestamp() * 1000),
        "resolution": report.resolution,
        "detail": report.detail,
    }


def _plan_record_payload(plan):
    return {
        "id": plan.code,
        "name": plan.name,
        "price": plan.amount,
        "period": "year" if plan.period_days >= 360 else "2 months" if plan.period_days == 60 else "month",
        "features": plan.features,
        "entitlements": plan.entitlements,
        "active": plan.active,
        "subscribers": AccountSubscription.objects.filter(plan_name=plan.name).filter(
            Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now())
        ).count(),
        "trialDays": 0,
    }


def _promo_record_payload(promo):
    return {
        "id": promo.code,
        "code": promo.code,
        "discountPct": promo.discount_percent,
        "uses": PromotionRedemption.objects.filter(
            code=promo, payment__status=SubscriptionPayment.Status.SUCCESS
        ).count(),
        "max": promo.max_redemptions,
        "active": promo.active,
    }


def _admin_records_for_role(role):
    result = {}
    categories = [name for name in ADMIN_RECORD_PERMISSIONS if _record_is_allowed(role, name)]
    for category in categories:
        if category == "packages":
            result[category] = [_plan_record_payload(plan) for plan in SubscriptionPlan.objects.all()]
        elif category == "promos":
            result[category] = [_promo_record_payload(promo) for promo in PromotionCode.objects.all()]
        elif category == "reports":
            result[category] = [
                _moderation_report_payload(report)
                for report in ModerationReport.objects.select_related("reporter").all()
            ]
        else:
            rows = AdminManagedRecord.objects.filter(category=category)
            if category == "notes":
                rows = [row for row in rows if _note_record_is_allowed(role, row)]
            result[category] = [_admin_record_payload(row) for row in rows]
    return result


def _note_record_is_allowed(role, record):
    entity = str(record.data.get("entity", ""))
    permission = {
        "users": "users.write",
        "artists": "artists.write",
        "songs": "content.write",
        "videos": "content.write",
        "lyrics": "content.write",
        "moderation": "moderation.write",
        "reports": "moderation.write",
        "payouts": "payouts.write",
        "packages": "finance.write",
        "banners": "comms.write",
        "announcements": "comms.write",
        "ads": "comms.write",
        "notifications": "comms.write",
    }.get(entity.split(":", 1)[0])
    return bool(permission and _admin_can(role, permission))


def _validate_admin_record(category, record_id, data):
    if not re.fullmatch(r"[A-Za-z0-9_:-]{1,80}", record_id):
        return "Invalid record identifier."
    if not isinstance(data, dict):
        return "Record data must be an object."
    if len(json.dumps(data, ensure_ascii=True)) > 32768:
        return "Record data is too large."
    if category not in ADMIN_RECORD_PERMISSIONS:
        return "This admin resource is not supported."
    valid_statuses = {
        "playlists": ("live", "hidden", "flagged", "removed"),
        "collections": ("draft", "live", "scheduled"),
        "banners": ("draft", "active", "paused", "ended"),
        "announcements": ("draft", "active", "ended"),
        "ads": ("draft", "active", "paused", "ended"),
        "notifications": ("draft", "sent"),
        "reports": ("open", "actioned", "dismissed"),
    }
    if category in valid_statuses and data.get("status", valid_statuses[category][0]) not in valid_statuses[category]:
        return "Choose a supported status for this record."
    if category == "notifications" and data.get("channel", "in-app") != "in-app":
        return "Only in-app broadcasts are currently supported."
    if category in ("notifications", "announcements"):
        if not str(data.get("title", "")).strip() or len(str(data.get("title", ""))) > 180:
            return "A title of at most 180 characters is required."
        if not str(data.get("body", "")).strip() or len(str(data.get("body", ""))) > 180:
            return "Message text of at most 180 characters is required."
    if category == "promos":
        if not re.fullmatch(r"[A-Z0-9_-]{3,32}", str(data.get("code", record_id)).upper()):
            return "Promo codes must contain 3–32 letters, numbers, dashes, or underscores."
        try:
            discount = int(data.get("discountPct", 0))
            maximum = int(data.get("max", 0))
        except (TypeError, ValueError):
            return "Enter a valid discount and redemption limit."
        if not 1 <= discount <= 99 or maximum < 1:
            return "Discount must be from 1–99% and maximum redemptions must be positive."
    if category == "packages":
        entitlements = data.get("entitlements", {})
        if not isinstance(entitlements, dict):
            return "Package entitlements must be an object."
        allowed = {"adFree", "offlineDownloads", "videos", "accounts", "duoMix", "familyMix", "parentalControls"}
        if set(entitlements) - allowed:
            return "Package contains unsupported entitlements."
        for key in ("adFree", "offlineDownloads", "videos", "duoMix", "familyMix", "parentalControls"):
            if key in entitlements and not isinstance(entitlements[key], bool):
                return f"Package entitlement {key} must be true or false."
        if "accounts" in entitlements and (not isinstance(entitlements["accounts"], int) or isinstance(entitlements["accounts"], bool) or entitlements["accounts"] < 0):
            return "Package account count must be a whole number."
    if category == "banners":
        href = str(data.get("href", "/"))
        if not href.startswith("/") or href.startswith("//"):
            return "Banner links must be relative Scooobi paths."
        if data.get("placement") not in ("home", "search", "premium"):
            return "Choose a supported banner placement."
        if not re.fullmatch(r"#[0-9A-Fa-f]{6}", str(data.get("color", ""))):
            return "Choose a six-digit hexadecimal banner color."
    if category == "ads":
        if not str(data.get("title", "")).strip() or len(str(data.get("title", ""))) > 180:
            return "An ad title of at most 180 characters is required."
        if not str(data.get("advertiser", "")).strip() or len(str(data.get("advertiser", ""))) > 100:
            return "An advertiser name of at most 100 characters is required."
        if not str(data.get("audioUrl", "")).strip():
            return "An audio URL is required for an ad campaign."
        if data.get("status", "draft") not in ("draft", "active", "paused", "ended"):
            return "Choose a supported ad status."
        try:
            interval = int(data.get("intervalTracks", 3))
        except (TypeError, ValueError):
            return "Enter a valid interval between ads."
        if not 1 <= interval <= 20:
            return "The ad interval must be from 1 to 20 tracks."
    if category == "announcements":
        if data.get("level", "info") not in ("info", "warning", "success"):
            return "Choose a supported announcement level."
        if data.get("audience", "all") not in ("all", "premium", "artists"):
            return "Choose a supported announcement audience."
    if category in ("announcements", "banners", "ads"):
        try:
            start = date.fromisoformat(str(data["start"]))
            end = date.fromisoformat(str(data["end"]))
        except (KeyError, TypeError, ValueError):
            return "Enter valid start and end dates."
        if end < start:
            return "The end date must be on or after the start date."
    if category == "notifications" and data.get("audience", "all") not in ("all", "premium", "artists"):
        return "Choose a supported notification audience."
    if category == "notifications" and not str(data.get("body", "")).strip():
        return "Message text is required."
    return None


def _send_admin_broadcast(record, data):
    audience = data.get("audience", "all")
    users = get_user_model().objects.filter(is_active=True)
    if audience == "premium":
        premium_ids = AccountSubscription.objects.exclude(plan_name__iexact="Free").filter(
            Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now())
        ).values_list("user_id", flat=True)
        users = users.filter(pk__in=premium_ids)
    elif audience == "artists":
        creator_ids = CreatorProfile.objects.filter(status=CreatorProfile.Status.ACTIVE).values_list("user_id", flat=True)
        users = users.filter(pk__in=creator_ids)
    source_key = f"admin-broadcast:{record.record_id}"
    ListenerNotification.objects.bulk_create(
        [
            ListenerNotification(
                user_id=user_id,
                source_key=source_key,
                kind=ListenerNotification.Kind.ADMIN,
                title=str(data.get("title", ""))[:180],
                body=str(data.get("body", ""))[:180],
                target_url="/notifications",
            )
            for user_id in users.values_list("pk", flat=True).iterator()
        ],
        ignore_conflicts=True,
        batch_size=1000,
    )
    delivered = ListenerNotification.objects.filter(source_key=source_key).count()
    data.update({"sent": delivered, "opened": 0, "t": int(timezone.now().timestamp() * 1000)})
    return delivered


@require_GET
@admin_session_required()
def admin_managed_records(request):
    return JsonResponse({"records": _admin_records_for_role(request.admin_role)})


@require_http_methods(["PUT"])
@admin_session_required()
def admin_managed_record_save(request, category, record_id):
    if not _record_is_allowed(request.admin_role, category):
        return JsonResponse({"error": "Your admin role does not allow this action."}, status=403)
    body = _json_body(request)
    data = body.get("data") if isinstance(body, dict) else None
    error = _validate_admin_record(category, record_id, data)
    if error:
        return JsonResponse({"error": error}, status=400)
    if category == "packages":
        code = record_id.lower()
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", code):
            return JsonResponse({"error": "Package identifiers must be lower-case URL slugs."}, status=400)
        name = str(data.get("name", "")).strip()[:100]
        try:
            price = int(data.get("price", 0))
        except (TypeError, ValueError):
            return JsonResponse({"error": "Enter a whole-number package price."}, status=400)
        period = data.get("period", "month")
        features = data.get("features", [])
        entitlements = data.get("entitlements", {})
        if not name or price < 0 or period not in ("month", "2 months", "year") or not isinstance(features, list) or not all(isinstance(item, str) for item in features) or not isinstance(entitlements, dict):
            return JsonResponse({"error": "Package name, price, billing period, or features are invalid."}, status=400)
        plan, _ = SubscriptionPlan.objects.get_or_create(
            code=code,
            defaults={"name": name, "amount": price, "period_days": 365 if period == "year" else 60 if period == "2 months" else 30},
        )
        plan.name = name
        plan.amount = price
        plan.period_days = 365 if period == "year" else 60 if period == "2 months" else 30
        plan.features = [item[:120] for item in features[:20]]
        plan.entitlements = entitlements
        plan.active = bool(data.get("active", False))
        plan.save(update_fields=["name", "amount", "period_days", "features", "entitlements", "active", "updated_at"])
        _activity("admin.subscription_plan", f"Admin updated subscription plan {plan.name}", request.user, plan, {"active": plan.active})
        return JsonResponse({"record": _plan_record_payload(plan)})
    if category == "promos":
        code = str(data.get("code", record_id)).strip().upper()
        if record_id.upper() != code:
            return JsonResponse({"error": "The promo code must match its record identifier."}, status=400)
        try:
            discount = int(data["discountPct"])
            maximum = int(data["max"])
        except (KeyError, TypeError, ValueError):
            return JsonResponse({"error": "Enter a valid discount and redemption limit."}, status=400)
        promo, _ = PromotionCode.objects.get_or_create(
            code=code,
            defaults={"discount_percent": discount, "max_redemptions": maximum, "created_by": request.user},
        )
        promo.discount_percent = discount
        promo.max_redemptions = maximum
        promo.active = bool(data.get("active", True))
        promo.save(update_fields=["discount_percent", "max_redemptions", "active", "updated_at"])
        _activity("admin.promotion_code", f"Admin updated promotion code {promo.code}", request.user, promo, {"active": promo.active})
        return JsonResponse({"record": _promo_record_payload(promo)})
    if category == "reports":
        try:
            report = ModerationReport.objects.select_related("reporter").get(pk=record_id)
        except (ModerationReport.DoesNotExist, ValueError):
            return JsonResponse({"error": "Report not found."}, status=404)
        status = data.get("status", report.status)
        severity = data.get("severity", report.severity)
        resolution = str(data.get("resolution", report.resolution)).strip()[:1000]
        if status not in ModerationReport.Status.values or severity not in ("low", "medium", "high"):
            return JsonResponse({"error": "Choose a valid report status and severity."}, status=400)
        report.status = status
        report.severity = severity
        report.resolution = resolution
        report.save(update_fields=["status", "severity", "resolution", "updated_at"])
        _activity("admin.report_updated", f"Admin updated report for {report.target_name}", request.user, report,
            {"status": status, "severity": severity, "resolution": resolution})
        return JsonResponse({"record": _moderation_report_payload(report)})

    record, created = AdminManagedRecord.objects.get_or_create(
        category=category,
        record_id=record_id,
        defaults={"data": data, "created_by": request.user, "updated_by": request.user},
    )
    if not created:
        if category == "notifications" and record.data.get("status") == "sent":
            return JsonResponse({"error": "A sent notification cannot be edited."}, status=409)
        saved_data = dict(data)
        if category == "notifications" and saved_data.get("status") == "sent":
            delivered = _send_admin_broadcast(record, saved_data)
            saved_data["sent"] = delivered
        record.data = saved_data
        record.updated_by = request.user
        record.save(update_fields=["data", "updated_by", "updated_at"])
        action = "updated"
    else:
        if category == "notifications" and record.data.get("status") == "sent":
            delivered = _send_admin_broadcast(record, record.data)
            record.save(update_fields=["data", "updated_at"])
        action = "created"
    _activity(f"admin.record_{action}", f"Admin {action} {category} record {record_id}", request.user, record, {
        "category": category,
        "record_id": record_id,
    })
    return JsonResponse({"record": _admin_record_payload(record)})


@require_http_methods(["DELETE"])
@admin_session_required()
def admin_managed_record_delete(request, category, record_id):
    if not _record_is_allowed(request.admin_role, category):
        return JsonResponse({"error": "Your admin role does not allow this action."}, status=403)
    if category == "packages":
        plan = SubscriptionPlan.objects.filter(code=record_id.lower()).first()
        if not plan:
            return JsonResponse({"error": "Package not found."}, status=404)
        plan.active = False
        plan.save(update_fields=["active", "updated_at"])
        _activity("admin.subscription_plan", f"Admin deactivated subscription plan {plan.name}", request.user, plan)
        return JsonResponse({"deleted": True})
    if category == "promos":
        promo = PromotionCode.objects.filter(code=record_id.upper()).first()
        if not promo:
            return JsonResponse({"error": "Promo code not found."}, status=404)
        promo.active = False
        promo.save(update_fields=["active", "updated_at"])
        _activity("admin.promotion_code", f"Admin deactivated promotion code {promo.code}", request.user, promo)
        return JsonResponse({"deleted": True})
    if category == "reports":
        return JsonResponse({"error": "Reports cannot be deleted."}, status=409)
    record = AdminManagedRecord.objects.filter(category=category, record_id=record_id).first()
    if not record:
        return JsonResponse({"error": "Admin record not found."}, status=404)
    if category == "notifications" and record.data.get("status") == "sent":
        return JsonResponse({"error": "A sent notification cannot be deleted."}, status=409)
    record.delete()
    _activity("admin.record_deleted", f"Admin deleted {category} record {record_id}", request.user, None, {
        "category": category,
        "record_id": record_id,
    })
    return JsonResponse({"deleted": True})


@require_GET
def public_platform_content(request):
    today = timezone.localdate().isoformat()
    extra = PlatformSettings.current().extra_config
    premium = False
    is_creator = False
    if request.user.is_authenticated:
        premium = AccountSubscription.objects.filter(user=request.user).exclude(
            plan_name__iexact="Free"
        ).filter(Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now())).exists()
        is_creator = CreatorProfile.objects.filter(
            user=request.user, status=CreatorProfile.Status.ACTIVE
        ).exists()

    def audience_allowed(data):
        audience = data.get("audience", "all")
        return audience == "all" or (audience == "premium" and premium) or (audience == "artists" and is_creator)

    banners = AdminManagedRecord.objects.filter(category="banners").order_by("-created_at")
    announcements = AdminManagedRecord.objects.filter(category="announcements").order_by("-created_at")
    active_banners = [
        _admin_record_payload(record)
        for record in banners
        if record.data.get("status") == "active"
        and record.data.get("start", "") <= today <= record.data.get("end", "9999-12-31")
        and audience_allowed(record.data)
    ]
    active_announcements = [
        _admin_record_payload(record)
        for record in announcements
        if record.data.get("status") == "active"
        and record.data.get("start", "") <= today <= record.data.get("end", "9999-12-31")
        and audience_allowed(record.data)
    ]
    return JsonResponse({
        "settings": {
            "maintenance": bool(extra.get("maintenance", False)),
            "maintenanceMsg": str(extra.get("maintenanceMsg", ""))[:300],
            "explicitAllowed": bool(extra.get("explicitAllowed", True)),
            "videoEnabled": bool(extra.get("videoEnabled", True)),
            "lyricsEnabled": bool(extra.get("lyricsEnabled", True)),
            "flags": extra.get("flags", []),
        },
        "banners": active_banners,
        "announcements": active_announcements,
    })


@require_POST
def public_banner_event(request, record_id):
    body = _json_body(request)
    event = body.get("event") if isinstance(body, dict) else None
    if event not in ("impression", "click"):
        return JsonResponse({"error": "Choose an impression or click event."}, status=400)
    today = timezone.localdate().isoformat()
    with transaction.atomic():
        record = AdminManagedRecord.objects.select_for_update().filter(
            category="banners", record_id=record_id
        ).first()
        if not record or record.data.get("status") != "active":
            return JsonResponse({"error": "Banner not found."}, status=404)
        if not record.data.get("start", "") <= today <= record.data.get("end", "9999-12-31"):
            return JsonResponse({"error": "Banner is not currently active."}, status=404)
        data = dict(record.data)
        counter = "impressions" if event == "impression" else "clicks"
        current = data.get(counter, 0)
        if type(current) is not int or current < 0:
            return JsonResponse({"error": "Banner metrics are invalid."}, status=400)
        data[counter] = current + 1
        record.data = data
        record.save(update_fields=["data", "updated_at"])
    return JsonResponse({"record": _admin_record_payload(record)})


@require_GET
@admin_session_required("approvals.write")
def admin_podcast_queue(request):
    shows = PodcastShow.objects.filter(review_status=PodcastShow.Review.PENDING).select_related(
        "creator", "creator__user").prefetch_related("episodes")
    episodes = PodcastEpisode.objects.filter(review_status=PodcastEpisode.Review.PENDING).select_related(
        "show", "show__creator", "show__creator__user")
    return JsonResponse({
        "shows": [{
            **_podcast_show_payload(show, True), "artist": show.creator.artist_name,
            "email": show.creator.user.email,
        } for show in shows],
        "episodes": [{
            **_podcast_episode_payload(episode, True), "showId": str(episode.show_id),
            "showTitle": episode.show.title, "artist": episode.show.creator.artist_name,
            "email": episode.show.creator.user.email,
        } for episode in episodes],
    })


@require_POST
@admin_session_required("approvals.write")
def admin_review_podcast_show(request, show_id):
    data = _json_body(request)
    if not isinstance(data, dict) or data.get("decision") not in ("approve", "reject"):
        return JsonResponse({"error": "Choose approve or reject."}, status=400)
    raw_note = data.get("note", "")
    if not isinstance(raw_note, str):
        return JsonResponse({"error": "Payout notes must be text."}, status=400)
    note = raw_note.strip()[:1000]
    if data["decision"] == "reject" and not note:
        return JsonResponse({"error": "Add a reason when rejecting a podcast show."}, status=400)
    show = PodcastShow.objects.select_related("creator").filter(pk=show_id).first()
    if not show:
        return JsonResponse({"error": "Podcast show not found."}, status=404)
    if show.review_status != PodcastShow.Review.PENDING:
        return JsonResponse({"error": "Only a show awaiting review can be approved or rejected."}, status=409)
    if data["decision"] == "approve":
        if show.creator.status != CreatorProfile.Status.ACTIVE:
            return JsonResponse({"error": "The creator account must be active before approval."}, status=400)
        if not show.cover or len(show.title) < 3 or len(show.description.strip()) < 20:
            return JsonResponse({"error": "The show needs cover art, a clear title, and a complete description."}, status=400)
        show.review_status = PodcastShow.Review.APPROVED
        show.approved_at = timezone.now()
    else:
        show.review_status = PodcastShow.Review.REJECTED
        show.approved_at = None
    show.review_note = note
    show.save(update_fields=["review_status", "review_note", "approved_at", "updated_at"])
    _activity(f"admin.podcast_show_{data['decision']}d", f"Admin {data['decision']}d podcast show {show.title}",
        request.user, show, {"decision": data["decision"], "note": note})
    return JsonResponse({"show": _podcast_show_payload(show, True)})


@require_POST
@admin_session_required("approvals.write")
def admin_review_podcast_episode(request, episode_id):
    data = _json_body(request)
    if not isinstance(data, dict) or data.get("decision") not in ("approve", "reject"):
        return JsonResponse({"error": "Choose approve or reject."}, status=400)
    note = str(data.get("note", "")).strip()[:1000]
    if data["decision"] == "reject" and not note:
        return JsonResponse({"error": "Add a reason when rejecting a podcast episode."}, status=400)
    episode = PodcastEpisode.objects.select_related("show", "show__creator").filter(pk=episode_id).first()
    if not episode:
        return JsonResponse({"error": "Podcast episode not found."}, status=404)
    if episode.review_status != PodcastEpisode.Review.PENDING:
        return JsonResponse({"error": "Only an episode awaiting review can be approved or rejected."}, status=409)
    if data["decision"] == "approve":
        if episode.show.creator.status != CreatorProfile.Status.ACTIVE:
            return JsonResponse({"error": "The creator account must be active before approval."}, status=400)
        if episode.show.review_status != PodcastShow.Review.APPROVED:
            return JsonResponse({"error": "Approve the podcast show before approving an episode."}, status=400)
        if not episode.audio_file or episode.duration <= 0 or len(episode.description.strip()) < 10:
            return JsonResponse({"error": "The episode needs audio, a duration, and a complete description."}, status=400)
        episode.review_status = PodcastEpisode.Review.APPROVED
        episode.approved_at = timezone.now()
    else:
        episode.review_status = PodcastEpisode.Review.REJECTED
        episode.approved_at = None
    episode.review_note = note
    episode.save(update_fields=["review_status", "review_note", "approved_at", "updated_at"])
    _activity(f"admin.podcast_episode_{data['decision']}d", f"Admin {data['decision']}d podcast episode {episode.title}",
        request.user, episode, {"decision": data["decision"], "note": note})
    return JsonResponse({"episode": _podcast_episode_payload(episode, True)})


@require_GET
@admin_session_required("content.write")
def admin_personalized_mixes(request):
    mixes = ListenerMix.objects.select_related("user").order_by("-generated_at")[:2000]
    affinities = ListenerTrackAffinity.objects.select_related("user", "song", "song__creator").order_by("-updated_at")[:500]
    return JsonResponse({
        "mixes": [{
            "id": str(mix.pk), "key": mix.mix_key, "name": mix.name, "genre": mix.genre,
            "description": mix.description, "trackCount": len(mix.track_ids), "algorithmVersion": mix.algorithm_version,
            "generatedAt": mix.generated_at.isoformat(), "ownerName": mix.user.first_name or mix.user.get_username(),
            "ownerEmail": mix.user.email,
        } for mix in mixes],
        "signals": [{
            "listener": affinity.user.first_name or affinity.user.get_username(), "email": affinity.user.email,
            "song": affinity.song.title, "artist": affinity.song.creator.artist_name,
            "plays": affinity.play_count, "liked": affinity.liked, "lastPlayedAt": affinity.last_played_at.isoformat() if affinity.last_played_at else None,
        } for affinity in affinities],
    })


@require_GET
@admin_session_required("content.write")
def admin_listener_playlists(request):
    rows = ListenerPlaylist.objects.select_related("owner").prefetch_related("entries").order_by("-updated_at")[:2000]
    return JsonResponse({"playlists": [{**_playlist_payload(p), "ownerEmail": p.owner.email, "ownerName": p.owner.first_name or p.owner.get_username(),
        "createdAt": p.created_at.isoformat()} for p in rows]})


@require_GET
@admin_session_required("content.write")
def admin_listener_library(request):
    saved_albums = ListenerAlbumSave.objects.select_related("user", "album", "album__creator").order_by("-created_at")[:1000]
    follows = CreatorFollow.objects.select_related("user", "creator").order_by("-created_at")[:1000]
    liked_tracks = ListenerTrackAffinity.objects.filter(liked=True).select_related(
        "user", "song", "song__creator"
    ).order_by("-updated_at")[:1000]
    recently_played = ListenerTrackAffinity.objects.filter(play_count__gt=0).select_related(
        "user", "song", "song__creator"
    ).order_by("-last_played_at")[:1000]
    activity_rows = ListenerLibraryActivity.objects.select_related(
        "user", "song", "song__creator", "creator"
    ).order_by("-created_at")[:1000]
    playlists = ListenerPlaylist.objects.select_related("owner").order_by("-updated_at")[:1000]
    items = [{
        "id": f"album:{saved.pk}", "kind": "Album", "item": saved.album.title,
        "creator": saved.album.creator.artist_name, "ownerName": saved.user.first_name or saved.user.get_username(),
        "ownerEmail": saved.user.email, "createdAt": saved.created_at.isoformat(),
    } for saved in saved_albums]
    items.extend({
        "id": f"artist:{follow.pk}", "kind": "Artist", "item": follow.creator.artist_name,
        "creator": follow.creator.artist_name, "ownerName": follow.user.first_name or follow.user.get_username(),
        "ownerEmail": follow.user.email, "createdAt": follow.created_at.isoformat(),
    } for follow in follows)
    items.extend({
        "id": f"song:{affinity.pk}", "kind": "Liked song", "item": affinity.song.title,
        "creator": affinity.song.creator.artist_name, "ownerName": affinity.user.first_name or affinity.user.get_username(),
        "ownerEmail": affinity.user.email, "createdAt": affinity.updated_at.isoformat(),
    } for affinity in liked_tracks)
    items.extend({
        "id": f"recent-song:{affinity.pk}", "kind": "Recently played", "item": affinity.song.title,
        "creator": affinity.song.creator.artist_name, "ownerName": affinity.user.first_name or affinity.user.get_username(),
        "ownerEmail": affinity.user.email, "createdAt": affinity.last_played_at.isoformat(),
    } for affinity in recently_played if affinity.last_played_at)
    for activity in activity_rows:
        if activity.kind == ListenerLibraryActivity.Kind.VIDEO_PLAY and activity.song_id:
            kind = "Video play"
            item = activity.song.title
            creator = activity.song.creator.artist_name
        elif activity.kind == ListenerLibraryActivity.Kind.SEARCH_SONG and activity.song_id:
            kind = "Song search"
            item = activity.song.title
            creator = activity.song.creator.artist_name
        elif activity.kind == ListenerLibraryActivity.Kind.SEARCH_ARTIST and activity.creator_id:
            kind = "Artist search"
            item = activity.creator.artist_name
            creator = activity.creator.artist_name
        else:
            kind = "Search query"
            item = activity.query
            creator = ""
        items.append({
            "id": f"activity:{activity.pk}", "kind": kind, "item": item,
            "creator": creator, "ownerName": activity.user.first_name or activity.user.get_username(),
            "ownerEmail": activity.user.email, "createdAt": activity.created_at.isoformat(),
        })
    items.extend({
        "id": f"playlist:{playlist.pk}", "kind": playlist.kind, "item": playlist.name,
        "creator": "", "ownerName": playlist.owner.first_name or playlist.owner.get_username(),
        "ownerEmail": playlist.owner.email, "createdAt": playlist.updated_at.isoformat(),
    } for playlist in playlists)
    items.sort(key=lambda item: item["createdAt"], reverse=True)
    return JsonResponse({
        "counts": {
            "playlists": ListenerPlaylist.objects.count(),
            "albums": ListenerAlbumSave.objects.count(),
            "artists": CreatorFollow.objects.count(),
            "likedSongs": ListenerTrackAffinity.objects.filter(liked=True).count(),
            "recentPlays": ListenerTrackAffinity.objects.filter(play_count__gt=0).count(),
            "recentSearches": ListenerLibraryActivity.objects.filter(
                kind__in=(
                    ListenerLibraryActivity.Kind.SEARCH_QUERY,
                    ListenerLibraryActivity.Kind.SEARCH_SONG,
                    ListenerLibraryActivity.Kind.SEARCH_ARTIST,
                )
            ).count(),
            "videoPlays": ListenerLibraryActivity.objects.filter(kind=ListenerLibraryActivity.Kind.VIDEO_PLAY).count(),
        },
        "items": items[:2000],
    })


@require_POST
@admin_session_required("approvals.write")
def admin_review_playlist(request, playlist_id):
    data = _json_body(request)
    if not isinstance(data, dict) or data.get("decision") not in ("approve", "reject"):
        return JsonResponse({"error": "Choose approve or reject."}, status=400)
    playlist = ListenerPlaylist.objects.filter(pk=playlist_id, is_deleted=False).first()
    if not playlist: return JsonResponse({"error": "Playlist not found."}, status=404)
    if playlist.kind == ListenerPlaylist.Kind.FOLDER:
        return JsonResponse({"error": "Folders do not require review."}, status=400)
    if data["decision"] == "approve" and not playlist.cover:
        return JsonResponse({"error": "This playlist needs a cover photo before it can be approved."}, status=400)
    playlist.visibility = ListenerPlaylist.Visibility.PUBLIC if data["decision"] == "approve" else ListenerPlaylist.Visibility.REJECTED
    playlist.review_note = str(data.get("note", ""))[:500]
    playlist.save(update_fields=["visibility", "review_note", "updated_at"])
    _activity("admin.playlist_reviewed", f"Admin {data['decision']}d playlist {playlist.name}", request.user, playlist,
        {"decision": data["decision"], "note": playlist.review_note})
    return JsonResponse({"playlist": {**_playlist_payload(playlist), "ownerEmail": playlist.owner.email,
        "ownerName": playlist.owner.first_name or playlist.owner.get_username()}})


@require_POST
@admin_session_required("content.write")
def admin_playlist_status(request, playlist_id):
    data = _json_body(request)
    if not isinstance(data, dict) or not isinstance(data.get("deleted"), bool):
        return JsonResponse({"error": "Choose whether this playlist should be removed or restored."}, status=400)
    playlist = ListenerPlaylist.objects.filter(pk=playlist_id).first()
    if not playlist: return JsonResponse({"error": "Playlist not found."}, status=404)
    playlist.is_deleted = data["deleted"]
    playlist.save(update_fields=["is_deleted", "updated_at"])
    _activity("admin.playlist_status", f"Admin {'removed' if playlist.is_deleted else 'restored'} playlist {playlist.name}", request.user, playlist,
        {"deleted": playlist.is_deleted})
    return JsonResponse({"playlist": {**_playlist_payload(playlist), "ownerEmail": playlist.owner.email,
        "ownerName": playlist.owner.first_name or playlist.owner.get_username()}})


@require_GET
@admin_session_required()
def admin_creator_data(request):
    creators=[]
    for profile in CreatorProfile.objects.select_related("user","payment").order_by("-created_at"):
        label=getattr(profile,"record_label",None)
        genre=profile.songs.values("genre").annotate(total=Count("id")).order_by("-total","genre").first()
        creators.append({
            "id":profile.pk,"userId":profile.user_id,"name":profile.artist_name,"email":profile.user.email,
            "status":profile.status,"created":profile.created_at.isoformat(),"payment":profile.payment.reference,
            "feePaid":profile.payment.status==CreatorPayment.Status.SUCCEEDED,"payout":profile.payment.payout_number,
            "songs":profile.songs.exclude(media_type=StudioSong.MediaType.VIDEO).count(),"streams":profile.songs.aggregate(total=Count("counted_streams"))["total"] or 0,
            "followers":profile.followers.count(),"genre":genre["genre"] if genre else "",
            "country":profile.country,"identityStatus":profile.identity_status,
            "identitySubmittedAt":profile.identity_submitted_at.isoformat() if profile.identity_submitted_at else None,
            "hasIdentityDocument":bool(profile.identity_document),
            "fullName":profile.full_name,"contactEmail":profile.contact_email,"phone":profile.phone,
            "address":profile.address,"city":profile.city,"postalCode":profile.postal_code,"taxId":profile.tax_id,
            "labelName":label.name if label else "",
            "labelLegalName":label.legal_name if label else "",
            "labelRegistrationNumber":label.registration_number if label else "",
            "labelTaxId":label.tax_id if label else "",
            "labelCountry":label.country if label else "",
            "labelAddress":label.address if label else "",
            "labelCity":label.city if label else "",
            "labelPostalCode":label.postal_code if label else "",
            "labelEmail":label.email if label else "",
            "labelPhone":label.phone if label else "",
            "labelWebsite":label.website if label else "",
            "labelDescription":label.description if label else "",
            "labelLogoId":label.logo.url if label and label.logo else None,
            "labelActive":label.active if label else False,
        })
    payments=[{"reference":p.reference,"email":p.user.email,"amount":p.amount_ugx,"method":p.method,"status":p.status,"provider":p.provider,"created":p.created_at.isoformat()} for p in CreatorPayment.objects.select_related("user").order_by("-created_at")]
    queue=[{**_song_payload(s,True),"artist":s.creator.artist_name,"email":s.creator.user.email,
        "reviewIssues":_song_review_issues(s,_song_review_date(s))}
        for s in StudioSong.objects.filter(review_status=StudioSong.Review.PENDING)
        .select_related("creator","creator__user")
        .prefetch_related("split_agreements__shares__recipient")]
    activities=[{"id":a.pk,"kind":a.kind,"actor":a.actor_label,"description":a.description,"target":a.target_label,
        "targetType":a.target_type,"targetId":a.target_id,"created":a.created_at.isoformat(),"metadata":a.metadata}
        for a in PlatformActivity.objects.all()[:500]]
    payouts=[{"id":str(p.pk),"creator":p.creator.artist_name,"email":p.creator.user.email,"amount":p.amount_ugx,"number":p.payout_number,"status":p.status,"created":p.created_at.isoformat(),"note":p.review_note} for p in CreatorPayoutRequest.objects.select_related("creator","creator__user").order_by("-created_at")]
    platform=PlatformSettings.current()
    playlist_queue=[{**_playlist_payload(p),"ownerEmail":p.owner.email,"ownerName":p.owner.first_name or p.owner.get_username(),"createdAt":p.created_at.isoformat()}
        for p in ListenerPlaylist.objects.filter(visibility=ListenerPlaylist.Visibility.PENDING,is_deleted=False).select_related("owner").prefetch_related("entries")]
    role = request.admin_role
    can_manage_artists = role in ("super", "moderator", "content")
    can_review = role in ("super", "moderator", "content")
    can_manage_finance = role == "super" or _admin_can(role, "finance.write") or _admin_can(role, "payouts.write") or _admin_can(role, "controls.write")
    can_view_activity = role == "super"
    if not can_manage_finance:
        for creator in creators:
            creator["payout"] = ""
    return JsonResponse({
        "creators": creators if can_manage_artists else [],
        "payments": payments if can_manage_finance else [],
        "queue": queue if can_review else [],
        "playlistQueue": playlist_queue if can_review else [],
        "activities": activities if can_view_activity else [],
        "payouts": payouts if can_manage_finance else [],
        "settings": {
            "fee": platform.registration_fee_ugx if can_manage_finance else 0,
            "rate": platform.stream_rate_ugx if can_manage_finance else 0,
            "minPayout": platform.minimum_payout_ugx if can_manage_finance else 0,
            "requireReview": platform.require_review if role == "super" or _admin_can(role, "controls.write") else False,
            "uploadsEnabled": platform.uploads_enabled if role == "super" or _admin_can(role, "controls.write") else False,
            "signupsOpen": platform.signups_open if role == "super" or _admin_can(role, "controls.write") else False,
            "maxUploadMb": platform.max_upload_mb if can_manage_finance else 0,
            "extraConfig": platform.extra_config if role == "super" else {},
        },
    })


@require_POST
@admin_session_required("artists.write")
def admin_creator_profile_update(request, creator_id):
    data=_json_body(request)
    if not isinstance(data,dict):
        return JsonResponse({"error":"Invalid request body."},status=400)
    profile=CreatorProfile.objects.filter(pk=creator_id).first()
    if not profile:
        return JsonResponse({"error":"Creator not found."},status=404)
    try:
        _apply_creator_profile_updates(profile,data)
    except ValueError as exc:
        return JsonResponse({"error":str(exc)},status=400)
    except IntegrityError:
        return JsonResponse({"error":"That artist name is already in use."},status=409)
    label_keys={
        "labelName","labelLegalName","labelRegistrationNumber","labelTaxId","labelCountry",
        "labelAddress","labelCity","labelPostalCode","labelEmail","labelPhone",
        "labelWebsite","labelDescription","labelActive",
    }
    if label_keys.intersection(data):
        label=getattr(profile,"record_label",None)
        if not label:
            label=CreatorRecordLabel(creator=profile,name=str(data.get("labelName","")).strip())
        label_data={
            "name":data["labelName"] if "labelName" in data else label.name,
            "legalName":data.get("labelLegalName",label.legal_name),
            "registrationNumber":data.get("labelRegistrationNumber",label.registration_number),
            "taxId":data.get("labelTaxId",label.tax_id),
            "country":data.get("labelCountry",label.country),
            "address":data.get("labelAddress",label.address),
            "city":data.get("labelCity",label.city),
            "postalCode":data.get("labelPostalCode",label.postal_code),
            "email":data.get("labelEmail",label.email),
            "phone":data.get("labelPhone",label.phone),
            "website":data.get("labelWebsite",label.website),
            "description":data.get("labelDescription",label.description),
            "active":data.get("labelActive",label.active),
        }
        try:
            _apply_creator_record_label_updates(label,label_data)
        except ValueError as exc:
            return JsonResponse({"error":str(exc)},status=400)
    _activity("admin.creator_profile_updated",f"Admin updated {profile.artist_name}'s creator profile",
        request.user,profile,{"fields":sorted(data.keys())})
    return JsonResponse({"creator":_creator_payload(profile)})


@require_GET
@admin_session_required("approvals.write")
def admin_creator_identity_document(request, creator_id):
    profile = CreatorProfile.objects.filter(pk=creator_id).first()
    if not profile or not profile.identity_document or not profile.identity_document.storage.exists(profile.identity_document.name):
        return JsonResponse({"error": "Identity document not found."}, status=404)
    extension = Path(profile.identity_document.name).suffix.lower()
    content_type = mimetypes.guess_type(f"identity{extension}")[0] or "application/octet-stream"
    response = FileResponse(
        profile.identity_document.open("rb"),
        as_attachment=False,
        filename=f"creator-identity-{profile.pk}{extension}",
        content_type=content_type,
    )
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


@require_POST
@admin_session_required("approvals.write")
def admin_creator_identity_review(request, creator_id):
    data = _json_body(request)
    status = data.get("status") if isinstance(data, dict) else None
    note = str(data.get("note", "")).strip()[:500] if isinstance(data, dict) else ""
    if status not in (CreatorProfile.IdentityStatus.APPROVED, CreatorProfile.IdentityStatus.REJECTED):
        return JsonResponse({"error": "Choose approved or rejected for the identity review."}, status=400)
    if status == CreatorProfile.IdentityStatus.REJECTED and not note:
        return JsonResponse({"error": "Add a reason when returning an identity document."}, status=400)
    profile = CreatorProfile.objects.filter(pk=creator_id).first()
    if not profile or not profile.identity_document:
        return JsonResponse({"error": "Submitted identity document not found."}, status=404)
    profile.identity_document.delete(save=False)
    profile.identity_status = status
    profile.identity_review_note = note
    profile.save(update_fields=["identity_document", "identity_status", "identity_review_note", "updated_at"])
    _activity(f"creator.identity_{status}", f"Admin reviewed {profile.artist_name}'s identity document", request.user, profile,
        {"status": status, "note": note})
    return JsonResponse({"id": profile.pk, "identityStatus": profile.identity_status, "identityReviewNote": profile.identity_review_note})


@require_POST
@admin_session_required("artists.write")
def admin_creator_status(request, creator_id):
    data = _json_body(request)
    status = data.get("status") if isinstance(data, dict) else None
    if status not in (CreatorProfile.Status.ACTIVE, CreatorProfile.Status.SUSPENDED):
        return JsonResponse({"error": "Choose active or suspended."}, status=400)
    profile = CreatorProfile.objects.select_related("user").filter(pk=creator_id).first()
    if not profile:
        return JsonResponse({"error": "Creator not found."}, status=404)
    if status == CreatorProfile.Status.ACTIVE and profile.identity_status != CreatorProfile.IdentityStatus.APPROVED:
        return JsonResponse({"error": "Approve the creator's identity before activating this account."}, status=400)
    profile.status = status
    profile.save(update_fields=["status", "updated_at"])
    _activity("admin.creator_status", f"Admin set {profile.artist_name} to {status}", request.user, profile, {"status": status})
    return JsonResponse({"id": profile.pk, "status": profile.status})


@require_POST
@admin_session_required("payouts.write")
def admin_payout_status(request, payout_id):
    data = _json_body(request)
    valid = {
        CreatorPayoutRequest.Status.APPROVED,
        CreatorPayoutRequest.Status.PAID,
        CreatorPayoutRequest.Status.HELD,
        CreatorPayoutRequest.Status.REJECTED,
    }
    if not isinstance(data, dict) or data.get("status") not in valid:
        return JsonResponse({"error": "Choose a valid payout status."}, status=400)
    try:
        payout = CreatorPayoutRequest.objects.select_related("creator").get(pk=payout_id)
    except CreatorPayoutRequest.DoesNotExist:
        return JsonResponse({"error": "Payout request not found."}, status=404)

    next_status = data["status"]
    allowed_transitions = {
        CreatorPayoutRequest.Status.PENDING: {
            CreatorPayoutRequest.Status.APPROVED,
            CreatorPayoutRequest.Status.HELD,
            CreatorPayoutRequest.Status.REJECTED,
        },
        CreatorPayoutRequest.Status.HELD: {
            CreatorPayoutRequest.Status.APPROVED,
            CreatorPayoutRequest.Status.REJECTED,
        },
        CreatorPayoutRequest.Status.APPROVED: {
            CreatorPayoutRequest.Status.PAID,
            CreatorPayoutRequest.Status.HELD,
            CreatorPayoutRequest.Status.REJECTED,
        },
    }
    if next_status not in allowed_transitions.get(payout.status, set()):
        return JsonResponse({"error": f"A payout cannot be changed from {payout.status} to {next_status}."}, status=400)

    note = str(data.get("note", "")).strip()[:1000]
    if next_status == CreatorPayoutRequest.Status.PAID and not note:
        return JsonResponse({"error": "Provide the external transfer reference before recording this payout as paid."}, status=400)
    if next_status in (CreatorPayoutRequest.Status.HELD, CreatorPayoutRequest.Status.REJECTED) and not note:
        return JsonResponse({"error": "Add a note when holding or rejecting a payout."}, status=400)

    payout.status = next_status
    payout.review_note = note
    if next_status in (CreatorPayoutRequest.Status.PAID, CreatorPayoutRequest.Status.REJECTED):
        payout.processed_at = timezone.now()
    payout.save(update_fields=["status", "review_note", "processed_at"])
    _activity(
        "admin.payout_updated",
        f"Admin marked {payout.creator.artist_name}'s payout {payout.status}",
        request.user,
        payout,
        {"status": payout.status, "note": payout.review_note},
    )
    return JsonResponse({"id": str(payout.pk), "status": payout.status, "note": payout.review_note})


@require_GET
@admin_session_required("content.write", "approvals.write")
def admin_songs(request):
    songs = StudioSong.objects.select_related("creator", "creator__user").prefetch_related("albums", "metrics", "split_agreements__shares__recipient").annotate(
        stream_total=Count("counted_streams")).order_by("-created_at")[:3000]
    plays = {
        row["song_id"]: row["total"]
        for row in ListenerLibraryActivity.objects.filter(
            kind=ListenerLibraryActivity.Kind.VIDEO_PLAY,
        ).values("song_id").annotate(total=Sum("play_count"))
    }
    rows = []
    for song in songs:
        payload = _song_payload(song, True)
        album = song.albums.first()
        payload.update({"artist": song.creator.artist_name, "creatorId": song.creator_id, "email": song.creator.user.email,
            "album": album.title if album else "",
            "streams": song.stream_total, "likes": sum(metric.likes for metric in song.metrics.all()),
            "hasVideo": bool(song.video_file), "hasLyrics": bool(song.lyrics),
            "videoPlays": plays.get(song.pk, 0), "createdAt": song.created_at.isoformat()})
        rows.append(payload)
    return JsonResponse({"songs": rows})


@require_GET
@admin_session_required("content.write", "approvals.write")
def admin_song_detail(request, song_id):
    try:
        song = StudioSong.objects.select_related("creator", "creator__user").prefetch_related("albums", "metrics", "split_agreements__shares__recipient").annotate(
            stream_total=Count("counted_streams")).get(pk=song_id)
    except StudioSong.DoesNotExist:
        return JsonResponse({"error": "Song not found."}, status=404)
    plays = ListenerLibraryActivity.objects.filter(
        kind=ListenerLibraryActivity.Kind.VIDEO_PLAY, song=song,
    ).aggregate(total=Sum("play_count"))["total"] or 0
    album = song.albums.first()
    payload = _song_payload(song, True)
    payload.update({
        "artist": song.creator.artist_name, "creatorId": song.creator_id, "email": song.creator.user.email,
        "album": album.title if album else "", "streams": song.stream_total,
        "likes": sum(metric.likes for metric in song.metrics.all()),
        "hasVideo": bool(song.video_file), "hasLyrics": bool(song.lyrics), "videoPlays": plays,
        "createdAt": song.created_at.isoformat(),
        "reviewIssues": _song_review_issues(song, _song_review_date(song)),
    })
    return JsonResponse({"song": payload})


@require_POST
@admin_session_required("content.write")
def admin_song_status(request, song_id):
    data = _json_body(request)
    if not isinstance(data, dict) or data.get("status") not in ("takedown", "restore"):
        return JsonResponse({"error": "Choose take down or restore."}, status=400)
    try: song = StudioSong.objects.select_related("creator").get(pk=song_id)
    except StudioSong.DoesNotExist: return JsonResponse({"error": "Song not found."}, status=404)
    if data["status"] == "takedown":
        song.takedown = True
        song.review_note = str(data.get("note", ""))[:1000]
    else:
        if song.review_status != StudioSong.Review.APPROVED:
            return JsonResponse({"error": "Only an approved release can be restored."}, status=400)
        song.takedown = False
        song.review_note = ""
    song.save(update_fields=["takedown", "review_note", "updated_at"])
    _activity("admin.release_status", f"Admin {'took down' if song.takedown else 'restored'} {song.title}", request.user, song,
        {"takedown": song.takedown, "note": song.review_note})
    return JsonResponse({"song": _song_payload(song, True)})


@require_POST
@admin_session_required("approvals.write")
def admin_review_song(request, song_id):
    data=_json_body(request)
    if not isinstance(data,dict) or data.get("decision") not in ("approve","reject"):
        return JsonResponse({"error":"Choose approve or reject."},status=400)
    try: song=StudioSong.objects.select_related("creator").get(pk=song_id)
    except StudioSong.DoesNotExist: return JsonResponse({"error":"Song not found."},status=404)
    if song.review_status != StudioSong.Review.PENDING:
        return JsonResponse({"error":"Only a release awaiting review can be approved or rejected."},status=409)
    note = data.get("note", "")
    if not isinstance(note, str):
        return JsonResponse({"error":"The review note must be text."},status=400)
    note = note.strip()[:1000]
    if data["decision"] == "reject" and not note:
        return JsonResponse({"error":"Add a reason before rejecting this release."},status=400)
    if data["decision"] == "approve":
        issues = _song_review_issues(song, _song_review_date(song))
        if issues:
            return JsonResponse({"error":issues[0],"checks":issues},status=400)
    song.review_status=StudioSong.Review.APPROVED if data["decision"]=="approve" else StudioSong.Review.REJECTED
    song.review_note=note
    song.reviewed_at=timezone.now()
    if data["decision"]=="approve":
        song.visibility=song.requested_visibility
        song.live_at=song.publish_at if song.requested_visibility == StudioSong.Visibility.SCHEDULED and song.publish_at else timezone.now()
    else: song.visibility=StudioSong.Visibility.DRAFT
    song.save()
    _activity("admin.release_reviewed",f"Admin {data['decision']}d {song.title}",request.user,song,{"decision":data["decision"],"note":song.review_note})
    return JsonResponse({"song":_song_payload(song,True)})


@require_POST
@admin_session_required("controls.write")
def admin_platform_settings(request):
    data=_json_body(request)
    if not isinstance(data,dict): return JsonResponse({"error":"Invalid request body."},status=400)
    audit_reason = data.get("audit_reason", "")
    if not isinstance(audit_reason, str):
        return JsonResponse({"error": "audit_reason must be text."}, status=400)
    audit_reason = audit_reason.strip()[:500]
    settings=PlatformSettings.current()
    allowed={"registration_fee_ugx":("registration_fee_ugx",1_000_000_000),"stream_rate_ugx":("stream_rate_ugx",1_000_000),"minimum_payout_ugx":("minimum_payout_ugx",1_000_000_000),"require_review":("require_review",None),"uploads_enabled":("uploads_enabled",None),"signups_open":("signups_open",None),"max_upload_mb":("max_upload_mb",10_000),"min_stream_seconds":("min_stream_seconds",600)}
    changed=[]
    for key,(field,maximum) in allowed.items():
        if key not in data: continue
        value=data[key]
        if maximum is None:
            if not isinstance(value,bool): return JsonResponse({"error":f"{key} must be true or false."},status=400)
        else:
            try: value=int(value)
            except (TypeError,ValueError): return JsonResponse({"error":f"{key} must be a whole number."},status=400)
            if value<0 or value>maximum: return JsonResponse({"error":f"{key} is outside the allowed range."},status=400)
        if getattr(settings,field)!=value: changed.append((field,getattr(settings,field),value));setattr(settings,field,value)
    config_changed = []
    if "extra_config" in data:
        incoming = data["extra_config"]
        if not isinstance(incoming, dict):
            return JsonResponse({"error": "extra_config must be an object."}, status=400)
        current = dict(settings.extra_config)
        allowed_config_keys = {
            "maintenance", "maintenanceMsg", "explicitAllowed", "videoEnabled", "lyricsEnabled",
            "adsEnabled", "autoModeration", "profanityFilter", "duplicateDetection", "platformCut", "flags",
        }
        if set(incoming) - allowed_config_keys:
            return JsonResponse({"error": "extra_config contains unsupported settings."}, status=400)
        bool_keys = ("maintenance", "explicitAllowed", "videoEnabled", "lyricsEnabled", "adsEnabled",
            "autoModeration", "profanityFilter", "duplicateDetection")
        bool_defaults = {
            "maintenance": False, "explicitAllowed": True, "videoEnabled": True, "lyricsEnabled": True,
            "adsEnabled": True, "autoModeration": True, "profanityFilter": True, "duplicateDetection": True,
        }
        for key in bool_keys:
            if key in incoming:
                if not isinstance(incoming[key], bool):
                    return JsonResponse({"error": f"{key} must be true or false."}, status=400)
                if current.get(key, bool_defaults[key]) != incoming[key]:
                    config_changed.append(key)
                    current[key] = incoming[key]
        if "maintenanceMsg" in incoming:
            if not isinstance(incoming["maintenanceMsg"], str):
                return JsonResponse({"error": "maintenanceMsg must be text."}, status=400)
            message = incoming["maintenanceMsg"].strip()[:300]
            if current.get("maintenanceMsg", "") != message:
                config_changed.append("maintenanceMsg")
                current["maintenanceMsg"] = message
        if "platformCut" in incoming:
            try:
                cut = int(incoming["platformCut"])
            except (TypeError, ValueError):
                return JsonResponse({"error": "platformCut must be a whole number."}, status=400)
            if not 0 <= cut <= 100:
                return JsonResponse({"error": "platformCut must be between 0 and 100."}, status=400)
            if current.get("platformCut", 15) != cut:
                config_changed.append("platformCut")
                current["platformCut"] = cut
        if "flags" in incoming:
            flags = incoming["flags"]
            if not isinstance(flags, list) or len(flags) > 50:
                return JsonResponse({"error": "flags must be a list of at most 50 entries."}, status=400)
            validated_flags = []
            for flag in flags:
                if not isinstance(flag, dict) or not isinstance(flag.get("id"), str) or not isinstance(flag.get("on"), bool):
                    return JsonResponse({"error": "Each feature flag needs an id and boolean state."}, status=400)
                try:
                    rollout = int(flag.get("rollout", 100))
                except (TypeError, ValueError):
                    return JsonResponse({"error": "Feature flag rollout must be a whole number."}, status=400)
                if not 0 <= rollout <= 100:
                    return JsonResponse({"error": "Feature flag rollout must be between 0 and 100."}, status=400)
                validated_flags.append({
                    "id": flag["id"][:40],
                    "name": str(flag.get("name", ""))[:100],
                    "desc": str(flag.get("desc", ""))[:300],
                    "on": flag["on"],
                    "rollout": rollout,
                })
            if current.get("flags", []) != validated_flags:
                config_changed.append("flags")
                current["flags"] = validated_flags
        settings.extra_config = current
    financial_fields = {"registration_fee_ugx", "stream_rate_ugx", "minimum_payout_ugx", "max_upload_mb"}
    if any(field in financial_fields for field, _, _ in changed) and not audit_reason:
        return JsonResponse({"error": "Provide a reason for changing money and payout limits."}, status=400)
    if "maintenance" in config_changed and not audit_reason:
        return JsonResponse({"error": "Provide a reason for changing maintenance mode."}, status=400)
    if changed or config_changed:
        settings.save()
        _activity("admin.platform_settings", "Admin changed Creator Studio platform settings", request.user, settings,
            {"reason": audit_reason, "changes":[{"field":f,"from":old,"to":new} for f,old,new in changed] + [
                {"field":field} for field in config_changed
            ]})
    return JsonResponse({"settings":{"registration_fee_ugx":settings.registration_fee_ugx,"stream_rate_ugx":settings.stream_rate_ugx,
        "minimum_payout_ugx":settings.minimum_payout_ugx,"require_review":settings.require_review,"uploads_enabled":settings.uploads_enabled,
        "signups_open":settings.signups_open,"max_upload_mb":settings.max_upload_mb,"min_stream_seconds":settings.min_stream_seconds,
        "extra_config":settings.extra_config}})


def _is_configured_superadmin(user):
    configured_email = getattr(settings, "SUPERADMIN_EMAIL", "").strip().lower()
    return bool(
        configured_email
        and user.is_authenticated
        and user.is_superuser
        and user.email.lower() == configured_email
    )


@require_POST
def admin_login(request):
    data = _json_body(request)
    if not isinstance(data, dict):
        return JsonResponse({"error": "Invalid request body."}, status=400)
    identifier = str(data.get("identifier", "")).strip()
    password = data.get("password", "")
    if not identifier or not isinstance(password, str):
        return JsonResponse({"error": "Email/username or password is incorrect."}, status=401)

    User = get_user_model()
    configured_email = getattr(settings, "SUPERADMIN_EMAIL", "").strip()
    if configured_email and identifier.casefold() == configured_email.casefold():
        candidate = User.objects.filter(email__iexact=configured_email, is_superuser=True).first()
    else:
        candidate = User.objects.filter(
            Q(email__iexact=identifier) | Q(**{f"{User.USERNAME_FIELD}__iexact": identifier})
        ).first()
    user = authenticate(request, username=candidate.get_username(), password=password) if candidate else None
    if user is None or not _admin_role(user):
        return JsonResponse({"error": "Email or password is incorrect."}, status=401)

    auth_login(request, user)
    request.session["scooobi_admin_active"] = True
    request.session.set_expiry(0)
    _activity("admin.login", f"{_admin_role(user)} admin signed in", user, user, {"role": _admin_role(user)})
    return JsonResponse({"authenticated": True, "user": _user_payload(user)})


@require_GET
def current_admin(request):
    if not request.session.get("scooobi_admin_active") or not _admin_role(request.user):
        return JsonResponse({"authenticated": False, "user": None})
    return JsonResponse({"authenticated": True, "user": _user_payload(request.user)})


@require_POST
def admin_logout(request):
    user=request.user if request.user.is_authenticated else None
    if user: _activity("admin.logout", "Admin signed out", user, user, {"role": _admin_role(user)})
    auth_logout(request)
    return JsonResponse({"authenticated": False, "user": None})


def _admin_user_payload(user, streams=None):
    try:
        profile = user.profile
    except UserProfile.DoesNotExist:
        profile = None
    return {
        "id": user.pk,
        "email": user.email,
        "username": user.get_username(),
        "display_name": user.first_name or user.get_username(),
        "is_active": user.is_active,
        "is_staff": user.is_staff,
        "is_superuser": user.is_superuser,
        "date_joined": user.date_joined.isoformat() if user.date_joined else None,
        "last_login": user.last_login.isoformat() if user.last_login else None,
        "date_of_birth": profile.date_of_birth.isoformat() if profile and profile.date_of_birth else None,
        "bio": profile.bio if profile else "",
        "country": profile.country if profile else "",
        "account_type": profile.account_type if profile else UserProfile.AccountType.LISTENER,
        "streams": streams if streams is not None else CountedStream.objects.filter(listener_key=f"user:{user.pk}").count(),
    }


@require_GET
@admin_session_required("users.write")
def admin_users(request):
    User = get_user_model()
    users = list(User.objects.order_by("-date_joined"))
    stream_counts = dict(CountedStream.objects.filter(listener_key__startswith="user:").values("listener_key").annotate(
        total=Count("id")).values_list("listener_key", "total"))
    return JsonResponse({"users": [
        _admin_user_payload(user, stream_counts.get(f"user:{user.pk}", 0))
        for user in users
    ]})


@require_GET
@admin_session_required("team.write")
def admin_team(request):
    User = get_user_model()
    eligible = request.GET.get("eligible") == "1"
    users = User.objects.all()
    if eligible:
        users = users.filter(is_active=True, is_staff=False, is_superuser=False)
    else:
        users = users.filter(Q(is_staff=True) | Q(is_superuser=True))
    return JsonResponse({"members": [{
        "id": user.pk,
        "email": user.email,
        "username": user.get_username(),
        "display_name": user.first_name or user.get_username(),
        "role": _assigned_admin_role(user),
        "is_active": user.is_active,
        "is_superuser": user.is_superuser,
        "last_login": user.last_login.isoformat() if user.last_login else None,
    } for user in users.order_by("email")]})


@require_POST
@admin_session_required("team.write")
def admin_team_member_update(request, user_id):
    if not _is_configured_superadmin(request.user):
        return JsonResponse({"error": "Only the configured superadmin can change admin access."}, status=403)
    data = _json_body(request)
    if not isinstance(data, dict):
        return JsonResponse({"error": "Invalid request body."}, status=400)
    if request.user.pk == user_id:
        return JsonResponse({"error": "You cannot change your own admin access."}, status=400)
    User = get_user_model()
    try:
        member = User.objects.get(pk=user_id)
    except User.DoesNotExist:
        return JsonResponse({"error": "Account not found."}, status=404)
    if member.is_superuser:
        return JsonResponse({"error": "Superuser access cannot be changed here."}, status=403)
    role = data.get("role")
    if role not in (*ADMIN_ROLE_PERMISSIONS.keys(), None, ""):
        return JsonResponse({"error": "Choose a supported admin role or remove admin access."}, status=400)
    is_active = data.get("is_active", member.is_active)
    if not isinstance(is_active, bool):
        return JsonResponse({"error": "Account status must be active or disabled."}, status=400)
    member.is_active = is_active
    member.groups.remove(*member.groups.filter(name__startswith="scooobi-admin-"))
    if role:
        group, _ = Group.objects.get_or_create(name=f"scooobi-admin-{role}")
        member.groups.add(group)
    member.is_staff = bool(role)
    member.save(update_fields=["is_active", "is_staff"])
    _activity("admin.team_access", f"Admin access updated for {member.email}", request.user, member, {
        "role": role or None, "is_active": member.is_active,
    })
    return JsonResponse({"member": {
        "id": member.pk,
        "email": member.email,
        "username": member.get_username(),
        "display_name": member.first_name or member.get_username(),
        "role": _assigned_admin_role(member),
        "is_active": member.is_active,
        "is_superuser": member.is_superuser,
        "last_login": member.last_login.isoformat() if member.last_login else None,
    }})


@require_GET
@admin_session_required("users.write")
def admin_user_detail(request, user_id):
    User = get_user_model()
    try:
        user = User.objects.get(pk=user_id)
    except User.DoesNotExist:
        return JsonResponse({"error": "Account not found."}, status=404)
    return JsonResponse({"user": _admin_user_payload(user)})


@require_POST
@admin_session_required("users.write")
def admin_user_status(request, user_id):
    data = _json_body(request)
    if not isinstance(data, dict) or not isinstance(data.get("is_active"), bool):
        return JsonResponse({"error": "Choose whether the account should be active."}, status=400)
    User = get_user_model()
    try:
        user = User.objects.get(pk=user_id)
    except User.DoesNotExist:
        return JsonResponse({"error": "Account not found."}, status=404)
    if user.is_superuser:
        return JsonResponse({"error": "The superadmin account cannot be disabled here."}, status=403)
    user.is_active = data["is_active"]
    user.save(update_fields=["is_active"])
    _activity("admin.user_status",f"Admin {'enabled' if user.is_active else 'disabled'} account {user.email}",request.user,user,{"is_active":user.is_active})
    return JsonResponse({"user": _admin_user_payload(user)})
