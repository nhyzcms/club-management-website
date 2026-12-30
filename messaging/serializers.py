from rest_framework import serializers

from reviews.models import UserMute
from tasks.serializers import SimpleUserSerializer

from .models import (
    Banner,
    Comment,
    CommentThread,
    Conversation,
    Message,
    Notification,
    unread_message_count,
)
from .services import can_manage_thread


class MessageSerializer(serializers.ModelSerializer):
    sender = SimpleUserSerializer(read_only=True)
    mentions = SimpleUserSerializer(many=True, read_only=True)
    is_read = serializers.SerializerMethodField()

    class Meta:
        model = Message
        fields = [
            "id", "conversation", "sender", "content",
            "mentions", "is_read", "retracted_at", "created_at", "updated_at",
        ]
        read_only_fields = ["sender", "mentions", "retracted_at", "created_at", "updated_at"]

    def get_is_read(self, obj):
        if hasattr(obj, "viewer_has_read"):
            return obj.viewer_has_read
        request = self.context.get("request")
        if request is None or not request.user.is_authenticated:
            return False
        return obj.read_statuses.filter(user=request.user).exists()


class ConversationSerializer(serializers.ModelSerializer):
    participants = SimpleUserSerializer(many=True, read_only=True)
    last_message = serializers.SerializerMethodField()
    unread_count = serializers.SerializerMethodField()

    class Meta:
        model = Conversation
        fields = [
            "id", "title",
            "participants", "last_message", "unread_count",
            "created_at", "updated_at",
        ]
        read_only_fields = ["created_at", "updated_at"]

    def get_last_message(self, obj):
        """列表批量加载每个会话的一条消息；独立调用回退到带 LIMIT 的查询。"""
        if hasattr(obj, "latest_for_list"):
            msg = next(iter(obj.latest_for_list), None)
        else:
            msg = obj.messages.order_by("-created_at", "-pk").first()
        if msg is None:
            return None
        return MessageSerializer(msg, context=self.context).data

    def get_unread_count(self, obj):
        if hasattr(obj, "viewer_unread_count"):
            return obj.viewer_unread_count
        request = self.context.get("request")
        if request is None or not request.user.is_authenticated:
            return 0
        return unread_message_count(request.user, obj)


class CommentThreadSerializer(serializers.ModelSerializer):
    """评论区。

    ## B9 之后为什么还有 news / activity / task

    `CommentThread` 上的这三个外键删了，评论行只通过 `target` 锚定宿主。但
    **前端的 `CommentThread` 类型仍然读这三个字段**（`frontend/src/types/messaging.ts`），
    所以这里用方法字段从 target 推导出同名的三个 key——API 契约零变化。

    三个字段恒有两个是 null（一条评论区只属于一个宿主）。
    """

    can_manage = serializers.SerializerMethodField()
    news = serializers.SerializerMethodField()
    activity = serializers.SerializerMethodField()
    task = serializers.SerializerMethodField()

    class Meta:
        model = CommentThread
        fields = ["id", "status", "news", "activity", "task", "can_manage"]
        read_only_fields = ["news", "activity", "task"]

    def _host_id(self, obj, kind):
        """该评论区属于 ``kind`` 时返回宿主 pk，否则 None。"""
        if obj.target_id is None or obj.target.kind != kind:
            return None
        return obj.target.object_id

    def get_news(self, obj):
        return self._host_id(obj, "news")

    def get_activity(self, obj):
        return self._host_id(obj, "activity")

    def get_task(self, obj):
        return self._host_id(obj, "task")

    def get_can_manage(self, obj):
        request = self.context.get("request")
        if request is None:
            return False
        return can_manage_thread(request.user, obj)


class CommentSerializer(serializers.ModelSerializer):
    author = SimpleUserSerializer(read_only=True)
    replies = serializers.SerializerMethodField()

    class Meta:
        model = Comment
        fields = [
            "id", "thread", "author", "parent", "content",
            "retracted_at", "deleted_at", "created_at", "updated_at", "replies",
        ]
        read_only_fields = [
            "author", "retracted_at", "deleted_at", "created_at", "updated_at",
        ]

    def get_replies(self, obj):
        # children_map 由视图一次查全（无子评论逐条查询），见 CommentViewSet.list。
        children_map = self.context.get("children_map")
        if children_map is None:
            return []
        children = children_map.get(obj.pk, [])
        return CommentSerializer(children, many=True, context=self.context).data

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if instance.deleted_at:
            data["content"] = "该评论已删除"
        return data


class NotificationSerializer(serializers.ModelSerializer):
    class Meta:
        model = Notification
        fields = ["id", "category", "event", "payload", "read_at", "created_at"]
        read_only_fields = fields


class BannerSerializer(serializers.ModelSerializer):
    class Meta:
        model = Banner
        fields = ["id", "body", "link", "starts_at", "ends_at", "priority"]
        read_only_fields = fields


class UserMuteSerializer(serializers.ModelSerializer):
    class Meta:
        model = UserMute
        fields = ["id", "user", "muted_by", "reason", "starts_at", "ends_at", "lifted_at"]
        read_only_fields = fields
