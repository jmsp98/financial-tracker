"""Page registry: the single integration seam for dashboard pages.

To add a page, create its module under ``src/dashboard_ui/pages/`` exporting a
``PAGE`` descriptor, then add its module path to ``PAGE_MODULES`` (integration
owner only). The shell and this file need no other edits.

``register_page(registry, spec)`` adds a ``PageSpec`` to a ``PageRegistry``.
Duplicate ids and duplicate paths are rejected, as is the reserved root path
``/`` and ``/analytics`` which the shell manages directly.

``PageSpec`` fields:
  id                    unique string id
  title                 page heading (rendered as h1 by the shell)
  path                  URL path starting with "/", unique
  layout_fn             callable() -> Dash component tree
  register_callbacks_fn callable(app) -> None, registers the page's callbacks
  nav_order             int, lower sorts first in the navigation
"""

import importlib
from dataclasses import dataclass
from typing import Callable, Dict, Iterable, List, Optional

RESERVED_PATHS = frozenset({"/", "/analytics"})
RESERVED_IDS = frozenset({"legacy"})  # id of the shell's legacy nav entry

# Explicit list of page module paths. Integration owner only.
PAGE_MODULES: List[str] = [
    "src.dashboard_ui.pages.overview",
    "src.dashboard_ui.pages.spending",
    "src.dashboard_ui.pages.bills",
    "src.dashboard_ui.pages.card_payments",
]


class DuplicatePageError(ValueError):
    """Raised when a page id or path is already registered."""


@dataclass(frozen=True)
class PageSpec:
    id: str
    title: str
    path: str
    layout_fn: Callable[[], object]
    register_callbacks_fn: Optional[Callable[[object], None]] = None
    nav_order: int = 0


class PageRegistry:
    """Ordered collection of registered pages with unique ids and paths."""

    def __init__(self) -> None:
        self._by_id: Dict[str, PageSpec] = {}
        self._by_path: Dict[str, PageSpec] = {}

    @property
    def pages(self) -> List[PageSpec]:
        return sorted(self._by_id.values(), key=lambda p: (p.nav_order, p.id))

    def get(self, page_id: str) -> PageSpec:
        return self._by_id[page_id]

    def by_path(self, path: str) -> Optional[PageSpec]:
        return self._by_path.get(path)

    def add(self, spec: PageSpec) -> None:
        if not isinstance(spec.path, str) or not spec.path.startswith("/"):
            raise ValueError(f"page path must start with '/': {spec.path!r}")
        if spec.path in RESERVED_PATHS:
            raise DuplicatePageError(f"path {spec.path!r} is reserved by the shell")
        if spec.id in RESERVED_IDS:
            raise DuplicatePageError(f"page id {spec.id!r} is reserved by the shell")
        if spec.id in self._by_id:
            raise DuplicatePageError(f"duplicate page id {spec.id!r}")
        if spec.path in self._by_path:
            raise DuplicatePageError(f"duplicate page path {spec.path!r}")
        self._by_id[spec.id] = spec
        self._by_path[spec.path] = spec


def register_page(registry: PageRegistry, spec: PageSpec) -> PageSpec:
    """Register a page descriptor. Raises DuplicatePageError on id or path clash."""
    registry.add(spec)
    return spec


def load_page_specs(module_paths: Iterable[str], *, dashboard=None) -> List[PageSpec]:
    """Import each page module and return its ``PAGE`` descriptor."""
    specs = []
    for module_path in module_paths:
        module = importlib.import_module(module_path)
        spec = getattr(module, "PAGE", None)
        if not isinstance(spec, PageSpec):
            raise TypeError(f"{module_path} must export PAGE = PageSpec(...)")
        if dashboard is not None and hasattr(module, "bind_dashboard"):
            spec = module.bind_dashboard(dashboard)
        specs.append(spec)
    return specs


def build_registry(
    module_paths: Optional[Iterable[str]] = None, *, dashboard=None
) -> PageRegistry:
    """Build a registry from ``PAGE_MODULES`` (or an explicit list in tests)."""
    if module_paths is None:
        module_paths = PAGE_MODULES
    reg = PageRegistry()
    for spec in load_page_specs(module_paths, dashboard=dashboard):
        register_page(reg, spec)
    return reg
