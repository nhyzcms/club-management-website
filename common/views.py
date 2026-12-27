"""公开的站点策略快照（审计 #274）。

原先这里直接 ``asdict(get_policy())`` —— 把 36 个字段全量倒给匿名访问者，
包括自动更新窗口、`tus` 上限、各条 per-IP 限流阈值、Turnstile 开关。
单看每个字段都不敏感，合起来是一张侦察地图；而 `asdict` 是「全量导出」，
以后 `SitePolicy` 再加任何内部字段都会自动公开——结构性问题，不是一次性泄漏。

现在改成**显式 allowlist**：只下发 SPA 真正消费的字段。新增字段必须同时改这里
和 ``common/tests/test_public_policy.py`` 的冻结清单，否则测试红——「不小心公开」
比「不小心不公开」严重得多。
"""
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from django.conf import settings
from django.http import JsonResponse

from accounts.turnstile import public_turnstile_fields

from .changelog import HISTORY_LIMIT_DEFAULT, changelog_entry, changelog_history
from .http_cache import revalidate_json
from .policy import get_policy
from .version import build_info

#: 公开字段的唯一真源。每一项都必须有前端消费端（grep 得到），
#: 不做「以后可能有用」的预留——预留一个键就是永久多暴露一个键。
PUBLIC_POLICY_FIELDS = (
    # 认证 / 注册门禁与有效期提示文案
    "verification_enabled",
    "verification_valid_days",
    "admin_valid_days",
    "registration_verify_days",
    "registration_enabled",
    # 评论区 / 私信开关与嵌套深度
    "comments_enabled",
    "comment_max_depth",
    "dms_enabled",
    # 前端按大小选同步 / tus 通路
    "sync_upload_max_bytes",
)


def public_policy_snapshot(policy=None) -> dict:
    """把策略快照裁成公开子集。"""
    policy = policy or get_policy()
    return {name: getattr(policy, name) for name in PUBLIC_POLICY_FIELDS}


def healthz(request):
    """容器 / 反代探活：不查库、不读 session，进程能响应即 200。

    只回报「活着」，不暴露版本、依赖状态或任何配置——所以它在 test 环境的
    Basic 闸门里是豁免路径（healthcheck 命令拿不到用户密码）。
    """
    return JsonResponse({"status": "ok"})


class SitePolicyView(APIView):
    """SPA 用的公开策略快照。无写路径。"""

    permission_classes = [AllowAny]
    authentication_classes = []  # anonymous GET; skip session/CSRF dance

    def get(self, request):
        # Turnstile sitekey 来自 .env，不是 SiteSettings；叠到公开快照给 SPA。
        data = {**public_policy_snapshot(), **public_turnstile_fields()}
        return revalidate_json(request, Response(data))


class VersionView(APIView):
    """公开的版本快照：线上跑的到底是哪一份代码。

    ``build_info.json`` 由 CI 在构建镜像前写好，随镜像分发；
    本地开发没有这个文件时回落到 pyproject 的版本号，``source`` 会说清楚是哪种。

    为什么要公开：出问题时第一句话就是「现在是哪个版本」。能直接 GET 到，
    就不用先 SSH 上去翻 ``deploy.sh status``。
    """

    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        data = build_info()
        # 运行环境随部署变化（同镜像跑生产与 test），不能写进 build_info.json，
        # 只能运行时从 settings 取。前端靠它决定是否显示 TEST 横幅。
        data["environment"] = settings.SITE_ENV
        # CSRF cookie 名同样随环境变（生产 csrftoken / test test_csrftoken，#415）。
        # 前端必须按名字精确读取：两个环境的 cookie 在同一主机名下共存，
        # 靠「取第一个匹配」会拿到另一环境的 token，导致所有 POST 403。
        data["csrf_cookie_name"] = settings.CSRF_COOKIE_NAME
        response = Response(data)
        # 版本随部署才变，但缓存住会让「部署到底生效没」这件事看起来像没生效
        response["Cache-Control"] = "no-store"
        return response


class ChangelogView(APIView):
    """当前版本的发行说明（前端「更新了什么」弹窗的数据源）。

    和 ``/version/`` 一样是公开的：给社员看的更新说明没有保密价值，
    而要求登录才能看「这次更新了什么」是本末倒置。
    没有内容时给一个空壳（``sections: []``）而不是 404 或 204：
    形状固定，前端只判断「有没有条目」，不必再处理 null / 空响应体。
    （DRF 会把 ``Response(None)`` 压成没有 Content-Type 的 204，反而更难消费。）
    """

    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        entry = changelog_entry() or {"version": None, "released": None, "summary": None, "sections": []}
        response = Response(entry)
        response["Cache-Control"] = "no-store"
        return response


class ChangelogHistoryView(APIView):
    """最近几次发版，给页脚「更新日志」用。

    和 ``/changelog/`` 分开而不是加参数：后者是「这一版改了什么」的固定形状，
    前端弹窗与 CI 冒烟都按它断言；把两种形状塞进同一个 URL 只会让消费端猜。
    ``?limit=`` 默认 5、上限 20，非法值按默认处理——公开端点不做 400，
    拿一份能看的内容比一份错误说明有用。
    """

    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        limit = request.query_params.get("limit", HISTORY_LIMIT_DEFAULT)
        response = Response({"entries": changelog_history(limit)})
        response["Cache-Control"] = "no-store"
        return response
