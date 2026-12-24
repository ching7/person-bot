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
    assert 'v-model="d.worktree"' in js  # spec §11：工作目录可设是否 worktree
    navigation = js.split("const PAGES =", 1)[1].split(";", 1)[0]
    assert re.findall(r'\["(\w+)", "([^"]+)"', navigation) == [("work", "工作台"), ("playground", "演练场"), ("stats", "统计"), ("config", "配置")]
    # 每个写操作页面上都还有入口（含这次新增的 owner-reply、missed-take）
    for action in ("config", "rollback", "check-dirs", "pause", "stop", "retry", "end", "requeue", "answer", "owner-reply",
                   "missed-take", "dismiss", "outbox-retry", "outbox-drop", "relay-retry", "relay-dismiss", "owner-todo-done",
                   "probe", "repair", "repair-decide", "choose-repo", "repos/refresh", "close-session", "review-item",
                   "env-test", "env-keygen", "groups/reconcile", "prompt-preview", "playground/send", "playground/share",
                   "playground/rename", "playground/delete"):
        assert f'"{action}"' in js or f"'{action}'" in js, action
    assert 'act("directories"' not in js   # 工作目录并进统一的保存，不再单独提交
    for page in ("workbench", "missed", "ticket", "stats", "reviews", "config", "version", "repos/list", "repairs", "people", "person"):
        assert f'api("{page}"' in js, page
    for gone in ('api("tickets"', 'api("conversations"', 'api("queue"', 'api("home"'):
        assert gone not in js, gone


@pytest.mark.skipif(not Path(NODE).exists(), reason="没有 node")
def test_old_bookmarks_land_on_new_pages():
    """旧地址要能用：首页、工单到工作台，对话摘要到「没接的消息」，配置旧子页到新子页，群的直达地址不变。"""
    cases = {"": "work", "#home": "work", "#tickets": "work", "#queue": "work", "#conversations": "work/missed",
             "#work/missed": "work/missed", "#playground": "playground", "#stats": "stats", "#config": "config/groups",
             "#config/whitelist": "config/people", "#config/agents": "config/models", "#config/messages": "config/limits",
             "#config/runtime": "config/limits", "#config/dirs": "config/dirs", "#config/repos": "config/repos",
             "#config/envs": "config/envs", "#config/prompts": "config/prompts", "#config/history": "config/history",
             "#config/groups/oc_abc": "config/groups/oc_abc", "#config/nope": "config/groups", "#nope": "work"}
    code = (f"const m=require({json.dumps(str(WEB / 'app.js'))});"
            f"console.log(JSON.stringify({json.dumps(list(cases))}.map(m.normRoute)))")
    r = subprocess.run([NODE, "-e", code], capture_output=True, text=True)
    assert dict(zip(cases, json.loads(r.stdout))) == cases
    js = (WEB / "app.js").read_text()
    assert json.loads(subprocess.run([NODE, "-e", f"console.log(JSON.stringify(require({json.dumps(str(WEB / 'app.js'))}).CONFIG_TABS))"],
                                     capture_output=True, text=True).stdout) == [
        "groups", "people", "models", "prompts", "limits", "dirs", "repos", "envs", "history"]
    assert "修改记录" in js and "版本历史" not in js


def test_every_pending_kind_has_a_card_with_its_actions():
    """「等你处理」的每一种（以 views.py 为准）页面都认得，并保留原有操作。"""
    from person_bot.views import PENDING_KINDS
    js = (WEB / "app.js").read_text()
    kinds = set(PENDING_KINDS.values()) | {"unavailable", "stalled", "relay", "owner_todo", "outbox", "repair"}
    names = js.split("const NEED = {", 1)[1].split("};", 1)[0]
    assert set(re.findall(r"(\w+): \[", names)) == kinds
    card = js.split("const NeedCard = {", 1)[1].split("// ---- 工作台", 1)[0]
    for kind in kinds:
        assert f"x.kind === '{kind}'" in card, kind
    for action in ("'retry'", "'end'", "'requeue'", "'dismiss'", "'outbox-retry'", "'outbox-drop'", "'relay-retry'", "'relay-dismiss'",
                   "'owner-todo-done'", "'repair-decide'", '"choose-repo"', '"answer"', '"owner-reply"', "no_code: true", "give_up: true",
                   "directory: d", 'api("repos", { q })'):
        assert action in card, action
    # 这次不做的（原型里标「第二步」的）不出现，也不留占位
    for later in ("答得对", "答得不对", "换个设置重跑", "第二步", "继续追问，会重新打开"):
        assert later not in js, later


@pytest.mark.skipif(not Path(NODE).exists(), reason="没有 node")
def test_page_script_and_components_parse():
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


def test_web_has_no_desktop_assets():
    for name in ["admin.html", "app.js"]:
        content = (WEB / name).read_text().lower()
        assert "mascot" not in content and "scene-place" not in content
    assert not list(WEB.glob("mascot*"))
    assert not (WEB.parent / "scene.py").exists()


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
    """配置页时长一律用天/小时/分钟/秒的输入，不再让人按秒换算；每个时限、并发项都还在。"""
    js = (WEB / "app.js").read_text()
    limits = js.split("const LIMITS = [", 1)[1].split("\n  ];", 1)[0]
    rows = dict(re.findall(r'\["(\w+)", "[^"]+", (\{[^}]*\})', limits))
    for f in ("dm_window_s", "group_window_s", "followup_window_s", "group_context_window_s", "eval_timeout_s",
              "idle_keep_s", "session_keep_s", "gitee_poll_s"):
        assert f in rows and "num" not in rows[f], f
    for f in ("group_context_rounds", "slots_auto", "slots_human"):
        assert "num: true" in rows[f], f
    assert len(rows) == 11
    assert '<dur-input v-else v-model="form[k]"' in js and '<el-input-number v-model="form[k]"' in js
    assert "（秒）" not in js and "（分钟）" not in js


def test_router_cli_select_disables_unsupported():
    """研判的 CLI 下拉：不能受限运行的项置灰，并能看到原因。"""
    js = (WEB / "app.js").read_text()
    assert ":disabled=\"row.key === 'router' && !c.router_ok\"" in js and "c.router_why" in js
    keys = js.split("const CONF_KEYS = {", 1)[1].split("};", 1)[0]
    for k in ("router_cli", "router_model", "router_effort", "worker_cli", "worker_model", "worker_effort", "probe_model"):
        assert f'"{k}"' in keys, k
    assert "runtime.pending" in js and "新设置等当前研判结束后应用" in js   # router 待生效提示


def test_page_has_repos_controls():
    js = (WEB / "app.js").read_text()
    for text in ("克隆位置", "重新拉取", "来自 Gitee 自动拉取", "repos_root", "全部仓库里还有", "按顶层组筛选"):
        assert text in js, text


def test_config_keeps_every_editable_item():
    """后端允许改的每一项，配置页都有地方改、保存时都会带上。"""
    from person_bot.admin import EDITABLE
    js = (WEB / "app.js").read_text()
    conf = js.split("// ---- 配置", 1)[1].split("// ---- 外壳与路由", 1)[0]
    limits = re.findall(r'\["(\w+)", "[^"]+", \{', conf.split("const LIMITS = [", 1)[1].split("\n  ];", 1)[0])
    prompts = re.findall(r'key: "(\w+)"', conf.split("const PROMPT_FIELDS = [", 1)[1].split("];", 1)[0])
    keys = set(re.findall(r'"(\w+)"', conf.split("const CONF_KEYS = {", 1)[1].split("};", 1)[0])) | set(limits) | set(prompts)
    assert keys == EDITABLE
    for used in ("d.kind", "d.worktree", "d.description", "d.gitee_repo", "form.repos_root", "form.whitelist", "form.environments",
                 "setGroup(group.chat_id, {receive: v})", "setGroup(group.chat_id, {directory: v || null})",
                 "setGroup(group.chat_id, {note: v})", "setProbeModel(c.name, v)", "group.left_at", "genKey", "testEnv(e)",
                 "askRepair(c.name)", "decideRepair(row, true)", "rollback(h.version)", "showPreview"):
        assert used in conf, used


def test_empty_state_texts_present():
    js = (WEB / "app.js").read_text()
    for text in ("没有等你处理的事", "新完成的也都看过了", "没有符合条件的工单", "这段时间找过你的消息都接了", "还没有演练",
                 "这段时间没有结束的工单", "这一期没有达到阈值的项", "没有符合条件的仓库", "原文已过 7 天保留期"):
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


@pytest.mark.skipif(not Path(NODE).exists(), reason="没有 node")
def test_long_config_lists_turn_pages():
    """配置里的长列表都翻页，共用底部一个翻页条；页码超出范围时退到最近的一页。"""
    js = (WEB / "app.js").read_text()
    conf = js.split("const ConfPage = {", 1)[1].split("// ---- 外壳与路由", 1)[0]
    assert conf.count("<el-pagination") == 1 and js.count("<el-pagination") == 1 and "<el-table" not in js
    sizes = js.split("const PAGE_SIZE = {", 1)[1].split("}", 1)[0]
    assert re.findall(r"(\w+): \d+", sizes) == ["groups", "people", "models", "limits", "dirs", "repos", "envs", "history"]
    assert conf.count("in pg.rows") == 8
    for own in ("form.whitelist.splice(pg.from + i, 1)", "form.directories.splice(pg.from + i, 1)",
                "form.environments.splice(pg.from + i, 1)", "editEnv(pg.from + i)"):   # 删改的是整个列表里的那一个，不是当前页的第几个
        assert own in conf, own
    code = (f"const m=require({json.dumps(str(WEB / 'app.js'))});const a=[...Array(47).keys()];"
            "const f=(l,p,n)=>{const r=m.pageRows(l,p,n);return [r.rows[0]??null,r.rows.length,r.from,r.to,r.page,r.pages]};"
            "console.log(JSON.stringify([f(a,undefined,10),f(a,5,10),f(a,9,10),f(a.slice(0,40),5,10),f([],3,10),f(a,0,10)]))")
    r = subprocess.run([NODE, "-e", code], capture_output=True, text=True)
    assert json.loads(r.stdout) == [[0, 10, 0, 10, 1, 5], [40, 7, 40, 47, 5, 5], [40, 7, 40, 47, 5, 5],
                                    [30, 10, 30, 40, 4, 4], [None, 0, 0, 0, 1, 1], [0, 10, 0, 10, 1, 5]]


def test_config_text_starts_on_one_line():
    """配置页标题、组标题和每一行从同一条竖线开始：列表是平的，不再套一层带内边距的框；右边的按钮跟内容对齐。"""
    html = (WEB / "admin.html").read_text()
    assert not re.search(r"(^|\})\.grp\{", html, re.M)
    assert re.search(r"\.cf-h\{[^}]*padding:8px var\(--edge,24px\) 8px 24px", html)
    assert re.search(r"\.cf-b\{[^}]*padding:8px 24px 24px", html) and re.search(r"\.rr\{[^}]*padding:0 24px", html)
    for bar in ("pgb", "sv"):
        assert re.search(r"\." + bar + r"\{[^}]*var\(--edge,24px\)[^}]*24px", html), bar
    assert ".dir{display:grid;grid-template-columns:minmax(0,1fr) 280px" in html   # 类型、开关和仓库输入框在同一列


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


def test_pages_fit_one_screen_and_scroll_inside():
    """整页不滚：页面撑满内容面板，列表、来龙去脉、幕后、配置内容、仓库列表各自滚动。"""
    html = (WEB / "admin.html").read_text().replace(" ", "")
    assert "body{margin:0;height:100%;overflow:hidden" in html
    for root in (".wb{flex:1;min-height:0;display:grid", ".st{flex:1;min-height:0;display:grid", ".cf{flex:1;min-height:0;display:grid"):
        assert root in html, root
    for area in (".wl-scroll{flex:1;min-height:0;overflow-y:auto", ".feed{flex:1;min-height:0;overflow-y:auto",
                 ".wp{min-height:0;overflow-y:auto", ".cf-b{flex:1;min-height:0;overflow-y:auto",
                 ".rp-l{flex:1;min-height:0;overflow-y:auto", ".xs{flex:1;min-height:0;overflow-y:auto"):
        assert area in html, area
    narrow = html.split("@media(max-width:900px)")[1]
    assert ".st{overflow-y:auto" in narrow   # 手机上统计页允许单列滚动
    assert ".wb.detail.wl{display:none}" in narrow and ".back{display:inline-grid!important}" in narrow


def test_config_pages_share_one_save_bar():
    """九个子页都在；修改统一走底部保存条（改了几处、放弃、保存），各子页不再有自己的保存按钮。"""
    js = (WEB / "app.js").read_text()
    conf = js.split("const ConfPage = {", 1)[1].split("// ---- 外壳与路由", 1)[0]
    tpl = conf.split("template: `", 1)[1]
    for tab in ("groups", "prompts", "repos", "people", "models", "limits", "dirs", "envs"):
        assert f"tabName === '{tab}'" in tpl, tab
    assert "rollback(h.version)" in tpl   # 第九个：修改记录
    bar = tpl.split('<footer v-if="diff" class="sv"', 1)[1].split("</footer>", 1)[0]
    assert "有 ' + diff + ' 处修改还没保存" in bar and '@click="discard"' in bar and '@click="save"' in bar
    assert tpl.count('@click="save"') == 1 and "保存白名单" not in tpl and "检测并保存" not in tpl
    head = tpl.split('<header class="cf-h">', 1)[1].split("</header>", 1)[0]
    for action in ("reconcile", "probe(null)", "showPreview", "checkDirs", "refreshRepos", "addEnv"):
        assert f'@click="{action}"' in head, action
    # 冲突和校验失败：表单留着，原因写在保存条上；离开前提醒
    assert "r.status === 409" in conf and "for (const k of mine) next[k] = form.value[k]" in conf
    assert "没有保存：" in conf and "r.data.checks" in conf
    assert "unsaved.value = n" in conf and "beforeunload" in js and "处修改还没保存，离开会丢掉" in js


def test_workbench_fits_1100_and_keeps_ticket_operations():
    """工作台三栏在 1280 宽放得下，1180 以下收成两栏（幕后浮在上面）；工单的操作都还在。"""
    html = (WEB / "admin.html").read_text()
    js = (WEB / "app.js").read_text()
    wide = re.search(r"\.wb\{[^}]*grid-template-columns:(\d+)px minmax\(0,1fr\) (\d+)px\}", html)
    assert wide and int(wide.group(1)) + int(wide.group(2)) + 224 + 360 <= 1280   # 侧栏 224，中间至少留 360
    assert "@media (max-width:1180px){\n  .wb,.wb.nopanel{grid-template-columns:310px minmax(0,1fr)}" in html
    work = js.split("const WorkPage = {", 1)[1].split("// ---- 演练场", 1)[0]
    for part in ("op('retry'", "op('stop'", "op('close-session'", '<Cmd v-if="t.attach && t.session_alive" :text="t.attach"/>',
                 "t.build", "PR_STATE[p.state]", "sentText(e.sent)", '<NeedCard :key="cur.key"', "其他会话还有",
                 "加入白名单并处理", "这里不显示消息原文"):
        assert part in work, part


def test_external_text_is_escaped_before_rendering():
    """页面上所有 v-html 只有三处：图标，以及经 mdHtml 转义后的 worker 文字。提问原文、群名、人名一律按纯文本插值。"""
    js = (WEB / "app.js").read_text()
    assert sorted(set(re.findall(r'v-html="([^"]*)"', js))) == ["ICONS[name] || ''", "mdHtml(e.text)", "mdHtml(m.text)"]
    assert '<div v-if="e.text !== null" class="b q pre">{{ e.text }}</div>' in js
    assert "innerHTML" not in js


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


HARNESS = r"""
const fs = require('node:fs'), vm = require('node:vm'), assert = require('node:assert/strict');
const root = process.argv[1];
const mounts = [], unmounts = [], requests = [], intervals = new Map(), timeouts = new Map(), stored = {};
let timerId = 0;
const ctx = vm.createContext({
  console, URLSearchParams, Date,
  setInterval(fn, ms) {const id = ++timerId; intervals.set(id, {fn, ms}); return id},
  clearInterval(id) {intervals.delete(id)},
  setTimeout(fn, ms) {const id = ++timerId; timeouts.set(id, {fn, ms}); return id},
  clearTimeout(id) {timeouts.delete(id)},
  document: {createElement: () => ({}), querySelector: () => ({content: 'test', scrollIntoView(){}}), hidden: false,
    addEventListener(){}, removeEventListener(){}, documentElement: {classList: {toggle(){}}}},
  localStorage: {getItem: k => (k in stored ? stored[k] : null), setItem(k, v) {stored[k] = v}, removeItem(k) {delete stored[k]}},
  window: {matchMedia: () => ({matches: false, addEventListener(){}}), addEventListener(){}, removeEventListener(){}, innerWidth: 1440},
  ElementPlus: {ElMessage: {error(){}, success(){}, info(){}, warning(){}}, ElMessageBox: {confirm: async () => true}},
  fetch(url, init) {return new Promise((resolve, reject) => requests.push({url, init, resolve, reject}))},
});
vm.runInContext(fs.readFileSync(root + '/vendor/vue.global.prod.js', 'utf8'), ctx);
ctx.window.Vue = ctx.Vue;
ctx.Vue.onMounted = fn => mounts.push(fn);
ctx.Vue.onUnmounted = fn => unmounts.push(fn);
ctx.Vue.createApp = component => {ctx.app = component; return {use(){return this}, mount(){}}};
vm.runInContext(fs.readFileSync(root + '/app.js', 'utf8'), ctx);
const settle = async () => {for (let i = 0; i < 4; i++) await new Promise(resolve => setImmediate(resolve))};
const same = (a, b, why) => assert.equal(JSON.stringify(a), JSON.stringify(b), why);   // 组件在另一个上下文里跑，数组不能直接比
const answer = (index, value, status) => requests[index].resolve({ok: !status || status < 400, status: status || 200, json: async () => value});
"""


@pytest.mark.skipif(not Path(NODE).exists(), reason="没有 node")
def test_workbench_refresh_keeps_selection_drafts_and_ignores_stale_responses():
    """运行真实组件逻辑：列表定时刷新不打断筛选、选中和草稿；详情轮询不堆叠、旧响应不覆盖新选中的、失败保留数据、离页清理。"""
    code = HARNESS + r"""
const row = (id, extra) => ({id, short: 'T-' + id, title: '工单' + id, who: '周航', prs: [], stage: 'working', stage_label: '执行中', worker: 'qa', cli: 'claude', at: 100, ...extra});
const list = (...items) => ({now: 1000, items, missed: 0});
const need = (id) => ({key: 'answer:' + id, kind: 'answer', group: 'need', ticket: row(id, {question: '问' + id}), where: '研发群', chat: '研发群', since: 900});
const run = (id) => ({key: 't:' + id, kind: 'ticket', group: 'run', ticket: row(id), where: '质检群', chat: '质检群', since: 950, step: '在查'});
const reloads = [];
const props = ctx.Vue.reactive({data: list(need('a'), need('b'), run('c')), tab: 'ticket', reload: async () => { reloads.push(1); }});
const page = ctx.app.components.WorkPage.setup(props, {emit(){}});
const detail = (id, n) => ({ticket: row(id), events: Array.from({length: n}, (_, i) => ({type: 'report', at: i, text: 'x'})), prs: [], now: 1000});
(async () => {
  mounts.forEach(fn => fn());
  assert.equal(intervals.size, 1, '详情要持续刷新');
  const poll = [...intervals.values()][0];
  assert.equal(poll.ms, 5000);
  same(page.groups.value.map(g => g.rows.length), [2, 1, 0]);
  // 连点两件：先发的详情后到，不能盖住后选中的
  page.select(page.groups.value[0].rows[0]); await settle();
  page.select(page.groups.value[0].rows[1]); await settle();
  assert.equal(requests.length, 2);
  assert.ok(requests[0].url.includes('ticket?id=a') && requests[1].url.includes('ticket?id=b'));
  answer(1, detail('b', 2)); await settle();
  answer(0, detail('a', 5)); await settle();
  assert.equal(page.shown.value.ticket.id, 'b');
  // 写了一半的草稿、筛选、选中：列表刷新（换一份数据）后都还在
  page.drafts['answer:b'] = '写了一半';
  page.q.value = '工单'; page.chat.value = '研发群';
  props.data = list(need('a'), need('b'), run('c'), run('d')); await settle();
  assert.equal(page.cur.value.key, 'answer:b'); assert.equal(page.drafts['answer:b'], '写了一半');
  assert.equal(page.q.value, '工单'); assert.equal(page.chat.value, '研发群');
  same(page.groups.value.map(g => g.rows.length), [2, 0, 0], '会话筛选仍然生效');
  assert.equal(page.elsewhere.value, 0);
  // 这件事换了组（答完进了正在处理）：仍然跟着同一张工单
  page.chat.value = '';
  props.data = list(need('a'), {...run('b'), chat: '研发群'}, run('c')); await settle();
  assert.equal(page.cur.value.key, 't:b');
  // 轮询：失败保留已有内容，恢复后更新
  poll.fn(); await settle();
  requests[requests.length - 1].reject(new Error('offline')); await settle();
  assert.equal(page.shown.value.events.length, 2);
  poll.fn(); await settle();
  answer(requests.length - 1, detail('b', 3)); await settle();
  assert.equal(page.shown.value.events.length, 3);
  // 处理完一件：刷新列表
  await page.done(false); assert.equal(reloads.length, 1);
  // 离开页面：停止轮询，晚到的响应不再生效
  poll.fn(); await settle();
  const late = requests.length - 1;
  unmounts.forEach(fn => fn());
  assert.equal(intervals.size, 0);
  answer(late, detail('b', 9)); await settle();
  assert.equal(page.shown.value.events.length, 3);
})().catch(error => {console.error(error); process.exitCode = 1});
"""
    r = subprocess.run([NODE, "-e", code, str(WEB)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-4000:]


@pytest.mark.skipif(not Path(NODE).exists(), reason="没有 node")
def test_config_save_counts_changes_and_survives_conflict():
    """运行真实组件逻辑：改了几处数得对；版本冲突时自己改的留着、其余换成最新的，再保存只带自己改的那几项。"""
    code = HARNESS + r"""
const config = (version, extra) => ({version, whitelist: [{name: '周航', open_id: 'ou_1', gitee: null}], groups: [], directories: [], environments: [],
  router_cli: 'claude', router_model: '', router_effort: '', worker_cli: {}, worker_model: {}, worker_effort: {}, probe_model: {},
  team_communication: '', team_scope: '', team_delivery: '', router_rules: '', dm_window_s: 7200, group_window_s: 7200, followup_window_s: 0,
  group_context_window_s: 3600, group_context_rounds: 8, eval_timeout_s: 120, slots_auto: 4, slots_human: 2, idle_keep_s: 1800,
  session_keep_s: 2592000, gitee_poll_s: 60, repos_root: '/r', ...extra});
const payload = (version, extra) => ({config: config(version, extra), team_defaults: {team_communication: '默认沟通'}, clis: [], probe: [], history: [], groups: [], repos: {}});
const page = ctx.app.components.ConfPage.setup(ctx.Vue.reactive({tab: 'limits', sub: ''}), {emit(){}});
(async () => {
  mounts.forEach(fn => fn()); await settle();
  answer(0, payload(5)); await settle();
  assert.equal(page.diff.value, 0, '没改过不该有修改');
  page.form.value.team_communication = '默认沟通';   // 和内置默认一字不差：不算修改
  assert.equal(page.diff.value, 0);
  page.form.value.slots_auto = 6;
  page.form.value.whitelist.push({name: '许宁', open_id: 'ou_2', gitee: null});
  page.form.value.whitelist.splice(0, 1);            // 删第一个人：算一处，不因为后面的人挪了位置多算
  page.setGroup('oc_1', {receive: 'all'});
  assert.equal(page.diff.value, 4);
  page.setGroup('oc_1', {receive: 'mention'});       // 改回默认：这一处就没了
  assert.equal(page.diff.value, 3);
  const before = requests.length;
  page.save(); await settle();
  const sent = JSON.parse(requests[before].init.body);
  assert.equal(requests[before].init.headers['X-Admin-Token'], 'test');
  assert.equal(sent.base_version, 5);
  same(Object.keys(sent.changes).sort(), ['slots_auto', 'whitelist']);
  answer(before, {error: '已被别人改过'}, 409); await settle();
  answer(before + 1, payload(6, {slots_human: 3, slots_auto: 5})); await settle();   // 别处改了两项，其中一项和我撞了
  assert.equal(page.form.value.slots_auto, 6, '自己改的留着');
  assert.equal(page.form.value.slots_human, 3, '没碰的换成最新的');
  assert.equal(page.form.value.whitelist[0].open_id, 'ou_2');
  assert.ok(page.problem.value.includes('v6')); assert.equal(page.diff.value, 3);
  page.save(); await settle();
  const again = JSON.parse(requests[before + 2].init.body);
  assert.equal(again.base_version, 6); same(Object.keys(again.changes).sort(), ['slots_auto', 'whitelist']);
  answer(before + 2, {error: '目录不存在：/x'}, 400); await settle();
  assert.ok(page.problem.value.includes('目录不存在')); assert.equal(page.form.value.slots_auto, 6, '校验失败也不丢修改');
  page.discard(); assert.equal(page.diff.value, 0); assert.equal(page.form.value.slots_auto, 5);
})().catch(error => {console.error(error); process.exitCode = 1});
"""
    r = subprocess.run([NODE, "-e", code, str(WEB)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-4000:]


@pytest.mark.skipif(not Path(NODE).exists(), reason="没有 node")
def test_stat_and_list_helpers():
    """统计页和上一期比的那句话：没有更早的数据就照实说；配置页数「改了几处」；列表上的「多久之前」。"""
    code = (f"const m=require({json.dumps(str(WEB / 'app.js'))});"
            "console.log(JSON.stringify([m.deltaText('count',8,5),m.deltaText('count',3,5),m.deltaText('count',5,5),m.deltaText('count',5,undefined),"
            "m.deltaText('pct',0.81,0.75),m.deltaText('pct',0.5,0.5),m.deltaText('pct',null,0.5),m.deltaText('dur',240,360),m.deltaText('dur',600,590),"
            "m.deltaText('dur',900,null),m.countDiff({a:1,b:{c:'',d:[1,2]}},{a:1,b:{c:null,d:[1,3]},e:'x'}),m.countDiff({a:{x:1}},{}),"
            "[5,90,7200,200000].map(m.shortAgo)]))")
    r = subprocess.run([NODE, "-e", code], capture_output=True, text=True)
    assert json.loads(r.stdout) == ["比上一期多 3 张", "比上一期少 2 张", "和上一期持平", "没有更早的数据",
                                    "比上一期高 6 个百分点", "和上一期持平", "没有更早的数据", "比上一期快 2分00秒", "和上一期持平",
                                    "没有更早的数据", 2, 1, ["刚刚", "1 分钟", "2 小时", "2 天"]]


def test_version_shown_and_explained():
    js = (WEB / "app.js").read_text()
    for part in ('api("version")', "重启后更新", "ver.core", "ver.web", "ver.releases", "wb.version.stale", "t.build"):
        assert part in js, part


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
    for part in ('class="wb play"', 'aria-label="演练列表"', 'class="feed pg-feed"', 'aria-label="幕后"', 'v-html="mdHtml(m.text)"',
                 '@paste="paste"', '@drop.prevent="drop"', 'type="file" multiple hidden', "playground/sessions", "playground/rename",
                 "playground/delete", "playground/share", "playground/groups",
                 '<NeedCard v-for="p in (data && data.pending) || []"'):
        assert part in js, part
    html = (WEB / "admin.html").read_text()
    assert ".wb.play{grid-template-columns" in html and "practice" not in html and "practice" not in js


@pytest.mark.skipif(not Path(NODE).exists(), reason="没有 node")
def test_workbench_groups_fold_and_show_a_few_first():
    """运行真实组件逻辑：每组先显示 5 件，可以再显示、收起、折叠；折叠记在浏览器里；筛选和自动打开的那件不会藏着。"""
    code = HARNESS + r"""
stored['pb-work-fold'] = 'done';
const row = (id) => ({id, short: 'T-' + id, title: '工单' + id, who: '周航', prs: [], stage: 'ended', stage_label: '', worker: 'qa', cli: 'claude', at: 100});
const make = (group, kind, n) => Array.from({length: n}, (_, i) => ({key: group + i, kind, group, ticket: row(group + i), where: '研发群', chat: i ? '研发群' : '质检群', since: 900}));
const items = [...make('need', 'answer', 7), ...make('run', 'ticket', 3), ...make('done', 'ticket', 59)];
const props = ctx.Vue.reactive({data: {now: 1000, items, missed: 0}, tab: 'ticket', reload: async () => {}});
const page = ctx.app.components.WorkPage.setup(props, {emit(){}});
const g = (k) => page.groups.value.find(x => x.k === k), shown = () => page.groups.value.map(x => x.shown.length);
(async () => {
  same(shown(), [5, 3, 0], '上次折叠的已完成仍然折叠');
  same(page.groups.value.map(x => x.rows.length), [7, 3, 59], '标题上仍是总数');
  same([g('need').rest, g('run').rest, g('run').long], [2, 0, false]);
  page.toggleGroup(g('done')); same(shown(), [5, 3, 5]); assert.ok(!stored['pb-work-fold']);
  page.showMore(g('done')); assert.equal(g('done').shown.length, 25); assert.ok(g('done').long);
  page.showLess(g('done')); assert.equal(g('done').shown.length, 5); assert.ok(!g('done').long);
  page.toggleGroup(g('need')); same(shown(), [0, 3, 5]); assert.equal(stored['pb-work-fold'], 'need');
  // 筛选时全部展开；筛选中的折叠不记下来，清掉筛选回到原来的样子
  page.q.value = '工单'; await settle(); same(shown(), [5, 3, 5]);
  page.toggleGroup(g('run')); same(shown(), [5, 0, 5]); assert.equal(stored['pb-work-fold'], 'need');
  page.q.value = ''; await settle(); same(shown(), [0, 3, 5]);
  // 打开一件没显示出来的：展开它的组，显示到它
  page.select(g('need').rows[6]); await settle(); assert.equal(g('need').shown.length, 7);
  page.select(g('done').rows[30]); await settle(); assert.equal(g('done').shown.length, 31);
})().catch(error => {console.error(error); process.exitCode = 1});
"""
    r = subprocess.run([NODE, "-e", code, str(WEB)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-4000:]


@pytest.mark.skipif(not Path(NODE).exists(), reason="没有 node")
def test_config_pages_follow_removals_links_and_search():
    """运行真实组件逻辑：删掉的是当前页那一个；最后一页删空退一页；群链接和搜设置翻到目标所在的页；定时检测算一处修改。"""
    code = HARNESS + r"""
const people = Array.from({length: 21}, (_, i) => ({name: '人' + i, open_id: 'ou_' + i, gitee: null}));
const groups = Array.from({length: 30}, (_, i) => ({chat_id: 'oc_' + i, name: '群' + i}));
const cfg = {version: 5, whitelist: people, groups: [], directories: [], environments: [], probe_model: {}, probe_auto: false};
const props = ctx.Vue.reactive({tab: 'groups', sub: 'oc_20'});
const page = ctx.app.components.ConfPage.setup(props, {emit(_, to) {props.tab = to.split('/')[1]}});
(async () => {
  mounts.forEach(fn => fn()); await settle();
  answer(0, {config: cfg, team_defaults: {}, clis: [], probe: [], history: [], groups, repos: {}}); await settle();
  assert.equal(page.pg.value.page, 2); assert.equal(page.group.value.chat_id, 'oc_20');
  props.tab = 'people'; await settle();
  same([page.pg.value.pages, page.pg.value.rows.length], [3, 10]);
  page.turn(3); same(page.pg.value.rows.map(p => p.name), ['人20']);
  page.form.value.whitelist.splice(page.pg.value.from, 1);
  same([page.pg.value.page, page.pg.value.pages], [2, 2]); assert.equal(page.diff.value, 1);
  page.discard();
  page.form.value.probe_auto = true; assert.equal(page.diff.value, 1);
  page.q.value = 'PR 状态'; page.openHit(page.found.value[0]); await settle();
  assert.equal(page.tabName.value, 'limits'); assert.equal(page.pg.value.page, 2);
  assert.ok(page.pg.value.rows.some(([, rows]) => rows.some(r => r[0] === 'gitee_poll_s')));
})().catch(error => {console.error(error); process.exitCode = 1});
"""
    r = subprocess.run([NODE, "-e", code, str(WEB)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-4000:]
