from html.parser import HTMLParser
import json
from pathlib import Path
import re
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from config_fixtures import seed_config

from ai_plan_insight import web

ADMIN_HTML = Path(__file__).resolve().parents[1] / "ai_plan_insight" / "admin.html"
NODE = shutil.which("node")

ALL_SECTION_IDS = (
    "instances-panel",
    "usage-sources-panel",
    "aliases-panel",
    "prices-panel",
    "push-auth-panel",
    "display-settings-panel",
    "password-panel",
    "io-panel",
)

NAV_BADGE_IDS = (
    "nav-badge-instances",
    "nav-badge-usage-sources",
    "nav-badge-aliases",
    "nav-badge-prices",
)

NAV_DIRTY_SECTION_IDS = (
    ("usage-sources-panel", "nav-dirty-usage-sources"),
    ("aliases-panel", "nav-dirty-aliases"),
    ("prices-panel", "nav-dirty-prices"),
    ("push-auth-panel", "nav-dirty-push-auth"),
    ("display-settings-panel", "nav-dirty-display-settings"),
)


class _AdminStructureParser(HTMLParser):
    """Extract section elements, #section-nav links/dots, and subpanel elements."""

    def __init__(self) -> None:
        super().__init__()
        self.sections: list[dict[str, object]] = []
        self.nav_links: list[dict[str, object]] = []
        self.nav_dirty_dots: list[dict[str, object]] = []
        self.elements_by_id: dict[str, dict[str, object]] = {}
        self._nav_depth = 0
        self._current_link: dict[str, object] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        classes = set((attr_map.get("class") or "").split())
        elem_id = attr_map.get("id")
        if elem_id:
            self.elements_by_id[elem_id] = {
                "tag": tag,
                "attrs": attr_map,
                "classes": classes,
                "hidden": "hidden" in attr_map,
            }
        if tag == "nav" and elem_id == "section-nav":
            self._nav_depth = 1
        elif self._nav_depth > 0:
            self._nav_depth += 1
            if tag == "a" and (attr_map.get("href") or "").startswith("#"):
                self._current_link = {
                    "href": attr_map.get("href"),
                    "classes": classes,
                    "aria-current": attr_map.get("aria-current"),
                    "dirty_dots": [],
                }
                self.nav_links.append(self._current_link)
            elif tag == "span" and "nav-dirty-dot" in classes:
                dot = {
                    "id": elem_id,
                    "hidden": "hidden" in attr_map,
                    "link_href": self._current_link["href"] if self._current_link else None,
                }
                self.nav_dirty_dots.append(dot)
                if self._current_link is not None:
                    self._current_link["dirty_dots"].append(dot)
        if tag == "section" and "section" in classes:
            self.sections.append({
                "id": elem_id,
                "data-section": attr_map.get("data-section"),
                "classes": classes,
                "hidden": "hidden" in attr_map,
            })

    def handle_endtag(self, tag: str) -> None:
        if self._nav_depth > 0:
            if tag == "a" and self._current_link is not None:
                self._current_link = None
            self._nav_depth -= 1


def _parse_admin_structure() -> _AdminStructureParser:
    parser = _AdminStructureParser()
    parser.feed(read_admin())
    return parser


ADMIN_NAV_JS_RUNNER = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));

function makeClassList(initial = []) {
  const set = new Set(initial);
  return {
    add(...names) { names.forEach(n => set.add(n)); },
    remove(...names) { names.forEach(n => set.delete(n)); },
    contains(name) { return set.has(name); },
    toggle(name, force) {
      if (force === undefined) {
        if (set.has(name)) { set.delete(name); return false; }
        set.add(name); return true;
      }
      if (force) set.add(name); else set.delete(name);
      return !!force;
    },
    toArray() { return Array.from(set); },
  };
}

const elements = new Map();
function makeElement(id, opts = {}) {
  const el = {
    id: id || '',
    hidden: !!opts.hidden,
    value: '',
    checked: false,
    textContent: '',
    innerHTML: '',
    style: Object.assign({}, opts.style || {}),
    dataset: {},
    attributes: Object.assign({}, opts.attributes || {}),
    listeners: {},
    classList: makeClassList(opts.classes || []),
    offsetParent: opts.offsetParent === undefined ? {} : opts.offsetParent,
    offsetLeft: opts.offsetLeft || 0,
    offsetWidth: opts.offsetWidth || 80,
    clientWidth: opts.clientWidth || 1000,
    scrollWidth: opts.scrollWidth || 1000,
    scrollCalls: [],
    addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); },
    dispatch(type, event) {
      const ev = Object.assign({ defaultPrevented: false, preventDefault() { this.defaultPrevented = true; } }, event || {});
      (this.listeners[type] || []).forEach(fn => fn(ev));
      return ev;
    },
    setAttribute(name, value) { this.attributes[name] = String(value); },
    getAttribute(name) { return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null; },
    removeAttribute(name) { delete this.attributes[name]; },
    querySelectorAll() { return []; },
    querySelector() { return null; },
    closest() { return null; },
    focus() {},
    scrollTo(arg) { this.scrollCalls.push(arg); },
    getBoundingClientRect() { return Object.assign({ top: 120, bottom: 500, left: 0, right: 800 }, opts.rect || {}); },
  };
  if (id) elements.set(id, el);
  return el;
}

function getOrCreate(id) {
  if (!elements.has(id)) makeElement(id);
  return elements.get(id);
}

const sectionIds = input.sectionIds;
sectionIds.forEach((id, idx) => {
  makeElement(id, { hidden: idx !== 0, classes: ['section'], attributes: { 'data-section': id } });
});

const dirtyBySection = {
  'usage-sources-panel': 'nav-dirty-usage-sources',
  'aliases-panel': 'nav-dirty-aliases',
  'prices-panel': 'nav-dirty-prices',
  'push-auth-panel': 'nav-dirty-push-auth',
  'display-settings-panel': 'nav-dirty-display-settings',
};

const navLinks = sectionIds.map((id, idx) => {
  const dotId = dirtyBySection[id] || null;
  const dot = dotId ? makeElement(dotId, { hidden: true, classes: ['nav-dirty-dot'] }) : null;
  const link = makeElement(null, {
    classes: idx === 0 ? ['active'] : [],
    attributes: idx === 0 ? { href: '#' + id, 'aria-current': 'page' } : { href: '#' + id },
    offsetLeft: idx * 100,
    offsetWidth: 90,
  });
  link.querySelector = (sel) => (sel === '.nav-dirty-dot' ? dot : null);
  return link;
});

const sectionNav = makeElement('section-nav', {
  clientWidth: input.navClientWidth || 1000,
  scrollWidth: input.navScrollWidth || 1000,
});
sectionNav.querySelectorAll = (sel) => (sel === 'a[href^="#"]' ? navLinks : []);
sectionNav.querySelector = (sel) => (
  sel === 'a.active' ? (navLinks.find(l => l.classList.contains('active')) || null) : null
);

const adminSections = makeElement(null, {
  rect: { top: input.sectionsTop !== undefined ? input.sectionsTop : 120 },
});

const adminView = makeElement('admin-view', { style: { display: 'block' } });
makeElement('login-view', { style: { display: 'none' } });

const storageMap = new Map(Object.entries(input.storage || {}));
const localStorage = {
  getItem(k) { return storageMap.has(k) ? storageMap.get(k) : null; },
  setItem(k, v) { storageMap.set(k, String(v)); },
  removeItem(k) { storageMap.delete(k); },
};

const location = { hash: input.hash || '' };
const historyCalls = [];
const history = {
  pushState(state, title, url) {
    historyCalls.push({ method: 'pushState', state, url });
    if (typeof url === 'string' && url.startsWith('#')) location.hash = url;
  },
  replaceState(state, title, url) {
    historyCalls.push({ method: 'replaceState', state, url });
    if (typeof url === 'string' && url.startsWith('#')) location.hash = url;
  },
};

const windowScrollCalls = [];
const windowListeners = {};
const windowObj = {
  scrollY: input.scrollY || 0,
  addEventListener(type, fn) { (windowListeners[type] ||= []).push(fn); },
  dispatch(type, event) { (windowListeners[type] || []).forEach(fn => fn(event || {})); },
  scrollTo(arg) { windowScrollCalls.push(arg); },
};

const documentObj = {
  documentElement: {},
  getElementById: getOrCreate,
  querySelector(sel) {
    if (sel === '.admin-sections') return adminSections;
    const m = /^#section-nav a\[href="#([^"]+)"\]$/.exec(sel);
    if (m) return navLinks.find(l => l.getAttribute('href') === '#' + m[1]) || null;
    return null;
  },
  querySelectorAll(sel) {
    if (sel === '#section-nav a[href^="#"]') return navLinks;
    return [];
  },
  addEventListener() {},
};

const context = vm.createContext({
  document: documentObj,
  window: windowObj,
  location,
  history,
  localStorage,
  getComputedStyle() {
    return {
      getPropertyValue(prop) {
        if (prop === '--nav-h') return '56px';
        if (prop === '--subnav-h') return input.subnavH || '0px';
        return '';
      },
    };
  },
  fetch() { return new Promise(() => {}); },
  setTimeout() { return 1; },
  clearTimeout() {},
  setInterval() { return 1; },
  clearInterval() {},
  URLSearchParams,
  console,
  __state: {
    elements, navLinks, sectionNav, adminView, storageMap,
    location, historyCalls, windowScrollCalls, windowObj,
  },
});

vm.runInContext(input.script, context);
const result = vm.runInContext(input.expression, context);
process.stdout.write(JSON.stringify(result));
"""


def _run_admin_js(expression: str, **overrides):
    source = read_admin()
    script = re.findall(r"<script>([\s\S]*?)</script>", source)[-1]
    payload = {
        "script": script,
        "expression": expression,
        "sectionIds": list(ALL_SECTION_IDS),
        **overrides,
    }
    proc = subprocess.run(
        [NODE, "-e", ADMIN_NAV_JS_RUNNER],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    return json.loads(proc.stdout)


def read_admin() -> str:
    return ADMIN_HTML.read_text(encoding="utf-8")


@pytest.fixture
def client(tmp_path):
    db = seed_config(tmp_path / "usage.db")
    web._config_path = str(tmp_path / "config.json")
    web._usage_db_path = db
    web._v2_manager = None
    web._config_service = None
    with TestClient(web.app) as c:
        yield c
    web._v2_manager = None
    web._config_service = None


class TestRoute:
    def test_admin_page_is_served_without_login(self, client):
        resp = client.get("/admin")
        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]

    def test_admin_page_ships_no_config_data(self, client):
        # The shell must be data-free: everything comes from protected APIs.
        body = client.get("/admin").text
        assert "push_auth_secret\":" not in body
        assert "api_key\":" not in body


class TestShell:
    def test_login_and_admin_views_exist(self):
        h = read_admin()
        assert 'id="login-view"' in h
        assert 'id="admin-view"' in h
        assert 'id="password-input"' in h

    def test_password_not_configured_guidance(self):
        h = read_admin()
        assert "ADMIN_PASSWORD" in h
        assert "未设置管理密码" in h

    def test_banner_container_and_dismiss(self):
        h = read_admin()
        assert 'id="banners"' in h
        assert "/api/notices/migration/dismiss" in h
        assert "配置以数据库为准" in h

    def test_uses_the_dashboard_palette(self):
        h = read_admin()
        dashboard = INDEX_HTML.read_text(encoding="utf-8")
        for token in (
            "--canvas: #f7f7f4;",
            "--surface-card: #ffffff;",
            "--hairline: #e6e5e0;",
            "--ink: #26251e;",
            "--primary: #f54e00;",
        ):
            assert token in h
            assert token in dashboard


class TestInstancesSection:
    def test_table_headers(self):
        h = read_admin()
        for header in ["标签", "类型", "模式", "排序", "状态", "操作"]:
            assert header in h

    def test_calls_the_instance_endpoints(self):
        h = read_admin()
        assert "/api/admin/instances" in h
        assert "/api/admin/provider-types" in h
        assert "/api/admin/instances/${" in h

    def test_instance_id_is_locked_when_editing(self):
        h = read_admin()
        assert "改名请删除后重建" in h

    def test_secret_reveal_uses_the_secrets_endpoint(self):
        h = read_admin()
        assert "/secrets" in h

    def test_test_connection_button_present(self):
        h = read_admin()
        assert "测试连接" in h
        assert "/api/admin/instances/test" in h

    def test_disabled_rows_are_dimmed(self):
        h = read_admin()
        assert "row-disabled" in h

    def test_invalid_rows_are_highlighted(self):
        h = read_admin()
        assert "row-error" in h


INDEX_HTML = Path(__file__).resolve().parents[1] / "ai_plan_insight" / "index.html"


def read_index() -> str:
    return INDEX_HTML.read_text(encoding="utf-8")


class TestUsageSourcesSection:
    def test_panel_present_between_instances_and_aliases(self):
        h = read_admin()
        assert 'id="usage-sources-panel"' in h
        assert "用量上报机器" in h
        assert h.index('id="instances-panel"') < h.index('id="usage-sources-panel"') < h.index('id="aliases-panel"')

    def test_table_headers_and_detail_drawer(self):
        h = read_admin()
        for header in ("机器", "状态", "推送认证", "最后上报", "近 30 天 / 累计 Token", "数据范围", "操作"):
            assert header in h
        assert "source-detail-row" in h
        assert "最近上报 IP" in h
        assert "历史冻结边界" in h
        assert "常用模型" in h

    def test_calls_usage_sources_and_stale_endpoints(self):
        h = read_admin()
        assert "/api/admin/usage-sources" in h
        assert "/dismiss-stale" in h
        assert "/restore-stale" in h
        assert "loadUsageSources()" in h
        assert 'id="usage-sources-refresh-btn"' in h

    def test_detail_drawer_has_machine_display_name_editor(self):
        h = read_admin()
        assert 'data-source-label="${esc(s.source_id)}"' in h
        assert 'value="${esc(s.label)}" placeholder="留空使用机器 ID"' in h
        assert "/api/admin/usage-sources/label" in h

    def test_hide_filter_controls_and_endpoints(self):
        h = read_admin()
        assert 'id="usage-sources-toolbar"' in h
        assert 'data-source-filter="active"' in h
        assert 'data-source-filter="hidden"' in h
        assert 'id="usage-sources-filter-empty"' in h
        assert 'id="usage-sources-notice"' in h
        assert "data-source-hide" in h
        assert "data-source-unhide" in h
        assert "/hide" in h
        assert "/unhide" in h
        assert "setUsageSourceHidden" in h
        assert "取消隐藏" in h
        assert "所有设备均已隐藏" in h


class TestAliasesSection:
    def test_editor_present(self):
        h = read_admin()
        assert 'id="aliases-panel"' in h
        assert "模型别名" in h
        assert "/api/admin/aliases" in h
        assert "展示名" in h


class TestPricesSection:
    def test_panel_present_after_the_aliases_panel(self):
        h = read_admin()
        assert 'id="prices-panel"' in h
        assert "模型价格" in h
        assert h.index('id="aliases-panel"') < h.index('id="prices-panel"')

    def test_table_headers(self):
        h = read_admin()
        for header in ("模型 ID", "近 90 天 Token", "输入", "输出", "缓存读取", "缓存写入"):
            assert header in h

    def test_explains_the_source_and_the_unit(self):
        h = read_admin()
        assert "USD / 百万 Token" in h
        assert "models.dev" in h

    def test_calls_both_price_endpoints(self):
        h = read_admin()
        assert "/api/admin/model-prices" in h
        assert "function savePrices" in h
        assert "loadPrices()" in h

    def test_price_inputs_are_nonnegative_numbers(self):
        assert 'type="number" min="0" step="any"' in read_admin()

    def test_clear_button_present(self):
        assert "data-price-clear" in read_admin()

    def test_empty_and_not_ready_states(self):
        h = read_admin()
        assert "近 90 天内没有缺少价格的模型" in h
        assert "价格数据尚未就绪，请稍后刷新" in h

    def test_filter_pills_search_hide_and_truncation(self):
        h = read_admin()
        for filt in ("pending", "configured", "all", "hidden"):
            assert f'data-price-filter="{filt}"' in h
        assert 'id="price-search"' in h
        assert "const PRICE_PAGE_SIZE = 8;" in h
        assert 'id="prices-more-btn"' in h
        assert "/api/admin/model-prices/hidden" in h
        assert "data-price-hide" in h
        assert "data-price-unhide" in h
        # Saving collects from the full in-memory draft, not visible DOM rows.
        assert "PRICE_DRAFT" in h


class TestSectionNavigation:
    def test_only_instances_panel_is_visible_initially_without_top_level_accordions(self):
        h = read_admin()
        parsed = _parse_admin_structure()

        # All 8 sections exist in exact DOM order with matching data-section attributes.
        assert [s["id"] for s in parsed.sections] == list(ALL_SECTION_IDS)
        assert [s["data-section"] for s in parsed.sections] == list(ALL_SECTION_IDS)

        # Single-section initial state: only instances-panel is visible; all other 7 are hidden.
        visible_ids = [s["id"] for s in parsed.sections if not s["hidden"]]
        hidden_ids = [s["id"] for s in parsed.sections if s["hidden"]]
        assert visible_ids == ["instances-panel"]
        assert hidden_ids == list(ALL_SECTION_IDS[1:])

        # Top-level stacked accordion controls and legacy multi-open state are removed
        # (while .subpanel-toggle / .subpanel-collapse remain valid for #agent-release-settings).
        for section in parsed.sections:
            assert "is-open" not in section["classes"]
        assert 'id="toggle-all-sections-btn"' not in h
        assert re.search(r"(?<![-\w])panel-toggle(?![-\w])", h) is None
        assert re.search(r"(?<![-\w])panel-collapse(?![-\w])", h) is None
        assert "ai-plan-insight:admin-open-sections" not in h
        assert "DEFAULT_OPEN_SECTIONS" not in h

    def test_sidebar_nav_links_badges_dirty_dots_and_persistence_hooks(self):
        h = read_admin()
        parsed = _parse_admin_structure()

        # Sidebar links match all 8 sections in order; only instances-panel starts active/current.
        assert [link["href"] for link in parsed.nav_links] == [f"#{sid}" for sid in ALL_SECTION_IDS]
        active_links = [link["href"] for link in parsed.nav_links if "active" in link["classes"]]
        current_links = [link["href"] for link in parsed.nav_links if link["aria-current"] == "page"]
        assert active_links == ["#instances-panel"]
        assert current_links == ["#instances-panel"]

        # All 4 count badges remain intact.
        for badge_id in NAV_BADGE_IDS:
            assert badge_id in parsed.elements_by_id

        # Sidebar dirty dots exist on all 5 editable sections and start hidden.
        assert [(d["link_href"], d["id"]) for d in parsed.nav_dirty_dots] == [
            (f"#{sid}", dot_id) for sid, dot_id in NAV_DIRTY_SECTION_IDS
        ]
        assert all(d["hidden"] for d in parsed.nav_dirty_dots)

        # State persistence, hash/history routing, and dirty indicator hooks are wired.
        assert "ai-plan-insight:admin-active-section" in h
        assert "DEFAULT_ACTIVE_SECTION = 'instances-panel'" in h
        assert "function setActiveSection(" in h
        assert "function setSectionNavDirty(" in h
        assert "window.addEventListener('hashchange'" in h
        assert "window.addEventListener('popstate'" in h
        assert "aria-current" in h
        assert "history.pushState" in h
        assert "history.replaceState" in h
        for sid, _ in NAV_DIRTY_SECTION_IDS:
            assert f"setSectionNavDirty('{sid}'" in h

    def test_agent_release_settings_subpanel_preserved_inside_usage_sources(self):
        h = read_admin()
        parsed = _parse_admin_structure()

        # #agent-release-settings stays inside #usage-sources-panel (before #aliases-panel).
        assert (
            h.index('id="usage-sources-panel"')
            < h.index('id="agent-release-settings"')
            < h.index('id="aliases-panel"')
        )
        subpanel = parsed.elements_by_id["agent-release-settings"]
        assert "subpanel" in subpanel["classes"]
        toggle = parsed.elements_by_id["agent-settings-toggle-btn"]
        assert "subpanel-toggle" in toggle["classes"]
        assert toggle["attrs"].get("aria-controls") == "agent-settings-content"
        content = parsed.elements_by_id["agent-settings-content"]
        assert content["hidden"] is True
        dirty = parsed.elements_by_id["dirty-agent-settings"]
        assert dirty["hidden"] is True
        # Subpanel chevron styling survived top-level .panel-toggle removal.
        assert ".panel-chevron {" in h
        assert ".subpanel.is-open > .subpanel-head .panel-chevron" in h

    def test_manual_agent_update_has_copyable_commands(self):
        h = read_admin()
        settings = h[h.index('id="agent-settings-content"'):h.index('id="agent-settings-status"')]
        assert "手动更新 Agent" in settings
        assert "<code>ai-usage-reporter update --agent-only</code>" in settings
        for target, *expected_texts in (
            ("agent-update-cmd-unix", "sh -c '", "/current/ai-usage-reporter"),
            ("agent-update-cmd-windows", "current.txt", "ai-usage-reporter.exe"),
        ):
            assert f'data-copy-cmd="{target}"' in settings
            command = re.search(rf'<pre class="cmd-pre" id="{target}">(.+?)</pre>', settings, re.S)
            assert command is not None
            assert all(expected in command.group(1) for expected in expected_texts)
            assert command.group(1).rstrip("'").endswith(" update --agent-only")

    @pytest.mark.skipif(NODE is None, reason="Node.js is needed for admin section JS tests")
    def test_js_initial_section_priority_hash_over_storage_over_default(self):
        # 1. Default when neither hash nor localStorage is set.
        default_res = _run_admin_js("""
            initSectionNavigation();
            ({
              active: ACTIVE_SECTION,
              visible: ALL_SECTION_IDS.filter(id => !document.getElementById(id).hidden),
              stored: __state.storageMap.get('ai-plan-insight:admin-active-section'),
              activeNav: __state.navLinks.filter(l => l.classList.contains('active')).map(l => l.getAttribute('href')),
              ariaCurrentNav: __state.navLinks.filter(l => l.getAttribute('aria-current') === 'page').map(l => l.getAttribute('href')),
              historyCalls: __state.historyCalls,
            })
        """)
        assert default_res["active"] == "instances-panel"
        assert default_res["visible"] == ["instances-panel"]
        assert default_res["stored"] == "instances-panel"
        assert default_res["activeNav"] == ["#instances-panel"]
        assert default_res["ariaCurrentNav"] == ["#instances-panel"]
        assert default_res["historyCalls"] == [
            {"method": "replaceState", "state": {"section": "instances-panel"}, "url": "#instances-panel"}
        ]

        # 2. Saved localStorage is restored when URL hash is empty or invalid.
        storage_res = _run_admin_js(
            """
            initSectionNavigation();
            ({
              active: ACTIVE_SECTION,
              visible: ALL_SECTION_IDS.filter(id => !document.getElementById(id).hidden),
              ariaCurrentNav: __state.navLinks.filter(l => l.getAttribute('aria-current') === 'page').map(l => l.getAttribute('href')),
            })
            """,
            hash="#not-a-section",
            storage={"ai-plan-insight:admin-active-section": "prices-panel"},
        )
        assert storage_res["active"] == "prices-panel"
        assert storage_res["visible"] == ["prices-panel"]
        assert storage_res["ariaCurrentNav"] == ["#prices-panel"]

        # 3. Valid URL hash overrides saved localStorage and updates persistence.
        hash_res = _run_admin_js(
            """
            initSectionNavigation();
            ({
              active: ACTIVE_SECTION,
              visible: ALL_SECTION_IDS.filter(id => !document.getElementById(id).hidden),
              stored: __state.storageMap.get('ai-plan-insight:admin-active-section'),
              ariaCurrentNav: __state.navLinks.filter(l => l.getAttribute('aria-current') === 'page').map(l => l.getAttribute('href')),
            })
            """,
            hash="#aliases-panel",
            storage={"ai-plan-insight:admin-active-section": "prices-panel"},
        )
        assert hash_res["active"] == "aliases-panel"
        assert hash_res["visible"] == ["aliases-panel"]
        assert hash_res["stored"] == "aliases-panel"
        assert hash_res["ariaCurrentNav"] == ["#aliases-panel"]

    @pytest.mark.skipif(NODE is None, reason="Node.js is needed for admin section JS tests")
    def test_js_sidebar_click_hashchange_popstate_and_dirty_indicator(self):
        res = _run_admin_js("""
            initSectionNavigation();
            __state.historyCalls.length = 0;

            // Mark aliases-panel dirty before switching away.
            setSectionNavDirty('aliases-panel', true);
            const aliasLink = __state.navLinks.find(l => l.getAttribute('href') === '#aliases-panel');
            const aliasDot = document.getElementById('nav-dirty-aliases');
            const dirtyBeforeSwitch = {
              hasClass: aliasLink.classList.contains('is-dirty'),
              dotHidden: aliasDot.hidden,
            };

            // Click push-auth-panel in sidebar.
            const pushLink = __state.navLinks.find(l => l.getAttribute('href') === '#push-auth-panel');
            const clickEv = pushLink.dispatch('click');
            const afterClick = {
              prevented: clickEv.defaultPrevented,
              active: ACTIVE_SECTION,
              visible: ALL_SECTION_IDS.filter(id => !document.getElementById(id).hidden),
              activeNav: __state.navLinks.filter(l => l.classList.contains('active')).map(l => l.getAttribute('href')),
              ariaCurrentNav: __state.navLinks.filter(l => l.getAttribute('aria-current') === 'page').map(l => l.getAttribute('href')),
              stored: __state.storageMap.get('ai-plan-insight:admin-active-section'),
              historyCalls: __state.historyCalls.slice(),
              aliasDirtyStillShown: aliasLink.classList.contains('is-dirty') && !aliasDot.hidden,
            };

            // hashchange switches section without pushing a duplicate history entry.
            __state.historyCalls.length = 0;
            __state.location.hash = '#display-settings-panel';
            __state.windowObj.dispatch('hashchange');
            const afterHashChange = {
              active: ACTIVE_SECTION,
              visible: ALL_SECTION_IDS.filter(id => !document.getElementById(id).hidden),
              stored: __state.storageMap.get('ai-plan-insight:admin-active-section'),
              historyCalls: __state.historyCalls.slice(),
            };

            // popstate switches section on browser Back/Forward.
            __state.location.hash = '#usage-sources-panel';
            __state.windowObj.dispatch('popstate');
            const afterPopState = {
              active: ACTIVE_SECTION,
              visible: ALL_SECTION_IDS.filter(id => !document.getElementById(id).hidden),
              ariaCurrentNav: __state.navLinks.filter(l => l.getAttribute('aria-current') === 'page').map(l => l.getAttribute('href')),
            };

            // Clearing dirty flag hides sidebar dot and removes is-dirty class.
            setSectionNavDirty('aliases-panel', false);
            const dirtyAfterClear = {
              hasClass: aliasLink.classList.contains('is-dirty'),
              dotHidden: aliasDot.hidden,
            };

            // When logged out (admin-view hidden), hashchange does not switch active section.
            __state.adminView.style.display = 'none';
            __state.location.hash = '#io-panel';
            __state.windowObj.dispatch('hashchange');
            const activeWhileLoggedOut = ACTIVE_SECTION;

            ({
              dirtyBeforeSwitch,
              afterClick,
              afterHashChange,
              afterPopState,
              dirtyAfterClear,
              activeWhileLoggedOut,
            })
        """)
        assert res["dirtyBeforeSwitch"] == {"hasClass": True, "dotHidden": False}
        assert res["afterClick"] == {
            "prevented": True,
            "active": "push-auth-panel",
            "visible": ["push-auth-panel"],
            "activeNav": ["#push-auth-panel"],
            "ariaCurrentNav": ["#push-auth-panel"],
            "stored": "push-auth-panel",
            "historyCalls": [
                {"method": "pushState", "state": {"section": "push-auth-panel"}, "url": "#push-auth-panel"}
            ],
            "aliasDirtyStillShown": True,
        }
        assert res["afterHashChange"] == {
            "active": "display-settings-panel",
            "visible": ["display-settings-panel"],
            "stored": "display-settings-panel",
            "historyCalls": [],
        }
        assert res["afterPopState"] == {
            "active": "usage-sources-panel",
            "visible": ["usage-sources-panel"],
            "ariaCurrentNav": ["#usage-sources-panel"],
        }
        assert res["dirtyAfterClear"] == {"hasClass": False, "dotHidden": True}
        assert res["activeWhileLoggedOut"] == "usage-sources-panel"

    @pytest.mark.skipif(NODE is None, reason="Node.js is needed for admin section JS tests")
    def test_js_narrow_nav_scroll_and_content_top_scroll(self):
        res = _run_admin_js(
            """
            initSectionNavigation();
            __state.sectionNav.scrollCalls.length = 0;
            __state.windowScrollCalls.length = 0;
            const ioLink = __state.navLinks.find(l => l.getAttribute('href') === '#io-panel');
            ioLink.dispatch('click');
            ({
              navScrollCalls: __state.sectionNav.scrollCalls,
              windowScrollCalls: __state.windowScrollCalls,
            })
            """,
            navClientWidth=360,
            navScrollWidth=900,
            subnavH="48px",
            scrollY=600,
            sectionsTop=-200,
        )
        assert len(res["navScrollCalls"]) == 1
        assert res["navScrollCalls"][0]["behavior"] == "smooth"
        assert res["navScrollCalls"][0]["left"] > 0
        assert len(res["windowScrollCalls"]) == 1
        assert res["windowScrollCalls"][0]["behavior"] == "smooth"
        assert res["windowScrollCalls"][0]["top"] < 600

    @pytest.mark.skipif(NODE is None, reason="Node.js is needed for admin section JS tests")
    def test_js_agent_release_subpanel_toggle_and_dirty_sync(self):
        res = _run_admin_js("""
            initSectionNavigation();
            renderAgentSettings({
              public_base_url: 'https://insight.example.com',
              github_repo: 'FlintyLemming/ai-usage-agent',
              desired_agent_version: '',
              desired_tokscale_version: '',
              auto_update_enabled: true,
            });

            // Toggle subpanel open via button click.
            document.getElementById('agent-settings-toggle-btn').dispatch('click');
            const subOpen = {
              isOpenClass: document.getElementById('agent-release-settings').classList.contains('is-open'),
              ariaExpanded: document.getElementById('agent-settings-toggle-btn').getAttribute('aria-expanded'),
              contentHidden: document.getElementById('agent-settings-content').hidden,
            };

            // Edit an input -> marks both subpanel dirty badge and usage-sources sidebar dirty dot.
            document.getElementById('agent-github-repo').value = 'other-org/custom-agent';
            document.getElementById('agent-github-repo').dispatch('input');
            const usageLink = __state.navLinks.find(l => l.getAttribute('href') === '#usage-sources-panel');
            const dirtyOnEdit = {
              subDirtyHidden: document.getElementById('dirty-agent-settings').hidden,
              navDirtyHidden: document.getElementById('nav-dirty-usage-sources').hidden,
              navLinkDirty: usageLink.classList.contains('is-dirty'),
            };

            // Switch to another section -> draft value and sidebar dirty dot are preserved.
            setActiveSection('io-panel');
            const afterSwitchAway = {
              active: ACTIVE_SECTION,
              draftPreserved: document.getElementById('agent-github-repo').value,
              navDirtyHidden: document.getElementById('nav-dirty-usage-sources').hidden,
            };

            ({ subOpen, dirtyOnEdit, afterSwitchAway })
        """)
        assert res["subOpen"] == {
            "isOpenClass": True,
            "ariaExpanded": "true",
            "contentHidden": False,
        }
        assert res["dirtyOnEdit"] == {
            "subDirtyHidden": False,
            "navDirtyHidden": False,
            "navLinkDirty": True,
        }
        assert res["afterSwitchAway"] == {
            "active": "io-panel",
            "draftPreserved": "other-org/custom-agent",
            "navDirtyHidden": False,
        }


class TestPushAuthSection:
    def test_secret_reveal_and_generate(self):
        h = read_admin()
        assert 'id="push-auth-panel"' in h
        assert "/api/admin/push-auth/secret" in h
        assert "生成随机值" in h
        assert 'id="enforce-push-auth"' in h


class TestDisplaySettingsSection:
    def test_panel_present_after_the_push_auth_panel(self):
        h = read_admin()
        assert 'id="display-settings-panel"' in h
        assert "显示设置" in h
        assert h.index('id="push-auth-panel"') < h.index('id="display-settings-panel"')

    def test_input_is_a_number_with_min_half(self):
        h = read_admin()
        assert 'type="number" min="0.5" step="any"' in h

    def test_explains_push_only_and_fetch_unaffected(self):
        h = read_admin()
        assert "push 模式" in h
        assert "fetch" in h

    def test_calls_both_display_settings_endpoints(self):
        h = read_admin()
        assert "/api/admin/display-settings" in h
        assert "function saveDisplaySettings" in h
        assert "loadDisplaySettings()" in h


class TestPasswordSection:
    def test_three_fields_and_logout_all(self):
        h = read_admin()
        assert 'id="password-panel"' in h
        assert 'id="pwd-old"' in h
        assert 'id="pwd-new"' in h
        assert 'id="pwd-confirm"' in h
        assert "/api/admin/logout-all" in h


class TestExportImportSection:
    def test_export_download_and_import_confirm(self):
        h = read_admin()
        assert 'id="io-panel"' in h
        assert "/api/admin/export" in h
        assert "/api/admin/import" in h
        assert "将覆盖现有全部配置" in h


class TestDashboardIntegration:
    def test_index_links_to_the_admin_page(self):
        h = read_index()
        assert 'href="/admin"' in h

    def test_index_shows_the_migration_banner(self):
        h = read_index()
        assert "/api/notices" in h
        assert 'id="notice-banners"' in h

    def test_index_can_dismiss_the_migration_banner(self):
        h = read_index()
        assert "/api/notices/migration/dismiss" in h
