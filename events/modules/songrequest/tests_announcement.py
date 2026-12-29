"""跑操点歌公告：上传、启用守卫、学生确认与文件访问。"""
from __future__ import annotations

import shutil
import tempfile
from datetime import timedelta
from io import BytesIO, StringIO
from unittest import mock
from zipfile import ZIP_DEFLATED, ZipFile

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import override_settings
from rest_framework.test import APIClient

from . import announcements
from .models import SongAnnouncement, SongAnnouncementAck, SongSeason
from .tests import SongFixture


class AnnouncementFixture(SongFixture):
    @classmethod
    def setUpClass(cls):
        cls._media_dir = tempfile.mkdtemp(prefix="song-announcement-test-")
        cls._media_override = override_settings(MEDIA_ROOT=cls._media_dir)
        cls._media_override.enable()
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        cls._media_override.disable()
        shutil.rmtree(cls._media_dir, ignore_errors=True)

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.client.force_authenticate(user=self.teacher)

    def upload(self, season=None, name="公告.docx", payload=b"fake-docx"):
        season = season or self.season
        file = SimpleUploadedFile(
            name, payload,
            content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )
        return self.client.post(
            "/events/song/admin/announcement/",
            {"season": season.pk, "file": file},
            format="multipart",
        )


def _docx(text):
    file = BytesIO()
    with ZipFile(file, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr(
            "word/document.xml",
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>",
        )
    return file.getvalue()


class AnnouncementUploadTests(AnnouncementFixture):
    def test_upload_returns_announcement_and_config_payload(self):
        resp = self.upload(payload=_docx("请认真阅读本学期点歌公告。"))
        self.assertEqual(resp.status_code, 201, resp.data)
        announcement = SongAnnouncement.objects.get(season=self.season)
        self.assertEqual(announcement.original_name, "公告.docx")
        self.assertEqual(announcement.extracted_text, "")
        self.assertTrue(resp.data["announcement"]["extraction_pending"])
        call_command("maintain_domain_state", stdout=StringIO())
        announcement.refresh_from_db()
        self.assertFalse(announcement.extraction_pending)
        self.assertIn("请认真阅读", announcement.extracted_text)
        payload = self.client.get(f"/events/song/admin/config/?season={self.season.pk}")
        self.assertEqual(payload.data["announcement"]["file_name"], "公告.docx")

    def test_extracted_text_nul_bytes_are_stripped(self):
        self.assertEqual(announcements._clean_text("第一行\x00第二行"), "第一行第二行")

    def test_docx_extraction_is_bounded(self):
        payload = BytesIO(_docx("公" * (announcements.MAX_TEXT + 500)))
        text, note = announcements.extract_text(payload, ".docx")
        self.assertEqual(len(text), announcements.MAX_TEXT)
        self.assertEqual(note, "")
        with mock.patch.object(announcements, "MAX_DOCX_XML_BYTES", 64):
            self.assertEqual(announcements.extract_text(payload, ".docx"), ("", announcements.FAILED_NOTE))

    def test_pdf_stops_at_the_page_budget(self):
        pages = [mock.Mock(), mock.Mock(), mock.Mock()]
        pages[0].extract_text.return_value = "第一页"
        pages[1].extract_text.return_value = "第二页"
        with mock.patch.object(announcements, "MAX_PDF_PAGES", 2), \
                mock.patch("pypdf.PdfReader", return_value=mock.Mock(pages=pages)):
            self.assertEqual(announcements.extract_text(BytesIO(), ".pdf"), ("第一页\n第二页", ""))
        pages[2].extract_text.assert_not_called()

    def test_rejects_unsupported_extension(self):
        file = SimpleUploadedFile("公告.txt", b"text", content_type="text/plain")
        resp = self.client.post(
            "/events/song/admin/announcement/",
            {"season": self.season.pk, "file": file},
            format="multipart",
        )
        self.assertEqual(resp.status_code, 400)

    def test_replacing_announcement_clears_old_acks(self):
        self.upload(name="第一版.docx")
        first = SongAnnouncement.objects.get(season=self.season)
        SongAnnouncementAck.objects.create(announcement=first, user=self.student_user)
        self.assertEqual(SongAnnouncementAck.objects.count(), 1)

        resp = self.upload(name="第二版.docx", payload=b"second")
        self.assertEqual(resp.status_code, 201)
        second = SongAnnouncement.objects.get(season=self.season)
        self.assertNotEqual(first.pk, second.pk)
        self.assertEqual(SongAnnouncementAck.objects.count(), 0)


class AnnouncementActivationTests(AnnouncementFixture):
    def test_activate_requires_announcement(self):
        season = SongSeason.objects.create(
            name="待启用学期", start_date=self.today, end_date=self.today + timedelta(days=90),
            run_weekdays=[1, 2, 3, 4, 5], status=SongSeason.STATUS_DRAFT,
        )
        resp = self.client.post(
            "/events/song/admin/season/",
            {"action": "activate", "season_id": season.pk}, format="json",
        )
        self.assertEqual(resp.status_code, 400)
        season.refresh_from_db()
        self.assertEqual(season.status, SongSeason.STATUS_DRAFT)

        self.assertEqual(self.upload(season=season).status_code, 201)
        resp = self.client.post(
            "/events/song/admin/season/",
            {"action": "activate", "season_id": season.pk}, format="json",
        )
        self.assertEqual(resp.status_code, 200)
        season.refresh_from_db()
        self.assertEqual(season.status, SongSeason.STATUS_ACTIVE)

    def test_new_active_season_via_config_is_rejected_without_upload(self):
        resp = self.client.put(
            "/events/song/admin/config/",
            {
                "season": {
                    "name": "直接启用", "start_date": self.today.isoformat(),
                    "end_date": (self.today + timedelta(days=90)).isoformat(),
                    "run_weekdays": [1, 2, 3, 4, 5], "status": "active",
                },
                "grades": [{"key": "g6", "label": "六年级", "sort": 0, "classes": ["1班"]}],
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 400)


class AnnouncementStudentGateTests(AnnouncementFixture):
    def setUp(self):
        super().setUp()
        self.upload()
        self.student_client = APIClient()
        self.student_client.force_authenticate(user=self.student_user)

    def test_portal_uses_preview_and_text_endpoint_applies_season_visibility(self):
        announcement = SongAnnouncement.objects.get(season=self.season)
        text = "公告正文" * 1500
        SongAnnouncement.objects.filter(pk=announcement.pk).update(extracted_text=text, extraction_pending=False)
        portal = self.student_client.get("/events/song/portal/").data["announcement"]
        self.assertEqual(portal["text"], text[:1000])
        self.assertTrue(portal["has_more_text"])
        url = f"/events/song/announcement/{announcement.pk}/text/"
        full = self.student_client.get(url)
        self.assertEqual(full.data["text"], text)
        self.assertEqual(self.student_client.get(url, HTTP_IF_NONE_MATCH=full["ETag"]).status_code, 304)
        SongSeason.objects.filter(pk=self.season.pk).update(status=SongSeason.STATUS_ARCHIVED)
        self.assertEqual(self.student_client.get(url, HTTP_IF_NONE_MATCH=full["ETag"]).status_code, 403)

    def test_portal_returns_announcement_until_acknowledged(self):
        resp = self.student_client.get("/events/song/portal/")
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.data["announcement"]["acknowledged"])

        ack = self.student_client.post("/events/song/announcement/ack/")
        self.assertEqual(ack.status_code, 200)
        self.assertTrue(ack.data["acknowledged"])

        resp = self.student_client.get("/events/song/portal/")
        self.assertTrue(resp.data["announcement"]["acknowledged"])

    def test_announcement_file_is_served(self):
        resp = APIClient().get(f"/events/song/announcement/file/?season={self.season.pk}")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(b"".join(resp.streaming_content), b"fake-docx")
