from pathlib import Path

from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.utils.deconstruct import deconstructible


@deconstructible
class PrivateCreatorIdentityStorage(FileSystemStorage):
    def __init__(self):
        super().__init__(
            location=getattr(settings, "PRIVATE_CREATOR_IDENTITY_ROOT", Path(settings.BASE_DIR) / "private_creator_identity"),
            base_url="/private/creator-identity/",
        )


@deconstructible
class PrivatePodcastStorage(FileSystemStorage):
    def __init__(self):
        super().__init__(
            base_url="/api/podcast-media/",
        )

    @property
    def location(self):
        return str(getattr(settings, "PRIVATE_PODCAST_MEDIA_ROOT", Path(settings.BASE_DIR) / "private_podcast_media"))
