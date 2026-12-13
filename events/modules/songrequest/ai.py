"""跑操点歌 · AI 初审（文本）。

边界（写在最前面，避免过度承诺）：

- AI **听不到音频**、**读不到歌词**；只能依据歌名 / 演唱者 / 平台链接与
  公开知识判断。因此它只负责「筛掉明确违规」，不确定一律转人工；
- 技术失败（网络 / 超时 / JSON 解析）**绝不判学生不合格**，转人工；
- 教师维护的硬名单先本地匹配（零成本、确定性），命中直接打回，不调用模型；
- AI 打回允许学生申请一次人工复核（见 lifecycle.appeal_ai_rejection）。
"""
from __future__ import annotations

import json
import threading
import time
from datetime import timedelta

from django.db import connection, transaction
from django.utils import timezone

from common.ai_openai import AIClientError, chat

from . import lifecycle
from .defaults import default_rule_values
from .models import SongAIConfig, SongRule, SongSubmission
from .links import normalize_title
from .rules import LANGUAGE_LABELS, hard_rule_hit, language_blocked

RETRY_ATTEMPTS = 3
RETRY_BACKOFF = (1, 2)
#: 每进程并发上限（2C2G 服务器保护；投稿量本来就小）。
REVIEW_CONCURRENCY = 2
_slots = threading.Semaphore(REVIEW_CONCURRENCY)
_sleep = time.sleep

#: 兼容旧版 AI 输出 / 旧快照里的地区枚举；新 prompt 只输出 ``language``。
_LEGACY_REGION_TO_LANGUAGE = {
    "cn": "华语", "jp": "日语", "kr": "韩语", "western": "英语",
    "other": "其他", "unknown": "无法判断",
}

_SYSTEM = (
    "你是中国中学校园跑操点歌的初审员。你只能依据歌名、演唱者、平台链接和"
    "公开知识判断；你听不到音频，也读不到歌词。不确定时必须标 uncertain，"
    "不要臆造。只输出一个 JSON 对象，不要任何解释文字。"
)

_PROMPT = """请判断这首投稿是否适合作为中学跑操音乐。

【投稿】
歌名：{title}
演唱者：{artist}
平台：{platform}
链接：{url}

【教师规则】
禁用歌词语言：{blocked_languages}
禁用歌曲（官方网络音乐黑名单 + 教师补充）：{banned_songs}
禁用作品 IP：{banned_ips}
禁用歌手：{banned_artists}
禁用歌名词：{banned_keywords}
允许纯音乐：{allow_instrumental}
教师补充：{custom_prompt}

【判断项】
1) 歌曲涉及的作品 IP 是否在禁用作品名单内（ip_blacklist_hit）；
2) 歌曲歌词的主要语言是什么（language：用中文写，如「日语」「韩语」「英语」「法语」「纯音乐」「无法判断」）；
3) 是否违反公序良俗（morality_risk: none/low/medium/high）；
4) 是否适合跑操使用（run_suitability: suitable/unknown/unsuitable）；
5) 综合结论 decision: pass/reject/uncertain。

【判定纪律】
- 只有明确命中禁用语言 / 禁用名单 / 高公序良俗风险时才可以 reject；
- 只能依据歌名、演唱者、平台信息和公开知识判断语言；无法判断时标 uncertain，不要猜；
- 纯音乐没有歌词，language 写「纯音乐」；
- reasons 用面向中学生的简短中文，最多 3 条，不要写内部推理。

只输出 JSON：
{{"decision":"pass|reject|uncertain","hard_rule_hit":false,
"ip_blacklist_hit":false,"ip_names":[],"language":"日语|韩语|英语|法语|纯音乐|无法判断",
"morality_risk":"none|low|medium|high",
"run_suitability":"suitable|unknown|unsuitable",
"confidence":0.0,"reasons":["..."]}}"""


def _clip_list(values, limit: int) -> str:
    items = [str(item) for item in (values or []) if str(item or "").strip()]
    if not items:
        return "（空）"
    if len(items) > limit:
        items = items[:limit] + [f"……共 {len(values)} 条"]
    return "、".join(items)


def build_messages(rule, submission: SongSubmission) -> list:
    codes = [str(item) for item in (getattr(rule, "blocked_languages", None) or [])]
    blocked = [LANGUAGE_LABELS.get(item, item) for item in codes]
    if "other" in codes:
        blocked.extend(
            token for token in str(getattr(rule, "blocked_language_other", "") or "").split()
            if token
        )
    prompt = _PROMPT.format(
        title=submission.title,
        artist=submission.artist,
        platform=submission.get_platform_display(),  # type: ignore[attr-defined]
        url=submission.url,
        blocked_languages="、".join(blocked) if blocked else "（无）",
        banned_songs=_clip_list(getattr(rule, "banned_song_keys", None), 200),
        banned_ips=_clip_list(getattr(rule, "banned_ip_keywords", None), 120),
        banned_artists=_clip_list(getattr(rule, "banned_artists", None), 100),
        banned_keywords=_clip_list(getattr(rule, "banned_title_keywords", None), 100),
        allow_instrumental="是" if getattr(rule, "allow_instrumental", True) else "否",
        custom_prompt=(getattr(rule, "custom_prompt", "") or "（无）")[:2000],
    )
    return [
        {"role": "system", "content": _SYSTEM},
        {"role": "user", "content": prompt},
    ]


def _as_bool(value) -> bool:
    return value is True


def parse_verdict(text: str) -> dict:
    """严格解析模型输出；不合规 raise AIClientError（可重试）。"""
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        raise AIClientError("verdict: no json object")
    try:
        data = json.loads(text[start : end + 1])
    except ValueError as exc:
        raise AIClientError("verdict: bad json") from exc
    if not isinstance(data, dict):
        raise AIClientError("verdict: not an object")

    decision = str(data.get("decision") or "").strip().lower()
    if decision not in ("pass", "reject", "uncertain"):
        raise AIClientError("verdict: bad decision")
    raw_language = data.get("language")
    if raw_language is None:
        # 兼容旧 prompt / 旧快照里的 region 枚举。
        legacy = str(data.get("region") or "").strip().lower()
        language = _LEGACY_REGION_TO_LANGUAGE.get(legacy, "无法判断")
    else:
        language = str(raw_language or "").strip()[:40] or "无法判断"
    morality = str(data.get("morality_risk") or "none").strip().lower()
    if morality not in ("none", "low", "medium", "high"):
        morality = "medium"
    suitability = str(data.get("run_suitability") or "unknown").strip().lower()
    if suitability not in ("suitable", "unknown", "unsuitable"):
        suitability = "unknown"
    try:
        confidence = float(data.get("confidence") or 0)
    except (TypeError, ValueError):
        confidence = 0.0
    confidence = min(1.0, max(0.0, confidence))

    reasons = data.get("reasons")
    if not isinstance(reasons, list):
        reasons = []
    reasons = [str(item).strip()[:160] for item in reasons[:5] if str(item or "").strip()]
    ip_names = data.get("ip_names")
    if not isinstance(ip_names, list):
        ip_names = []

    return {
        "decision": decision,
        "hard_rule_hit": _as_bool(data.get("hard_rule_hit")),
        "ip_blacklist_hit": _as_bool(data.get("ip_blacklist_hit")),
        "ip_names": [str(item)[:120] for item in ip_names[:10]],
        "language": language,
        "morality_risk": morality,
        "run_suitability": suitability,
        "confidence": round(confidence, 2),
        "reasons": reasons,
    }


def _ip_hit_verified(verdict: dict, rule) -> bool:
    """模型说命中 IP 时，要求它给出的作品名和配置名单有交集，防幻觉打回。"""
    names = [str(item) for item in (verdict.get("ip_names") or []) if str(item or "").strip()]
    configured = [
        normalize_title(item)
        for item in (getattr(rule, "banned_ip_keywords", None) or [])
        if normalize_title(item)
    ]
    if not names or not configured:
        return False
    for name in names:
        key = normalize_title(name)
        if not key:
            continue
        if any(key in item or item in key for item in configured):
            return True
    return False


def should_reject(verdict: dict, rule) -> tuple[bool, list[str]]:
    """AI 判定的「自动打回」策略：只打明确命中，不确定转人工。

    不再信任模型自报的 ``hard_rule_hit``：实测模型会把「语言命中」也写进
    这个字段，且没有置信度门槛；确定性名单已经在本地跑过一遍。
    """
    reasons = list(verdict.get("reasons") or [])
    confidence = float(verdict.get("confidence") or 0)
    if verdict.get("ip_blacklist_hit"):
        if confidence >= 0.8 or _ip_hit_verified(verdict, rule):
            return True, reasons or ["歌曲涉及禁用作品 / 名单"]
    language = str(verdict.get("language") or "").strip()
    if language_blocked(rule, language) and confidence >= 0.8:
        return True, reasons or [f"歌曲歌词语言（{language}）在禁用范围内"]
    if verdict.get("morality_risk") == "high" and confidence >= 0.6:
        return True, reasons or ["歌曲内容存在公序良俗风险"]
    if verdict.get("decision") == "reject" and confidence >= 0.8:
        return True, reasons or ["歌曲未通过 AI 初审"]
    return False, reasons


def _rule_for(submission) -> SongRule:
    rule = SongRule.objects.filter(season_id=submission.season_id).first()
    if rule is not None:
        return rule
    # 没有规则行时也要带默认黑名单，不能让硬规则静默失效。
    return SongRule(**default_rule_values())


def _settle(submission_id: int, status: str, *, verdict: dict, comment: str, confidence=None):
    """只在仍处于 ai_pending 时落状态（教师/学生可能已经动过）。"""
    with transaction.atomic():
        submission = (
            SongSubmission.objects.select_for_update()
            .select_related("student__user", "season")
            .get(pk=submission_id)
        )
        if submission.status != SongSubmission.STATUS_AI_PENDING:
            return None
        submission.status = status
        submission.ai_verdict = verdict
        submission.ai_comment = (comment or "")[:500]
        submission.ai_confidence = confidence
        submission.ai_checked_at = timezone.now()
        submission.save(update_fields=[
            "status", "ai_verdict", "ai_comment", "ai_confidence", "ai_checked_at", "updated_at",
        ])
        lifecycle.audit(
            submission.season, None, "ai_review",
            target_type="submission", target_id=submission.pk,
            detail={"status": status, "confidence": confidence, "reasons": verdict.get("reasons", [])[:3]},
        )
    if status == SongSubmission.STATUS_AI_REJECTED:
        lifecycle._notify(  # noqa: SLF001 —— 同模块内部通知助手
            submission.student.user, "ai_rejected", submission,
            {"note": submission.ai_comment},
        )
    else:
        lifecycle.notify_reviewers(submission)
    return submission


def _to_manual(submission_id: int, reason: str) -> None:
    with transaction.atomic():
        submission = (
            SongSubmission.objects.select_for_update()
            .select_related("student__user", "season")
            .get(pk=submission_id)
        )
        if submission.status != SongSubmission.STATUS_AI_PENDING:
            return
        submission.status = SongSubmission.STATUS_MANUAL_PENDING
        submission.ai_comment = reason[:500]
        submission.ai_checked_at = timezone.now()
        submission.save(update_fields=["status", "ai_comment", "ai_checked_at", "updated_at"])
        lifecycle.audit(
            submission.season, None, "ai_fallback",
            target_type="submission", target_id=submission.pk,
            detail={"reason": reason[:200]},
        )
    lifecycle.notify_reviewers(submission)


def review_submission(submission_id: int) -> dict:
    """同步跑一次 AI 初审（线程体 / 测试直接调用）。"""
    cfg = SongAIConfig.load()
    submission = (
        SongSubmission.objects.select_related("season", "student")
        .filter(pk=submission_id)
        .first()
    )
    if submission is None:
        return {"ok": False, "reason": "not_found"}
    if submission.status != SongSubmission.STATUS_AI_PENDING:
        return {"ok": False, "reason": "not_pending"}

    rule = _rule_for(submission)
    hit, reasons = hard_rule_hit(rule, title=submission.title, artist=submission.artist)
    if hit:
        _settle(
            submission.pk, SongSubmission.STATUS_AI_REJECTED,
            verdict={"decision": "reject", "hard_rule_hit": True, "reasons": reasons},
            comment="；".join(reasons)[:500], confidence=1.0,
        )
        return {"ok": True, "status": "ai_rejected", "source": "hard_rule"}

    if cfg is None or not cfg.ready:
        _to_manual(submission.pk, "AI 初审未启用，转人工审核")
        return {"ok": True, "status": "manual_pending", "source": "no_ai"}

    messages = build_messages(rule, submission)
    last_error = ""
    for attempt in range(RETRY_ATTEMPTS):
        if attempt:
            _sleep(RETRY_BACKOFF[min(attempt - 1, len(RETRY_BACKOFF) - 1)])
        try:
            verdict = parse_verdict(chat(cfg, messages))
        except AIClientError as exc:
            last_error = str(exc)
            if not getattr(exc, "retryable", True):
                break
            continue

        reject, ai_reasons = should_reject(verdict, rule)
        comment = "；".join(ai_reasons or verdict.get("reasons") or [])[:500]
        if reject:
            _settle(
                submission.pk, SongSubmission.STATUS_AI_REJECTED,
                verdict=verdict, comment=comment, confidence=verdict.get("confidence"),
            )
            return {"ok": True, "status": "ai_rejected", "source": "ai"}
        _settle(
            submission.pk, SongSubmission.STATUS_MANUAL_PENDING,
            verdict=verdict, comment=comment or "AI 初审通过，待教师复核",
            confidence=verdict.get("confidence"),
        )
        return {"ok": True, "status": "manual_pending", "source": "ai"}

    _to_manual(submission.pk, f"AI 初审暂不可用（{last_error[:80]}），已转人工审核")
    return {"ok": False, "status": "manual_pending", "source": "ai_error"}


def _worker(submission_id: int) -> None:
    with _slots:
        try:
            review_submission(submission_id)
        except Exception:  # noqa: BLE001 —— 线程内异常不外泄，兜底转人工
            try:
                _to_manual(submission_id, "AI 初审异常，已转人工审核")
            except Exception:  # noqa: BLE001
                pass
        finally:
            # 线程内用 ORM 会开独立连接；线程结束前显式还回连接池。
            try:
                connection.close()
            except Exception:  # noqa: BLE001
                pass


def queue_review(submission_id: int) -> str:
    """事务提交后调度：AI 未启用同步转人工；启用则后台线程。"""
    cfg = SongAIConfig.load()
    if cfg is None or not cfg.ready:
        _to_manual(submission_id, "AI 初审未启用，转人工审核")
        return SongSubmission.STATUS_MANUAL_PENDING
    thread = threading.Thread(
        target=_worker, args=(submission_id,), daemon=True,
        name=f"songrequest-ai-{submission_id}",
    )
    thread.start()
    return SongSubmission.STATUS_AI_PENDING


def sweep_stuck(season, *, minutes: int = 10, actor=None) -> list[int]:
    """把卡在 ai_pending 超过 ``minutes`` 的投稿转人工，并通知审核人。

    触发点：审核队列打开、学生首屏（缓存节流）、管理命令。
    """
    if season is None:
        return []
    cutoff = timezone.now() - timedelta(minutes=minutes)
    ids = list(
        SongSubmission.objects.filter(
            season=season,
            status=SongSubmission.STATUS_AI_PENDING,
            created_at__lt=cutoff,
        ).values_list("pk", flat=True)
    )
    moved: list[int] = []
    for pk in ids:
        with transaction.atomic():
            submission = (
                SongSubmission.objects.select_for_update()
                .select_related("student__user", "season")
                .filter(pk=pk, status=SongSubmission.STATUS_AI_PENDING)
                .first()
            )
            if submission is None:
                continue
            submission.status = SongSubmission.STATUS_MANUAL_PENDING
            submission.ai_comment = "AI 初审超时，已转人工审核"
            submission.ai_checked_at = timezone.now()
            submission.save(update_fields=["status", "ai_comment", "ai_checked_at", "updated_at"])
            lifecycle.audit(
                season, actor, "ai_fallback",
                target_type="submission", target_id=submission.pk,
                detail={"reason": "timeout", "minutes": minutes},
            )
            moved.append(submission.pk)
    for pk in moved:
        submission = (
            SongSubmission.objects.select_related("student__user", "season")
            .filter(pk=pk)
            .first()
        )
        if submission is not None:
            lifecycle.notify_reviewers(submission)
    return moved
