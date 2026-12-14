"""管理员更正用户身份（2026-12）。

覆盖：
- 权限门禁：持 ``accounts.manage_identity`` 且目标层级更低才可改；平级 / 上位 / 超管拒绝，
  无权限者即使能打开用户页也改不动；
- 身份变更必填原因，原因写入后台 History（LogEntry）；
- 离开「教师」自动清空所属部门；
- 站内信 + 邮件通知本人。
"""
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import Permission, User
from django.test import TestCase
from django.urls import reverse

from accounts.models import AccountIdentity, can_manage_identity_for
from accounts.testing import make_profile
from messaging.models import Notification


def _grant(user, *codenames):
    for codename in codenames:
        user.user_permissions.add(Permission.objects.get(codename=codename))
    return user


class CanManageIdentityForTest(TestCase):
    def test_requires_named_perm(self):
        staff = _grant(
            User.objects.create_user(username="s1", password="x", is_staff=True),
            "change_user", "change_accountidentity",
        )
        target = User.objects.create_user(username="t1", password="x")
        self.assertFalse(can_manage_identity_for(staff, target))

    def test_holder_can_change_lower_rank_only(self):
        holder = _grant(
            User.objects.create_user(username="holder", password="x", is_staff=True),
            "manage_identity",
        )
        plain = User.objects.create_user(username="plain", password="x")
        peer = User.objects.create_user(username="peer", password="x", is_staff=True)
        boss = User.objects.create_superuser(username="boss", email="b@example.com", password="x")

        self.assertTrue(can_manage_identity_for(holder, plain))
        self.assertFalse(can_manage_identity_for(holder, peer))
        self.assertFalse(can_manage_identity_for(holder, boss))
        # 普通管理员不能改自己（平级）
        self.assertFalse(can_manage_identity_for(holder, holder))

    def test_superuser_exempt_from_rank(self):
        """超管可改任何人的身份，包括自己和其他超管。"""
        boss = User.objects.create_superuser(username="sb1", email="sb1@example.com", password="x")
        boss2 = User.objects.create_superuser(username="sb2", email="sb2@example.com", password="x")
        peer = User.objects.create_user(username="sb_peer", password="x", is_staff=True)

        self.assertTrue(can_manage_identity_for(boss, boss))
        self.assertTrue(can_manage_identity_for(boss, boss2))
        self.assertTrue(can_manage_identity_for(boss, peer))

    def test_non_superuser_cannot_touch_superuser(self):
        """非超管（即便持 manage_identity）仍然改不了超管。"""
        staff = User.objects.create_user(username="plain_staff", password="x", is_staff=True)
        boss = User.objects.create_superuser(username="sb3", email="sb3@example.com", password="x")
        self.assertFalse(can_manage_identity_for(staff, boss))

    def test_anonymous_never(self):
        target = User.objects.create_user(username="t2", password="x")
        self.assertFalse(can_manage_identity_for(None, target))


class AdminIdentityChangeTest(TestCase):
    """后台「账户 → 实名资料」内联改身份。"""

    def setUp(self):
        self.admin = _grant(
            User.objects.create_user(username="id_admin", password="x", is_staff=True),
            "change_user", "change_accountidentity", "manage_identity",
        )
        self.target = User.objects.create_user(
            username="id_target", password="x", email="target@example.com",
        )
        make_profile(
            user=self.target, real_name="张三", identity="teacher", department="moral",
        )
        self.client.force_login(self.admin)

    def _data(self, identity, reason, **overrides):
        identity_row = AccountIdentity.objects.get(user=self.target)
        data = {
            "username": self.target.username,
            "email": self.target.email,
            "first_name": "",
            "last_name": "",
            "is_active": "on",
            "date_joined_0": "2026-01-01",
            "date_joined_1": "00:00:00",
            "profile-TOTAL_FORMS": "0",
            "profile-INITIAL_FORMS": "0",
            "profile-MIN_NUM_FORMS": "0",
            "profile-MAX_NUM_FORMS": "1",
            "lifecycle-TOTAL_FORMS": "0",
            "lifecycle-INITIAL_FORMS": "0",
            "lifecycle-MIN_NUM_FORMS": "0",
            "lifecycle-MAX_NUM_FORMS": "1",
            "verifications-TOTAL_FORMS": "0",
            "verifications-INITIAL_FORMS": "0",
            "verifications-MIN_NUM_FORMS": "0",
            "verifications-MAX_NUM_FORMS": "1000",
            "member_equipment-TOTAL_FORMS": "0",
            "member_equipment-INITIAL_FORMS": "0",
            "member_equipment-MIN_NUM_FORMS": "0",
            "member_equipment-MAX_NUM_FORMS": "1000",
            "identity_record-TOTAL_FORMS": "1",
            "identity_record-INITIAL_FORMS": "1",
            "identity_record-MIN_NUM_FORMS": "0",
            "identity_record-MAX_NUM_FORMS": "1",
            "identity_record-0-id": str(identity_row.pk),
            "identity_record-0-real_name": identity_row.real_name,
            "identity_record-0-identity": identity,
            "identity_record-0-change_reason": reason,
        }
        data.update(overrides)
        return data

    def _url(self):
        return reverse("admin:auth_user_change", args=[self.target.pk])

    def _change(self, identity, reason, **overrides):
        return self.client.post(self._url(), self._data(identity, reason, **overrides), follow=True)

    def _identity(self):
        return AccountIdentity.objects.get(user=self.target)

    def test_change_clears_department_notifies_and_logs(self):
        resp = self._change("graduate", " 毕业了，补更正 ")
        self.assertEqual(resp.status_code, 200, resp.content)
        row = self._identity()
        self.assertEqual(row.identity, "graduate")
        self.assertEqual(row.department, "", "离开教师应清空部门")

        n = Notification.objects.filter(
            recipient=self.target, category="review", event="identity_changed",
        ).first()
        self.assertIsNotNone(n)
        self.assertEqual(n.payload.get("old"), "teacher")
        self.assertEqual(n.payload.get("new"), "graduate")

        from django.core import mail

        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("教师", mail.outbox[0].body)
        self.assertIn("毕业生", mail.outbox[0].body)
        self.assertIn("毕业了，补更正", mail.outbox[0].body)

        entry = LogEntry.objects.filter(
            object_id=str(self.target.pk), change_message__contains="身份：教师 → 毕业生",
        ).first()
        self.assertIsNotNone(entry, "变更原因与旧值→新值应写入后台 History")
        self.assertIn("毕业了，补更正", entry.change_message)

    def test_reason_required_when_identity_changes(self):
        resp = self._change("student", "")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._identity().identity, "teacher")
        self.assertContains(resp, "更改身份必须填写变更原因")
        self.assertFalse(Notification.objects.filter(event="identity_changed").exists())

    def test_same_identity_needs_no_reason(self):
        resp = self._change("teacher", "")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self._identity().identity, "teacher")
        self.assertFalse(Notification.objects.filter(event="identity_changed").exists())

    def test_invalid_identity_value_rejected(self):
        resp = self._change("unknown", "随便写")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._identity().identity, "teacher")

    def test_without_manage_perm_identity_is_ignored(self):
        plain_admin = _grant(
            User.objects.create_user(username="plain_admin", password="x", is_staff=True),
            "change_user", "change_accountidentity",
        )
        self.client.force_login(plain_admin)
        resp = self._change("graduate", "越权尝试")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self._identity().identity, "teacher")
        self.assertEqual(self._identity().department, "moral")
        self.assertFalse(Notification.objects.filter(event="identity_changed").exists())

    def test_holder_without_model_perm_can_still_change(self):
        """只持 manage_identity（无 accounts.change_accountidentity）也能改。"""
        holder = _grant(
            User.objects.create_user(username="id_only", password="x", is_staff=True),
            "change_user", "manage_identity",
        )
        self.client.force_login(holder)
        resp = self._change("student", "资料写错了")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self._identity().identity, "student")
        self.assertEqual(self._identity().department, "")

    def test_peer_staff_identity_is_ignored(self):
        peer = User.objects.create_user(username="peer_user", password="x", is_staff=True)
        make_profile(user=peer, real_name="李四", identity="student")
        self.target = peer
        resp = self._change("graduate", "想改同事", is_staff="on")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self._identity().identity, "student")

    def test_superuser_can_change_own_identity_without_self_notification(self):
        boss = User.objects.create_superuser(
            username="self_boss", email="selfboss@example.com", password="x",
        )
        make_profile(user=boss, real_name="站长", identity="teacher", department="sports")
        self.target = boss
        self.client.force_login(boss)
        resp = self._change("graduate", "自己填错了", is_staff="on", is_superuser="on")
        self.assertEqual(resp.status_code, 200, resp.content)
        row = self._identity()
        self.assertEqual(row.identity, "graduate")
        self.assertEqual(row.department, "")
        # 改自己不发「你的身份被改了」的通知，但 History 仍要留痕
        self.assertFalse(Notification.objects.filter(event="identity_changed").exists())
        from django.core import mail

        self.assertEqual(len(mail.outbox), 0)
        self.assertTrue(
            LogEntry.objects.filter(
                object_id=str(boss.pk), change_message__contains="自己填错了",
            ).exists()
        )

    def test_superuser_can_change_another_superuser(self):
        boss = User.objects.create_superuser(username="boss_a", email="a@example.com", password="x")
        other = User.objects.create_superuser(username="boss_b", email="b@example.com", password="x")
        make_profile(user=other, real_name="另一位站长", identity="student")
        self.target = other
        self.client.force_login(boss)
        resp = self._change("teacher", "统一口径", is_staff="on", is_superuser="on")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self._identity().identity, "teacher")

    def test_superuser_identity_is_protected(self):
        boss = User.objects.create_superuser(username="boss2", email="b2@example.com", password="x")
        make_profile(user=boss, real_name="校长", identity="teacher")
        self.target = boss
        resp = self._change("graduate", "改超管", is_staff="on", is_superuser="on")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self._identity().identity, "teacher")
