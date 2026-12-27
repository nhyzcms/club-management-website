from urllib.parse import urlencode

from django import template
from django.urls import reverse


register = template.Library()


@register.simple_tag(takes_context=True)
def retro_url(context, name, *args, **query):
    url = reverse(f"legacy_retro:{name}", args=args)
    query = {key: value for key, value in query.items() if value != ""}
    charset = context.get("retro_charset")
    if charset:
        query["charset"] = charset
    if query:
        url += "?" + urlencode(query)
    return url
