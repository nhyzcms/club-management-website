"""跑操点歌 · 输入校验（所有学生 / 教师输入在这里收口）。"""
from __future__ import annotations

from rest_framework import serializers

from .models import SongSeason


class ProfileInput(serializers.Serializer):
    real_name = serializers.CharField(max_length=64, trim_whitespace=True)
    grade_key = serializers.SlugField(max_length=24)
    class_name = serializers.CharField(max_length=32, trim_whitespace=True)


class SubmissionInput(serializers.Serializer):
    title = serializers.CharField(max_length=120, trim_whitespace=True)
    artist = serializers.CharField(max_length=120, trim_whitespace=True)
    #: 兼容旧客户端保留；平台一律从链接识别（学生不再手选平台）。
    platform = serializers.CharField(
        max_length=12, required=False, allow_blank=True, default="",
    )
    url = serializers.CharField(max_length=500, trim_whitespace=True)


class MetadataPreviewInput(serializers.Serializer):
    url = serializers.CharField(max_length=500, trim_whitespace=True)


class ReviewInput(serializers.Serializer):
    action = serializers.ChoiceField(choices=[("approve", "通过"), ("reject", "不通过")])
    note = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")


class SeasonActionInput(serializers.Serializer):
    action = serializers.ChoiceField(choices=[("activate", "激活"), ("archive", "归档")])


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
    status = serializers.ChoiceField(
        choices=[choice[0] for choice in SongSeason.STATUS_CHOICES],
        required=False,
        default=SongSeason.STATUS_DRAFT,
    )

    def validate(self, attrs):
        if attrs["end_date"] < attrs["start_date"]:
            raise serializers.ValidationError({"end_date": "结束日期不能早于开始日期"})
        weekdays = list(dict.fromkeys(attrs["run_weekdays"]))
        if len(weekdays) != len(attrs["run_weekdays"]):
            raise serializers.ValidationError({"run_weekdays": "跑操日不能重复"})
        attrs["run_weekdays"] = sorted(weekdays)
        return attrs


class GradeInput(serializers.Serializer):
    key = serializers.SlugField(max_length=24)
    label = serializers.CharField(max_length=24, trim_whitespace=True)
    sort = serializers.IntegerField(required=False, default=0, min_value=0, max_value=999)
    classes = serializers.ListField(
        child=serializers.CharField(max_length=32, trim_whitespace=True),
        allow_empty=True,
    )


class RuleInput(serializers.Serializer):
    banned_ip_keywords = serializers.ListField(child=serializers.CharField(max_length=120), required=False)
    banned_song_keys = serializers.ListField(child=serializers.CharField(max_length=160), required=False)
    banned_artists = serializers.ListField(child=serializers.CharField(max_length=120), required=False)
    banned_title_keywords = serializers.ListField(child=serializers.CharField(max_length=120), required=False)
    blocked_regions = serializers.ListField(child=serializers.CharField(max_length=16), required=False)
    allow_instrumental = serializers.BooleanField(required=False, default=True)
    custom_prompt = serializers.CharField(max_length=4000, required=False, allow_blank=True, default="")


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
            names = [name for name in grade.get("classes", []) if name]
            if len(names) != len(set(names)):
                raise serializers.ValidationError(
                    {"grades": f"{grade['label']} 的班级名称不能重复"}
                )
            grade["classes"] = names
        return attrs
