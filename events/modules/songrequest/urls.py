"""跑操点歌路由：挂在 ``/events/song/`` 下（经 events/urls.py include）。

公开 / 学生端在前，管理端在 ``admin/`` 前缀后，广播端在 ``broadcast/`` 后。
"""
from django.urls import path

from . import queue_views, views

urlpatterns = [
    # —— 公开 / 学生 ——
    path("portal/", views.PortalView.as_view(), name="song-portal"),
    path("playlist/", views.PlaylistView.as_view(), name="song-playlist"),
    path("metadata/", views.MetadataPreviewView.as_view(), name="song-metadata"),
    path("tracks/", views.TrackIndexView.as_view(), name="song-tracks"),
    path("announcement/file/", views.AnnouncementFileView.as_view(), name="song-announcement-file"),
    path("announcement/<int:pk>/text/", views.AnnouncementTextView.as_view(), name="song-announcement-text"),
    path("announcement/ack/", views.AnnouncementAckView.as_view(), name="song-announcement-ack"),
    path("profile/", views.ProfileView.as_view(), name="song-profile"),
    path("submissions/", views.SubmissionListCreateView.as_view(), name="song-submissions"),
    path("my/", views.SubmissionListCreateView.as_view(), name="song-my"),
    path(
        "submissions/<int:pk>/<str:action>/",
        views.SubmissionActionView.as_view(),
        name="song-submission-action",
    ),
    # —— 教师 ——
    path("admin/config/", views.AdminConfigView.as_view(), name="song-admin-config"),
    path(
        "admin/announcement/",
        views.AdminAnnouncementUploadView.as_view(),
        name="song-admin-announcement",
    ),
    path("admin/config/undo/", views.AdminConfigUndoView.as_view(), name="song-admin-config-undo"),
    path("admin/seasons/", views.AdminSeasonsView.as_view(), name="song-admin-seasons"),
    path("admin/season/", views.AdminSeasonActionView.as_view(), name="song-admin-season"),
    path(
        "admin/season/inheritance/",
        views.AdminSeasonInheritancePreviewView.as_view(),
        name="song-admin-season-inheritance",
    ),
    path("admin/ai/", views.AdminAIConfigView.as_view(), name="song-admin-ai"),
    path("admin/ai/undo/", views.AdminAIUndoView.as_view(), name="song-admin-ai-undo"),
    path("admin/ai/test/", views.AdminAITestView.as_view(), name="song-admin-ai-test"),
    path("admin/ai/search-test/", views.AdminAISearchTestView.as_view(), name="song-admin-ai-search-test"),
    path("admin/ai/models/", views.AdminAIModelsView.as_view(), name="song-admin-ai-models"),
    path("admin/ai/rereview/", views.AdminAIRereviewView.as_view(), name="song-admin-ai-rereview"),
    path(
        "admin/ai/rereview/stop/",
        views.AdminAIRereviewStopView.as_view(),
        name="song-admin-ai-rereview-stop",
    ),
    path("admin/submissions/", views.AdminSubmissionListView.as_view(), name="song-admin-submissions"),
    path(
        "admin/submissions/<int:pk>/ai-rereview/",
        views.AdminAISubmissionRereviewView.as_view(),
        name="song-admin-submission-ai-rereview",
    ),
    path(
        "admin/submissions/<int:pk>/ai-retry/",
        views.AdminAISubmissionRetryView.as_view(),
        name="song-admin-ai-retry",
    ),
    path(
        "admin/submissions/<int:pk>/restore/",
        views.AdminSubmissionRestoreView.as_view(),
        name="song-admin-submission-restore",
    ),
    path("admin/students/", views.AdminStudentListView.as_view(), name="song-admin-students"),
    path(
        "admin/students/<int:pk>/profile/",
        views.AdminStudentProfileView.as_view(),
        name="song-admin-student-profile",
    ),
    path(
        "admin/students/<int:pk>/refund/",
        views.AdminStudentRefundView.as_view(),
        name="song-admin-student-refund",
    ),
    path("admin/audit/", views.AdminAuditView.as_view(), name="song-admin-audit"),
    path(
        "admin/export/submissions.xlsx",
        views.AdminExportSubmissionsView.as_view(),
        name="song-admin-export-submissions",
    ),
    path(
        "admin/export/schedule.xlsx",
        views.AdminExportScheduleView.as_view(),
        name="song-admin-export-schedule",
    ),
    path(
        "admin/next-week/generate/",
        views.RetiredAdminScheduleView.as_view(),
        name="song-admin-next-week-generate",
    ),
    path(
        "admin/export/next-week.xlsx",
        views.AdminNextWeekExportView.as_view(),
        name="song-admin-export-next-week",
    ),
    path("admin/review/", views.AdminReviewQueueView.as_view(), name="song-admin-review"),
    path(
        "admin/review/<int:pk>/",
        views.AdminReviewDecisionView.as_view(),
        name="song-admin-review-decision",
    ),
    path(
        "admin/review/<int:pk>/change/",
        views.AdminReviewChangeView.as_view(),
        name="song-admin-review-change",
    ),
    path(
        "admin/review/<int:pk>/undo/",
        views.AdminReviewUndoView.as_view(),
        name="song-admin-review-undo",
    ),
    path("admin/pool/", views.AdminPoolView.as_view(), name="song-admin-pool"),
    path(
        "admin/pool/<int:submission_id>/reject/",
        views.AdminPoolRejectView.as_view(),
        name="song-admin-pool-reject",
    ),
    path("admin/week/", views.AdminWeekView.as_view(), name="song-admin-week"),
    path(
        "admin/week/<int:draw_id>/redraw/",
        views.RetiredAdminScheduleView.as_view(),
        name="song-admin-redraw",
    ),
    path(
        "admin/week/<int:draw_id>/undo-redraw/",
        views.RetiredAdminScheduleView.as_view(),
        name="song-admin-redraw-undo",
    ),
    path("admin/stats/", views.AdminStatsView.as_view(), name="song-admin-stats"),
    path("admin/report/", views.AdminWeekReportView.as_view(), name="song-admin-report"),
    # —— 广播室 ——
    path("broadcast/today/", views.BroadcastTodayView.as_view(), name="song-broadcast-today"),
    path(
        "broadcast/draws/<int:draw_id>/",
        views.RetiredBroadcastScheduleView.as_view(),
        name="song-broadcast-draw",
    ),
    path(
        "broadcast/draws/<int:draw_id>/undo/<str:action>/",
        views.RetiredBroadcastScheduleView.as_view(),
        name="song-broadcast-draw-undo",
    ),
    path("broadcast/stop/", views.RetiredBroadcastScheduleView.as_view(), name="song-broadcast-stop"),
    path("broadcast/resume/", views.RetiredBroadcastScheduleView.as_view(), name="song-broadcast-resume"),
    # —— 待播队列（新模型：水位 K + 年级轮转 + 原位补位） ——
    path("admin/queue/", queue_views.AdminQueueView.as_view(), name="song-admin-queue"),
    path(
        "admin/queue/refill/",
        queue_views.AdminQueueRefillView.as_view(),
        name="song-admin-queue-refill",
    ),
    path(
        "admin/queue/enqueue/",
        queue_views.AdminQueueEnqueueView.as_view(),
        name="song-admin-queue-enqueue",
    ),
    path(
        "admin/queue/<int:item_id>/redraw/",
        queue_views.AdminQueueRedrawView.as_view(),
        name="song-admin-queue-redraw",
    ),
    path(
        "admin/queue/<int:item_id>/undo-redraw/",
        queue_views.AdminQueueRedrawUndoView.as_view(),
        name="song-admin-queue-redraw-undo",
    ),
    path(
        "admin/queue/<int:item_id>/reject/",
        queue_views.AdminQueueRejectView.as_view(),
        name="song-admin-queue-reject",
    ),
    path(
        "admin/queue/export.xlsx",
        queue_views.AdminQueueExportView.as_view(),
        name="song-admin-queue-export",
    ),
    path(
        "admin/queue/report/",
        queue_views.AdminQueueReportView.as_view(),
        name="song-admin-queue-report",
    ),
    path("broadcast/queue/", queue_views.BroadcastQueueView.as_view(), name="song-broadcast-queue"),
    path(
        "broadcast/queue/<int:item_id>/<str:action>/",
        queue_views.BroadcastQueueActionView.as_view(),
        name="song-broadcast-queue-action",
    ),
    path(
        "broadcast/queue/<int:item_id>/undo/<str:action>/",
        queue_views.BroadcastQueueUndoView.as_view(),
        name="song-broadcast-queue-undo",
    ),
]
