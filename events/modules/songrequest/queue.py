"""跑操点歌 · 待播队列（水位 K + 年级轮转 + 原位补位）。

新模型（2026-12 重构，取代「按周切名额」的 SongWeek / SongDraw）：

- 队列条目 ``SongQueueItem``：``position`` 严格递增（队尾追加 = max + 1；
  原位补位继承被替换条目的 position）；``status`` ∈ queued / played /
  invalid / withdrawn / replaced / rejected；
- **水位 K**（``SongSeason.queue_target_size``，默认 8）：队列里 queued 不足 K
  且池里有 approved 歌 → 自动往队尾补水；
- **年级轮转游标** ``SongSeason.last_queued_grade``：从「上次入列年级」的
  下一个启用年级开始环形扫描，抽到就更新游标；一整圈都没候选就停手（游标
  不动）。**原位补位绝不推进游标**；
- **选班**：同年级里「有效次数最少」的班（有效次数 = 该班 queued + played
  的条目数，实时算）；并列时随机；
- **原位补位**：链接失效 / 学生撤回 / 教师重抽 / 教师审核不通过 / 学生改班 → 原条目保留
  （invalid / withdrawn / replaced / rejected），同一个 position 新建一条 queued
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
from django.db.models import Case, Count, Exists, F, Max, OuterRef, Q, Subquery, When
from django.utils import timezone

from . import lifecycle
from .models import (
    SongClass,
    SongDraw,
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
Reason = SongQueueItem.ReplacementReason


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
    queued_and_played = SongQueueItem.objects.filter(
        season=season, klass_id=klass_id,
        status__in=SongQueueItem.EFFECTIVE_STATUSES,
    ).count()
    return queued_and_played + _legacy_plays(season).filter(klass_id=klass_id).values(
        "submission_id",
    ).distinct().count()


def _legacy_plays(season):
    queued_plays = SongQueueItem.objects.filter(
        season=season, status=PLAYED, submission_id__isnull=False,
    ).values("submission_id")
    return SongDraw.objects.filter(
        week__season=season, status=SongDraw.STATUS_PLAYED, submission_id__isnull=False,
    ).exclude(submission_id__in=queued_plays).order_by()


def next_position(season) -> int:
    last = SongQueueItem.objects.filter(season=season).aggregate(m=Max("position"))["m"]
    return (last or 0) + 1


def _candidates(season, *, exclude_ids=None):
    """本学期可入队的投稿，学生年级须与所在班级一致。"""
    qs = SongSubmission.objects.filter(
        season=season,
        student__grade_id=F("student__klass__grade_id"),
        status=SongSubmission.STATUS_APPROVED,
        student__success_count=0,
    ).exclude(queue_items__status__in=SongQueueItem.EFFECTIVE_STATUSES)
    if exclude_ids:
        qs = qs.exclude(pk__in=list(exclude_ids))
    return qs


def candidate_submissions(season, klass, *, exclude_ids=None):
    return _candidates(season, exclude_ids=exclude_ids).filter(student__klass=klass)


def _eligible_classes(season, exclude_ids):
    # 一次查出有候选的班级，空池不再按年级、班级逐个探测。
    candidates = _candidates(season, exclude_ids=exclude_ids)
    return SongClass.objects.filter(
        active=True, grade__active=True, grade__season=season,
        pk__in=candidates.values("student__klass_id"),
    )


def pick_class(season, grade, *, exclude_ids=None) -> SongClass | None:
    """同年级里选「有效次数最少」且有候选的班（并列时随机）。"""
    if grade is None or not grade.active:
        return None
    classes = list(_eligible_classes(season, exclude_ids).filter(grade=grade))
    return _least_played_class(season, classes)


def _least_played_class(season, classes):
    if not classes:
        return None
    counts = {
        row["klass_id"]: row["n"]
        for row in SongQueueItem.objects.filter(
            season=season, klass__in=classes,
            status__in=SongQueueItem.EFFECTIVE_STATUSES,
        ).values("klass_id").annotate(n=Count("id"))
    }
    for row in _legacy_plays(season).filter(klass__in=classes).values("klass_id").annotate(
        n=Count("submission_id", distinct=True),
    ):
        counts[row["klass_id"]] = counts.get(row["klass_id"], 0) + row["n"]
    minimum = min(counts.get(klass.pk, 0) for klass in classes)
    return random.choice([klass for klass in classes if counts.get(klass.pk, 0) == minimum])


def _next_grade_with_class(season, *, exclude_ids=None):
    """从 last_queued_grade 的下一个启用年级起环形扫描，返回 (grade, klass) 或 None。"""
    by_grade = {}
    for klass in _eligible_classes(season, exclude_ids):
        by_grade.setdefault(klass.grade_id, []).append(klass)
    if not by_grade:
        return None
    grades = list(SongGrade.objects.filter(season=season, active=True).order_by("sort", "id"))
    if not grades:
        return None
    ids = [grade.pk for grade in grades]
    last = season.last_queued_grade_id
    start = ids.index(last) if last in ids else -1
    for offset in range(1, len(grades) + 1):
        grade = grades[(start + offset) % len(grades)]
        klass = _least_played_class(season, by_grade.get(grade.pk, []))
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
                student__klass=klass,
                student__grade_id=klass.grade_id,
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
    season, *, position, grade, klass, submission, replaces=None, replacement_reason="",
) -> SongQueueItem:
    item = SongQueueItem.objects.create(
        season=season, position=position, grade=grade, klass=klass,
        submission=submission, status=QUEUED, replaces=replaces,
        replacement_reason=replacement_reason,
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
    if season.status == SongSeason.STATUS_ARCHIVED:
        return []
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
        locked = SongSeason.objects.select_for_update(no_key=True).get(pk=season.pk)
        return _refill_locked(locked, target=target)


def enqueue_one(season) -> SongQueueItem | None:
    """管理员手动「补充抽取」：队尾再追加一首（不受水位限制）。"""
    with transaction.atomic():
        locked = SongSeason.objects.select_for_update(no_key=True).get(pk=season.pk)
        if locked.status == SongSeason.STATUS_ARCHIVED:
            return None
        return _enqueue_locked(locked)


def _in_place_refill_locked(season, *, original: SongQueueItem, reason) -> SongQueueItem | None:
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
        submission=submission, replaces=original, replacement_reason=reason,
    )


def _lock_season_for_item(item_id: int) -> tuple[SongSeason, SongQueueItem]:
    """锁顺序：先学期行、再条目行。"""
    season_id = SongQueueItem.objects.filter(pk=item_id).values_list("season_id", flat=True).first()
    if season_id is None:
        raise SongQueueItem.DoesNotExist
    season = SongSeason.objects.select_for_update(no_key=True).get(pk=season_id)
    if season.status == SongSeason.STATUS_ARCHIVED:
        raise lifecycle.SongStateError("该学期已归档")
    item = (
        SongQueueItem.objects.select_for_update(of=("self",))
        .select_related("grade", "klass", "submission__student__user", "replaces")
        .get(pk=item_id)
    )
    return season, item


def _validate_student(item, submission, student, *, success_count=0, conflicts=None):
    if (
        item.grade_id != student.grade_id
        or not item.grade.active
        or not item.klass_id
        or item.klass_id != student.klass_id
        or not item.klass.active
    ):
        raise lifecycle.SongStateError("学生班级或年级已变化或停用")
    if student.success_count != success_count:
        raise lifecycle.SongStateError("该同学的播放次数已变化")
    if conflicts is None:
        conflicts = (
            SongSubmission.objects.filter(
                student_id=submission.student_id, status__in=SongSubmission.POOL_STATUSES,
            ).exclude(pk=submission.pk).exists(),
            SongQueueItem.objects.filter(
                submission=submission, status__in=SongQueueItem.EFFECTIVE_STATUSES,
            ).exclude(pk=item.pk).exists(),
        )
    if conflicts[0]:
        raise lifecycle.SongStateError("该同学已有其他待播 / 已排期歌曲")
    if conflicts[1]:
        raise lifecycle.SongStateError("这首歌已有其他待播或播放记录")


def _locked_submission(item):
    submission = (
        SongSubmission.objects.select_for_update(of=("self",))
        .select_related("student__user").filter(pk=item.submission_id).first()
    )
    if submission is None:
        raise lifecycle.SongStateError("原歌曲已不存在")
    student = SongStudent.objects.select_for_update().get(pk=submission.student_id)
    return submission, student


# --------------------------------------------------------------------------- #
# 广播台：已播放 / 链接失效 及其撤销
# --------------------------------------------------------------------------- #
def mark_played(item_id: int, actor) -> SongQueueItem:
    """广播台「已播放」：只认队首；投稿 → played，学生成功次数 +1，然后补水。"""
    with transaction.atomic():
        season, item = _lock_season_for_item(item_id)
        if season.status != SongSeason.STATUS_ACTIVE:
            raise lifecycle.SongStateError("只能操作当前进行中的学期")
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
        submission, student = _locked_submission(item)
        if submission.status != SongSubmission.STATUS_SCHEDULED:
            raise lifecycle.SongStateError("歌曲已不在排期中")
        _validate_student(item, submission, student)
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
            target_type="queue", target_id=item.pk, submission=submission,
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
        submission, student = _locked_submission(item)
        if submission.status != SongSubmission.STATUS_PLAYED:
            raise lifecycle.SongStateError("这条记录没有可撤销的播放")
        _validate_student(item, submission, student, success_count=1)
        now = timezone.now()
        submission.status = SongSubmission.STATUS_SCHEDULED
        submission.played_at = None
        submission.save(update_fields=["status", "played_at", "updated_at"])
        SongStudent.objects.filter(pk=submission.student_id).update(
            success_count=F("success_count") - 1,
        )
        from .queue_report import record_playback_undo

        record_playback_undo(item, item.played_at, now=now)
        item.status = QUEUED
        item.played_at = None
        item.decided_by = actor if getattr(actor, "pk", None) else None
        item.decided_at = now
        item.save(update_fields=["status", "played_at", "decided_by", "decided_at", "updated_at"])
        lifecycle.audit(
            season, actor, "undo_played",
            target_type="queue", target_id=item.pk, submission=submission,
            detail={"title": submission.title, "artist": submission.artist},
        )
    lifecycle.notify_correction(submission, "老师撤销了播放标记，你的歌曲回到待播队列")
    return item


def mark_invalid(item_id: int, actor, note: str = "") -> SongQueueItem:
    """广播台「链接失效」：原条目 → invalid（投稿 → invalid、退额度），
    同位置同年级原位补位；该年级没有候选 → 退到队尾补水。"""
    with transaction.atomic():
        season, item = _lock_season_for_item(item_id)
        if season.status != SongSeason.STATUS_ACTIVE:
            raise lifecycle.SongStateError("只能操作当前进行中的学期")
        if item.status == INVALID:
            return item
        if item.status != QUEUED:
            raise lifecycle.SongStateError("只有待播队列里的歌曲可以标记为链接失效")
        now = timezone.now()
        submission, student = _locked_submission(item)
        if submission.status != SongSubmission.STATUS_SCHEDULED:
            raise lifecycle.SongStateError("歌曲已不在排期中")
        _validate_student(item, submission, student)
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
            target_type="queue", target_id=item.pk, submission=submission,
            detail={"submission": submission.pk},
        )
        replacement = _in_place_refill_locked(season, original=item, reason=Reason.INVALID)
        if replacement is None:
            _refill_locked(season)
    return item


def reject_queued(item_id: int, actor, note: str, *, change: bool = False) -> SongQueueItem:
    """教师兜底驳回待播条目：歌曲不再播放，同位置尽量补位，否则退到队尾补水。"""
    reason = lifecycle.normalize_rejection_note(note)
    with transaction.atomic():
        season, item = _lock_season_for_item(item_id)
        if item.status == SongQueueItem.STATUS_REJECTED:
            raise lifecycle.SongStateError("这首歌已经审核不通过")
        if item.status != QUEUED:
            raise lifecycle.SongStateError("只有待播队列里的歌曲可以审核不通过")
        now = timezone.now()
        submission, _student = _locked_submission(item)
        if submission.status != SongSubmission.STATUS_SCHEDULED:
            raise lifecycle.SongStateError("歌曲已不在排期中")
        lifecycle._late_reject_locked(  # noqa: SLF001
            submission, actor, reason,
            source="queue", now=now, item_id=item.pk, change=change,
        )
        item.status = SongQueueItem.STATUS_REJECTED
        item.decided_by = actor if getattr(actor, "pk", None) else None
        item.decided_at = now
        item.note = reason[:300]
        item.save(update_fields=["status", "decided_by", "decided_at", "note", "updated_at"])
        replacement = _in_place_refill_locked(season, original=item, reason=Reason.REJECTED)
        if replacement is None:
            _refill_locked(season)
    return item


def _invalid_replacement(item):
    if item.status != INVALID:
        raise lifecycle.SongStateError("这条记录没有可撤销的链接失效操作")
    # 所有后续原位补位复用这个位置，包括多次重抽或失效产生的后代。
    occupants = SongQueueItem.objects.filter(
        season_id=item.season_id, position=item.position,
        status__in=SongQueueItem.EFFECTIVE_STATUSES,
    )
    replacement = occupants.first()
    if replacement is not None and replacement.status == PLAYED:
        raise lifecycle.SongStateError("补位歌曲已经播放，不能撤销链接失效")
    return replacement


def _return_replacement(item, actor, note):
    submission, _student = _locked_submission(item)
    if submission.status != SongSubmission.STATUS_SCHEDULED:
        raise lifecycle.SongStateError("补位歌曲状态已变化，不能撤销")
    submission.status = SongSubmission.STATUS_APPROVED
    submission.save(update_fields=["status", "updated_at"])
    item.status = REPLACED
    item.decided_by = actor if getattr(actor, "pk", None) else None
    item.decided_at = timezone.now()
    item.note = note
    item.save(update_fields=["status", "decided_by", "decided_at", "note", "updated_at"])
    lifecycle.notify_correction(submission, "你的歌曲回到待播池")


def undo_invalid(item_id: int, actor) -> SongQueueItem:
    """撤销「链接失效」：补位歌未播 → 补位条目退回、原条目恢复 queued；
    补位歌已播 → 禁止撤销。"""
    with transaction.atomic():
        season, item = _lock_season_for_item(item_id)
        replacement = _invalid_replacement(item)
        submission, student = _locked_submission(item)
        if submission.status != SongSubmission.STATUS_INVALID:
            raise lifecycle.SongStateError("原歌曲状态已变化，不能撤销")
        _validate_student(item, submission, student)
        if replacement is not None:
            _return_replacement(replacement, actor, "撤销链接失效，退回待播池")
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
            target_type="queue", target_id=item.pk, submission=submission,
            detail={"submission": submission.pk},
        )
    lifecycle.notify_correction(submission, "链接失效标记已撤销，歌曲恢复待播")
    return item


# --------------------------------------------------------------------------- #
# 原位重抽 / 撤销重抽
# --------------------------------------------------------------------------- #
def redraw(item_id: int, actor) -> SongQueueItem:
    """原位重抽：原条目 → replaced（投稿回待播池），同位置同年级另抽一首。"""
    with transaction.atomic():
        season, item = _lock_season_for_item(item_id)
        if item.status == PLAYED:
            raise lifecycle.SongStateError("已播放的条目不能重抽")
        if item.status != QUEUED:
            raise lifecycle.SongStateError("只有待播中的条目可以重抽")
        now = timezone.now()
        old, student = _locked_submission(item)
        if old.status != SongSubmission.STATUS_SCHEDULED:
            raise lifecycle.SongStateError("歌曲已不在排期中")
        _validate_student(item, old, student)
        item.status = REPLACED
        item.decided_by = actor if getattr(actor, "pk", None) else None
        item.decided_at = now
        item.note = "教师重抽"
        item.save(update_fields=["status", "decided_by", "decided_at", "note", "updated_at"])
        replacement = _in_place_refill_locked(season, original=item, reason=Reason.REDRAW)
        if replacement is None:
            raise lifecycle.SongStateError("本年级没有其他候选歌曲，已保留原曲")
        old.status = SongSubmission.STATUS_APPROVED
        old.save(update_fields=["status", "updated_at"])
        lifecycle.audit(
            season, actor, "redraw",
            target_type="queue", target_id=item.pk, submission=old,
            detail={"submission": old.pk if old is not None else None,
                    "replacement": replacement.submission_id if replacement else None},
        )
    return replacement


def _redraw_original(item):
    original = item.replaces
    if (
        item.status != QUEUED
        or item.replacement_reason != Reason.REDRAW
        or original is None
        or original.status != REPLACED
    ):
        raise lifecycle.SongStateError("这条记录没有可撤销的教师重抽")
    return original


def with_undo_state(items):
    """Load the relationships and conflict flags needed to render the undo controls."""
    effective = SongQueueItem.objects.filter(status__in=SongQueueItem.EFFECTIVE_STATUSES)
    occupant = effective.filter(season_id=OuterRef("season_id"), position=OuterRef("position"))
    return items.select_related(
        "grade", "klass", "submission__student__user__identity_record",
        "replaces__grade", "replaces__klass", "replaces__submission__student",
    ).annotate(
        undo_original_id=Case(When(status=QUEUED, then=F("replaces_id")), default=F("pk")),
        undo_submission_id=Case(When(status=QUEUED, then=F("replaces__submission_id")), default=F("submission_id")),
        undo_student_id=Case(When(status=QUEUED, then=F("replaces__submission__student_id")), default=F("submission__student_id")),
        undo_occupant_status=Subquery(occupant.order_by("pk").values("status")[:1]),
        undo_occupant_submission_status=Subquery(occupant.order_by("pk").values("submission__status")[:1]),
        undo_pool_conflict=Exists(SongSubmission.objects.filter(
            student_id=OuterRef("undo_student_id"), status__in=SongSubmission.POOL_STATUSES,
        ).exclude(pk=OuterRef("undo_submission_id"))),
        undo_queue_conflict=Exists(effective.filter(
            submission_id=OuterRef("undo_submission_id"),
        ).exclude(pk=OuterRef("undo_original_id"))),
    )


def can_undo(item, action):
    """使用与写入相同的业务检查，提交时在锁内再确认。"""
    try:
        if action == "redraw":
            original = _redraw_original(item)
            replacement = item
            expected_status = SongSubmission.STATUS_APPROVED
        else:
            if hasattr(item, "undo_occupant_status"):
                if item.status != INVALID or item.undo_occupant_status == PLAYED:
                    return False
                if item.undo_occupant_status and item.undo_occupant_submission_status != SongSubmission.STATUS_SCHEDULED:
                    return False
                replacement = None
            else:
                replacement = _invalid_replacement(item)
            original = item
            expected_status = SongSubmission.STATUS_INVALID
        submission = original.submission
        if submission is None or submission.status != expected_status:
            return False
        if replacement is not None and (
            replacement.submission is None
            or replacement.submission.status != SongSubmission.STATUS_SCHEDULED
        ):
            return False
        conflicts = None
        if hasattr(item, "undo_pool_conflict"):
            conflicts = (item.undo_pool_conflict, item.undo_queue_conflict)
        _validate_student(original, submission, submission.student, conflicts=conflicts)
    except lifecycle.SongStateError:
        return False
    return True


def undo_redraw(item_id: int, actor) -> SongQueueItem:
    """撤销原位重抽：``item_id`` 是补位条目；新曲回待播池，原条目 / 原曲恢复。"""
    with transaction.atomic():
        season, item = _lock_season_for_item(item_id)
        original = _redraw_original(item)
        old, student = _locked_submission(original)
        if old.status != SongSubmission.STATUS_APPROVED:
            raise lifecycle.SongStateError("原歌曲已重新排期或状态已变化，不能撤销")
        _validate_student(original, old, student)
        _return_replacement(item, actor, "撤销重抽，退回待播池")
        now = timezone.now()
        old.status = SongSubmission.STATUS_SCHEDULED
        old.save(update_fields=["status", "updated_at"])
        original.status = QUEUED
        original.decided_by = actor if getattr(actor, "pk", None) else None
        original.decided_at = now
        original.save(update_fields=["status", "decided_by", "decided_at", "updated_at"])
        lifecycle.audit(
            season, actor, "undo_redraw",
            target_type="queue", target_id=item.pk, submission=old,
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
        season = SongSeason.objects.select_for_update(no_key=True).get(pk=submission.season_id)
        item = (
            SongQueueItem.objects.select_for_update(of=("self",))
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
        replacement = _in_place_refill_locked(season, original=item, reason=Reason.WITHDRAWN)
        if replacement is None:
            _refill_locked(season)
        lifecycle.audit(
            season, actor, "withdraw",
            target_type="queue", target_id=item.pk, submission=submission,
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
        season = SongSeason.objects.select_for_update(no_key=True).get(pk=student.season_id)
        items = list(
            SongQueueItem.objects.select_for_update(of=("self",))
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
            replacement = _in_place_refill_locked(season, original=item, reason=Reason.CLASS_CHANGED)
            if replacement is None:
                _refill_locked(season)
            lifecycle.audit(
                season, actor, "class_change",
                target_type="queue", target_id=item.pk, submission=sub,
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
        locked = SongSeason.objects.select_for_update(no_key=True).get(pk=season.pk)
        items = list(
            SongQueueItem.objects.select_for_update(of=("self",))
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
            _in_place_refill_locked(locked, original=item, reason=Reason.STRUCTURE_CHANGED)
            lifecycle.audit(
                locked, actor, "structure_change",
                target_type="queue", target_id=item.pk, submission=sub,
                detail={"submission": sub.pk if sub else None},
            )
        _refill_locked(locked)


# --------------------------------------------------------------------------- #
# 导出快照
# --------------------------------------------------------------------------- #
def export_snapshot(season, *, actor=None, submission_ids=None) -> SongQueueExport:
    """导出待播歌单时记录快照（当前 queued 的歌曲 ID 有序列表）。"""
    with transaction.atomic():
        locked = SongSeason.objects.select_for_update(no_key=True).get(pk=season.pk)
        if submission_ids is None:
            submission_ids = queued_items(locked).values_list("submission_id", flat=True)
        return SongQueueExport.objects.create(
            season=locked,
            submission_ids=[sid for sid in submission_ids if sid is not None],
            exported_by=actor,
            kind=SongQueueExport.Kind.MANUAL if actor is not None else SongQueueExport.Kind.AUTOMATIC,
        )


def export_changed(season) -> bool:
    """导出后「还没播的那段前缀」是否变了（队尾补水不算）。"""
    record = (
        SongQueueExport.objects.filter(season=season, kind=SongQueueExport.Kind.MANUAL)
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
