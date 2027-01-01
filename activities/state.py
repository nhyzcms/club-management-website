"""活动状态的唯一真源（B3，ADR 0007 / 0011 的状态语义收口）。

## 为什么要这个模块

``Activity.status`` 是**最近一次结算的快照**——它只在写路径上被推进
（``transition_due_starts`` / ``transition_overdue`` / ``close`` / ``archive`` /
``maybe_close_collection_on_cap``）。任何时刻它都可能滞后：

* 排期已到点，但还没人读过列表 → 库里仍是 ``scheduled``；
* 已过截止，但结算没跑 → 库里仍是 ``open``。

以前所有守卫（``can_vote`` / ``can_submit`` / ``can_edit`` …）都直接读
``activity.status``，等于**把陈旧快照当真相**，只靠「所有入口都记得先调
transition」这条纪律兜着。漏一个入口，判定就错。

本模块把「此刻真实状态」变成一次纯计算：读 ``type`` / ``status`` /
``start_at`` / ``end_at``，不写库、不发通知、不碰缓存。**所有判断走这里；
落库的 ``status`` 只用于展示、筛选、排序。** 具体按活动类型的差异行为在
:mod:`activities.kinds` 的 ``ActivityKind`` 派生类里。

## 两种状态维度

* **时间窗驱动**（众议 / 展示 / 调研）：``start_at`` 与 ``end_at`` 决定一切。
  落库 status 只是它的一次快照。
* **工作流驱动**（征集）：``collecting → reviewing → archived`` 由人工或满额推进，
  时钟不改变阶段。但 :func:`accepting_submissions` 会额外判截止——
  征集过了 ``end_at`` 就不再收件，哪怕阶段仍是 ``collecting``。
"""

from django.utils import timezone

from .kinds import (  # noqa: F401  （常量与类型集合在此再导出，历史导入点仍有效）
    ARCHIVED,
    CLOSED,
    COLLECTION_STATES,
    COLLECTING,
    ENDED_STATES,
    OPEN,
    REVIEWING,
    SCHEDULED,
    TIMED_TYPES,
    WORKFLOW_TYPES,
    kind_for,
)


def calc_state(activity, now=None) -> str:
    """此刻的真实状态。纯函数，不写库。

    按活动类型委托给 ``ActivityKind.calc_state``：

    1. 落库 ``status == closed`` → 终态，不回退（手动 close / 提前结算的意图优先）；
    2. ``start_at`` 在未来 → ``scheduled``（时钟说还没开始，无论落库状态）；
    3. 落库 ``status == scheduled`` 且没有 ``start_at`` → ``scheduled``
       （无排期时间却标记待开始：库里的历史/夹具数据形态，保持旧行为）；
    4. 征集 → 落库工作流态（``collecting`` / ``reviewing`` / ``archived``）；
    5. ``end_at`` 已过 → ``closed``（``end_at`` 为空 = 长期活动，永不到期）；
    6. 否则 ``open``。
    """
    return kind_for(activity).calc_state(activity, now)


def has_started(activity, now=None) -> bool:
    """是否已开始（已过排期或被手动终结）。

    众议选项锁定、编辑锁定都用它——比 ``status != scheduled`` 可靠：
    后者在排期到点但未翻转时会误判「已开始」。
    """
    return calc_state(activity, now) != SCHEDULED


def past_end(activity, now=None) -> bool:
    """是否已过截止时间。只看 ``end_at``，不看落库 status。

    ``end_at`` 为空（长期活动）恒为 False。
    """
    now = now or timezone.now()
    return activity.end_at is not None and activity.end_at <= now


def is_ended(activity, now=None) -> bool:
    """是否已进入结束档位（closed / archived）——列表沉底与 feed 过滤共用。"""
    return calc_state(activity, now) in ENDED_STATES


def accepting_submissions(activity, now=None) -> bool:
    """征集此刻是否收件：阶段 = ``collecting`` **且** 未过截止。

    具体规则在 ``CollectionKind.accepting_submissions``；其他类型恒为 False。
    """
    return kind_for(activity).accepting_submissions(activity, now)


def can_respond_now(activity, now=None) -> bool:
    """时间窗层面是否可以作答/投票（不含受众与权限判定）。"""
    return calc_state(activity, now) == OPEN
