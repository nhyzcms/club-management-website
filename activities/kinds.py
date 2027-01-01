"""活动类型的多态行为：``ActivityKind`` 基类 + 各类型派生类。

原来 ``state.py`` / ``lifecycle.py`` / ``voting.py`` 里散落着大量
``if activity.type == "deliberation" ... elif ...`` 分支；每种类型的
状态计算、初始状态、投票/评分/投稿/归档守卫都不同。这里把「类型 → 行为」
收进继承体系：

- ``ActivityKind``：默认行为（未知类型按时间窗的保守回退）；
- ``TimedActivityKind``：时间窗驱动（众议/展示/调研共享调度与截止语义）；
- ``DeliberationKind`` / ``ExhibitionKind`` / ``SurveyKind``：各自特有守卫；
- ``CollectionKind``：工作流驱动（collecting → reviewing → archived）。

状态常量与绘制仍由 ``activities.state`` 对外再导出，历史导入点不变。
"""
from __future__ import annotations

from abc import ABC
from django.utils import timezone

# 状态常量（与 models.STATUS_CHOICES 逐字对齐）
SCHEDULED = "scheduled"    # 排期：start_at 之前，待开始
OPEN = "open"              # 众议 / 展示 / 调研：进行中
CLOSED = "closed"          # 众议 / 展示 / 调研：已截止或已手动终结
COLLECTING = "collecting"  # 征集：收件中
REVIEWING = "reviewing"    # 征集：复审中
ARCHIVED = "archived"      # 征集：已归档

# 时间窗驱动的类型：状态完全由 start_at / end_at 决定。
TIMED_TYPE_CHOICES = ("deliberation", "exhibition", "survey")
TIMED_TYPES = frozenset(TIMED_TYPE_CHOICES)
# 工作流驱动的类型：状态由人工 / 满额推进，时钟只决定「还要不要收件」。
WORKFLOW_TYPES = frozenset({"collection"})

# 征集的工作流档位（只有这三个对 collection 有意义）
COLLECTION_STATES = frozenset({COLLECTING, REVIEWING, ARCHIVED})
# 已结束的档位：closed（时间窗类截止 / 手动终结）与 archived（征集归档）。
ENDED_STATES = frozenset({CLOSED, ARCHIVED})


class ActivityKind(ABC):
    """活动类型的行为基类（默认实现对未知类型保守回退）。"""

    key: str = ""
    timed: bool = False
    open_status: str = OPEN
    is_collection: bool = False
    is_deliberation: bool = False
    is_exhibition: bool = False
    is_survey: bool = False
    supports_voting: bool = False

    def initial_status(self, start_at=None, *, now=None) -> str:
        now = now or timezone.now()
        if start_at is not None and start_at > now:
            return SCHEDULED
        return self.open_status

    def calc_state(self, activity, now=None) -> str:
        now = now or timezone.now()
        if activity.status == CLOSED:
            return CLOSED
        if activity.start_at is not None and activity.start_at > now:
            return SCHEDULED
        if activity.status == SCHEDULED and activity.start_at is None:
            return SCHEDULED
        if activity.end_at is not None and activity.end_at <= now:
            return CLOSED
        return OPEN

    def accepting_submissions(self, activity, now=None) -> bool:
        return False

    def voting_active(self, activity) -> bool:
        return False

    def options_locked(self, activity, started: bool) -> bool:
        return False

    def vote_allowed(self, activity, state: str) -> bool:
        return False

    def respond_allowed(self, activity, state: str) -> bool:
        return False

    def rate_allowed(self, activity, state: str) -> bool:
        return False

    def curate_allowed(self, activity, state: str) -> bool:
        return False

    def edit_exhibit_allowed(self, activity, state: str) -> bool:
        return False

    def close_allowed(self, activity, state: str) -> bool:
        return False

    def archive_allowed(self, activity, state: str) -> bool:
        return False

    def schema_editable(self, activity, state: str) -> bool:
        return False

    def close_target(self, activity) -> str:
        return REVIEWING if activity.review_enabled else ARCHIVED


class TimedActivityKind(ActivityKind):
    """时间窗驱动类型：open / scheduled / closed 由时钟与快照共同决定。"""

    timed = True

    def calc_state(self, activity, now=None) -> str:
        now = now or timezone.now()
        if activity.status == CLOSED:
            return CLOSED
        if activity.start_at is not None and activity.start_at > now:
            return SCHEDULED
        if activity.status == SCHEDULED and activity.start_at is None:
            return SCHEDULED
        # 脏数据防御：时间窗类不会进入征集档位。库里若真有这种行
        # （历史脚本 / 手工改库），一律按「已结束」处理——唯一安全方向。
        if activity.status in COLLECTION_STATES:
            return CLOSED
        if activity.end_at is not None and activity.end_at <= now:
            return CLOSED
        return OPEN

    def close_allowed(self, activity, state: str) -> bool:
        return state == OPEN


class DeliberationKind(TimedActivityKind):
    key = "deliberation"
    is_deliberation = True
    supports_voting = True

    def voting_active(self, activity) -> bool:
        return True

    def options_locked(self, activity, started: bool) -> bool:
        # 众议选项在投票开放后锁定；待开始期间可改。
        return started

    def vote_allowed(self, activity, state: str) -> bool:
        return state == OPEN


class ExhibitionKind(TimedActivityKind):
    key = "exhibition"
    is_exhibition = True
    supports_voting = True

    def voting_active(self, activity) -> bool:
        return bool(activity.voting_enabled)

    def vote_allowed(self, activity, state: str) -> bool:
        return bool(activity.voting_enabled) and state == OPEN

    def rate_allowed(self, activity, state: str) -> bool:
        return state == OPEN

    def curate_allowed(self, activity, state: str) -> bool:
        return state in (SCHEDULED, OPEN)

    def edit_exhibit_allowed(self, activity, state: str) -> bool:
        return state == SCHEDULED


class SurveyKind(TimedActivityKind):
    key = "survey"
    is_survey = True

    def respond_allowed(self, activity, state: str) -> bool:
        return state == OPEN

    def schema_editable(self, activity, state: str) -> bool:
        if state == SCHEDULED:
            return True
        if state == OPEN:
            qid = activity.questionnaire_id
            if not qid:
                return True
            from .models import QuestionnaireResponse

            return not QuestionnaireResponse.objects.filter(questionnaire_id=qid).exists()
        return False


class CollectionKind(ActivityKind):
    key = "collection"
    open_status = COLLECTING
    is_collection = True

    def calc_state(self, activity, now=None) -> str:
        now = now or timezone.now()
        if activity.status == CLOSED:
            return CLOSED
        if activity.start_at is not None and activity.start_at > now:
            return SCHEDULED
        if activity.status == SCHEDULED and activity.start_at is None:
            return SCHEDULED
        if activity.status in COLLECTION_STATES:
            return activity.status
        return COLLECTING

    def accepting_submissions(self, activity, now=None) -> bool:
        now = now or timezone.now()
        if self.calc_state(activity, now) != COLLECTING:
            return False
        return activity.end_at is None or activity.end_at > now

    def close_allowed(self, activity, state: str) -> bool:
        return state == COLLECTING

    def archive_allowed(self, activity, state: str) -> bool:
        return state in (COLLECTING, REVIEWING)


class _UnknownKind(ActivityKind):
    """未知类型的保守回退：只保留时间窗判断，不开放任何写操作。"""


ACTIVITY_KINDS: dict[str, ActivityKind] = {
    kind.key: kind
    for kind in (
        DeliberationKind(), ExhibitionKind(), SurveyKind(), CollectionKind(),
    )
}
_UNKNOWN_KIND = _UnknownKind()


def kind_of(activity_type: str) -> ActivityKind:
    return ACTIVITY_KINDS.get(activity_type or "", _UNKNOWN_KIND)


def kind_for(activity) -> ActivityKind:
    return kind_of(getattr(activity, "type", ""))


def initial_status(activity_type: str, start_at=None, *, now=None) -> str:
    kind = ACTIVITY_KINDS.get(activity_type or "")
    if kind is None:
        raise ValueError(f"未知活动类型: {activity_type!r}")
    return kind.initial_status(start_at, now=now)
