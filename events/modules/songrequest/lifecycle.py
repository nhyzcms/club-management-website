"""跑操点歌 · 状态机与审计（提交 / 审核 / 撤回 / 播放 / 失效 / 停跑）。

所有写入口都在事务里锁行；状态迁移只在这里发生，视图层只做权限与参数校验。
"""
from __future__ import annotations

from django.db import transaction
from django.db.models import F
from django.db.models.functions import Greatest
from django.utils import timezone

from messaging.services import notify, notify_perm

from common.api_errors import PublicValueError
from .models import (
    SongAuditLog,
    SongDayStop,
    SongDraw,
    SongQueueItem,
    SongSeason,
    SongStudent,
    SongSubmission,
)
from .timeutils import song_today


class SongStateError(PublicValueError):
    """状态迁移不允许；公开文案可直接展示给用户。"""

    code = "song_state_rejected"


def _success_limit() -> int:
    """每学期成功播放名额（真源在 ``services.SUCCESS_LIMIT``，延迟导入避免环）。"""
    from .services import SUCCESS_LIMIT

    return SUCCESS_LIMIT


STOP_DAY_NOTE = "今日停跑顺延"
DEFAULT_INVALID_NOTE = "播放当日链接失效"
UNDO_DRAW_NOTES = frozenset({"撤销播放", "撤销链接失效", "撤销重抽"})


def visible_draw_note(draw: SongDraw) -> str:
    """按当前状态过滤历史瞬时动作备注（用于广播台 / 导出）。"""
    note = (draw.note or "").strip()
    if not note or note in UNDO_DRAW_NOTES:
        return ""
    if note == STOP_DAY_NOTE and draw.status != SongDraw.STATUS_DEFERRED:
        return ""
    return note


def visible_review_note(submission: SongSubmission) -> str:
    """按当前状态过滤失效后未清理的历史备注（用于学生端 / 导出）。"""
    note = (submission.review_note or "").strip()
    if note == DEFAULT_INVALID_NOTE and submission.status != SongSubmission.STATUS_INVALID:
        return ""
    return note


def clear_stop_note(draw: SongDraw) -> bool:
    """清除「今日停跑顺延」瞬时备注，恢复停跑前的备注（无则清空）。"""
    if draw.note != STOP_DAY_NOTE:
        return False
    state = dict(draw.undo_state or {})
    draw.note = state.pop("stop_previous_note", "") or ""
    draw.undo_state = state
    return True


def _is_late_rejection(submission: SongSubmission) -> bool:
    """待播池 / 队列里的兜底驳回不走普通「撤销审核」。"""
    return (
        submission.status == SongSubmission.STATUS_REJECTED
        and (submission.undo_state or {}).get("action") == "late_reject"
    )


def can_undo_review(submission: SongSubmission) -> bool:
    """当前投稿是否允许撤销人工审核（与 ``undo_review`` 的前置守卫一致）。"""
    if _is_late_rejection(submission):
        return False
    if submission.status not in (
        SongSubmission.STATUS_APPROVED,
        SongSubmission.STATUS_REJECTED,
    ):
        return False
    if submission.season.status == SongSeason.STATUS_ARCHIVED:
        return False
    return True


def audit_song_snapshot(submission: SongSubmission) -> dict:
    from .services import student_real_name

    student = submission.student
    return {
        "id": submission.pk,
        "song_name": submission.title,
        "student_name": student_real_name(student),
        "grade": student.grade.label if student.grade_id else "",
        "class_name": student.klass.name if student.klass_id else "",
    }


def audit(
    season, actor, action: str, *, target_type: str = "", target_id=None,
    detail=None, submission: SongSubmission | None = None,
) -> None:
    """追加审计记录。改判的审计写入与业务变更一起提交或回滚。"""
    try:
        if submission is not None:
            detail = {**(detail or {}), "song_snapshot": audit_song_snapshot(submission)}
        SongAuditLog.objects.create(
            season=season, actor=actor if getattr(actor, "pk", None) else None,
            action=action, target_type=target_type, target_id=target_id,
            detail=detail or {},
        )
    except Exception:  # noqa: BLE001
        if action == "review_changed":
            raise


def review_change_action(submission: SongSubmission) -> str | None:
    if submission.season.status == SongSeason.STATUS_ARCHIVED or not submission.reviewed_at:
        return None
    if submission.status in SongSubmission.POOL_STATUSES:
        return "reject"
    if submission.status == SongSubmission.STATUS_REJECTED and not _is_late_rejection(submission):
        return "approve"
    return None


def change_review(season_id: int, submission_id: int, action: str, note: str, reviewer, version):
    from . import queue

    with transaction.atomic():
        season = SongSeason.objects.select_for_update(no_key=True).get(pk=season_id)
        submission = (
            SongSubmission.objects.select_for_update()
            .get(pk=submission_id, season=season)
        )
        submission.season = season
        if submission.updated_at != version:
            raise SongStateError("投稿状态已变化，请刷新后再试")
        if action != review_change_action(submission):
            raise SongStateError("该投稿当前不能改判")
        if action == "approve":
            return apply_review(submission_id, action, note, reviewer, change=True)
        if submission.status == SongSubmission.STATUS_APPROVED:
            return reject_pool_submission(submission_id, reviewer, note, change=True)

        item_id = SongQueueItem.objects.filter(
            season=season, submission=submission, status=SongQueueItem.STATUS_QUEUED,
        ).values_list("id", flat=True).first()
        if item_id is None:
            raise SongStateError("该投稿已不在待播队列，请刷新后再试")
        queue.reject_queued(item_id, reviewer, note, change=True)
        submission.refresh_from_db()
        return submission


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
        with transaction.atomic():
            notify(user, "songrequest", event, payload=payload)
    except Exception:  # noqa: BLE001
        pass


def notify_correction(submission: SongSubmission, note: str) -> None:
    """状态被撤销 / 更正时给学生发一条更正通知。"""
    _notify(submission.student.user, "correction", submission, {"note": note})


def notify_correction_user(user, *, title: str, note: str, group: str) -> None:
    """给用户发一条不带投稿对象的更正通知（资料 / 次数）。"""
    if user is None:
        return
    payload = {
        "type": "song_user",
        "title": title,
        "url": "/song",
        "group": group,
        "note": note,
    }
    try:
        with transaction.atomic():
            notify(user, "songrequest", "correction", payload=payload)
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


def apply_review(
    submission_id: int, action: str, note: str, reviewer, *, change: bool = False,
) -> SongSubmission:
    """教师人工审核：manual_pending → approved / rejected。"""
    if action not in ("approve", "reject"):
        raise SongStateError("未知的审核动作")
    note = (note or "").strip()
    if action == "reject" and not note:
        raise SongStateError("不通过必须填写理由")
    with transaction.atomic():
        season_id = SongSubmission.objects.values_list("season_id", flat=True).get(pk=submission_id)
        season = SongSeason.objects.select_for_update(no_key=True).get(pk=season_id)
        submission = (
            SongSubmission.objects.select_for_update(of=("self",))
            .select_related("student__user", "season")
            .get(pk=submission_id)
        )
        if season.status == SongSeason.STATUS_ARCHIVED:
            raise SongStateError("该学期已归档")
        if change:
            if action != "approve" or review_change_action(submission) != action:
                raise SongStateError("该投稿当前不能改判")
        elif submission.status != SongSubmission.STATUS_MANUAL_PENDING:
            raise SongStateError("这首投稿已不在人工审核队列里，请刷新后再试")
        if action == "approve":
            # 待审可多首，待播池 / 已排期仍每人同时最多一首；锁住学生档案防止并发连点。
            student = SongStudent.objects.select_for_update().get(pk=submission.student_id)
            if student.success_count >= _success_limit():
                raise SongStateError("该同学本学期已有一首歌被播放，不能再通过新的投稿")
            if SongSubmission.objects.filter(
                student_id=submission.student_id,
                status__in=SongSubmission.POOL_STATUSES,
            ).exclude(pk=submission.pk).exists():
                raise SongStateError(
                    "该同学已有一首歌在待播池 / 已排期，请先处理那首歌后再通过这首"
                )
        submission.status = (
            SongSubmission.STATUS_APPROVED if action == "approve" else SongSubmission.STATUS_REJECTED
        )
        submission.review_note = note[:500]
        submission.reviewed_by = reviewer
        submission.reviewed_at = timezone.now()
        submission.save(update_fields=[
            "status", "review_note", "reviewed_by", "reviewed_at", "updated_at",
        ])
        detail = {"title": submission.title, "artist": submission.artist, "note": note[:500]}
        if change:
            detail.update(before="reject", after="approve", source="manual")
        audit(
            submission.season, reviewer, "review_changed" if change else action,
            target_type="submission", target_id=submission.pk, submission=submission,
            detail=detail,
        )
        event = "approved" if action == "approve" else "rejected"
        _notify(submission.student.user, event, submission, {"note": submission.review_note})
        if action == "approve" and season.status == SongSeason.STATUS_ACTIVE:
            from . import queue

            transaction.on_commit(lambda: queue.refill(season), robust=True)
    return submission


def normalize_rejection_note(note: str) -> str:
    reason = (note or "").strip()[:500]
    if not reason:
        raise SongStateError("审核不通过必须填写理由")
    return reason


def _late_reject_locked(
    submission: SongSubmission,
    actor,
    reason: str,
    *,
    source: str,
    now,
    item_id: int | None = None,
    change: bool = False,
) -> SongSubmission:
    """在已锁住学期与投稿的事务里执行待播阶段的人工驳回。"""
    submission.status = SongSubmission.STATUS_REJECTED
    submission.review_note = reason
    submission.reviewed_by = actor if getattr(actor, "pk", None) else None
    submission.reviewed_at = now
    submission.undo_state = {
        "action": "late_reject",
        "source": source,
        "at": now.isoformat(),
    }
    submission.save(update_fields=[
        "status", "review_note", "reviewed_by", "reviewed_at", "undo_state", "updated_at",
    ])
    detail = {
        "title": submission.title,
        "artist": submission.artist,
        "note": reason,
        "source": source,
    }
    if item_id is not None:
        detail["queue_item"] = item_id
    if change:
        detail.update(before="approve", after="reject")
    audit(
        submission.season, actor, "review_changed" if change else "reject",
        target_type="submission", target_id=submission.pk, submission=submission, detail=detail,
    )
    _notify(submission.student.user, "rejected", submission, {"note": reason})
    return submission


def reject_pool_submission(
    submission_id: int, actor, note: str, *, change: bool = False,
) -> SongSubmission:
    """教师兜底驳回待播池里的歌曲：approved → rejected，不自动回到审核队列。"""
    reason = normalize_rejection_note(note)
    with transaction.atomic():
        season_id = SongSubmission.objects.values_list("season_id", flat=True).get(pk=submission_id)
        season = SongSeason.objects.select_for_update(no_key=True).get(pk=season_id)
        submission = (
            SongSubmission.objects.select_for_update(of=("self",))
            .select_related("student__user", "season")
            .get(pk=submission_id)
        )
        if season.status == SongSeason.STATUS_ARCHIVED:
            raise SongStateError("该学期已归档")
        if submission.status != SongSubmission.STATUS_APPROVED:
            raise SongStateError("歌曲已不在待播池中，请刷新后再试")
        _late_reject_locked(
            submission, actor, reason, source="pool", now=timezone.now(), change=change,
        )
    return submission


def appeal_ai_rejection(submission: SongSubmission, user) -> SongSubmission:
    """AI 打回后申请人工复核（每首一次）→ 回到人工队列。"""
    with transaction.atomic():
        season = SongSeason.objects.select_for_update(no_key=True).get(pk=submission.season_id)
        if season.status == SongSeason.STATUS_ARCHIVED or season.suspended:
            raise SongStateError("当前学期已归档或中止")
        submission = (
            SongSubmission.objects.select_for_update(of=("self",))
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
            target_type="submission", target_id=submission.pk, submission=submission,
        )
    notify_reviewers(submission, actor=user)
    return submission


def withdraw_submission(submission: SongSubmission, user) -> SongSubmission:
    """本人撤回：审核中 / 待播 / 已排期（播放前）都可撤回。

    已排期的撤回会立刻在该班重抽一首补位；该班没有候选则本次空缺。
    """
    with transaction.atomic():
        SongSeason.objects.select_for_update(no_key=True).get(pk=submission.season_id)
        submission = (
            SongSubmission.objects.select_for_update(of=("self",))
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
        previous_status = submission.status
        was_scheduled = previous_status == SongSubmission.STATUS_SCHEDULED
        submission.undo_state = {
            "action": "withdraw",
            "previous_status": previous_status,
            "at": timezone.now().isoformat(),
        }
        submission.status = SongSubmission.STATUS_WITHDRAWN
        submission.review_note = "本人撤回"
        submission.save(update_fields=[
            "status", "review_note", "undo_state", "updated_at",
        ])
        audit(
            submission.season, user, "withdraw",
            target_type="submission", target_id=submission.pk, submission=submission,
        )
        if was_scheduled:
            from .queue import on_submission_withdrawn

            on_submission_withdrawn(submission, user)
    return submission


def restore_withdrawn(submission_id: int, actor) -> SongSubmission:
    """管理端恢复学生撤回的投稿：回到待播池 / 待人工审核，不恢复原排期。"""
    with transaction.atomic():
        season_id = SongSubmission.objects.values_list("season_id", flat=True).get(pk=submission_id)
        SongSeason.objects.select_for_update(no_key=True).get(pk=season_id)
        submission = (
            SongSubmission.objects.select_for_update(of=("self",))
            .select_related("student__user", "season")
            .get(pk=submission_id)
        )
        if submission.season.status == SongSeason.STATUS_ARCHIVED:
            raise SongStateError("该学期已归档，不能恢复投稿")
        if submission.status != SongSubmission.STATUS_WITHDRAWN:
            raise SongStateError("只有已撤回的投稿可以恢复")
        state = dict(submission.undo_state or {})
        previous = state.get("previous_status")
        if previous == SongSubmission.STATUS_APPROVED:
            target = SongSubmission.STATUS_APPROVED
        elif previous == SongSubmission.STATUS_SCHEDULED:
            # 原排期已被补位，不能回滚；回到待播池等老师重新排。
            target = SongSubmission.STATUS_APPROVED
        elif previous == SongSubmission.STATUS_MANUAL_PENDING:
            target = SongSubmission.STATUS_MANUAL_PENDING
        else:
            # AI 初审中的撤回不重新跑 AI，交给人工。
            target = SongSubmission.STATUS_MANUAL_PENDING
        if target in SongSubmission.POOL_STATUSES:
            # 待审可多首；待播池 / 已排期仍限每人一首，且被播放后不再收新歌。
            student = SongStudent.objects.select_for_update().get(pk=submission.student_id)
            if student.success_count >= _success_limit():
                raise SongStateError("该同学本学期已有一首歌被播放，不能再恢复这首")
            if SongSubmission.objects.filter(
                student_id=submission.student_id,
                status__in=SongSubmission.POOL_STATUSES,
            ).exclude(pk=submission.pk).exists():
                raise SongStateError(
                    "该同学已有一首歌在待播池 / 已排期，请先处理那首歌后再恢复这首"
                )
        submission.status = target
        submission.review_note = ""
        submission.undo_state = {}
        submission.save(update_fields=["status", "review_note", "undo_state", "updated_at"])
        audit(
            submission.season, actor, "restore_withdrawn",
            target_type="submission", target_id=submission.pk, submission=submission,
            detail={"previous_status": previous, "target": target},
        )
    notify_correction(
        submission,
        "老师恢复了你的投稿" + ("，已回到待播池" if target == SongSubmission.STATUS_APPROVED else "，请等待审核"),
    )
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
        # 广播台只能确认「今天已排期」的歌曲。顺延件必须先由 ensure_day 排到
        # 今天，避免把另一天的名额直接补成今天的第二首。
        today = song_today()
        if draw.scheduled_date != today:
            raise SongStateError("只能标记今天排期的歌曲为已播放；顺延歌曲请先刷新今日排期")
        now = timezone.now()
        submission = draw.submission
        submission.status = SongSubmission.STATUS_PLAYED
        submission.played_at = now
        submission.save(update_fields=["status", "played_at", "updated_at"])
        SongStudent.objects.filter(pk=submission.student_id).update(
            success_count=F("success_count") + 1,
        )
        draw.status = SongDraw.STATUS_PLAYED
        draw.scheduled_date = draw.scheduled_date or song_today(now)
        draw.decided_by = actor
        draw.decided_at = now
        draw.save(update_fields=["status", "scheduled_date", "decided_by", "decided_at"])
        if draw.klass_id:
            draw.klass.last_played_at = now
            draw.klass.save(update_fields=["last_played_at"])
        audit(
            draw.week.season, actor, "played",
            target_type="draw", target_id=draw.pk, submission=submission,
            detail={"title": submission.title, "artist": submission.artist},
        )
    _notify(submission.student.user, "played", submission, {"date": draw.scheduled_date.isoformat() if draw.scheduled_date else ""})
    return draw


def undo_played(draw_id: int, actor) -> SongDraw:
    """撤销「已播放」：歌曲回待播、学生成功次数 -1、发更正通知。"""
    with transaction.atomic():
        locked = SongDraw.objects.select_for_update().filter(pk=draw_id).first()
        if locked is None:
            raise SongDraw.DoesNotExist
        draw = SongDraw.objects.select_related(
            "submission__student__user", "klass", "grade", "week__season",
        ).get(pk=locked.pk)
        if draw.status != SongDraw.STATUS_PLAYED:
            raise SongStateError("只有已播放的记录可以撤销")
        submission = draw.submission
        if submission is None or submission.status != SongSubmission.STATUS_PLAYED:
            raise SongStateError("这条记录没有可撤销的播放")
        now = timezone.now()
        submission.status = SongSubmission.STATUS_SCHEDULED
        submission.played_at = None
        submission.save(update_fields=["status", "played_at", "updated_at"])
        SongStudent.objects.filter(pk=submission.student_id).update(
            success_count=Greatest(F("success_count") - 1, 0),
        )
        draw.status = SongDraw.STATUS_SCHEDULED if draw.scheduled_date else SongDraw.STATUS_DEFERRED
        draw.decided_by = actor
        draw.decided_at = now
        draw.undo_state = {}
        draw.save(update_fields=[
            "status", "decided_by", "decided_at", "undo_state",
        ])
        audit(
            draw.week.season, actor, "undo_played",
            target_type="draw", target_id=draw.pk, submission=submission,
            detail={"title": submission.title, "artist": submission.artist},
        )
    notify_correction(submission, "老师撤销了播放标记，你的歌曲回到待播状态")
    return draw


def undo_invalid(draw_id: int, actor) -> SongDraw:
    """撤销「链接失效」：补位曲回待播池，原曲恢复已排期。"""
    with transaction.atomic():
        locked = SongDraw.objects.select_for_update().filter(pk=draw_id).first()
        if locked is None:
            raise SongDraw.DoesNotExist
        draw = SongDraw.objects.select_related(
            "submission__student__user", "klass", "grade", "week__season",
        ).get(pk=locked.pk)
        state = dict(draw.undo_state or {})
        if state.get("action") != "invalid":
            raise SongStateError("这条记录没有可撤销的链接失效操作")
        old_id = state.get("submission")
        if not old_id:
            raise SongStateError("当时没有可恢复的歌曲")
        old = (
            SongSubmission.objects.select_for_update(of=("self",))
            .select_related("student__user")
            .filter(pk=old_id)
            .first()
        )
        if old is None:
            raise SongStateError("原歌曲已不存在")
        if old.status != SongSubmission.STATUS_INVALID:
            raise SongStateError("原歌曲状态已变化，不能撤销")
        refill = draw.submission
        if refill is not None and refill.status == SongSubmission.STATUS_PLAYED:
            raise SongStateError("补位歌曲已经播放，不能撤销")
        if SongSubmission.objects.filter(
            student_id=old.student_id,
            status__in=SongSubmission.POOL_STATUSES,
        ).exclude(pk=old.pk).exists():
            raise SongStateError("该同学已有其他待播 / 已排期歌曲，不能恢复这首")
        student = SongStudent.objects.select_for_update().get(pk=old.student_id)
        if student.success_count >= _success_limit():
            raise SongStateError("该同学本学期已有一首歌被播放，不能恢复这首")
        now = timezone.now()
        if refill is not None and refill.pk != old.pk and refill.status == SongSubmission.STATUS_SCHEDULED:
            refill.status = SongSubmission.STATUS_APPROVED
            refill.save(update_fields=["status", "updated_at"])
            notify_correction(refill, "你的歌曲回到待播池")
        old.status = SongSubmission.STATUS_SCHEDULED
        old.review_note = state.get("previous_review_note", "") or ""
        old.save(update_fields=["status", "review_note", "updated_at"])
        # 撤销失效 = 退款的反向：把链接失效时退还的投稿额度重新占回去。
        from .services import restore_quota_for_invalid_undo

        restore_quota_for_invalid_undo(old, actor=actor)
        draw.submission = old
        draw.klass_id = state.get("klass") or draw.klass_id
        draw.status = SongDraw.STATUS_SCHEDULED if draw.scheduled_date else SongDraw.STATUS_DEFERRED
        draw.note = state.get("previous_note", "") or ""
        # 退回上一步的撤销状态（连续失效的撤销链）；没有上一步就清空。
        draw.undo_state = dict(state.get("prev") or {})
        draw.decided_by = actor
        draw.decided_at = now
        draw.save(update_fields=[
            "submission", "klass", "status", "note", "undo_state", "decided_by", "decided_at",
        ])
        audit(
            draw.week.season, actor, "undo_invalid",
            target_type="draw", target_id=draw.pk, submission=old,
            detail={"submission": old.pk},
        )
    notify_correction(old, "链接失效标记已撤销，歌曲恢复待播")
    return draw


def undo_review(submission_id: int, reviewer) -> SongSubmission:
    """撤销人工审核：通过 / 不通过都回到待人工审核。"""
    with transaction.atomic():
        season_id = SongSubmission.objects.values_list("season_id", flat=True).get(pk=submission_id)
        SongSeason.objects.select_for_update(no_key=True).get(pk=season_id)
        submission = (
            SongSubmission.objects.select_for_update(of=("self",))
            .select_related("student__user", "season")
            .get(pk=submission_id)
        )
        if submission.season.status == SongSeason.STATUS_ARCHIVED:
            raise SongStateError("该学期已归档，不能撤销审核")
        if _is_late_rejection(submission):
            raise SongStateError("该歌曲已在待播阶段被审核不通过，不能撤销审核")
        if submission.status not in (
            SongSubmission.STATUS_APPROVED,
            SongSubmission.STATUS_REJECTED,
        ):
            raise SongStateError("只有待播放 / 审核未通过的投稿可以撤销审核")
        submission.status = SongSubmission.STATUS_MANUAL_PENDING
        submission.review_note = ""
        submission.reviewed_by = None
        submission.reviewed_at = None
        submission.save(update_fields=[
            "status", "review_note", "reviewed_by", "reviewed_at", "updated_at",
        ])
        audit(
            submission.season, reviewer, "undo_review",
            target_type="submission", target_id=submission.pk, submission=submission,
            detail={"title": submission.title, "artist": submission.artist},
        )
    notify_correction(submission, "审核结果已更正，请等待重新审核")
    return submission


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
        # 连续多次「链接失效」把上一次的 undo_state 挂在 prev 里（撤销链）——
        # 每步都能分别撤销，不再被后一次覆盖。
        draw.undo_state = {
            "action": "invalid",
            "submission": submission.pk if submission is not None else None,
            "klass": draw.klass_id,
            "scheduled_date": draw.scheduled_date.isoformat() if draw.scheduled_date else None,
            "status": draw.status,
            "previous_note": draw.note or "",
            "previous_review_note": (submission.review_note or "") if submission is not None else "",
            "at": now.isoformat(),
            "prev": dict(draw.undo_state or {}),
        }
        if submission is not None:
            submission.status = SongSubmission.STATUS_INVALID
            submission.review_note = (note or "播放当日链接失效")[:500]
            submission.save(update_fields=["status", "review_note", "updated_at"])
            _notify(submission.student.user, "invalid", submission, {"note": submission.review_note})
            # 用户口径（2026-12-17）：「链接失效」= 踢出待播池 + 退还投稿额度。
            # 同事务、按流水幂等（同一首重复点只退一次，撤销失效会反向补回）。
            from .services import refund_quota_for_invalid

            refund_quota_for_invalid(submission, actor=actor)
        draw.status = SongDraw.STATUS_INVALID
        draw.decided_by = actor
        draw.decided_at = now
        draw.note = (note or "链接失效")[:300]
        draw.save(update_fields=["status", "decided_by", "decided_at", "note", "undo_state"])
        audit(
            draw.week.season, actor, "invalid",
            target_type="draw", target_id=draw.pk, submission=submission,
            detail={"submission": submission.pk if submission else None},
        )
        # 作废后补位：同班下一首 → 同年级下一班 → 空缺。和“标记失效”放同一
        # 事务：补位失败时整体回滚，不留下无法重试的 invalid 半截状态。
        from .draw import refill_draw

        refill_draw(draw.pk, actor=actor, reason="invalid")
        refreshed = SongDraw.objects.get(pk=draw.pk)
        state = dict(refreshed.undo_state or {})
        state.update({
            "refill_submission": refreshed.submission_id,
            "refill_klass": refreshed.klass_id,
            "refill_status": refreshed.status,
        })
        refreshed.undo_state = state
        refreshed.note = (
            "原曲链接失效，已补位" if refreshed.submission_id
            else "原曲链接失效，暂无候选"
        )
        refreshed.save(update_fields=["undo_state", "note"])
        return refreshed


def stop_day(season, day, actor) -> int:
    """今日停跑：落停跑日记录，当天未播放的 draw 顺延。

    停跑日是幂等的；``ensure_day`` 看到记录后当天不会再排歌，直到
    :func:`resume_day` 删除记录（页面上的「本日继续播放」）。
    """
    with transaction.atomic():
        # 与 ensure_day 共用学期行锁：避免「停跑刚写入、排期又排进今天」。
        SongSeason.objects.select_for_update(no_key=True).filter(pk=season.pk).first()
        _, created = SongDayStop.objects.get_or_create(
            season=season, date=day, defaults={"stopped_by": actor},
        )
        if not created:
            return 0
        # 只顺延「真有歌且未处理」的排期；空缺（vacant）不是歌，不能跟着顺延 ——
        # 旧逻辑把 vacant 也改 deferred，空缺就一天接一天连续占日（同事 2026-12-17 发现）。
        draws = list(
            SongDraw.objects.select_for_update()
            .filter(
                week__season=season,
                scheduled_date=day,
                status=SongDraw.STATUS_SCHEDULED,
            )
        )
        now = timezone.now()
        for draw in draws:
            state = dict(draw.undo_state or {})
            state["stop_previous_note"] = draw.note or ""
            draw.undo_state = state
            draw.status = SongDraw.STATUS_DEFERRED
            draw.deferred_from = day
            draw.scheduled_date = None
            draw.decided_by = actor
            draw.decided_at = now
            draw.note = STOP_DAY_NOTE
            draw.save(update_fields=[
                "status", "deferred_from", "scheduled_date", "decided_by", "decided_at",
                "note", "undo_state",
            ])
        audit(
            season, actor, "stop",
            target_type="day", detail={"date": day.isoformat(), "count": len(draws)},
        )
    return len(draws)


def resume_day(season, day, actor) -> int:
    """本日继续播放：删除停跑记录并重新排期；不是跑操日则只删记录。"""
    with transaction.atomic():
        SongSeason.objects.select_for_update(no_key=True).filter(pk=season.pk).first()
        deleted, _ = SongDayStop.objects.filter(season=season, date=day).delete()
        if not deleted:
            return 0
        # 撤销停跑时清掉停跑写入的瞬时备注（恢复停跑前备注），
        # 否则恢复播放后广播台/学生端仍显示「今日停跑顺延」。
        stopped_draws = list(
            SongDraw.objects.select_for_update().filter(
                week__season=season, deferred_from=day,
            )
        )
        for draw in stopped_draws:
            if clear_stop_note(draw):
                draw.save(update_fields=["note", "undo_state"])
        audit(
            season, actor, "resume",
            target_type="day", detail={"date": day.isoformat()},
        )
        if season.is_running_on(day):
            from .draw import ensure_day

            return len(ensure_day(season, day))
    return 0
