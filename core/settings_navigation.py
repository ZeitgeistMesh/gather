from __future__ import annotations

from django.urls import reverse


SETTINGS_NAVIGATION_TREE = (
    {
        "key": "profile",
        "label": "Profile",
        "icon": "fa-regular fa-user",
        "href_name": "profile_settings",
        "children": (
            {
                "key": "profile_settings",
                "label": "Profile",
                "icon": "fa-regular fa-user",
                "href_name": "profile_settings",
                "route_names": ("profile_settings", "accessibility_settings"),
            },
        ),
    },
    {
        "key": "help",
        "label": "Help",
        "icon": "fa-regular fa-circle-question",
        "href_name": "help_settings",
        "children": (
            {
                "key": "help_feedback",
                "label": "Feedback",
                "icon": "fa-regular fa-circle-question",
                "href_name": "help_settings",
                "route_names": ("help_settings",),
            },
        ),
    },
    {
        "key": "general",
        "label": "General",
        "href_name": "notifications_settings",
        "children": (
            {
                "key": "notifications",
                "label": "Notifications",
                "href_name": "notifications_settings",
                "route_names": ("notifications_settings", "notifications_update"),
            },
            {
                "key": "system",
                "label": "System",
                "href_name": "system_settings",
                "visible_if_superuser": True,
                "route_names": ("system_settings",),
            },
        ),
    },
    {
        "key": "security",
        "label": "Security",
        "href_name": "encryption_settings",
        "children": (
            {
                "key": "encryption",
                "label": "Encryption",
                "href_name": "encryption_settings",
                "route_names": ("security_settings", "encryption_settings"),
            },
            {
                "key": "permissions",
                "label": "Permissions",
                "href_name": "permission_settings",
                "route_names": ("permission_settings",),
            },
            {
                "key": "security_account",
                "label": "Account",
                "href_name": "security_account",
                "route_names": ("security_account",),
            },
        ),
    },
    {
        "key": "ai",
        "label": "AI",
        "href_name": "ai_models",
        "children": (
            {
                "key": "ai_models",
                "label": "Providers",
                "href_name": "ai_models",
                "route_names": (
                    "ai_settings",
                    "ai_models",
                    "ais",
                    "ai_create",
                    "ai_update",
                    "ai_delete",
                ),
            },
            {
                "key": "ai_traces",
                "label": "Traces",
                "href_name": "ai_execution_log",
                "route_names": (
                    "ai_execution_log",
                    "ai_execution_run_detail",
                    "ai_execution_run_detail_tab",
                ),
            },
        ),
    },
    {
        "key": "modules",
        "label": "Modules",
        "href_name": "business_plan_inbox",
        "children": (
            {
                "key": "business_plans",
                "label": "Business Plans",
                "href_name": "business_plan_inbox",
                "route_names": (
                    "modules_settings",
                    "business_plan_inbox",
                    "business_plan_editor",
                ),
            },
            {
                "key": "translation",
                "label": "Translation",
                "href_name": "translation_settings",
                "route_names": ("translation_settings", "translation_preview"),
            },
            {
                "key": "behavioral",
                "label": "Behavioral Signals",
                "href_name": "behavioral_signals_settings",
                "route_names": (
                    "availability_settings",
                    "behavioral_signals_settings",
                ),
            },
            {
                "key": "agents",
                "label": "Agents",
                "href_name": "modules_agents_settings",
                "route_names": ("modules_agents_settings",),
            },
        ),
    },
    {
        "key": "data",
        "label": "Gather",
        "href_name": "data_entry_settings",
        "children": (
            {
                "key": "data_entry",
                "label": "Gatherers",
                "href_name": "data_entry_settings",
                "href_name_with_kwargs": "data_entry_group_settings",
                "href_kwargs_from_route": ("group_id",),
                "route_names": (
                    "data_entry_settings",
                    "data_entry_group_index",
                    "data_entry_group_settings",
                ),
            },
            {
                "key": "gather_graphs",
                "label": "Graphs",
                "href_name": "gather_graphs",
                "route_names": ("gather_graphs",),
            },
            {
                "key": "gather_data",
                "label": "Data",
                "href_name": "data_entry_settings",
                "href_name_with_kwargs": "data_entry_group_data",
                "href_kwargs_from_route": ("group_id",),
                "route_names": ("data_entry_group_data",),
            },
        ),
    },
    {
        "key": "services",
        "label": "Services",
        "href_name": "admin_services_signal",
        "visible_if_superuser": True,
        "children": (
            {
                "key": "services_signal",
                "label": "Signal",
                "href_name": "admin_services_signal",
                "route_names": (
                    "admin_services_signal",
                    "signal",
                ),
            },
            {
                "key": "services_whatsapp",
                "label": "WhatsApp",
                "href_name": "admin_services_whatsapp",
                "route_names": (
                    "admin_services_whatsapp",
                    "whatsapp",
                ),
            },
            {
                "key": "services_instagram",
                "label": "Instagram",
                "href_name": "admin_services_instagram",
                "route_names": (
                    "admin_services_instagram",
                    "instagram",
                ),
            },
            {
                "key": "services_garmin",
                "label": "Garmin",
                "href_name": "admin_services_garmin",
                "route_names": (
                    "admin_services_garmin",
                    "garmin",
                ),
            },
        ),
    },
)


def _is_node_visible(node: dict, user=None) -> bool:
    if bool(node.get("visible_if_superuser")) and not bool(
        getattr(user, "is_superuser", False)
    ):
        return False
    return True


def _visible_children(node: dict, user=None) -> tuple[dict, ...]:
    return tuple(
        child
        for child in tuple(node.get("children") or ())
        if _is_node_visible(child, user)
    )


def _clone_visible_node(node: dict, user=None) -> dict:
    cloned = dict(node)
    cloned["children"] = tuple(
        _clone_visible_node(child, user) for child in _visible_children(node, user)
    )
    return cloned


def _route_names_for_node(node: dict, user=None) -> set[str]:
    route_names = {
        str(value).strip()
        for value in tuple(node.get("route_names") or ())
        if str(value).strip()
    }
    for child in _visible_children(node, user):
        route_names.update(_route_names_for_node(child, user))
    return route_names


def _node_href(node: dict, route_kwargs: dict | None = None) -> str:
    route_kwargs = dict(route_kwargs or {})
    href_name = str(node.get("href_name") or "").strip()
    dynamic_keys = tuple(node.get("href_kwargs_from_route") or ())
    kwargs = {
        key: route_kwargs[key]
        for key in dynamic_keys
        if key in route_kwargs and route_kwargs[key] not in {None, ""}
    }
    if kwargs and str(node.get("href_name_with_kwargs") or "").strip():
        return reverse(
            str(node.get("href_name_with_kwargs") or "").strip(), kwargs=kwargs
        )
    return reverse(href_name)


def _tab(label: str, href: str, active: bool, icon: str = "") -> dict:
    return {
        "label": str(label or "").strip(),
        "href": str(href or "").strip(),
        "active": bool(active),
        "icon": str(icon or "").strip(),
    }


def _link(node: dict, active: bool = False) -> dict:
    return {
        "key": str(node.get("key") or "").strip(),
        "label": str(node.get("label") or "").strip(),
        "href": "",
        "icon": str(node.get("icon") or "").strip(),
        "active": bool(active),
    }


def visible_settings_tree(user=None) -> tuple[dict, ...]:
    return tuple(
        _clone_visible_node(node, user)
        for node in SETTINGS_NAVIGATION_TREE
        if _is_node_visible(node, user)
    )


def build_settings_menu(
    url_name: str, user=None, route_kwargs: dict | None = None
) -> list[dict]:
    current_route = str(url_name or "").strip()
    sections = []
    for group in visible_settings_tree(user):
        group_routes = _route_names_for_node(group, user)
        items = []
        for child in _visible_children(group, user):
            child_routes = _route_names_for_node(child, user)
            item = _link(child, active=current_route in child_routes)
            item["href"] = _node_href(child, route_kwargs)
            items.append(item)
        group_link = _link(group, active=current_route in group_routes)
        group_link["href"] = _node_href(group, route_kwargs)
        sections.append(
            {
                "group": group_link,
                "items": items,
            }
        )
    return sections


def _find_active_path(nodes, url_name: str, user=None) -> list[dict]:
    for node in tuple(nodes or ()):
        if not _is_node_visible(node, user):
            continue
        node_routes = _route_names_for_node(node, user)
        if url_name in node_routes:
            child_path = _find_active_path(
                _visible_children(node, user), url_name, user
            )
            return [node, *child_path]
    return []


def build_settings_navigation(
    url_name: str, user=None, route_kwargs: dict | None = None
) -> dict | None:
    current_route = str(url_name or "").strip()
    if not current_route:
        return None

    visible_tree = visible_settings_tree(user)
    active_path = _find_active_path(visible_tree, current_route, user)
    if not active_path:
        return None

    active_group = active_path[0]
    navigation = {
        "title": str(active_group.get("label") or "Settings"),
        "groups": [
            _tab(
                group.get("label") or "",
                _node_href(group, route_kwargs),
                bool(group.get("key")) == bool(active_group.get("key"))
                and str(group.get("key") or "") == str(active_group.get("key") or ""),
                icon=group.get("icon") or "",
            )
            for group in visible_tree
        ],
        "tabs": [],
        "rows": [],
    }

    nodes = _visible_children(active_group, user)
    depth = 1
    while nodes:
        active_key = ""
        if depth < len(active_path):
            active_key = str(active_path[depth].get("key") or "")
        tabs = [
            _tab(
                node.get("label") or "",
                _node_href(node, route_kwargs),
                str(node.get("key") or "") == active_key,
                icon=node.get("icon") or "",
            )
            for node in nodes
        ]
        navigation["rows"].append(
            {
                "depth": depth,
                "tabs": tabs,
            }
        )
        if depth == 1:
            navigation["tabs"] = tabs
        current = next(
            (node for node in nodes if str(node.get("key") or "") == active_key),
            None,
        )
        nodes = _visible_children(current or {}, user)
        depth += 1

    return navigation
