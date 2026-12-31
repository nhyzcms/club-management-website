from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from about.models import AboutPage
from announcements.models import Announcement
from common.testing import set_policy
from common.throttles import PublicReadThrottle
from news.views import NEWS_OVERVIEW_CACHE_KEY
from tasks.models import Task


class PublicCacheTests(TestCase):
    varied_urls = ("/activities/activities/", "/events/song/portal/", "/announcements/active/")

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.client = APIClient()

    def test_revalidate_rendered_json(self):
        for url in ("/site-policy/", "/about/overview/", "/news/news/overview/",
                    "/news/news/feed/?limit=6", *self.varied_urls):
            with self.subTest(url=url):
                first = self.client.get(url)
                self.assertEqual(first.status_code, 200)
                self.assertEqual(first["Cache-Control"], "private, no-cache")
                tag = first["ETag"]
                second = self.client.get(url, HTTP_IF_NONE_MATCH=f'"old", W/{tag}')
                self.assertEqual(second.status_code, 304)
                self.assertEqual(second.content, b"")
                for header in ("ETag", "Vary", "Cache-Control"):
                    self.assertEqual(second[header], first[header])
                self.assertIn("cookie", second["Vary"].lower())
                self.assertEqual(self.client.head(url, HTTP_IF_NONE_MATCH=tag).status_code, 304)
                self.assertEqual(self.client.get(url, HTTP_IF_NONE_MATCH='"old"').status_code, 200)

    def test_personalized_reads_never_reuse_anonymous_validators(self):
        member = get_user_model().objects.create_user(username="member")
        for url in self.varied_urls:
            with self.subTest(url=url):
                self.client.force_authenticate(None)
                tag = self.client.get(url)["ETag"]
                self.client.force_authenticate(member)
                response = self.client.get(url, HTTP_IF_NONE_MATCH=tag)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response["Cache-Control"], "private, no-store")
                self.assertNotIn("ETag", response)

    def test_archiving_announcement_changes_anonymous_representation_immediately(self):
        url = "/announcements/active/"
        announcement = Announcement.objects.create(
            title="公告", summary="公开正文", status=Announcement.STATUS_PUBLISHED,
            published_at=timezone.now(),
        )
        before = self.client.get(url)
        self.assertEqual(before.data["count"], 1)
        Announcement.objects.filter(pk=announcement.pk).update(status=Announcement.STATUS_ARCHIVED)
        response = self.client.get(url, HTTP_IF_NONE_MATCH=before["ETag"])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 0)

    def test_news_overview_warm_read_skips_both_public_count_queries(self):
        url = "/news/news/overview/"
        self.client.get(url)
        cache.delete(NEWS_OVERVIEW_CACHE_KEY)
        with CaptureQueriesContext(connection) as cold:
            first = self.client.get(url)
        with CaptureQueriesContext(connection) as warm:
            second = self.client.get(url, HTTP_IF_NONE_MATCH=first["ETag"])
        self.assertEqual(second.status_code, 304)
        for table in ('"accounts_memberidentity"', '"news_news"'):
            self.assertTrue(any("COUNT(" in query["sql"] and table in query["sql"] for query in cold))
            self.assertFalse(any("COUNT(" in query["sql"] and table in query["sql"] for query in warm))

    def test_conditional_request_still_issues_device_cookie(self):
        tag = self.client.get("/site-policy/")["ETag"]
        response = APIClient().get("/site-policy/", HTTP_IF_NONE_MATCH=tag)
        self.assertEqual(response.status_code, 304)
        self.assertIn("device_token", response.cookies)

    def test_policy_and_about_changes_are_visible_immediately(self):
        first = self.client.get("/site-policy/")
        set_policy(registration_enabled=not first.data["registration_enabled"])
        updated = self.client.get("/site-policy/", HTTP_IF_NONE_MATCH=first["ETag"])
        self.assertEqual(updated.status_code, 200)
        self.assertNotEqual(first["ETag"], updated["ETag"])
        url = "/about/overview/"
        tag = self.client.get(url)["ETag"]
        AboutPage.objects.filter(pk=1).update(intro="新简介")
        updated = self.client.get(url, HTTP_IF_NONE_MATCH=tag)
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.data["intro"], "新简介")
        self.assertNotEqual(tag, updated["ETag"])

    def test_login_bypasses_anonymous_feed_validator(self):
        url = "/news/news/feed/?limit=6"
        tag = self.client.get(url)["ETag"]
        member = get_user_model().objects.create_user(username="reader")
        Task.objects.create(title="成员任务", creator=member, status="in_progress")
        self.client.force_authenticate(member)
        response = self.client.get(url, HTTP_IF_NONE_MATCH=tag)
        self.assertEqual(response.status_code, 200)
        self.assertIn("task", {item["type"] for item in response.data["items"]})
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertNotIn("ETag", response)
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(url, HTTP_IF_NONE_MATCH=tag).status_code, 304)

    def test_throttle_and_permissions_still_apply(self):
        url = "/about/overview/"
        with patch.object(PublicReadThrottle, "RATE", "1/min"):
            tag = self.client.get(url)["ETag"]
            denied = self.client.get(url, HTTP_IF_NONE_MATCH=tag)
            self.assertEqual(denied.status_code, 429)
            self.assertNotIn("ETag", denied)
        denied = self.client.patch(url, {"intro": "x"}, format="json", HTTP_IF_NONE_MATCH=tag)
        self.assertIn(denied.status_code, (401, 403))
        self.assertNotIn("ETag", denied)

    def test_risk_block_takes_priority_over_a_matching_tag(self):
        url = "/about/overview/"
        tag = self.client.get(url)["ETag"]
        with (
            patch("accounts.risk.enabled", return_value=True),
            patch("accounts.risk.active_ban", return_value={"rule": "test"}),
            patch("accounts.risk.should_block", return_value=True),
        ):
            blocked = self.client.get(url, HTTP_IF_NONE_MATCH=tag)
        self.assertEqual(blocked.status_code, 403)
        self.assertEqual(blocked.json()["reason"], "risk_banned")
        self.assertNotIn("ETag", blocked)

    def test_version_and_session_routes_not_opted_in(self):
        for url in ("/version/", "/auth/me/"):
            with self.subTest(url=url):
                response = self.client.get(url, HTTP_IF_NONE_MATCH="*")
                self.assertNotEqual(response.status_code, 304)
                self.assertNotIn("ETag", response)
