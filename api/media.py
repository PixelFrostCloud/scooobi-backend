import mimetypes
import re
from pathlib import Path

from django.conf import settings
from django.http import Http404, StreamingHttpResponse
from django.views.decorators.http import require_http_methods

from .models import CreatorProfile, PodcastEpisode, PodcastShow


def _podcast_media_access(request, path):
    episode = PodcastEpisode.objects.filter(audio_file=path).select_related(
        "show", "show__creator").first()
    show = PodcastShow.objects.filter(cover=path).select_related("creator").first() if not episode else None
    creator = episode.show.creator if episode else show.creator if show else None
    if not creator:
        return False, False
    user = request.user
    is_owner = user.is_authenticated and user.pk == creator.user_id
    configured_email = getattr(settings, "SUPERADMIN_EMAIL", "").strip().lower()
    is_admin = bool(
        user.is_authenticated and user.is_superuser and configured_email
        and user.email.lower() == configured_email
        and request.session.get("scooobi_admin_active")
    )
    if is_owner or is_admin:
        return True, False
    if creator.status != CreatorProfile.Status.ACTIVE:
        return False, False
    if episode:
        is_public = (
            episode.review_status == PodcastEpisode.Review.APPROVED
            and episode.show.review_status == PodcastShow.Review.APPROVED
        )
    else:
        is_public = (
            show.review_status == PodcastShow.Review.APPROVED
            and show.episodes.filter(review_status=PodcastEpisode.Review.APPROVED).exists()
        )
    return is_public, is_public


@require_http_methods(["GET", "HEAD"])
def media_file(request, path):
    private_podcast_media = False
    if path.startswith("podcasts/"):
        allowed, is_public = _podcast_media_access(request, path)
        if not allowed:
            raise Http404
        private_podcast_media = not is_public
    root = Path(settings.MEDIA_ROOT).resolve()
    try:
        file_path = (root / path).resolve(strict=True)
        file_path.relative_to(root)
        if not file_path.is_file():
            raise Http404
        size = file_path.stat().st_size
    except (OSError, ValueError):
        raise Http404

    return _stream_file_response(request, file_path, "private, no-store" if private_podcast_media else (
        "public, max-age=3600" if path.startswith("podcasts/") else None
    ))


@require_http_methods(["GET", "HEAD"])
def podcast_media_file(request, path):
    allowed, is_public = _podcast_media_access(request, path)
    if not allowed:
        raise Http404
    episode = PodcastEpisode.objects.filter(audio_file=path).first()
    media = episode.audio_file if episode else PodcastShow.objects.filter(cover=path).first()
    if not media:
        raise Http404
    if not episode:
        media = media.cover
    root = Path(settings.PRIVATE_PODCAST_MEDIA_ROOT).resolve()
    try:
        file_path = Path(media.path).resolve(strict=True)
        file_path.relative_to(root)
        if not file_path.is_file():
            raise Http404
    except (OSError, ValueError):
        raise Http404
    return _stream_file_response(request, file_path, "public, max-age=3600" if is_public else "private, no-store")


def _stream_file_response(request, file_path, cache_control=None):
    size = file_path.stat().st_size
    start, end = 0, size - 1
    status = 200
    range_header = request.headers.get("Range")
    if range_header:
        match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
        if not match or not (match.group(1) or match.group(2)):
            return _range_not_satisfiable(size)
        if match.group(1):
            start = int(match.group(1))
            end = min(int(match.group(2)) if match.group(2) else end, end)
        else:
            suffix_length = int(match.group(2))
            if suffix_length <= 0:
                return _range_not_satisfiable(size)
            start = max(0, size - suffix_length)
        if start >= size or start > end:
            return _range_not_satisfiable(size)
        status = 206

    length = max(0, end - start + 1)

    def content():
        with file_path.open("rb") as media:
            media.seek(start)
            remaining = length
            while remaining:
                chunk = media.read(min(64 * 1024, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    response = StreamingHttpResponse(
        content() if request.method == "GET" else (),
        status=status,
        content_type=mimetypes.guess_type(file_path.name)[0] or "application/octet-stream",
    )
    response["Accept-Ranges"] = "bytes"
    response["Content-Length"] = str(length)
    if status == 206:
        response["Content-Range"] = f"bytes {start}-{end}/{size}"
    if cache_control:
        response["Cache-Control"] = cache_control
    return response


def _range_not_satisfiable(size):
    response = StreamingHttpResponse(status=416)
    response["Accept-Ranges"] = "bytes"
    response["Content-Range"] = f"bytes */{size}"
    return response
