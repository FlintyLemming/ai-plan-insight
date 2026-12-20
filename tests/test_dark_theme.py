import re
from pathlib import Path

PKG = Path(__file__).resolve().parents[1] / "ai_plan_insight"
INDEX_HTML = PKG / "index.html"
ADMIN_HTML = PKG / "admin.html"

from ai_plan_insight import web


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def dark_block(h: str) -> str:
    start = h.index(':root[data-theme="dark"] {')
    return h[start:h.index("}", start)]


def theme_script(h: str) -> str:
    match = re.search(r"<script>\s*// Theme: .*?</script>", h, re.S)
    assert match is not None, "expected the theme script in <head>"
    return match.group(0)


SHARED_DARK_TOKENS = (
    "color-scheme: dark;",
    "--canvas: #131210;",
    "--surface-card: #1c1b18;",
    "--hairline: #2c2b26;",
    "--ink: #efede6;",
    "--body: #b6b3a9;",
    "--error: #ec5f82;",
)


def test_both_pages_define_the_same_dark_tokens():
    for path in (INDEX_HTML, ADMIN_HTML):
        block = dark_block(read(path))
        for token in SHARED_DARK_TOKENS:
            assert token in block, f"{token} missing from {path.name}"


def test_theme_script_runs_in_head_and_is_shared():
    index, admin = read(INDEX_HTML), read(ADMIN_HTML)
    script = theme_script(index)
    assert script == theme_script(admin)
    assert "ai-plan-insight:theme" in script
    assert "prefers-color-scheme: dark" in script
    # Before first paint: the script sits in <head>, ahead of <body>.
    for h in (index, admin):
        assert h.index("// Theme: ") < h.index("</head>")


def test_both_pages_render_the_theme_toggle():
    for path in (INDEX_HTML, ADMIN_HTML):
        h = read(path)
        assert 'id="theme-toggle"' in h
        for icon in ("system", "light", "dark"):
            assert f'data-icon="{icon}"' in h


def test_admin_ink_tints_are_tokens():
    h = read(ADMIN_HTML)
    # Each light value appears once — in its :root token — and nowhere else.
    assert h.count("#3a3930") == 1
    assert h.count("rgba(38, 37, 30") == 2  # --focus-ring and --backdrop
    assert "var(--ink-hover)" in h
    assert "var(--focus-ring)" in h
    assert "var(--backdrop)" in h


def test_series_tokens_match_the_server_palette():
    h = read(INDEX_HTML)
    light = h[h.index(":root {"):h.index(':root[data-theme="dark"]')]
    for slot, hex_ in enumerate(web.USAGE_PALETTE, start=1):
        assert f"--series-{slot}: {hex_};" in light
    assert f"--series-other: {web.USAGE_OTHER_COLOR};" in light
    dark = dark_block(h)
    for slot in range(1, len(web.USAGE_PALETTE) + 1):
        assert f"--series-{slot}: #" in dark
    assert "--series-other: #" in dark
    assert "--chart-dim: #" in dark


def test_chart_colors_go_through_series_tokens():
    h = read(INDEX_HTML)
    assert "function seriesColor(hex)" in h
    assert "#usage-svg rect[data-model] { fill: var(--seg); }" in h
    assert "fill: var(--chart-dim);" in h
    assert "USAGE_COLORS.slice(0, 6).map(seriesColor)" in h
    # var() does not resolve in SVG presentation attributes.
    assert 'stroke="${model.color}"' not in h
    assert 'fill="${model.color}"' not in h
    assert "setAttribute('fill', model.color)" not in h


def _contrast_ratio(fg: str, bg: str) -> float:
    def lum(hex_):
        rgb = [int(hex_.lstrip("#")[i:i + 2], 16) / 255.0 for i in (0, 2, 4)]
        lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
        return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]
    l1, l2 = sorted((lum(fg), lum(bg)), reverse=True)
    return (l1 + 0.05) / (l2 + 0.05)


def test_redrawn_palette_is_synced_distinct_and_legible():
    h = read(INDEX_HTML)
    # JS USAGE_COLORS / USAGE_OTHER_COLOR mirror the server palette verbatim.
    js_palette = ", ".join(f"'{c}'" for c in web.USAGE_PALETTE)
    assert f"const USAGE_COLORS = [{js_palette}];" in h
    assert f"const USAGE_OTHER_COLOR = '{web.USAGE_OTHER_COLOR}';" in h
    # Eight unique series colors plus a unique "其他" color on each theme.
    assert len(set(web.USAGE_PALETTE)) == len(web.USAGE_PALETTE) == 8
    assert web.USAGE_OTHER_COLOR not in web.USAGE_PALETTE
    dark = dark_block(h)
    dark_palette = re.findall(r"--series-\d+: (#[0-9a-fA-F]{6});", dark)
    assert len(dark_palette) == 8 and len(set(dark_palette)) == 8
    dark_other = re.search(r"--series-other: (#[0-9a-fA-F]{6});", dark)
    assert dark_other is not None and dark_other.group(1) not in dark_palette
    # Every bar color clears 3:1 against its own card surface.
    for hex_ in web.USAGE_PALETTE + [web.USAGE_OTHER_COLOR]:
        assert _contrast_ratio(hex_, "#ffffff") >= 3.0, f"{hex_} too faint on white"
    for hex_ in dark_palette + [dark_other.group(1)]:
        assert _contrast_ratio(hex_, "#1c1b18") >= 3.0, f"{hex_} too faint on dark card"
