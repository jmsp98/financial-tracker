"""Shared design tokens for the dashboard shell.

Single source of truth for colour, type scale, spacing, radius and elevation.
The palette follows the "Calm overview" prototype in plans/dashboard-prototype.html:
muted light canvas, white surfaces, deep ink text, one green accent.

Everything is generated in-process as a string (no files, no external fonts),
so the CSS is identical regardless of the working directory.

Pages must consume these tokens (``var(--color-*)`` etc.) rather than
hard-coding colours. Page-only styles belong in the page module.
"""

from typing import Dict, Tuple

# Colour tokens (hex). Keys are used to build CSS custom properties.
COLORS: Dict[str, str] = {
    "canvas": "#f5f6f0",
    "surface": "#ffffff",
    "ink": "#202b27",
    "muted": "#66746d",
    "line": "#e4e9e1",
    "accent": "#286f54",       # the one accent: green
    "accent_soft": "#d8e9ae",  # highlight background for active/badges
    "focus": "#286f54",        # focus ring colour
    "danger": "#a33a2b",
    "warn": "#7a5a00",
}

# Non-colour scales.
SCALE: Dict[str, Dict[str, str]] = {
    "type": {
        "xs": "0.8125rem",
        "sm": "0.9375rem",
        "base": "1rem",
        "lg": "1.25rem",
        "xl": "1.75rem",
        "display": "2.25rem",
    },
    "space": {
        "1": "4px",
        "2": "8px",
        "3": "12px",
        "4": "16px",
        "5": "24px",
        "6": "32px",
    },
    "radius": {
        "sm": "8px",
        "md": "12px",
        "pill": "999px",
    },
    "elevation": {
        "card": "0 1px 2px rgba(32, 43, 39, 0.06)",
        "raised": "0 4px 12px rgba(32, 43, 39, 0.08)",
    },
}

MIN_TOUCH_TARGET_PX = 44
FOCUS_RING_PX = 3
FONT_STACK = (
    "Inter, ui-sans-serif, -apple-system, BlinkMacSystemFont, "
    "'Segoe UI', Roboto, sans-serif"
)
HEADING_STACK = "ui-serif, Georgia, 'Times New Roman', serif"

# (foreground, background) pairs used for body text: each must be >= 4.5:1.
BODY_TEXT_PAIRS: Tuple[Tuple[str, str], ...] = (
    ("ink", "canvas"),
    ("ink", "surface"),
    ("muted", "canvas"),
    ("muted", "surface"),
    ("accent", "surface"),
    ("accent", "accent_soft"),
    ("ink", "accent_soft"),
    ("danger", "surface"),
    ("warn", "surface"),
)

# (foreground, background) pairs for UI components and focus: each must be >= 3:1.
UI_PAIRS: Tuple[Tuple[str, str], ...] = (
    ("focus", "canvas"),
    ("focus", "surface"),
    ("accent", "surface"),
)


def _hex_to_rgb(value: str) -> Tuple[float, float, float]:
    value = value.lstrip("#")
    if len(value) != 6:
        raise ValueError(f"expected #rrggbb colour, got {value!r}")
    return tuple(int(value[i:i + 2], 16) / 255 for i in (0, 2, 4))  # type: ignore[return-value]


def _relative_luminance(value: str) -> float:
    def channel(c: float) -> float:
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (channel(c) for c in _hex_to_rgb(value))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_ratio(first: str, second: str) -> float:
    """WCAG 2.x contrast ratio between two #rrggbb colours (1..21)."""
    lighter, darker = sorted(
        (_relative_luminance(first), _relative_luminance(second)), reverse=True
    )
    return (lighter + 0.05) / (darker + 0.05)


def _root_vars() -> str:
    lines = [f"  --color-{name.replace('_', '-')}: {value};" for name, value in COLORS.items()]
    for group, values in SCALE.items():
        for key, value in values.items():
            lines.append(f"  --{group}-{key}: {value};")
    lines.append(f"  --font-body: {FONT_STACK};")
    lines.append(f"  --font-heading: {HEADING_STACK};")
    lines.append(f"  --touch-min: {MIN_TOUCH_TARGET_PX}px;")
    return ":root {\n" + "\n".join(lines) + "\n}"


_RULES = """
html { -webkit-text-size-adjust: 100%; }
body {
  background: var(--color-canvas);
  color: var(--color-ink);
  font-family: var(--font-body);
  font-size: var(--type-sm);
  line-height: 1.5;
  margin: 0;
}
.skip-link {
  position: absolute;
  left: var(--space-2);
  top: var(--space-2);
  transform: translateY(-200%);
  background: var(--color-surface);
  color: var(--color-accent);
  padding: var(--space-2) var(--space-3);
  border-radius: var(--radius-sm);
  min-height: 44px;
  z-index: 10000;
}
.skip-link:focus { transform: none; }
.shell-header {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--space-3) var(--space-5);
  padding: var(--space-3) var(--space-5);
  background: var(--color-surface);
  border-bottom: 1px solid var(--color-line);
}
.shell-brand {
  font-family: var(--font-heading);
  font-size: var(--type-lg);
  color: var(--color-ink);
  margin-right: auto;
}
.shell-nav ul {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-1);
  list-style: none;
  margin: 0;
  padding: 0;
}
.shell-nav a {
  display: inline-flex;
  align-items: center;
  min-height: 44px;
  min-width: 44px;
  padding: 0 var(--space-3);
  border-radius: var(--radius-pill);
  color: var(--color-ink);
  text-decoration: none;
  font-weight: 500;
}
.shell-nav a:hover { background: var(--color-accent-soft); }
.shell-nav a.active,
.shell-nav a[aria-current="page"] {
  background: var(--color-accent-soft);
  color: var(--color-ink);
  box-shadow: inset 0 -2px 0 var(--color-accent);
}
.shell-main {
  padding: var(--space-5);
  max-width: 1400px;
  margin: 0 auto;
}
.shell-main h1 {
  font-family: var(--font-heading);
  font-size: var(--type-xl);
  font-weight: 400;
  margin: 0 0 var(--space-4);
}
.shell-main .card {
  border: 1px solid var(--color-line);
  border-radius: var(--radius-md);
  box-shadow: var(--elevation-card);
  background: var(--color-surface);
}
.shell-main .nav-tabs { border-bottom-color: var(--color-line); }
.shell-main .nav-tabs .nav-link { color: var(--color-muted); }
.shell-main .nav-tabs .nav-link.active { color: var(--color-ink); }
.shell-main a { color: var(--color-accent); }
.not-found { padding: var(--space-5) 0; }
:focus-visible {
  outline: 3px solid var(--color-focus);
  outline-offset: 2px;
}
.shell-main button,
.shell-main .btn,
.shell-main input[type="text"],
.shell-main .Select-control,
.shell-main .nav-link,
.shell-header a {
  min-height: 44px;
}
@media (max-width: 767px) {
  .shell-header { padding: var(--space-3) var(--space-4); }
  .shell-main { padding: var(--space-4) var(--space-3); }
  .shell-main .row > [class*="col-"] {
    flex: 0 0 100%;
    max-width: 100%;
  }
  .shell-main .nav-tabs { flex-wrap: wrap; }
  .shell-main .card { margin-bottom: var(--space-3); }
}
@media (prefers-reduced-motion: reduce) {
  * { transition: none !important; animation: none !important; }
}
"""


def build_css() -> str:
    """Return the full shell stylesheet (tokens plus shell rules)."""
    return _root_vars() + "\n" + _RULES
