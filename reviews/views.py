from django.db.models import Case, CharField, Count, IntegerField, OuterRef, Subquery, Value, When
from django.db.models.functions import Coalesce
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from accounts.turnstile import passes_turnstile, turnstile_error_response
from attachments.models import Attachment
from common.targets import model_for

from common.api_errors import PublicValueError

from .feedback_lifecycle import FeedbackDenied, close as close_feedback, submit as submit_feedback
from .lifecycle import APPROVE, REJECT, REMOVE, TransitionDenied, apply
from .models import Feedback, Review
from .permissions import CanAccessFeedback, CanModerateReview, CanViewFeedback
from .serializers import (
    FeedbackDetailSerializer,
    FeedbackListSerializer,
    ReviewSerializer,
)
from .throttles import FeedbackAnonThrottle, FeedbackUserThrottle


_TRUE_STRINGS = frozenset({"1", "true", "yes", "on"})
_FALSE_STRINGS = frozenset({"", "0", "false", "no", "off"})


def _parse_bool(raw, *, field="disclose_identity"):
    """multipart / urlencoded 的布尔值：``"false"`` 不能被 ``bool()`` 当成 True（M-9）。"""
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return False
    if isinstance(raw, (int, float)):
        return bool(raw)
    if isinstance(raw, str):
        value = raw.strip().lower()
        if value in _TRUE_STRINGS:
            return True
        if value in _FALSE_STRINGS:
            return False
    raise PublicValueError(f"{field} 须为布尔值")


class ReviewViewSet(viewsets.ReadOnlyModelViewSet):
    """统一审核队列：列出待审项，对新闻/活动执行通过、驳回、下架。"""

    serializer_class = ReviewSerializer
    filterset_fields = ["status"]
    ordering_fields = ["created_at", "moderated_at"]
    ordering = ["-created_at"]

    def get_queryset(self):
        queryset = Review.objects.select_related("target", "moderated_by__profile")
        if self.action != "list":
            return queryset
        return queryset.annotate(host_title=Case(*[
            When(target__kind=kind, then=Subquery(
                model_for(kind).objects.filter(pk=OuterRef("target__object_id")).values("title")[:1],
            )) for kind in ("news", "activity", "tutorial")
        ], output_field=CharField()))

    def get_permissions(self):
        return [IsAuthenticated(), CanModerateReview()]

    def _transition(self, request, action, *, comment=""):
        review = self.get_object()
        try:
            apply(action, review, request.user, comment=comment)
        except TransitionDenied as exc:
            return Response(exc.payload(), status=status.HTTP_400_BAD_REQUEST)
        return Response(ReviewSerializer(review, context={"request": request}).data)

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        return self._transition(request, APPROVE, comment=request.data.get("comment", ""))

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        return self._transition(request, REJECT, comment=request.data.get("comment", ""))

    @action(detail=True, methods=["post"])
    def remove(self, request, pk=None):
        return self._transition(request, REMOVE, comment=request.data.get("comment", ""))


class FeedbackViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    """意见反馈：公开提交；列表/了结需 read_feedback；详情允许署名创建人。"""

    filterset_fields = ["status", "category"]
    search_fields = ["title", "description"]
    ordering_fields = ["created_at", "updated_at"]
    ordering = ["-created_at"]

    def get_queryset(self):
        qs = Feedback.objects.select_related(
            "creator", "creator__profile",
            "moderated_by__profile",
        )
        if self.action == "list":
            counts = Attachment.objects.filter(
                target__kind="feedback", target__object_id=OuterRef("pk"),
            ).order_by().values("target_id").annotate(total=Count("pk")).values("total")
            qs = qs.annotate(file_count=Coalesce(Subquery(counts, output_field=IntegerField()), Value(0)))
        user = self.request.user
        if not user.is_authenticated:
            return qs.none()
        if user.has_perm("reviews.read_feedback"):
            return qs
        return qs.filter(creator=user)

    def get_serializer_class(self):
        if self.action == "list":
            return FeedbackListSerializer
        return FeedbackDetailSerializer

    def get_permissions(self):
        if self.action == "submit":
            return [AllowAny()]
        if self.action == "retrieve":
            return [IsAuthenticated(), CanAccessFeedback()]
        return [IsAuthenticated(), CanViewFeedback()]

    @action(detail=False, methods=["post"], url_path="submit",
            throttle_classes=[FeedbackAnonThrottle, FeedbackUserThrottle])
    def submit(self, request):
        """意见反馈：可匿名（默认）或署名（登录后显式选择）提交。"""
        data = request.data.copy() if hasattr(request.data, "copy") else dict(request.data)
        try:
            raw_disclose = data.pop("disclose_identity", False)
            if isinstance(raw_disclose, (list, tuple)):  # QueryDict.pop 返回列表
                raw_disclose = raw_disclose[-1] if raw_disclose else False
            disclose_identity = _parse_bool(raw_disclose)
        except PublicValueError as exc:
            return Response(exc.payload(), status=status.HTTP_400_BAD_REQUEST)
        token = data.pop("turnstile_token", "") or ""
        if not request.user.is_authenticated and not passes_turnstile(request, token):
            return turnstile_error_response(drf=True)
        if disclose_identity and not request.user.is_authenticated:
            return Response(
                {"detail": "署名提交需要登录"}, status=status.HTTP_400_BAD_REQUEST,
            )
        serializer = FeedbackDetailSerializer(data=data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        creator = request.user if (disclose_identity and request.user.is_authenticated) else None
        feedback = submit_feedback(
            title=serializer.validated_data["title"],
            description=serializer.validated_data.get("description", ""),
            category=serializer.validated_data["category"],
            contact=serializer.validated_data.get("contact", ""),
            creator=creator,
        )
        feedback = Feedback.objects.select_related(
            "creator", "creator__profile", "moderated_by", "moderated_by__profile",
        ).get(pk=feedback.pk)
        return Response(
            FeedbackDetailSerializer(feedback, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )

    @action(detail=True, methods=["post"])
    def close(self, request, pk=None):
        feedback = self.get_object()
        try:
            close_feedback(feedback, request.user, note=request.data.get("note", ""))
        except FeedbackDenied as exc:
            return Response(exc.payload(), status=status.HTTP_400_BAD_REQUEST)
        return Response(FeedbackDetailSerializer(feedback, context={"request": request}).data)
