"""附件读取鉴权（#437 / #439）。

口径：**附件继承其宿主的受众**。``file_url`` 不再返回 ``/media/attachments/…`` 直链，
改走 ``/attachments/<pk>/file/``，由 ``visibility.can_view`` 判定；这里逐父级覆盖
「谁能读、谁不能读」，并锁住两条不变量：

1. 不存在与无权**一律 404**——状态码不能当「某 id 是否存在」的探针。
2. 序列化出的 ``file_url`` 不再含 ``/media/``——否则修复等于没做。

字节由 nginx 的 ``internal`` location 发（X-Accel-Redirect），nginx 侧的行为不在
Django 测试范围；这里只锁 Django 交付的头部。
"""
from django.contrib.auth.models import User
from django.test import override_settings
from rest_framework.test import APIClient

from common.targets import target_of
from activities.models import Activity, Exhibit, Submission
from news.models import News
from reviews.models import Feedback, Review

from .models import Attachment
from .serializers import AttachmentSerializer
from .tests import _AttachmentTestCase, make_president, upload


class _FileAuthzBase(_AttachmentTestCase):
    def setUp(self):
        super().setUp()
        self.owner = User.objects.create_user(username="owner", password="x")
        self.outsider = User.objects.create_user(username="outsider", password="x")
        self.president = make_president(
            User.objects.create_user(username="pres", password="x")
        )
        self.member = User.objects.create_user(username="member", password="x")
        self.client = APIClient()

    def _attach(self, parent, user, name="a.pdf", content=b"data"):
        return Attachment.objects.create(
            target=target_of(parent),
            uploaded_by=user,
            file=upload(name, content, "application/pdf"),
            file_type="document",
            file_name=name,
            file_size=len(content),
        )

    def _get(self, attachment, user=None):
        if user is None:
            self.client.force_authenticate(None)
        else:
            self.client.force_authenticate(user)
        return self.client.get(f"/attachments/{attachment.pk}/file/")


class FeedbackAttachmentFileTest(_FileAuthzBase):
    """反馈证据：只有署名创建者与持 ``reviews.read_feedback`` 的人能读。"""

    def setUp(self):
        super().setUp()
        self.feedback = Feedback.objects.create(
            category="complaint", status="pending", title="f", creator=self.owner,
        )
        self.attachment = self._attach(self.feedback, self.owner)

    def test_creator_can_read(self):
        self.assertEqual(self._get(self.attachment, self.owner).status_code, 200)

    def test_anonymous_gets_404_not_forbidden(self):
        resp = self._get(self.attachment)
        # 404 而非 403：403 会告诉外面「这个 id 是存在的」。
        self.assertEqual(resp.status_code, 404)

    def test_outsider_gets_404(self):
        self.assertEqual(self._get(self.attachment, self.outsider).status_code, 404)

    def test_president_with_read_permission_can_read(self):
        self.assertEqual(self._get(self.attachment, self.president).status_code, 200)


class NewsAttachmentFileTest(_FileAuthzBase):
    """新闻附件随审核轴：已过审对匿名开放，待审只有作者/审核员能读。"""

    def _news(self, approved):
        news = News.objects.create(title="n", author=self.owner)
        Review.objects.create(
            target=target_of(news),
            status=Review.STATUS_APPROVED if approved else Review.STATUS_PENDING,
        )
        return news

    def test_approved_news_attachment_readable_by_anonymous(self):
        att = self._attach(self._news(approved=True), self.owner, name="b.pdf")
        self.assertEqual(self._get(att).status_code, 200)

    def test_pending_news_attachment_hidden_from_anonymous(self):
        att = self._attach(self._news(approved=False), self.owner, name="c.pdf")
        self.assertEqual(self._get(att).status_code, 404)

    def test_pending_news_attachment_readable_by_author(self):
        att = self._attach(self._news(approved=False), self.owner, name="d.pdf")
        self.assertEqual(self._get(att, self.owner).status_code, 200)

    def test_pending_news_attachment_hidden_from_outsider(self):
        att = self._attach(self._news(approved=False), self.owner, name="e.pdf")
        self.assertEqual(self._get(att, self.outsider).status_code, 404)


class ExhibitAttachmentFileTest(_FileAuthzBase):
    """展品跟随活动可见性：公开展示页的图片，匿名访客也要能读。"""

    def setUp(self):
        super().setUp()
        self.activity = Activity.objects.create(
            title="展", type="exhibition", status="open", creator=self.owner,
        )
        self.exhibit = Exhibit.objects.create(activity=self.activity, title="e")
        self.attachment = self._attach(self.exhibit, self.owner, name="f.jpg")

    def test_anonymous_can_read_public_exhibition_file(self):
        self.assertEqual(self._get(self.attachment).status_code, 200)


class SubmissionAttachmentFileTest(_FileAuthzBase):
    """征集作品：匿名拿不到；录用后对成员开放；未录用只有提交者与复审者能读。"""

    def setUp(self):
        super().setUp()
        self.activity = Activity.objects.create(
            title="征", type="collection", status="open", creator=self.owner,
            review_enabled=True,
        )

    def _sub(self, review_status):
        sub = Submission.objects.create(
            activity=self.activity, submitter=self.outsider,
            review_status=review_status,
        )
        return self._attach(sub, self.outsider, name="g.pdf")

    def test_anonymous_gets_404(self):
        self.assertEqual(self._get(self._sub("accepted")).status_code, 404)

    def test_submitter_can_read_own_pending(self):
        att = self._sub("pending")
        self.assertEqual(self._get(att, self.outsider).status_code, 200)

    def test_reviewer_can_read_pending(self):
        att = self._sub("pending")
        self.assertEqual(self._get(att, self.owner).status_code, 200)

    def test_accepted_is_readable_by_signed_in_member(self):
        att = self._sub("accepted")
        self.assertEqual(self._get(att, self.member).status_code, 200)

    def test_pending_is_hidden_from_other_members(self):
        att = self._sub("pending")
        self.assertEqual(self._get(att, self.member).status_code, 404)


class FileUrlShapeTest(_FileAuthzBase):

    def test_file_url_points_to_api_endpoint(self):
        news = News.objects.create(title="n", author=self.owner)
        att = self._attach(news, self.owner)
        data = AttachmentSerializer(att, context={"request": None}).data
        self.assertEqual(data["file_url"], f"/attachments/{att.pk}/file/")
        self.assertNotIn("/media/", data["file_url"])

    def test_missing_attachment_is_404(self):
        self.client.force_authenticate(self.owner)
        self.assertEqual(self.client.get("/attachments/999999/file/").status_code, 404)


class XAccelHeaderTest(_FileAuthzBase):
    """生产模式只回头部，字节交给 nginx；缓存与 Referer 头也在这一层兜住。"""

    def setUp(self):
        super().setUp()
        news = News.objects.create(title="n", author=self.owner)
        Review.objects.create(target=target_of(news), status=Review.STATUS_APPROVED)
        self.attachment = self._attach(news, self.owner, name="x.pdf")

    @override_settings(ATTACHMENT_X_ACCEL=True)
    def test_x_accel_redirect_and_cache_headers(self):
        resp = self._get(self.attachment, self.owner)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["X-Accel-Redirect"], f"/media/{self.attachment.file.name}")
        self.assertIn("no-store", resp["Cache-Control"])
        self.assertEqual(resp["Referrer-Policy"], "no-referrer")
        self.assertEqual(resp.content, b"")

    @override_settings(ATTACHMENT_X_ACCEL=False)
    def test_fallback_streams_file_without_nginx(self):
        resp = self._get(self.attachment, self.owner)
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("X-Accel-Redirect", resp)
        self.assertEqual(b"".join(resp.streaming_content), b"data")
