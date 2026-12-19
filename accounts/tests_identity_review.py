"""人工通道审核 API（/auth/identity-reviews/）：HTTP 公共接口，不测内部结构。

Seams：
- ``GET /auth/identity-reviews/?status=``：审核员 200，他人 403；默认 pending；一用户一行
- ``POST .../{id}/approve|reject|disable/``：与 admin 动作同语义（mail / 会话吊销 / 政策门禁）
- ``GET /auth/me/``：``can_review_identity`` 能力投影
"""
from datetime import timedelta

from django.contrib.auth.models import Group, Permission, User
from django.contrib.sessions.models import Session
from django.core import mail
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase

from .testing import make_profile
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import AccountIdentity, IdentityProof, Profile, UserSession, Verification, is_verified
from common.testing import set_policy


PNG_BYTES = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489000000"
    "0d49444154789c6360606060000000050001a5f645400000000049454e44ae426082"
)

LIST = "/auth/identity-reviews/"
SUBMIT = "/auth/verification/manual/submit/"


def grant_review(user):
    user.user_permissions.add(Permission.objects.get(codename="can_review_identity"))
    return User.objects.get(pk=user.pk)




def _proof(name="p.png"):
    return SimpleUploadedFile(name, PNG_BYTES, content_type="image/png")


class IdentityReviewApiTest(TestCase):
    def setUp(self):
        cache.clear()
        self.reviewer = grant_review(User.objects.create_user(username="rev", password="p"))
        self.other = User.objects.create_user(username="other", password="p")
        self.target = User.objects.create_user(username="tgt", password="p", email="t@e.com")
        make_profile(user=self.target, real_name="李四", identity="student")
        self.v = Verification.objects.create(
            user=self.target, channel=Verification.CHANNEL_MANUAL,
            status=Verification.STATUS_PENDING,
        )
        self.p1 = IdentityProof.objects.create(user=self.target, file=_proof("a.png"))
        self.p2 = IdentityProof.objects.create(user=self.target, file=_proof("b.png"))
        self.client = APIClient()
        self.client.force_authenticate(self.reviewer)

    def tearDown(self):
        cache.clear()

    def test_reviewer_lists_pending(self):
        resp = self.client.get(LIST)
        self.assertEqual(resp.status_code, 200)
        rows = resp.data["results"]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["id"], self.v.pk)
        self.assertEqual(row["username"], "tgt")
        self.assertEqual(row["real_name"], "李四")
        self.assertEqual(row["identity"], "student")
        self.assertEqual(row["department"], "")
        self.assertEqual(row["status"], "pending")
        self.assertIsNone(row["verified_at"])
        self.assertIsNone(row["verified_by"])
        proof_ids = {p["id"] for p in row["proofs"]}
        self.assertEqual(proof_ids, {self.p1.pk, self.p2.pk})
        urls = {p["url"] for p in row["proofs"]}
        self.assertEqual(
            urls,
            {f"/auth/identity-proof/{self.p1.pk}/", f"/auth/identity-proof/{self.p2.pk}/"},
        )

    def test_teacher_department_in_list_row(self):
        # 教师部门（2026-11-07）：审核员在队列里能看到「教师 · 德育处」的原始值。
        # setUp 已给 target 建过 Profile（OneToOne 唯一），这里只改 AccountIdentity 行。
        AccountIdentity.objects.filter(user=self.target).update(
            identity="teacher", department="moral",
        )
        resp = self.client.get(LIST)
        self.assertEqual(resp.status_code, 200)
        row = resp.data["results"][0]
        self.assertEqual(row["identity"], "teacher")
        self.assertEqual(row["department"], "moral")

    def test_default_status_is_pending(self):
        Verification.objects.create(
            user=User.objects.create_user(username="ok", password="p"),
            channel=Verification.CHANNEL_MANUAL,
            status=Verification.STATUS_APPROVED,
        )
        resp = self.client.get(LIST)
        self.assertEqual([r["id"] for r in resp.data["results"]], [self.v.pk])

    def test_status_filter_approved(self):
        self.v.status = Verification.STATUS_APPROVED
        self.v.save(update_fields=["status"])
        resp = self.client.get(LIST + "?status=approved")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([r["id"] for r in resp.data["results"]], [self.v.pk])
        self.assertEqual(self.client.get(LIST).data["results"], [])

    def test_list_excludes_email_channel(self):
        email_user = User.objects.create_user(username="mail", password="p")
        email_v = Verification.objects.create(
            user=email_user, channel=Verification.CHANNEL_EMAIL,
            status=Verification.STATUS_PENDING, identifier="m@e.com",
        )
        ids = [r["id"] for r in self.client.get(LIST).data["results"]]
        self.assertNotIn(email_v.pk, ids)

    def test_other_user_forbidden(self):
        client = APIClient()
        client.force_authenticate(self.other)
        self.assertEqual(client.get(LIST).status_code, 403)
        self.assertEqual(
            client.post(f"{LIST}{self.v.pk}/approve/").status_code, 403,
        )

    def test_approve_sets_manual_approved_and_emails(self):
        resp = self.client.post(f"{LIST}{self.v.pk}/approve/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["status"], "approved")
        self.assertEqual(resp.data["verified_by"]["id"], self.reviewer.pk)
        self.assertIsNotNone(resp.data["verified_at"])
        self.v.refresh_from_db()
        self.assertEqual(self.v.status, Verification.STATUS_APPROVED)
        self.assertEqual(self.v.verified_by, self.reviewer)
        self.assertTrue(is_verified(self.target))
        from messaging.models import Notification

        n = Notification.objects.filter(
            recipient=self.target, category="review", event="identity_resolved",
        ).first()
        self.assertIsNotNone(n)
        self.assertEqual(n.payload.get("result"), "approved")

    def test_reject_sets_rejected_and_allows_resubmit(self):
        resp = self.client.post(f"{LIST}{self.v.pk}/reject/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["status"], "rejected")
        self.v.refresh_from_db()
        self.assertEqual(self.v.status, Verification.STATUS_REJECTED)
        self.assertFalse(is_verified(self.target))
        from messaging.models import Notification

        n = Notification.objects.filter(
            recipient=self.target, category="review", event="identity_resolved",
        ).first()
        self.assertIsNotNone(n)
        self.assertEqual(n.payload.get("result"), "rejected")

        submitter = APIClient()
        submitter.force_login(self.target)
        resubmit = submitter.post(
            SUBMIT,
            data={"real_name": "李四新", "identity": "student", "card_no": "A123",
                  "proof_files": _proof("c.png")},
        )
        self.assertEqual(resubmit.status_code, 200, resubmit.content)
        self.v.refresh_from_db()
        self.assertEqual(self.v.status, Verification.STATUS_PENDING)

    def test_disable_revokes_sessions(self):
        key = "x" * 40
        Session.objects.create(
            session_key=key, session_data="x",
            expire_date=timezone.now() + timedelta(days=1),
        )
        UserSession.objects.create(user=self.target, session_key=key)
        resp = self.client.post(f"{LIST}{self.v.pk}/disable/")
        self.assertEqual(resp.status_code, 200)
        self.target.refresh_from_db()
        self.assertFalse(self.target.is_active)
        self.assertFalse(Session.objects.filter(session_key=key).exists())
        self.assertIsNotNone(UserSession.objects.get(user=self.target, session_key=key).revoked_at)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("停用", mail.outbox[0].subject)


class IdentityReviewPolicyClosedTest(TestCase):
    def setUp(self):
        cache.clear()
        set_policy(verification_enabled=False)
        self.reviewer = grant_review(User.objects.create_user(username="rev", password="p"))
        self.target = User.objects.create_user(username="tgt", password="p", email="t@e.com")
        Profile.objects.create(user=self.target)
        self.v = Verification.objects.create(
            user=self.target, channel=Verification.CHANNEL_MANUAL,
            status=Verification.STATUS_PENDING,
        )
        self.client = APIClient()
        self.client.force_authenticate(self.reviewer)

    def tearDown(self):
        cache.clear()

    def test_approve_forbidden(self):
        resp = self.client.post(f"{LIST}{self.v.pk}/approve/")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.data["reason"], "verification_closed")
        self.v.refresh_from_db()
        self.assertEqual(self.v.status, Verification.STATUS_PENDING)
        self.assertEqual(len(mail.outbox), 0)

    def test_reject_forbidden(self):
        resp = self.client.post(f"{LIST}{self.v.pk}/reject/")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.data["reason"], "verification_closed")
        self.v.refresh_from_db()
        self.assertEqual(self.v.status, Verification.STATUS_PENDING)
        self.assertEqual(len(mail.outbox), 0)

    def test_disable_still_works(self):
        resp = self.client.post(f"{LIST}{self.v.pk}/disable/")
        self.assertEqual(resp.status_code, 200)
        self.target.refresh_from_db()
        self.assertFalse(self.target.is_active)


class IdentityReviewCapabilityTest(TestCase):
    def test_me_exposes_can_review_identity(self):
        user = grant_review(User.objects.create_user(username="rev", password="p"))
        client = APIClient()
        client.force_login(user)
        perms = client.get("/auth/me/").json()["user"]["permissions"]
        self.assertTrue(perms["can_review_identity"])

    def test_plain_user_capability_false(self):
        user = User.objects.create_user(username="plain", password="p")
        client = APIClient()
        client.force_login(user)
        perms = client.get("/auth/me/").json()["user"]["permissions"]
        self.assertFalse(perms["can_review_identity"])

    def test_president_group_can_list(self):
        user = User.objects.create_user(username="pres", password="p")
        user.groups.add(Group.objects.get(name="社长"))
        user = User.objects.get(pk=user.pk)
        client = APIClient()
        client.force_authenticate(user)
        self.assertEqual(client.get(LIST).status_code, 200)
        self.assertTrue(user.has_perm("accounts.can_review_identity"))


class IdentityReviewSelfApprovalTest(TestCase):
    """M-8 回归：审核员不能自批；不能停用超级管理员。"""

    def setUp(self):
        cache.clear()
        self.reviewer = grant_review(User.objects.create_user(username="selfrev", password="p"))
        self.client = APIClient()
        self.client.force_authenticate(self.reviewer)

    def tearDown(self):
        cache.clear()

    def _manual(self, user, status=Verification.STATUS_PENDING):
        return Verification.objects.create(
            user=user, channel=Verification.CHANNEL_MANUAL, status=status,
        )

    def test_cannot_approve_own_identity(self):
        own = self._manual(self.reviewer)
        resp = self.client.post(f"{LIST}{own.pk}/approve/")
        self.assertEqual(resp.status_code, 403)
        own.refresh_from_db()
        self.assertEqual(own.status, Verification.STATUS_PENDING)

    def test_cannot_reject_own_identity(self):
        own = self._manual(self.reviewer)
        resp = self.client.post(f"{LIST}{own.pk}/reject/")
        self.assertEqual(resp.status_code, 403)
        own.refresh_from_db()
        self.assertEqual(own.status, Verification.STATUS_PENDING)

    def test_cannot_disable_superuser(self):
        su = User.objects.create_superuser(username="rootuser", password="p")
        row = self._manual(su, status=Verification.STATUS_APPROVED)
        resp = self.client.post(f"{LIST}{row.pk}/disable/")
        self.assertEqual(resp.status_code, 403)
        su.refresh_from_db()
        self.assertTrue(su.is_active)


class IdentityReviewHistoryOrderTest(TestCase):
    """身份审核桌历史排序（2026-12-19）：已通过 / 已驳回按审核处理时间从新到旧。"""

    def setUp(self):
        cache.clear()
        self.reviewer = grant_review(User.objects.create_user(username="rev2", password="p"))
        self.client = APIClient()
        self.client.force_authenticate(self.reviewer)

    def tearDown(self):
        cache.clear()

    def _row(self, name, status, moderated_at=None, verified_at=None):
        user = User.objects.create_user(username=name, password="p")
        return Verification.objects.create(
            user=user, channel=Verification.CHANNEL_MANUAL, status=status,
            moderated_at=moderated_at, verified_at=verified_at,
        )

    def test_approved_history_newest_first(self):
        base = timezone.now() - timedelta(days=3)
        older = self._row("h1", Verification.STATUS_APPROVED, base, base)
        newest = self._row("h2", Verification.STATUS_APPROVED, base + timedelta(days=2),
                           base + timedelta(days=2))
        middle = self._row("h3", Verification.STATUS_APPROVED, base + timedelta(days=1),
                           base + timedelta(days=1))
        resp = self.client.get(LIST + "?status=approved&ordering=-moderated_at")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            [r["id"] for r in resp.data["results"]],
            [newest.pk, middle.pk, older.pk],
        )

    def test_rejected_history_newest_first_and_legacy_null_last(self):
        now = timezone.now()
        timed = self._row("hr1", Verification.STATUS_REJECTED, now)
        legacy_old = self._row("hr2", Verification.STATUS_REJECTED, None)
        legacy_new = self._row("hr3", Verification.STATUS_REJECTED, None)
        resp = self.client.get(LIST + "?status=rejected&ordering=-moderated_at")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            [r["id"] for r in resp.data["results"]],
            [timed.pk, legacy_new.pk, legacy_old.pk],
        )

    def test_pending_keeps_first_come_order(self):
        first = self._row("p1", Verification.STATUS_PENDING)
        second = self._row("p2", Verification.STATUS_PENDING)
        resp = self.client.get(LIST + "?ordering=pk")
        self.assertEqual([r["id"] for r in resp.data["results"]], [first.pk, second.pk])

    def test_approve_and_reject_record_moderated_at(self):
        a = self._row("m1", Verification.STATUS_PENDING)
        r = self._row("m2", Verification.STATUS_PENDING)
        self.client.post(f"{LIST}{a.pk}/approve/")
        self.client.post(f"{LIST}{r.pk}/reject/")
        a.refresh_from_db()
        r.refresh_from_db()
        self.assertIsNotNone(a.moderated_at)
        self.assertEqual(a.moderated_at, a.verified_at)
        self.assertIsNotNone(r.moderated_at)
        self.assertIsNone(r.verified_at)

    def test_resubmit_clears_moderated_at(self):
        row = self._row("m3", Verification.STATUS_REJECTED, timezone.now())
        submitter = APIClient()
        submitter.force_login(row.user)
        resp = submitter.post(
            SUBMIT,
            data={"real_name": "王五", "identity": "student", "card_no": "B456",
                  "proof_files": _proof("d.png")},
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        row.refresh_from_db()
        self.assertEqual(row.status, Verification.STATUS_PENDING)
        self.assertIsNone(row.moderated_at)
