"""点歌管理端 · 学生名单（含未投稿学生可更正班级）。"""
from rest_framework.test import APIClient

from .models import SongSubmission
from .tests import SongFixture


class AdminStudentListTests(SongFixture):
    def setUp(self):
        super().setUp()
        grade = self.grades[0]
        self.class_a, self.class_b = list(grade.classes.order_by("sort", "id"))
        self.grade = grade
        self.student = self.make_student("甲", grade, self.class_a)
        self.client = APIClient()
        self.client.force_authenticate(user=self.teacher)

    def test_lists_registered_student_without_submission(self):
        self.assertEqual(SongSubmission.objects.count(), 0)
        resp = self.client.get("/events/song/admin/students/", {"season": self.season.pk})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["total"], 1)
        row = resp.data["results"][0]
        self.assertEqual(row["id"], self.student.pk)
        self.assertEqual(row["real_name"], "甲")
        self.assertEqual(row["grade_key"], self.grade.key)
        self.assertEqual(row["class_name"], self.class_a.name)
        self.assertTrue(row["class_locked"])
        self.assertEqual(row["submission_count"], 0)

    def test_admin_can_correct_class_before_any_submission(self):
        resp = self.client.post(
            f"/events/song/admin/students/{self.student.pk}/profile/",
            {"grade_key": self.grade.key, "class_name": self.class_b.name},
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["student"]["class_name"], self.class_b.name)
        self.student.refresh_from_db()
        self.assertEqual(self.student.klass_id, self.class_b.pk)
        # 未解锁时更正班级仍保持锁定（学生不能自行改）。
        self.assertIsNotNone(self.student.class_locked_at)

    def test_filters_by_grade_class_and_keyword(self):
        other_grade = self.grades[1]
        other_class = other_grade.classes.order_by("sort", "id").first()
        self.make_student("乙", other_grade, other_class)

        resp = self.client.get("/events/song/admin/students/", {"season": self.season.pk})
        self.assertEqual(resp.data["total"], 2)

        resp = self.client.get("/events/song/admin/students/", {
            "season": self.season.pk, "grade": self.grade.key,
        })
        self.assertEqual([row["real_name"] for row in resp.data["results"]], ["甲"])

        resp = self.client.get("/events/song/admin/students/", {
            "season": self.season.pk, "grade": self.grade.key,
            "klass": self.class_a.name, "q": "甲",
        })
        self.assertEqual(resp.data["total"], 1)

    def test_requires_manage_permission(self):
        client = APIClient()
        client.force_authenticate(user=self.student.user)
        resp = client.get("/events/song/admin/students/", {"season": self.season.pk})
        self.assertEqual(resp.status_code, 403)
