from django.apps import AppConfig


class RiskboardConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "riskboard"
    # 视觉主题 / 独立系统名：觉之瞳（古明地觉）。后台暂时仍叫「风控系统」，
    # 等风控系统真正独立部署后再统一切换显示名。
    verbose_name = "风控系统"
