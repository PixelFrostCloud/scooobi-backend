import uuid

import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("api", "0004_subscriptionplan_subscriptionpayment"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="ListenerPlaylist",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("client_id", models.CharField(blank=True, max_length=80)),
                ("name", models.CharField(max_length=100)),
                ("description", models.CharField(blank=True, max_length=500)),
                ("kind", models.CharField(choices=[("Playlist", "Playlist"), ("Mixed Playlist", "Mixed Playlist"), ("Blend", "Blend"), ("Folder", "Folder")], default="Playlist", max_length=24)),
                ("visibility", models.CharField(choices=[("private", "Private"), ("pending", "Pending review"), ("public", "Public"), ("rejected", "Rejected")], default="private", max_length=12)),
                ("review_note", models.CharField(blank=True, max_length=500)),
                ("color", models.CharField(default="#7c3aed", max_length=16)),
                ("crossfade_seconds", models.PositiveSmallIntegerField(default=0)),
                ("is_deleted", models.BooleanField(default=False)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("folder", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="contained_playlists", to="api.listenerplaylist")),
                ("owner", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="listener_playlists", to=settings.AUTH_USER_MODEL)),
            ],
            options={"ordering": ("-updated_at",)},
        ),
        migrations.CreateModel(
            name="ListenerPlaylistEntry",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("track_id", models.CharField(max_length=120)),
                ("position", models.PositiveIntegerField(default=0)),
                ("added_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("playlist", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="entries", to="api.listenerplaylist")),
            ],
            options={"ordering": ("position", "added_at")},
        ),
        migrations.CreateModel(
            name="PlaylistCollaborator",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("role", models.CharField(choices=[("owner", "Owner"), ("editor", "Editor")], default="editor", max_length=12)),
                ("joined_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("playlist", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="collaborators", to="api.listenerplaylist")),
                ("user", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="playlist_collaborations", to=settings.AUTH_USER_MODEL)),
            ],
        ),
        migrations.CreateModel(
            name="PlaylistInvite",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("token", models.UUIDField(default=uuid.uuid4, editable=False, unique=True)),
                ("active", models.BooleanField(default=True)),
                ("max_uses", models.PositiveSmallIntegerField(default=9)),
                ("use_count", models.PositiveSmallIntegerField(default=0)),
                ("expires_at", models.DateTimeField(blank=True, null=True)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("created_by", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="playlist_invites", to=settings.AUTH_USER_MODEL)),
                ("playlist", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="invites", to="api.listenerplaylist")),
            ],
        ),
        migrations.AddConstraint(
            model_name="listenerplaylist",
            constraint=models.UniqueConstraint(condition=~models.Q(client_id=""), fields=("owner", "client_id"), name="unique_owner_playlist_client_id"),
        ),
        migrations.AddIndex(
            model_name="listenerplaylist",
            index=models.Index(fields=["visibility", "kind", "updated_at"], name="api_listene_visibil_8b46aa_idx"),
        ),
        migrations.AddConstraint(
            model_name="listenerplaylistentry",
            constraint=models.UniqueConstraint(fields=("playlist", "track_id"), name="unique_playlist_track_id"),
        ),
        migrations.AddConstraint(
            model_name="playlistcollaborator",
            constraint=models.UniqueConstraint(fields=("playlist", "user"), name="unique_playlist_collaborator"),
        ),
    ]
