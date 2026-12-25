"""Route resolution for the dashboard shell.

The root path ``/`` opens Overview when registered. Legacy analytics stays
mounted on ``/analytics`` so its callbacks and component ids are preserved.

Every other path is looked up in the ``PageRegistry``. Unknown paths render
a not-found state.
"""

from dataclasses import dataclass
from typing import List, Optional, Tuple

from dash import dcc, html

from .registry import PageRegistry, PageSpec

LEGACY_KEY = "legacy"
LEGACY_LABEL = "Dashboard"
LEGACY_PATH = "/"
HIDDEN = {"display": "none"}
VISIBLE: dict = {}


@dataclass(frozen=True)
class RouteMatch:
    kind: str  # "legacy" | "page" | "not_found"
    spec: Optional[PageSpec] = None


def normalise_path(pathname: Optional[str]) -> str:
    if not pathname:
        return LEGACY_PATH
    if len(pathname) > 1 and pathname.endswith("/"):
        return pathname.rstrip("/") or LEGACY_PATH
    return pathname


def resolve_route(registry: PageRegistry, pathname: Optional[str]) -> RouteMatch:
    path = normalise_path(pathname)
    if path == LEGACY_PATH:
        overview = registry.by_path("/overview")
        return RouteMatch("page", overview) if overview else RouteMatch("legacy")
    if path == "/analytics":
        return RouteMatch("legacy")
    spec = registry.by_path(path)
    if spec is not None:
        return RouteMatch("page", spec)
    return RouteMatch("not_found")


def nav_items(registry: PageRegistry) -> List[Tuple[str, str, str]]:
    """Return (key, label, href) for primary navigation."""
    if registry.by_path("/overview"):
        return [
            *((page.id, page.title, page.path) for page in registry.pages),
            (LEGACY_KEY, "Legacy analytics", "/analytics"),
        ]
    items = [(LEGACY_KEY, LEGACY_LABEL, LEGACY_PATH)]
    items.extend((page.id, page.title, page.path) for page in registry.pages)
    return items


def nav_link_id(key: str) -> str:
    return f"shell-nav-{key}"


def not_found_view(pathname: Optional[str]):
    return html.Div(
        [
            html.H1("Page not found"),
            html.P("There is no dashboard page at this address."),
            dcc.Link("Back to the dashboard", href=LEGACY_PATH, refresh=False),
        ],
        className="not-found",
    )


def route_outputs(registry: PageRegistry, pathname: Optional[str]):
    """Compute the routed output for a pathname.

    Returns ``(page_content, legacy_style, nav_classes)`` where ``nav_classes``
    is one className per entry in ``nav_items`` (same order).
    """
    match = resolve_route(registry, pathname)
    active_key = {
        "legacy": LEGACY_KEY,
        "page": match.spec.id if match.spec else None,
        "not_found": None,
    }[match.kind]

    if match.kind == "legacy":
        content, legacy_style = None, VISIBLE
    elif match.kind == "page":
        content, legacy_style = match.spec.layout_fn(), HIDDEN
    else:
        content, legacy_style = not_found_view(pathname), HIDDEN

    nav_classes = [
        "shell-nav-link active" if key == active_key else "shell-nav-link"
        for key, _label, _href in nav_items(registry)
    ]
    return content, legacy_style, nav_classes
