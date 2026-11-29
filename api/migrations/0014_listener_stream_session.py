import uuid

from django.db import migrations, models
import django.db.models.deletion
import django.utils.timezone


class Migration(migrations.Migration):

    dependencies = [
        ("api", "0013_unpublish_coverless_public_playlists"),
    ]

    operations = [
        migrations.CreateModel(
            name="ListenerStreamSession",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("listened_seconds", models.PositiveIntegerField(default=0)),
                ("private_session", models.BooleanField(default=False)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("song", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="listener_stream_sessions", to="api.studiosong")),
            ],
            options={
                "indexes": [models.Index(fields=["created_at"], name="api_streamsession_created_idx")],
            },
        ),
    ]
