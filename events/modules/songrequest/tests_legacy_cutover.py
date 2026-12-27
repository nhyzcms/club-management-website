from datetime import timedelta
from importlib import import_module
from types import SimpleNamespace

from django.apps import apps
from django.db import connection
from rest_framework.test import APIClient

from . import draw, queue
from .models import SongDayAttempt, SongQueueItem, SongSubmission, SongWeek
from .tests_queue import QueueTestBase


class LegacyCutoverTests(QueueTestBase):
    def test_migration_keeps_order_and_existing_queue_without_duplication(self):
        grade, second, *_ = self.grades
        deferred, scheduled, orphan = self.seed(grade, grade.classes.first(), 3, tag="legacy")
        shared, following = self.seed(second, second.classes.first(), 2, tag="new")
        self.set_target(2)
        SongSubmission.objects.filter(pk__in=[deferred.pk, scheduled.pk, orphan.pk]).update(
            status=SongSubmission.STATUS_SCHEDULED,
        )
        queue.refill(self.season)
        older = draw.ensure_week(self.season, self.today - timedelta(days=7)).draws.get(grade=grade)
        older.submission, older.klass = deferred, deferred.student.klass
        older.status = "deferred"
        older.save()
        week = draw.ensure_week(self.season, self.today)
        latest = week.draws.get(grade=grade)
        latest.submission, latest.klass = scheduled, scheduled.student.klass
        latest.status, latest.scheduled_date = "scheduled", self.today
        latest.save()
        common = week.draws.get(grade=second)
        common.submission, common.klass = shared, shared.student.klass
        common.status, common.scheduled_date = "scheduled", self.today + timedelta(days=1)
        common.save()

        migrate = import_module("events.migrations.0035_song_legacy_cutover").migrate_queue
        schema = SimpleNamespace(connection=connection)
        migrate(apps, schema)
        migrate(apps, schema)

        current = list(queue.queued_items(self.season))
        self.assertEqual([item.submission_id for item in current], [deferred.pk, scheduled.pk, shared.pk, following.pk])
        self.assertEqual([item.legacy_draw_id for item in current], [older.pk, latest.pk, common.pk, None])
        orphan.refresh_from_db()
        self.assertEqual(orphan.status, SongSubmission.STATUS_APPROVED)
        self.assertEqual(SongQueueItem.objects.filter(season=self.season).count(), 4)
        self.assertEqual(self.season.audit_logs.filter(action="legacy_queue_cutover").count(), 1)

    def test_legacy_reads_do_not_create_schedule_or_consume_candidate(self):
        grade = self.grades[0]
        submission, = self.seed(grade, grade.classes.first(), tag="read")
        client = APIClient()
        client.force_authenticate(user=self.teacher)
        for path in ("broadcast/today/", "admin/week/"):
            self.assertEqual(client.get("/events/song/" + path).status_code, 200)
        self.assertFalse(SongWeek.objects.filter(season=self.season).exists())
        self.assertFalse(SongDayAttempt.objects.filter(season=self.season).exists())
        submission.refresh_from_db()
        self.assertEqual(submission.status, SongSubmission.STATUS_APPROVED)
