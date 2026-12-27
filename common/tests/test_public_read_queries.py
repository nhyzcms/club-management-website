"""公开内容序列化回归：结果集增加时 SQL 次数保持稳定。"""
from datetime import timedelta

from django.contrib.auth.models import User
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from activities.models import Activity, Exhibit
from attachments.models import Attachment
from common.models import ContentTarget
from common.targets import target_of
from news.models import News
from reviews.lifecycle import open_review
from reviews.visibility import list_status_of, with_review_status
from tutorials.models import Tutorial, TutorialFavorite


class PublicReadQueriesTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("reader", email="private@example.org")
        self.now = timezone.now()

    def read(self, path):
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        return len(queries), response.json()

    def add_item(self, kind, index, approved=True):
        title = f"{kind}-{index}"
        if kind == "news":
            item = News.objects.create(
                author=self.user, title=title, is_published=True, published_at=self.now,
            )
        else:
            item = Tutorial.objects.create(
                uploader=self.user, title=title, file="tutorials/demo.pdf",
                file_name="demo.pdf", file_type="document", file_size=100,
            )
        open_review(actor=self.user, force_publish=approved, **{kind: item})
        return item

    def check_list(self, kind, path, author):
        self.add_item(kind, 0, approved=False)
        self.add_item(kind, 1)
        self.read(path)
        small, _ = self.read(path)
        for i in range(2, 6):
            self.add_item(kind, i)
        self.read(path)
        large, data = self.read(path)
        rows = data["results"]
        self.assertCountEqual([r["title"] for r in rows], [f"{kind}-{i}" for i in range(1, 6)])
        for row in rows:
            self.assertEqual(row["review_status"], "approved")
            self.assertNotIn("email", row[author])
        # 中间件预热后可能少一次查询。只约束增加条目时不多查。
        self.assertLessEqual(large, small)

    def test_news_list(self):
        self.check_list("news", "/news/news/", "author")

    def test_tutorial_list(self):
        self.check_list("tutorial", "/tutorials/tutorials/", "uploader")

    def test_status_annotation_distinguishes_kinds_and_missing_reviews(self):
        news = self.add_item("news", 1, approved=False)
        tutorial = Tutorial.objects.create(
            pk=news.pk, uploader=self.user, title="same id", file="tutorials/demo.pdf",
            file_type="document", file_name="demo.pdf", file_size=100,
        )
        missing = News.objects.create(author=self.user, title="no review")
        open_review(tutorial=tutorial, actor=self.user, force_publish=True)
        items = with_review_status(News.objects.filter(pk__in=[news.pk, missing.pk]))
        with self.assertNumQueries(1):
            statuses = {item.pk: list_status_of(item) for item in items}
        self.assertEqual(statuses, {news.pk: "pending", missing.pk: None})

    def test_favorites(self):
        first, second = (self.add_item("tutorial", i) for i in range(2))
        TutorialFavorite.objects.create(user=self.user, tutorial=first)
        TutorialFavorite.objects.create(user=User.objects.create_user("second"), tutorial=second)
        self.client.force_login(self.user)
        rows = self.read("/tutorials/tutorials/")[1]["results"]
        self.assertEqual({r["id"]: (r["favorited"], r["favorite_count"]) for r in rows},
                         {first.pk: (True, 1), second.pk: (False, 1)})

    def attach(self, exhibit, name):
        return Attachment.objects.create(
            target=target_of(exhibit), uploaded_by=self.user, file=f"attachments/{name}",
            file_type="image", file_name=name, file_size=100,
        )

    def test_exhibition(self):
        activity = Activity.objects.create(
            creator=self.user, title="Gallery", type="exhibition", audience="public",
            status="open", start_at=self.now - timedelta(days=1),
            end_at=self.now + timedelta(days=1),
        )
        open_review(actor=self.user, activity=activity, force_publish=True)
        path = f"/activities/activities/{activity.pk}/"
        first = Exhibit.objects.create(activity=activity, title="first")
        old = self.attach(first, "old.jpg")
        Attachment.objects.filter(pk=old.pk).update(uploaded_at=self.now - timedelta(days=1))
        new = self.attach(first, "new.jpg")
        self.read(path)
        small, _ = self.read(path)
        empty = Exhibit.objects.create(activity=activity, title="empty")
        for i in range(4):
            self.attach(Exhibit.objects.create(activity=activity, title=str(i)), f"{i}.jpg")
        large, data = self.read(path)
        files = {row["title"]: row["files"] for row in data["exhibits"]}
        self.assertEqual(files["empty"], [])
        self.assertEqual([f["id"] for f in files["first"]], [new.pk, old.pk])
        for i in range(4):
            self.assertEqual([f["file_name"] for f in files[str(i)]], [f"{i}.jpg"])
        self.assertNotIn("email", files["first"][0]["uploaded_by"])
        self.assertTrue(files["first"][0]["file_url"].endswith(f"/attachments/{new.pk}/file/"))
        self.assertFalse(ContentTarget.objects.filter(kind="exhibit", object_id=empty.pk).exists())
        self.assertLessEqual(large, small)
