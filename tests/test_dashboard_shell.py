"""Tests for the responsive dashboard shell, page registry, routing and tokens.

All tests use synthetic data only. ``FinancialDashboard.load_data`` is stubbed
so no real statements, caches or overrides are read.
"""

import importlib
import re
import sys
import types
from datetime import datetime, timedelta
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

dash = pytest.importorskip("dash")
from dash import html  # noqa: E402

from src import dashboard as dashboard_module  # noqa: E402
from src.dashboard_ui import registry, routing, shell, tokens  # noqa: E402
from src.dashboard_ui.registry import (  # noqa: E402
    DuplicatePageError,
    PageRegistry,
    PageSpec,
    build_registry,
    register_page,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _layout_fn(title):
    def layout():
        return html.Div([html.H1(title), html.Div(id=f"{title.lower()}-body")])

    return layout


def _noop_callbacks(app):
    return None


def _spec(page_id="alpha", path="/alpha", nav_order=1, title="Alpha"):
    return PageSpec(
        id=page_id,
        title=title,
        path=path,
        layout_fn=_layout_fn(title),
        register_callbacks_fn=_noop_callbacks,
        nav_order=nav_order,
    )


def _walk(component):
    """Yield every Dash component in a layout tree (children and props)."""
    if component is None:
        return
    if isinstance(component, (list, tuple)):
        for child in component:
            yield from _walk(child)
        return
    if isinstance(component, (str, int, float)):
        return
    yield component
    children = getattr(component, "children", None)
    yield from _walk(children)


def _ids(component):
    return {getattr(c, "id", None) for c in _walk(component)} - {None}


def _synthetic_transactions():
    """A small, obviously fake transaction set (no real data)."""
    base = datetime(2026, 1, 1)
    rows = []
    for i in range(12):
        rows.append(
            {
                "txn_id": f"synthetic-{i}",
                "date": base + timedelta(days=i * 7),
                "description": f"SYNTHETIC SHOP {i}",
                "amount": -10.0 * (i + 1) if i % 3 else 500.0,
                "balance": 1000.0 + i,
                "account": "Synthetic Current" if i % 2 else "Synthetic Savings",
                "category": "groceries" if i % 2 else "income",
                "subcategory": "general",
                "payment_method": "DD",
                "transaction_type": "debit",
                "categorization_method": "rule",
            }
        )
    return rows


@pytest.fixture
def fake_module(monkeypatch):
    """Register an importable test-only page module (not a real page)."""
    created = []

    def install(name, spec_or_none):
        mod = types.ModuleType(name)
        if spec_or_none is not None:
            mod.PAGE = spec_or_none
        sys.modules[name] = mod
        created.append(name)
        return mod

    yield install
    for name in created:
        sys.modules.pop(name, None)


@pytest.fixture
def dashboard(monkeypatch):
    """A FinancialDashboard built without reading any data."""
    monkeypatch.setattr(
        dashboard_module.FinancialDashboard, "load_data", lambda self: None
    )
    monkeypatch.setattr(registry, "PAGE_MODULES", [])
    db = dashboard_module.FinancialDashboard()
    db.categorized_data = []
    return db


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


class TestRegistry:
    def test_registers_pages_sorted_by_nav_order(self):
        reg = PageRegistry()
        register_page(reg, _spec("beta", "/beta", nav_order=2, title="Beta"))
        register_page(reg, _spec("alpha", "/alpha", nav_order=1))
        assert [p.id for p in reg.pages] == ["alpha", "beta"]

    def test_duplicate_id_rejected(self):
        reg = PageRegistry()
        register_page(reg, _spec("alpha", "/alpha"))
        with pytest.raises(DuplicatePageError):
            register_page(reg, _spec("alpha", "/other"))

    def test_duplicate_path_rejected(self):
        reg = PageRegistry()
        register_page(reg, _spec("alpha", "/alpha"))
        with pytest.raises(DuplicatePageError):
            register_page(reg, _spec("other", "/alpha"))

    def test_reserved_root_path_rejected(self):
        reg = PageRegistry()
        with pytest.raises(DuplicatePageError):
            register_page(reg, _spec("home", "/"))

    def test_path_must_start_with_slash(self):
        reg = PageRegistry()
        with pytest.raises(ValueError):
            register_page(reg, _spec("bad", "bad"))

    def test_build_registry_reads_page_modules(self, monkeypatch, fake_module):
        fake_module(
            "tests_fake_page_a", _spec("fake-a", "/fake-a", nav_order=5, title="Fake A")
        )
        monkeypatch.setattr(registry, "PAGE_MODULES", ["tests_fake_page_a"])
        reg = build_registry()
        assert reg.get("fake-a").path == "/fake-a"

    def test_module_without_page_descriptor_rejected(self, monkeypatch, fake_module):
        fake_module("tests_fake_no_page", None)
        monkeypatch.setattr(registry, "PAGE_MODULES", ["tests_fake_no_page"])
        with pytest.raises(TypeError):
            build_registry()

    def test_adding_a_page_needs_only_a_module_and_one_entry(
        self, monkeypatch, fake_module, dashboard
    ):
        """A new page appears in the shell without touching shell or registry code."""
        fake_module(
            "tests_fake_page_b", _spec("fake-b", "/fake-b", nav_order=3, title="Fake B")
        )
        monkeypatch.setattr(registry, "PAGE_MODULES", ["tests_fake_page_b"])
        reg = build_registry()
        shell_tree = shell.build_shell(dashboard._legacy_layout(), reg)
        assert "fake-b" in {
            c.id for c in _walk(shell_tree) if getattr(c, "id", None)
        } or any(getattr(c, "href", None) == "/fake-b" for c in _walk(shell_tree))

    def test_real_page_modules_list_is_explicit_list(self):
        assert isinstance(registry.PAGE_MODULES, list)
        assert all(isinstance(m, str) for m in registry.PAGE_MODULES)


# ---------------------------------------------------------------------------
# Route resolution
# ---------------------------------------------------------------------------


class TestRouting:
    @pytest.fixture
    def reg(self):
        reg = PageRegistry()
        register_page(reg, _spec("alpha", "/alpha", nav_order=1, title="Alpha"))
        register_page(reg, _spec("beta", "/beta", nav_order=2, title="Beta"))
        return reg

    def test_each_registered_path_resolves_to_its_page(self, reg):
        for page in reg.pages:
            match = routing.resolve_route(reg, page.path)
            assert match.kind == "page"
            assert match.spec.id == page.id

    def test_trailing_slash_is_normalised(self, reg):
        assert routing.resolve_route(reg, "/alpha/").spec.id == "alpha"

    def test_root_resolves_to_legacy_analytics(self, reg):
        assert routing.resolve_route(reg, "/").kind == "legacy"
        assert routing.resolve_route(reg, None).kind == "legacy"
        assert routing.resolve_route(reg, "").kind == "legacy"

    def test_unknown_path_is_not_found(self, reg):
        match = routing.resolve_route(reg, "/does-not-exist")
        assert match.kind == "not_found"
        assert match.spec is None

    def test_route_outputs_for_page_hides_legacy(self, reg):
        content, legacy_style, nav_classes = routing.route_outputs(reg, "/beta")
        assert legacy_style == {"display": "none"}
        assert "Beta" in str(content)
        assert len(nav_classes) == len(reg.pages) + 1  # + legacy Dashboard link
        assert "active" in nav_classes[2]  # beta is index 2 (legacy first)

    def test_route_outputs_for_root_shows_legacy(self, reg):
        content, legacy_style, nav_classes = routing.route_outputs(reg, "/")
        assert legacy_style == {}
        assert content is None or content == []

    def test_route_outputs_not_found_renders_message(self, reg):
        content, legacy_style, _ = routing.route_outputs(reg, "/nope")
        assert legacy_style == {"display": "none"}
        assert "Page not found" in str(content)


# ---------------------------------------------------------------------------
# Single shell and preserved legacy behaviour
# ---------------------------------------------------------------------------


class TestSingleShell:
    def test_exactly_one_dash_app_factory_in_source(self):
        dash_sources = []
        for path in (REPO_ROOT / "src").rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            if re.search(r"dash\.Dash\(", text):
                dash_sources.append(path.relative_to(REPO_ROOT).as_posix())
        assert dash_sources == ["src/dashboard.py"]

    def test_shell_landmarks_present(self, dashboard):
        tree = dashboard.app.layout
        tags = [type(c).__name__ for c in _walk(tree)]
        assert "Header" in tags
        assert "Nav" in tags
        assert "Main" in tags

    def test_skip_link_targets_main(self, dashboard):
        links = [c for c in _walk(dashboard.app.layout) if type(c).__name__ == "A"]
        assert any(getattr(c, "href", None) == "#shell-main" for c in links)

    def test_legacy_components_retained_in_layout_when_routing(self, dashboard):
        ids = _ids(dashboard.app.layout)
        for required in [
            "main-tabs",
            "tab-content",
            "date-range-picker",
            "account-filter",
            "starting-balance",
            "ending-balance",
            "total-transactions",
            "new-subcat-modal",
            "new-cat-modal",
            "recat-modal",
            "global-recat-feedback",
            "user-categories-store",
            "shell-page-content",
            "legacy-page",
        ]:
            assert required in ids, required

    def test_existing_callbacks_preserved(self, dashboard):
        keys = set(dashboard.app.callback_map.keys())
        for key in [
            "tab-content.children",
            "starting-balance.children",
            "waterfall-preset-buttons.children",
            "filtered-transactions-table.children",
        ]:
            assert any(key in k for k in keys), key
        # Baseline before this change: 21 callback entries.
        assert len(keys) >= 21

    def test_legacy_tab_seam_unchanged(self, dashboard):
        tabs = [c for c in _walk(dashboard.app.layout) if type(c).__name__ == "Tabs"]
        assert tabs and tabs[0].id == "main-tabs"
        tab_ids = [t.tab_id for t in tabs[0].children]
        assert tab_ids == [
            "analytics",
            "categories",
            "recurring-vendors",
            "review-other",
        ]

    def test_index_serves_shell_without_external_fonts(self, dashboard):
        client = dashboard.app.server.test_client()
        response = client.get("/")
        assert response.status_code == 200
        body = response.get_data(as_text=True)
        assert "fonts.googleapis" not in body
        assert "fonts.gstatic" not in body
        assert "--color-ink" in body  # tokens installed inline
        assert "Traceback" not in body

    def test_layout_endpoint_serialises(self, dashboard):
        client = dashboard.app.server.test_client()
        response = client.get("/_dash-layout")
        assert response.status_code == 200
        layout_json = response.get_data(as_text=True)
        assert "shell-page-content" in layout_json
        assert "Skip to content" in layout_json


# ---------------------------------------------------------------------------
# Tokens, contrast and responsive CSS
# ---------------------------------------------------------------------------


class TestTokens:
    def test_body_text_pairs_meet_aa(self):
        for fg, bg in tokens.BODY_TEXT_PAIRS:
            ratio = tokens.contrast_ratio(tokens.COLORS[fg], tokens.COLORS[bg])
            assert ratio >= 4.5, f"{fg} on {bg} is {ratio:.2f}:1"

    def test_ui_component_pairs_meet_3_to_1(self):
        for fg, bg in tokens.UI_PAIRS:
            ratio = tokens.contrast_ratio(tokens.COLORS[fg], tokens.COLORS[bg])
            assert ratio >= 3.0, f"{fg} on {bg} is {ratio:.2f}:1"

    def test_contrast_ratio_known_values(self):
        assert round(tokens.contrast_ratio("#000000", "#ffffff"), 1) == 21.0

    def test_css_has_focus_ring_at_least_2px(self):
        css = tokens.build_css()
        match = re.search(r":focus-visible\s*\{([^}]*)\}", css)
        assert match, "missing :focus-visible rule"
        width = re.search(r"outline:\s*(\d+)px", match.group(1))
        assert width and int(width.group(1)) >= 2

    def test_css_touch_targets_44px(self):
        css = tokens.build_css()
        assert "min-height: 44px" in css
        assert tokens.MIN_TOUCH_TARGET_PX == 44

    def test_css_is_single_column_at_320(self):
        css = tokens.build_css()
        assert "@media (max-width: 767px)" in css
        assert "max-width: 100%" in css

    def test_css_has_no_external_references(self):
        css = tokens.build_css()
        assert "@import" not in css
        assert "url(http" not in css
        assert "url(//" not in css

    def test_tokens_cover_required_scales(self):
        assert {
            "canvas",
            "surface",
            "ink",
            "muted",
            "line",
            "accent",
            "accent_soft",
            "focus",
        } <= set(tokens.COLORS)
        assert {"radius", "elevation", "space", "type"} <= set(tokens.SCALE)

    def test_css_is_deterministic(self):
        assert tokens.build_css() == tokens.build_css()


# ---------------------------------------------------------------------------
# Render tests (synthetic data only)
# ---------------------------------------------------------------------------


class TestRenderSyntheticPages:
    def test_registered_page_renders_with_callbacks(
        self, monkeypatch, fake_module, dashboard
    ):
        calls = []

        def register(app):
            calls.append(app)

        spec = PageSpec(
            id="gamma",
            title="Gamma",
            path="/gamma",
            nav_order=4,
            layout_fn=_layout_fn("Gamma"),
            register_callbacks_fn=register,
        )
        fake_module("tests_fake_page_c", spec)
        monkeypatch.setattr(registry, "PAGE_MODULES", ["tests_fake_page_c"])
        reg = build_registry()
        content, _, _ = routing.route_outputs(reg, "/gamma")
        assert "Gamma" in str(content)

        shell.register_pages_callbacks(dashboard.app, reg)
        assert calls == [dashboard.app]

    def test_legacy_analytics_tab_renders_synthetic(self, dashboard):
        data = _synthetic_transactions()
        assert dashboard.create_analytics_tab(data) is not None

    def test_legacy_categories_tab_renders_synthetic(self, dashboard):
        assert dashboard.create_categories_tab(_synthetic_transactions()) is not None

    def test_legacy_recurring_tab_renders_synthetic(self, dashboard):
        assert (
            dashboard.create_recurring_vendors_tab(_synthetic_transactions())
            is not None
        )

    def test_legacy_review_tab_renders_synthetic(self, dashboard):
        assert (
            dashboard.create_review_uncategorized_tab(_synthetic_transactions())
            is not None
        )

    def test_page_titles_are_headings(self):
        page = _layout_fn("Gamma")()
        assert type(page.children[0]).__name__ == "H1"


# ---------------------------------------------------------------------------
# Baseline integration
# ---------------------------------------------------------------------------


def test_default_registry_routes_overview_spending_and_bills(monkeypatch):
    monkeypatch.setattr(
        dashboard_module.FinancialDashboard, "load_data", lambda self: None
    )
    dashboard = dashboard_module.FinancialDashboard()
    pages = build_registry(dashboard=dashboard)

    assert routing.resolve_route(pages, "/").spec.id == "overview"
    assert routing.resolve_route(pages, "/analytics").kind == "legacy"
    assert {path for _, _, path in routing.nav_items(pages)} == {
        "/overview",
        "/spending",
        "/recurring",
        "/card-payments",
        "/analytics",
    }
    assert "No account activity found yet" in str(routing.route_outputs(pages, "/")[0])
    assert dashboard.app.server.test_client().get("/_dash-layout").status_code == 200


def test_baseline_integration_shell_pages_and_legacy_render(
    monkeypatch, fake_module, dashboard
):
    """Shell, a registered page and all legacy tabs render with synthetic data."""
    fake_module(
        "tests_fake_page_d", _spec("delta", "/delta", nav_order=6, title="Delta")
    )
    monkeypatch.setattr(registry, "PAGE_MODULES", ["tests_fake_page_d"])
    dashboard.categorized_data = _synthetic_transactions()
    dashboard.app.layout = shell.build_shell(
        dashboard._legacy_layout(), build_registry()
    )
    client = dashboard.app.server.test_client()
    assert client.get("/_dash-layout").status_code == 200
    assert client.get("/").status_code == 200
    filtered = dashboard._apply_filters("all", None, None)
    for render in (
        dashboard.create_analytics_tab,
        dashboard.create_categories_tab,
        dashboard.create_recurring_vendors_tab,
        dashboard.create_review_uncategorized_tab,
    ):
        assert render(filtered) is not None
    content, _, _ = routing.route_outputs(build_registry(), "/delta")
    assert "Delta" in str(content)


# ---------------------------------------------------------------------------
# Navigation semantics (client-side links, aria-current)
# ---------------------------------------------------------------------------


class TestNavSemantics:
    def test_nav_links_are_client_side_links_without_reload(self, dashboard):
        nav = [c for c in _walk(dashboard.app.layout) if getattr(c, "id", None)]
        nav = [c for c in nav if str(c.id).startswith("shell-nav-")]
        assert nav
        for link in nav:
            assert type(link).__name__ == "Link"
            assert link.refresh is False

    def test_aria_sync_clientside_callback_registered(self, dashboard):
        keys = set(dashboard.app.callback_map.keys())
        assert any(shell.ARIA_SYNC_ID in k for k in keys)

    def test_aria_sync_js_targets_shell_nav_and_page(self):
        assert "aria-current" in shell.ARIA_SYNC_JS
        assert "'page'" in shell.ARIA_SYNC_JS
        assert ".shell-nav a" in shell.ARIA_SYNC_JS
