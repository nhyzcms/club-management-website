"""跑操点歌 · 状态机与审计（提交 / 审核 / 撤回 / 播放 / 失效 / 停跑）。

所有写入口都在事务里锁行；状态迁移只在这里发生，视图层只做权限与参数校验。
"""
from __future__ import annotations

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from messaging.services import notify, notify_perm

from .models import SongAuditLog, SongDayStop, SongDraw, SongStudent, SongSubmission


class SongStateError(ValueError):
    """状态迁移不允许；``str(exc)`` 可直接展示给用户。"""


def audit(season, actor, action: str, *, target_type: str = "", target_id=None, detail=None) -> None:
    """审计只增不改；失败静默（审计不该拖垮主流程）。"""
    try:
        SongAuditLog.objects.create(
            season=season, actor=actor if getattr(actor, "pk", None) else None,
            action=action, target_type=target_type, target_id=target_id,
            detail=detail or {},
        )
    except Exception:  # noqa: BLE001
        pass


def _notify(user, event: str, submission: SongSubmission, extra: dict | None = None) -> None:
    """给学生发站内通知；失败静默。"""
    if user is None:
        return
    payload = {
        "type": "song",
        "id": submission.pk,
        "title": f"{submission.title} - {submission.artist}",
        "url": "/song",
        "group": f"submission:{submission.pk}",
    }
    payload.update(extra or {})
    try:
        notify(user, "songrequest", event, payload=payload)
    except Exception:  # noqa: BLE001
        pass


def notify_reviewers(submission: SongSubmission, *, actor=None) -> None:
    """投稿进入人工队列 → 通知持复核权的人（manage 隐含复核，一并收信）。"""
    try:
        notify_perm(
            "songrequest",
            "submitted",
            "events.review_songrequest",
            actor=actor,
            extra_recipients=_managers(),
            payload={
                "type": "song_submission",
                "id": submission.pk,
                "title": f"{submission.title} - {submission.artist}",
                "url": "/song/manage",
                "group": f"submission:{submission.pk}",
            },
        )
    except Exception:  # noqa: BLE001
        pass


def _managers():
    from messaging.notifications.dispatch import users_with_perm

    return users_with_perm("events.manage_songrequest")


def apply_review(submission_id: int, action: str, note: str, reviewer) -> SongSubmission:
    """教师人工审核：manual_pending → approved / rejected。"""
    if action not in ("approve", "reject"):
        raise SongStateError("未知的审核动作")
    note = (note or "").strip()
    if action == "reject" and not note:
        raise SongStateError("不通过必须填写理由")
    with transaction.atomic():
        submission = (
            SongSubmission.objects.select_for_update()
            .select_related("student__user", "season")
            .get(pk=submission_id)
        )
        if submission.status != SongSubmission.STATUS_MANUAL_PENDING:
            raise SongStateError("这首投稿已不在人工审核队列里，请刷新后再试")
        submission.status = (
            SongSubmission.STATUS_APPROVED if action == "approve" else SongSubmission.STATUS_REJECTED
        )
        submission.review_note = note[:500]
        submission.reviewed_by = reviewer
        submission.reviewed_at = timezone.now()
        submission.save(update_fields=[
            "status", "review_note", "reviewed_by", "reviewed_at", "updated_at",
        ])
        audit(
            submission.season, reviewer,
            "approve" if action == "approve" else "reject",
            target_type="submission", target_id=submission.pk,
            detail={"title": submission.title, "artist": submission.artist, "note": note[:200]},
        )
        event = "approved" if action == "approve" else "rejected"
        _notify(submission.student.user, event, submission, {"note": submission.review_note})
    return submission


def appeal_ai_rejection(submission: SongSubmission, user) -> SongSubmission:
    """AI 打回后申请人工复核（每首一次）→ 回到人工队列。"""
    with transaction.atomic():
        submission = (
            SongSubmission.objects.select_for_update()
            .select_related("student__user", "season")
            .get(pk=submission.pk)
        )
        if submission.student.user_id != getattr(user, "pk", None):
            raise SongStateError("只能操作自己的投稿")
        if submission.status != SongSubmission.STATUS_AI_REJECTED:
            raise SongStateError("只有 AI 初审未通过的投稿可以申请复核")
        if submission.appeal_requested:
            raise SongStateError("这首投稿已经申请过人工复核了")
        submission.appeal_requested = True
        submission.status = SongSubmission.STATUS_MANUAL_PENDING
        submission.save(update_fields=["appeal_requested", "status", "updated_at"])
        audit(
            submission.season, user, "appeal",
            target_type="submission", target_id=submission.pk,
        )
    notify_reviewers(submission, actor=user)
    return submission


def withdraw_submission(submission: SongSubmission, user) -> SongSubmission:
    """本人撤回：审核中 / 待播 / 已排期（播放前）都可撤回。

    已排期的撤回会立刻在该班重抽一首补位；该班没有候选则本次空缺。
    """
    with transaction.atomic():
        submission = (
            SongSubmission.objects.select_for_update()
            .select_related("student__user", "season")
            .get(pk=submission.pk)
        )
        if submission.student.user_id != getattr(user, "pk", None):
            raise SongStateError("只能操作自己的投稿")
        if submission.status not in (
            SongSubmission.STATUS_AI_PENDING,
            SongSubmission.STATUS_MANUAL_PENDING,
            SongSubmission.STATUS_APPROVED,
            SongSubmission.STATUS_SCHEDULED,
        ):
            raise SongStateError("当前状态不能撤回")
        was_scheduled = submission.status == SongSubmission.STATUS_SCHEDULED
        submission.status = SongSubmission.STATUS_WITHDRAWN
        submission.review_note = "本人撤回"
        submission.save(update_fields=["status", "review_note", "updated_at"])
        audit(
            submission.season, user, "withdraw",
            target_type="submission", target_id=submission.pk,
        )
        draw_pk = None
        if was_scheduled:
            draw = (
                SongDraw.objects.select_for_update()
                .filter(submission=submission)
                .exclude(status=SongDraw.STATUS_PLAYED)
                .order_by("-id")
                .first()
            )
            if draw is not None:
                draw_pk = draw.pk
    if draw_pk:
        from .draw import refill_draw

        refill_draw(draw_pk, actor=user, reason="withdraw")
    return submission


def mark_played(draw_id: int, actor) -> SongDraw:
    """广播室「已播放」：draw → played，submission → played，学生成功次数 +1。"""
    with transaction.atomic():
        locked = SongDraw.objects.select_for_update().filter(pk=draw_id).first()
        if locked is None:
            raise SongDraw.DoesNotExist
        draw = SongDraw.objects.select_related(
            "submission__student__user", "klass", "grade", "week__season",
        ).get(pk=locked.pk)
        if draw.status == SongDraw.STATUS_PLAYED:
            return draw
        if draw.submission_id is None:
            raise SongStateError("这一条没有可播放的歌曲")
        if draw.status not in (SongDraw.STATUS_SCHEDULED, SongDraw.STATUS_DEFERRED):
            raise SongStateError("只有已排期的歌曲可以标记为已播放")
        now = timezone.now()
        submission = draw.submission
        submission.status = SongSubmission.STATUS_PLAYED
        submission.played_at = now
        submission.save(update_fields=["status", "played_at", "updated_at"])
        SongStudent.objects.filter(pk=submission.student_id).update(
            success_count=F("success_count") + 1,
        )
        draw.status = SongDraw.STATUS_PLAYED
        draw.scheduled_date = draw.scheduled_date or timezone.localdate(now)
        draw.decided_by = actor
        draw.decided_at = now
        draw.save(update_fields=["status", "scheduled_date", "decided_by", "decided_at"])
        if draw.klass_id:
            draw.klass.last_played_at = now
            draw.klass.save(update_fields=["last_played_at"])
        audit(
            draw.week.season, actor, "played",
            target_type="draw", target_id=draw.pk,
            detail={"title": submission.title, "artist": submission.artist},
        )
    _notify(submission.student.user, "played", submission, {"date": draw.scheduled_date.isoformat() if draw.scheduled_date else ""})
    return draw


def mark_invalid(draw_id: int, actor, note: str = "") -> SongDraw:
    """广播室「链接失效」：作废本首，同班再抽一首补位；同班没有 → 同年级下一班。"""
    with transaction.atomic():
        locked = SongDraw.objects.select_for_update().filter(pk=draw_id).first()
        if locked is None:
            raise SongDraw.DoesNotExist
        draw = SongDraw.objects.select_related(
            "submission__student__user", "klass", "grade", "week__season",
        ).get(pk=locked.pk)
        if draw.status == SongDraw.STATUS_INVALID:
            return draw
        if draw.status not in (SongDraw.STATUS_SCHEDULED, SongDraw.STATUS_DEFERRED):
            raise SongStateError("只有已排期的歌曲可以标记为链接失效")
        now = timezone.now()
        submission = draw.submission
        if submission is not None:
            submission.status = SongSubmission.STATUS_INVALID
            submission.review_note = (note or "播放当日链接失效")[:500]
            submission.save(update_fields=["status", "review_note", "updated_at"])
            _notify(submission.student.user, "invalid", submission, {"note": submission.review_note})
        draw.status = SongDraw.STATUS_INVALID
        draw.decided_by = actor
        draw.decided_at = now
        draw.note = (note or "链接失效")[:300]
        draw.save(update_fields=["status", "decided_by", "decided_at", "note"])
        audit(
            draw.week.season, actor, "invalid",
            target_type="draw", target_id=draw.pk,
            detail={"submission": submission.pk if submission else None},
        )
    # 作废后补位：同班下一首 → 同年级下一班 → 空缺。
    from .draw import refill_draw

    refill_draw(draw.pk, actor=actor, reason="invalid")
    return SongDraw.objects.get(pk=draw.pk)


def stop_day(season, day, actor) -> int:
    """今日停跑：落停跑日记录，当天未播放的 draw 顺延。

    停跑日是幂等的；``ensure_day`` 看到记录后当天不会再排歌，直到
    :func:`resume_day` 删除记录（页面上的「本日继续播放」）。
    """
    with transaction.atomic():
        _, created = SongDayStop.objects.get_or_create(
            season=season, date=day, defaults={"stopped_by": actor},
        )
        if not created:
            return 0
        draws = list(
            SongDraw.objects.select_for_update()
            .filter(
                week__season=season,
                scheduled_date=day,
                status__in=[
                    SongDraw.STATUS_SCHEDULED,
                    SongDraw.STATUS_PENDING,
                    SongDraw.STATUS_VACANT,
                ],
            )
        )
        now = timezone.now()
        for draw in draws:
            draw.status = SongDraw.STATUS_DEFERRED
            draw.deferred_from = day
            draw.scheduled_date = None
            draw.decided_by = actor
            draw.decided_at = now
            draw.note = "今日停跑顺延"
            draw.save(update_fields=[
                "status", "deferred_from", "scheduled_date", "decided_by", "decided_at", "note",
            ])
        audit(
            season, actor, "stop",
            target_type="day", detail={"date": day.isoformat(), "count": len(draws)},
        )
    return len(draws)


def resume_day(season, day, actor) -> int:
    """本日继续播放：删除停跑记录并重新排期；不是跑操日则只删记录。"""
    with transaction.atomic():
        deleted, _ = SongDayStop.objects.filter(season=season, date=day).delete()
        if not deleted:
            return 0
        audit(
            season, actor, "resume",
            target_type="day", detail={"date": day.isoformat()},
        )
    if season.is_running_on(day):
        from .draw import ensure_day

        return len(ensure_day(season, day))
    return 0
