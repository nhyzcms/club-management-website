"""只读查询层。

legacy 不复制数据、不建缓存表：每个请求都直接查主站同一个数据库，
并把「什么算公开」交给主站同一段代码判定（reviews.visibility.public_q）。
结构层（模板 / CSS / 路由）才需要发版，内容层永远是活的。
"""

from django.core.paginator import Paginator
from django.db.models import Count, Prefetch, Q

from activities.lifecycle import order_activities
from activities.models import Activity, Exhibit, VoteOption
from activities.state import calc_state
from attachments.models import Attachment
from news.models import News
from reviews.visibility import public_q
from tutorials.models import Tutorial

from .images import (
    CARD_MAX_WIDTH,
    UNSUPPORTED_EXTS,
    crop_url,
    fallback_url,
    intrinsic_size,
    needs_fallback,
    scaled_fallback,
    scaled_url,
    source_type,
)

# 页面里封面框的实际像素（由 legacy.css 定死）：列表 220×140、头条 480×240。
# 生成时按 2 倍像素裁，高分屏不糊，也不至于二次放大。
THUMB_CROP = (440, 280)
FEATURE_CROP = (960, 480)
# 保守分页：旧浏览器一次请求过多条目容易超时，也给数据库留余量。
NEWS_PAGE_SIZE = 20
ACTIVITY_PAGE_SIZE = 20
TUTORIAL_PAGE_SIZE = 20
# 深分页上限：爬虫顺着 ?page= 往上加时不要把数据库拖死。
MAX_PAGE = 200

# IE8 及更早版本解不了的图片格式。这类图不直接给 <img>，而是用
# <picture>（能解的浏览器看原图，解不了的落到 JPEG 兜底），见 legacy/images.py。
UNSUPPORTED_IMAGE_EXTS = UNSUPPORTED_EXTS

# 匿名可见的活动类型：征集（collection）匿名永远看不到（见 activities/views.py:132），
# 所以 legacy 的类型筛选也只提供这三类。
PUBLIC_ACTIVITY_TYPES = ("deliberation", "exhibition", "survey")
_STATUS_LABELS = dict(Activity.STATUS_CHOICES)
_ENDED_STATES = frozenset({"closed", "archived"})


def public_news():
    """主站公开新闻：已发布 且 审核已通过（与 news/views.py 的匿名口径一致）。

    作者随查询一起取（含 Profile）：每张卡片都要 ``author_name()``，不 joined 的话
    一页 20 条就是 40 次额外查询（author + profile）。``news_tags()`` 的 ``values()``
    会自动清掉 select_related，不受影响。
    """
    return (
        News.objects.filter(is_published=True)
        .filter(public_q("news"))
        .select_related("author", "author__profile")
        .order_by("-published_at", "-created_at")
    )


def latest_news(limit=5):
    return list(public_news()[:limit])


def featured_news():
    """头条只认手工置顶（featured=True），与主站 /news/news/featured/ 同口径。"""
    return public_news().filter(featured=True).first()


def hot_news(limit=5):
    """热门阅读：按阅读人数，与主站 /news/news/hot/ 同口径。"""
    return list(public_news().order_by("-views", "-published_at")[:limit])


def news_tags(limit=20):
    """标签云：只统计公开新闻，计数也只算公开稿。

    必须从 News 侧聚合：public_q("news") 的形状是 Q(pk__in=…)，挂在 Tag 的
    queryset 上时 pk 会被解析成 Tag.pk，计数恒为 0——v1.2.0 起标签云一直是空的
    （审计 2026-11）。从 News 出发，pk 就是 News 的 pk，口径与列表页逐字一致：
    同一个 public_news()，同一次可见性判定，不另写一份「什么算公开」。
    """
    rows = (
        public_news()
        .order_by()
        .filter(tags__isnull=False)
        .values("tags__id", "tags__name")
        .annotate(cnt=Count("pk", distinct=True))
        .order_by("-cnt", "tags__name")[:limit]
    )
    return [
        {"id": row["tags__id"], "name": row["tags__name"], "cnt": row["cnt"]}
        for row in rows
    ]


def search_news(keyword="", qs=None):
    """关键词搜索：字段与主站 DRF SearchFilter 一致（标题 / 摘要 / 正文）。"""
    base = public_news() if qs is None else qs
    word = (keyword or "").strip()[:80]
    if not word:
        return base
    return base.filter(
        Q(title__icontains=word)
        | Q(summary__icontains=word)
        | Q(content__icontains=word)
    )


def _page_number(number):
    """页码收敛：非法值退回第 1 页，超过 MAX_PAGE 截断，再交给 Paginator。"""
    try:
        wanted = int(number)
    except (TypeError, ValueError):
        wanted = 1
    return min(max(wanted, 1), MAX_PAGE)


def news_page(number=1, keyword=""):
    """分页对象。页码越界交给 Paginator 收敛，非法值退回第 1 页。"""
    paginator = Paginator(search_news(keyword), NEWS_PAGE_SIZE)
    return paginator.get_page(_page_number(number))


def get_news(pk):
    """单篇公开新闻；不存在 / 未发布 / 未过审一律 None（交给视图回 404）。"""
    return (
        public_news()
        .select_related("author", "author__profile")
        .prefetch_related("tags")
        .filter(pk=pk)
        .first()
    )


def related_news(news, limit=3):
    """相关阅读：主站同口径——最新公开稿，排除自身。"""
    return list(
        public_news()
        .exclude(pk=news.pk)
        .select_related("author", "author__profile")
        .prefetch_related("tags")[:limit]
    )


def author_name(news):
    """作者显示名：昵称优先，退回用户名；不查额外表（profile 已 select_related）。"""
    profile = getattr(news.author, "profile", None)
    nickname = getattr(profile, "nickname", "") or ""
    return nickname.strip() or news.author.get_username()


def image_box(field_file):
    """图片字段 → {"url", "fallback", "note"}。

    - url：站内原图地址（只认同源相对路径，CSP 只放行本站图片）；
    - fallback：原图是 WebP / AVIF 时，另生成的 JPEG 兜底图地址，
      模板用 <picture> 让现代浏览器看原图、旧浏览器看兜底；
    - note：两样都给不了时给旧浏览器看的一句话（例如 SVG）。

    不直接写死「WebP 一律不显示」：能显示 WebP 的浏览器（Chrome / Edge /
    Firefox / Safari 14+）不该被一起降级。
    """
    url = _file_url(field_file, require_exists=True)
    if not url:
        return {"url": "", "fallback": "", "mime": "", "note": ""}
    if needs_fallback(url):
        fallback = fallback_url(url)
        if fallback:
            return {"url": url, "fallback": fallback, "mime": source_type(url), "note": ""}
        ext = url.split("?", 1)[0].rsplit(".", 1)[-1].upper()
        return {
            "url": "", "fallback": "", "mime": "",
            "note": "此图为 %s 格式，旧版浏览器无法直接显示" % ext,
        }
    return {"url": url, "fallback": "", "mime": source_type(url), "note": ""}


def cover_box(news):
    """封面：缩略图优先，退回原图；都没有返回空结构。"""
    for field in ("cover_thumbnail", "cover_image"):
        image = getattr(news, field, None)
        if image:
            box = image_box(image)
            if box["url"] or box["note"]:
                return box
    return {"url": "", "fallback": "", "mime": "", "note": ""}


def cover_url(news):
    """封面地址（旧浏览器能显示时才有值，其余情况返回空串）。"""
    return cover_box(news)["url"]


def crop_for(news, size):
    """封面按框的像素尺寸裁好；没有能裁的源图返回空串（模板退回 <picture>）。

    缩略图优先用主站已经缩过的那张（快），头条优先用原图（清楚）。
    """
    order = ("cover_image", "cover_thumbnail") if size == FEATURE_CROP else ("cover_thumbnail", "cover_image")
    for field in order:
        image = getattr(news, field, None)
        if not image:
            continue
        url = _file_url(image, require_exists=True)
        if not url:
            continue
        cropped = crop_url(url, size[0], size[1])
        if cropped:
            return cropped
    return ""


def box_size(crop_url, crop_size, url):
    """图框的像素尺寸：裁过的图直接就是框的尺寸，原图读文件头。

    IE6 排图片时只认 <img> 上的 width/height 属性，没有就按错的比例算高度
    （首帧被纵向拉伸，重排一次才回正）。模板把这两个值写成属性，现代浏览器
    由 CSS 的 width:100%; height:auto 覆盖，不影响观感。
    """
    if crop_url:
        return crop_size
    return intrinsic_size(url) if url else None


def news_card(news, feature=False):
    """模板用的轻量结构（避免模板里做逻辑，也让序列化口径集中在一处）。"""
    box = cover_box(news)
    thumb_crop = crop_for(news, THUMB_CROP)
    card = {
        "id": news.pk,
        "title": news.title,
        "summary": news.summary,
        "date": news.published_at or news.created_at,
        "views": news.views,
        "thumb": box["url"],
        "thumb_fallback": box["fallback"],
        "thumb_mime": box["mime"],
        "thumb_note": box["note"],
        "author": author_name(news),
        "featured": news.featured,
        "thumb_crop": thumb_crop,
        "thumb_dim": box_size(thumb_crop, THUMB_CROP, box["url"] or box["fallback"]),
    }
    # 头条大图只有列表页顶部那一张要，别让每张卡片都算一遍。
    if feature:
        feature_crop = crop_for(news, FEATURE_CROP)
        card["feature_crop"] = feature_crop
        # 没有可裁的源图时模板退回缩略图那张，尺寸也跟着缩略图走。
        card["feature_dim"] = FEATURE_CROP if feature_crop else card["thumb_dim"]
    return card

# ==================== 活动（activities） ====================


def public_activities():
    """匿名可看的活动：审核已通过 + 受众公开 + 限定类型。

    与主站 activities/views.py:132 的匿名口径等价（那边写的是
    `Q(type="survey", audience="public") | Q(type__in=("deliberation","exhibition"), audience="public")`）。
    受众默认是 members，所以这里**宁少不扩大**：只放 explicitly public 的活动。
    """
    return order_activities(
        Activity.objects.filter(public_q("activity"))
        .filter(audience="public", type__in=PUBLIC_ACTIVITY_TYPES)
        .select_related("creator", "creator__profile")
    )


def activity_card(activity):
    """模板用的活动摘要。状态取 calc_state（纯函数），不读落库快照。

    legacy 绝不写库：不调用 transition_due_starts / transition_overdue，
    所以库里 status 可能滞后；展示层用 calc_state 现算即可与主站一致。
    """
    state = calc_state(activity)
    return {
        "id": activity.pk,
        "title": activity.title,
        "type": activity.get_type_display(),
        "type_key": activity.type,
        "state": state,
        "state_label": _STATUS_LABELS.get(state, state),
        "ended": state in _ENDED_STATES,
        "audience": activity.get_audience_display(),
        "creator": display_name(activity.creator),
        "created": activity.created_at,
        "start": activity.start_at,
        "end": activity.end_at,
        "permanent": activity.is_permanent,
    }


def activities_page(number=1, type_filter=""):
    """活动列表分页。type_filter 只接受白名单里的类型，其它值当「全部」。"""
    qs = public_activities()
    if type_filter in PUBLIC_ACTIVITY_TYPES:
        qs = qs.filter(type=type_filter)
    return Paginator(qs, ACTIVITY_PAGE_SIZE).get_page(_page_number(number))


def latest_activities(limit=3):
    """首页「近期活动」：先列未结束的，已结束的沉底（与主站列表同一顺序）。"""
    return list(public_activities()[:limit])


def get_activity(pk):
    """单个公开活动；不存在 / 未过审 / 仅成员受众一律 None（交给视图回 404）。"""
    return (
        public_activities()
        .filter(pk=pk)
        .prefetch_related(
            Prefetch(
                "options",
                queryset=VoteOption.objects.annotate(votes=Count("selections")).order_by("order", "id"),
            ),
            Prefetch(
                "exhibits",
                queryset=Exhibit.objects.annotate(votes=Count("vote_option__selections")).order_by("created_at"),
            ),
        )
        .first()
    )


def vote_options(activity):
    """众议选项 + 票数 + 占比（只给聚合数字；秘密投票也只暴露聚合，与主站一致）。"""
    rows = [
        {"id": option.pk, "text": option.text, "votes": option.votes}
        for option in activity.options.all()
    ]
    total = sum(row["votes"] for row in rows)
    for row in rows:
        row["percent"] = int(row["votes"] * 100 / total) if total else 0
    return rows


def _display_cover(box, max_width=CARD_MAX_WIDTH):
    """封面 → (img URL, (宽, 高), source URL)。

    - img：给 <img src> 的站内图，旧浏览器（含 IE6/8）只吃 JPEG；
    - source：只有原图是 WebP/AVIF 时才非空，给 <picture><source srcset> 指原图；
    - 尺寸是 img 的显示尺寸，模板据此写 width/height。

    WebP/AVIF 一律走 JPEG 兜底（即使原图没超卡宽），否则 IE6 拿到 .webp 就是空白；
    普通图仍只限宽、不放大。缩不了时退回原 URL、不给尺寸。
    """
    url = box.get("url") or ""
    if not url:
        return "", None, ""
    if box.get("fallback"):
        # 从原图转 JPEG：box["fallback"] 已经是 /legacy/img/ 地址，
        # 那个地址不在 MEDIA_ROOT 下，不能再拿来缩放。
        scaled = scaled_fallback(url, max_width)
        if scaled:
            return scaled[0], (scaled[1], scaled[2]), url
        return box["fallback"], None, url
    scaled = scaled_url(url, max_width)
    if scaled:
        return scaled[0], (scaled[1], scaled[2]), ""
    return url, None, ""


def exhibit_cards(activity):
    """展示活动的展品 + 首张图片 + 票数。图片只取同源附件（外链一律不加载）。"""
    exhibits = list(activity.exhibits.all())
    if not exhibits:
        return []
    covers = {}
    ids = [exhibit.pk for exhibit in exhibits]
    rows = (
        Attachment.objects.filter(
            target__kind="exhibit", target__object_id__in=ids, file_type="image",
        )
        .select_related("target")
        .order_by("uploaded_at")
    )
    for attachment in rows:
        object_id = attachment.target.object_id if attachment.target else None
        if object_id is None or object_id in covers:
            continue
        covers[object_id] = image_box(attachment.file)
    cards = []
    for exhibit in exhibits:
        box = covers.get(exhibit.pk, {})
        cover_url, cover_dim, cover_src = _display_cover(box)
        cards.append({
            "id": exhibit.pk,
            "title": exhibit.title or "（未命名展品）",
            "cover": cover_url,
            "cover_src": cover_src,
            "cover_fallback": box.get("fallback", ""),
            "cover_mime": box.get("mime", ""),
            "cover_note": box.get("note", ""),
            "cover_dim": cover_dim,
            "votes": exhibit.votes,
        })
    return cards


def related_activities(activity, limit=4):
    """其它活动：最新公开活动，排除自身。"""
    return list(public_activities().exclude(pk=activity.pk)[:limit])


# ==================== 教程（tutorials） ====================


def public_tutorials():
    """公开教程：审核已通过。匿名列表与主站 visible_queryset(..., "tutorial") 等价。"""
    return (
        Tutorial.objects.filter(public_q("tutorial"))
        .select_related("uploader", "uploader__profile")
        .annotate(favorite_count=Count("favorites", distinct=True))
        .order_by("-created_at")
    )


def tutorial_card(tutorial):
    box = image_box(tutorial.cover)
    cover_url, cover_dim, cover_src = _display_cover(box)
    # 列表行复用新闻的 220×140 框：服务端按 440×280 居中裁（2 倍像素）。
    thumb_crop = crop_url(box["url"], THUMB_CROP[0], THUMB_CROP[1]) if box["url"] else ""
    return {
        "id": tutorial.pk,
        "title": tutorial.title,
        "desc": tutorial.description,
        "type": tutorial.get_file_type_display(),
        "type_key": tutorial.file_type,
        "cover": cover_url,
        "cover_src": cover_src,
        "cover_fallback": box["fallback"],
        "cover_mime": box["mime"],
        "cover_note": box["note"],
        "cover_dim": cover_dim,
        "thumb_crop": thumb_crop,
        "thumb_dim": THUMB_CROP if thumb_crop else cover_dim,
        "views": tutorial.views,
        "favorites": tutorial.favorite_count,
        "uploader": display_name(tutorial.uploader),
        "date": tutorial.created_at,
        "file_url": _file_url(tutorial.file),
        "file_name": tutorial.file_name,
        "file_size": human_size(tutorial.file_size),
    }


def tutorials_page(number=1):
    return Paginator(public_tutorials(), TUTORIAL_PAGE_SIZE).get_page(_page_number(number))


def hot_tutorials(limit=5):
    """热门教程：按播放量，与列表页同一套公开口径。"""
    return list(public_tutorials().order_by("-views", "-created_at")[:limit])


def tutorial_types():
    """教程形式（视频 / 文档）计数，只算公开稿，给列表页侧栏用。"""
    rows = (
        Tutorial.objects.filter(public_q("tutorial"))
        .order_by()
        .values("file_type")
        .annotate(cnt=Count("pk"))
    )
    counts = {row["file_type"]: row["cnt"] for row in rows}
    return [
        {"name": label, "cnt": counts.get(key, 0)}
        for key, label in Tutorial.FILE_TYPE_CHOICES
    ]


def get_tutorial(pk):
    return public_tutorials().filter(pk=pk).first()


# ==================== 小工具 ====================


def display_name(user):
    """用户显示名：昵称优先，退回用户名；没有用户返回空串。"""
    if user is None:
        return ""
    profile = getattr(user, "profile", None)
    nickname = (getattr(profile, "nickname", "") or "").strip()
    return nickname or user.get_username()


def _file_url(field_file, require_exists=False):
    """FileField → 站内 URL；外链存储或缺失一律返回空串（CSP 只放行同源图片）。

    require_exists 只给图片用：数据库里还留着路径、磁盘上的原图却被删了，
    不能再把地址交给模板（否则永远是破图标）。视频/PDF 的下载链接保持旧行为——
    文件不在时链接就算 404，也不该让整个教程详情消失。
    """
    if not field_file:
        return ""
    try:
        url = field_file.url
        if require_exists and not field_file.storage.exists(field_file.name):
            return ""
    except (ValueError, AttributeError, OSError):
        return ""
    # 只接受同源根相对 URL。`//host/path` 是协议相对外链；原始反斜杠
    # 在浏览器 URL 解析中可能被当作斜杠，不能让它绕过这个边界。
    return (
        url
        if isinstance(url, str)
        and url.startswith("/")
        and not url.startswith("//")
        and "\\" not in url
        else ""
    )


def human_size(size):
    """字节数 → 可读字符串（模板里不做算术）。"""
    try:
        value = float(size or 0)
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return "未知大小"
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            if unit == "B":
                return "%d B" % value
            return "%.1f %s" % (value, unit)
        value /= 1024.0
    return ""
