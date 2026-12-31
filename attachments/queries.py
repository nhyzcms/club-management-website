"""附件的读查询。

## 为什么单独一个模块

B9 删掉 5 个旧父级外键后，``news.attachments`` / ``task.attachments`` 这些反向
访问器不存在了，调用方统一走 ``attachments_of(obj)``。

放在 ``create.py`` 里会成环：``validation.py`` 需要它，而 ``create.py`` 反过来
依赖 ``validation.py``。这里只依赖 ``models`` 和 ``common.targets``，没有下行依赖。
"""
from collections import defaultdict

from common.targets import target_of

from .models import Attachment


def attachments_of(obj):
    """某个内容对象挂的附件（旧 ``obj.attachments`` 反向访问器的替代）。"""
    return Attachment.objects.filter(target=target_of(obj))


def _files_by_target_kind(kind: str, objects) -> dict:
    ids = [item.pk for item in objects if getattr(item, "pk", None)]
    if not ids:
        return {}
    rows = Attachment.objects.filter(
        target__kind=kind, target__object_id__in=ids,
    ).select_related("target", "uploaded_by__profile", "uploaded_by__lifecycle")
    files = defaultdict(list)
    for row in rows:
        files[row.target.object_id].append(row)
    return files


def submission_files_by_id(submissions) -> dict:
    """按投稿分组，沿用附件默认排序；一次查询避免逐投稿 N+1。"""
    return _files_by_target_kind("submission", submissions)


def exhibit_files_by_id(exhibits) -> dict:
    """按展品分组，沿用附件默认排序。没有附件的展品无需创建 ContentTarget。"""
    return _files_by_target_kind("exhibit", exhibits)
