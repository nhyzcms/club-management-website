"""跑操点歌 · 配置快照与撤销上次保存。"""
from __future__ import annotations

from . import snapshots
from .models import SongAIConfig, SongConfigSnapshot, SongSeason
from .tests_config import ConfigFixture


class SeasonSnapshotTests(ConfigFixture):
    def test_save_snapshot_and_undo_twice(self):
        self.rule.custom_prompt = "原始"
        self.rule.save(update_fields=["custom_prompt"])
        first = self.client.put(
            "/events/song/admin/config/",
            self.payload(season_id=self.season.pk, rule={"custom_prompt": "第一次"}),
            format="json",
        )
        self.assertEqual(first.status_code, 200)
        second = self.client.put(
            "/events/song/admin/config/",
            self.payload(season_id=self.season.pk, rule={"custom_prompt": "第二次"}),
            format="json",
        )
        self.assertEqual(second.status_code, 200)
        self.assertTrue(second.data["can_undo"])
        self.assertEqual(SongConfigSnapshot.objects.filter(season=self.season).count(), 2)

        undo = self.client.post(f"/events/song/admin/config/undo/?season={self.season.pk}")
        self.assertEqual(undo.status_code, 200)
        self.rule.refresh_from_db()
        self.assertEqual(self.rule.custom_prompt, "第一次")
        self.assertTrue(undo.data["restored"])

        undo2 = self.client.post(f"/events/song/admin/config/undo/?season={self.season.pk}")
        self.assertEqual(undo2.status_code, 200)
        self.rule.refresh_from_db()
        self.assertEqual(self.rule.custom_prompt, "原始")

        empty = self.client.post(f"/events/song/admin/config/undo/?season={self.season.pk}")
        self.assertEqual(empty.status_code, 400)

    def test_undo_restores_grade_active_state(self):
        grade = self.grades[0]
        grades = [
            {
                "key": item.key, "label": item.label, "sort": index,
                "classes": [c.name for c in item.classes.order_by("sort")],
            }
            for index, item in enumerate(self.season.grades.order_by("sort"))
            if item.pk != grade.pk
        ]
        self.client.put(
            "/events/song/admin/config/",
            self.payload(season_id=self.season.pk, grades=grades),
            format="json",
        )
        grade.refresh_from_db()
        self.assertFalse(grade.active)
        undo = self.client.post(f"/events/song/admin/config/undo/?season={self.season.pk}")
        self.assertEqual(undo.status_code, 200)
        grade.refresh_from_db()
        self.assertTrue(grade.active)

    def test_undo_without_snapshot(self):
        resp = self.client.post(f"/events/song/admin/config/undo/?season={self.season.pk}")
        self.assertEqual(resp.status_code, 400)

    def test_archived_season_cannot_undo(self):
        self.client.put(
            "/events/song/admin/config/",
            self.payload(season_id=self.season.pk, rule={"custom_prompt": "A"}),
            format="json",
        )
        SongSeason.objects.filter(pk=self.season.pk).update(status=SongSeason.STATUS_ARCHIVED)
        resp = self.client.post(f"/events/song/admin/config/undo/?season={self.season.pk}")
        self.assertEqual(resp.status_code, 400)

    def test_snapshot_retention(self):
        for index in range(snapshots.SEASON_LIMIT + 5):
            snapshots.snapshot_season(self.season, self.teacher)
        self.assertLessEqual(
            SongConfigSnapshot.objects.filter(
                kind=SongConfigSnapshot.KIND_SEASON, season=self.season,
            ).count(),
            snapshots.SEASON_LIMIT,
        )


class AISnapshotTests(ConfigFixture):
    def test_ai_save_snapshot_and_undo(self):
        SongAIConfig.objects.create(
            base_url="https://old.test/v1", model="old-model", api_key="old-key", enabled=True,
        )
        resp = self.client.put(
            "/events/song/admin/ai/",
            {
                "enabled": True, "base_url": "https://new.test/v1",
                "model": "new-model", "api_key": "new-key",
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.data["can_undo"])
        self.assertEqual(SongConfigSnapshot.objects.filter(kind="ai").count(), 1)

        undo = self.client.post("/events/song/admin/ai/undo/")
        self.assertEqual(undo.status_code, 200)
        cfg = SongAIConfig.load()
        self.assertEqual(cfg.base_url, "https://old.test/v1")
        self.assertEqual(cfg.model, "old-model")
        self.assertEqual(cfg.api_key, "old-key")
        self.assertFalse(undo.data["can_undo"])

    def test_ai_undo_without_snapshot(self):
        resp = self.client.post("/events/song/admin/ai/undo/")
        self.assertEqual(resp.status_code, 400)

    def test_ai_retention(self):
        SongAIConfig.objects.create(
            base_url="https://old.test/v1", model="old", api_key="key", enabled=True,
        )
        for _ in range(snapshots.AI_LIMIT + 3):
            snapshots.snapshot_ai(self.teacher)
        self.assertLessEqual(
            SongConfigSnapshot.objects.filter(kind="ai").count(),
            snapshots.AI_LIMIT,
        )
