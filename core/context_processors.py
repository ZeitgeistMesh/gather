from core.settings_navigation import build_settings_menu, build_settings_navigation


def settings_hierarchy_nav(request):
    match = getattr(request, "resolver_match", None)
    if match is None:
        return {}

    url_name = str(getattr(match, "url_name", "") or "")
    route_kwargs = dict(getattr(match, "kwargs", {}) or {})
    settings_nav = build_settings_navigation(
        url_name,
        getattr(request, "user", None),
        route_kwargs=route_kwargs,
    )

    settings_menu = build_settings_menu(
        url_name,
        getattr(request, "user", None),
        route_kwargs=route_kwargs,
    )

    if not settings_nav and not settings_menu:
        return {}
    return {
        "settings_nav": settings_nav,
        "settings_menu": settings_menu,
    }
