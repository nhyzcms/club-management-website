import re

from django.http import HttpResponseRedirect
from django.utils.cache import patch_vary_headers


_OLD_IE_UA = re.compile(r"MSIE\s+[1-4](?:\.|\b)", re.IGNORECASE)


class LegacyOldBrowserRedirectMiddleware:
    """IE 1–4 访问旧版 /legacy/ 页面时切到新的 /legacy-retro/ 前端。

    IE 5/5.5/6/7/8 保持原来的 /legacy/ 分级输出；只有 IE 1–4 走新版
    表格重排页面。保留原路径和查询串，避免子页面、分页、搜索参数丢失。
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path = request.path
        ua = request.META.get("HTTP_USER_AGENT", "")
        if _OLD_IE_UA.search(ua) and (path == "/legacy" or path.startswith("/legacy/")):
            target = "/legacy-retro" + path[len("/legacy"):]
            if target == "/legacy-retro":
                target = "/legacy-retro/"
            query = request.META.get("QUERY_STRING", "")
            if query:
                target += "?" + query
            response = HttpResponseRedirect(target)
            patch_vary_headers(response, ("User-Agent",))
            return response
        return self.get_response(request)
