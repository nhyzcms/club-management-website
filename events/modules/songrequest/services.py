"""学生档案、配额、去重与投稿创建（视图层只做参数 / 权限）。"""
from __future__ import annotations

from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from . import ai, lifecycle
from .links import LinkError, normalize_artist, normalize_title, parse_song_url
from .models import SongClass, SongGrade, SongRule, SongStudent, SongSubmission


class SubmissionError(ValueError):
    """业务拒绝；``str(exc)`` 可直接展示给学生。"""


SUBMIT_LIMIT = 3
DAILY_LIMIT = 2
SUCCESS_LIMIT = 1
RECENT_PLAYED_DAYS = 30


def _profile_name(user) -> str:
    identity = getattr(user, "identity_record", None)
    return ((getattr(identity, "real_name", "") or "").strip() or user.get_username())[:64]


def get_student(season, user):
    return SongStudent.objects.filter(season=season, user=user).first()


def set_profile(season, user, *, real_name: str, grade_key: str, class_name: str) -> SongStudent:
    """首次登记姓名 / 年级 / 班级；登记即锁定，本学期不能再改。"""
    if season.status != season.STATUS_ACTIVE:
        raise SubmissionError("当前学期未开放")
    today = timezone.localdate()
    if today < season.start_date or today > season.end_date:
        raise SubmissionError("当前不在学期时间范围内")
    real_name = (real_name or "").strip()[:64]
    grade_key = (grade_key or "").strip()
    class_name = (class_name or "").strip()[:32]
    if not real_name:
        raise SubmissionError("请填写点歌人姓名")
    if not grade_key or not class_name:
        raise SubmissionError("请选择年级和班级")

    with transaction.atomic():
        student = (
            SongStudent.objects.select_for_update()
            .filter(season=season, user=user)
            .first()
        )
        if student is not None and student.class_locked_at is not None:
            raise SubmissionError("班级已在首次登记时锁定，下学期才会自动解锁")
        grade = SongGrade.objects.filter(season=season, key=grade_key).first()
        if grade is None:
            raise SubmissionError("年级不存在，请刷新页面后重选")
        klass = SongClass.objects.filter(grade=grade, name=class_name).first()
        if klass is None:
            raise SubmissionError("班级不存在，请刷新页面后重选")
        if student is None:
            student = SongStudent.objects.create(
                season=season, user=user, real_name=real_name, grade=grade, klass=klass,
                class_locked_at=timezone.now(),
            )
        else:
            student.real_name = real_name
            student.grade = grade
            student.klass = klass
            student.class_locked_at = timezone.now()
            student.save(update_fields=[
                "real_name", "grade", "klass", "class_locked_at", "updated_at",
            ])
    return student


def _duplicate_reason(season, *, url_key: str, title_norm: str, artist_norm: str) -> str:
    cutoff = timezone.now() - timedelta(days=RECENT_PLAYED_DAYS)
    active = SongSubmission.objects.filter(
        season=season, status__in=SongSubmission.ACTIVE_STATUSES,
    )
    if active.filter(url_key=url_key).exists():
        return "这首歌已经在待播池 / 审核队列里了"
    if active.filter(title_norm=title_norm, artist_norm=artist_norm).exists():
        return "同一首歌（歌名 + 演唱者）已经在待播池 / 审核队列里了"
    recent = SongSubmission.objects.filter(
        status=SongSubmission.STATUS_PLAYED, played_at__gte=cutoff,
    )
    if recent.filter(url_key=url_key).exists():
        return "这首歌近 30 天内在全校播放过"
    if recent.filter(title_norm=title_norm, artist_norm=artist_norm).exists():
        return "同一首歌近 30 天内在全校播放过"
    return ""


def create_submission(
    season, user, *, title: str, artist: str, platform: str, url: str,
) -> SongSubmission:
    """创建投稿：配额 → 链接 → 去重 → 落库 → 排队 AI / 人工。

    并发安全：锁 SongStudent 行；配额与去重都在同一事务里判定。
    """
    if season.status != season.STATUS_ACTIVE:
        raise SubmissionError("当前学期未开放点歌")
    today = timezone.localdate()
    if today < season.start_date or today > season.end_date:
        raise SubmissionError("当前不在学期时间范围内")

    title = (title or "").strip()[:120]
    artist = (artist or "").strip()[:120]
    if not title or not artist:
        raise SubmissionError("歌名和演唱者都要填")
    try:
        parsed = parse_song_url(url, platform=platform)
    except LinkError as exc:
        raise SubmissionError(str(exc)) from exc

    title_norm = normalize_title(title)
    artist_norm = normalize_artist(artist)
    if not title_norm or not artist_norm:
        raise SubmissionError("歌名或演唱者无法识别，请换一种写法")

    with transaction.atomic():
        student = (
            SongStudent.objects.select_for_update()
            .filter(season=season, user=user)
            .first()
        )
        if student is None or student.klass_id is None:
            raise SubmissionError("请先登记点歌人姓名、年级和班级")
        if student.success_count >= SUCCESS_LIMIT:
            raise SubmissionError("你本学期已经有一首歌被播放过了，名额让给其他同学吧")
        if student.submit_count >= SUBMIT_LIMIT:
            raise SubmissionError(f"本学期最多提交 {SUBMIT_LIMIT} 次，已经用完了")
        day_used = student.day_submit_count if student.last_submit_date == today else 0
        if day_used >= DAILY_LIMIT:
            raise SubmissionError(f"每天最多提交 {DAILY_LIMIT} 次，明天再来吧")
        if SongSubmission.objects.filter(
            student=student, status__in=SongSubmission.ACTIVE_STATUSES,
        ).exists():
            raise SubmissionError("你已有一首歌在审核中 / 待播放，等它播完、撤回或被打回后再提交")

        reason = _duplicate_reason(
            season,
            url_key=parsed.url_key,
            title_norm=title_norm,
            artist_norm=artist_norm,
        )
        if reason:
            raise SubmissionError(reason)

        submission = SongSubmission.objects.create(
            season=season,
            student=student,
            title=title,
            artist=artist,
            platform=parsed.platform,
            url=url.strip()[:500],
            url_key=parsed.url_key,
            title_norm=title_norm,
            artist_norm=artist_norm,
            status=SongSubmission.STATUS_AI_PENDING,
        )
        student.submit_count += 1
        student.day_submit_count = day_used + 1
        student.last_submit_date = today
        student.save(update_fields=[
            "submit_count", "day_submit_count", "last_submit_date", "updated_at",
        ])

    # 事务提交后再起线程 / 投通知，避免读到未提交的行。
    transaction.on_commit(lambda: ai.queue_review(submission.pk))
    return submission


def quotas(season, user) -> dict:
    """前端口径的剩余次数。"""
    student = get_student(season, user)
    today = timezone.localdate()
    if student is None:
        return {
            "registered": False,
            "submit_limit": SUBMIT_LIMIT, "submit_used": 0, "submit_remaining": SUBMIT_LIMIT,
            "daily_limit": DAILY_LIMIT, "daily_used": 0,
            "success_limit": SUCCESS_LIMIT, "success_used": 0,
            "active": False, "can_submit": False,
            "reason": "请先登记姓名、年级和班级",
        }
    day_used = student.day_submit_count if student.last_submit_date == today else 0
    active = SongSubmission.objects.filter(
        student=student, status__in=SongSubmission.ACTIVE_STATUSES,
    ).first()
    remaining = max(0, SUBMIT_LIMIT - student.submit_count)
    can = (
        student.success_count < SUCCESS_LIMIT
        and remaining > 0
        and day_used < DAILY_LIMIT
        and active is None
    )
    reason = ""
    if student.success_count >= SUCCESS_LIMIT:
        reason = "本学期名额已用"
    elif remaining <= 0:
        reason = "本学期提交次数已用完"
    elif day_used >= DAILY_LIMIT:
        reason = "今日提交次数已用完"
    elif active is not None:
        reason = "已有一首歌在审核中 / 待播放"
    return {
        "registered": True,
        "submit_limit": SUBMIT_LIMIT,
        "submit_used": student.submit_count,
        "submit_remaining": remaining,
        "daily_limit": DAILY_LIMIT,
        "daily_used": day_used,
        "success_limit": SUCCESS_LIMIT,
        "success_used": student.success_count,
        "active": active is not None,
        "can_submit": can,
        "reason": reason,
        "grade": student.grade.label if student.grade_id else "",
        "class_name": student.klass.name if student.klass_id else "",
        "real_name": student.real_name,
        "class_locked": student.class_locked_at is not None,
    }


def default_rule(season) -> SongRule:
    rule, _ = SongRule.objects.get_or_create(season=season)
    return rule
