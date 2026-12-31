"""仅供显式选择的公开 JSON 读接口使用。"""
from django.utils.cache import get_conditional_response, set_response_etag


def revalidate_anonymous_json(request, response):
    """同一路径也提供个性化结果时，只对匿名 JSON 启用条件请求。"""
    if request.user.is_authenticated:
        response["Cache-Control"] = "private, no-store"
        return response
    return revalidate_json(request, response)


def revalidate_json(request, response):
    """按最终渲染内容协商，保留 DRF 鉴权、限流、内容协商及外层中间件。"""
    def validate(rendered):
        if (
            rendered.status_code != 200
            or rendered.accepted_renderer.format != "json"
            or rendered.has_header("Cache-Control")
        ):
            return rendered
        # 每次使用前都要向源站确认，禁止共享缓存复用带设备 Cookie 的响应。
        rendered["Cache-Control"] = "private, no-cache"
        set_response_etag(rendered)
        return get_conditional_response(request, etag=rendered.get("ETag"), response=rendered)

    if request.method in ("GET", "HEAD"):
        response.add_post_render_callback(validate)
    return response
