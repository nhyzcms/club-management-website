"""跑操点歌 · 输入校验（所有学生 / 教师输入在这里收口）。"""
from __future__ import annotations

from rest_framework import serializers

from common import ai_openai
from common.ai_search import MAX_RESULTS_CAP as SEARCH_MAX_RESULTS_CAP
from common.ai_search import SEARCH_PROVIDER_CHOICES

from .models import SongSeason


class ProfileInput(serializers.Serializer):
    """首次登记年级 / 班级；姓名不在输入里（锁定账户实名）。"""

    grade_key = serializers.SlugField(max_length=24)
    class_name = serializers.CharField(max_length=32, trim_whitespace=True)


class StudentProfileInput(serializers.Serializer):
    """管理端更正学生点歌资料；年级 / 班级必须一起提交。"""

    real_name = serializers.CharField(max_length=64, required=False, allow_blank=True, trim_whitespace=True)
    grade_key = serializers.SlugField(max_length=24, required=False, allow_blank=True)
    class_name = serializers.CharField(max_length=32, required=False, allow_blank=True, trim_whitespace=True)
    unlock = serializers.BooleanField(required=False, default=False)

    def validate(self, attrs):
        has_grade = bool(attrs.get("grade_key"))
        has_class = bool(attrs.get("class_name"))
        if has_grade != has_class:
            raise serializers.ValidationError({"class_name": "年级和班级需要一起提交"})
        return attrs


class SubmissionInput(serializers.Serializer):
    title = serializers.CharField(max_length=120, trim_whitespace=True)
    artist = serializers.CharField(max_length=120, trim_whitespace=True)
    #: 兼容旧客户端保留；平台一律从链接识别（学生不再手选平台）。
    platform = serializers.CharField(
        max_length=12, required=False, allow_blank=True, default="",
    )
    url = serializers.CharField(max_length=500, trim_whitespace=True)


class AnnouncementUploadInput(serializers.Serializer):
    season = serializers.IntegerField(min_value=1)
    file = serializers.FileField()


class MetadataPreviewInput(serializers.Serializer):
    url = serializers.CharField(max_length=500, trim_whitespace=True)


class ReviewInput(serializers.Serializer):
    action = serializers.ChoiceField(choices=[("approve", "通过"), ("reject", "不通过")])
    note = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")


class ReviewChangeInput(ReviewInput):
    version = serializers.DateTimeField()


class RejectNoteInput(serializers.Serializer):
    """待播池 / 队列里的兜底驳回，必须填写原因。"""

    note = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")


class SeasonActionInput(serializers.Serializer):
    action = serializers.ChoiceField(choices=[
        ("activate", "激活"), ("archive", "归档"), ("unarchive", "取消归档"),
        ("suspend", "中止服务"), ("resume", "恢复服务"),
    ])
    #: 管理端可切换历史学期；缺省 = 当前进行中 / 最近一个学期。
    season_id = serializers.IntegerField(required=False, min_value=1)
    #: 中止原因必填（视图校验）；恢复服务忽略该项。
    reason = serializers.CharField(
        max_length=200, required=False, allow_blank=True, default="", trim_whitespace=True,
    )
    #: 启用新学期时是否继承上学期已通过但未播放的歌曲（默认不继承）。
    inherit_unplayed = serializers.BooleanField(required=False, default=False)
    #: 继承时是否沿用上学期年级 / 班级创建新学期学生档案（默认沿用）。
    use_previous_grade_class = serializers.BooleanField(required=False, default=True)


class AIConfigInput(serializers.Serializer):
    """点歌 AI 配置（全局单例）。

    ``api_key`` 只写不读：管理端 GET 永远只回 ``api_key_set``；PUT 留空表示
    保持原值（令牌轮换时才会带上新值）。
    """

    enabled = serializers.BooleanField(required=False)
    base_url = serializers.CharField(max_length=256, required=False, allow_blank=True)
    api_key = serializers.CharField(
        max_length=512, required=False, allow_blank=True, write_only=True,
    )
    model = serializers.CharField(max_length=128, required=False, allow_blank=True)
    extra_headers = serializers.DictField(
        child=serializers.CharField(max_length=256, allow_blank=True),
        required=False,
    )
    timeout_seconds = serializers.IntegerField(min_value=5, max_value=120, required=False)
    temperature = serializers.DecimalField(
        max_digits=3, decimal_places=1, min_value=0, max_value=2, required=False,
    )
    prompt_prefix = serializers.CharField(
        max_length=4000, required=False, allow_blank=True,
    )
    # ── 联网搜索（agent 工具）────────────────────────────────────────
    search_provider = serializers.ChoiceField(
        choices=SEARCH_PROVIDER_CHOICES, required=False, allow_blank=True,
    )
    search_api_key = serializers.CharField(
        max_length=256, required=False, allow_blank=True, write_only=True,
    )
    search_base_url = serializers.CharField(
        max_length=255, required=False, allow_blank=True,
    )
    search_max_results = serializers.IntegerField(
        min_value=1, max_value=SEARCH_MAX_RESULTS_CAP, required=False,
    )
    agent_max_steps = serializers.IntegerField(min_value=2, max_value=12, required=False)

    def validate_extra_headers(self, value):
        cleaned = {}
        for key, item in (value or {}).items():
            key = str(key or "").strip()
            if not key:
                continue
            cleaned[key] = str(item or "")
        return cleaned

    def validate_base_url(self, value):
        try:
            return ai_openai.validate_base_url(value or "")
        except ai_openai.InvalidProviderURL as exc:
            raise serializers.ValidationError(exc.public_message, code=exc.code) from exc

    def validate_model(self, value):
        return (value or "").strip()

    def validate_search_provider(self, value):
        return str(value or "").strip().lower()

    def validate_search_base_url(self, value):
        try:
            return ai_openai.validate_base_url(value or "")
        except ai_openai.InvalidProviderURL as exc:
            raise serializers.ValidationError(exc.public_message, code=exc.code) from exc


class AIConfigProbeInput(AIConfigInput):
    """测试连接 / 拉模型列表：允许带一份未保存的草稿参数。"""

    dry_run = serializers.BooleanField(required=False, default=False)


class DrawActionInput(serializers.Serializer):
    action = serializers.ChoiceField(choices=[("played", "已播放"), ("invalid", "链接失效")])
    note = serializers.CharField(max_length=300, required=False, allow_blank=True, default="")


class SeasonInput(serializers.Serializer):
    id = serializers.IntegerField(required=False)
    name = serializers.CharField(max_length=80, trim_whitespace=True)
    start_date = serializers.DateField()
    end_date = serializers.DateField()
    run_weekdays = serializers.ListField(
        child=serializers.IntegerField(min_value=1, max_value=7),
        allow_empty=False,
    )
    #: 更新已有学期时缺省 = 保持原状态；新建时才回落到 draft。
    status = serializers.ChoiceField(
        choices=[choice[0] for choice in SongSeason.STATUS_CHOICES],
        required=False,
    )
    #: 待播队列水位 K（默认 8）；不传则保持原值 / 默认值。
    queue_target_size = serializers.IntegerField(min_value=1, max_value=30, required=False)

    def validate(self, attrs):
        if attrs["end_date"] < attrs["start_date"]:
            raise serializers.ValidationError({"end_date": "结束日期不能早于开始日期"})
        weekdays = list(dict.fromkeys(attrs["run_weekdays"]))
        if len(weekdays) != len(attrs["run_weekdays"]):
            raise serializers.ValidationError({"run_weekdays": "跑操日不能重复"})
        attrs["run_weekdays"] = sorted(weekdays)
        return attrs


class ClassInput(serializers.Field):
    """班级输入：兼容旧客户端的字符串，也接受 ``{id, name}``。

    ``id`` 是重命名时保住 ``SongStudent.klass`` / ``SongDraw.klass`` 外键的关键；
    旧客户端只传名称时仍按名称匹配。
    """

    default_error_messages = {"invalid": "班级格式不正确"}

    def to_internal_value(self, data):
        if isinstance(data, str):
            data = {"name": data}
        if not isinstance(data, dict):
            self.fail("invalid")
        name = str(data.get("name") or "").strip()
        if not name:
            raise serializers.ValidationError("班级名称不能为空")
        if len(name) > 32:
            raise serializers.ValidationError("班级名称不能超过 32 个字符")
        raw_id = data.get("id")
        class_id = None
        if raw_id not in (None, ""):
            try:
                class_id = int(raw_id)
            except (TypeError, ValueError) as exc:
                raise serializers.ValidationError("班级 id 不正确") from exc
            if class_id <= 0:
                raise serializers.ValidationError("班级 id 不正确")
        return {"id": class_id, "name": name}

    def to_representation(self, value):
        return value


class GradeInput(serializers.Serializer):
    id = serializers.IntegerField(required=False, min_value=1)
    key = serializers.SlugField(max_length=24)
    label = serializers.CharField(max_length=24, trim_whitespace=True)
    sort = serializers.IntegerField(required=False, default=0, min_value=0, max_value=999)
    classes = serializers.ListField(child=ClassInput(), allow_empty=True)


class RuleInput(serializers.Serializer):
    banned_ip_keywords = serializers.ListField(child=serializers.CharField(max_length=120), required=False)
    banned_song_keys = serializers.ListField(child=serializers.CharField(max_length=160), required=False)
    banned_artists = serializers.ListField(child=serializers.CharField(max_length=120), required=False)
    banned_title_keywords = serializers.ListField(child=serializers.CharField(max_length=120), required=False)
    blocked_languages = serializers.ListField(
        child=serializers.ChoiceField(choices=["ja", "ko", "en", "other"]),
        required=False,
    )
    blocked_language_other = serializers.CharField(
        max_length=200, required=False, allow_blank=True, default="", trim_whitespace=True,
    )
    allow_instrumental = serializers.BooleanField(required=False, default=True)
    custom_prompt = serializers.CharField(max_length=4000, required=False, allow_blank=True, default="")

    def validate_blocked_languages(self, value):
        return list(dict.fromkeys(value or []))

    def validate_blocked_language_other(self, value):
        return " ".join(str(value or "").split())


class ConfigInput(serializers.Serializer):
    season = SeasonInput()
    grades = GradeInput(many=True)
    rule = RuleInput(required=False)

    def validate(self, attrs):
        grades = attrs.get("grades") or []
        if not grades:
            raise serializers.ValidationError({"grades": "至少配置一个年级"})
        keys = [grade["key"] for grade in grades]
        if len(keys) != len(set(keys)):
            raise serializers.ValidationError({"grades": "年级键不能重复"})
        for grade in grades:
            names = [item["name"] for item in grade.get("classes", [])]
            if len(names) != len(set(names)):
                raise serializers.ValidationError(
                    {"grades": f"{grade['label']} 的班级名称不能重复"}
                )
            grade["classes"] = [item for item in grade.get("classes", []) if item["name"]]
        return attrs
