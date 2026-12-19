"""跑操点歌 · 新学期继承上学期未播放歌曲。

只在启用新学期时按管理员选择执行一次：把上学期「已审核通过、尚未播放」
（待播放 / 已排期）的投稿复制到新学期，旧学期记录原样保留供归档查看。
新学期按年级键 / 班级名匹配配置，未启用的年级或班级对应歌曲跳过并回报原因。
"""
from __future__ import annotations

from django.db import transaction
from django.utils import timezone

from . import services
from .models import SongClass, SongGrade, SongSeason, SongStudent, SongSubmission

#: 可继承状态：已通过审核、尚未播放；旧「已排期」在新学期重置为「待播放」。
ELIGIBLE_STATUSES = (
    SongSubmission.STATUS_APPROVED,
    SongSubmission.STATUS_SCHEDULED,
)

REASON_NO_PROFILE = "学生档案缺少年级或班级"
REASON_GRADE_INACTIVE = "年级未在新学期启用"
REASON_CLASS_INACTIVE = "班级未在新学期启用"
REASON_STUDENT_ACTIVE = "新学期该学生已有未播放投稿"
REASON_DUPLICATE_SONG = "新学期已有同曲投稿"


def previous_season_for(season: SongSeason) -> SongSeason | None:
    """目标学期的「上学期」：优先更早开始的最近一个学期。"""
    qs = SongSeason.objects.exclude(pk=season.pk)
    earlier = qs.filter(start_date__lt=season.start_date).order_by("-start_date", "-id").first()
    if earlier is not None:
        return earlier
    return qs.order_by("-start_date", "-id").first()


def _target_maps(season: SongSeason):
    grades: dict[str, SongGrade] = {}
    classes: dict[tuple[str, str], SongClass] = {}
    for grade in season.grades.filter(active=True).order_by("sort", "id"):
        grades[grade.key] = grade
        for klass in grade.classes.filter(active=True).order_by("sort", "id"):
            classes[(grade.key, klass.name)] = klass
    return grades, classes


def _evaluate(season: SongSeason, previous: SongSeason | None) -> dict:
    """计算可继承与跳过的歌曲；不做任何写入（预览与执行共用）。"""
    if previous is None:
        return {
            "previous_season": None,
            "entries": [],
        }
    grades, classes = _target_maps(season)
    target_active = SongSubmission.objects.filter(
        season=season, status__in=SongSubmission.ACTIVE_STATUSES,
    )
    existing_url_keys = set(target_active.values_list("url_key", flat=True))
    existing_meta = set(target_active.values_list("title_norm", "artist_norm"))
    existing_active_users = set(target_active.values_list("student__user_id", flat=True))
    existing_students = {
        student.user_id: student
        for student in SongStudent.objects.filter(season=season).select_related("user")
    }

    old_submissions = (
        SongSubmission.objects.filter(season=previous, status__in=ELIGIBLE_STATUSES)
        .select_related(
            "student", "student__user", "student__grade", "student__klass",
        )
        .order_by("created_at", "id")
    )
    entries: list[dict] = []
    planned_url_keys: set[str] = set()
    planned_meta: set[tuple[str, str]] = set()
    planned_users: set[int] = set()
    for submission in old_submissions:
        old_student = submission.student
        old_grade = old_student.grade
        old_klass = old_student.klass
        reason = ""
        new_grade = None
        new_klass = None
        if old_grade is None or old_klass is None:
            reason = REASON_NO_PROFILE
        else:
            new_grade = grades.get(old_grade.key)
            if new_grade is None:
                reason = REASON_GRADE_INACTIVE
            else:
                new_klass = classes.get((old_grade.key, old_klass.name))
                if new_klass is None:
                    reason = REASON_CLASS_INACTIVE

        url_key = submission.url_key or ""
        meta_key = (submission.title_norm or "", submission.artist_norm or "")
        if not reason:
            user_id = old_student.user_id
            if user_id in existing_active_users or user_id in planned_users:
                reason = REASON_STUDENT_ACTIVE
            elif url_key in existing_url_keys or url_key in planned_url_keys:
                reason = REASON_DUPLICATE_SONG
            elif meta_key in existing_meta or meta_key in planned_meta:
                reason = REASON_DUPLICATE_SONG
        if not reason:
            planned_url_keys.add(url_key)
            planned_meta.add(meta_key)
            planned_users.add(old_student.user_id)
        entries.append({
            "submission": submission,
            "student": old_student,
            "existing_student": existing_students.get(old_student.user_id),
            "new_grade": new_grade,
            "new_klass": new_klass,
            "reason": reason,
        })
    return {
        "previous_season": previous,
        "entries": entries,
    }


def _group_skipped(entries: list[dict]) -> list[dict]:
    groups: dict[str, dict] = {}
    for entry in entries:
        reason = entry["reason"]
        if not reason:
            continue
        group = groups.setdefault(reason, {"reason": reason, "count": 0, "titles": []})
        group["count"] += 1
        title = entry["submission"].title
        if title not in group["titles"]:
            group["titles"].append(title)
    return list(groups.values())


def _summary(previous: SongSeason | None, entries: list[dict]) -> dict:
    eligible = sum(1 for entry in entries if not entry["reason"])
    skipped_entries = [entry for entry in entries if entry["reason"]]
    skipped_groups = _group_skipped(entries)
    return {
        "previous_season": (
            {"id": previous.pk, "name": previous.name} if previous is not None else None
        ),
        "eligible_count": eligible,
        "skipped_count": len(skipped_entries),
        "total_count": len(entries),
        "skipped_groups": skipped_groups,
    }


def preview(season: SongSeason, *, previous: SongSeason | None = None) -> dict:
    """启用前预览：返回可继承数量与跳过原因（只读）。"""
    previous = previous if previous is not None else previous_season_for(season)
    evaluation = _evaluate(season, previous)
    return _summary(previous, evaluation["entries"])


@transaction.atomic
def inherit_unplayed(
    season: SongSeason, *, previous: SongSeason | None = None, actor=None,
) -> dict:
    """把上学期未播放的已通过投稿复制到新学期。

    调用方负责确认目标学期是刚启用（避免重复继承）；旧「已排期」在新学期
    状态重置为「待播放」，旧学期的投稿与排期记录保持不变。
    """
    previous = previous if previous is not None else previous_season_for(season)
    evaluation = _evaluate(season, previous)
    entries = evaluation["entries"]
    summary = _summary(previous, entries)
    inherited = 0
    profiles_created = 0
    now = timezone.now()
    for entry in entries:
        if entry["reason"]:
            continue
        old_student = entry["student"]
        new_grade = entry["new_grade"]
        new_klass = entry["new_klass"]
        student = entry["existing_student"]
        if student is None:
            student = SongStudent.objects.create(
                season=season,
                user=old_student.user,
                real_name=services.student_real_name(old_student)[:64],
                grade=new_grade,
                klass=new_klass,
                class_locked_at=now,
                submit_count=1,
                day_submit_count=0,
                last_submit_date=None,
                success_count=0,
            )
            profiles_created += 1
            entry["existing_student"] = student
        else:
            updates = ["submit_count", "updated_at"]
            if student.grade_id is None:
                student.grade = new_grade
                updates.append("grade")
            if student.klass_id is None:
                student.klass = new_klass
                updates.append("klass")
            if student.class_locked_at is None:
                student.class_locked_at = now
                updates.append("class_locked_at")
            student.submit_count += 1
            student.save(update_fields=updates)

        old = entry["submission"]
        copied = SongSubmission.objects.create(
            season=season,
            student=student,
            title=old.title,
            artist=old.artist,
            platform=old.platform,
            url=old.url,
            url_key=old.url_key,
            title_norm=old.title_norm,
            artist_norm=old.artist_norm,
            status=SongSubmission.STATUS_APPROVED,
            meta_snapshot=old.meta_snapshot or {},
            ai_verdict=old.ai_verdict or {},
            ai_comment=old.ai_comment,
            ai_confidence=old.ai_confidence,
            ai_checked_at=old.ai_checked_at,
            review_note=old.review_note,
            reviewed_by=old.reviewed_by,
            reviewed_at=old.reviewed_at,
        )
        if old.created_at is not None:
            SongSubmission.objects.filter(pk=copied.pk).update(created_at=old.created_at)
        inherited += 1
    summary["inherited_count"] = inherited
    summary["student_profiles_created"] = profiles_created
    return summary
