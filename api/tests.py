import importlib
from io import BytesIO
import json
import struct
import urllib.error
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4
import wave

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.core.signing import Signer
from django.http import Http404
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import clear_url_caches, resolve
from django.utils import timezone

from .management.commands.provision_configured_superadmin import _provision_superadmin
from .media import media_file
from .models import AccountSubscription, AdminManagedRecord, CountedStream, CreatorFollow, CreatorPayment, CreatorPayoutRequest, CreatorProfile, CreatorRecordLabel, ListenerAlbumSave, ListenerFollow, ListenerLibraryActivity, ListenerMix, ListenerNotification, ListenerPlaylist, ListenerPlaylistEntry, ListenerPodcastEpisodeSave, ListenerPodcastFollow, ListenerSearchCache, ListenerTrackAffinity, PlatformActivity, PlatformSettings, PodcastEpisode, PodcastShow, SongMetric, StudioAlbum, StudioSong, StudioSplitAgreement, StudioSplitShare, SubscriptionPayment, SubscriptionPlan, UserProfile
from .payments import PaymentProviderError, _request, iotec_currency_matches


class ListenerSignupTests(TestCase):
    @override_settings(CSRF_TRUSTED_ORIGINS=["https://www.scooobi.com"])
    def test_listener_can_register_with_csrf_token_from_frontend_origin(self):
        client = Client(enforce_csrf_checks=True)
        origin = "https://www.scooobi.com"
        csrf_response = client.get(
            "/api/auth/csrf/",
            secure=True,
            HTTP_ORIGIN=origin,
        )

        self.assertEqual(csrf_response.status_code, 200)
        self.assertIn("csrftoken", csrf_response.cookies)
        csrf = csrf_response.json()["csrf"]
        self.assertTrue(csrf)

        response = client.post(
            "/api/auth/register/",
            data=json.dumps({
                "email": "csrf-listener@example.com",
                "password": "a-unique-listener-password",
                "display_name": "CSRF Listener",
                "date_of_birth": "2000-01-01",
                "country": "Uganda",
            }),
            content_type="application/json",
            secure=True,
            HTTP_ORIGIN=origin,
            HTTP_X_CSRFTOKEN=csrf,
        )

        self.assertEqual(response.status_code, 201)

    def test_listener_signup_saves_date_of_birth_and_country(self):
        response = self.client.post(
            "/api/auth/register/",
            data=json.dumps({
                "email": "profile-listener@example.com",
                "password": "a-unique-listener-password",
                "display_name": "Profile Listener",
                "date_of_birth": "2000-01-01",
                "country": "Uganda",
            }),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 201)
        profile = UserProfile.objects.get(user__email="profile-listener@example.com")
        self.assertEqual(profile.date_of_birth.isoformat(), "2000-01-01")
        self.assertEqual(profile.country, "Uganda")

    def test_listener_can_register_without_optional_profile_details(self):
        response = self.client.post(
            "/api/auth/register/",
            data=json.dumps({
                "email": "listener@example.com",
                "password": "a-unique-listener-password",
                "display_name": "New Listener",
            }),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 201)
        profile = UserProfile.objects.get(user__email="listener@example.com")
        self.assertIsNone(profile.date_of_birth)
        self.assertEqual(profile.bio, "")


@override_settings(SUPERADMIN_EMAIL="root@example.com")
class AdminRoleAccessTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.root = User.objects.create_superuser(
            username="root-admin",
            email="root@example.com",
            password="root-pass-123",
        )
        self.finance = User.objects.create_user(
            username="finance-admin",
            email="finance@example.com",
            password="finance-pass-123",
            is_staff=True,
        )
        self.finance.groups.add(Group.objects.create(name="scooobi-admin-finance"))
        self.listener = User.objects.create_user(
            username="listener",
            email="listener@example.com",
            password="listener-pass-123",
        )

    def test_configured_superuser_can_sign_in(self):
        response = self.client.post(
            "/api/auth/admin/login/",
            data=json.dumps({"identifier": "root@example.com", "password": "root-pass-123"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["user"]["admin_role"], "super")

    def test_assigned_role_is_returned_and_restricts_admin_endpoints(self):
        login = self.client.post(
            "/api/auth/admin/login/",
            data=json.dumps({"identifier": "finance@example.com", "password": "finance-pass-123"}),
            content_type="application/json",
        )
        self.assertEqual(login.status_code, 200)
        self.assertEqual(login.json()["user"]["admin_role"], "finance")
        self.assertEqual(self.client.get("/api/admin/users/").status_code, 403)
        dashboard_data = self.client.get("/api/admin/creator-data/")
        self.assertEqual(dashboard_data.status_code, 200)
        self.assertEqual(dashboard_data.json()["creators"], [])
        self.assertEqual(dashboard_data.json()["payments"], [])
        self.assertEqual(
            self.client.post(
                f"/api/admin/team/{self.listener.pk}/",
                data=json.dumps({"role": "support"}),
                content_type="application/json",
            ).status_code,
            403,
        )

    def test_unassigned_staff_and_regular_accounts_cannot_use_admin_api(self):
        unassigned_staff = get_user_model().objects.create_user(
            username="unassigned",
            email="unassigned@example.com",
            password="staff-pass-123",
            is_staff=True,
        )
        self.client.force_login(unassigned_staff)
        session = self.client.session
        session["scooobi_admin_active"] = True
        session.save()
        self.assertEqual(self.client.get("/api/admin/songs/").status_code, 403)

        self.client.logout()
        self.client.force_login(self.listener)
        session = self.client.session
        session["scooobi_admin_active"] = True
        session.save()
        self.assertEqual(self.client.get("/api/admin/songs/").status_code, 403)

    def test_only_configured_superadmin_can_grant_and_revoke_roles(self):
        self.client.force_login(self.root)
        session = self.client.session
        session["scooobi_admin_active"] = True
        session.save()
        self.assertEqual(
            self.client.post(
                f"/api/admin/team/{self.root.pk}/",
                data=json.dumps({"role": "content"}),
                content_type="application/json",
            ).status_code,
            400,
        )
        grant = self.client.post(
            f"/api/admin/team/{self.listener.pk}/",
            data=json.dumps({"role": "content"}),
            content_type="application/json",
        )
        self.assertEqual(grant.status_code, 200)
        self.assertTrue(self.listener.__class__.objects.get(pk=self.listener.pk).groups.filter(
            name="scooobi-admin-content"
        ).exists())
        disable = self.client.post(
            f"/api/admin/team/{self.listener.pk}/",
            data=json.dumps({"role": "content", "is_active": False}),
            content_type="application/json",
        )
        self.assertEqual(disable.status_code, 200)
        self.assertFalse(disable.json()["member"]["is_active"])
        enable = self.client.post(
            f"/api/admin/team/{self.listener.pk}/",
            data=json.dumps({"role": "content", "is_active": True}),
            content_type="application/json",
        )
        self.assertEqual(enable.status_code, 200)
        self.assertEqual(enable.json()["member"]["role"], "content")
        revoke = self.client.post(
            f"/api/admin/team/{self.listener.pk}/",
            data=json.dumps({"role": None}),
            content_type="application/json",
        )
        self.assertEqual(revoke.status_code, 200)
        self.assertFalse(self.listener.__class__.objects.get(pk=self.listener.pk).is_staff)
        self.assertFalse(self.listener.__class__.objects.get(pk=self.listener.pk).groups.filter(
            name__startswith="scooobi-admin-"
        ).exists())


@override_settings(SUPERADMIN_EMAIL="owner@example.com")
class ConfiguredSuperadminProvisioningTests(TestCase):
    def test_creates_configured_superadmin_and_sets_password(self):
        user, created = _provision_superadmin("owner@example.com", "Strong-Admin-Pass-932!")

        self.assertTrue(created)
        self.assertEqual(user.email, "owner@example.com")
        self.assertTrue(user.is_active)
        self.assertTrue(user.is_staff)
        self.assertTrue(user.is_superuser)
        self.assertTrue(user.check_password("Strong-Admin-Pass-932!"))

    def test_promotes_existing_account_and_resets_password(self):
        User = get_user_model()
        user = User.objects.create_user(
            username="owner",
            email="owner@example.com",
            password="old-password-123",
            is_active=False,
        )

        updated_user, created = _provision_superadmin("owner@example.com", "Strong-Admin-Pass-932!")

        self.assertFalse(created)
        self.assertEqual(updated_user.pk, user.pk)
        self.assertTrue(updated_user.is_active)
        self.assertTrue(updated_user.is_staff)
        self.assertTrue(updated_user.is_superuser)
        self.assertTrue(updated_user.check_password("Strong-Admin-Pass-932!"))

    def test_command_refuses_local_sqlite_database(self):
        with self.assertRaisesMessage(CommandError, "non-PostgreSQL"):
            call_command(
                "provision_configured_superadmin",
                confirm_email="owner@example.com",
            )


@override_settings(SUPERADMIN_EMAIL="admin@example.com")
class PodcastReviewWorkflowTests(TestCase):
    def setUp(self):
        media_dir = TemporaryDirectory()
        self.addCleanup(media_dir.cleanup)
        media_settings = override_settings(
            MEDIA_ROOT=media_dir.name,
            PRIVATE_PODCAST_MEDIA_ROOT=Path(media_dir.name) / "private",
        )
        media_settings.enable()
        self.addCleanup(media_settings.disable)
        user_model = get_user_model()
        self.creator_user = user_model.objects.create_user(
            username="podcast-creator",
            email="podcast-creator@example.com",
            password="test-pass-123",
        )
        payment = CreatorPayment.objects.create(
            user=self.creator_user,
            method=CreatorPayment.Method.MTN,
            amount_ugx=50000,
            reference=f"PODCAST-{uuid4().hex[:12]}",
        )
        self.creator = CreatorProfile.objects.create(
            user=self.creator_user,
            payment=payment,
            artist_name="Podcast Creator",
        )
        self.admin = user_model.objects.create_superuser(
            username="podcast-admin",
            email="admin@example.com",
            password="admin-pass-123",
        )

    def admin_login(self):
        self.client.force_login(self.admin)
        session = self.client.session
        session["scooobi_admin_active"] = True
        session.save()

    def test_show_and_each_episode_require_admin_approval_before_listening(self):
        self.client.force_login(self.creator_user)
        show_response = self.client.post(
            "/api/studio/podcasts/shows/",
            data={
                "title": "The Listening Room",
                "description": "Conversations about how music brings people together.",
                "category": "Music",
                "language": "English",
                "explicit": "false",
                "cover": SimpleUploadedFile("cover.png", b"\x89PNG\r\n\x1a\n", content_type="image/png"),
            },
        )
        self.assertEqual(show_response.status_code, 201)
        show_id = show_response.json()["show"]["id"]
        cover_url = show_response.json()["show"]["coverId"]
        stored_show = PodcastShow.objects.get(pk=show_id)
        self.assertTrue(stored_show.cover.storage.exists(stored_show.cover.name))
        cover_response = self.client.get(cover_url)
        self.assertEqual(cover_response.status_code, 200)
        self.client.logout()
        self.assertEqual(self.client.get(cover_url).status_code, 404)
        self.client.force_login(self.creator_user)
        submitted_show = self.client.post(f"/api/studio/podcasts/shows/{show_id}/submit/")
        self.assertEqual(submitted_show.status_code, 200)
        self.assertEqual(submitted_show.json()["show"]["reviewStatus"], PodcastShow.Review.PENDING)
        self.assertEqual(self.client.get("/api/listener/podcasts/").json()["shows"], [])

        self.admin_login()
        with patch("api.views._is_configured_superadmin", return_value=True):
            queue = self.client.get("/api/admin/podcasts/")
            self.assertEqual(queue.status_code, 200)
            self.assertEqual(len(queue.json()["shows"]), 1)
            approval = self.client.post(
                f"/api/admin/podcasts/shows/{show_id}/review/",
                data=json.dumps({"decision": "approve"}),
                content_type="application/json",
            )
        self.assertEqual(approval.status_code, 200)
        self.client.logout()
        self.assertEqual(self.client.get(cover_url).status_code, 404)

        self.client.force_login(self.creator_user)
        episode_response = self.client.post(
            f"/api/studio/podcasts/shows/{show_id}/episodes/",
            data={
                "title": "Why we listen",
                "description": "A conversation about what makes an album stay with us.",
                "duration": "180",
                "releaseDate": "2026-01-02",
                "audio": SimpleUploadedFile("episode.mp3", b"audio-content", content_type="audio/mpeg"),
            },
        )
        self.assertEqual(episode_response.status_code, 201)
        episode_id = episode_response.json()["episode"]["id"]
        audio_url = episode_response.json()["episode"]["audioId"]
        submitted_episode = self.client.post(
            f"/api/studio/podcasts/shows/{show_id}/episodes/{episode_id}/submit/"
        )
        self.assertEqual(submitted_episode.status_code, 200)
        self.assertEqual(submitted_episode.json()["episode"]["reviewStatus"], PodcastEpisode.Review.PENDING)
        self.assertEqual(self.client.get(audio_url).status_code, 200)
        self.client.logout()
        self.assertEqual(self.client.get(audio_url).status_code, 404)
        self.assertEqual(self.client.get(f"/api/listener/podcasts/{show_id}/").status_code, 404)

        self.admin_login()
        with patch("api.views._is_configured_superadmin", return_value=True):
            approval = self.client.post(
                f"/api/admin/podcasts/episodes/{episode_id}/review/",
                data=json.dumps({"decision": "approve"}),
                content_type="application/json",
            )
        self.assertEqual(approval.status_code, 200)
        self.client.logout()
        published = self.client.get(f"/api/listener/podcasts/{show_id}/")
        self.assertEqual(published.status_code, 200)
        self.assertEqual([episode["id"] for episode in published.json()["show"]["episodes"]], [episode_id])
        self.assertEqual(self.client.get(cover_url).status_code, 200)
        self.assertEqual(self.client.get(audio_url).status_code, 200)
        ranged_audio = self.client.get(audio_url, HTTP_RANGE="bytes=1-3")
        self.assertEqual(ranged_audio.status_code, 206)
        self.assertEqual(b"".join(ranged_audio.streaming_content), b"udi")

    def test_rejection_requires_a_reason_and_public_api_hides_unapproved_shows(self):
        show = PodcastShow.objects.create(
            creator=self.creator,
            title="Private draft",
            description="A draft show that has not been through moderation.",
            category="Music",
            review_status=PodcastShow.Review.PENDING,
        )
        self.admin_login()
        with patch("api.views._is_configured_superadmin", return_value=True):
            missing_note = self.client.post(
                f"/api/admin/podcasts/shows/{show.pk}/review/",
                data=json.dumps({"decision": "reject"}),
                content_type="application/json",
            )
        self.assertEqual(missing_note.status_code, 400)
        self.assertEqual(self.client.get("/api/listener/podcasts/").json()["shows"], [])
        self.assertEqual(self.client.get(f"/api/listener/podcasts/{show.pk}/").status_code, 404)


class PodcastListenerLibraryTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        owner = user_model.objects.create_user(username="podcast-owner", email="owner@example.com")
        self.listener = user_model.objects.create_user(username="podcast-listener", email="listener@example.com")
        payment = CreatorPayment.objects.create(
            user=owner,
            method=CreatorPayment.Method.MTN,
            amount_ugx=50000,
            reference=f"PODCAST-LIB-{uuid4().hex[:10]}",
        )
        creator = CreatorProfile.objects.create(user=owner, payment=payment, artist_name="Podcast Artist")
        self.show = PodcastShow.objects.create(
            creator=creator,
            title="Published Show",
            description="A published show with an approved episode.",
            category="Music",
            review_status=PodcastShow.Review.APPROVED,
        )
        self.episode = PodcastEpisode.objects.create(
            show=self.show,
            title="Published Episode",
            description="An approved episode available to listeners.",
            audio_file="episodes/published.mp3",
            duration=180,
            review_status=PodcastEpisode.Review.APPROVED,
        )

    def test_following_and_saving_are_persisted_per_listener(self):
        follow_url = f"/api/listener/podcasts/{self.show.pk}/follow/"
        save_url = f"/api/listener/podcast-episodes/{self.episode.pk}/save/"
        detail_url = f"/api/listener/podcasts/{self.show.pk}/"
        self.assertEqual(
            self.client.post(follow_url, data=json.dumps({"following": True}), content_type="application/json").status_code,
            401,
        )
        self.assertEqual(
            self.client.post(save_url, data=json.dumps({"saved": True}), content_type="application/json").status_code,
            401,
        )

        self.client.force_login(self.listener)
        initial = self.client.get(detail_url).json()["show"]
        self.assertFalse(initial["following"])
        self.assertFalse(initial["episodes"][0]["saved"])

        self.assertEqual(
            self.client.post(follow_url, data=json.dumps({"following": True}), content_type="application/json").status_code,
            200,
        )
        self.assertEqual(
            self.client.post(save_url, data=json.dumps({"saved": True}), content_type="application/json").status_code,
            200,
        )
        self.assertTrue(ListenerPodcastFollow.objects.filter(user=self.listener, show=self.show).exists())
        self.assertTrue(ListenerPodcastEpisodeSave.objects.filter(user=self.listener, episode=self.episode).exists())

        updated = self.client.get(detail_url).json()["show"]
        self.assertTrue(updated["following"])
        self.assertTrue(updated["episodes"][0]["saved"])
        library = self.client.get("/api/listener/library/").json()
        self.assertEqual(library["followedPodcastIds"], [str(self.show.pk)])
        self.assertEqual(library["savedPodcastEpisodeIds"], [str(self.episode.pk)])

        self.client.post(follow_url, data=json.dumps({"following": False}), content_type="application/json")
        self.client.post(save_url, data=json.dumps({"saved": False}), content_type="application/json")
        self.assertFalse(ListenerPodcastFollow.objects.filter(user=self.listener, show=self.show).exists())
        self.assertFalse(ListenerPodcastEpisodeSave.objects.filter(user=self.listener, episode=self.episode).exists())

    def test_unapproved_podcast_content_cannot_be_followed_or_saved(self):
        self.client.force_login(self.listener)
        self.show.review_status = PodcastShow.Review.PENDING
        self.show.save(update_fields=["review_status"])
        follow = self.client.post(
            f"/api/listener/podcasts/{self.show.pk}/follow/",
            data=json.dumps({"following": True}),
            content_type="application/json",
        )
        save = self.client.post(
            f"/api/listener/podcast-episodes/{self.episode.pk}/save/",
            data=json.dumps({"saved": True}),
            content_type="application/json",
        )
        self.assertEqual(follow.status_code, 404)
        self.assertEqual(save.status_code, 404)


class AccountSettingsTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_user(
            username="settings-listener",
            email="settings-listener@example.com",
            password="test-pass-123",
        )
        self.client.force_login(self.user)

    def test_account_snapshot_includes_real_settings_defaults_and_updates_preferences(self):
        initial = self.client.get("/api/account/")
        self.assertEqual(initial.status_code, 200)
        self.assertEqual(initial.json()["profile"]["email"], self.user.email)
        self.assertEqual(initial.json()["preferences"]["release_notifications"], True)
        self.assertEqual(initial.json()["preferences"]["autoplay"], True)
        self.assertEqual(initial.json()["preferences"]["fade_duration"], 0)

        updated = self.client.post(
            "/api/account/preferences/",
            data=json.dumps({
                "private_session": True,
                "release_notifications": False,
                "autoplay": False,
                "allow_explicit": False,
                "fade_duration": 6,
            }),
            content_type="application/json",
        )

        self.assertEqual(updated.status_code, 200)
        preferences = updated.json()["preferences"]
        self.assertTrue(preferences["private_session"])
        self.assertFalse(preferences["release_notifications"])
        self.assertFalse(preferences["autoplay"])
        self.assertFalse(preferences["allow_explicit"])
        self.assertEqual(preferences["fade_duration"], 6)

    def test_fade_duration_rejects_invalid_values_without_changing_saved_preference(self):
        self.client.get("/api/account/")
        for value in (-1, 13, True, "4"):
            response = self.client.post(
                "/api/account/preferences/",
                data=json.dumps({"fade_duration": value}),
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 400)
        self.assertEqual(UserProfile.objects.get(user=self.user).fade_duration, 0)

    def test_account_settings_require_authentication(self):
        self.client.logout()
        self.assertEqual(self.client.get("/api/account/").status_code, 401)
        self.assertEqual(
            self.client.post(
                "/api/account/preferences/",
                data=json.dumps({"autoplay": False}),
                content_type="application/json",
            ).status_code,
            401,
        )


class ListenerFriendActivityTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.viewer = user_model.objects.create_user(
            username="activity-viewer",
            email="activity-viewer@example.com",
            password="test-pass-123",
            first_name="Activity Viewer",
        )
        UserProfile.objects.create(user=self.viewer)
        self.friend = self.create_listener("activity-friend", "Activity Friend", share=True)
        owner = user_model.objects.create_user(username="activity-artist", password="test-pass-123")
        payment = CreatorPayment.objects.create(
            user=owner,
            method=CreatorPayment.Method.MTN,
            amount_ugx=50000,
            reference="ACTIVITY-ARTIST-TEST",
        )
        creator = CreatorProfile.objects.create(user=owner, payment=payment, artist_name="Activity Artist")
        self.song = StudioSong.objects.create(
            creator=creator,
            title="Shared Track",
            audio_file="music/audio/shared-track.mp3",
            visibility=StudioSong.Visibility.PUBLIC,
            review_status=StudioSong.Review.APPROVED,
            live_at=timezone.now(),
        )
        self.client.force_login(self.viewer)

    def create_listener(self, username, name, share=False, private=False):
        user = get_user_model().objects.create_user(
            username=username,
            email=f"{username}@example.com",
            password="test-pass-123",
            first_name=name,
        )
        UserProfile.objects.create(user=user, share_activity=share, private_session=private)
        return user

    def add_play(self, user, played_at=None):
        return ListenerTrackAffinity.objects.create(
            user=user,
            song=self.song,
            play_count=1,
            first_played_at=played_at or timezone.now(),
            last_played_at=played_at or timezone.now(),
        )

    def test_feed_only_returns_recent_public_plays_from_followed_sharing_listeners(self):
        ListenerFollow.objects.create(follower=self.viewer, followed=self.friend)
        self.add_play(self.friend)
        private_listener = self.create_listener("private-listener", "Private Listener", share=True, private=True)
        ListenerFollow.objects.create(follower=self.viewer, followed=private_listener)
        self.add_play(private_listener)
        not_followed = self.create_listener("not-followed-listener", "Not Followed", share=True)
        self.add_play(not_followed)
        old_play = self.create_listener("old-play-listener", "Old Play", share=True)
        ListenerFollow.objects.create(follower=self.viewer, followed=old_play)
        self.add_play(old_play, timezone.now() - timedelta(days=31))

        response = self.client.get("/api/listener/friend-activity/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["activity"]), 1)
        item = response.json()["activity"][0]
        self.assertEqual(item["listener"]["displayName"], "Activity Friend")
        self.assertEqual(item["track"]["title"], "Shared Track")
        self.assertNotIn(self.friend.email, json.dumps(response.json()))

    def test_search_and_follow_respect_sharing_preferences_and_profile_visibility(self):
        visible = self.create_listener("searchable-friend", "Finder Friend", share=True)
        private = self.create_listener("private-finder", "Finder Private", share=True, private=True)

        results = self.client.get("/api/listener/friend-activity/?q=Finder")

        self.assertEqual(results.status_code, 200)
        self.assertEqual([person["id"] for person in results.json()["people"]], [visible.pk])
        self.assertNotIn(visible.email, json.dumps(results.json()))
        self.assertEqual(self.client.get(f"/api/listener/users/{private.pk}/").status_code, 404)

        follow = self.client.post(
            f"/api/listener/users/{visible.pk}/follow/",
            data=json.dumps({"following": True}),
            content_type="application/json",
        )
        self.assertEqual(follow.status_code, 200)
        self.client.post(
            f"/api/listener/users/{visible.pk}/follow/",
            data=json.dumps({"following": True}),
            content_type="application/json",
        )
        self.assertEqual(ListenerFollow.objects.filter(follower=self.viewer, followed=visible).count(), 1)

        profile = self.client.get(f"/api/listener/users/{visible.pk}/")
        self.assertEqual(profile.status_code, 200)
        self.assertTrue(profile.json()["following"])
        self.assertEqual(profile.json()["activity"], [])

        unfollow = self.client.post(
            f"/api/listener/users/{visible.pk}/follow/",
            data=json.dumps({"following": False}),
            content_type="application/json",
        )
        self.assertEqual(unfollow.status_code, 200)
        self.assertFalse(ListenerFollow.objects.filter(follower=self.viewer, followed=visible).exists())
        self.assertEqual(self.client.post(
            f"/api/listener/users/{self.viewer.pk}/follow/",
            data=json.dumps({"following": True}),
            content_type="application/json",
        ).status_code, 400)

    def test_social_endpoints_require_authentication(self):
        self.client.logout()
        self.assertEqual(self.client.get("/api/listener/friend-activity/").status_code, 401)
        self.assertEqual(self.client.get(f"/api/listener/users/{self.friend.pk}/").status_code, 401)
        self.assertEqual(self.client.post(
            f"/api/listener/users/{self.friend.pk}/follow/",
            data=json.dumps({"following": True}),
            content_type="application/json",
        ).status_code, 401)


class ListenerPlaylistCoverTests(TestCase):
    def setUp(self):
        self.media_dir = TemporaryDirectory()
        self.addCleanup(self.media_dir.cleanup)
        media_settings = override_settings(MEDIA_ROOT=self.media_dir.name)
        media_settings.enable()
        self.addCleanup(media_settings.disable)
        user_model = get_user_model()
        self.owner = user_model.objects.create_user(username="playlist-owner", password="test-pass-123")
        self.other = user_model.objects.create_user(username="playlist-other", password="test-pass-123")
        self.playlist = ListenerPlaylist.objects.create(
            owner=self.owner,
            client_id="playlist-cover-test",
            name="Cover test",
            kind=ListenerPlaylist.Kind.PLAYLIST,
        )
        self.url = f"/api/library/playlists/{self.playlist.pk}/"

    def test_owner_can_upload_cover_and_submit_playlist_for_review(self):
        self.client.login(username="playlist-owner", password="test-pass-123")
        upload = self.client.post(
            f"{self.url}cover/",
            {"cover": SimpleUploadedFile("cover.jpg", b"test-image", content_type="image/jpeg")},
        )
        self.assertEqual(upload.status_code, 200)
        self.assertTrue(upload.json()["playlist"]["imageId"])
        self.assertTrue(upload.json()["playlist"]["canEdit"])
        self.assertTrue(upload.json()["playlist"]["canDelete"])

        update = self.client.post(
            f"{self.url}update/",
            data=json.dumps({"public": True}),
            content_type="application/json",
        )
        self.assertEqual(update.status_code, 200)
        self.assertEqual(update.json()["playlist"]["visibility"], ListenerPlaylist.Visibility.PENDING)
        self.assertFalse(update.json()["playlist"]["public"])

    def test_public_submission_without_cover_is_rejected(self):
        self.client.login(username="playlist-owner", password="test-pass-123")
        response = self.client.post(
            f"{self.url}update/",
            data=json.dumps({"public": True}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("cover photo", response.json()["error"])

    def test_only_playlist_owner_can_upload_cover(self):
        self.client.login(username="playlist-other", password="test-pass-123")
        response = self.client.post(
            f"{self.url}cover/",
            {"cover": SimpleUploadedFile("cover.jpg", b"test-image", content_type="image/jpeg")},
        )
        self.assertEqual(response.status_code, 404)

    def test_non_image_cover_is_rejected(self):
        self.client.login(username="playlist-owner", password="test-pass-123")
        response = self.client.post(
            f"{self.url}cover/",
            {"cover": SimpleUploadedFile("cover.txt", b"not-an-image", content_type="text/plain")},
        )
        self.assertEqual(response.status_code, 400)

    def test_playlist_entries_reject_non_catalog_tracks(self):
        self.client.login(username="playlist-owner", password="test-pass-123")
        response = self.client.post(
            f"{self.url}update/",
            data=json.dumps({"track_ids": ["demo-track"]}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("published Scooobi catalog songs", response.json()["error"])

    def test_public_playlist_payload_does_not_expose_email_as_owner_name(self):
        self.owner.username = "listener@example.com"
        self.owner.save(update_fields=["username"])
        self.playlist.visibility = ListenerPlaylist.Visibility.PUBLIC
        self.playlist.cover = "playlists/covers/test.jpg"
        self.playlist.save(update_fields=["visibility", "cover"])

        response = self.client.get("/api/library/public-playlists/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["playlists"][0]["ownerName"], "Scooobi listener")

    def test_public_playlist_detail_only_grants_owner_edit_and_delete_controls(self):
        self.playlist.visibility = ListenerPlaylist.Visibility.PUBLIC
        self.playlist.cover = "playlists/covers/test.jpg"
        self.playlist.save(update_fields=["visibility", "cover"])

        visitor_response = self.client.get(self.url)
        self.assertEqual(visitor_response.status_code, 200)
        self.assertFalse(visitor_response.json()["playlist"]["canEdit"])
        self.assertFalse(visitor_response.json()["playlist"]["canDelete"])

        self.client.login(username="playlist-owner", password="test-pass-123")
        owner_response = self.client.get(self.url)
        self.assertTrue(owner_response.json()["playlist"]["canEdit"])
        self.assertTrue(owner_response.json()["playlist"]["canDelete"])

    def test_coverless_public_playlist_is_only_visible_to_its_owner(self):
        self.playlist.visibility = ListenerPlaylist.Visibility.PUBLIC
        self.playlist.save(update_fields=["visibility"])

        self.assertEqual(self.client.get("/api/library/public-playlists/").json()["playlists"], [])
        self.assertEqual(self.client.get(self.url).status_code, 404)
        search = self.client.get("/api/listener/search/?q=Cover")
        self.assertEqual(search.status_code, 200)
        self.assertEqual(search.json()["playlists"], [])

        self.client.login(username="playlist-owner", password="test-pass-123")
        self.assertEqual(self.client.get(self.url).status_code, 200)


class ListenerPlaylistRecommendationTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.listener = user_model.objects.create_user(username="playlist-listener", password="test-pass-123")
        self.owner_a = user_model.objects.create_user(username="playlist-owner-a", password="test-pass-123")
        self.owner_b = user_model.objects.create_user(username="playlist-owner-b", password="test-pass-123")
        self.creator_a = self._creator(self.owner_a, "Artist A")
        self.creator_b = self._creator(self.owner_b, "Artist B")
        self.song_a = self._song(self.creator_a, "Song A", "Afrobeats")
        self.song_b = self._song(self.creator_b, "Song B", "Jazz")
        self.playlist_a = self._playlist(self.owner_a, "Afrobeats for you", self.song_a)
        self.playlist_b = self._playlist(self.owner_b, "Jazz for you", self.song_b)

    def _creator(self, user, name):
        payment = CreatorPayment.objects.create(
            user=user,
            method=CreatorPayment.Method.MTN,
            amount_ugx=50000,
            reference=f"CREATOR-{user.username}",
        )
        return CreatorProfile.objects.create(user=user, payment=payment, artist_name=name)

    def _song(self, creator, title, genre):
        return StudioSong.objects.create(
            creator=creator,
            title=title,
            genre=genre,
            audio_file=f"music/{title.lower().replace(' ', '-')}.mp3",
            visibility=StudioSong.Visibility.PUBLIC,
            review_status=StudioSong.Review.APPROVED,
            live_at=timezone.now(),
        )

    def _playlist(self, owner, name, song):
        playlist = ListenerPlaylist.objects.create(
            owner=owner,
            client_id=name.lower().replace(" ", "-"),
            name=name,
            visibility=ListenerPlaylist.Visibility.PUBLIC,
            cover=f"playlists/covers/{name.lower().replace(' ', '-')}.jpg",
        )
        ListenerPlaylistEntry.objects.create(playlist=playlist, track_id=f"b_{song.pk}")
        return playlist

    def test_play_history_personalizes_playlist_order_and_excludes_own_lists(self):
        ListenerTrackAffinity.objects.create(
            user=self.listener,
            song=self.song_a,
            play_count=8,
            last_played_at=timezone.now(),
        )
        own_playlist = self._playlist(self.listener, "My own playlist", self.song_a)

        self.client.login(username="playlist-listener", password="test-pass-123")
        response = self.client.get("/api/listener/recommended-playlists/")

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["personalized"])
        self.assertEqual(response.json()["playlists"][0]["id"], str(self.playlist_a.pk))
        self.assertNotIn(own_playlist.pk, [row["id"] for row in response.json()["playlists"]])

    def test_recent_artist_search_personalizes_playlist_order(self):
        ListenerLibraryActivity.objects.create(
            user=self.listener,
            kind=ListenerLibraryActivity.Kind.SEARCH_ARTIST,
            creator=self.creator_b,
        )

        self.client.login(username="playlist-listener", password="test-pass-123")
        response = self.client.get("/api/listener/recommended-playlists/")

        self.assertTrue(response.json()["personalized"])
        self.assertEqual(response.json()["playlists"][0]["id"], str(self.playlist_b.pk))

    def test_search_terms_personalize_playlist_genre(self):
        ListenerLibraryActivity.objects.create(
            user=self.listener,
            kind=ListenerLibraryActivity.Kind.SEARCH_QUERY,
            query="Jazz",
        )

        self.client.login(username="playlist-listener", password="test-pass-123")
        response = self.client.get("/api/listener/recommended-playlists/")

        self.assertTrue(response.json()["personalized"])
        self.assertEqual(response.json()["playlists"][0]["id"], str(self.playlist_b.pk))

    def test_privacy_approved_listening_time_personalizes_playlist_order(self):
        CountedStream.objects.create(
            song=self.song_b,
            listener_key=f"user:{self.listener.pk}",
            day=timezone.localdate(),
            listened_seconds=7200,
            personalization_allowed=True,
        )

        self.client.login(username="playlist-listener", password="test-pass-123")
        response = self.client.get("/api/listener/recommended-playlists/")

        self.assertTrue(response.json()["personalized"])
        self.assertEqual(response.json()["playlists"][0]["id"], str(self.playlist_b.pk))

    def test_private_session_does_not_use_past_listening_time(self):
        UserProfile.objects.create(user=self.listener, private_session=True)
        CountedStream.objects.create(
            song=self.song_b,
            listener_key=f"user:{self.listener.pk}",
            day=timezone.localdate(),
            listened_seconds=7200,
            personalization_allowed=True,
        )

        self.client.login(username="playlist-listener", password="test-pass-123")
        response = self.client.get("/api/listener/recommended-playlists/")

        self.assertFalse(response.json()["personalized"])

    def test_coverless_public_playlist_is_not_recommended(self):
        uncovered = self._playlist(self.owner_b, "No photo", self.song_b)
        uncovered.cover = ""
        uncovered.save(update_fields=["cover"])
        ListenerTrackAffinity.objects.create(
            user=self.listener,
            song=self.song_b,
            play_count=4,
            last_played_at=timezone.now(),
        )

        self.client.login(username="playlist-listener", password="test-pass-123")
        response = self.client.get("/api/listener/recommended-playlists/")

        self.assertNotIn(uncovered.pk, [row["id"] for row in response.json()["playlists"]])


class ListenerStreamPrivacyTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.listener = user_model.objects.create_user(username="stream-listener", password="test-pass-123")
        payment = CreatorPayment.objects.create(
            user=self.listener,
            method=CreatorPayment.Method.MTN,
            amount_ugx=50000,
            reference="CREATOR-stream-listener",
        )
        creator = CreatorProfile.objects.create(
            user=self.listener,
            payment=payment,
            artist_name="Stream Artist",
        )
        self.song = StudioSong.objects.create(
            creator=creator,
            title="Stream Song",
            audio_file="music/stream-song.mp3",
            visibility=StudioSong.Visibility.PUBLIC,
            review_status=StudioSong.Review.APPROVED,
            live_at=timezone.now(),
        )
        self.start_url = f"/api/listener/songs/{self.song.pk}/stream/start/"
        self.record_url = f"/api/listener/songs/{self.song.pk}/stream/"

    def test_private_session_stream_ticket_does_not_identify_the_account(self):
        UserProfile.objects.create(user=self.listener, private_session=True)
        self.client.login(username="stream-listener", password="test-pass-123")

        response = self.client.post(self.start_url, data=json.dumps({}), content_type="application/json")
        ticket = Signer(salt="scooobi-listener-stream-v1").unsign_object(response.json()["ticket"])

        self.assertEqual(response.status_code, 200)
        self.assertTrue(ticket["listener"].startswith("session:"))
        self.assertNotEqual(ticket["listener"], f"user:{self.listener.pk}")

    def test_private_session_stream_duration_is_not_account_linked_or_personalized(self):
        UserProfile.objects.create(user=self.listener, private_session=True)
        self.client.login(username="stream-listener", password="test-pass-123")
        started = timezone.now()
        with patch("api.views.timezone.now", return_value=started):
            ticket = self.client.post(
                self.start_url,
                data=json.dumps({}),
                content_type="application/json",
            ).json()["ticket"]

        with patch("api.views.timezone.now", return_value=started + timedelta(seconds=60)):
            response = self.client.post(
                self.record_url,
                data=json.dumps({"ticket": ticket, "listened_seconds": 60}),
                content_type="application/json",
            )

        self.assertEqual(response.status_code, 200)
        stream = CountedStream.objects.get(song=self.song)
        self.assertTrue(stream.listener_key.startswith("session:"))
        self.assertFalse(stream.personalization_allowed)

    def test_listening_seconds_accumulate_without_counting_a_second_stream(self):
        self.client.login(username="stream-listener", password="test-pass-123")
        started = timezone.now()
        with patch("api.views.timezone.now", return_value=started):
            ticket = self.client.post(
                self.start_url,
                data=json.dumps({}),
                content_type="application/json",
            ).json()["ticket"]

        for elapsed, listened_seconds in ((60, 30), (90, 60)):
            with patch("api.views.timezone.now", return_value=started + timedelta(seconds=elapsed)):
                response = self.client.post(
                    self.record_url,
                    data=json.dumps({"ticket": ticket, "listened_seconds": listened_seconds}),
                    content_type="application/json",
                )
            self.assertEqual(response.status_code, 200)

        stream = CountedStream.objects.get(song=self.song, listener_key=f"user:{self.listener.pk}")
        self.assertEqual(stream.listened_seconds, 60)
        self.assertTrue(stream.personalization_allowed)
        self.assertEqual(SongMetric.objects.get(song=self.song).streams, 1)
        self.assertEqual(SongMetric.objects.get(song=self.song).listener_seconds, 60)


class StudioAlbumSaveTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.owner = user_model.objects.create_user(username="album-owner", password="test-pass-123")
        payment = CreatorPayment.objects.create(
            user=self.owner,
            method=CreatorPayment.Method.MTN,
            amount_ugx=50000,
            reference="ALBUM-OWNER-TEST",
        )
        self.creator = CreatorProfile.objects.create(
            user=self.owner,
            payment=payment,
            artist_name="Album Owner",
        )
        self.client.force_login(self.owner)

    def test_saving_a_missing_album_id_creates_the_draft(self):
        album_id = uuid4()
        song = StudioSong.objects.create(creator=self.creator, title="Album track")

        response = self.client.post(
            f"/api/studio/albums/{album_id}/",
            data=json.dumps({
                "id": str(album_id),
                "title": "Recovered album",
                "visibility": "public",
                "songIds": [str(song.pk)],
            }),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        album = StudioAlbum.objects.get(pk=album_id)
        self.assertEqual(album.creator, self.creator)
        self.assertEqual(album.title, "Recovered album")
        self.assertEqual(list(album.songs.values_list("id", flat=True)), [song.pk])

    def test_create_endpoint_accepts_client_generated_album_id(self):
        album_id = uuid4()

        response = self.client.post(
            "/api/studio/albums/",
            data=json.dumps({"id": str(album_id), "title": "New album"}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        album = StudioAlbum.objects.get(pk=album_id)
        self.assertEqual(album.creator, self.creator)
        self.assertEqual(album.title, "New album")

    def test_album_id_owned_by_another_creator_cannot_be_claimed(self):
        other = get_user_model().objects.create_user(username="other-album-owner", password="test-pass-123")
        payment = CreatorPayment.objects.create(
            user=other,
            method=CreatorPayment.Method.MTN,
            amount_ugx=50000,
            reference="OTHER-ALBUM-OWNER-TEST",
        )
        other_creator = CreatorProfile.objects.create(
            user=other,
            payment=payment,
            artist_name="Other Album Owner",
        )
        album = StudioAlbum.objects.create(creator=other_creator, title="Private album")

        response = self.client.post(
            f"/api/studio/albums/{album.pk}/",
            data=json.dumps({"title": "Stolen album"}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 404)
        album.refresh_from_db()
        self.assertEqual(album.creator, other_creator)
        self.assertEqual(album.title, "Private album")


class ListenerCatalogTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.owner = user_model.objects.create_user(username="artist", email="artist@example.com", password="test-pass-123")
        payment = CreatorPayment.objects.create(
            user=self.owner,
            method=CreatorPayment.Method.MTN,
            amount_ugx=50000,
            reference="CREATOR-TEST-1",
        )
        self.creator = CreatorProfile.objects.create(
            user=self.owner,
            payment=payment,
            artist_name="Test Artist",
            bio="A real artist biography.",
        )
        self.song = StudioSong.objects.create(
            creator=self.creator,
            title="Published Song",
            visibility=StudioSong.Visibility.PUBLIC,
            review_status=StudioSong.Review.APPROVED,
            live_at=timezone.now(),
            lyrics=[{"t": 2, "l": "Real lyric"}],
            credits=[{"name": "Song Writer", "role": "Composer"}],
        )
        self.album = StudioAlbum.objects.create(
            creator=self.creator,
            title="Published Album",
            visibility=StudioAlbum.Visibility.PUBLIC,
            credits=[{"name": "Album Producer", "role": "Producer"}],
        )
        self.album.songs.add(self.song)

    def test_verified_artist_profile_is_available_without_published_releases(self):
        user_model = get_user_model()
        owner = user_model.objects.create_user(
            username="verified-artist",
            email="verified-artist@example.com",
            password="test-pass-123",
        )
        payment = CreatorPayment.objects.create(
            user=owner,
            method=CreatorPayment.Method.MTN,
            amount_ugx=50000,
            reference="CREATOR-VERIFIED-EMPTY",
        )
        creator = CreatorProfile.objects.create(
            user=owner,
            payment=payment,
            artist_name="SLB",
            bio="Verified artist biography.",
            identity_status=CreatorProfile.IdentityStatus.APPROVED,
        )

        response = self.client.get("/api/listener/artists/slb/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["artist"]["name"], "SLB")
        self.assertTrue(response.json()["profile"]["verified"])
        self.assertEqual(response.json()["profile"]["bio"], "Verified artist biography.")
        alias_response = self.client.get("/api/listener/artists/b-slb/")
        self.assertEqual(alias_response.status_code, 200)
        self.assertEqual(alias_response.json()["artist"]["id"], creator.pk)

    def test_listener_artist_profile_does_not_expose_unverified_creators(self):
        response = self.client.get("/api/listener/artists/test-artist/")

        self.assertEqual(response.status_code, 404)

    def test_catalog_includes_real_creator_content_and_recent_listener_count(self):
        today = timezone.localdate()
        CountedStream.objects.create(song=self.song, listener_key="listener:one", day=today)
        CountedStream.objects.create(song=self.song, listener_key="listener:two", day=today)
        CountedStream.objects.create(song=self.song, listener_key="listener:one", day=today - timedelta(days=1))
        response = self.client.get("/api/listener/catalog/")
        self.assertEqual(response.status_code, 200)
        song = response.json()["songs"][0]
        self.assertEqual(song["artistInfo"]["bio"], "A real artist biography.")
        self.assertEqual(song["artistInfo"]["monthlyListeners"], 2)
        self.assertEqual(song["listeners"], 2)
        self.assertEqual(song["plays"], 3)
        self.assertEqual(song["albumInfo"]["kind"], StudioAlbum.Kind.ALBUM)
        self.assertEqual(song["albumInfo"]["description"], "")
        self.assertEqual(song["lyrics"][0]["l"], "Real lyric")
        self.assertEqual(song["credits"][0]["name"], "Song Writer")
        self.assertEqual(song["albumCredits"][0]["name"], "Album Producer")

    def test_catalog_includes_album_engagement_signals_for_homepage_ranking(self):
        listener = get_user_model().objects.create_user(
            username="album-listener", email="album-listener@example.com", password="test-pass-123"
        )
        today = timezone.localdate()
        CountedStream.objects.create(song=self.song, listener_key="listener:one", day=today)
        CountedStream.objects.create(song=self.song, listener_key="listener:two", day=today)
        ListenerTrackAffinity.objects.create(user=listener, song=self.song, liked=True)
        ListenerAlbumSave.objects.create(user=listener, album=self.album)

        response = self.client.get("/api/listener/catalog/")

        self.assertEqual(response.status_code, 200)
        stats = response.json()["songs"][0]["albumInfo"]["stats"]
        self.assertEqual(stats, {"plays": 2, "listeners": 2, "likes": 1, "saves": 1})

    def test_catalog_does_not_publish_private_album_metadata(self):
        self.album.visibility = StudioAlbum.Visibility.PRIVATE
        self.album.save(update_fields=["visibility"])

        response = self.client.get("/api/listener/catalog/")

        self.assertEqual(response.status_code, 200)
        song = response.json()["songs"][0]
        self.assertIsNone(song["albumInfo"])
        self.assertIsNone(song["albumId"])
        self.assertEqual(song["album"], "Published Song (Single)")

    def test_scooobi_top_100_filters_by_country_genre_and_period(self):
        today = timezone.localdate()
        self.creator.country = "Uganda"
        self.creator.save(update_fields=["country"])
        self.song.genre = "Afrobeats"
        self.song.audio_file = "music/audio/chart-song.mp3"
        self.song.save(update_fields=["genre", "audio_file"])
        for days_ago, count in ((0, 2), (8, 5)):
            for index in range(count):
                CountedStream.objects.create(
                    song=self.song,
                    listener_key=f"chart-listener:{days_ago}:{index}",
                    day=today - timedelta(days=days_ago),
                )

        weekly = self.client.get("/api/listener/top-100/?period=week")
        self.assertEqual(weekly.status_code, 200)
        self.assertEqual(weekly.json()["songs"][0]["id"], f"b_{self.song.pk}")
        self.assertEqual(weekly.json()["songs"][0]["streams"], 2)
        self.assertEqual(weekly.json()["songs"][0]["rank"], 1)

        monthly = self.client.get("/api/listener/top-100/?period=month&country=Uganda&genre=Afrobeats")
        self.assertEqual(monthly.status_code, 200)
        self.assertEqual(monthly.json()["songs"][0]["streams"], 7)
        self.assertEqual(monthly.json()["countries"], ["Uganda"])
        self.assertEqual(monthly.json()["genres"], ["Afrobeats"])

        filtered_out = self.client.get("/api/listener/top-100/?country=Kenya")
        self.assertEqual(filtered_out.status_code, 200)
        self.assertEqual(filtered_out.json()["songs"], [])


    def test_popular_artists_rank_verified_streams_for_selected_period(self):
        today = timezone.localdate()
        self.song.audio_file = "music/audio/ranking.mp3"
        self.song.save()
        for days_ago, count in ((0, 3), (6, 2), (29, 1), (30, 5)):
            for index in range(count):
                CountedStream.objects.create(
                    song=self.song,
                    listener_key=f"listener:{days_ago}:{index}",
                    day=today - timedelta(days=days_ago),
                )

        popular_user = get_user_model().objects.create_user(
            username="popular-artist", email="popular@example.com", password="test-pass-123"
        )
        popular_payment = CreatorPayment.objects.create(
            user=popular_user,
            method=CreatorPayment.Method.MTN,
            amount_ugx=50000,
            reference="CREATOR-TEST-POPULAR",
        )
        popular_creator = CreatorProfile.objects.create(
            user=popular_user,
            payment=popular_payment,
            artist_name="Popular Artist",
        )
        popular_song = StudioSong.objects.create(
            creator=popular_creator,
            title="Popular Song",
            audio_file="music/audio/popular.mp3",
            visibility=StudioSong.Visibility.PUBLIC,
            review_status=StudioSong.Review.APPROVED,
            live_at=timezone.now(),
        )
        for index in range(4):
            CountedStream.objects.create(
                song=popular_song,
                listener_key=f"popular-listener:{index}",
                day=today,
            )

        draft_song = StudioSong.objects.create(
            creator=self.creator,
            title="Unpublished Song",
            audio_file="music/audio/unpublished.mp3",
        )
        for index in range(10):
            CountedStream.objects.create(
                song=draft_song,
                listener_key=f"draft-listener:{index}",
                day=today,
            )

        daily = self.client.get("/api/listener/popular-artists/?period=day").json()
        weekly = self.client.get("/api/listener/popular-artists/?period=week").json()
        monthly = self.client.get("/api/listener/popular-artists/?period=month").json()

        self.assertEqual(daily["artists"][0]["name"], "Popular Artist")
        self.assertEqual(daily["artists"][0]["streams"], 4)
        self.assertEqual(
            next(artist["streams"] for artist in daily["artists"] if artist["name"] == "Test Artist"),
            3,
        )
        self.assertEqual(weekly["artists"][0]["name"], "Test Artist")
        self.assertEqual(weekly["artists"][0]["streams"], 5)
        self.assertEqual(monthly["artists"][0]["name"], "Test Artist")
        self.assertEqual(monthly["artists"][0]["streams"], 6)
        self.assertEqual(monthly["artists"][0]["routeId"], "b-test-artist")

    def test_popular_artists_rejects_unknown_period(self):
        response = self.client.get("/api/listener/popular-artists/?period=year")

        self.assertEqual(response.status_code, 400)

    def test_follow_is_persisted_and_idempotent(self):
        listener = get_user_model().objects.create_user(
            username="listener", email="listener@example.com", password="test-pass-123"
        )
        self.client.force_login(listener)
        path = f"/api/listener/artists/{self.creator.pk}/follow/"
        follow = self.client.post(path, data=json.dumps({"following": True}), content_type="application/json")
        self.assertEqual(follow.status_code, 200)
        self.assertEqual(follow.json(), {"following": True, "followers": 1})
        self.client.post(path, data=json.dumps({"following": True}), content_type="application/json")
        self.assertEqual(CreatorFollow.objects.filter(user=listener, creator=self.creator).count(), 1)
        unfollow = self.client.post(path, data=json.dumps({"following": False}), content_type="application/json")
        self.assertEqual(unfollow.json(), {"following": False, "followers": 0})

    def test_unpublished_songs_are_not_in_listener_catalog(self):
        StudioSong.objects.create(creator=self.creator, title="Draft Song")
        response = self.client.get("/api/listener/catalog/")
        self.assertEqual([song["title"] for song in response.json()["songs"]], ["Published Song"])

    def test_listener_stations_use_creator_profile_and_published_radio_songs(self):
        self.song.audio_file = "music/audio/radio-track.mp3"
        self.song.cover = "music/covers/radio-cover.jpg"
        self.song.save()
        self.creator.radio_title = "Test Station"
        self.creator.radio_description = "A real station description."
        self.creator.avatar = "creators/avatars/test-artist.jpg"
        self.creator.save()

        response = self.client.get("/api/listener/stations/")

        self.assertEqual(response.status_code, 200)
        station = response.json()["stations"][0]
        self.assertEqual(station["name"], "Test Station")
        self.assertEqual(station["artistName"], "Test Artist")
        self.assertEqual(station["description"], "A real station description.")
        self.assertEqual(station["avatarId"], "/media/creators/avatars/test-artist.jpg")
        self.assertEqual(station["fallbackImageId"], "/media/music/covers/radio-cover.jpg")
        self.assertEqual(station["trackIds"], [f"b_{self.song.pk}"])

    def test_listener_stations_exclude_creators_without_enabled_radio_tracks(self):
        self.song.audio_file = "music/audio/radio-track.mp3"
        self.song.save()
        self.creator.radio_enabled = False
        self.creator.save()

        response = self.client.get("/api/listener/stations/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["stations"], [])

    def test_follow_requires_a_listener_session(self):
        response = self.client.post(
            f"/api/listener/artists/{self.creator.pk}/follow/",
            data=json.dumps({"following": True}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 401)


class ListenerLibraryTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.owner = user_model.objects.create_user(username="library-artist", email="library-artist@example.com", password="test-pass-123")
        payment = CreatorPayment.objects.create(
            user=self.owner, method=CreatorPayment.Method.MTN, amount_ugx=50000, reference="LIBRARY-CREATOR-1"
        )
        self.creator = CreatorProfile.objects.create(user=self.owner, payment=payment, artist_name="Library Artist")
        self.song = StudioSong.objects.create(
            creator=self.creator,
            title="Library Song",
            audio_file="music/audio/library-song.mp3",
            cover="music/covers/library-song.jpg",
            visibility=StudioSong.Visibility.PUBLIC,
            review_status=StudioSong.Review.APPROVED,
            live_at=timezone.now(),
        )
        self.album = StudioAlbum.objects.create(
            creator=self.creator,
            title="Library Album",
            cover="music/covers/library-album.jpg",
            visibility=StudioAlbum.Visibility.PUBLIC,
        )
        self.album.songs.add(self.song)
        self.listener = user_model.objects.create_user(
            username="library-listener", email="library-listener@example.com", password="test-pass-123"
        )
        self.client.force_login(self.listener)

    def test_library_snapshot_returns_only_the_signed_in_listener_records(self):
        self.client.post(
            f"/api/listener/artists/{self.creator.pk}/follow/",
            data=json.dumps({"following": True}),
            content_type="application/json",
        )
        self.client.post(
            f"/api/library/albums/{self.album.pk}/save/",
            data=json.dumps({"saved": True}),
            content_type="application/json",
        )
        self.client.post(
            f"/api/listener/songs/{self.song.pk}/signal/",
            data=json.dumps({"action": "like", "liked": True}),
            content_type="application/json",
        )

        snapshot = self.client.get("/api/listener/library/")

        self.assertEqual(snapshot.status_code, 200)
        payload = snapshot.json()
        self.assertEqual(payload["artists"][0]["name"], "Library Artist")
        self.assertEqual(payload["artists"][0]["routeId"], "b-library-artist")
        self.assertEqual(payload["albums"][0]["id"], str(self.album.pk))
        self.assertEqual(payload["albums"][0]["imageId"], "/media/music/covers/library-album.jpg")
        self.assertEqual(payload["likedTrackIds"], [f"b_{self.song.pk}"])

        other = get_user_model().objects.create_user(
            username="other-library-listener", email="other-library@example.com", password="test-pass-123"
        )
        self.client.force_login(other)
        other_snapshot = self.client.get("/api/listener/library/")
        self.assertEqual(other_snapshot.json()["artists"], [])
        self.assertEqual(other_snapshot.json()["albums"], [])
        self.assertEqual(other_snapshot.json()["likedTrackIds"], [])
        self.assertEqual(other_snapshot.json()["recentlyPlayed"], [])
        self.assertEqual(other_snapshot.json()["recentSearches"], [])
        self.assertEqual(other_snapshot.json()["recentVideos"], [])

    def test_activity_is_account_scoped_and_includes_real_searches_and_video_history(self):
        song_search = self.client.post(
            "/api/listener/searches/",
            data=json.dumps({"query": "Library Song", "kind": "song", "targetId": str(self.song.pk)}),
            content_type="application/json",
        )
        artist_search = self.client.post(
            "/api/listener/searches/",
            data=json.dumps({"query": "Library Artist", "kind": "artist", "targetId": str(self.creator.pk)}),
            content_type="application/json",
        )
        self.assertEqual(song_search.status_code, 200)
        self.assertEqual(artist_search.status_code, 200)

        self.song.video_file = "music/video/library-song.mp4"
        self.song.save(update_fields=["video_file"])
        video_path = f"/api/listener/songs/{self.song.pk}/video-play/"
        self.assertEqual(self.client.post(video_path).status_code, 200)
        self.client.post(video_path)

        snapshot = self.client.get("/api/listener/library/").json()
        self.assertEqual([row["kind"] for row in snapshot["recentSearches"]], ["artist", "song"])
        self.assertEqual(snapshot["recentVideos"][0]["videoId"], f"bv_{self.song.pk}")
        self.assertEqual(snapshot["recentVideos"][0]["playCount"], 2)
        self.assertEqual(snapshot["recommendations"]["songs"][0]["id"], f"b_{self.song.pk}")

        other = get_user_model().objects.create_user(
            username="activity-listener", email="activity-listener@example.com", password="test-pass-123"
        )
        self.client.force_login(other)
        other_snapshot = self.client.get("/api/listener/library/").json()
        self.assertEqual(other_snapshot["recentSearches"], [])
        self.assertEqual(other_snapshot["recentVideos"], [])

    def test_private_session_suppresses_search_and_video_activity(self):
        UserProfile.objects.update_or_create(user=self.listener, defaults={"private_session": True})
        search = self.client.post(
            "/api/listener/searches/",
            data=json.dumps({"query": "Library Song", "kind": "song", "targetId": str(self.song.pk)}),
            content_type="application/json",
        )
        self.assertEqual(search.status_code, 200)
        self.assertFalse(search.json()["recorded"])
        self.song.video_file = "music/video/library-song.mp4"
        self.song.save(update_fields=["video_file"])
        video = self.client.post(f"/api/listener/songs/{self.song.pk}/video-play/")
        self.assertEqual(video.status_code, 200)
        self.assertFalse(video.json()["recorded"])
        self.assertFalse(ListenerLibraryActivity.objects.filter(user=self.listener).exists())

    def test_recent_searches_require_authentication_and_can_be_cleared(self):
        self.client.logout()
        unauthenticated = self.client.post(
            "/api/listener/searches/",
            data=json.dumps({"query": "Library Song", "kind": "query"}),
            content_type="application/json",
        )
        self.assertEqual(unauthenticated.status_code, 401)
        self.client.force_login(self.listener)
        self.client.post(
            "/api/listener/searches/",
            data=json.dumps({"query": "Library Song", "kind": "query"}),
            content_type="application/json",
        )
        cleared = self.client.post("/api/listener/searches/clear/")
        self.assertEqual(cleared.status_code, 200)
        self.assertFalse(ListenerLibraryActivity.objects.filter(user=self.listener).exists())

    def test_listener_search_uses_catalog_data_and_caches_repeat_queries_per_account(self):
        first = self.client.get("/api/listener/search/?q=Library")
        self.assertEqual(first.status_code, 200)
        first_payload = first.json()
        self.assertFalse(first_payload["cacheHit"])
        self.assertEqual(first_payload["songs"][0]["id"], f"b_{self.song.pk}")
        self.assertEqual(first_payload["artists"][0]["name"], "Library Artist")
        self.assertEqual(first_payload["albums"][0]["name"], "Library Album")

        repeated = self.client.get("/api/listener/search/?q=%20library%20")
        self.assertEqual(repeated.status_code, 200)
        self.assertTrue(repeated.json()["cacheHit"])
        self.assertEqual(repeated.json()["songs"][0]["id"], f"b_{self.song.pk}")
        cache = ListenerSearchCache.objects.get(user=self.listener, normalized_query="library")
        self.assertEqual(cache.hit_count, 1)

        UserProfile.objects.update_or_create(user=self.listener, defaults={"private_session": True})
        private_repeat = self.client.get("/api/listener/search/?q=library")
        self.assertEqual(private_repeat.status_code, 200)
        self.assertFalse(private_repeat.json()["cacheHit"])
        self.assertEqual(ListenerSearchCache.objects.filter(user=self.listener).count(), 1)

    def test_album_saves_are_idempotent_and_reject_unavailable_releases(self):
        path = f"/api/library/albums/{self.album.pk}/save/"
        for _ in range(2):
            response = self.client.post(path, data=json.dumps({"saved": True}), content_type="application/json")
            self.assertEqual(response.status_code, 200)
        self.assertEqual(ListenerAlbumSave.objects.filter(user=self.listener, album=self.album).count(), 1)

        self.album.visibility = StudioAlbum.Visibility.PRIVATE
        self.album.save(update_fields=["visibility"])
        unavailable = self.client.post(path, data=json.dumps({"saved": True}), content_type="application/json")
        self.assertEqual(unavailable.status_code, 404)

        removed = self.client.post(path, data=json.dumps({"saved": False}), content_type="application/json")
        self.assertEqual(removed.status_code, 200)
        self.assertFalse(ListenerAlbumSave.objects.filter(user=self.listener, album=self.album).exists())

    def test_library_snapshot_requires_authentication(self):
        self.client.logout()
        response = self.client.get("/api/listener/library/")
        self.assertEqual(response.status_code, 401)


class ListenerNotificationTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        owner = user_model.objects.create_user(
            username="notification-artist", email="notification-artist@example.com", password="test-pass-123"
        )
        payment = CreatorPayment.objects.create(
            user=owner,
            method=CreatorPayment.Method.MTN,
            amount_ugx=50000,
            reference="NOTIFICATION-CREATOR-1",
        )
        self.creator = CreatorProfile.objects.create(user=owner, payment=payment, artist_name="Notification Artist")
        now = timezone.now()
        song = StudioSong.objects.create(
            creator=self.creator,
            title="New Notification Song",
            audio_file="music/audio/notification-song.mp3",
            visibility=StudioSong.Visibility.PUBLIC,
            review_status=StudioSong.Review.APPROVED,
            live_at=now - timedelta(hours=1),
        )
        self.album = StudioAlbum.objects.create(
            creator=self.creator,
            title="Notification Album",
            cover="music/covers/notification-album.jpg",
            visibility=StudioAlbum.Visibility.PUBLIC,
        )
        self.album.songs.add(song)
        self.listener = user_model.objects.create_user(
            username="notification-listener", email="notification-listener@example.com", password="test-pass-123"
        )
        CreatorFollow.objects.create(
            user=self.listener,
            creator=self.creator,
            created_at=now - timedelta(days=1),
        )
        self.client.force_login(self.listener)

    def test_followed_release_is_persisted_once_and_can_be_read_and_dismissed(self):
        first = self.client.get("/api/listener/notifications/")
        self.assertEqual(first.status_code, 200)
        payload = first.json()
        self.assertEqual(payload["unreadCount"], 1)
        self.assertEqual(len(payload["notifications"]), 1)
        notification = payload["notifications"][0]
        self.assertEqual(notification["title"], "New release: Notification Album")
        self.assertEqual(notification["body"], "Notification Artist · Album")
        self.assertEqual(notification["targetUrl"], f"/album/{self.album.pk}")
        self.assertEqual(notification["imageId"], "/media/music/covers/notification-album.jpg")

        repeated = self.client.get("/api/listener/notifications/")
        self.assertEqual(len(repeated.json()["notifications"]), 1)
        notification_id = notification["id"]

        read = self.client.post(
            f"/api/listener/notifications/{notification_id}/read/",
            data=json.dumps({"read": True}),
            content_type="application/json",
        )
        self.assertEqual(read.status_code, 200)
        self.assertIsNotNone(read.json()["notification"]["readAt"])
        self.assertEqual(read.json()["unreadCount"], 0)

        unread = self.client.post(
            f"/api/listener/notifications/{notification_id}/read/",
            data=json.dumps({"read": False}),
            content_type="application/json",
        )
        self.assertEqual(unread.status_code, 200)
        self.assertEqual(unread.json()["unreadCount"], 1)

        dismissed = self.client.post(f"/api/listener/notifications/{notification_id}/dismiss/")
        self.assertEqual(dismissed.status_code, 200)
        self.assertEqual(self.client.get("/api/listener/notifications/").json()["notifications"], [])
        self.assertIsNotNone(ListenerNotification.objects.get(pk=notification_id).dismissed_at)

    def test_notifications_only_include_releases_published_after_the_follow(self):
        now = timezone.now()
        CreatorFollow.objects.filter(user=self.listener, creator=self.creator).update(created_at=now)
        old_song = StudioSong.objects.create(
            creator=self.creator,
            title="Already Released",
            audio_file="music/audio/already-released.mp3",
            visibility=StudioSong.Visibility.PUBLIC,
            review_status=StudioSong.Review.APPROVED,
            live_at=now - timedelta(days=2),
        )

        payload = self.client.get("/api/listener/notifications/").json()

        self.assertEqual(payload["notifications"], [])
        self.assertFalse(ListenerNotification.objects.filter(user=self.listener, source_key=f"song:{old_song.pk}").exists())

    def test_release_notifications_follow_the_account_preference(self):
        created = self.client.get("/api/listener/notifications/").json()["notifications"]
        self.assertEqual(len(created), 1)

        updated = self.client.post(
            "/api/account/preferences/",
            data=json.dumps({"release_notifications": False}),
            content_type="application/json",
        )
        self.assertEqual(updated.status_code, 200)

        feed = self.client.get("/api/listener/notifications/")
        self.assertEqual(feed.status_code, 200)
        self.assertEqual(feed.json(), {"notifications": [], "unreadCount": 0})
        self.assertTrue(ListenerNotification.objects.filter(user=self.listener).exists())

    def test_notification_actions_are_account_scoped_and_bulk_clear_only_own_feed(self):
        notification_id = self.client.get("/api/listener/notifications/").json()["notifications"][0]["id"]
        other = get_user_model().objects.create_user(
            username="another-notification-listener",
            email="another-notification-listener@example.com",
            password="test-pass-123",
        )
        self.client.force_login(other)

        self.assertEqual(self.client.get("/api/listener/notifications/").json()["notifications"], [])
        self.assertEqual(
            self.client.post(
                f"/api/listener/notifications/{notification_id}/dismiss/",
                content_type="application/json",
            ).status_code,
            404,
        )
        self.assertIsNone(ListenerNotification.objects.get(pk=notification_id).dismissed_at)

        self.client.force_login(self.listener)
        self.assertEqual(self.client.post("/api/listener/notifications/read-all/").json()["unreadCount"], 0)
        cleared = self.client.post("/api/listener/notifications/clear/")
        self.assertEqual(cleared.status_code, 200)
        self.assertEqual(self.client.get("/api/listener/notifications/").json()["notifications"], [])

    def test_notifications_require_authentication(self):
        self.client.logout()
        self.assertEqual(self.client.get("/api/listener/notifications/").status_code, 401)
        self.assertEqual(self.client.post("/api/listener/notifications/read-all/").status_code, 401)


class PersonalizedMixTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.owner = user_model.objects.create_user(username="mix-artist", email="mix-artist@example.com", password="test-pass-123")
        payment = CreatorPayment.objects.create(
            user=self.owner,
            method=CreatorPayment.Method.MTN,
            amount_ugx=50000,
            reference="CREATOR-MIX-TEST",
        )
        self.creator = CreatorProfile.objects.create(user=self.owner, payment=payment, artist_name="Mix Artist")
        self.first_song = StudioSong.objects.create(
            creator=self.creator,
            title="First Dance Song",
            genre="Dance",
            audio_file="music/audio/first-dance.mp3",
            visibility=StudioSong.Visibility.PUBLIC,
            review_status=StudioSong.Review.APPROVED,
            live_at=timezone.now(),
        )
        self.second_song = StudioSong.objects.create(
            creator=self.creator,
            title="Second Dance Song",
            genre="Dance",
            audio_file="music/audio/second-dance.mp3",
            visibility=StudioSong.Visibility.PUBLIC,
            review_status=StudioSong.Review.APPROVED,
            live_at=timezone.now(),
        )
        self.listener = user_model.objects.create_user(username="mix-listener", email="mix-listener@example.com", password="test-pass-123")
        self.client.force_login(self.listener)

    def post_signal(self, song, signal):
        return self.client.post(
            f"/api/listener/songs/{song.pk}/signal/",
            data=json.dumps(signal),
            content_type="application/json",
        )

    def test_play_signals_generate_persisted_personalized_mix_snapshots(self):
        response = self.post_signal(self.first_song, {"action": "play"})
        self.assertEqual(response.status_code, 200)
        affinity = ListenerTrackAffinity.objects.get(user=self.listener, song=self.first_song)
        self.assertEqual(affinity.play_count, 1)
        mix = ListenerMix.objects.get(user=self.listener, mix_key="genre-dance")
        self.assertEqual(mix.track_ids, [f"b_{self.first_song.pk}", f"b_{self.second_song.pk}"])

        self.post_signal(self.first_song, {"action": "play"})
        affinity.refresh_from_db()
        self.assertEqual(affinity.play_count, 2)

    def test_like_signal_is_a_taste_input_and_private_session_suppresses_new_signals(self):
        liked = self.post_signal(self.second_song, {"action": "like", "liked": True})
        self.assertEqual(liked.status_code, 200)
        affinity = ListenerTrackAffinity.objects.get(user=self.listener, song=self.second_song)
        self.assertTrue(affinity.liked)
        mix = ListenerMix.objects.get(user=self.listener, mix_key="genre-dance")
        self.assertEqual(mix.track_ids, [f"b_{self.second_song.pk}", f"b_{self.first_song.pk}"])

        UserProfile.objects.update_or_create(user=self.listener, defaults={"private_session": True})
        private_play = self.post_signal(self.first_song, {"action": "play"})
        self.assertEqual(private_play.status_code, 200)
        self.assertFalse(private_play.json()["recorded"])
        self.assertFalse(ListenerTrackAffinity.objects.filter(user=self.listener, song=self.first_song).exists())

    def test_mix_endpoint_requires_authentication_and_returns_database_snapshots(self):
        self.client.logout()
        unauthenticated = self.client.get("/api/listener/mixes/")
        self.assertEqual(unauthenticated.status_code, 401)
        self.client.force_login(self.listener)

        response = self.client.get("/api/listener/mixes/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["mixes"][0]["key"], "genre-dance")
        self.assertTrue(ListenerMix.objects.filter(user=self.listener).exists())

        self.post_signal(self.first_song, {"action": "play"})
        response = self.client.get("/api/listener/mixes/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["mixes"][0]["key"], "genre-dance")
        self.assertIn(f"b_{self.first_song.pk}", response.json()["mixes"][0]["trackIds"])

    def test_library_recommendations_exclude_played_songs_and_followed_artists(self):
        self.post_signal(self.first_song, {"action": "play"})
        snapshot = self.client.get("/api/listener/library/").json()
        self.assertEqual(snapshot["recentlyPlayed"][0]["playCount"], 1)
        recommended_ids = [song["id"] for song in snapshot["recommendations"]["songs"]]
        self.assertNotIn(f"b_{self.first_song.pk}", recommended_ids)
        self.assertIn(f"b_{self.second_song.pk}", recommended_ids)

        CreatorFollow.objects.create(user=self.listener, creator=self.creator)
        snapshot = self.client.get("/api/listener/library/").json()
        self.assertEqual(snapshot["recommendations"]["artists"], [])
        self.assertEqual(snapshot["recommendations"]["songs"][0]["reason"], "From an artist you follow")

    def test_search_history_boosts_the_searched_genre_over_global_popularity(self):
        jazz_song = StudioSong.objects.create(
            creator=self.creator,
            title="Late Night Jazz",
            genre="Jazz",
            audio_file="music/audio/late-night-jazz.mp3",
            visibility=StudioSong.Visibility.PUBLIC,
            review_status=StudioSong.Review.APPROVED,
            live_at=timezone.now(),
        )
        for index in range(10):
            CountedStream.objects.create(
                song=self.first_song,
                listener_key=f"popular-listener-{index}",
                day=timezone.localdate(),
            )
        search = self.client.post(
            "/api/listener/searches/",
            data=json.dumps({"query": "Late Night Jazz", "kind": "song", "targetId": str(jazz_song.pk)}),
            content_type="application/json",
        )
        self.assertEqual(search.status_code, 200)

        recommendations = self.client.get("/api/listener/library/").json()["recommendations"]["songs"]

        self.assertEqual(recommendations[0]["id"], f"b_{jazz_song.pk}")
        self.assertEqual(recommendations[0]["reason"], "Inspired by your recent searches")

    def test_saved_albums_and_video_plays_are_recommendation_signals(self):
        album = StudioAlbum.objects.create(
            creator=self.creator,
            title="Saved Dance Album",
            visibility=StudioAlbum.Visibility.PUBLIC,
        )
        album.songs.add(self.second_song)
        ListenerAlbumSave.objects.create(user=self.listener, album=album)
        ListenerLibraryActivity.objects.create(
            user=self.listener,
            kind=ListenerLibraryActivity.Kind.VIDEO_PLAY,
            song=self.first_song,
            play_count=3,
            created_at=timezone.now(),
        )

        recommendations = self.client.get("/api/listener/library/").json()["recommendations"]["songs"]
        reasons = {song["id"]: song["reason"] for song in recommendations}

        self.assertEqual(reasons[f"b_{self.second_song.pk}"], "Related to an album you saved")
        self.assertEqual(reasons[f"b_{self.first_song.pk}"], "Similar to videos you watched")


class StudioMediaDurationTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.owner = user_model.objects.create_user(
            username="audio-creator",
            email="audio-creator@example.com",
            password="test-pass-123",
        )
        payment = CreatorPayment.objects.create(
            user=self.owner,
            method=CreatorPayment.Method.MTN,
            amount_ugx=50000,
            reference="AUDIO-DURATION-TEST",
        )
        self.creator = CreatorProfile.objects.create(
            user=self.owner,
            payment=payment,
            artist_name="Audio Creator",
        )
        self.client.force_login(self.owner)

    @staticmethod
    def _audio_file(seconds=3):
        content = BytesIO()
        with wave.open(content, "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(8000)
            audio.writeframes(b"\x00\x00" * 8000 * seconds)
        return SimpleUploadedFile(
            "duration-test.wav",
            content.getvalue(),
            content_type="audio/wav",
        )

    @staticmethod
    def _video_file(seconds=3):
        def size_vint(size):
            for width in range(1, 9):
                if size < (1 << (7 * width)) - 1:
                    return ((1 << (7 * width)) | size).to_bytes(width, "big")
            raise ValueError("Video metadata element is too large.")

        def element(identifier, content):
            return identifier + size_vint(len(content)) + content

        header = b"".join((
            element(b"\x42\x86", b"\x01"),
            element(b"\x42\xf7", b"\x01"),
            element(b"\x42\xf2", b"\x04"),
            element(b"\x42\xf3", b"\x08"),
            element(b"\x42\x82", b"webm"),
            element(b"\x42\x87", b"\x02"),
            element(b"\x42\x85", b"\x02"),
        ))
        info = (
            element(b"\x2a\xd7\xb1", (1_000_000).to_bytes(3, "big"))
            + element(b"\x44\x89", struct.pack(">d", seconds * 1000.0))
        )
        content = element(b"\x1a\x45\xdf\xa3", header) + element(
            b"\x18\x53\x80\x67",
            element(b"\x15\x49\xa9\x66", info),
        )
        return SimpleUploadedFile(
            "duration-test.webm",
            content,
            content_type="video/webm",
        )

    def test_upload_detects_audio_duration_when_client_sends_zero(self):
        with TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            response = self.client.post(
                "/api/studio/uploads/",
                {
                    "title": "Duration test",
                    "audio": self._audio_file(),
                    "duration": "0",
                },
            )

        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["song"]["duration"], 3)

    def test_submit_recovers_duration_for_an_existing_upload(self):
        with TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            song = StudioSong.objects.create(
                creator=self.creator,
                title="Duration test",
                genre="Afrobeats",
                language="English",
                audio_file=self._audio_file(),
                audio_duration=0,
                rights_confirmed=True,
            )
            response = self.client.post(
                f"/api/studio/songs/{song.pk}/submit/",
                data=json.dumps({"visibility": "public"}),
                content_type="application/json",
            )

        self.assertEqual(response.status_code, 200, response.content)
        song.refresh_from_db()
        self.assertEqual(song.audio_duration, 3)

    def test_audio_replacement_detects_duration_when_client_sends_zero(self):
        song = StudioSong.objects.create(creator=self.creator, title="Duration test")

        with TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            response = self.client.post(
                f"/api/studio/songs/{song.pk}/media/",
                {
                    "kind": "audio",
                    "file": self._audio_file(),
                    "duration": "0",
                },
            )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["song"]["duration"], 3)

    def test_unreadable_audio_replacement_keeps_existing_file(self):
        with TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            song = StudioSong.objects.create(
                creator=self.creator,
                title="Duration test",
                audio_file=self._audio_file(),
                audio_duration=3,
            )
            previous_file = song.audio_file.name
            response = self.client.post(
                f"/api/studio/songs/{song.pk}/media/",
                {
                    "kind": "audio",
                    "file": SimpleUploadedFile(
                        "invalid.mp3",
                        b"not valid audio metadata",
                        content_type="audio/mpeg",
                    ),
                    "duration": "0",
                },
            )
            song.refresh_from_db()
            self.assertTrue(song.audio_file.storage.exists(previous_file))

        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(song.audio_duration, 3)

    def test_video_upload_detects_duration_when_client_sends_zero(self):
        with TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            response = self.client.post(
                "/api/studio/uploads/",
                {
                    "title": "Video duration test",
                    "video": self._video_file(),
                    "duration": "0",
                },
            )

        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["song"]["videoDuration"], 3)

    def test_submit_recovers_duration_for_an_existing_video(self):
        with TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            song = StudioSong.objects.create(
                creator=self.creator,
                title="Video duration test",
                genre="Afrobeats",
                language="English",
                video_file=self._video_file(),
                video_duration=0,
                media_type=StudioSong.MediaType.VIDEO,
                rights_confirmed=True,
            )
            response = self.client.post(
                f"/api/studio/songs/{song.pk}/submit/",
                data=json.dumps({"visibility": "public"}),
                content_type="application/json",
            )

        self.assertEqual(response.status_code, 200, response.content)
        song.refresh_from_db()
        self.assertEqual(song.video_duration, 3)

    def test_video_replacement_detects_duration_when_client_sends_zero(self):
        song = StudioSong.objects.create(creator=self.creator, title="Video duration test")

        with TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            response = self.client.post(
                f"/api/studio/songs/{song.pk}/media/",
                {
                    "kind": "video",
                    "file": self._video_file(),
                    "duration": "0",
                },
            )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["song"]["videoDuration"], 3)

    def test_unreadable_video_replacement_keeps_existing_file(self):
        with TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            song = StudioSong.objects.create(
                creator=self.creator,
                title="Video duration test",
                video_file=self._video_file(),
                video_duration=3,
                media_type=StudioSong.MediaType.VIDEO,
            )
            previous_file = song.video_file.name
            response = self.client.post(
                f"/api/studio/songs/{song.pk}/media/",
                {
                    "kind": "video",
                    "file": SimpleUploadedFile(
                        "invalid.webm",
                        b"not valid video metadata",
                        content_type="video/webm",
                    ),
                    "duration": "0",
                },
            )
            song.refresh_from_db()
            self.assertTrue(song.video_file.storage.exists(previous_file))

        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(song.video_duration, 3)


class StudioSongUpdateTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.owner = user_model.objects.create_user(username="creator", email="creator@example.com", password="test-pass-123")
        payment = CreatorPayment.objects.create(
            user=self.owner,
            method=CreatorPayment.Method.MTN,
            amount_ugx=50000,
            reference="CREATOR-UPDATE-TEST",
        )
        self.creator = CreatorProfile.objects.create(user=self.owner, payment=payment, artist_name="Update Artist")
        self.song = StudioSong.objects.create(
            creator=self.creator,
            title="Approved Song",
            audio_file="music/audio/test.mp3",
            audio_duration=180,
            rights_confirmed=True,
            visibility=StudioSong.Visibility.PUBLIC,
            review_status=StudioSong.Review.APPROVED,
        )
        self.client.force_login(self.owner)

    def test_approved_song_credits_and_lyrics_save_without_losing_approval(self):
        response = self.client.post(
            f"/api/studio/songs/{self.song.pk}/",
            data=json.dumps({
                "visibility": "public",
                "credits": [{"name": "Song Writer", "role": "Composer"}],
                "lyrics": [{"id": "line-1", "t": None, "l": "Saved lyric"}],
            }),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.song.refresh_from_db()
        self.assertEqual(self.song.credits[0]["name"], "Song Writer")
        self.assertEqual(self.song.lyrics[0]["l"], "Saved lyric")
        self.assertEqual(self.song.visibility, StudioSong.Visibility.PUBLIC)
        self.assertEqual(self.song.review_status, StudioSong.Review.APPROVED)

    def test_master_recording_owner_is_persisted_and_returned(self):
        response = self.client.post(
            f"/api/studio/songs/{self.song.pk}/",
            data=json.dumps({"owner": "SLB Records"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.song.refresh_from_db()
        self.assertEqual(self.song.master_owner, "SLB Records")
        self.assertEqual(response.json()["song"]["owner"], "SLB Records")

    def test_approved_song_resubmission_does_not_restart_review(self):
        response = self.client.post(
            f"/api/studio/songs/{self.song.pk}/submit/",
            data=json.dumps({"visibility": "public"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.song.refresh_from_db()
        self.assertEqual(self.song.visibility, StudioSong.Visibility.PUBLIC)
        self.assertEqual(self.song.review_status, StudioSong.Review.APPROVED)
        self.assertIsNotNone(self.song.submitted_at)

    def test_unapproved_song_cannot_bypass_review_by_setting_public(self):
        self.song.visibility = StudioSong.Visibility.DRAFT
        self.song.review_status = StudioSong.Review.PENDING
        self.song.save()
        response = self.client.post(
            f"/api/studio/songs/{self.song.pk}/",
            data=json.dumps({"visibility": "public", "credits": [{"name": "Writer", "role": "Composer"}]}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.song.refresh_from_db()
        self.assertEqual(self.song.visibility, StudioSong.Visibility.DRAFT)
        self.assertEqual(self.song.review_status, StudioSong.Review.PENDING)
        self.assertEqual(self.song.credits, [])


class StudioSplitPayoutTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.owner = user_model.objects.create_user(username="split-owner", email="owner@example.com", password="test-pass-123")
        self.collaborator = user_model.objects.create_user(username="split-collaborator", email="writer@example.com", password="test-pass-123")
        owner_payment = CreatorPayment.objects.create(
            user=self.owner,
            method=CreatorPayment.Method.MTN,
            amount_ugx=50000,
            reference="SPLIT-OWNER-PAYMENT",
        )
        collaborator_payment = CreatorPayment.objects.create(
            user=self.collaborator,
            method=CreatorPayment.Method.MTN,
            amount_ugx=50000,
            reference="SPLIT-COLLAB-PAYMENT",
        )
        self.owner_profile = CreatorProfile.objects.create(
            user=self.owner,
            payment=owner_payment,
            artist_name="Split Artist",
        )
        self.collaborator_profile = CreatorProfile.objects.create(
            user=self.collaborator,
            payment=collaborator_payment,
            artist_name="Split Writer",
            payout_number="0771234567",
        )
        self.song = StudioSong.objects.create(
            creator=self.owner_profile,
            title="Shared release",
            audio_file="music/audio/shared.mp3",
            audio_duration=125,
            rights_confirmed=True,
            splits=[],
        )
        settings = PlatformSettings.current()
        settings.stream_rate_ugx = 4
        settings.minimum_payout_ugx = 1
        settings.save()
        self.client.force_login(self.owner)

    def propose(self, percentages=(70, 30)):
        return self.client.post(
            f"/api/studio/songs/{self.song.pk}/splits/",
            data=json.dumps({
                "splits": [
                    {"id": "owner-share", "isOwner": True, "name": "Split Artist", "role": "Performer", "pct": percentages[0], "email": ""},
                    {"id": "writer-share", "isOwner": False, "name": "Split Writer", "role": "Writer", "pct": percentages[1], "email": "writer@example.com"},
                ],
            }),
            content_type="application/json",
        )

    def test_split_proposal_requires_exact_allocation_and_existing_creator_accounts(self):
        invalid_total = self.propose((70, 20))
        self.assertEqual(invalid_total.status_code, 400)
        self.assertEqual(StudioSplitAgreement.objects.count(), 0)

        missing_account = self.client.post(
            f"/api/studio/songs/{self.song.pk}/splits/",
            data=json.dumps({"splits": [
                {"isOwner": True, "role": "Performer", "pct": 70},
                {"isOwner": False, "name": "Guest", "role": "Writer", "pct": 30, "email": "guest@example.com"},
            ]}),
            content_type="application/json",
        )
        self.assertEqual(missing_account.status_code, 400)
        self.assertEqual(StudioSplitAgreement.objects.count(), 0)

    def test_solo_split_is_effective_immediately(self):
        response = self.client.post(
            f"/api/studio/songs/{self.song.pk}/splits/",
            data=json.dumps({"splits": [
                {"isOwner": True, "role": "Performer", "pct": 100},
            ]}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 201, response.content)
        agreement = StudioSplitAgreement.objects.get(song=self.song)
        self.assertEqual(agreement.status, StudioSplitAgreement.Status.ACTIVE)
        self.assertEqual(agreement.effective_from, timezone.localdate())

    def test_collaborator_must_configure_their_own_payout_number_before_accepting(self):
        self.assertEqual(self.propose().status_code, 201)
        invitation = StudioSplitShare.objects.get(agreement__song=self.song, recipient=self.collaborator_profile)
        self.collaborator_profile.payout_number = ""
        self.collaborator_profile.save(update_fields=("payout_number",))
        self.client.force_login(self.collaborator)

        response = self.client.post(
            f"/api/studio/splits/{invitation.pk}/respond/",
            data=json.dumps({"response": "accept"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        invitation.refresh_from_db()
        self.assertIsNone(invitation.accepted_at)

    def test_song_update_cannot_bypass_the_split_acceptance_flow(self):
        response = self.client.post(
            f"/api/studio/songs/{self.song.pk}/",
            data=json.dumps({"splits": [{"name": "Writer", "pct": 100}]}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.song.refresh_from_db()
        self.assertEqual(self.song.splits, [])

    def test_each_holder_accepts_and_gets_only_their_earned_share(self):
        proposal = self.propose()
        self.assertEqual(proposal.status_code, 201)
        agreement = StudioSplitAgreement.objects.get(song=self.song)
        self.assertEqual(agreement.status, StudioSplitAgreement.Status.PENDING)
        self.assertEqual(StudioSplitShare.objects.filter(agreement=agreement, accepted_at__isnull=True).count(), 1)

        self.client.force_login(self.collaborator)
        invitation = StudioSplitShare.objects.get(agreement=agreement, recipient=self.collaborator_profile)
        accepted = self.client.post(
            f"/api/studio/splits/{invitation.pk}/respond/",
            data=json.dumps({"response": "accept"}),
            content_type="application/json",
        )
        self.assertEqual(accepted.status_code, 200)
        agreement.refresh_from_db()
        self.assertEqual(agreement.status, StudioSplitAgreement.Status.ACTIVE)
        self.assertEqual(agreement.effective_from, timezone.localdate() + timedelta(days=1))
        invitation.refresh_from_db()
        self.assertIsNotNone(invitation.accepted_at)

        agreement.effective_from = timezone.localdate()
        agreement.save(update_fields=("effective_from",))
        SongMetric.objects.create(song=self.song, day=timezone.localdate(), streams=10, stream_rate_ugx=4)
        settings = PlatformSettings.current()
        settings.stream_rate_ugx = 8
        settings.save(update_fields=("stream_rate_ugx",))

        collaborator_snapshot = self.client.get("/api/studio/me/").json()
        self.assertEqual(collaborator_snapshot["earnedUgx"], 12)
        self.assertEqual(collaborator_snapshot["splitEarnings"][0]["earnedUgx"], 12)
        payout = self.client.post(
            "/api/studio/payouts/",
            data=json.dumps({"amount": 12}),
            content_type="application/json",
        )
        self.assertEqual(payout.status_code, 201)
        self.assertEqual(payout.json()["payout"]["number"], "0771234567")

        self.client.force_login(self.owner)
        owner_snapshot = self.client.get("/api/studio/me/").json()
        self.assertEqual(owner_snapshot["earnedUgx"], 28)
        self.assertEqual(owner_snapshot["stats"][str(self.song.pk)][timezone.localdate().isoformat()]["earnedUgx"], 28)

    def test_publishing_waits_for_every_split_holder_to_accept(self):
        self.assertEqual(self.propose().status_code, 201)
        waiting = self.client.post(
            f"/api/studio/songs/{self.song.pk}/submit/",
            data=json.dumps({"visibility": "public"}),
            content_type="application/json",
        )
        self.assertEqual(waiting.status_code, 400)
        self.assertIn("accept", waiting.json()["error"])

        agreement = StudioSplitAgreement.objects.get(song=self.song)
        invitation = StudioSplitShare.objects.get(agreement=agreement, recipient=self.collaborator_profile)
        self.client.force_login(self.collaborator)
        accepted = self.client.post(
            f"/api/studio/splits/{invitation.pk}/respond/",
            data=json.dumps({"response": "accept"}),
            content_type="application/json",
        )
        self.assertEqual(accepted.status_code, 200)
        self.client.force_login(self.owner)
        submitted = self.client.post(
            f"/api/studio/songs/{self.song.pk}/submit/",
            data=json.dumps({"visibility": "public"}),
            content_type="application/json",
        )
        self.assertEqual(submitted.status_code, 200)


class MediaRangeTests(TestCase):
    def test_media_route_is_available_with_debug_disabled(self):
        import config.urls as project_urls

        original_urlpatterns = project_urls.urlpatterns
        try:
            with override_settings(DEBUG=False):
                importlib.reload(project_urls)
                clear_url_caches()
                self.assertIs(resolve("/media/music/covers/test.jpg").func, media_file)
        finally:
            project_urls.urlpatterns = original_urlpatterns
            clear_url_caches()

    def test_video_range_requests_return_only_the_requested_bytes(self):
        with TemporaryDirectory() as media_root:
            video_path = Path(media_root) / "music" / "video" / "sample.mp4"
            video_path.parent.mkdir(parents=True)
            video_path.write_bytes(b"0123456789")
            request = RequestFactory().get("/media/music/video/sample.mp4", HTTP_RANGE="bytes=3-6")
            with override_settings(MEDIA_ROOT=media_root):
                response = media_file(request, "music/video/sample.mp4")
                body = b"".join(response.streaming_content)
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response["Content-Range"], "bytes 3-6/10")
        self.assertEqual(response["Accept-Ranges"], "bytes")
        self.assertEqual(body, b"3456")


class CreatorIdentityVerificationTests(TestCase):
    def setUp(self):
        self.private_dir = TemporaryDirectory()
        self.addCleanup(self.private_dir.cleanup)
        self.storages = []
        for model in (CreatorPayment, CreatorProfile):
            storage = model._meta.get_field("identity_document").storage
            old_location = storage._location
            old_cached_location = storage.__dict__.pop("location", None)
            storage._location = Path(self.private_dir.name)
            self.storages.append((storage, old_location, old_cached_location))
        self.addCleanup(self._restore_private_storage)

    def _restore_private_storage(self):
        for storage, old_location, old_cached_location in self.storages:
            storage._location = old_location
            storage.__dict__.pop("location", None)
            if old_cached_location is not None:
                storage.__dict__["location"] = old_cached_location

    def _identity_upload(self):
        return SimpleUploadedFile("national-id.pdf", b"%PDF-1.7\nprivate id", content_type="application/pdf")

    def test_registration_requires_country_and_private_national_id(self):
        owner = get_user_model().objects.create_user(username="new-creator", password="test-pass-123")
        self.client.force_login(owner)

        missing_document = self.client.post("/api/studio/register/", {
            "artist_name": "New Creator",
            "country": "Uganda",
            "method": "card",
            "payout_number": "",
        })
        self.assertEqual(missing_document.status_code, 400)
        self.assertIn("national ID", missing_document.json()["error"])
        self.assertFalse(CreatorProfile.objects.filter(user=owner).exists())

        with patch("api.views.flutterwave_configured", return_value=True), patch(
            "api.views.start_flutterwave_creator_checkout",
            return_value="https://checkout.example/card",
        ):
            response = self.client.post("/api/studio/register/", {
                "artist_name": "New Creator",
                "country": "Uganda",
                "method": "card",
                "payout_number": "",
                "identity_document": self._identity_upload(),
            })
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["checkout_url"], "https://checkout.example/card")
        payment = CreatorPayment.objects.get(user=owner)
        self.assertEqual(payment.status, CreatorPayment.Status.PENDING)
        self.assertFalse(CreatorProfile.objects.filter(user=owner).exists())

        with patch("api.views.verify_flutterwave_transaction", return_value={
            "status": "successful",
            "tx_ref": payment.reference,
            "currency": "UGX",
            "amount": payment.amount_ugx,
            "id": "flutterwave-transaction",
        }):
            confirmed = self.client.post(
                f"/api/studio/register/status/{payment.reference}/",
                data=json.dumps({"transaction_id": "flutterwave-transaction"}),
                content_type="application/json",
            )
        self.assertEqual(confirmed.status_code, 200)
        self.assertEqual(confirmed.json()["status"], CreatorPayment.Status.SUCCEEDED)
        profile = CreatorProfile.objects.get(user=owner)
        self.assertEqual(profile.identity_status, CreatorProfile.IdentityStatus.PENDING)
        self.assertTrue(Path(profile.identity_document.path).is_file())
        with self.assertRaises(Http404):
            media_file(RequestFactory().get(f"/media/{profile.identity_document.name}"), profile.identity_document.name)

    def test_mobile_money_registration_confirms_after_provider_status_check(self):
        owner = get_user_model().objects.create_user(username="mobile-creator", password="test-pass-123")
        self.client.force_login(owner)
        with patch("api.views.iotec_configured", return_value=True), patch(
            "api.views.start_iotec_creator_collection",
            return_value={"request_id": "iotec-request", "message": "Approve the prompt."},
        ):
            response = self.client.post("/api/studio/register/", {
                "artist_name": "Mobile Creator",
                "country": "Uganda",
                "method": "mtn_momo",
                "payout_number": "0770123456",
                "identity_document": self._identity_upload(),
            })
        self.assertEqual(response.status_code, 201)
        payment = CreatorPayment.objects.get(user=owner)
        self.assertEqual(payment.status, CreatorPayment.Status.PENDING)
        self.assertFalse(CreatorProfile.objects.filter(user=owner).exists())

        with patch("api.views.check_iotec_collection", return_value={
            "status": "Success",
            "externalId": payment.reference,
            "currency": "UGX",
            "amount": payment.amount_ugx,
            "id": "iotec-transaction",
        }):
            confirmed = self.client.post(f"/api/studio/register/status/{payment.reference}/")
        self.assertEqual(confirmed.status_code, 200)
        self.assertEqual(confirmed.json()["status"], CreatorPayment.Status.SUCCEEDED)
        self.assertTrue(CreatorProfile.objects.filter(user=owner, artist_name="Mobile Creator").exists())
        subscription = AccountSubscription.objects.get(user=owner)
        self.assertEqual(subscription.plan_name, "Premium Individual")
        self.assertGreater(subscription.expires_at, timezone.now() + timedelta(days=179))

    def test_iotec_test_currency_is_only_accepted_for_mock_wallet(self):
        self.assertTrue(iotec_currency_matches({
            "currency": "ITX",
            "vendor": "Mock",
            "wallet": {"name": "TEST WALLET"},
        }, "UGX"))
        self.assertFalse(iotec_currency_matches({
            "currency": "ITX",
            "vendor": "MTN",
            "wallet": {"name": "PRODUCTION WALLET"},
        }, "UGX"))

    def test_creator_professional_profile_and_record_label_are_saved_and_admin_editable(self):
        owner = get_user_model().objects.create_user(username="professional-creator", password="test-pass-123")
        payment = CreatorPayment.objects.create(
            user=owner,
            method=CreatorPayment.Method.MTN,
            amount_ugx=30000,
            reference="PROFESSIONAL-CREATOR",
        )
        profile = CreatorProfile.objects.create(
            user=owner,
            payment=payment,
            artist_name="Professional Creator",
            status=CreatorProfile.Status.ACTIVE,
            identity_status=CreatorProfile.IdentityStatus.APPROVED,
        )
        self.client.force_login(owner)
        updated = self.client.post(
            "/api/studio/profile/",
            data=json.dumps({
                "fullName": "Jane Doe",
                "contactEmail": "jane@example.com",
                "phone": "0770123456",
                "address": "12 Main Street",
                "city": "Kampala",
                "postalCode": "10001",
                "taxId": "TIN-123",
            }),
            content_type="application/json",
        )
        self.assertEqual(updated.status_code, 200)
        profile.refresh_from_db()
        self.assertEqual(profile.full_name, "Jane Doe")
        self.assertEqual(profile.contact_email, "jane@example.com")

        label = self.client.post(
            "/api/studio/label/",
            data=json.dumps({
                "name": "Doe Records",
                "legalName": "Doe Records Limited",
                "country": "Uganda",
                "email": "label@example.com",
                "phone": "0770123456",
                "website": "https://example.com",
                "description": "Independent record label.",
                "active": True,
            }),
            content_type="application/json",
        )
        self.assertEqual(label.status_code, 200)
        self.assertEqual(label.json()["label"]["name"], "Doe Records")
        self.assertTrue(CreatorRecordLabel.objects.filter(creator=profile, name="Doe Records").exists())

        session = self.client.session
        session["scooobi_admin_active"] = True
        session.save()
        with patch("api.views._is_configured_superadmin", return_value=True):
            admin_update = self.client.post(
                f"/api/admin/creators/{profile.pk}/profile/",
                data=json.dumps({
                    "fullName": "Jane Admin Doe",
                    "labelName": "Doe Records Admin",
                    "labelActive": True,
                }),
                content_type="application/json",
            )
        self.assertEqual(admin_update.status_code, 200)
        profile.refresh_from_db()
        self.assertEqual(profile.full_name, "Jane Admin Doe")
        self.assertEqual(profile.record_label.name, "Doe Records Admin")

    def test_provider_http_error_returns_safe_provider_message(self):
        error = urllib.error.HTTPError(
            "https://pay.iotec.io/api/collections/collect",
            400,
            "Bad Request",
            {},
            BytesIO(b'{"code":"BadRequest","message":"Using real number on test wallet"}'),
        )
        with patch("api.payments.urllib.request.urlopen", side_effect=error):
            with self.assertRaisesRegex(PaymentProviderError, "Using real number on test wallet"):
                _request("https://pay.iotec.io/api/collections/collect", "POST", body={})

    def test_existing_creator_can_submit_id_and_admin_only_can_review_it(self):
        owner = get_user_model().objects.create_user(username="existing-creator", password="test-pass-123")
        payment = CreatorPayment.objects.create(
            user=owner,
            method=CreatorPayment.Method.MTN,
            amount_ugx=50000,
            reference="CREATOR-IDENTITY-TEST",
        )
        profile = CreatorProfile.objects.create(user=owner, payment=payment, artist_name="Existing Creator")
        self.client.force_login(owner)

        snapshot = self.client.get("/api/studio/me/")
        self.assertEqual(snapshot.json()["creator"]["identityStatus"], CreatorProfile.IdentityStatus.REQUIRED)

        submitted = self.client.post("/api/studio/identity/", {"identity_document": self._identity_upload()})
        self.assertEqual(submitted.status_code, 200)
        profile.refresh_from_db()
        self.assertEqual(profile.identity_status, CreatorProfile.IdentityStatus.PENDING)
        document_path = Path(profile.identity_document.path)

        session = self.client.session
        session["scooobi_admin_active"] = True
        session.save()
        with patch("api.views._is_configured_superadmin", return_value=True):
            document = self.client.get(f"/api/admin/creators/{profile.pk}/identity-document/")
            self.assertEqual(document.status_code, 200)
            self.assertEqual(b"".join(document.streaming_content), b"%PDF-1.7\nprivate id")
            reviewed = self.client.post(
                f"/api/admin/creators/{profile.pk}/identity-review/",
                data=json.dumps({"status": "approved"}),
                content_type="application/json",
            )
        self.assertEqual(reviewed.status_code, 200)
        profile.refresh_from_db()
        self.assertEqual(profile.identity_status, CreatorProfile.IdentityStatus.APPROVED)
        self.assertFalse(document_path.exists())
        self.assertFalse(profile.identity_document)

    def test_invalid_ranges_return_416(self):
        with TemporaryDirectory() as media_root:
            video_path = Path(media_root) / "sample.mp4"
            video_path.write_bytes(b"0123456789")
            request = RequestFactory().get("/media/sample.mp4", HTTP_RANGE="bytes=10-")
            with override_settings(MEDIA_ROOT=media_root):
                response = media_file(request, "sample.mp4")
        self.assertEqual(response.status_code, 416)
        self.assertEqual(response["Content-Range"], "bytes */10")

    def test_media_path_cannot_escape_media_root(self):
        with TemporaryDirectory() as temp_root:
            base = Path(temp_root)
            media_root = base / "media"
            media_root.mkdir()
            (base / "outside.txt").write_text("private")
            request = RequestFactory().get("/media/../outside.txt")
            with override_settings(MEDIA_ROOT=media_root):
                with self.assertRaises(Http404):
                    media_file(request, "../outside.txt")


@override_settings(SUPERADMIN_EMAIL="admin@example.com")
class AdminLiveCatalogTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.admin = user_model.objects.create_superuser(
            username="live-admin",
            email="admin@example.com",
            password="test-pass-123",
        )
        self.client.force_login(self.admin)
        session = self.client.session
        session["scooobi_admin_active"] = True
        session.save()
        auth_check = patch("api.views._is_configured_superadmin", return_value=True)
        auth_check.start()
        self.addCleanup(auth_check.stop)

    def _creator(self, name, identity_status=CreatorProfile.IdentityStatus.APPROVED):
        user = get_user_model().objects.create_user(username=name.lower().replace(" ", "-"), email=f"{name.lower().replace(' ', '-')}@example.com")
        payment = CreatorPayment.objects.create(
            user=user,
            method=CreatorPayment.Method.MTN,
            amount_ugx=50000,
            reference=f"ADMIN-{user.pk}",
        )
        return CreatorProfile.objects.create(
            user=user,
            payment=payment,
            artist_name=name,
            country="Uganda",
            identity_status=identity_status,
            status=CreatorProfile.Status.REVIEW if identity_status != CreatorProfile.IdentityStatus.APPROVED else CreatorProfile.Status.ACTIVE,
        )

    def _pending_review_song(self, creator, duration=125):
        song = StudioSong.objects.create(
            creator=creator,
            title="Review-ready release",
            genre="Afrobeats",
            language="Luganda",
            audio_file="music/audio/review-ready.mp3",
            audio_duration=duration,
            rights_confirmed=True,
            review_status=StudioSong.Review.PENDING,
            requested_visibility=StudioSong.Visibility.PUBLIC,
            submitted_at=timezone.now(),
        )
        agreement = StudioSplitAgreement.objects.create(
            song=song,
            proposed_by=creator,
            version=1,
            status=StudioSplitAgreement.Status.ACTIVE,
            effective_from=timezone.localdate(),
        )
        StudioSplitShare.objects.create(
            agreement=agreement,
            recipient=creator,
            name=creator.artist_name,
            email=creator.user.email,
            role="Performer",
            percentage="100.00",
            accepted_at=timezone.now(),
        )
        return song

    def test_admin_song_endpoints_return_actual_media_lyrics_and_activity(self):
        creator = self._creator("Live Artist")
        song = StudioSong.objects.create(
            creator=creator,
            title="Actual release",
            genre="Afrobeats",
            language="Luganda",
            audio_file="music/audio/actual.mp3",
            video_file="music/video/actual.mp4",
            audio_duration=125,
            video_duration=120,
            video_offset=0.35,
            aligned=True,
            lyrics=[{"time": 0, "text": "Actual lyric line"}],
            review_status=StudioSong.Review.APPROVED,
            visibility=StudioSong.Visibility.PUBLIC,
        )
        listener = get_user_model().objects.create_user(username="listener", password="test-pass-123")
        CountedStream.objects.create(song=song, listener_key=f"user:{listener.pk}", day=timezone.localdate())
        SongMetric.objects.create(song=song, day=timezone.localdate(), likes=4)
        CreatorFollow.objects.create(user=listener, creator=creator)
        ListenerLibraryActivity.objects.create(
            user=listener,
            kind=ListenerLibraryActivity.Kind.VIDEO_PLAY,
            song=song,
            play_count=2,
        )
        PlatformActivity.objects.create(
            actor_label="Admin",
            kind="admin.release_reviewed",
            target_type="StudioSong",
            target_id=str(song.pk),
            target_label=song.title,
            description="Admin approved Actual release",
        )

        listing = self.client.get("/api/admin/songs/")
        detail = self.client.get(f"/api/admin/songs/{song.pk}/")
        creators = self.client.get("/api/admin/creator-data/")
        users = self.client.get("/api/admin/users/")

        self.assertEqual(listing.status_code, 200)
        self.assertEqual(detail.status_code, 200)
        record = listing.json()["songs"][0]
        self.assertEqual(record["id"], str(song.pk))
        self.assertEqual(record["lyrics"], [{"time": 0, "text": "Actual lyric line"}])
        self.assertEqual(record["videoPlays"], 2)
        self.assertEqual(record["offset"], 0.35)
        self.assertEqual(detail.json()["song"]["audioId"], "/media/music/audio/actual.mp3")
        listener_record = next(item for item in users.json()["users"] if item["id"] == listener.pk)
        self.assertEqual(listener_record["streams"], 1)
        self.assertEqual(listener_record["country"], "")
        artist = next(item for item in creators.json()["creators"] if item["id"] == creator.pk)
        self.assertEqual(artist["streams"], 1)
        self.assertEqual(artist["followers"], 1)
        self.assertEqual(artist["songs"], 1)
        activity = next(item for item in creators.json()["activities"] if item["targetId"] == str(song.pk))
        self.assertEqual(activity["targetType"], "StudioSong")

    def test_admin_release_review_includes_readiness_and_rights_history(self):
        creator = self._creator("Review Artist")
        song = self._pending_review_song(creator, duration=0)
        song.credits = [{"name": "Writer One", "role": "Composer"}]
        song.lyrics = [{"time": 0, "text": "Submitted lyric"}]
        song.save(update_fields=("credits", "lyrics"))

        detail = self.client.get(f"/api/admin/songs/{song.pk}/").json()["song"]
        response = self.client.post(
            f"/api/admin/songs/{song.pk}/review/",
            data=json.dumps({"decision": "approve"}),
            content_type="application/json",
        )

        self.assertEqual(detail["credits"], song.credits)
        self.assertEqual(detail["lyrics"], song.lyrics)
        self.assertEqual(detail["splitAgreementHistory"][0]["percentageTotal"], 100)
        self.assertEqual(detail["splitAgreementHistory"][0]["shares"][0]["acceptedAt"] is not None, True)
        self.assertIsNotNone(detail["submittedAt"])
        self.assertIn("The audio duration is missing.", detail["reviewIssues"])
        self.assertEqual(response.status_code, 400)
        self.assertIn("The audio duration is missing.", response.json()["checks"])
        song.refresh_from_db()
        self.assertEqual(song.review_status, StudioSong.Review.PENDING)
        self.assertIsNone(song.reviewed_at)

        missing_reason = self.client.post(
            f"/api/admin/songs/{song.pk}/review/",
            data=json.dumps({"decision": "reject"}),
            content_type="application/json",
        )
        self.assertEqual(missing_reason.status_code, 400)
        rejected = self.client.post(
            f"/api/admin/songs/{song.pk}/review/",
            data=json.dumps({"decision": "reject", "note": "Please upload a complete audio file."}),
            content_type="application/json",
        )
        self.assertEqual(rejected.status_code, 200)
        song.refresh_from_db()
        self.assertEqual(song.review_status, StudioSong.Review.REJECTED)
        self.assertIsNotNone(song.reviewed_at)

    def test_future_effective_solo_split_does_not_block_admin_readiness(self):
        creator = self._creator("Solo Review Artist")
        song = self._pending_review_song(creator)
        agreement = StudioSplitAgreement.objects.get(song=song)
        agreement.effective_from = timezone.localdate() + timedelta(days=1)
        agreement.save(update_fields=("effective_from",))

        detail = self.client.get(f"/api/admin/songs/{song.pk}/")
        approved = self.client.post(
            f"/api/admin/songs/{song.pk}/review/",
            data=json.dumps({"decision": "approve"}),
            content_type="application/json",
        )

        self.assertEqual(detail.status_code, 200)
        issues = detail.json()["song"]["reviewIssues"]
        self.assertFalse(any("split agreement" in issue for issue in issues))
        self.assertEqual(approved.status_code, 200, approved.content)

    def test_admin_approval_publishes_only_a_ready_pending_release(self):
        creator = self._creator("Ready Artist")
        song = self._pending_review_song(creator)

        response = self.client.post(
            f"/api/admin/songs/{song.pk}/review/",
            data=json.dumps({"decision": "approve"}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        song.refresh_from_db()
        self.assertEqual(song.review_status, StudioSong.Review.APPROVED)
        self.assertEqual(song.visibility, StudioSong.Visibility.PUBLIC)
        self.assertIsNotNone(song.reviewed_at)

    def test_creator_song_count_excludes_video_only_releases(self):
        creator = self._creator("Mixed Media Artist")
        StudioSong.objects.create(
            creator=creator,
            title="Audio release",
            audio_file="music/audio/audio-release.mp3",
            media_type=StudioSong.MediaType.AUDIO,
        )
        StudioSong.objects.create(
            creator=creator,
            title="Video only release",
            video_file="music/video/video-only.mp4",
            media_type=StudioSong.MediaType.VIDEO,
        )

        response = self.client.get("/api/admin/creator-data/")
        artist = next(item for item in response.json()["creators"] if item["id"] == creator.pk)

        self.assertEqual(artist["songs"], 1)

    def test_creator_activation_requires_approved_identity(self):
        creator = self._creator("Pending Artist", CreatorProfile.IdentityStatus.PENDING)
        response = self.client.post(
            f"/api/admin/creators/{creator.pk}/status/",
            data=json.dumps({"status": CreatorProfile.Status.ACTIVE}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 400)
        creator.refresh_from_db()
        self.assertEqual(creator.status, CreatorProfile.Status.REVIEW)

    def test_payout_payment_requires_a_reference_and_valid_status_transition(self):
        creator = self._creator("Payout Artist")
        payout = CreatorPayoutRequest.objects.create(
            creator=creator,
            amount_ugx=25000,
            payout_number="+256700000000",
        )

        paid_before_approval = self.client.post(
            f"/api/admin/payouts/{payout.pk}/status/",
            data=json.dumps({"status": CreatorPayoutRequest.Status.PAID, "note": "TX-123"}),
            content_type="application/json",
        )
        self.assertEqual(paid_before_approval.status_code, 400)
        payout.refresh_from_db()
        self.assertEqual(payout.status, CreatorPayoutRequest.Status.PENDING)

        approved = self.client.post(
            f"/api/admin/payouts/{payout.pk}/status/",
            data=json.dumps({"status": CreatorPayoutRequest.Status.APPROVED}),
            content_type="application/json",
        )
        self.assertEqual(approved.status_code, 200)

        missing_reference = self.client.post(
            f"/api/admin/payouts/{payout.pk}/status/",
            data=json.dumps({"status": CreatorPayoutRequest.Status.PAID}),
            content_type="application/json",
        )
        self.assertEqual(missing_reference.status_code, 400)
        payout.refresh_from_db()
        self.assertEqual(payout.status, CreatorPayoutRequest.Status.APPROVED)

        recorded = self.client.post(
            f"/api/admin/payouts/{payout.pk}/status/",
            data=json.dumps({"status": CreatorPayoutRequest.Status.PAID, "note": "TX-123"}),
            content_type="application/json",
        )
        self.assertEqual(recorded.status_code, 200)
        payout.refresh_from_db()
        self.assertEqual(payout.status, CreatorPayoutRequest.Status.PAID)
        self.assertEqual(payout.review_note, "TX-123")
        self.assertIsNotNone(payout.processed_at)

    def test_financial_platform_settings_changes_require_and_record_a_reason(self):
        settings = PlatformSettings.current()
        original_fee = settings.registration_fee_ugx
        missing_reason = self.client.post(
            "/api/admin/platform-settings/",
            data=json.dumps({"registration_fee_ugx": original_fee + 1000}),
            content_type="application/json",
        )
        self.assertEqual(missing_reason.status_code, 400)
        settings.refresh_from_db()
        self.assertEqual(settings.registration_fee_ugx, original_fee)

        reason = "Approved annual fee review"
        saved = self.client.post(
            "/api/admin/platform-settings/",
            data=json.dumps({"registration_fee_ugx": original_fee + 1000, "audit_reason": reason}),
            content_type="application/json",
        )
        self.assertEqual(saved.status_code, 200)
        activity = PlatformActivity.objects.filter(kind="admin.platform_settings").latest("created_at")
        self.assertEqual(activity.metadata["reason"], reason)
        self.assertEqual(activity.metadata["changes"][0]["field"], "registration_fee_ugx")

        missing_maintenance_reason = self.client.post(
            "/api/admin/platform-settings/",
            data=json.dumps({"extra_config": {"maintenance": True}}),
            content_type="application/json",
        )
        self.assertEqual(missing_maintenance_reason.status_code, 400)
        settings.refresh_from_db()
        self.assertFalse(settings.extra_config.get("maintenance", False))

        maintenance_reason = "Scheduled maintenance window"
        maintenance_saved = self.client.post(
            "/api/admin/platform-settings/",
            data=json.dumps({"extra_config": {"maintenance": True}, "audit_reason": maintenance_reason}),
            content_type="application/json",
        )
        self.assertEqual(maintenance_saved.status_code, 200)
        activity = PlatformActivity.objects.filter(kind="admin.platform_settings").latest("created_at")
        self.assertEqual(activity.metadata["reason"], maintenance_reason)

    def test_admin_catalog_endpoints_require_an_active_admin_session(self):
        self.client.logout()

        response = self.client.get("/api/admin/songs/")

        self.assertEqual(response.status_code, 401)


class PremiumEntitlementsAndAdsTests(TestCase):
    def test_individual_plan_has_video_access(self):
        plan = SubscriptionPlan.objects.get(code="individual")

        self.assertTrue(plan.entitlements["videos"])
        self.assertIn("Music videos", plan.features)

    def test_free_account_has_no_video_access_but_student_does(self):
        listener = get_user_model().objects.create_user(username="free-listener", password="test-pass-123")
        self.client.force_login(listener)

        account = self.client.get("/api/account/")

        self.assertEqual(account.status_code, 200)
        self.assertFalse(account.json()["entitlements"]["videos"])
        self.assertFalse(account.json()["entitlements"]["adFree"])

        student = SubscriptionPlan.objects.get(code="student")
        self.assertTrue(student.entitlements["videos"])
        self.assertIn("Music videos", student.features)

    def test_existing_creator_account_snapshot_grants_premium(self):
        creator = get_user_model().objects.create_user(username="existing-creator", password="test-pass-123")
        payment = CreatorPayment.objects.create(
            user=creator,
            method=CreatorPayment.Method.MTN,
            amount_ugx=30000,
            reference="EXISTING-CREATOR",
        )
        CreatorProfile.objects.create(
            user=creator,
            payment=payment,
            artist_name="Existing Creator",
            status=CreatorProfile.Status.ACTIVE,
            identity_status=CreatorProfile.IdentityStatus.APPROVED,
        )
        self.client.force_login(creator)

        response = self.client.get("/api/account/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["creator_status"], "active")
        self.assertEqual(response.json()["plan"], "Premium Individual")
        self.assertGreater(
            datetime.fromisoformat(response.json()["plan_expires_at"].replace("Z", "+00:00")),
            timezone.now() + timedelta(days=179),
        )

    def test_iotec_checkout_and_status_confirm_subscription(self):
        listener = get_user_model().objects.create_user(username="mobile-listener", password="test-pass-123")
        self.client.force_login(listener)
        with patch("api.views.iotec_configured", return_value=True), patch(
            "api.views.start_iotec_collection",
            return_value={"request_id": "iotec-request", "message": "Approve the prompt."},
        ):
            started = self.client.post("/api/billing/checkout/", data=json.dumps({
                "plan": "student",
                "country": "UG",
                "provider": "iotec",
                "phone": "0770123456",
            }), content_type="application/json")
        self.assertEqual(started.status_code, 201)
        payment = SubscriptionPayment.objects.get(reference=started.json()["reference"])
        self.assertEqual(payment.payer_phone, "0770123456")

        with patch("api.views.check_iotec_collection", return_value={
            "status": "Success",
            "externalId": payment.reference,
            "currency": "UGX",
            "amount": payment.amount,
            "id": "iotec-transaction",
        }):
            confirmed = self.client.post(f"/api/billing/payments/{payment.reference}/status/")
        self.assertEqual(confirmed.status_code, 200)
        self.assertEqual(confirmed.json()["status"], SubscriptionPayment.Status.SUCCESS)
        self.assertEqual(confirmed.json()["plan"], "Premium Student")
        self.assertTrue(confirmed.json()["entitlements"]["adFree"])

    def test_billing_plans_expose_server_managed_entitlements(self):
        plan = SubscriptionPlan.objects.get(code="duo")
        plan.entitlements["videos"] = True
        plan.entitlements["accounts"] = 2
        plan.save(update_fields=["entitlements"])

        response = self.client.get("/api/billing/plans/")

        self.assertEqual(response.status_code, 200)
        duo = next(item for item in response.json()["plans"] if item["id"] == "duo")
        self.assertTrue(duo["entitlements"]["videos"])
        self.assertEqual(duo["entitlements"]["accounts"], 2)

    def test_active_ad_campaigns_are_returned_for_listener_playback(self):
        today = timezone.localdate()
        AdminManagedRecord.objects.create(
            category="ads",
            record_id="active-ad",
            data={
                "title": "Scooobi audio ad",
                "advertiser": "Example",
                "body": "Listen to this sponsor.",
                "audioUrl": "https://example.com/ad.mp3",
                "imageUrl": "",
                "destinationUrl": "https://example.com",
                "intervalTracks": 3,
                "status": "active",
                "start": today.isoformat(),
                "end": (today + timedelta(days=1)).isoformat(),
            },
        )

        response = self.client.get("/api/ads/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["campaigns"][0]["id"], "active-ad")
        self.assertEqual(response.json()["campaigns"][0]["intervalTracks"], 3)
