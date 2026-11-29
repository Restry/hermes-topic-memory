from __future__ import annotations

import json
import re
import shutil
import subprocess
from importlib import resources

import pytest

from test_studio_p0 import _StudioDom, _click_handler, _css_block, _function, _options
from test_studio_p2 import _css_declarations


@pytest.fixture(scope="module")
def studio_assets() -> dict[str, str]:
    root = resources.files("hermes_topic_memory").joinpath("studio_assets")
    return {
        name: root.joinpath(name).read_text(encoding="utf-8")
        for name in ("index.html", "styles.css", "app.js")
    }


@pytest.fixture(scope="module")
def studio_dom(studio_assets: dict[str, str]) -> _StudioDom:
    parser = _StudioDom()
    parser.feed(studio_assets["index.html"])
    parser.close()
    return parser


def test_memory_headings_and_list_cards_fill_the_reader_width(studio_assets: dict[str, str]) -> None:
    css = studio_assets["styles.css"]
    assert not re.search(r"max-width\s*:\s*72ch", _css_declarations(css, ".pretty-body > *"))
    for selector in (".md-h1", ".md-h2", ".md-h3", ".md-li"):
        declarations = _css_declarations(css, selector)
        for property_name, value in (
            ("width", "100%"), ("max-width", "100%"), ("min-width", "0"),
            ("box-sizing", "border-box"), ("overflow-wrap", "break-word"),
        ):
            assert re.search(rf"(?:^|[;\s]){property_name}\s*:\s*{re.escape(value)}\s*[;}}]", declarations), selector
        assert not re.search(r"max-width\s*:\s*72ch", declarations), selector
    assert "overflow-wrap: break-word" in _css_declarations(css, ".md-li > span")
    assert "max-width: 72ch" in _css_declarations(css, ".md-p")


def test_desktop_actions_and_reader_toolbar_wrap_without_collapsing_the_title(studio_assets: dict[str, str]) -> None:
    css = studio_assets["styles.css"]
    for selector in ("topic-header", "action-row", "reader-toolbar", "toolbar-right"):
        desktop = _css_block(css, rf"(?m)^\.{selector}\s*")
        for declaration in ("display: flex", "flex-wrap: wrap", "min-width: 0", "max-width: 100%"):
            assert declaration in desktop, selector
    assert "flex-shrink: 1" in _css_block(css, r"(?m)^\.action-row\s*")
    title = _css_block(css, r"(?m)^\.topic-header-info\s*")
    assert "flex: 1 1 auto" in title and "max-width: 100%" in title
    mobile = _css_block(css, r"@media\s*\(max-width:\s*960px\)")
    assert ".topic-header { flex-direction: column" in mobile
    assert ".reader-toolbar, .toolbar-right, .segmented" in mobile


def test_core_dream_controls_are_inline_accessible_and_admin_only_by_default(studio_dom: _StudioDom, studio_assets: dict[str, str]) -> None:
    assert not studio_dom.duplicate_ids
    panel_nodes = list(studio_dom.ids["panel-admin"].descendants())
    preview = studio_dom.ids["btn-core-dream-preview"]
    assert preview in panel_nodes and preview.tag == "button"
    assert preview.attrs.get("type") == "button" and "hidden" in preview.attrs
    assert "btn-purple-outline" in (preview.attrs.get("class") or "").split()
    assert preview.text_content().strip() == "自动提炼预览 (Core Dream)"
    assert preview.attrs.get("aria-controls") == "core-dream-preview"
    assert preview.attrs.get("aria-expanded") == "false"
    region = studio_dom.ids["core-dream-preview"]
    assert region.attrs.get("role") == "region" and "hidden" in region.attrs
    assert region.attrs.get("aria-labelledby") == "core-dream-status"
    assert region.attrs.get("aria-describedby") == "core-dream-help"
    assert region.attrs.get("aria-busy") == "false"
    assert studio_dom.ids["core-dream-status"].attrs.get("aria-live") == "polite"
    assert studio_dom.ids["core-dream-error"].attrs.get("role") == "alert"
    assert studio_dom.ids["core-dream-diff"].attrs.get("role") == "region"
    assert studio_dom.ids["core-dream-diff"].attrs.get("tabindex") == "0"
    assert studio_dom.ids["core-dream-changes"].tag == "ul"
    apply = studio_dom.ids["btn-core-dream-apply"]
    assert apply.tag == "button" and apply.attrs.get("type") == "button"
    assert "hidden" in apply.attrs and "disabled" in apply.attrs
    assert apply.text_content().strip() == "确认应用此 Core 版本"
    assert studio_dom.ids["btn-core-dream-close"].attrs.get("type") == "button"
    assert _options(studio_dom.ids["activity-action"])["core_dream"] == "Core 自动提炼"
    script = studio_assets["app.js"]
    for unsafe in ("innerHTML", "outerHTML", "insertAdjacentHTML", "window.alert", "window.confirm"):
        assert unsafe not in script
    assert "clearCoreDream(" in _function(script, "cancelAdminReads")
    for name in ("beginCoreEdit", "beginCoreRollback", "selectCoreVersion", "refreshAdmin"):
        assert "clearCoreDream(" in _function(script, name), name


_JS_DOM = r"""
const assert = require("node:assert/strict");
class Element {
  constructor(tag = "div") {
    this.tagName = tag; this.childNodes = []; this.attrs = {}; this._text = "";
    this._classes = new Set(); this.hidden = false; this.disabled = false;
    this.value = ""; this.options = []; this.listeners = {};
    this.classList = {
      add: (...names) => names.forEach(name => this._classes.add(name)),
      remove: (...names) => names.forEach(name => this._classes.delete(name)),
      contains: name => this._classes.has(name),
      toggle: (name, force) => {
        const present = force === undefined ? !this._classes.has(name) : force;
        if (present) this._classes.add(name); else this._classes.delete(name);
        return present;
      },
    };
  }
  set className(value) { this._classes = new Set(String(value).split(/\s+/).filter(Boolean)); }
  get className() { return [...this._classes].join(" "); }
  set textContent(value) {
    const text = String(value);
    this.childNodes = [];
    this._text = this.tagName === "#text" ? text : "";
    if (this.tagName !== "#text" && text) {
      const child = new Element("#text");
      child.textContent = text;
      this.childNodes.push(child);
    }
  }
  get textContent() { return this._text + this.childNodes.map(child => child.textContent).join(""); }
  get children() { return this.childNodes.filter(child => child.tagName !== "#text"); }
  get firstChild() { return this.childNodes[0] || null; }
  appendChild(child) { this.childNodes.push(child); return child; }
  removeChild(child) { this.childNodes.splice(this.childNodes.indexOf(child), 1); return child; }
  setAttribute(name, value) { this.attrs[name] = String(value); }
  querySelectorAll() { return []; }
  querySelector() { return null; }
  addEventListener(name, listener) { this.listeners[name] = listener; }
  click() { if (!this.disabled) return this.listeners.click?.({ target: this, currentTarget: this }); }
  focus() { focused = this.id; }
  reset() { this.value = ""; }
  set innerHTML(value) { throw new Error("Model text must not be parsed as HTML"); }
}
const nodes = new Map();
let focused = null;
const $ = id => {
  if (!nodes.has(id)) { const node = new Element(); node.id = id; nodes.set(id, node); }
  return nodes.get(id);
};
const document = {
  createElement: tag => new Element(tag),
  createTextNode: value => { const node = new Element("#text"); node.textContent = value; return node; },
};
const dateTimeFormat = new Intl.DateTimeFormat("zh-CN");
const activityStatusClasses = { ok: "pill-green", error: "pill-red" };
const originalBody = "# Core\n- 原有规则。\n";
const freshBody = "# Core\n- 新的长期约定。\n";
const previewReport = {
  status: "dry_run", before_version: 3, after_version: 3, before_chars: 16, after_chars: 20,
  source_topics_count: 2, changes: ["跨主题合并长期约定"],
  diff: "--- Core/before\n+++ Core/after\n@@ -1,2 +1,2 @@\n # Core\n- 原有规则。\n+ 新的长期约定。\n",
  proposed_body: freshBody, dry_run: true, corpus_watermark: "preview-watermark",
  created_at: "2026-01-02T03:04:05+00:00", error: null,
};
const appliedReport = { ...previewReport, status: "consolidated", after_version: 4, proposed_body: null, dry_run: false };
const state = {
  role: "admin", activeTab: "admin",
  admin: {
    sessionId: 1, viewId: 1, requestId: 0, versionRequestId: 0, actionRequestId: 0,
    controller: null, loading: false, core: { present: true },
    currentSnapshot: { version: 3, fingerprint: "old-fingerprint" }, currentBody: originalBody,
    versions: [{ version: 3 }, { version: 2 }], selectedVersion: "current",
    editor: null, rollback: null, coreBusy: false, coreDream: null,
    recycleItems: [], recycleLoaded: false, recycleBusy: null, deleteDraft: null,
  },
  activities: {
    page: 0, pageSize: 30, total: 0, items: [], seenIds: new Set(), filters: {},
    requestId: 0, controller: null, loading: false, failedReset: true,
  },
};
const routes = [];
let adminRefreshes = 0;
let authResets = 0;
async function refreshAdmin() { adminRefreshes += 1; return true; }
function showGate() { authResets += 1; state.role = null; clearAdminSession(); }
let handleDream = async payload => payload.dry_run ? previewReport : appliedReport;
let handleRead = async path => {
  if (path === "/api/core-memory") return { core_memory: { present: true, updated_at: "2026-01-02T03:04:05+00:00" } };
  if (path === "/api/core-memory/body") return { version: 4, fingerprint: "fresh-fingerprint", body: freshBody };
  if (path === "/api/core-memory/versions?page_size=100") return { total: 3, items: [{ version: 4 }, { version: 3 }, { version: 2 }] };
  if (path.startsWith("/api/activities?")) return {
    page: 1, total: 1, items: [{ event_id: "core-dream-1", action: "core_dream", status: "ok",
      actor: "admin", source: "studio", topic_id: null, latency_ms: 12,
      created_at: "2026-01-02T03:04:05+00:00", summary: "核心记忆自动提炼已完成" }],
  };
  throw new Error("Unexpected route: " + path);
};
async function api(path, options = {}) {
  const payload = options.body ? JSON.parse(options.body) : null;
  routes.push({ path, method: options.method || "GET", payload });
  if (path === "/api/v1/core/dream") return handleDream(payload);
  return handleRead(path);
}
function deferred() {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}
"""


@pytest.fixture(scope="module")
def core_dream_harness(studio_assets: dict[str, str], studio_dom: _StudioDom) -> str:
    script = studio_assets["app.js"]
    functions = (
        "clearNode", "makePill", "makeTimestamp", "optionLabels", "appendFormattedInline",
        "renderPrettyMarkdown", "renderDiff", "setAdminHidden", "adminViewCurrent",
        "syncAdminControls", "setAdminError", "readCoreSnapshot", "coreCharacterCount",
        "renderCoreSnapshot", "coreDreamCanApply", "clearCoreDream", "renderCoreDream",
        "runCoreDream", "appendActivities", "refreshLogs", "cancelAdminReads", "clearAdminSession",
        "beginCoreEdit", "cancelCoreEdit", "selectCoreVersion", "beginCoreRollback", "cancelCoreRollback",
    )
    options = {
        field: _options(studio_dom.ids["activity-" + field])
        for field in ("action", "source", "status")
    }
    labels = "\nconst filterOptions = " + json.dumps(options, ensure_ascii=False) + ";\n" + """
for (const [field, values] of Object.entries(filterOptions)) {
  $("activity-" + field).options = Object.entries(values).map(([value, textContent]) => ({ value, textContent }));
}
const activityLabels = {
  action: optionLabels("activity-action"), source: optionLabels("activity-source"), status: optionLabels("activity-status"),
};
"""
    status_labels = re.search(r"(?ms)^  const coreDreamStatusLabels = \{.*?^  \};", script)
    assert status_labels is not None, "Core Dream localized statuses must be available to the real renderer"
    handlers = (
        "btn-core-dream-preview", "btn-core-dream-apply", "btn-core-dream-close", "btn-core-edit",
        "btn-core-initialize", "btn-core-edit-cancel", "btn-core-rollback", "btn-core-rollback-cancel",
    )
    return (
        _JS_DOM + "\n" + "\n".join(_function(script, name) for name in functions)
        + "\n" + status_labels.group() + labels + "\n" + "\n".join(_click_handler(script, name) for name in handlers)
        + '\nsyncAdminControls();\nrenderPrettyMarkdown($("core-body"), originalBody);\n'
    )


def _run_studio_js(harness: str, scenario: str) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required to exercise the real Studio Core Dream controls")
    program = harness + "\n(async () => {\n" + scenario + """
  process.stdout.write("ok");
})().catch(error => { process.stderr.write(error.stack || String(error)); process.exitCode = 1; });
"""
    result = subprocess.run([node, "-e", program], capture_output=True, text=True, timeout=15, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "ok", "The Studio scenario must finish all awaited operations"


@pytest.mark.parametrize("role", ("read", "write", None))
def test_read_write_and_unauthenticated_roles_cannot_preview_or_apply(core_dream_harness: str, role: str | None) -> None:
    _run_studio_js(core_dream_harness, "state.role = " + json.dumps(role) + ";\n" + """
  state.admin.coreDream = { report: previewReport, consumed: false, busy: false, applying: false };
  syncAdminControls();
  for (const id of ["btn-core-dream-preview", "core-dream-preview", "btn-core-dream-apply", "core-editor-form", "btn-core-rollback"]) {
    assert.equal($(id).hidden, true, id);
  }
  assert.equal($("btn-core-dream-apply").disabled, true);
  assert.equal(await runCoreDream(true), false);
  assert.equal(await runCoreDream(false), false);
  assert.equal(routes.length, 0, "Role guards must also reject direct function calls");
""")


def test_preview_and_confirmed_apply_use_flat_reports_refresh_core_and_logs_and_block_double_clicks(core_dream_harness: str) -> None:
    _run_studio_js(core_dream_harness, """
  $("activity-list").textContent = "旧流水";
  assert.equal(await $("btn-core-dream-preview").click(), true);
  assert.deepEqual(routes, [{ path: "/api/v1/core/dream", method: "POST", payload: { dry_run: true } }]);
  assert.equal(state.admin.currentBody, originalBody, "Preview must not replace the current Core");
  assert.equal($("core-dream-preview").hidden, false);
  assert.equal($("btn-core-dream-apply").hidden, false);
  assert.equal($("btn-core-dream-apply").disabled, false);
  assert.match($("core-dream-metrics").textContent, /16 → 20 字符/);
  assert.match($("core-dream-metrics").textContent, /2 个来源主题/);
  assert.match($("core-dream-changes").textContent, /跨主题合并长期约定/);
  const normalRead = handleRead;
  const bodyStarted = deferred(), bodyGate = deferred(), logsStarted = deferred(), logsGate = deferred();
  handleRead = async path => {
    if (path === "/api/core-memory/body") { bodyStarted.resolve(); await bodyGate.promise; }
    if (path.startsWith("/api/activities?")) { logsStarted.resolve(); await logsGate.promise; }
    return normalRead(path);
  };
  const applying = $("btn-core-dream-apply").click();
  await Promise.all([bodyStarted.promise, logsStarted.promise]);
  assert.equal(state.admin.coreBusy, true);
  assert.equal($("core-dream-preview").attrs["aria-busy"], "true");
  assert.equal($("core-dream-spinner").hidden, false);
  for (const id of ["btn-core-dream-preview", "btn-core-dream-apply", "btn-core-dream-close", "btn-core-edit", "btn-admin-refresh", "core-version-select"]) {
    assert.equal($(id).disabled, true, id);
  }
  assert.equal(await runCoreDream(false), false);
  assert.equal(await runCoreDream(true), false);
  clearCoreDream();
  assert.notEqual(state.admin.coreDream, null, "Closing must not interrupt a submitted apply");
  bodyGate.resolve();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(state.admin.coreBusy, true, "Core readback must not release controls before log readback");
  logsGate.resolve();
  assert.equal(await applying, true);
  const posts = routes.filter(route => route.method === "POST");
  assert.deepEqual(posts.map(route => route.payload), [{ dry_run: true }, { dry_run: false, force: true }]);
  for (const path of ["/api/core-memory", "/api/core-memory/body", "/api/core-memory/versions?page_size=100"]) {
    assert.equal(routes.filter(route => route.path === path).length, 1, path);
  }
  assert.equal(routes.filter(route => route.path.startsWith("/api/activities?")).length, 1);
  assert.equal(state.admin.currentBody, freshBody);
  assert.deepEqual(state.admin.currentSnapshot, { version: 4, fingerprint: "fresh-fingerprint" });
  assert.deepEqual(state.admin.versions.map(item => item.version), [4, 3, 2]);
  assert.match($("core-body").textContent, /新的长期约定/);
  assert.match($("core-state").textContent, /当前版本 v4/);
  assert.equal($("core-meta").children[0].textContent, "v4");
  assert.equal($("core-meta").children[1].dateTime, "2026-01-02T03:04:05.000Z");
  assert.deepEqual($("core-version-select").children.map(item => item.value), ["current", "3", "2"]);
  assert.equal(state.activities.items.length, 1);
  assert.match($("activity-list").textContent, /Core 自动提炼/);
  assert.match($("activity-list").textContent, /核心记忆自动提炼已完成/);
  assert.doesNotMatch($("activity-list").textContent, /旧流水/);
  assert.equal($("btn-core-dream-apply").hidden, true);
  assert.equal(await runCoreDream(false), false, "An already-consumed preview must not apply again");
  assert.equal(state.admin.coreBusy, false);
  assert.equal($("core-dream-spinner").hidden, true);
""")


def test_model_text_is_rendered_as_safe_colored_unified_diff(core_dream_harness: str) -> None:
    _run_studio_js(core_dream_harness, r"""
  const attack = '<img src=x onerror="globalThis.compromised=true">';
  handleDream = async () => ({ ...previewReport, changes: [attack],
    diff: '--- before\n+++ after\n@@ -1 +1 @@\n-' + attack + '\n+' + attack,
    proposed_body: attack,
  });
  await $("btn-core-dream-preview").click();
  const lines = $("core-dream-diff").children;
  assert.equal(lines[0].classList.contains("diff-del"), false, "Unified diff file headers are not removed content");
  assert.equal(lines[1].classList.contains("diff-add"), false, "Unified diff file headers are not added content");
  assert.equal(lines[2].classList.contains("diff-hunk"), true);
  assert.equal(lines[3].classList.contains("diff-del"), true);
  assert.equal(lines[4].classList.contains("diff-add"), true);
  assert.equal(lines[3].textContent, "-" + attack);
  assert.equal(lines[4].textContent, "+" + attack);
  assert.equal(lines[4].children.length, 0);
  assert.equal($("core-dream-changes").children[0].textContent, attack);
  assert.equal($("core-dream-changes").children[0].children.length, 0);
  assert.equal(globalThis.compromised, undefined);
  assert.equal(state.admin.currentBody, originalBody);
""")


@pytest.mark.parametrize(
    ("status", "label"),
    (("no_change", "无正文变更"), ("skipped_no_changes", "已跳过"), ("error", "失败")),
)
def test_non_applyable_reports_show_inline_status_without_apply_controls(core_dream_harness: str, status: str, label: str) -> None:
    _run_studio_js(core_dream_harness, "const status = " + json.dumps(status) + ";\nconst label = " + json.dumps(label) + ";\n" + """
  const errorText = '<script>unsafe()</script>';
  handleDream = async () => ({ ...previewReport, status, changes: [], diff: "", error: status === "error" ? errorText : null });
  assert.equal(await runCoreDream(true), status !== "error");
  assert.match($("core-dream-status").textContent, new RegExp(label));
  assert.equal($("core-dream-preview").hidden, false);
  assert.equal($("btn-core-dream-apply").hidden, true);
  assert.equal($("btn-core-dream-apply").disabled, true);
  assert.equal(await runCoreDream(false), false);
  assert.equal(routes.length, 1);
  assert.equal(state.admin.coreBusy, false);
  assert.equal($("core-dream-error").hidden, status !== "error");
  if (status === "error") assert.ok($("core-dream-error").textContent.includes(errorText));
  assert.equal($("btn-core-dream-preview").disabled, false);
""")


def test_failed_apply_is_inline_and_cannot_reuse_an_unconfirmed_preview(core_dream_harness: str) -> None:
    _run_studio_js(core_dream_harness, """
  await runCoreDream(true);
  handleDream = async () => { throw new Error("连接中断"); };
  assert.equal(await runCoreDream(false), false);
  assert.equal($("core-dream-error").hidden, false);
  assert.match($("core-dream-error").textContent, /应用结果尚未确认/);
  assert.match($("core-dream-error").textContent, /不要重复应用/);
  assert.equal(state.admin.currentBody, originalBody);
  assert.equal(state.admin.coreBusy, false);
  assert.equal($("btn-core-dream-apply").hidden, true);
  const postCount = routes.filter(route => route.method === "POST").length;
  assert.equal(await runCoreDream(false), false);
  assert.equal(routes.filter(route => route.method === "POST").length, postCount);
  assert.equal($("btn-core-dream-preview").disabled, false);
  await $("btn-core-dream-close").click();
  assert.equal(state.admin.coreDream, null);
  assert.equal($("core-dream-preview").hidden, true);
  assert.equal(focused, "btn-core-dream-preview");
  handleDream = async () => previewReport;
  assert.equal(await runCoreDream(true), true, "A fresh preview is the recovery path");
  assert.equal($("core-dream-error").hidden, true);
""")


@pytest.mark.parametrize("failure", ("body", "logs"))
def test_apply_readback_failures_do_not_retry_the_commit_or_duplicate_log_fetches(core_dream_harness: str, failure: str) -> None:
    _run_studio_js(core_dream_harness, "const failure = " + json.dumps(failure) + ";\n" + """
  await runCoreDream(true);
  const normalRead = handleRead;
  handleRead = async path => {
    if ((failure === "body" && path === "/api/core-memory/body") || (failure === "logs" && path.startsWith("/api/activities?"))) {
      throw new Error("读回中断");
    }
    return normalRead(path);
  };
  await runCoreDream(false);
  assert.equal(routes.filter(route => route.method === "POST").length, 2);
  assert.equal(routes.filter(route => route.path.startsWith("/api/activities?")).length, 1);
  assert.equal(state.admin.coreBusy, false);
  assert.equal($("core-dream-error").hidden, false);
  assert.match($("core-dream-error").textContent, /不要重复应用/);
  assert.equal($("btn-core-dream-apply").hidden, true);
  assert.equal(await runCoreDream(false), false);
  if (failure === "body") {
    assert.equal(state.admin.currentBody, originalBody);
    assert.match($("core-dream-error").textContent, /Core 状态读取失败/);
  } else {
    assert.equal(state.admin.currentBody, freshBody);
    assert.match($("core-dream-error").textContent, /流水刷新失败/);
    assert.equal($("activity-error").classList.contains("hidden"), false);
  }
""")


def test_admin_view_and_auth_resets_discard_stale_reports_without_releasing_a_new_request(core_dream_harness: str) -> None:
    _run_studio_js(core_dream_harness, """
  const first = deferred();
  handleDream = async () => first.promise;
  const pending = runCoreDream(true);
  assert.equal(state.admin.coreBusy, true);
  await beginCoreEdit("replace");
  assert.equal(state.admin.editor, null, "An in-flight preview must not be interrupted by editing");
  assert.equal(await selectCoreVersion("2"), false);
  state.admin.viewId += 1;
  cancelAdminReads();
  state.activeTab = "logs";
  assert.equal(state.admin.coreBusy, true, "Leaving the view must not permit a second mutation while POST is pending");
  first.resolve(previewReport);
  assert.equal(await pending, false);
  assert.equal(state.admin.coreDream, null);
  assert.equal($("core-dream-metrics").children.length, 0);
  assert.equal($("core-dream-preview").hidden, true);
  assert.equal(state.admin.coreBusy, false);

  state.activeTab = "admin";
  state.admin.viewId += 1;
  const oldReply = deferred(), newReply = deferred();
  handleDream = async () => oldReply.promise;
  const oldRequest = runCoreDream(true);
  state.role = "read";
  clearAdminSession();
  assert.equal($("btn-core-dream-preview").hidden, true);
  assert.equal($("btn-core-dream-apply").hidden, true);
  assert.equal($("core-dream-diff").children.length, 0);
  state.role = "admin";
  handleDream = async () => newReply.promise;
  const newRequest = runCoreDream(true);
  const newDream = state.admin.coreDream;
  oldReply.resolve(previewReport);
  assert.equal(await oldRequest, false);
  assert.equal(state.admin.coreDream, newDream);
  assert.equal(state.admin.coreBusy, true, "An old session's finally block must not release the new session's busy state");
  assert.equal(newDream.report, null);
  newReply.resolve(previewReport);
  assert.equal(await newRequest, true);
  assert.equal(state.admin.coreBusy, false);
  assert.equal(state.admin.coreDream.report, previewReport);
""")


def test_core_editor_history_and_rollback_transitions_clear_preview_without_losing_their_baselines(core_dream_harness: str) -> None:
    _run_studio_js(core_dream_harness, """
  await runCoreDream(true);
  await $("btn-core-edit").click();
  assert.equal(state.admin.coreDream, null);
  assert.equal($("core-dream-preview").hidden, true);
  assert.deepEqual(state.admin.editor.baseline, { version: 4, fingerprint: "fresh-fingerprint" });
  assert.equal($("core-editor-body").value, freshBody);
  assert.equal($("core-editor-form").hidden, false);
  assert.equal($("btn-core-dream-preview").disabled, true);
  const posts = routes.filter(route => route.method === "POST").length;
  assert.equal(await runCoreDream(true), false);
  assert.equal(routes.filter(route => route.method === "POST").length, posts);
  cancelCoreEdit({ restoreFocus: false });
  await runCoreDream(true);
  await selectCoreVersion("current");
  assert.equal(state.admin.coreDream, null);
  await runCoreDream(true);
  state.admin.selectedVersion = "3";
  await beginCoreRollback();
  assert.equal(state.admin.coreDream, null);
  assert.equal($("core-rollback-confirm").hidden, false);
  assert.equal(state.admin.rollback.targetVersion, 3);
  assert.deepEqual(state.admin.rollback.baseline, { version: 4, fingerprint: "fresh-fingerprint" });
  assert.equal(state.admin.rollback.pending, false);
  assert.equal($("btn-core-dream-preview").disabled, true);
  assert.equal(await runCoreDream(true), false);
  cancelCoreRollback({ restoreFocus: false });
  assert.equal(await runCoreDream(true), true);
""")


def test_core_dream_can_preview_and_initialize_an_absent_core(core_dream_harness: str) -> None:
    _run_studio_js(core_dream_harness, """
  state.admin.core = { present: false };
  state.admin.currentSnapshot = null;
  state.admin.currentBody = "";
  state.admin.versions = [];
  const proposal = { ...previewReport, before_version: null, after_version: null, before_chars: 0 };
  handleDream = async payload => payload.dry_run ? proposal : {
    ...appliedReport, status: "initialized", before_version: null, after_version: 1, before_chars: 0,
  };
  const normalRead = handleRead;
  handleRead = async path => {
    if (path === "/api/core-memory/body") return { version: 1, fingerprint: "initialized-fingerprint", body: freshBody };
    if (path === "/api/core-memory/versions?page_size=100") return { total: 1, items: [{ version: 1 }] };
    return normalRead(path);
  };
  syncAdminControls();
  assert.equal(await $("btn-core-dream-preview").click(), true);
  assert.equal(state.admin.currentBody, "");
  assert.equal($("core-body").textContent, "尚无核心记忆。");
  assert.match($("core-dream-metrics").textContent, /0 → 20 字符/);
  assert.equal($("btn-core-dream-apply").disabled, false);
  assert.equal(await $("btn-core-dream-apply").click(), true);
  assert.equal(state.admin.core.present, true);
  assert.deepEqual(state.admin.currentSnapshot, { version: 1, fingerprint: "initialized-fingerprint" });
  assert.equal(state.admin.currentBody, freshBody);
  assert.match($("core-state").textContent, /当前版本 v1/);
  assert.match($("core-dream-status").textContent, /已初始化/);
  assert.equal($("btn-core-initialize").hidden, true);
  assert.equal($("btn-core-edit").hidden, false);
  assert.equal($("btn-core-dream-apply").hidden, true);
""")


@pytest.mark.parametrize("http_status", (401, 403))
def test_core_dream_auth_errors_use_inline_permission_feedback_or_clear_the_session(core_dream_harness: str, http_status: int) -> None:
    _run_studio_js(core_dream_harness, "const httpStatus = " + str(http_status) + ";\n" + """
  handleDream = async () => { const error = new Error("授权失败"); error.status = httpStatus; throw error; };
  assert.equal(await runCoreDream(true), false);
  assert.equal(state.admin.coreBusy, false);
  assert.equal($("btn-core-dream-apply").hidden, true);
  assert.equal(routes.length, 1);
  if (httpStatus === 401) {
    assert.equal(authResets, 1);
    assert.equal(state.admin.coreDream, null);
    assert.equal($("btn-core-dream-preview").hidden, true);
    assert.equal($("core-dream-preview").hidden, true);
  } else {
    assert.equal(authResets, 0);
    assert.equal($("core-dream-error").hidden, false);
    assert.match($("core-dream-error").textContent, /没有自动提炼权限/);
    assert.equal($("btn-core-dream-preview").disabled, false);
  }
""")


def test_studio_p3_javascript_passes_node_syntax_check() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for the Studio P3 syntax contract")
    asset = resources.files("hermes_topic_memory").joinpath("studio_assets", "app.js")
    with resources.as_file(asset) as path:
        result = subprocess.run([node, "--check", str(path)], capture_output=True, text=True, timeout=20, check=False)
    assert result.returncode == 0, result.stderr
