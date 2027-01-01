"""跨数据库业务回归，尤其避免 TestCase 的隐式事务掩盖 #718。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest import skipUnless

from django.db import DatabaseError, IntegrityError, connection, connections, transaction
from django.test import TransactionTestCase
from django.utils import timezone

from activities.models import Activity, Questionnaire
from activities.serializers import ActivityDetailSerializer
from common.models import Tag


class DatabaseRegressionTests(TransactionTestCase):
    def test_unique_constraint_rolls_back_entire_transaction(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            Tag.objects.create(name="rollback-729")
            Tag.objects.create(name="rollback-729")
        self.assertFalse(Tag.objects.filter(name="rollback-729").exists())

    def test_json_and_stable_pagination_at_equal_timestamps(self):
        stamp = timezone.now().replace(microsecond=0)
        ids = [Questionnaire.objects.create(
            kind="survey", schema={"title": "测试", "meta": {"batch": 729}},
        ).pk for _ in range(3)]
        rows = Questionnaire.objects.filter(schema__meta__batch=729)
        rows.update(created_at=stamp)
        page = rows.order_by("-created_at", "pk")[1:3]
        self.assertEqual([row.pk for row in page], ids[1:])
        self.assertEqual(page[0].created_at, stamp)
        self.assertTrue(timezone.is_aware(page[0].created_at))

    def test_activity_update_starts_its_own_transaction(self):
        self.assertTrue(transaction.get_autocommit())
        activity = Activity.objects.create(
            type="deliberation", status="scheduled", title="before",
            start_at=timezone.now() + timedelta(days=1),
        )
        ActivityDetailSerializer().update(activity, {"title": "after"})
        activity.refresh_from_db()
        self.assertEqual(activity.title, "after")

    @skipUnless(connection.vendor == "postgresql", "仅 PostgreSQL 支持本测试的 NOWAIT 行锁语义")
    def test_concurrent_writer_cannot_acquire_locked_row(self):
        tag = Tag.objects.create(name="lock-729")

        def contender():
            try:
                with transaction.atomic():
                    Tag.objects.select_for_update(nowait=True).get(pk=tag.pk)
            except DatabaseError as exc:
                return exc.__cause__.sqlstate
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool, transaction.atomic():
            Tag.objects.select_for_update().get(pk=tag.pk)
            self.assertEqual(pool.submit(contender).result(timeout=10), "55P03")
        with transaction.atomic():
            Tag.objects.select_for_update(nowait=True).get(pk=tag.pk)
