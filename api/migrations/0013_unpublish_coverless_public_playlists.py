from django.db import migrations


def unpublish_coverless_playlists(apps, schema_editor):
    ListenerPlaylist = apps.get_model("api", "ListenerPlaylist")
    ListenerPlaylist.objects.filter(
        visibility="public",
        kind__in=("Playlist", "Mixed Playlist", "Blend"),
    ).exclude(cover__gt="").update(
        visibility="private",
        review_note="Add a cover photo before publishing this playlist.",
    )


class Migration(migrations.Migration):

    dependencies = [
        ("api", "0012_countedstream_personalization_allowed"),
    ]

    operations = [
        migrations.RunPython(unpublish_coverless_playlists, migrations.RunPython.noop),
    ]
