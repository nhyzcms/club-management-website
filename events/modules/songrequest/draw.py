"""跑操点歌 · 周名额 / 班级轮换 / 每日抽取。

算法要点（与需求逐条对应）：

- 每周每个年级恰好 1 个名额（SongDraw，唯一约束 week+grade）；年级顺序
  每周轮转，保证每个年级在不同星期几都轮到；
- 班级轮换**每个年级独立**：一轮 = 该年级所有班级各被消费一次（播过或
  轮空都算）；本轮轮空的班级 ``makeup_due=True``，下一轮优先补；
- 每个跑操日消费 1 个名额；停跑 / 节假日顺延到下一个跑操日，名额仍记在
  原周；周内天数不够就带到下一周；
- 抽取是惰性的（当天第一次打开页面时生成），全部幂等。
"""
from __future__ import annotations

import hashlib
import random
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.utils import timezone

from . import lifecycle
from .timeutils import song_today
from .models import (
    SongClass,
    SongDayAttempt,
    SongDayStop,
    SongDraw,
    SongGrade,
    SongNextWeekExport,
    SongSeason,
    SongSubmission,
    SongWeek,
)


def _iso(day) -> tuple[int, int]:
    cal = day.isocalendar()
    return int(cal[0]), int(cal[1])


def ensure_week(season, day) -> SongWeek:
    """取/建本周计划；第一次创建时写入轮转后的年级顺序并建 5 个空名额。"""
    iso_year, iso_week = _iso(day)
    try:
        week, created = SongWeek.objects.get_or_create(
            season=season, iso_year=iso_year, iso_week=iso_week,
            defaults={"grade_order": []},
        )
    except IntegrityError:
        week = SongWeek.objects.get(season=season, iso_year=iso_year, iso_week=iso_week)
        created = False

    grades = list(SongGrade.objects.filter(season=season, active=True).order_by("sort", "id"))
    by_id = {grade.pk: grade for grade in grades}
    order = [by_id[pk] for pk in (week.grade_order or []) if pk in by_id]
    if {grade.pk for grade in order} != {grade.pk for grade in grades}:
        if grades:
            shift = (iso_week - 1) % len(grades)
            order = grades[shift:] + grades[:shift]
        else:
            order = []
        week.grade_order = [grade.pk for grade in order]
        week.save(update_fields=["grade_order"])

    # slot_index 必须跟随「本周轮转后的年级顺序」，否则每天永远先排同一个年级。
    # 循环始终执行：即使 grade_order 已存在，也要补建上次崩溃 / 中途改配置缺的名额。
    for index, grade in enumerate(order):
        row, created = SongDraw.objects.get_or_create(
            week=week, grade=grade,
            defaults={"slot_index": index + 1, "status": SongDraw.STATUS_PENDING},
        )
        if (
            not created
            and row.status == SongDraw.STATUS_PENDING
            and row.scheduled_date is None
            and row.slot_index != index + 1
        ):
            row.slot_index = index + 1
            row.save(update_fields=["slot_index"])
    return week


def defer_stale_draws(season, day) -> int:
    """跨日自动顺延：已排期但当天没被「已播放 / 链接失效」处理的歌曲回到待排池。

    旧逻辑只找 ``scheduled_date`` 为空的待排 / 顺延记录：昨天排过但没点
    「已播放」的歌会卡在 ``scheduled`` 上（既不在待播池，也没播），从此消失。
    现在每次排当天之前先把更早日期上仍为 ``scheduled`` 的记录改回
    ``deferred`` 并清掉日期 —— 「未处理」= 自动顺延（不算播放成功，不扣额度）。

    只处理真正有歌的排期（``scheduled`` 一定带 submission）；空缺（vacant）是
    已落定结果，不在此列。
    """
    stale = list(
        SongDraw.objects.select_for_update().filter(
            week__season=season,
            scheduled_date__lt=day,
            status=SongDraw.STATUS_SCHEDULED,
        )
    )
    for draw in stale:
        draw.deferred_from = draw.scheduled_date
        draw.scheduled_date = None
        draw.status = SongDraw.STATUS_DEFERRED
        draw.save(update_fields=["deferred_from", "scheduled_date", "status"])
    return len(stale)


def ensure_day(season, day, *, defer_stale: bool = True) -> list[SongDraw]:
    """确保今天最多排一首；返回今天的播放单（已播放 / 链接失效也一并返回）。

    锁学期行：学生首屏、公开歌单、广播台和管理端可能同时触发惰性排期。
    只锁 draw 行不够——两个请求会各自拿到不同的 pending 行，把两首歌排到
    同一天。学期行锁把「检查当天是否已有排期 → 选一条 pending」串行化。
    """
    if not season.is_running_on(day):
        return []

    with transaction.atomic():
        # 先锁学期行，再在锁内重新检查停跑 / 当天已有排期。
        SongSeason.objects.select_for_update().filter(pk=season.pk).first()
        if SongDayStop.objects.filter(season=season, date=day).exists():
            return []
        ensure_week(season, day)
        # 跨日自动顺延：昨天排了但没点「已播放」/「链接失效」的歌，先放回待排池。
        # （提前生成下周排期时按「今天」扫一次即可，别把刚排好的未来日期又扫回来。）
        if defer_stale:
            defer_stale_draws(season, day)

        existing = list(
            SongDraw.objects.filter(week__season=season, scheduled_date=day)
            .select_related("grade", "klass", "submission")
            .order_by("slot_index")
        )
        if existing:
            return existing
        # 今天已经试过抽取、确实没有可播歌曲 → 不重抽（下一个跑操日再评估）。
        if SongDayAttempt.objects.filter(season=season, date=day).exists():
            return []

        # 按「更早的顺延件 → 本周年级轮转顺序」扫描可排名额；某个名额没歌就跳过、
        # 继续下一个班级 / 年级 —— 不让无歌的名额占住当天（用户口径 2026-12-17）。
        # 先锁主表行，再单独取关联对象：PostgreSQL 不允许 FOR UPDATE 作用在
        # 可空外连接（draw.klass / draw.submission）的 NULL 侧。
        candidates = list(
            SongDraw.objects.select_for_update()
            .filter(
                week__season=season,
                grade__active=True,
                scheduled_date__isnull=True,
                status__in=[SongDraw.STATUS_PENDING, SongDraw.STATUS_DEFERRED],
            )
            .order_by("week__iso_year", "week__iso_week", "slot_index")
            .values_list("pk", "status")
        )
        placed = False
        for pk, before_status in candidates:
            draw = SongDraw.objects.select_related("grade", "klass", "submission").get(pk=pk)
            draw.status = SongDraw.STATUS_SCHEDULED
            draw.scheduled_date = day
            update_fields = ["status", "scheduled_date"]
            if lifecycle.clear_stop_note(draw):
                update_fields.extend(["note", "undo_state"])
            draw.save(update_fields=update_fields)
            populate_draw(draw, season)
            if draw.submission_id:
                placed = True
                break
            # 无候选：名额让位（还原为原状态、不占今天），继续下一个年级/名额。
            draw.status = before_status
            draw.scheduled_date = None
            draw.save(update_fields=["status", "scheduled_date"])
        if not placed:
            # 所有可排名额都扫过一遍，确实没有可播歌曲 → 记下「今天已尝试」。
            SongDayAttempt.objects.get_or_create(season=season, date=day)

    return list(
        SongDraw.objects.filter(week__season=season, scheduled_date=day)
        .select_related("grade", "klass", "submission")
        .order_by("slot_index")
    )


def _has_candidates(season, klass, *, exclude_ids=None) -> bool:
    """该班是否还有「可播」的歌：approved + 学生本学期未成功播放。"""
    qs = SongSubmission.objects.filter(
        season=season,
        student__klass=klass,
        status=SongSubmission.STATUS_APPROVED,
        student__success_count=0,
    )
    if exclude_ids:
        qs = qs.exclude(pk__in=exclude_ids)
    return qs.exists()


def _mark_class_used(grade, klass) -> None:
    klass.last_round = grade.round_no
    klass.save(update_fields=["last_round"])


def pick_class(season, grade, *, exclude_ids=None) -> object | None:
    """按轮换规则选一个班级；没有可用班级返回 None。

    锁年级行：学生首屏自动抽取与管理端重抽 / 补位并发时，round_no / cursor
    的读改写必须串行化，否则同一轮可能重复消费或跳过班级。
    """
    with transaction.atomic():
        grade = SongGrade.objects.select_for_update().get(pk=grade.pk)
        if not grade.active:
            return None
        classes = list(grade.classes.filter(active=True).order_by("sort", "id"))
        if not classes:
            return None
        n = len(classes)

        # 本轮所有班级都已消费 / 轮空 → 进入下一轮。
        if all(klass.last_round >= grade.round_no for klass in classes):
            grade.round_no += 1
            grade.cursor = 0
            grade.save(update_fields=["round_no", "cursor"])

        # 1) 上一轮轮空的班级优先补（本轮轮空的要等到下一轮）。
        for klass in classes:
            if not klass.makeup_due or klass.last_round >= grade.round_no:
                continue
            if _has_candidates(season, klass, exclude_ids=exclude_ids):
                klass.makeup_due = False
                klass.last_round = grade.round_no
                klass.save(update_fields=["makeup_due", "last_round"])
                grade.cursor = (classes.index(klass) + 1) % n
                grade.save(update_fields=["cursor"])
                return klass

        # 2) 从游标开始扫一圈：跳过本轮已消费的，空班标记轮空。
        start = grade.cursor % n
        for offset in range(n):
            klass = classes[(start + offset) % n]
            if klass.last_round >= grade.round_no:
                continue
            if _has_candidates(season, klass, exclude_ids=exclude_ids):
                klass.makeup_due = False
                klass.last_round = grade.round_no
                klass.save(update_fields=["makeup_due", "last_round"])
                grade.cursor = (start + offset + 1) % n
                grade.save(update_fields=["cursor"])
                return klass
            # 轮到但无稿件：本轮不再抽，下一轮优先补。
            klass.last_round = grade.round_no
            klass.makeup_due = True
            klass.save(update_fields=["last_round", "makeup_due"])
        return None

def _assign_song(draw: SongDraw, klass, season, *, exclude_ids=None) -> bool:
    """从指定班级的 approved 池随机抽一首，写回 draw。返回是否抽到。"""
    if klass is None or not SongClass.objects.filter(pk=klass.pk, active=True).exists():
        return False
    exclude = set(exclude_ids or [])
    qs = SongSubmission.objects.filter(
        season=season,
        student__klass=klass,
        status=SongSubmission.STATUS_APPROVED,
        student__success_count=0,
    ).exclude(pk__in=exclude)
    ids = list(qs.values_list("id", flat=True))
    if not ids:
        return False
    random.shuffle(ids)
    chosen = None
    with transaction.atomic():
        for sid in ids:
            chosen = (
                SongSubmission.objects.select_for_update()
                .filter(
                    pk=sid,
                    status=SongSubmission.STATUS_APPROVED,
                    student__success_count=0,
                )
                .first()
            )
            if chosen is not None:
                break
        if chosen is None:
            return False
        chosen.status = SongSubmission.STATUS_SCHEDULED
        chosen.save(update_fields=["status", "updated_at"])
        draw.klass = klass
        draw.submission = chosen
        draw.pool_snapshot = ids
        draw.status = SongDraw.STATUS_SCHEDULED if draw.scheduled_date else SongDraw.STATUS_DEFERRED
        draw.save(update_fields=["klass", "submission", "pool_snapshot", "status"])
    return True


def populate_draw(draw: SongDraw, season) -> SongDraw:
    """给一个已排期的 draw 选班级 + 选歌；没有候选则 vacant。"""
    # 班级或年级被停用：把已排的歌曲放回待播池，重新从启用班级里选。
    class_active = bool(
        draw.klass_id
        and SongClass.objects.filter(pk=draw.klass_id, active=True).exists()
    )
    grade_active = bool(draw.grade_id and draw.grade.active)
    if draw.klass_id and (not class_active or not grade_active):
        if draw.submission_id:
            current = draw.submission
            if current is not None and current.status == SongSubmission.STATUS_SCHEDULED:
                current.status = SongSubmission.STATUS_APPROVED
                current.save(update_fields=["status", "updated_at"])
        draw.klass = None
        draw.submission = None
        draw.pool_snapshot = []
        draw.save(update_fields=["klass", "submission", "pool_snapshot"])

    # 停跑顺延的 draw 可能已经带着班级 / 歌曲；歌曲仍有效且对象仍启用就保留。
    if draw.submission_id:
        current = SongSubmission.objects.filter(pk=draw.submission_id).first()
        if (
            current is not None
            and current.status in (SongSubmission.STATUS_APPROVED, SongSubmission.STATUS_SCHEDULED)
            and grade_active
            and (draw.klass_id is None or class_active)
        ):
            return draw
        draw.submission = None
        draw.pool_snapshot = []
        draw.save(update_fields=["submission", "pool_snapshot"])

    if not grade_active:
        draw.klass = None
        draw.status = SongDraw.STATUS_VACANT
        draw.save(update_fields=["klass", "status"])
        return draw

    klass = draw.klass
    if klass is None:
        klass = pick_class(season, draw.grade)
    if klass is None:
        draw.status = SongDraw.STATUS_VACANT
        draw.save(update_fields=["status"])
        return draw
    if not _assign_song(draw, klass, season):
        draw.klass = klass
        draw.status = SongDraw.STATUS_VACANT
        draw.save(update_fields=["klass", "status"])
    return draw


def refill_draw(
    draw_id: int, *, actor=None, reason: str = "", exclude_ids=None,
) -> SongDraw:
    """作废 / 撤回后的补位：同班下一首 → 同年级下一班 → 空缺。"""
    with transaction.atomic():
        locked = SongDraw.objects.select_for_update().filter(pk=draw_id).first()
        if locked is None:
            raise SongDraw.DoesNotExist
        draw = SongDraw.objects.select_related(
            "grade", "klass", "submission", "week__season",
        ).get(pk=locked.pk)
        if draw.status == SongDraw.STATUS_PLAYED:
            return draw
        season = draw.week.season
        previous_submission = draw.submission
        excluded = {int(item) for item in (exclude_ids or []) if item}
        if draw.submission_id:
            excluded.add(draw.submission_id)

        # 同班下一首（排除刚作废 / 撤回 / 重抽前的那首）；停用班级不再补位。
        same_class_active = bool(
            draw.klass_id
            and SongClass.objects.filter(pk=draw.klass_id, active=True).exists()
        )
        if draw.klass_id and same_class_active and _assign_song(
            draw, draw.klass, season, exclude_ids=list(excluded),
        ):
            lifecycle.audit(
                season, actor, "redraw",
                target_type="draw", target_id=draw.pk, submission=previous_submission,
                detail={"reason": reason, "scope": "same_class"},
            )
            return draw

        # 同年级下一班（排除已作废 / 撤回 / 重抽前的那首，避免选到只有它的班）。
        klass = pick_class(season, draw.grade, exclude_ids=list(excluded))
        if klass is not None and _assign_song(
            draw, klass, season, exclude_ids=list(excluded),
        ):
            lifecycle.audit(
                season, actor, "redraw",
                target_type="draw", target_id=draw.pk, submission=previous_submission,
                detail={"reason": reason, "scope": "next_class"},
            )
            return draw

        draw.submission = None
        draw.status = SongDraw.STATUS_VACANT
        draw.save(update_fields=["submission", "status"])
        lifecycle.audit(
            season, actor, "redraw",
            target_type="draw", target_id=draw.pk, submission=previous_submission,
            detail={"reason": reason, "scope": "vacant"},
        )
    return draw


def teacher_redraw(draw_id: int, actor) -> SongDraw:
    """教师手动重抽（播放前）：先回池，再同班/同年级另抽一首。"""
    with transaction.atomic():
        locked = SongDraw.objects.select_for_update().filter(pk=draw_id).first()
        if locked is None:
            raise SongDraw.DoesNotExist
        draw = SongDraw.objects.select_related(
            "grade", "klass", "submission", "week__season",
        ).get(pk=locked.pk)
        if draw.status in (SongDraw.STATUS_PLAYED, SongDraw.STATUS_INVALID):
            raise lifecycle.SongStateError("已播放 / 已失效的条目不能重抽")
        old = draw.submission
        if old is not None and old.status == SongSubmission.STATUS_SCHEDULED:
            old.status = SongSubmission.STATUS_APPROVED
            old.save(update_fields=["status", "updated_at"])
        draw.undo_state = {
            "action": "redraw",
            "submission": old.pk if old is not None else None,
            "klass": draw.klass_id,
            "scheduled_date": draw.scheduled_date.isoformat() if draw.scheduled_date else None,
            "status": draw.status,
            "previous_note": draw.note or "",
            "at": timezone.now().isoformat(),
        }
        draw.submission = None
        draw.pool_snapshot = []
        draw.save(update_fields=["submission", "pool_snapshot", "undo_state"])
        refilled = refill_draw(
            draw.pk, actor=actor, reason="teacher_redraw",
            exclude_ids=[old.pk] if old is not None else None,
        )
    refreshed = SongDraw.objects.get(pk=refilled.pk)
    state = dict(refreshed.undo_state or {})
    state["refill_submission"] = refreshed.submission_id
    state["refill_status"] = refreshed.status
    refreshed.undo_state = state
    refreshed.save(update_fields=["undo_state"])
    return refreshed


def undo_redraw(draw_id: int, actor) -> SongDraw:
    """撤销教师重抽：新曲回待播池，原班 / 原曲恢复。"""
    with transaction.atomic():
        locked = SongDraw.objects.select_for_update().filter(pk=draw_id).first()
        if locked is None:
            raise SongDraw.DoesNotExist
        draw = SongDraw.objects.select_related(
            "grade", "klass", "submission__student__user", "week__season",
        ).get(pk=locked.pk)
        state = dict(draw.undo_state or {})
        if state.get("action") != "redraw":
            raise lifecycle.SongStateError("这条记录没有可撤销的重抽操作")
        old_id = state.get("submission")
        if not old_id:
            raise lifecycle.SongStateError("这次重抽之前没有歌曲，不能撤销")
        old = (
            SongSubmission.objects.select_for_update()
            .select_related("student__user")
            .filter(pk=old_id)
            .first()
        )
        if old is None:
            raise lifecycle.SongStateError("原歌曲已不存在")
        if old.status not in (SongSubmission.STATUS_APPROVED, SongSubmission.STATUS_SCHEDULED):
            raise lifecycle.SongStateError("原歌曲状态已变化，不能撤销")
        refill = draw.submission
        if refill is not None and refill.status == SongSubmission.STATUS_PLAYED:
            raise lifecycle.SongStateError("新歌曲已经播放，不能撤销重抽")
        if SongSubmission.objects.filter(
            student_id=old.student_id,
            status__in=SongSubmission.POOL_STATUSES,
        ).exclude(pk=old.pk).exists():
            raise lifecycle.SongStateError("该同学已有其他待播 / 已排期歌曲，不能恢复这首")
        from .models import SongStudent

        student = SongStudent.objects.select_for_update().get(pk=old.student_id)
        if student.success_count >= lifecycle._success_limit():
            raise lifecycle.SongStateError("该同学本学期已有一首歌被播放，不能恢复这首")
        now = timezone.now()
        if refill is not None and refill.pk != old.pk and refill.status == SongSubmission.STATUS_SCHEDULED:
            refill.status = SongSubmission.STATUS_APPROVED
            refill.save(update_fields=["status", "updated_at"])
            lifecycle.notify_correction(refill, "你的歌曲回到待播池")
        old.status = SongSubmission.STATUS_SCHEDULED
        old.save(update_fields=["status", "updated_at"])
        draw.submission = old
        draw.klass_id = state.get("klass") or draw.klass_id
        draw.status = SongDraw.STATUS_SCHEDULED if draw.scheduled_date else SongDraw.STATUS_DEFERRED
        draw.note = state.get("previous_note", "") or ""
        draw.undo_state = {}
        draw.decided_by = actor
        draw.decided_at = now
        draw.save(update_fields=[
            "submission", "klass", "status", "note", "undo_state", "decided_by", "decided_at",
        ])
        lifecycle.audit(
            draw.week.season, actor, "undo_redraw",
            target_type="draw", target_id=draw.pk, submission=old,
            detail={"submission": old.pk},
        )
    lifecycle.notify_correction(old, "老师撤销了重抽，你的歌曲恢复待播")
    return draw


def week_overview(season, day) -> dict:
    """教师端本周排期：本周 5 个名额 + 所有待排期 / 顺延件。"""
    week = ensure_week(season, day)
    draws = list(
        SongDraw.objects.filter(week=week)
        .select_related("grade", "klass", "submission")
        .order_by("slot_index")
    )
    carry = list(
        SongDraw.objects.filter(
            week__season=season,
            scheduled_date__isnull=True,
            status__in=[SongDraw.STATUS_PENDING, SongDraw.STATUS_DEFERRED],
        )
        .exclude(week=week)
        .select_related("grade", "klass", "submission", "week")
        .order_by("week__iso_year", "week__iso_week", "slot_index")
    )
    return {"week": week, "draws": draws, "carry": carry}


def pending_submissions_for_class(season, klass, *, exclude_ids=None):
    """班级候选池（教师端 / 审计展示用）。"""
    return SongSubmission.objects.filter(
        season=season,
        student__klass=klass,
        status=SongSubmission.STATUS_APPROVED,
        student__success_count=0,
    ).exclude(pk__in=exclude_ids or []).order_by("id")


def next_week_bounds(today) -> tuple:
    """下一周的周一、周日（ISO 周）。"""
    monday = today - timedelta(days=today.isoweekday() - 1) + timedelta(days=7)
    return monday, monday + timedelta(days=6)


def generate_next_week(season, today=None) -> dict:
    """提前生成下一周排期（周前离线准备歌单用）。

    与逐日 ``ensure_day`` 同一套规则：先把本周未处理（已排期但没点已播放/
    失效）的歌自动顺延，然后依次排满下一周每个跑操日。生成后下周每天的
    ``ensure_day`` 都会直接沿用既有结果（当天结果固定、不重抽）。

    只允许在本周跑操日全部结束之后调用：否则会把本周还没播（可能今天
    下午就播）的排期提前当顺延带走。

    整段必须在一个事务里：``defer_stale_draws`` 用 ``select_for_update``，
    PostgreSQL 下在事务外调用会直接抛 ``TransactionManagementError``（500）；
    顺带保证多天排期要么全成、要么全不动。
    """
    today = today or song_today()
    with transaction.atomic():
        monday_this = today - timedelta(days=today.isoweekday() - 1)
        if any(season.is_running_on(monday_this + timedelta(days=i)) and
               monday_this + timedelta(days=i) >= today for i in range(7)):
            raise lifecycle.SongStateError("本周还有跑操日没结束：结束后再提前生成下周排期")

        monday, _sunday = next_week_bounds(today)
        days = [
            monday + timedelta(days=i)
            for i in range(7)
            if season.is_running_on(monday + timedelta(days=i))
        ]
        if not days:
            raise lifecycle.SongStateError("下一周没有跑操日（已超出学期或都是非跑操日）")

        # 先按今天把本周未处理的排期结算为顺延（它们会排到下周最前面）。
        defer_stale_draws(season, today)
        total = 0
        for day in days:
            total += len(ensure_day(season, day, defer_stale=False))
    iso = monday.isocalendar()
    return {
        "iso_year": int(iso[0]),
        "iso_week": int(iso[1]),
        "days": [day.isoformat() for day in days],
        "count": total,
    }


def next_week_fingerprint(season, iso_year: int, iso_week: int) -> str:
    """下一周排期内容指纹（清单是否有变化，看它就行）。"""
    rows = SongDraw.objects.filter(
        week__season=season, week__iso_year=iso_year, week__iso_week=iso_week,
    ).order_by("scheduled_date", "slot_index", "id").values_list(
        "id", "scheduled_date", "slot_index", "grade_id", "klass_id", "submission_id", "status",
    )
    payload = "|".join(
        ",".join("" if value is None else str(value) for value in row) for row in rows
    )
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


def next_week_export_changed(season, today=None) -> bool:
    """导出过次周歌单、且之后再变化 → True（提示重新导出）。"""
    today = today or song_today()
    monday, _sunday = next_week_bounds(today)
    iso = monday.isocalendar()
    record = SongNextWeekExport.objects.filter(
        season=season, iso_year=int(iso[0]), iso_week=int(iso[1]),
    ).first()
    if record is None:
        return False
    return record.fingerprint != next_week_fingerprint(season, int(iso[0]), int(iso[1]))
