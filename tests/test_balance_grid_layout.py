from pathlib import Path


INDEX_HTML = Path(__file__).resolve().parents[1] / "ai_plan_insight" / "index.html"
ADMIN_HTML = Path(__file__).resolve().parents[1] / "ai_plan_insight" / "admin.html"

SHELL_MAX = "--shell-max: calc(1528px + 2 * var(--gutter));"
SHELL_MAX_CONSUMED = "max-width: var(--shell-max);"


def test_balance_grid_fills_the_page_column_without_narrow_overflow():
    html = INDEX_HTML.read_text(encoding="utf-8")
    base_grid = html[html.index("  .grid {"):html.index("  .card {")]
    assert "  @media (min-width: 388px)" in html
    fixed_track_media = html[
        html.index("  @media (min-width: 388px)"):
        html.index("  @media (min-width: 640px)")
    ]

    assert "--balance-card-width: 364px;" in base_grid
    assert "--balance-grid-gap: 1rem;" in base_grid
    # Narrow viewports stay a single column.
    assert "grid-template-columns: minmax(0, 1fr);" in base_grid
    assert "gap: var(--balance-grid-gap);" in base_grid
    assert "width: 100%;" in base_grid
    # From 388px up the cards split the page column into equal tracks, so the
    # grid's left AND right edge match the nav/footer/usage panels.
    assert (
        "repeat(auto-fit, minmax(min(var(--balance-card-width), 100%), 1fr))"
    ) in fixed_track_media
    # No right-hand gutter: neither the four-column cap nor left alignment.
    assert "max-width: calc(" not in base_grid
    assert "justify-content: start;" not in base_grid
    assert "minmax(280px, 1fr)" not in base_grid


def test_page_column_is_a_fixed_1528px_on_both_pages():
    index_html = INDEX_HTML.read_text(encoding="utf-8")
    admin_html = ADMIN_HTML.read_text(encoding="utf-8")

    # Structural, not literal: the column may only ever be declared once per
    # page, so no breakpoint can re-declare it (any @media override makes this
    # count 2) and no hand-written value such as `--shell-max: 1600px` can
    # silently replace the shared column.
    assert index_html.count("--shell-max:") == 1
    assert admin_html.count("--shell-max:") == 1
    assert index_html.count(SHELL_MAX) == 1
    assert admin_html.count(SHELL_MAX) == 1
    # The declaration is worthless unless .shell actually consumes it; a
    # hard-coded `max-width: 1280px` would otherwise keep both pages green
    # while making them different widths again.
    assert index_html.count(SHELL_MAX_CONSUMED) == 1
    assert admin_html.count(SHELL_MAX_CONSUMED) == 1
    for html in (index_html, admin_html):
        shell_block = html.split("  .shell {", 1)[1].split("}", 1)[0]
        assert SHELL_MAX_CONSUMED in shell_block
    # Second line of defence: none of the old snapped-column or narrower values may return.
    assert "--shell-max: 100%" not in index_html
    assert "--shell-max: calc(1200px" not in index_html
    assert "--shell-max: calc(1200px" not in admin_html
    assert "--shell-max: calc(2 * 364px" not in index_html
    assert "--shell-max: calc(3 * 364px" not in index_html
    assert "--shell-max: calc(4 * 364px" not in index_html
