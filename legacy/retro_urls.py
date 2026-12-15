from functools import wraps

from django.urls import path, re_path

from . import views

app_name = "legacy_retro"


def _retro(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        request.legacy_retro = True
        return view(request, *args, **kwargs)
    return wrapped


urlpatterns = [
    path("", _retro(views.home), name="home"),
    path("about/", _retro(views.about), name="about"),
    path("news/", _retro(views.news_list), name="news_list"),
    path("news/<int:pk>/", _retro(views.news_detail), name="news_detail"),
    path("activities/", _retro(views.activities_list), name="activities_list"),
    path("activities/<int:pk>/", _retro(views.activity_detail), name="activity_detail"),
    path("tutorials/", _retro(views.tutorials_list), name="tutorials_list"),
    path("tutorials/<int:pk>/", _retro(views.tutorial_detail), name="tutorial_detail"),
    re_path(r"^img/(?P<token>[0-9a-f]{40}).jpg$", _retro(views.image), name="image"),
    path("changelog/", _retro(views.changelog), name="changelog"),
    re_path(r"^.*$", _retro(views.not_found)),
]
