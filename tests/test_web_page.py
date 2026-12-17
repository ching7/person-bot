import json
import re
import subprocess
from pathlib import Path

import pytest

WEB = Path(__file__).resolve().parents[1] / "person_bot" / "web"
NODE = "/opt/homebrew/bin/node"


def test_page_has_all_routes_and_vendor():
    html = (WEB / "admin.html").read_text()
    js = (WEB / "app.js").read_text()
    for src in ("vendor/vue.global.prod.js", "vendor/element-plus.full.min.js", "vendor/element-plus.css", "app.js"):
        assert src in html and (WEB / src.replace("/static/", "")).exists()
    assert 'name="admin-token" content="{{TOKEN}}"' in html
    assert 'v-model="row.worktree"' in js  # spec §11：工作目录可设是否 worktree
    for label in ("待处理", "工单", "对话摘要", "统计", "配置"):
        assert label in js
    navigation = js.split("const PAGES =", 1)[1].split(";", 1)[0]
    assert '["queue",' not in navigation
    for action in ("config", "rollback", "directories", "check-dirs", "pause", "stop", "retry", "end", "requeue",
                   "dismiss", "outbox-retry", "outbox-drop", "probe", "repair", "repair-decide", "choose-repo", "repos/refresh", "close-session"):
        assert f'"{action}"' in js or f"'{action}'" in js, action


@pytest.mark.skipif(not Path(NODE).exists(), reason="没有 node")
def test_page_script_parses():
    r = subprocess.run([NODE, "--check", str(WEB / "app.js")], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    # JS 语法检查不解析 Vue 模板；用随页面发布的编译器检查实际注册的组件。
    code = r"""
const fs = require('node:fs'), vm = require('node:vm');
const root = process.argv[1];
const ctx = vm.createContext({
  console, setTimeout, clearTimeout,
  document: {createElement: () => ({}), querySelector: () => ({content: 'test'}),
    documentElement: {classList: {toggle(){}}}},
  localStorage: {getItem: () => null},
  window: {matchMedia: () => ({matches: false, addEventListener(){}})},
  ElementPlus: {},
});
vm.runInContext(fs.readFileSync(root + '/vendor/vue.global.prod.js', 'utf8'), ctx);
ctx.window.Vue = ctx.Vue;
ctx.Vue.createApp = component => {
  ctx.app = component;
  return {use(){return this}, mount(){}};
};
vm.runInContext(fs.readFileSync(root + '/app.js', 'utf8'), ctx);
const seen = new Set();
function compile(component) {
  if (seen.has(component)) return;
  seen.add(component);
  if (component.template) ctx.Vue.compile(component.template, {
    decodeEntities: value => value, onError(error){throw error},
  });
  Object.values(component.components || {}).forEach(compile);
}
compile(ctx.app);
"""
    r = subprocess.run([NODE, "-e", code, str(WEB)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-3000:]


@pytest.mark.skipif(not Path(NODE).exists(), reason="没有 node")
def test_fmt_dur_cases():
    code = (f"const m=require({json.dumps(str(WEB / 'app.js'))});"
            "console.log(JSON.stringify([41,500,3720,65,null].map(m.fmtDur)))")
    r = subprocess.run([NODE, "-e", code], capture_output=True, text=True)
    assert json.loads(r.stdout) == ["41秒", "8分20秒", "1时02分", "1分05秒", "—"]


@pytest.mark.skipif(not Path(NODE).exists(), reason="没有 node")
def test_duration_units():
    """时长输入回显挑能整除的最大单位；0 用默认单位；上限小的字段不给大单位。"""
    code = (f"const m=require({json.dumps(str(WEB / 'app.js'))});"
            "console.log(JSON.stringify(["
            "m.durUnit(86400, 60), m.durUnit(2592000, 60), m.durUnit(5400, 60), m.durUnit(90, 60),"
            "m.durUnit(0, 86400), m.durUnit(0, 60, 600), m.durUnit(120, 1, 600),"
            "m.durUnits(600).map(x => x[0]), m.fmtDur(86400), m.fmtDur(90000)]))")
    r = subprocess.run([NODE, "-e", code], capture_output=True, text=True)
    assert json.loads(r.stdout) == [86400, 86400, 60, 1, 86400, 60, 60, ["分钟", "秒"], "1天", "1天1时"]


def test_duration_fields_use_dur_input():
    """配置页时长一律用天/小时/分钟/秒的输入，不再让人按秒换算。"""
    js = (WEB / "app.js").read_text()
    for f in ("dm_window_s", "group_window_s", "followup_window_s", "group_context_window_s", "eval_timeout_s",
              "idle_keep_s", "session_keep_s", "gitee_poll_s"):
        assert f'<dur-input v-model="form.{f}"' in js
    assert "（秒）" not in js and "（分钟）" not in js


def test_router_cli_select_disables_unsupported():
    """router CLI 下拉：不能受限运行的项置灰，并显示原因。"""
    js = (WEB / "app.js").read_text()
    assert ":disabled=\"row.key === 'router' && !c.router_ok\"" in js and "c.router_why" in js and "router_cli: form.value.router_cli" in js


def test_page_has_repos_controls():
    js = (WEB / "app.js").read_text()
    for text in ("仓库根目录", "重新拉取", "来自 Gitee 自动拉取", "repos_root"):
        assert text in js, text


def test_empty_state_texts_present():
    js = (WEB / "app.js").read_text()
    for text in ("没有等你处理的事", "最近 48 小时完成", "最近 48 小时没有完成的工单", "全部工单 ›",
                 "今天还没有收到候选"):
        assert text in js, text
    assert "都处理完了。" not in js


def test_theme_switch_present():
    js = (WEB / "app.js").read_text()
    for text in ("pb-theme", "跟随系统", "浅色", "深色"):
        assert text in js, text


def test_theme_storage_guarded():
    """localStorage 每处读写都在带 try 的函数体内（隐私模式下会抛错）。"""
    import re
    js = (WEB / "app.js").read_text()
    uses = [m.start() for m in re.finditer(r"localStorage\.", js)]
    assert uses
    for pos in uses:
        start = js.rfind("function ", 0, pos)
        assert start != -1 and "try" in js[start:pos], js[pos - 80:pos + 40]


def test_pager_shared():
    js = (WEB / "app.js").read_text()
    assert js.count("<el-pagination") == 1
    assert 'layout="total, sizes, prev, pager, next"' in js
    # 工单、对话摘要、统计、白名单、工作目录、Gitee 仓库、环境、版本历史：都用同一个 Pager，且都放在底栏
    assert js.count("<Pager") == 8
    assert js.count('<div class="footbar"><Pager') + js.count('class="footbar"') >= 7
    import re
    for m in re.finditer(r"<Pager", js):
        assert 'class="footbar"' in js[js.rfind("<div", 0, m.start()) - 400:m.start()], js[m.start() - 200:m.start()]


def test_default_theme_light():
    """pb-theme 读不到（或读出无效值、读抛错）时取浅色；<head> 里先按同样口径加 dark 类，避免加载时闪一下深色/浅色。"""
    import re
    js = (WEB / "app.js").read_text()
    m = re.search(r"function loadTheme\(\) \{(.*?)\n  \}", js, re.S)
    assert m and 'localStorage.getItem("pb-theme")' in m.group(1)
    assert m.group(1).count('"light"') == 2  # 无效值 → light；抛错 → light
    html = (WEB / "admin.html").read_text()
    head = html.split("</head>")[0]
    early = head.split('<script src="/static/vendor/')[0]
    assert "pb-theme" in early and "try" in early and 'classList.add("dark")' in early
    assert "prefers-color-scheme: dark" in early
    assert html.index('localStorage.getItem("pb-theme")') < html.index("vendor/vue.global.prod.js")


def test_no_inline_style_sprawl():
    """模板里的零散内联样式收进 class：比改前少一半以上（基线 46 = `grep -c 'style="'`，按行计）。"""
    js = (WEB / "app.js").read_text()
    assert sum('style="' in line for line in js.splitlines()) < 46 / 2


def test_theme_switch_reachable_on_narrow_screen():
    """窄屏不再整个隐藏侧栏（否则主题切换和导航都点不到）。"""
    html = (WEB / "admin.html").read_text()
    narrow = html.split("@media (max-width:900px)")[1].split("</style>")[0]
    assert ".side{display:none}" not in narrow.replace(" ", "")


def test_list_pages_fit_viewport():
    """所有表格（工单、对话摘要、统计、配置各子页）高度跟视口走，底栏紧跟表格：首屏看得到翻页和按钮。"""
    js = (WEB / "app.js").read_text()
    html = (WEB / "admin.html").read_text()
    assert js.count("<el-table ") == js.count(':max-height="height"') == 10
    assert 'addEventListener("resize"' in js and "innerHeight" in js
    assert ".footbar{display:flex" in html and ".pager{margin-left:auto}" in html


def test_config_tabs_share_layout():
    """配置操作共用左上工具栏；底栏只保留分页。"""
    import re
    js = (WEB / "app.js").read_text()
    tpl = js.split("// ---- 配置")[1].split("// ---- 外壳与路由")[0]
    panes = re.split(r"\n<template v-(?:else-)?if=\"tabName === '", tpl)[1:]
    assert len(panes) == 10
    for p in panes:
        assert '<p class="desc">' in p, p[:40]
    toolbar = tpl.split('class="page-actions config-actions"')[1].split('</div>', 1)[0]
    for action in ("saveTab", "addPerson", "addDir", "addEnv", "checkDirs", "refreshRuntime", "probe(null)", "refreshRepos"):
        assert f'@click="{action}"' in toolbar
    for footer in tpl.split('<div class="footbar">')[1:]:
        assert '<el-button' not in footer.split('</div>', 1)[0]
    assert "保存白名单" not in tpl and "检测并保存" not in tpl


def test_tickets_table_fits_1280():
    """工单表列宽合计放得进 1280 宽的内容区（约 1000px），不横向滚动；操作列 ≤250，操作都还在。"""
    import re
    js = (WEB / "app.js").read_text()
    tpl = js.split("// ---- 工单 ----")[1].split("// ---- 对话摘要 ----")[0]
    widths = [int(w) for w in re.findall(r'<el-table-column [^>]*?(?:min-)?width="(\d+)"', tpl)]
    assert len(widths) == 8 and sum(widths) <= 980, widths
    action = re.search(r'<el-table-column label="" width="(\d+)" fixed="right"', tpl)
    assert action and int(action.group(1)) <= 250
    for act in ("copy(row.attach)", "'retry'", "'stop'", "'close-session'"):
        assert act in tpl, act


def test_list_height_recomputed_on_load_and_filter_resize():
    js = (WEB / "app.js").read_text()
    fill = js.split("function useFillHeight")[1].split("// ---- 翻页（")[0]
    assert "ResizeObserver" in fill and "watch(data" in fill and "nextTick(fit)" in fill
    assert 'class="row filters" ref="head"' in js
    assert js.count("= useFillHeight(") == 4


def test_logo_assets_wired():
    import struct
    html = (WEB / "admin.html").read_text()
    js = (WEB / "app.js").read_text()
    assert 'rel="icon"' in html and "/static/favicon-32.png?v=" in html and "/static/favicon.ico?v=" in html
    ico = (WEB / "favicon.ico").read_bytes()
    assert ico[:4] == b"\x00\x00\x01\x00" and ico[4] >= 2  # ICO 文件头，至少两个尺寸
    assert 'rel="apple-touch-icon"' in html and "/static/apple-touch-icon.png" in html
    brand = js[js.index('class="brand"'):][:200]
    assert "<img" in brand
    # 颜色类型 6 = RGBA 透明底；2 = RGB 不透明：iOS 和可遮罩图标会把透明处填黑，要自带底色
    for name, size, color in (("logo.png", 256, 6), ("favicon-16.png", 16, 6), ("favicon-32.png", 32, 6),
                              ("icon-192.png", 192, 6), ("icon-512.png", 512, 6),
                              ("apple-touch-icon.png", 180, 2), ("icon-maskable-512.png", 512, 2)):
        data = (WEB / name).read_bytes()
        assert data[:8] == b"\x89PNG\r\n\x1a\n"
        assert struct.unpack(">II", data[16:24]) == (size, size), name
        assert data[25] == color, name
    assert 'rel="manifest"' in html and "/static/site.webmanifest" in html
    manifest = json.loads((WEB / "site.webmanifest").read_text())
    for icon in manifest["icons"]:   # 清单里列的图标文件都在
        assert (WEB / icon["src"].removeprefix("/static/")).is_file(), icon


@pytest.mark.skipif(not Path(NODE).exists(), reason="没有 node")
def test_ticket_polling_preserves_filters_and_ignores_stale_responses():
    """运行真实组件逻辑：定时刷新、分页竞态、失败保留数据和离页清理。"""
    code = r"""
const fs = require('node:fs'), vm = require('node:vm'), assert = require('node:assert/strict');
const root = process.argv[1];
const mounts = [], unmounts = [], requests = [], intervals = new Map(), timeouts = new Map();
let timerId = 0;
const ctx = vm.createContext({
  console, URLSearchParams,
  setInterval(fn, ms) {const id = ++timerId; intervals.set(id, {fn, ms}); return id},
  clearInterval(id) {intervals.delete(id)},
  setTimeout(fn, ms) {const id = ++timerId; timeouts.set(id, {fn, ms}); return id},
  clearTimeout(id) {timeouts.delete(id)},
  document: {createElement: () => ({}), querySelector: () => ({content: 'test'}),
    documentElement: {classList: {toggle(){}}}},
  localStorage: {getItem: () => null},
  window: {matchMedia: () => ({matches: false, addEventListener(){}}), addEventListener(){}, removeEventListener(){}},
  ElementPlus: {},
  fetch(url) {return new Promise((resolve, reject) => requests.push({url, resolve, reject}))},
});
vm.runInContext(fs.readFileSync(root + '/vendor/vue.global.prod.js', 'utf8'), ctx);
ctx.window.Vue = ctx.Vue;
ctx.Vue.onMounted = fn => mounts.push(fn);
ctx.Vue.onUnmounted = fn => unmounts.push(fn);
ctx.Vue.createApp = component => {ctx.app = component; return {use(){return this}, mount(){}}};
vm.runInContext(fs.readFileSync(root + '/app.js', 'utf8'), ctx);
const page = ctx.app.components.Tickets.setup();
const settle = () => new Promise(resolve => setImmediate(resolve));
const answer = (index, value) => requests[index].resolve({ok: true, json: async () => ({value})});
(async () => {
  mounts.forEach(fn => fn());
  assert.equal(requests.length, 1);
  answer(0, 'initial'); await settle();
  assert.equal(page.data.value.value, 'initial');
  assert.equal(intervals.size, 1, '工单页应持续刷新');
  const poll = [...intervals.values()][0];
  assert.equal(poll.ms, 5000);
  page.q.search = '计费'; page.q.state = 'working'; await settle();
  const debounce = [...timeouts.entries()].find(([, t]) => t.ms === 300);
  assert.ok(debounce); timeouts.delete(debounce[0]); debounce[1].fn();
  answer(1, 'filtered'); await settle();
  page.turn(2, 20); answer(2, 'page2'); await settle();
  poll.fn();
  const query = new URL(requests[3].url, 'http://localhost').searchParams;
  assert.equal(query.get('search'), '计费'); assert.equal(query.get('state'), 'working');
  assert.equal(query.get('page'), '2'); assert.equal(query.get('size'), '20');
  poll.fn(); assert.equal(requests.length, 4, '轮询不能堆叠请求');
  page.turn(3, 20); answer(4, 'newer'); await settle();
  answer(3, 'older'); await settle();
  assert.equal(page.data.value.value, 'newer', '旧响应不能覆盖新页');
  poll.fn(); requests[5].reject(new Error('offline')); await settle();
  assert.equal(page.data.value.value, 'newer'); assert.ok(page.loadError.value);
  poll.fn(); answer(6, 'recovered'); await settle();
  assert.equal(page.loadError.value, ''); assert.equal(page.data.value.value, 'recovered');
  poll.fn();
  page.q.search = 'new filter'; await settle();
  unmounts.forEach(fn => fn());
  assert.equal(intervals.size, 0); assert.equal(timeouts.size, 0);
  answer(7, 'after-unmount'); await settle();
  assert.equal(page.data.value.value, 'recovered');
})().catch(error => {console.error(error); process.exitCode = 1});
"""
    r = subprocess.run([NODE, "-e", code, str(WEB)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-4000:]


def test_mascot_wired_with_router_poses():
    """右下角立绘：router 的每个姿势都有图；worker 的图按 CLI 取，缺图时退回文字牌（同人图不随公开版分发）。"""
    js = (WEB / "app.js").read_text()
    assert '<Mascot v-if="mascotOn" :home="home" @go="go"/>' in js and "Config, Mascot }" in js
    names = lambda const: re.search(rf"const {const} = \[(.*?)\];", js).group(1).replace('"', "").replace(" ", "").split(",")
    poses, fun = names("POSES"), names("FUN_POSES")
    assert {"base", "wave", "think", "dispatch", "cheer", "panic", "wrench", "pause", "sleep", "poke"} == set(poses) and len(fun) >= 6
    for name in [f"router-{p}.webp" for p in poses + fun + ["blink"]] + ["avatar.webp"]:
        data = (WEB / "mascot" / name).read_bytes()
        assert data[:4] == b"RIFF" and data[8:12] == b"WEBP", name
    # worker 的图不保证存在：标准立绘和各工作状态图都有缺图时的退路
    assert names("WORKER_POSES") == ["work", "search", "ask", "wait", "done"]
    assert "'worker-' + w.cli + '.webp'" in js and '@error="missing[w.cli] = true"' in js
    assert "'worker-' + w.cli + '-' + p + '.webp'" in js and "@error=\"missing[w.cli + '-' + p] = true\"" in js
    html = (WEB / "admin.html").read_text()
    assert ".mascot{position:fixed" in html and "prefers-reduced-motion:reduce){.mascot" in html


def test_mascot_blink_overlays_eyes_and_has_switch():
    """眨眼是叠在站姿上的一小块图，不整张换图（整张淡入淡出会闪）；立绘能在侧栏关掉。"""
    js = (WEB / "app.js").read_text()
    assert '<img class="blink" :class="{on: blinking}"' in js and '"blink"' not in re.search(r"const POSES = \[(.*?)\];", js).group(1)
    html = (WEB / "admin.html").read_text()
    assert ".mascot-router>img.blink{z-index:2;transition:none" in html
    assert "transition:opacity 0s .2s" in html   # 旧姿势等新姿势完全显示后再撤
    assert 'localStorage.getItem("pb-mascot-on")' in js and 'class="side-switch"' in js and "setMascotOn(false)" in js


@pytest.mark.skipif(not Path(NODE).exists(), reason="没有 node")
def test_markdown_renders_and_escapes_html():
    """演练场里 worker 的回答按 Markdown 显示；原文里的 HTML 一律转义，链接只认 http(s)。"""
    code = r"""
const { mdHtml } = require(process.argv[1]);
const assert = require('node:assert');
const h = mdHtml('**结论**：用 `a<b>` 即可\n\n- 第一条\n- 第二条 *强调*\n\n1. 甲\n2. 乙\n\n| 列 | 值 |\n| --- | --- |\n| x | 1 |\n\n```\nrm -rf <dir>\n```\n> 引用');
assert.ok(h.includes('<p><b>结论</b>：用 <code>a&lt;b&gt;</code> 即可</p>'), h);
assert.ok(h.includes('<ul><li>第一条</li><li>第二条 <i>强调</i></li></ul>') && h.includes('<ol><li>甲</li><li>乙</li></ol>'), h);
assert.ok(h.includes('<table><thead><tr><th>列</th><th>值</th></tr></thead><tbody><tr><td>x</td><td>1</td></tr></tbody></table>'), h);
assert.ok(h.includes('<pre><code>rm -rf &lt;dir&gt;</code></pre>') && h.includes('<blockquote>引用</blockquote>'), h);
const x = mdHtml('<img src=x onerror=alert(1)> [点我](javascript:alert(1)) [文档](https://a.example/b?c=1&d=2)');
assert.ok(!x.includes('<img') && !x.includes('href="javascript'), x);
assert.ok(x.includes('<a href="https://a.example/b?c=1&amp;d=2" target="_blank" rel="noopener">文档</a>'), x);
assert.strictEqual(mdHtml(''), '');
"""
    r = subprocess.run([NODE, "-e", code, str(WEB / "app.js")], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-2000:]


def test_playground_layout_and_upload_wired():
    js = (WEB / "app.js").read_text()
    for part in ('class="pg-list"', 'class="pg-feed"', 'class="pg-side card"', 'v-html="mdHtml(m.text)"', '@paste="paste"',
                 '@drop.prevent="drop"', 'type="file" multiple hidden', "playground/sessions", "playground/rename", "playground/delete",
                 '<AnswerBox v-if="p.kind === \'answer\'" :p="p" @done="load"'):
        assert part in js, part
    html = (WEB / "admin.html").read_text()
    assert ".pg{display:grid" in html and "practice" not in html and "practice" not in js
