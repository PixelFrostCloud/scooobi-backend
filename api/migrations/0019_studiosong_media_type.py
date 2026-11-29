from django.db import migrations, models


def populate_media_types(apps, schema_editor):
    StudioSong = apps.get_model("api", "StudioSong")
    for song in StudioSong.objects.all().iterator():
        has_audio = bool(song.audio_file)
        has_video = bool(song.video_file)
        if has_audio and has_video:
            song.media_type = "audio_video"
        elif has_video:
            song.media_type = "video"
        else:
            song.media_type = "audio"
        song.save(update_fields=["media_type"])


class Migration(migrations.Migration):
    dependencies = [
        ("api", "0018_listenerfollow"),
    ]

    operations = [
        migrations.AddField(
            model_name="studiosong",
            name="media_type",
            field=models.CharField(
                choices=[("audio", "Audio"), ("video", "Video"), ("audio_video", "Audio + video")],
                default="audio",
                max_length=16,
            ),
        ),
        migrations.RunPython(populate_media_types, migrations.RunPython.noop),
    ]
