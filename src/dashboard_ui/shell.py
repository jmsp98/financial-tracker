"""Dashboard shell: one header, one primary nav, one main region.

``install_shell(app, registry, legacy_layout)`` is the only entry point. It sets
the index template (tokens inlined, no external fonts), the root layout, and the
routing callback. Page callbacks are registered by calling each page's
``register_callbacks_fn(app)``.

Layout and routing only. Dashboard data and callbacks stay in ``dashboard.py``.
"""

from typing import Iterable

from dash import Input, Output, dcc, html

from .registry import PageRegistry
from .routing import nav_items, nav_link_id, route_outputs
from .tokens import build_css

BRAND = "💰 Financial Tracker"
MAIN_ID = "shell-main"
PAGE_CONTENT_ID = "shell-page-content"
LEGACY_ID = "legacy-page"
ARIA_SYNC_ID = "shell-aria-sync"

# Sets aria-current="page" on the nav link matching the current path, and
# removes it elsewhere. Runs client-side so navigation via dcc.Link never
# reloads the page. Nav links are static layout, so DOM attributes that React
# does not manage are safe to set here.
ARIA_SYNC_JS = """function(pathname) {
  var path = (pathname || '/').replace(/\\/+$/, '') || '/';
  if (path === '/' && document.querySelector('.shell-nav a[href="/overview"]')) path = '/overview';
  document.querySelectorAll('.shell-nav a').forEach(function(a) {
    var href = (a.getAttribute('href') || '').replace(/\\/+$/, '') || '/';
    if (href === path) { a.setAttribute('aria-current', 'page'); }
    else { a.removeAttribute('aria-current'); }
  });
  return window.dash_clientside.no_update;
}"""

INDEX_TEMPLATE = """<!DOCTYPE html>
<html lang="en-GB">
<head>
{%metas%}
<title>{%title%}</title>
{%favicon%}
{%css%}
<style id="shell-tokens">__SHELL_CSS__</style>
</head>
<body>
{%app_entry%}
<footer>
{%config%}
{%scripts%}
{%renderer%}
</footer>
</body>
</html>
"""


def index_string() -> str:
    """The Dash index template with shell tokens and rules inlined."""
    return INDEX_TEMPLATE.replace("__SHELL_CSS__", build_css())


def build_shell(legacy_layout, registry: PageRegistry):
    """Return the shell component tree wrapping the legacy page and registered pages."""
    links = []
    for key, label, href in nav_items(registry):
        links.append(
            html.Li(
                dcc.Link(
                    label,
                    id=nav_link_id(key),
                    href=href,
                    refresh=False,
                    className="shell-nav-link",
                )
            )
        )

    return html.Div(
        [
            dcc.Location(id="shell-url", refresh=False),
            dcc.Store(id=ARIA_SYNC_ID),
            html.A("Skip to content", href=f"#{MAIN_ID}", className="skip-link"),
            html.Header(
                [
                    html.Div(
                        dcc.Link(
                            BRAND, href="/", refresh=False, className="shell-brand-link"
                        ),
                        className="shell-brand",
                    ),
                    html.Nav(
                        html.Ul(links),
                        className="shell-nav",
                        **{"aria-label": "Primary"},
                    ),
                ],
                className="shell-header",
            ),
            html.Main(
                [
                    html.Div(legacy_layout, id=LEGACY_ID),
                    html.Div(id=PAGE_CONTENT_ID),
                ],
                id=MAIN_ID,
                className="shell-main",
                tabIndex="-1",
            ),
        ],
        id="shell-root",
    )


def register_pages_callbacks(app, registry: PageRegistry) -> None:
    """Call each registered page's callback registration hook exactly once."""
    for page in registry.pages:
        if page.register_callbacks_fn is not None:
            page.register_callbacks_fn(app)


def register_route_callback(app, registry: PageRegistry) -> None:
    keys: Iterable[str] = [key for key, _label, _href in nav_items(registry)]
    outputs = [
        Output(PAGE_CONTENT_ID, "children"),
        Output(LEGACY_ID, "style"),
        *[Output(nav_link_id(key), "className") for key in keys],
    ]

    app.clientside_callback(
        ARIA_SYNC_JS,
        Output(ARIA_SYNC_ID, "data"),
        Input("shell-url", "pathname"),
    )

    @app.callback(outputs, Input("shell-url", "pathname"))
    def _route(pathname):
        content, legacy_style, nav_classes = route_outputs(registry, pathname)
        return [content, legacy_style, *nav_classes]


def install_shell(app, registry: PageRegistry, legacy_layout) -> None:
    """Install the shell layout, index template, routing and page callbacks."""
    app.index_string = index_string()
    app.layout = build_shell(legacy_layout, registry)
    register_pages_callbacks(app, registry)
    register_route_callback(app, registry)
