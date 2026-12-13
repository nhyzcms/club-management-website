"""跑操点歌公告文件清理。

文件删除放到事务提交后：替换公告时如果事务回滚，旧行仍在，不能先删文件。
"""
from __future__ import annotations

from django.db import transaction
from django.db.models.signals import post_delete
from django.dispatch import receiver

from .models import SongAnnouncement


@receiver(post_delete, sender=SongAnnouncement)
def delete_announcement_file(sender, instance: SongAnnouncement, **kwargs):
    file_field = instance.file
    if not file_field:
        return
    transaction.on_commit(lambda: file_field.delete(save=False))
