"""跑操点歌 · 待播队列（水位 K + 年级轮转 + 原位补位）。

新模型（2026-12 重构，取代「按周切名额」的 SongWeek / SongDraw）：

- 队列条目 ``SongQueueItem``：``position`` 严格递增（队尾追加 = max + 1；
  原位补位继承被替换条目的 position）；``status`` ∈ queued / played /
  invalid / withdrawn / replaced；
- **水位 K**（``SongSeason.queue_target_size``，默认 8）：队列里 queued 不足 K
  且池里有 approved 歌 → 自动往队尾补水；
- **年级轮转游标** ``SongSeason.last_queued_grade``：从「上次入列年级」的
  下一个启用年级开始环形扫描，抽到就更新游标；一整圈都没候选就停手（游标
  不动）。**原位补位绝不推进游标**；
- **选班**：同年级里「有效次数最少」的班（有效次数 = 该班 queued + played
  的条目数，实时算）；并列按 sort / id；
- **原位补位**：链接失效 / 学生撤回 / 教师重抽 / 学生改班 → 原条目保留
  （invalid / withdrawn / replaced），同一个 position 新建一条 queued
  （``replaces`` 指向原条目），历史与补位链完整保留；
- **撤销**：补位歌未播 → 可撤销（补位条目 → replaced、投稿回待播池，原条目
  恢复 queued）；补位歌已播 → 禁止撤销（防止同一位置出现两条已播/待播）；
- **导出快照**：导出时记下 queued 的歌曲 ID 有序列表；之后只比较「还没播的
  那段前缀」，队尾自动补水不误报。

锁顺序约定（防死锁）：``SongSeason`` 行 → ``SongQueueItem`` 行 →
``SongSubmission`` / ``SongStudent`` 行。
"""
from __future__ import annotations

import random

from django.db import transaction
from django.db.models import Count, F, Max, Q
from django.db.models.functions import Greatest
from django.utils import timezone

from . import lifecycle
from .models import (
    SongClass,
    SongGrade,
    SongQueueExport,
    SongQueueItem,
    SongSeason,
    SongStudent,
    SongSubmission,
)

QUEUED = SongQueueItem.STATUS_QUEUED
PLAYED = SongQueueItem.STATUS_PLAYED
INVALID = SongQueueItem.STATUS_INVALID
WITHDRAWN = SongQueueItem.STATUS_WITHDRAWN
REPLACED = SongQueueItem.STATUS_REPLACED


# --------------------------------------------------------------------------- #
# 读：队列 / 有效次数 / 候选
# --------------------------------------------------------------------------- #
def queued_items(season):
    """待播队列（按 position 升序）。"""
    return SongQueueItem.objects.filter(season=season, status=QUEUED).order_by("position", "id")


def queued_count(season) -> int:
    return SongQueueItem.objects.filter(season=season, status=QUEUED).count()


def effective_class_count(season, klass_id) -> int:
    """某班「有效次数」= queued + played 条目数（实时算，不存冗余字段）。"""
    return SongQueueItem.objects.filter(
        season=season, klass_id=klass_id,
        status__in=SongQueueItem.EFFECTIVE_STATUSES,
    ).count()


def next_position(season) -> int:
    last = SongQueueItem.objects.filter(season=season).aggregate(m=Max("position"))["m"]
    return (last or 0) + 1


def candidate_submissions(season, klass, *, exclude_ids=None):
    """某班可入队的候选：approved 且该同学本学期还没播放过。"""
    qs = SongSubmission.objects.filter(
        season=season,
        student__klass=klass,
        status=SongSubmission.STATUS_APPROVED,
        student__success_count=0,
    )
    if exclude_ids:
        qs = qs.exclude(pk__in=list(exclude_ids))
    return qs


def pick_class(season, grade, *, exclude_ids=None) -> SongClass | None:
    """同年级里选「有效次数最少」且有候选的班（并列按 sort / id）。"""
    if grade is None or not grade.active:
        return None
    classes = list(SongClass.objects.filter(grade=grade, active=True).order_by("sort", "id"))
    if not classes:
        return None
    counts = {
        row["klass_id"]: row["n"]
        for row in SongQueueItem.objects.filter(
            season=season, klass__in=classes,
            status__in=SongQueueItem.EFFECTIVE_STATUSES,
        ).values("klass_id").annotate(n=Count("id"))
    }
    best = None
    best_key = None
    for klass in classes:
        if not candidate_submissions(season, klass, exclude_ids=exclude_ids).exists():
            continue
        key = (counts.get(klass.pk, 0), klass.sort, klass.pk)
        if best_key is None or key < best_key:
            best, best_key = klass, key
    return best


def _next_grade_with_class(season, *, exclude_ids=None):
    """从 last_queued_grade 的下一个启用年级起环形扫描，返回 (grade, klass) 或 None。"""
    grades = list(SongGrade.objects.filter(season=season, active=True).order_by("sort", "id"))
    if not grades:
        return None
    ids = [grade.pk for grade in grades]
    last = season.last_queued_grade_id
    start = ids.index(last) if last in ids else -1
    for offset in range(1, len(grades) + 1):
        grade = grades[(start + offset) % len(grades)]
        klass = pick_class(season, grade, exclude_ids=exclude_ids)
        if klass is not None:
            return grade, klass
    return None


def _assign_submission(season, klass, *, exclude_ids=None) -> SongSubmission | None:
    """从该班候选里随机锁一首，标为 scheduled。"""
    ids = list(
        candidate_submissions(season, klass, exclude_ids=exclude_ids).values_list("id", flat=True)
    )
    if not ids:
        return None
    random.shuffle(ids)
    for sid in ids:
        submission = (
            SongSubmission.objects.select_for_update(of=("self",))
            .filter(
                pk=sid,
                status=SongSubmission.STATUS_APPROVED,
                student__success_count=0,
            )
            .first()
        )
        if submission is not None:
            return submission
    return None


# --------------------------------------------------------------------------- #
# 写：入列 / 补水（调用方须已锁 SongSeason 行）
# --------------------------------------------------------------------------- #
def _create_queued_item(
    season, *, position, grade, klass, submission, replaces=None, note="",
) -> SongQueueItem:
    item = SongQueueItem.objects.create(
        season=season, position=position, grade=grade, klass=klass,
        submission=submission, status=QUEUED, replaces=replaces, note=note,
    )
    submission.status = SongSubmission.STATUS_SCHEDULED
    submission.save(update_fields=["status", "updated_at"])
    return item


def _enqueue_locked(season, *, exclude_ids=None) -> SongQueueItem | None:
    """队尾追加一首（推进年级游标）。没有候选返回 None，游标不动。"""
    picked = _next_grade_with_class(season, exclude_ids=exclude_ids)
    if picked is None:
        return None
    grade, klass = picked
    submission = _assign_submission(season, klass, exclude_ids=exclude_ids)
    if submission is None:
        return None
    item = _create_queued_item(
        season, position=next_position(season), grade=grade, klass=klass, submission=submission,
    )
    season.last_queued_grade = grade
    season.save(update_fields=["last_queued_grade"])
    return item


def _refill_locked(season, *, target=None) -> list[SongQueueItem]:
    target = season.queue_target_size if target is None else target
    added: list[SongQueueItem] = []
    while queued_count(season) < target:
        item = _enqueue_locked(season)
        if item is None:
            break
        added.append(item)
    return added


def refill(season, *, target=None) -> list[SongQueueItem]:
    """把待播队列补到水位 K（默认 queue_target_size）。幂等，锁学期行。"""
    with transaction.atomic():
        locked = SongSeason.objects.select_for_update().get(pk=season.pk)
        return _refill_locked(locked, target=target)


def enqueue_one(season) -> SongQueueItem | None:
    """管理员手动「补充抽取」：队尾再追加一首（不受水位限制）。"""
    with transaction.atomic():
        locked = SongSeason.objects.select_for_update().get(pk=season.pk)
        return _enqueue_locked(locked)


def _in_place_refill_locked(season, *, original: SongQueueItem, actor=None) -> SongQueueItem | None:
    """原位补位：同年级按有效次数最少重抽一首，继承原 position、replaces 指向原条目。"""
    if not original.grade.active:
        return None
    exclude = {original.submission_id} if original.submission_id else set()
    klass = pick_class(season, original.grade, exclude_ids=exclude)
    if klass is None:
        return None
    submission = _assign_submission(season, klass, exclude_ids=exclude)
    if submission is None:
        return None
    return _create_queued_item(
        season, position=original.position, grade=original.grade, klass=klass,
        submission=submission, replaces=original,
    )


def _lock_season_for_item(item_id: int) -> tuple[SongSeason, SongQueueItem]:
    """锁顺序：先学期行、再条目行。"""
    season_id = SongQueueItem.objects.filter(pk=item_id).values_list("season_id", flat=True).first()
    if season_id is None:
        raise SongQueueItem.DoesNotExist
    season = SongSeason.objects.select_for_update().get(pk=season_id)
    item = (
        SongQueueItem.objects.select_for_update()
        .select_related("grade", "klass", "submission__student__user", "replaces")
        .get(pk=item_id)
    )
    return season, item


# --------------------------------------------------------------------------- #
# 广播台：已播放 / 链接失效 及其撤销
# --------------------------------------------------------------------------- #
def mark_played(item_id: int, actor) -> SongQueueItem:
    """广播台「已播放」：只认队首；投稿 → played，学生成功次数 +1，然后补水。"""
    with transaction.atomic():
        season, item = _lock_season_for_item(item_id)
        if item.status == PLAYED:
            return item
        if item.status != QUEUED:
            raise lifecycle.SongStateError("只有待播队列里的歌曲可以标记为已播放")
        if item.submission_id is None:
            raise lifecycle.SongStateError("这一条没有可播放的歌曲")
        head_id = queued_items(season).values_list("pk", flat=True).first()
        if head_id != item.pk:
            raise lifecycle.SongStateError("只能确认队首的歌曲；请按队列顺序播放")
        now = timezone.now()
        submission = item.submission
        submission.status = SongSubmission.STATUS_PLAYED
        submission.played_at = now
        submission.save(update_fields=["status", "played_at", "updated_at"])
        SongStudent.objects.filter(pk=submission.student_id).update(
            success_count=F("success_count") + 1,
        )
        item.status = PLAYED
        item.played_at = now
        item.decided_by = actor if getattr(actor, "pk", None) else None
        item.decided_at = now
        item.save(update_fields=["status", "played_at", "decided_by", "decided_at", "updated_at"])
        if item.klass_id:
            SongClass.objects.filter(pk=item.klass_id).update(last_played_at=now)
        lifecycle.audit(
            season, actor, "played",
            target_type="queue", target_id=item.pk,
            detail={"title": submission.title, "artist": submission.artist},
        )
        _refill_locked(season)
    lifecycle._notify(  # noqa: SLF001 —— 与 lifecycle 同域的站内通知
        submission.student.user, "played", submission,
        {"date": song_date_str(now)},
    )
    return item


def song_date_str(value) -> str:
    """播放时间 → 本地日期字符串（展示 / 通知用）。"""
    from .timeutils import SONG_TZ

    return timezone.localtime(value, SONG_TZ).date().isoformat()


def undo_played(item_id: int, actor) -> SongQueueItem:
    """撤销「已播放」：只允许最近一次播放（防乱序）；歌曲回待播队列。"""
    with transaction.atomic():
        season, item = _lock_season_for_item(item_id)
        if item.status != PLAYED:
            raise lifecycle.SongStateError("只有已播放的记录可以撤销")
        last_played = (
            SongQueueItem.objects.filter(season=season, status=PLAYED)
            .order_by("-played_at", "-id")
            .first()
        )
        if last_played is None or last_played.pk != item.pk:
            raise lifecycle.SongStateError("只能撤销最近一次播放（防止乱序）")
        submission = item.submission
        if submission is None or submission.status != SongSubmission.STATUS_PLAYED:
            raise lifecycle.SongStateError("这条记录没有可撤销的播放")
        now = timezone.now()
        submission.status = SongSubmission.STATUS_SCHEDULED
        submission.played_at = None
        submission.save(update_fields=["status", "played_at", "updated_at"])
        SongStudent.objects.filter(pk=submission.student_id).update(
            success_count=Greatest(F("success_count") - 1, 0),
        )
        item.status = QUEUED
        item.played_at = None
        item.decided_by = actor if getattr(actor, "pk", None) else None
        item.decided_at = now
        item.save(update_fields=["status", "played_at", "decided_by", "decided_at", "updated_at"])
        lifecycle.audit(
            season, actor, "undo_played",
            target_type="queue", target_id=item.pk,
            detail={"title": submission.title, "artist": submission.artist},
        )
    lifecycle.notify_correction(submission, "老师撤销了播放标记，你的歌曲回到待播队列")
    return item


def mark_invalid(item_id: int, actor, note: str = "") -> SongQueueItem:
    """广播台「链接失效」：原条目 → invalid（投稿 → invalid、退额度），
    同位置同年级原位补位；该年级没有候选 → 退到队尾补水。"""
    with transaction.atomic():
        season, item = _lock_season_for_item(item_id)
        if item.status == INVALID:
            return item
        if item.status != QUEUED:
            raise lifecycle.SongStateError("只有待播队列里的歌曲可以标记为链接失效")
        now = timezone.now()
        submission = item.submission
        if submission is not None:
            submission.status = SongSubmission.STATUS_INVALID
            submission.review_note = (note or "播放当日链接失效")[:500]
            submission.save(update_fields=["status", "review_note", "updated_at"])
            lifecycle._notify(  # noqa: SLF001
                submission.student.user, "invalid", submission,
                {"note": submission.review_note},
            )
            from .services import refund_quota_for_invalid

            refund_quota_for_invalid(submission, actor=actor)
        item.status = INVALID
        item.decided_by = actor if getattr(actor, "pk", None) else None
        item.decided_at = now
        item.note = (note or "链接失效")[:300]
        item.save(update_fields=["status", "decided_by", "decided_at", "note", "updated_at"])
        lifecycle.audit(
            season, actor, "invalid",
            target_type="queue", target_id=item.pk,
            detail={"submission": submission.pk if submission else None},
        )
        replacement = _in_place_refill_locked(season, original=item, actor=actor)
        if replacement is None:
            _refill_locked(season)
    return item


def undo_invalid(item_id: int, actor) -> SongQueueItem:
    """撤销「链接失效」：补位歌未播 → 补位条目退回、原条目恢复 queued；
    补位歌已播 → 禁止撤销。"""
    with transaction.atomic():
        season, item = _lock_season_for_item(item_id)
        if item.status != INVALID:
            raise lifecycle.SongStateError("这条记录没有可撤销的链接失效操作")
        if item.replacements.filter(status=PLAYED).exists():
            raise lifecycle.SongStateError("补位歌曲已经播放，不能撤销链接失效")
        submission = (
            SongSubmission.objects.select_for_update()
            .select_related("student__user")
            .filter(pk=item.submission_id)
            .first()
        )
        if submission is None:
            raise lifecycle.SongStateError("原歌曲已不存在")
        if submission.status != SongSubmission.STATUS_INVALID:
            raise lifecycle.SongStateError("原歌曲状态已变化，不能撤销")
        replacement = item.replacements.filter(status=QUEUED).order_by("-id").first()
        if replacement is not None:
            refill_sub = replacement.submission
            if refill_sub is not None and refill_sub.status == SongSubmission.STATUS_SCHEDULED:
                refill_sub.status = SongSubmission.STATUS_APPROVED
                refill_sub.save(update_fields=["status", "updated_at"])
                lifecycle.notify_correction(refill_sub, "你的歌曲回到待播池")
            replacement.status = REPLACED
            replacement.decided_by = actor if getattr(actor, "pk", None) else None
            replacement.decided_at = timezone.now()
            replacement.note = "撤销链接失效，退回待播池"
            replacement.save(update_fields=["status", "decided_by", "decided_at", "note", "updated_at"])
        if SongSubmission.objects.filter(
            student_id=submission.student_id, status__in=SongSubmission.POOL_STATUSES,
        ).exclude(pk=submission.pk).exists():
            raise lifecycle.SongStateError("该同学已有其他待播 / 已排期歌曲，不能恢复这首")
        student = SongStudent.objects.select_for_update().get(pk=submission.student_id)
        if student.success_count >= lifecycle._success_limit():  # noqa: SLF001
            raise lifecycle.SongStateError("该同学本学期已有一首歌被播放，不能恢复这首")
        submission.status = SongSubmission.STATUS_SCHEDULED
        submission.review_note = ""
        submission.save(update_fields=["status", "review_note", "updated_at"])
        from .services import restore_quota_for_invalid_undo

        restore_quota_for_invalid_undo(submission, actor=actor)
        item.status = QUEUED
        item.decided_by = actor if getattr(actor, "pk", None) else None
        item.decided_at = timezone.now()
        item.save(update_fields=["status", "decided_by", "decided_at", "updated_at"])
        lifecycle.audit(
            season, actor, "undo_invalid",
            target_type="queue", target_id=item.pk,
            detail={"submission": submission.pk},
        )
    lifecycle.notify_correction(submission, "链接失效标记已撤销，歌曲恢复待播")
    return item


# --------------------------------------------------------------------------- #
# 原位重抽 / 撤销重抽
# --------------------------------------------------------------------------- #
def redraw(item_id: int, actor) -> SongQueueItem | None:
    """原位重抽：原条目 → replaced（投稿回待播池），同位置同年级另抽一首。"""
    with transaction.atomic():
        season, item = _lock_season_for_item(item_id)
        if item.status == PLAYED:
            raise lifecycle.SongStateError("已播放的条目不能重抽")
        if item.status != QUEUED:
            raise lifecycle.SongStateError("只有待播中的条目可以重抽")
        now = timezone.now()
        old = item.submission
        if old is not None and old.status == SongSubmission.STATUS_SCHEDULED:
            old.status = SongSubmission.STATUS_APPROVED
            old.save(update_fields=["status", "updated_at"])
        item.status = REPLACED
        item.decided_by = actor if getattr(actor, "pk", None) else None
        item.decided_at = now
        item.note = "教师重抽"
        item.save(update_fields=["status", "decided_by", "decided_at", "note", "updated_at"])
        replacement = _in_place_refill_locked(season, original=item, actor=actor)
        if replacement is None:
            _refill_locked(season)
        lifecycle.audit(
            season, actor, "redraw",
            target_type="queue", target_id=item.pk,
            detail={"submission": old.pk if old is not None else None,
                    "replacement": replacement.submission_id if replacement else None},
        )
    return replacement


def undo_redraw(item_id: int, actor) -> SongQueueItem:
    """撤销原位重抽：``item_id`` 是补位条目；新曲回待播池，原条目 / 原曲恢复。"""
    with transaction.atomic():
        season, item = _lock_season_for_item(item_id)
        if item.status == PLAYED:
            raise lifecycle.SongStateError("新歌曲已经播放，不能撤销重抽")
        if item.status != QUEUED:
            raise lifecycle.SongStateError("这条记录没有可撤销的重抽操作")
        original = item.replaces
        if original is None or original.status != REPLACED:
            raise lifecycle.SongStateError("这条记录没有可撤销的重抽操作")
        old = (
            SongSubmission.objects.select_for_update()
            .select_related("student__user")
            .filter(pk=original.submission_id)
            .first()
        )
        if old is None:
            raise lifecycle.SongStateError("原歌曲已不存在")
        if old.status not in (SongSubmission.STATUS_APPROVED, SongSubmission.STATUS_SCHEDULED):
            raise lifecycle.SongStateError("原歌曲状态已变化，不能撤销")
        if SongSubmission.objects.filter(
            student_id=old.student_id, status__in=SongSubmission.POOL_STATUSES,
        ).exclude(pk=old.pk).exists():
            raise lifecycle.SongStateError("该同学已有其他待播 / 已排期歌曲，不能恢复这首")
        student = SongStudent.objects.select_for_update().get(pk=old.student_id)
        if student.success_count >= lifecycle._success_limit():  # noqa: SLF001
            raise lifecycle.SongStateError("该同学本学期已有一首歌被播放，不能恢复这首")
        now = timezone.now()
        new_sub = item.submission
        if new_sub is not None and new_sub.status == SongSubmission.STATUS_SCHEDULED:
            new_sub.status = SongSubmission.STATUS_APPROVED
            new_sub.save(update_fields=["status", "updated_at"])
            lifecycle.notify_correction(new_sub, "你的歌曲回到待播池")
        item.status = REPLACED
        item.decided_by = actor if getattr(actor, "pk", None) else None
        item.decided_at = now
        item.note = "撤销重抽，退回待播池"
        item.save(update_fields=["status", "decided_by", "decided_at", "note", "updated_at"])
        old.status = SongSubmission.STATUS_SCHEDULED
        old.save(update_fields=["status", "updated_at"])
        original.status = QUEUED
        original.decided_by = actor if getattr(actor, "pk", None) else None
        original.decided_at = now
        original.save(update_fields=["status", "decided_by", "decided_at", "updated_at"])
        lifecycle.audit(
            season, actor, "undo_redraw",
            target_type="queue", target_id=item.pk,
            detail={"submission": old.pk},
        )
    lifecycle.notify_correction(old, "老师撤销了重抽，你的歌曲恢复待播")
    return original


# --------------------------------------------------------------------------- #
# 学生撤回 / 学生改班
# --------------------------------------------------------------------------- #
def on_submission_withdrawn(submission: SongSubmission, actor) -> SongQueueItem | None:
    """学生撤回已入队的投稿：条目 → withdrawn，同位置同年级原位补位。"""
    with transaction.atomic():
        season = SongSeason.objects.select_for_update().get(pk=submission.season_id)
        item = (
            SongQueueItem.objects.select_for_update()
            .select_related("grade", "klass", "submission")
            .filter(season=season, submission_id=submission.pk, status=QUEUED)
            .order_by("-id")
            .first()
        )
        if item is None:
            return None
        now = timezone.now()
        item.status = WITHDRAWN
        item.decided_by = actor if getattr(actor, "pk", None) else None
        item.decided_at = now
        item.note = "本人撤回"
        item.save(update_fields=["status", "decided_by", "decided_at", "note", "updated_at"])
        replacement = _in_place_refill_locked(season, original=item, actor=actor)
        if replacement is None:
            _refill_locked(season)
        lifecycle.audit(
            season, actor, "withdraw",
            target_type="queue", target_id=item.pk,
            detail={"submission": submission.pk},
        )
    return item


def on_student_class_changed(student: SongStudent, *, actor) -> None:
    """管理员更正学生年级 / 班级后，同步其待播条目的归属。

    - 已播放（played）的历史条目不翻旧账，保持原班级；
    - 待播条目：同年级改班 → 直接改条目 klass；
    - 跨年级改班 → 条目 replaced、投稿回待播池，原位置按原年级原位补位。
    """
    with transaction.atomic():
        season = SongSeason.objects.select_for_update().get(pk=student.season_id)
        items = list(
            SongQueueItem.objects.select_for_update()
            .select_related("submission", "grade")
            .filter(season=season, submission__student_id=student.pk, status=QUEUED)
        )
        now = timezone.now()
        for item in items:
            if item.grade_id == student.grade_id and student.klass_id:
                if item.klass_id != student.klass_id:
                    item.klass_id = student.klass_id
                    item.save(update_fields=["klass", "updated_at"])
                continue
            sub = item.submission
            if sub is not None and sub.status == SongSubmission.STATUS_SCHEDULED:
                sub.status = SongSubmission.STATUS_APPROVED
                sub.save(update_fields=["status", "updated_at"])
            item.status = REPLACED
            item.decided_by = actor if getattr(actor, "pk", None) else None
            item.decided_at = now
            item.note = "学生改班，原位补位"
            item.save(update_fields=["status", "decided_by", "decided_at", "note", "updated_at"])
            replacement = _in_place_refill_locked(season, original=item, actor=actor)
            if replacement is None:
                _refill_locked(season)
            lifecycle.audit(
                season, actor, "class_change",
                target_type="queue", target_id=item.pk,
                detail={"submission": sub.pk if sub else None},
            )


def on_structure_changed(
    season, *, actor, deactivated_grade_ids=None, deactivated_class_ids=None,
) -> None:
    """配置保存后：停用年级 / 班级 → 队列里指向它们的条目原位换掉。

    只处理队列里已有的 queued 条目（没有则不动，不主动补水）。
    """
    grade_ids = set(deactivated_grade_ids or [])
    class_ids = set(deactivated_class_ids or [])
    if not grade_ids and not class_ids:
        return
    with transaction.atomic():
        locked = SongSeason.objects.select_for_update().get(pk=season.pk)
        items = list(
            SongQueueItem.objects.select_for_update()
            .select_related("submission", "grade")
            .filter(season=locked, status=QUEUED)
            .filter(Q(grade_id__in=grade_ids) | Q(klass_id__in=class_ids))
        )
        if not items:
            return
        now = timezone.now()
        for item in items:
            sub = item.submission
            if sub is not None and sub.status == SongSubmission.STATUS_SCHEDULED:
                sub.status = SongSubmission.STATUS_APPROVED
                sub.save(update_fields=["status", "updated_at"])
            item.status = REPLACED
            item.decided_by = actor if getattr(actor, "pk", None) else None
            item.decided_at = now
            item.note = "年级 / 班级停用，原位补位"
            item.save(update_fields=["status", "decided_by", "decided_at", "note", "updated_at"])
            _in_place_refill_locked(locked, original=item, actor=actor)
            lifecycle.audit(
                locked, actor, "structure_change",
                target_type="queue", target_id=item.pk,
                detail={"submission": sub.pk if sub else None},
            )
        _refill_locked(locked)


# --------------------------------------------------------------------------- #
# 导出快照
# --------------------------------------------------------------------------- #
def export_snapshot(season, *, actor=None) -> SongQueueExport:
    """导出待播歌单时记录快照（当前 queued 的歌曲 ID 有序列表）。"""
    with transaction.atomic():
        locked = SongSeason.objects.select_for_update().get(pk=season.pk)
        ids = [sid for sid in queued_items(locked).values_list("submission_id", flat=True) if sid]
        return SongQueueExport.objects.create(
            season=locked,
            submission_ids=ids,
            exported_by=actor if getattr(actor, "pk", None) else None,
        )


def export_changed(season) -> bool:
    """导出后「还没播的那段前缀」是否变了（队尾补水不算）。"""
    record = (
        SongQueueExport.objects.filter(season=season)
        .order_by("-exported_at", "-id")
        .first()
    )
    if record is None:
        return False
    expected_ids = [int(value) for value in (record.submission_ids or [])]
    if not expected_ids:
        return False
    played_ids = set(
        SongSubmission.objects.filter(
            pk__in=expected_ids, status=SongSubmission.STATUS_PLAYED,
        ).values_list("pk", flat=True)
    )
    remaining = [sid for sid in expected_ids if sid not in played_ids]
    if not remaining:
        return False
    current = list(
        queued_items(season).values_list("submission_id", flat=True)[: len(remaining)]
    )
    return current != remaining
