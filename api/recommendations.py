import math
import re
import uuid
from collections import defaultdict
from datetime import timedelta

from django.db.models import Count, Q
from django.utils import timezone

from .models import (
    CountedStream,
    CreatorFollow,
    ListenerAlbumSave,
    ListenerLibraryActivity,
    ListenerMix,
    ListenerPlaylist,
    ListenerPlaylistEntry,
    ListenerTrackAffinity,
    StudioSong,
    UserProfile,
)


ALGORITHM_VERSION = 1
MIX_COLORS = ("#cdf564", "#f06eb8", "#4aa3f0", "#b9a3e6", "#f2b24d")
MAX_MIXES = 5
MAX_TRACKS = 30
SEARCH_HISTORY_DAYS = 60


def _genre_key(value):
    return re.sub(r"[^a-z0-9]+", "-", value.casefold()).strip("-") or "other"


def _play_affinity(row, now):
    plays = row.play_count
    liked = row.liked
    if not plays and not liked:
        return 0
    age_days = max(0, (now - row.last_played_at).total_seconds() / 86400) if row.last_played_at else (0 if liked else 365)
    recency = math.exp(-age_days / 45)
    return (math.log1p(plays) * 2 + (2.5 if liked else 0)) * (0.35 + 0.65 * recency)


def _search_preferences(user, available, now):
    """Translate recent searches into genre and artist taste signals."""
    genre_scores = defaultdict(float)
    artist_scores = defaultdict(float)
    songs_by_creator = defaultdict(list)
    genre_terms = {}
    creator_terms = {}
    song_terms = {}
    for song in available:
        songs_by_creator[song.creator_id].append(song)
        genre = _genre_key(song.genre.strip() or "Other")
        genre_terms[genre] = set(re.findall(r"[a-z0-9]+", (song.genre or "Other").casefold()))
        creator_terms[song.creator_id] = set(
            re.findall(r"[a-z0-9]+", song.creator.artist_name.casefold())
        )
        song_terms[song.pk] = set(re.findall(r"[a-z0-9]+", song.title.casefold()))
    song_search_scores = defaultdict(float)

    activities = ListenerLibraryActivity.objects.filter(
        user=user,
        kind__in=(
            ListenerLibraryActivity.Kind.SEARCH_QUERY,
            ListenerLibraryActivity.Kind.SEARCH_SONG,
            ListenerLibraryActivity.Kind.SEARCH_ARTIST,
        ),
        created_at__gte=now - timedelta(days=SEARCH_HISTORY_DAYS),
    ).select_related("song", "creator").order_by("-created_at")[:50]
    available_ids = {song.pk for song in available}

    for activity in activities:
        age_days = max(0, (now - activity.created_at).total_seconds() / 86400)
        weight = math.exp(-age_days / 30)
        if activity.song_id and activity.song_id in available_ids:
            song = activity.song
            genre_scores[_genre_key(song.genre.strip() or "Other")] += 2.0 * weight
            artist_scores[song.creator_id] += 1.0 * weight
            continue
        if activity.creator_id:
            creator_songs = songs_by_creator.get(activity.creator_id, ())
            if creator_songs:
                artist_scores[activity.creator_id] += 2.0 * weight
                creator_genres = {_genre_key(song.genre.strip() or "Other") for song in creator_songs}
                for genre in creator_genres:
                    genre_scores[genre] += weight
            continue

        query_terms = {
            term for term in re.findall(r"[a-z0-9]+", activity.query.casefold())
            if len(term) > 2 and term not in {"and", "for", "from", "music", "song", "the", "with"}
        }
        if not query_terms:
            continue
        for genre, terms in genre_terms.items():
            matched_genre_terms = query_terms & terms
            if matched_genre_terms:
                genre_scores[genre] += (
                    1.25 * weight * len(matched_genre_terms) / max(1, len(terms))
                )
        for creator_id, terms in creator_terms.items():
            if query_terms & terms:
                artist_scores[creator_id] += weight
        for song in available:
            matched_title_terms = query_terms & song_terms[song.pk]
            if matched_title_terms:
                song_search_scores[song.pk] += (
                    1.5 * weight * len(matched_title_terms) / len(query_terms)
                )

    return genre_scores, artist_scores, song_search_scores


def get_recommended_public_playlists(user=None, limit=12):
    now = timezone.now()
    playlists_query = ListenerPlaylist.objects.filter(
        visibility=ListenerPlaylist.Visibility.PUBLIC,
        is_deleted=False,
        cover__gt="",
    ).exclude(kind=ListenerPlaylist.Kind.FOLDER)
    if user:
        playlists_query = playlists_query.exclude(owner=user)
    playlists = list(playlists_query.select_related("owner").order_by("-updated_at")[:300])
    if not playlists:
        return {"playlists": [], "personalized": False}

    playlist_tracks = defaultdict(list)
    playlist_ids = [playlist.pk for playlist in playlists]
    for playlist_id, track_id in ListenerPlaylistEntry.objects.filter(
        playlist_id__in=playlist_ids
    ).order_by("playlist_id", "position").values_list("playlist_id", "track_id").iterator():
        if len(playlist_tracks[playlist_id]) >= 200:
            continue
        if not isinstance(track_id, str) or not re.fullmatch(r"b_[0-9a-f-]{36}", track_id, re.IGNORECASE):
            continue
        try:
            playlist_tracks[playlist_id].append(uuid.UUID(track_id[2:]))
        except ValueError:
            continue

    available = list(
        StudioSong.objects.filter(
            creator__status="active",
            review_status=StudioSong.Review.APPROVED,
            visibility__in=(StudioSong.Visibility.PUBLIC, StudioSong.Visibility.SCHEDULED),
            takedown=False,
        )
        .filter(Q(publish_at__isnull=True) | Q(publish_at__lte=now))
        .exclude(audio_file="")
        .select_related("creator")
        .annotate(global_streams=Count("counted_streams"))
    )
    songs_by_id = {song.pk: song for song in available}
    playlist_tracks = {
        playlist_id: [song_id for song_id in song_ids if song_id in songs_by_id]
        for playlist_id, song_ids in playlist_tracks.items()
    }
    playlists = [
        playlist for playlist in playlists
        if playlist_tracks.get(playlist.pk)
    ]
    if not playlists:
        return {"playlists": [], "personalized": False}

    global_scores = {}
    for playlist in playlists:
        songs = [songs_by_id[song_id] for song_id in playlist_tracks[playlist.pk]]
        global_scores[playlist.pk] = sum(
            math.log1p(song.global_streams) for song in songs
        ) / math.sqrt(len(songs))

    genre_scores = defaultdict(float)
    artist_scores = defaultdict(float)
    song_scores = defaultdict(float)
    searched_song_scores = defaultdict(float)
    searched_artist_scores = defaultdict(float)
    personalized = False

    if user and not UserProfile.objects.filter(user=user, private_session=True).exists():
        available_ids = [song.pk for song in available]
        affinities = {
            row.song_id: row
            for row in ListenerTrackAffinity.objects.filter(user=user, song_id__in=available_ids)
        }
        listening_scores = defaultdict(float)
        today = timezone.localdate()
        for row in CountedStream.objects.filter(
            listener_key=f"user:{user.pk}",
            personalization_allowed=True,
            song_id__in=available_ids,
            day__gte=today - timedelta(days=90),
        ).values("song_id", "day", "listened_seconds").iterator():
            age_days = max(0, (today - row["day"]).days)
            listening_hours = row["listened_seconds"] / 3600
            listening_scores[row["song_id"]] += (
                1.5 * math.log1p(listening_hours) * math.exp(-age_days / 60)
            )

        searched_genres, searched_artists, searched_songs = _search_preferences(user, available, now)
        searched_song_scores.update(searched_songs)
        searched_artist_scores.update(searched_artists)
        for genre, score in searched_genres.items():
            genre_scores[genre] += score

        for song in available:
            affinity = affinities.get(song.pk)
            score = (_play_affinity(affinity, now) if affinity else 0) + listening_scores[song.pk]
            if not score:
                continue
            song_scores[song.pk] = score
            genre_scores[_genre_key(song.genre.strip() or "Other")] += score
            artist_scores[song.creator_id] += score

        personalized = any((
            any(song_scores.values()),
            any(genre_scores.values()),
            any(searched_artist_scores.values()),
            any(searched_song_scores.values()),
        ))

    def normalized(scores):
        maximum = max(scores.values(), default=0)
        return {key: value / maximum for key, value in scores.items()} if maximum else {}

    max_global_score = max(global_scores.values(), default=0)
    global_scores_normalized = {
        playlist_id: score / max_global_score if max_global_score else 0
        for playlist_id, score in global_scores.items()
    }
    song_norm = normalized(song_scores)
    genre_norm = normalized(genre_scores)
    artist_norm = normalized(artist_scores)
    searched_song_norm = normalized(searched_song_scores)
    searched_artist_norm = normalized(searched_artist_scores)

    ranked = []
    for playlist in playlists:
        songs = playlist_tracks[playlist.pk]
        if personalized:
            track_scores = [
                3.0 * song_norm.get(song_id, 0)
                + 1.5 * genre_norm.get(_genre_key(songs_by_id[song_id].genre.strip() or "Other"), 0)
                + 1.25 * artist_norm.get(songs_by_id[song_id].creator_id, 0)
                + 1.5 * searched_song_norm.get(song_id, 0)
                + 1.2 * searched_artist_norm.get(songs_by_id[song_id].creator_id, 0)
                for song_id in songs
            ]
            top_scores = sorted(track_scores, reverse=True)[:5]
            relevance = sum(top_scores) / max(1, len(top_scores))
            coverage = sum(score > 0 for score in track_scores) / min(10, len(track_scores))
            if not relevance:
                continue
            score = relevance + 0.25 * coverage + 0.05 * global_scores_normalized[playlist.pk]
        else:
            score = global_scores_normalized[playlist.pk]
        ranked.append((playlist, score))

    ranked.sort(key=lambda item: (-item[1], -item[0].updated_at.timestamp(), item[0].name.casefold()))
    selected = []
    owner_counts = defaultdict(int)
    for playlist, _ in ranked:
        if owner_counts[playlist.owner_id] >= 2:
            continue
        selected.append(playlist)
        owner_counts[playlist.owner_id] += 1
        if len(selected) >= max(1, min(int(limit), 24)):
            break
    return {"playlists": selected, "personalized": personalized}


def _interleave_artists(candidates):
    by_artist = defaultdict(list)
    for song, score in candidates:
        by_artist[song.creator_id].append((song, score))
    for rows in by_artist.values():
        rows.sort(key=lambda item: (-item[1], item[0].title.casefold()))

    ordered = []
    artist_counts = defaultdict(int)
    while by_artist and len(ordered) < MAX_TRACKS:
        eligible = [
            (rows[0][1], artist_id)
            for artist_id, rows in by_artist.items()
            if artist_counts[artist_id] < 2
        ]
        if not eligible:
            artist_counts.clear()
            continue
        _, artist_id = max(eligible)
        song, _ = by_artist[artist_id].pop(0)
        ordered.append(song)
        artist_counts[artist_id] += 1
        if not by_artist[artist_id]:
            del by_artist[artist_id]
    return ordered


def _mix_track_order(candidates, has_personal_history, song_affinity):
    familiar = _interleave_artists(sorted(
        ((song, score) for song, score in candidates if song_affinity[song.pk] > 0),
        key=lambda item: (-item[1], item[0].title.casefold()),
    ))
    discoveries = _interleave_artists(sorted(
        ((song, score) for song, score in candidates if song_affinity[song.pk] == 0),
        key=lambda item: (-item[1], item[0].title.casefold()),
    ))
    if not has_personal_history or not familiar or not discoveries:
        return _interleave_artists(sorted(candidates, key=lambda item: (-item[1], item[0].title.casefold())))

    ordered = []
    familiar_index = 0
    discovery_index = 0
    while len(ordered) < MAX_TRACKS and (familiar_index < len(familiar) or discovery_index < len(discoveries)):
        for _ in range(2):
            if familiar_index < len(familiar) and len(ordered) < MAX_TRACKS:
                ordered.append(familiar[familiar_index])
                familiar_index += 1
        if discovery_index < len(discoveries) and len(ordered) < MAX_TRACKS:
            ordered.append(discoveries[discovery_index])
            discovery_index += 1
        if familiar_index >= len(familiar) and discovery_index < len(discoveries):
            ordered.extend(discoveries[discovery_index:MAX_TRACKS - len(ordered)])
            break
        if discovery_index >= len(discoveries) and familiar_index < len(familiar):
            ordered.extend(familiar[familiar_index:MAX_TRACKS - len(ordered)])
            break
    return ordered


def generate_listener_mixes(user):
    now = timezone.now()
    available = list(
        StudioSong.objects.filter(
            creator__status="active",
            review_status=StudioSong.Review.APPROVED,
            visibility__in=(StudioSong.Visibility.PUBLIC, StudioSong.Visibility.SCHEDULED),
            takedown=False,
        )
        .filter(Q(publish_at__isnull=True) | Q(publish_at__lte=now))
        .exclude(audio_file="")
        .select_related("creator")
        .annotate(global_streams=Count("counted_streams"))
    )
    if not available:
        ListenerMix.objects.filter(user=user).delete()
        return []

    affinities = {
        row.song_id: row
        for row in ListenerTrackAffinity.objects.filter(user=user, song_id__in=[song.pk for song in available])
    }
    genres = defaultdict(list)
    genre_scores = defaultdict(float)
    global_genre_scores = defaultdict(int)
    song_affinity = {}
    for song in available:
        genre = song.genre.strip() or "Other"
        genre_key = _genre_key(genre)
        affinity = affinities.get(song.pk)
        preference = _play_affinity(affinity, now) if affinity else 0
        song_affinity[song.pk] = preference
        genres[genre_key].append((song, preference))
        genre_scores[genre_key] += preference
        global_genre_scores[genre_key] += song.global_streams

    genre_names = {
        _genre_key(song.genre.strip() or "Other"): song.genre.strip() or "Other"
        for song in available
    }
    has_personal_history = any(song_affinity.values())
    ranked_genres = sorted(
        genre_names,
        key=lambda key: (
            genre_scores[key] if has_personal_history else global_genre_scores[key],
            global_genre_scores[key],
            key,
        ),
        reverse=True,
    )[:MAX_MIXES]

    snapshots = []
    active_keys = []
    for index, key in enumerate(ranked_genres):
        genre = genre_names[key]
        candidates = []
        for song, preference in genres[key]:
            freshness_days = max(0, (now - song.live_at).total_seconds() / 86400) if song.live_at else 365
            freshness = math.exp(-freshness_days / 90)
            score = preference + math.log1p(song.global_streams) * 0.3 + freshness * 0.35
            candidates.append((song, score))
        ordered = _mix_track_order(candidates, has_personal_history, song_affinity)
        if not ordered:
            continue
        mix_key = f"genre-{key}"
        active_keys.append(mix_key)
        description = (
            f"Built from the {genre} artists and songs you return to, with room for new discoveries."
            if has_personal_history
            else f"Popular {genre} picks from active Scooobi creators."
        )
        mix, _ = ListenerMix.objects.update_or_create(
            user=user,
            mix_key=mix_key,
            defaults={
                "name": f"{genre} Mix"[:100],
                "genre": genre[:64],
                "description": description[:240],
                "color": MIX_COLORS[index % len(MIX_COLORS)],
                "track_ids": [f"b_{song.pk}" for song in ordered],
                "algorithm_version": ALGORITHM_VERSION,
                "generated_at": now,
            },
        )
        snapshots.append({
            "id": mix.mix_key,
            "key": mix.mix_key,
            "name": mix.name,
            "genre": mix.genre,
            "description": mix.description,
            "color": mix.color,
            "trackIds": mix.track_ids,
            "artists": list(dict.fromkeys(song.creator.artist_name for song in ordered))[:4],
            "generatedAt": mix.generated_at.isoformat(),
        })

    ListenerMix.objects.filter(user=user).exclude(mix_key__in=active_keys).delete()
    return snapshots


def get_listener_mixes(user):
    rows = list(ListenerMix.objects.filter(user=user).order_by("name"))
    stale_before = timezone.now() - timedelta(hours=6)
    if not rows or any(row.algorithm_version != ALGORITHM_VERSION or row.generated_at < stale_before for row in rows):
        return generate_listener_mixes(user)
    song_creators = {
        f"b_{song.pk}": song.creator.artist_name
        for song in StudioSong.objects.filter(
            pk__in=[track_id[2:] for row in rows for track_id in row.track_ids if isinstance(track_id, str) and track_id.startswith("b_")]
        ).select_related("creator")
    }
    return [{
        "id": row.mix_key,
        "key": row.mix_key,
        "name": row.name,
        "genre": row.genre,
        "description": row.description,
        "color": row.color,
        "trackIds": row.track_ids,
        "artists": list(dict.fromkeys(song_creators.get(track_id, "") for track_id in row.track_ids if song_creators.get(track_id)))[:4],
        "generatedAt": row.generated_at.isoformat(),
    } for row in rows]


def get_listener_recommendations(user, song_limit=12, artist_limit=8):
    now = timezone.now()
    available = list(
        StudioSong.objects.filter(
            creator__status="active",
            review_status=StudioSong.Review.APPROVED,
            visibility__in=(StudioSong.Visibility.PUBLIC, StudioSong.Visibility.SCHEDULED),
            takedown=False,
        )
        .filter(Q(publish_at__isnull=True) | Q(publish_at__lte=now))
        .exclude(audio_file="")
        .select_related("creator")
        .annotate(global_streams=Count("counted_streams"))
    )
    if not available:
        return {"songs": [], "artists": []}

    available_ids = {song.pk for song in available}
    affinities = {
        row.song_id: row
        for row in ListenerTrackAffinity.objects.filter(user=user, song_id__in=[song.pk for song in available])
    }
    genre_scores, searched_artist_scores, searched_song_scores = _search_preferences(user, available, now)
    followed_ids = set(CreatorFollow.objects.filter(user=user).values_list("creator_id", flat=True))
    followed_genres = defaultdict(set)
    for song in available:
        if song.creator_id in followed_ids:
            followed_genres[song.creator_id].add(_genre_key(song.genre.strip() or "Other"))
    for creator_genres in followed_genres.values():
        for genre in creator_genres:
            genre_scores[genre] += 0.8

    saved_song_ids = set(ListenerAlbumSave.objects.filter(
        user=user,
        album__visibility="public",
        album__creator__status="active",
        album__songs__id__in=available_ids,
    ).values_list("album__songs__id", flat=True))
    for song in available:
        if song.pk in saved_song_ids:
            genre_scores[_genre_key(song.genre.strip() or "Other")] += 1.5

    video_scores = defaultdict(float)
    for activity in ListenerLibraryActivity.objects.filter(
        user=user,
        kind=ListenerLibraryActivity.Kind.VIDEO_PLAY,
        song_id__in=available_ids,
        created_at__gte=now - timedelta(days=90),
    ).select_related("song"):
        age_days = max(0, (now - activity.created_at).total_seconds() / 86400)
        engagement = math.log1p(activity.play_count) * math.exp(-age_days / 45)
        video_scores[activity.song_id] += engagement
        genre_scores[_genre_key(activity.song.genre.strip() or "Other")] += engagement

    for song in available:
        affinity = affinities.get(song.pk)
        if affinity:
            genre_scores[_genre_key(song.genre.strip() or "Other")] += _play_affinity(affinity, now)
    max_genre_score = max(genre_scores.values(), default=0)
    has_personal_history = any(genre_scores.values())
    genre_names = {
        _genre_key(song.genre.strip() or "Other"): song.genre.strip() or "Other"
        for song in available
    }
    top_genre = max(genre_scores, key=genre_scores.get) if genre_scores else None

    candidates = []
    artist_scores = defaultdict(float)
    artist_streams = defaultdict(int)
    candidate_reasons = {}
    for song in available:
        genre = _genre_key(song.genre.strip() or "Other")
        affinity = affinities.get(song.pk)
        preference = _play_affinity(affinity, now) if affinity else 0
        if has_personal_history and preference:
            continue
        genre_match = genre_scores[genre] / max_genre_score if max_genre_score else 0
        search_match = searched_artist_scores[song.creator_id] + searched_song_scores[song.pk]
        follow_match = 1.5 if song.creator_id in followed_ids else 0
        saved_match = 1.5 if song.pk in saved_song_ids else 0
        video_match = min(2.0, video_scores[song.pk])
        freshness_days = max(0, (now - song.live_at).total_seconds() / 86400) if song.live_at else 365
        score = (
            genre_match
            + search_match
            + follow_match
            + saved_match
            + video_match
            + math.log1p(song.global_streams) * 0.2
            + math.exp(-freshness_days / 90) * 0.25
        )
        candidates.append((song, score))
        artist_scores[song.creator_id] += genre_match + search_match + follow_match + saved_match + video_match
        artist_streams[song.creator_id] += song.global_streams
        if search_match:
            reason = "Inspired by your recent searches"
        elif follow_match:
            reason = "From an artist you follow"
        elif saved_match:
            reason = "Related to an album you saved"
        elif video_match:
            reason = "Similar to videos you watched"
        elif top_genre == genre:
            reason = f"Because you listen to {genre_names[genre]}"
        elif genre_match:
            reason = f"Matches your {genre_names[genre]} taste"
        else:
            reason = "Popular with Scooobi listeners"
        candidate_reasons[song.pk] = reason

    ordered_songs = _interleave_artists(sorted(candidates, key=lambda item: (-item[1], item[0].title.casefold())))
    recommended_songs = [{
        "id": f"b_{song.pk}",
        "title": song.title,
        "artist": song.creator.artist_name,
        "artistRouteId": "b-" + _genre_key(song.creator.artist_name),
        "imageId": song.cover.url if song.cover else (
            song.creator.avatar.url if song.creator.avatar else None
        ),
        "createdAt": song.live_at.isoformat() if song.live_at else song.created_at.isoformat(),
        "reason": candidate_reasons[song.pk],
    } for song in ordered_songs[:song_limit]]

    creators = {}
    for song, _ in candidates:
        creators[song.creator_id] = song.creator
    artists = sorted(
        (creator for creator_id, creator in creators.items() if creator_id not in followed_ids),
        key=lambda creator: (
            artist_scores[creator.pk],
            artist_streams[creator.pk],
            creator.artist_name.casefold(),
        ),
        reverse=True,
    )
    recommended_artists = [{
        "id": creator.pk,
        "routeId": "b-" + _genre_key(creator.artist_name),
        "name": creator.artist_name,
        "imageId": creator.avatar.url if creator.avatar else None,
        "reason": (
            "Related to your recent searches"
            if searched_artist_scores[creator.pk]
            else "Matches your listening taste"
            if has_personal_history
            else "Popular with Scooobi listeners"
        ),
    } for creator in artists[:artist_limit]]

    return {"songs": recommended_songs, "artists": recommended_artists}
