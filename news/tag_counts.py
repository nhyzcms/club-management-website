from django.db.models import Count, OuterRef, Prefetch, Subquery, Value
from django.db.models.functions import Coalesce

from common.models import Tag
from reviews.visibility import public_q

from .models import News


def published_news_ids():
    return News.objects.filter(public_q("news"), is_published=True).values("pk")


def with_news_counts(tags):
    # Count against the through table so prefetch joins for a particular article
    # do not narrow the count to that article.
    counts = (
        News.tags.through.objects.filter(tag_id=OuterRef("pk"), news_id__in=published_news_ids())
        .order_by()
        .values("tag_id")
        .annotate(total=Count("news_id"))
        .values("total")
    )
    return tags.annotate(news_count=Coalesce(Subquery(counts), Value(0)))


def prefetch_news_tags():
    return Prefetch("tags", queryset=with_news_counts(Tag.objects.all()))
