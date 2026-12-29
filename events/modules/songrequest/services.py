"""学生档案、配额、去重与投稿创建（视图层只做参数 / 权限）。"""
from __future__ import annotations

import hashlib
from datetime import timedelta

from django.db import IntegrityError, connection, transaction
from django.utils import timezone

from common.api_errors import PublicValueError
from . import ai, lifecycle, metadata as metadata_module
from .defaults import default_rule_values
from .links import LinkError, normalize_artist, normalize_title, parse_song_url
from .models import (
    SongClass,
    SongGrade,
    SongQuotaAdjustment,
    SongRule,
    SongSeason,
    SongStudent,
    SongSubmission,
)
from .timeutils import SONG_TZ, song_today



class SubmissionError(PublicValueError):
    """业务拒绝；公开文案可直接展示给学生。"""

    code = "song_submission_rejected"


class StudentProfileError(SubmissionError):
    """管理端资料修改失败，API 用错误码查找对外文案。"""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class MetadataMismatch(SubmissionError):
    """链接里的曲目与学生填写的歌名 / 演唱者不一致（交叉验证未通过）。

    ``fetched`` 供视图回传前端：学生可一键把平台信息填回表单再提交。
    """

    code = "metadata_mismatch"

    def __init__(self, fetched_title: str, fetched_artist: str):
        self.fetched = {"title": fetched_title, "artist": fetched_artist}
        super().__init__(
            f"链接里的歌曲是《{fetched_title}》— {fetched_artist}，与填写的不一致；"
            "请核对歌名 / 演唱者后重新提交"
        )


SUBMIT_LIMIT = 3
DAILY_LIMIT = 2
SUCCESS_LIMIT = 1
RECENT_PLAYED_DAYS = 30

_ACTIVE_STATUS_HINTS = {
    SongSubmission.STATUS_AI_PENDING: "在 AI 初审中",
    SongSubmission.STATUS_MANUAL_PENDING: "待人工审核",
    SongSubmission.STATUS_APPROVED: "在待播池等待排期",
    SongSubmission.STATUS_SCHEDULED: "已排期，等待播放",
}


def active_submission_hint(status: str) -> str:
    """学生已有一首活跃投稿时的准确状态描述（覆盖已排期）。"""
    return _ACTIVE_STATUS_HINTS.get(status, "正在处理中")


def account_real_name(user) -> str:
    """账户实名（``AccountIdentity.real_name``），点歌档案姓名唯一来源。

    2026-12 起姓名不再由学生在点歌页填写：注册 / 认证时已经写过实名，
    这里直接取账户上的那一份。**不**回退到登录名——回退会让「没填实名」
    悄悄变成学号 / 昵称，档案里出现一批假姓名。
    """
    identity = getattr(user, "identity_record", None)
    return ((getattr(identity, "real_name", "") or "").strip())[:64]


def student_real_name(student) -> str:
    """点歌学生的显示姓名：**强制读账户实名** ``AccountIdentity.real_name``。

    档案 ``SongStudent.real_name`` 只是登记时的快照；账户实名每年可改一次，
    改名后快照会过期。所以读取一律走实时账户实名，只有账户实名为空
    （历史数据）时才回退到档案快照。
    """
    if student is None:
        return ""
    user = getattr(student, "user", None)
    live = account_real_name(user) if user is not None else ""
    return live or (getattr(student, "real_name", "") or "")


def actor_display_name(user) -> str:
    """管理端展示用姓名：优先账户实名，空则回退登录名。

    不要用 ``User.get_full_name()``：Django 按西方顺序拼 ``first_name last_name``，
    中文名会显示成「名 姓」（如「煜 阙」），而且这两个字段不是本站的姓名来源。
    """
    if user is None:
        return ""
    return account_real_name(user) or user.username


def get_student(season, user):
    return SongStudent.objects.filter(season=season, user=user).first()


def set_profile(season, user, *, grade_key: str, class_name: str) -> SongStudent:
    """首次登记年级 / 班级（姓名锁定账户实名）；登记即锁定，本学期不能再改。"""
    if season.status != season.STATUS_ACTIVE:
        raise SubmissionError("当前学期未开放")
    today = song_today()
    if today < season.start_date or today > season.end_date:
        raise SubmissionError("当前不在学期时间范围内")
    real_name = account_real_name(user)
    grade_key = (grade_key or "").strip()
    class_name = (class_name or "").strip()[:32]
    if not real_name:
        raise SubmissionError("账户无对应真实姓名，请先在个人资料中补填")
    if not grade_key or not class_name:
        raise SubmissionError("请选择年级和班级")

    with transaction.atomic():
        season = SongSeason.objects.select_for_update(no_key=True).get(pk=season.pk)
        if season.status != SongSeason.STATUS_ACTIVE or season.suspended:
            raise SubmissionError("当前学期未开放")
        student = (
            SongStudent.objects.select_for_update()
            .filter(season=season, user=user)
            .first()
        )
        if student is not None and student.class_locked_at is not None:
            raise SubmissionError("班级已在首次登记时锁定，下学期才会自动解锁")
        grade = SongGrade.objects.filter(season=season, key=grade_key, active=True).first()
        if grade is None:
            raise SubmissionError("年级不存在或已停用，请刷新页面后重选")
        klass = SongClass.objects.filter(grade=grade, name=class_name, active=True).first()
        if klass is None:
            raise SubmissionError("班级不存在或已停用，请刷新页面后重选")
        if student is None:
            try:
                with transaction.atomic():
                    student = SongStudent.objects.create(
                        season=season, user=user, real_name=real_name,
                        grade=grade, klass=klass, class_locked_at=timezone.now(),
                    )
            except IntegrityError:
                # 并发首次登记：另一请求已插入，重新加锁后再走更新分支。
                student = (
                    SongStudent.objects.select_for_update()
                    .filter(season=season, user=user)
                    .first()
                )
                if student is None:
                    raise
                if student.class_locked_at is not None:
                    raise SubmissionError("班级已在首次登记时锁定，下学期才会自动解锁")
        class_changed = student.grade_id != grade.pk or student.klass_id != klass.pk
        student.real_name = real_name
        student.grade = grade
        student.klass = klass
        student.class_locked_at = timezone.now()
        student.save(update_fields=[
            "real_name", "grade", "klass", "class_locked_at", "updated_at",
        ])
        if class_changed:
            from . import queue

            queue.on_student_class_changed(student, actor=user)
    return student


def _lock_duplicate_keys(season, *, url_key: str, title_norm: str, artist_norm: str) -> None:
    """PostgreSQL 事务级咨询锁：同曲并发提交时串行化去重判断。

    SQLite 测试库没有 advisory lock；生产 PostgreSQL 生效。按排序后的 key
    依次加锁，避免不同请求锁顺序相反造成死锁。
    """
    if connection.vendor != "postgresql":
        return
    keys = sorted({
        f"url:{url_key}",
        f"meta:{title_norm}|{artist_norm}",
    })
    with connection.cursor() as cursor:
        for key in keys:
            digest = int(hashlib.sha256(key.encode("utf-8")).hexdigest()[:16], 16)
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [digest % (2**63)])


def _duplicate_reason(season, *, url_key: str, title_norm: str, artist_norm: str) -> str:
    cutoff = timezone.now() - timedelta(days=RECENT_PLAYED_DAYS)
    active = SongSubmission.objects.filter(
        season=season, status__in=SongSubmission.ACTIVE_STATUSES,
    )
    if active.filter(url_key=url_key).exists():
        return "这首歌已经在待播池 / 审核队列里了"
    if active.filter(title_norm=title_norm, artist_norm=artist_norm).exists():
        return "同一首歌（歌名 + 演唱者）已经在待播池 / 审核队列里了"
    # 只和本学期的播放记录去重：新学期不继承旧学期的点歌记录。
    recent = SongSubmission.objects.filter(
        season=season,
        status=SongSubmission.STATUS_PLAYED,
        played_at__gte=cutoff,
    )
    if recent.filter(url_key=url_key).exists():
        return "这首歌近 30 天内在全校播放过"
    if recent.filter(title_norm=title_norm, artist_norm=artist_norm).exists():
        return "同一首歌近 30 天内在全校播放过"
    return ""


def _verify_metadata(parsed, *, title_norm: str, artist_norm: str) -> dict:
    """抓平台元数据并与学生填写交叉验证，返回落库用快照。

    - 抓不到（网络 / 酷狗不支持 / 曲目页信息不全）：status=unavailable，不拦投稿；
    - 抓到但不一致：status=mismatch 并抛 ``MetadataMismatch``（落库前打回）；
    - 一致：status=matched。
    """
    result = metadata_module.fetch_metadata(parsed)
    snapshot = {
        "source": parsed.platform,
        "status": "unavailable",
        "reason": result.reason,
        "checked_at": timezone.now().isoformat(),
    }
    if result.metadata is None:
        return snapshot

    meta = result.metadata
    snapshot.update({
        "title": meta.title,
        "artist": meta.artist,
        "album": meta.album,
        "duration_ms": meta.duration_ms,
    })
    meta_title = normalize_title(meta.title)
    meta_artist = normalize_artist(meta.artist)
    if not meta_title or not meta_artist:
        snapshot["reason"] = "平台元数据不完整，按你填写的信息校验"
        return snapshot
    if (meta_title, meta_artist) != (title_norm, artist_norm):
        snapshot["status"] = "mismatch"
        raise MetadataMismatch(meta.title, meta.artist)
    snapshot["status"] = "matched"
    return snapshot


def create_submission(
    season, user, *, title: str, artist: str, url: str, platform: str | None = None,
) -> SongSubmission:
    """创建投稿：配额 → 链接 → 元数据交叉验证 → 去重 → 落库 → 排队 AI / 人工。

    ``platform`` 只为兼容旧客户端保留；平台一律从链接识别（学生不再手选）。
    并发安全：锁 SongStudent 行；配额与去重都在同一事务里判定。网络抓取在
    事务外完成，绝不在持锁期间等第三方接口。
    """
    if season.status != season.STATUS_ACTIVE:
        raise SubmissionError("当前学期未开放点歌")
    today = song_today()
    if today < season.start_date or today > season.end_date:
        raise SubmissionError("当前不在学期时间范围内")

    title = (title or "").strip()[:120]
    artist = (artist or "").strip()[:120]
    if not title or not artist:
        raise SubmissionError("歌名和演唱者都要填")
    try:
        parsed = parse_song_url(url, platform=platform or None)
    except LinkError as exc:
        raise SubmissionError(exc.public_message) from exc

    title_norm = normalize_title(title)
    artist_norm = normalize_artist(artist)
    if not title_norm or not artist_norm:
        raise SubmissionError("歌名或演唱者无法识别，请换一种写法")

    meta_snapshot = _verify_metadata(parsed, title_norm=title_norm, artist_norm=artist_norm)

    with transaction.atomic():
        student = (
            SongStudent.objects.select_for_update()
            .filter(season=season, user=user)
            .first()
        )
        if student is None or student.klass_id is None:
            raise SubmissionError("请先登记年级和班级")
        if (student.grade_id and not student.grade.active) or (
            student.klass_id and not student.klass.active
        ):
            raise SubmissionError("你的年级 / 班级已停用，请联系老师更正后再提交")
        if student.success_count >= SUCCESS_LIMIT:
            raise SubmissionError("你本学期已经有一首歌被播放过了，名额让给其他同学吧")
        if student.submit_count >= SUBMIT_LIMIT:
            raise SubmissionError(f"本学期最多提交 {SUBMIT_LIMIT} 次，已经用完了")
        day_used = student.day_submit_count if student.last_submit_date == today else 0
        if day_used >= DAILY_LIMIT:
            raise SubmissionError(f"每天最多提交 {DAILY_LIMIT} 次，明天再来吧")

        _lock_duplicate_keys(
            season,
            url_key=parsed.url_key,
            title_norm=title_norm,
            artist_norm=artist_norm,
        )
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
            meta_snapshot=meta_snapshot,
            status=SongSubmission.STATUS_AI_PENDING,
            ai_queued_at=timezone.now(),
        )
        student.submit_count += 1
        student.day_submit_count = day_used + 1
        student.last_submit_date = today
        student.save(update_fields=[
            "submit_count", "day_submit_count", "last_submit_date", "updated_at",
        ])

    # 事务提交后再起线程 / 投通知，避免读到未提交的行。
    transaction.on_commit(lambda: ai.queue_review(submission.pk, submission.ai_queued_at))
    return submission


def quotas(season, user) -> dict:
    """前端口径的剩余次数。"""
    student = get_student(season, user)
    today = song_today()
    if student is None:
        return {
            "registered": False,
            "submit_limit": SUBMIT_LIMIT, "submit_used": 0, "submit_remaining": SUBMIT_LIMIT,
            "daily_limit": DAILY_LIMIT, "daily_used": 0,
            "success_limit": SUCCESS_LIMIT, "success_used": 0,
            "active": False, "can_submit": False,
            "reason": "请先登记年级和班级",
        }
    day_used = student.day_submit_count if student.last_submit_date == today else 0
    active = SongSubmission.objects.filter(
        student=student, status__in=SongSubmission.ACTIVE_STATUSES,
    ).first()
    remaining = max(0, SUBMIT_LIMIT - student.submit_count)
    inactive = bool(
        (student.grade_id and not student.grade.active)
        or (student.klass_id and not student.klass.active)
    )
    can = (
        not inactive
        and student.success_count < SUCCESS_LIMIT
        and remaining > 0
        and day_used < DAILY_LIMIT
    )
    reason = ""
    if inactive:
        reason = "你的年级 / 班级已停用，请联系老师更正"
    elif student.success_count >= SUCCESS_LIMIT:
        reason = "本学期名额已用"
    elif remaining <= 0:
        reason = "本学期提交次数已用完"
    elif day_used >= DAILY_LIMIT:
        reason = "今日提交次数已用完"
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
        "real_name": student_real_name(student),
        "class_locked": student.class_locked_at is not None,
    }


def ensure_rule(season) -> SongRule:
    """取/建学期规则；新建时填入默认黑名单（老师随后可在配置页增删）。"""
    rule, created = SongRule.objects.get_or_create(season=season)
    if created:
        for field, value in default_rule_values().items():
            setattr(rule, field, value)
        rule.save()
    return rule


def default_rule(season) -> SongRule:
    return ensure_rule(season)


@transaction.atomic
def update_student_profile(
    student: SongStudent, *, real_name: str, grade=None, klass=None,
    unlock: bool, actor,
) -> SongStudent:
    """管理端更正学生姓名 / 年级 / 班级；可选解锁，让本人重新登记。"""
    season = SongSeason.objects.select_for_update(no_key=True).get(pk=student.season_id)
    if season.status == SongSeason.STATUS_ARCHIVED:
        raise StudentProfileError("season_archived")
    student = SongStudent.objects.select_for_update().get(pk=student.pk)
    if grade is not None:
        if not SongGrade.objects.filter(pk=grade.pk, season=season, active=True).exists():
            raise StudentProfileError("grade_unavailable")
        if klass is None or not SongClass.objects.filter(pk=klass.pk, grade=grade, active=True).exists():
            raise StudentProfileError("class_unavailable")
    before = {
        "real_name": student.real_name,
        "grade": student.grade.label if student.grade_id else "",
        "class_name": student.klass.name if student.klass_id else "",
        "class_locked": student.class_locked_at is not None,
    }
    old_grade_id = student.grade_id
    old_klass_id = student.klass_id
    if real_name:
        student.real_name = real_name[:64]
        # 姓名唯一真源是账户实名（AccountIdentity.real_name）：点歌台各处读取都
        # 强制走那边，所以管理端「更正姓名」必须写穿过去，否则改完显示不变。
        from accounts.models import AccountIdentity

        AccountIdentity.objects.filter(user_id=student.user_id).update(
            real_name=real_name[:64],
        )
    if grade is not None:
        student.grade = grade
    if klass is not None:
        student.klass = klass
    class_changed = student.grade_id != old_grade_id or student.klass_id != old_klass_id
    if unlock:
        student.class_locked_at = None
    elif class_changed:
        student.class_locked_at = timezone.now()
    # 只改姓名时保持原锁定状态；否则管理员「只改姓名」会把刚解锁的学生又锁上。
    student.save(update_fields=[
        "real_name", "grade", "klass", "class_locked_at", "updated_at",
    ])
    lifecycle.audit(
        student.season, actor, "student_profile",
        target_type="student", target_id=student.pk,
        detail={
            "before": before,
            "after": {
                "real_name": student.real_name,
                "grade": student.grade.label if student.grade_id else "",
                "class_name": student.klass.name if student.klass_id else "",
                "class_locked": student.class_locked_at is not None,
            },
        },
    )
    if class_changed:
        # 新队列模型：同年级改班 → 改待播条目班级；跨年级 → 原位置同年级补位。
        from . import queue as queue_mod

        queue_mod.on_student_class_changed(student, actor=actor)
    lifecycle.notify_correction_user(
        student.user,
        title="点歌资料已更正",
        note="老师更正了你的点歌姓名 / 年级 / 班级。",
        group=f"student:{student.pk}",
    )
    return student


@transaction.atomic
def refund_submission_quota(student: SongStudent, actor) -> SongStudent:
    """管理端退还 1 次提交次数（含当日次数）。"""
    student = SongStudent.objects.select_for_update().get(pk=student.pk)
    before = {
        "submit_count": student.submit_count,
        "day_submit_count": student.day_submit_count,
    }
    student.submit_count = max(0, student.submit_count - 1)
    if student.last_submit_date == song_today():
        student.day_submit_count = max(0, student.day_submit_count - 1)
    student.save(update_fields=[
        "submit_count", "day_submit_count", "updated_at",
    ])
    lifecycle.audit(
        student.season, actor, "quota_refund",
        target_type="student", target_id=student.pk,
        detail={"before": before, "after": {
            "submit_count": student.submit_count,
            "day_submit_count": student.day_submit_count,
        }},
    )
    lifecycle.notify_correction_user(
        student.user,
        title="点歌提交次数已退还",
        note="老师退还了 1 次点歌提交次数。",
        group=f"student:{student.pk}",
    )
    return student


def _quota_adjust_balance(submission: SongSubmission) -> int:
    """这首投稿「已退未还」的累计次数（退还流水 - 恢复流水）。"""
    refunded = restored = 0
    for kind, delta in SongQuotaAdjustment.objects.filter(
        submission=submission,
    ).values_list("kind", "submit_delta"):
        if kind == SongQuotaAdjustment.KIND_REFUND:
            refunded += delta
        elif kind == SongQuotaAdjustment.KIND_RESTORE:
            restored += delta
    return refunded - restored


def refund_quota_for_invalid(
    submission: SongSubmission, *, actor=None, note: str = "",
) -> bool:
    """链接失效：同事务退还投稿额度（累计 + 当日），按流水幂等。

    用户口径（2026-12-17）：链接失效都返还；若次日才点失效，只返累计，不改
    已过去日期的当日计数 —— 当日计数只在 ``last_submit_date == 今天`` 时才有
    意义，隔天就不动它。返回是否本次真的退了。
    """
    with transaction.atomic():
        student = SongStudent.objects.select_for_update().get(pk=submission.student_id)
        if _quota_adjust_balance(submission) > 0:
            return False
        today = song_today()
        submit_delta = 1 if student.submit_count > 0 else 0
        day_delta = (
            1 if student.last_submit_date == today and student.day_submit_count > 0 else 0
        )
        if submit_delta == 0 and day_delta == 0:
            return False
        student.submit_count -= submit_delta
        student.day_submit_count -= day_delta
        student.save(update_fields=["submit_count", "day_submit_count", "updated_at"])
        SongQuotaAdjustment.objects.create(
            submission=submission,
            student=student,
            kind=SongQuotaAdjustment.KIND_REFUND,
            submit_delta=submit_delta,
            day_delta=day_delta,
            actor=actor,
            note=(note or "链接失效自动退还")[:300],
        )
        lifecycle.audit(
            submission.season, actor, "quota_refund_invalid",
            target_type="submission", target_id=submission.pk,
            detail={"submit_delta": submit_delta, "day_delta": day_delta},
        )
    return True


def restore_quota_for_invalid_undo(submission: SongSubmission, *, actor=None) -> bool:
    """撤销「链接失效」：把之前的自动退款反向补回（恢复原额度占用）。"""
    with transaction.atomic():
        student = SongStudent.objects.select_for_update().get(pk=submission.student_id)
        if _quota_adjust_balance(submission) <= 0:
            return False
        last_refund = (
            SongQuotaAdjustment.objects.filter(
                submission=submission, kind=SongQuotaAdjustment.KIND_REFUND,
            ).order_by("-id").first()
        )
        submit_delta = last_refund.submit_delta if last_refund is not None else 0
        today = song_today()
        refund_day = (
            timezone.localtime(last_refund.created_at, SONG_TZ).date()
            if last_refund is not None and last_refund.created_at
            else None
        )
        day_delta = (
            last_refund.day_delta
            if last_refund is not None and refund_day == today and student.last_submit_date == today
            else 0
        )
        if submit_delta == 0 and day_delta == 0:
            return False
        student.submit_count += submit_delta
        student.day_submit_count += day_delta
        student.save(update_fields=["submit_count", "day_submit_count", "updated_at"])
        SongQuotaAdjustment.objects.create(
            submission=submission,
            student=student,
            kind=SongQuotaAdjustment.KIND_RESTORE,
            submit_delta=submit_delta,
            day_delta=day_delta,
            actor=actor,
            note="撤销链接失效恢复",
        )
        lifecycle.audit(
            submission.season, actor, "quota_restore_invalid_undo",
            target_type="submission", target_id=submission.pk,
            detail={"submit_delta": submit_delta, "day_delta": day_delta},
        )
    return True
