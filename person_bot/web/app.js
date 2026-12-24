/* person-bot 后台（Vue 3 + Element Plus，无构建）。四页：工作台、演练场、统计、配置。数据来自 /api/*，写操作带 X-Admin-Token。 */

// ---- 纯函数（node 测试也用） ----
function fmtDur(s) {
  if (s === null || s === undefined || isNaN(s)) return "—";
  s = Math.max(0, Math.round(s));
  if (s < 60) return s + "秒";
  if (s < 3600) return Math.floor(s / 60) + "分" + String(s % 60).padStart(2, "0") + "秒";
  if (s < 86400) return Math.floor(s / 3600) + "时" + String(Math.floor((s % 3600) / 60)).padStart(2, "0") + "分";
  return Math.floor(s / 86400) + "天" + (s % 86400 >= 3600 ? Math.floor((s % 86400) / 3600) + "时" : "");
}
// 时长输入的单位：能整除的最大单位，0 用默认单位；max 限定可选单位（研判超时最多 600 秒就不给「天」）
const DUR_UNITS = [["天", 86400], ["小时", 3600], ["分钟", 60], ["秒", 1]];
function durUnits(max) { return DUR_UNITS.filter(([, u]) => !max || u <= max); }
function durUnit(s, fallback, max) {
  const units = durUnits(max).map(([, u]) => u);
  if (!s) return units.includes(fallback) ? fallback : units[units.length - 1];
  return units.find(u => s % u === 0) || 1;
}
function fmtPct(x) { return x === null || x === undefined ? "—" : Math.round(x * 100) + "%"; }
function fmtTime(t) {
  if (!t) return "—";
  const d = new Date(t * 1000), now = new Date();
  const hm = String(d.getHours()).padStart(2, "0") + ":" + String(d.getMinutes()).padStart(2, "0");
  return d.toDateString() === now.toDateString() ? hm : (d.getMonth() + 1) + "-" + d.getDate() + " " + hm;
}

// 把 worker 回答里的 Markdown 转成 HTML（工作台、演练场用；提问和回答都是外部内容，只经这里进 v-html）。先整体转义再加标签，所以原文里的 HTML 不会被执行；链接只认 http(s)。
function mdHtml(src) {
  const esc = (t) => t.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  const inline = (t) => {
    const codes = [];
    t = t.replace(/`([^`\n]+)`/g, (_, c) => { codes.push(c); return "\u0000" + (codes.length - 1) + "\u0000"; });
    t = t.replace(/\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>')
      .replace(/(^|[\s（(：:，,])(https?:\/\/[^\s<）)，。]+)/g, '$1<a href="$2" target="_blank" rel="noopener">$2</a>')
      .replace(/\*\*([^*\n]+)\*\*/g, "<b>$1</b>").replace(/(^|[^*])\*([^*\s][^*\n]*)\*(?!\*)/g, "$1<i>$2</i>");
    return t.replace(/\u0000(\d+)\u0000/g, (_, i) => "<code>" + codes[+i] + "</code>");
  };
  const lines = esc(String(src || "")).replace(/\r\n?/g, "\n").split("\n");
  const out = [];
  let i = 0, para = [];
  const flush = () => { if (para.length) { out.push("<p>" + para.map(inline).join("<br>") + "</p>"); para = []; } };
  const cells = (l) => l.replace(/^\s*\|/, "").replace(/\|\s*$/, "").split("|").map(c => c.trim());
  while (i < lines.length) {
    const l = lines[i];
    let m;
    if (/^\s*```/.test(l)) {
      flush(); const body = []; i++;
      while (i < lines.length && !/^\s*```/.test(lines[i])) body.push(lines[i++]);
      i++; out.push("<pre><code>" + body.join("\n") + "</code></pre>");
    } else if ((m = /^(#{1,6})\s+(.*)$/.exec(l))) {
      flush(); out.push("<h" + Math.min(6, m[1].length + 2) + ">" + inline(m[2]) + "</h" + Math.min(6, m[1].length + 2) + ">"); i++;
    } else if (/^\s*\|.*\|\s*$/.test(l) && i + 1 < lines.length && /^\s*\|?[\s:|-]*-[\s:|-]*\|?\s*$/.test(lines[i + 1])) {
      flush(); const head = cells(l); i += 2; const rows = [];
      while (i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i])) rows.push(cells(lines[i++]));
      out.push("<table><thead><tr>" + head.map(c => "<th>" + inline(c) + "</th>").join("") + "</tr></thead><tbody>" +
        rows.map(r => "<tr>" + r.map(c => "<td>" + inline(c) + "</td>").join("") + "</tr>").join("") + "</tbody></table>");
    } else if (/^\s*([-*]|\d+[.、)])\s+/.test(l)) {
      flush(); const ordered = /^\s*\d/.test(l), items = [];
      while (i < lines.length && /^\s*([-*]|\d+[.、)])\s+/.test(lines[i])) items.push(lines[i++].replace(/^\s*([-*]|\d+[.、)])\s+/, ""));
      out.push((ordered ? "<ol>" : "<ul>") + items.map(t => "<li>" + inline(t) + "</li>").join("") + (ordered ? "</ol>" : "</ul>"));
    } else if (/^\s*&gt;\s?/.test(l)) {
      flush(); const q = [];
      while (i < lines.length && /^\s*&gt;\s?/.test(lines[i])) q.push(lines[i++].replace(/^\s*&gt;\s?/, ""));
      out.push("<blockquote>" + q.map(inline).join("<br>") + "</blockquote>");
    } else if (!l.trim()) { flush(); i++; } else { para.push(l); i++; }
  }
  flush();
  return out.join("");
}

// 命令面板的模糊匹配：按顺序命中每个字符（子序列）。连续命中、词首命中加分，跳过的字符扣分；不中返回 -1
function fuzzy(text, query) {
  const t = String(text || "").toLowerCase(), q = String(query || "").toLowerCase().replace(/\s+/g, "");
  if (!q) return 0;
  let score = 0, from = 0, streak = 0;
  for (const ch of q) {
    const i = t.indexOf(ch, from);
    if (i < 0) return -1;
    streak = i === from && from > 0 ? streak + 1 : 0;
    score += 1 + streak * 2 + (i === 0 || " /·#-_".includes(t[i - 1]) ? 3 : 0) - Math.min(i - from, 5) * 0.2;
    from = i + 1;
  }
  return score;
}


// 旧地址 → 现在的四页。#home、#tickets 到工作台，#conversations 到「没接的消息」，#config/<旧子页> 到对应的新子页
const CONFIG_TABS = ["groups", "people", "models", "prompts", "limits", "dirs", "repos", "envs", "history"];
const CONFIG_ALIAS = { whitelist: "people", messages: "limits", agents: "models", router: "models", cli: "models", runtime: "limits",
  slots: "limits", gitee: "repos" };
function normRoute(hash) {
  const [page, a, b] = String(hash || "").replace(/^#/, "").split("/");
  if (page === "conversations" || (page === "work" && a === "missed")) return "work/missed";
  if (page === "playground" || page === "stats") return page;
  if (page === "config") {
    const tab = CONFIG_TABS.includes(CONFIG_ALIAS[a] || a) ? CONFIG_ALIAS[a] || a : "groups";
    return "config/" + tab + (tab === "groups" && b ? "/" + b : "");
  }
  return "work";
}

// 配置页「有几处修改」：逐项比较两份表单，数不一样的叶子。空串和没填算一样
function countDiff(a, b) {
  if (a && b && typeof a === "object" && typeof b === "object") {
    let n = 0;
    for (const k of new Set([...Object.keys(a), ...Object.keys(b)])) n += countDiff(a[k], b[k]);
    return n;
  }
  return (a == null ? "" : a) === (b == null ? "" : b) ? 0 : 1;
}

// 翻页：第 page 页（从 1 数）的那几行。页码超出范围时退到最近的一页（删掉最后一页仅有的一行之后）
function pageRows(list, page, size) {
  const total = list.length, pages = Math.max(1, Math.ceil(total / size)), at = Math.min(Math.max(1, page || 1), pages), from = (at - 1) * size;
  return { rows: list.slice(from, from + size), from, to: Math.min(total, from + size), page: at, pages, size, total };
}

// 统计页每个指标和上一期比的那句话。prev 没有（上一期开始时还没有数据）就照实说，不硬算
function deltaText(kind, cur, prev) {
  if (prev === undefined || prev === null || cur === null || cur === undefined) return "没有更早的数据";
  if (kind === "pct") {
    const d = Math.round(cur * 100) - Math.round(prev * 100);
    return d ? "比上一期" + (d > 0 ? "高 " : "低 ") + Math.abs(d) + " 个百分点" : "和上一期持平";
  }
  if (kind === "dur") {
    const d = Math.round(cur - prev);
    return Math.abs(d) < 30 ? "和上一期持平" : "比上一期" + (d < 0 ? "快 " : "慢 ") + fmtDur(Math.abs(d));
  }
  const d = cur - prev;
  return d ? "比上一期" + (d > 0 ? "多 " : "少 ") + Math.abs(d) + " 张" : "和上一期持平";
}

// 列表里「多久之前」的短写法
function shortAgo(s) {
  s = Math.max(0, s || 0);
  if (s < 60) return "刚刚";
  if (s < 3600) return Math.floor(s / 60) + " 分钟";
  if (s < 86400) return Math.floor(s / 3600) + " 小时";
  return Math.floor(s / 86400) + " 天";
}

if (typeof module !== "undefined") module.exports = { fmtDur, fmtPct, durUnit, durUnits, mdHtml, fuzzy, normRoute, countDiff, pageRows, deltaText, shortAgo, CONFIG_TABS };

if (typeof window !== "undefined" && window.Vue) (function () {
  const { createApp, reactive, ref, computed, onMounted, onUnmounted, watch, nextTick } = Vue;
  const { ElMessage, ElMessageBox } = ElementPlus;
  const TOKEN = document.querySelector('meta[name="admin-token"]').content;

  // 主题三档：auto 跟随系统，light / dark 固定；默认 light。选择存 localStorage（读写都可能抛错，吞掉）
  const THEMES = [["auto", "跟随系统", "monitor"], ["light", "浅色", "sun"], ["dark", "深色", "moon"]];
  const mq = window.matchMedia("(prefers-color-scheme: dark)");
  const reduceMotion = () => window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  function loadTheme() {
    try { const t = localStorage.getItem("pb-theme"); return THEMES.some(([k]) => k === t) ? t : "light"; }
    catch (e) { return "light"; }
  }
  // 其余存在浏览器里的小状态（侧栏折叠、幕后面板、看过哪些已完成的工单）都走这两个
  function lsGet(k) { try { return localStorage.getItem(k); } catch (e) { return null; } }
  function lsSet(k, v) { try { if (v === null) localStorage.removeItem(k); else localStorage.setItem(k, v); } catch (e) { /* 不存也能用 */ } }
  const theme = Vue.ref(loadTheme());
  const applyDark = () => {
    const dark = theme.value === "dark" || (theme.value === "auto" && mq.matches);
    document.documentElement.classList.toggle("dark", dark);
    const meta = document.querySelector('meta[name="theme-color"]');   // 浏览器标题栏、PWA 状态栏跟着换色
    if (meta) meta.content = dark ? "#0F0F11" : "#F4F4F2";
  };
  // 切换时给全页加一小段颜色过渡（.theming），换完撤掉，平时不拖慢悬停之类的即时反馈
  let themingTimer;
  function setTheme(t) {
    const root = document.documentElement;
    theme.value = t; lsSet("pb-theme", t);
    if (!reduceMotion()) {
      root.classList.add("theming");
      clearTimeout(themingTimer); themingTimer = setTimeout(() => root.classList.remove("theming"), 360);
    }
    applyDark();
  }
  applyDark(); mq.addEventListener("change", applyDark);

  async function api(name, query) {
    const qs = query ? "?" + new URLSearchParams(Object.entries(query).filter(([, v]) => v !== "" && v != null)) : "";
    const r = await fetch("/api/" + name + qs);
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || r.status);
    return d;
  }
  // 写操作。post 把结果原样交回（配置保存要自己处理冲突和校验失败）；act 失败时直接提示并抛出
  async function post(name, body) {
    const r = await fetch("/api/" + name, {
      method: "POST", headers: { "Content-Type": "application/json", "X-Admin-Token": TOKEN },
      body: JSON.stringify(body || {}),
    });
    return { ok: r.ok, status: r.status, data: await r.json().catch(() => ({})) };
  }
  async function act(name, body, okText) {
    const r = await post(name, body);
    if (!r.ok) { ElMessage.error(r.data.error || "操作失败（" + r.status + "）"); throw new Error(r.data.error); }
    if (okText) ElMessage.success(okText);
    return r.data;
  }
  function copy(text) {
    navigator.clipboard.writeText(text).then(() => ElMessage.success("已复制"), () => ElMessage.error("复制失败"));
  }
  async function confirm(text) {
    try { await ElMessageBox.confirm(text, "确认", { confirmButtonText: "确定", cancelButtonText: "取消", type: "warning" }); return true; }
    catch (e) { return false; }
  }
  const narrow = () => window.innerWidth <= 900;

  // 别的页面带着筛选跳到工作台（统计页点群、点人、看没接的；配置页看某个群的工单；命令面板打开一张工单）
  const jump = reactive({ n: 0, tab: "ticket", chat: "", q: "", pick: null, days: 7, open: "" });
  function toWork(o) { Object.assign(jump, { tab: "ticket", chat: "", q: "", pick: null, days: 7, open: "" }, o, { n: jump.n + 1 }); }
  // 配置页还没保存的修改数：离开前要提醒
  const unsaved = ref(0);

  const WORKER = { coding: "编码", qa: "问答", summary: "群总结" };
  const CLI_STATUS = { warn: "身份异常", broken: "跑不通", missing: "未安装", error: "出错", timeout: "超时" };
  const REPAIR_STATE = { fixed: ["已修复", "success"], failed: ["修复失败", "danger"], pending: ["等待确认", "warning"], manual: ["需人工处理", "warning"],
    approved: ["等待执行", "primary"], running: ["执行中", "primary"], rejected: ["已拒绝", "info"], resolved: ["已自行恢复", "info"] };
  const END = { completed: "已完成", merged: "PR 已合并", closed: "PR 已关闭", dropped: "无需处理", stopped: "已停止", failed: "失败" };
  // 「等你处理」的每一种：[名称, 色调]。种类以 views.py 的 home / workbench 为准
  const NEED = { answer: ["等你回答", ""], review: ["等你审阅", "info"], blocked: ["受阻", "warn"], failed: ["失败", "bad"],
    delivery: ["投递失败", "bad"], unavailable: ["研判失败", "warn"], outbox: ["回复没发出去", "bad"], choose_repo: ["选仓库", ""],
    relay: ["结果没送到", "bad"], stalled: ["疑似卡住", "warn"], owner_todo: ["等你决定", ""], repair: ["CLI 修复确认", "warn"] };
  const UNAVAILABLE = { timeout: "研判服务多次超时，没有给出决定", policyChanged: "规则已变更",
    relayDropped: "消息多次送进研判服务都没被确认，已移出研判" };
  const SENT = { sent: "已发出", pending: "等待发送", failing: "发送失败，重试中", dropped: "没发出去", withdrawn: "已撤回" };
  const PR_STATE = { opened: "等待合并", merged: "已合并", closed: "已关闭" };
  const prLabel = (url) => { const n = (url || "").split("/").pop(); return /^\d+$/.test(n) ? "!" + n : url; };
  const plain = (s) => String(s || "").replace(/[*`#>|]/g, "").replace(/\s+/g, " ").trim();

  // ---- 图标：内联 SVG，24 网格、1.5 描边、颜色跟随文字 ----
  const ICONS = {
    inbox: '<path d="M22 12h-6l-2 3h-4l-2-3H2"/><path d="M5.5 5.1 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.5-6.9A2 2 0 0 0 16.8 4H7.2a2 2 0 0 0-1.7 1.1z"/>',
    flask: '<path d="M9 3h6"/><path d="M10 3v6.5L4.6 18.4A1.7 1.7 0 0 0 6.1 21h11.8a1.7 1.7 0 0 0 1.5-2.6L14 9.5V3"/>',
    ticket: '<path d="M3 9V7a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2v2a3 3 0 0 0 0 6v2a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-2a3 3 0 0 0 0-6z"/><path d="M14 5v2M14 11v2M14 17v2"/>',
    chart: '<path d="M3 3v18h18"/><path d="M8 17v-5M13 17V8M18 17v-9"/>',
    sliders: '<path d="M4 6h8M16 6h4M4 12h2M10 12h10M4 18h10M18 18h2"/><circle cx="14" cy="6" r="2"/><circle cx="8" cy="12" r="2"/><circle cx="16" cy="18" r="2"/>',
    groups: '<path d="M21 12a8 8 0 0 1-8 8H4l1.8-3.2A8 8 0 1 1 21 12z"/>',
    people: '<circle cx="10" cy="8" r="3.5"/><path d="M3.5 20a6.5 6.5 0 0 1 11-4.7"/><path d="m15.5 18.5 2 2 3.5-4"/>',
    models: '<rect x="6" y="6" width="12" height="12" rx="2"/><path d="M9.5 3v3M14.5 3v3M9.5 18v3M14.5 18v3M3 9.5h3M3 14.5h3M18 9.5h3M18 14.5h3"/>',
    prompts: '<path d="M4 6h16M4 11h16M4 16h9"/>',
    limits: '<circle cx="12" cy="12" r="8.5"/><path d="M12 7.5V12l3 2"/>',
    dirs: '<path d="M3 7a2 2 0 0 1 2-2h4l2 2.5h8a2 2 0 0 1 2 2V17a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>',
    repos: '<circle cx="7" cy="5.5" r="2"/><circle cx="7" cy="18.5" r="2"/><circle cx="17" cy="8.5" r="2"/><path d="M7 7.5v9M17 10.5c0 3.5-10 2-10 6"/>',
    envs: '<rect x="4" y="4" width="16" height="6.5" rx="1.5"/><rect x="4" y="13.5" width="16" height="6.5" rx="1.5"/><path d="M8 7.2h.01M8 16.7h.01"/>',
    history: '<path d="M4 12a8 8 0 1 0 2.5-5.8L4 8.5"/><path d="M4 4v4.5h4.5M12 8v4l2.5 2"/>',
    search: '<circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/>',
    refresh: '<path d="M20 11a8 8 0 0 0-14.3-4.3L4 8.5"/><path d="M4 4v4.5h4.5"/><path d="M4 13a8 8 0 0 0 14.3 4.3L20 15.5"/><path d="M20 20v-4.5h-4.5"/>',
    chevron: '<path d="m9 6 6 6-6 6"/>',
    back: '<path d="m15 6-6 6 6 6"/>',
    external: '<path d="M7 17 17 7"/><path d="M8 7h9v9"/>',
    check: '<path d="m5 12.5 4.5 4.5L19 7.5"/>',
    x: '<path d="M6 6l12 12M18 6 6 18"/>',
    sun: '<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/>',
    moon: '<path d="M20 14.5A8 8 0 0 1 9.5 4a8 8 0 1 0 10.5 10.5z"/>',
    monitor: '<rect x="3" y="4" width="18" height="12" rx="2"/><path d="M8 20h8M12 16v4"/>',
    sidebar: '<rect x="3" y="4" width="18" height="16" rx="2.5"/><path d="M9 4v16"/>',
    panel: '<rect x="3" y="4" width="18" height="16" rx="2.5"/><path d="M15 4v16"/>',
    copy: '<rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V6a2 2 0 0 1 2-2h9"/>',
    info: '<circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 7.8v.1"/>',
    keyboard: '<rect x="2" y="6" width="20" height="12" rx="2"/><path d="M6 10h.01M10 10h.01M14 10h.01M18 10h.01M7 14h10"/>',
    plus: '<path d="M12 5v14M5 12h14"/>',
    pencil: '<path d="M4 20h4L19 9l-4-4L4 16z"/><path d="m13.5 6.5 4 4"/>',
    clip: '<path d="m21 11-8.6 8.6a5.5 5.5 0 0 1-7.8-7.8l8.6-8.6a3.7 3.7 0 0 1 5.2 5.2l-8.5 8.5a1.8 1.8 0 0 1-2.6-2.6l7.9-7.9"/>',
    download: '<path d="M12 4v11M7 11l5 5 5-5M5 20h14"/>',
    pause: '<path d="M9 5v14M15 5v14"/>',
    play: '<path d="M7 4.5v15l12-7.5z"/>',
    done: '<circle cx="12" cy="12" r="9"/><path d="m8 12.5 3 3 5-6"/>',
  };
  const Icon = {
    props: { name: String, size: { type: Number, default: 16 } },
    setup: () => ({ ICONS }),
    template: `<svg class="ic" :width="size" :height="size" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" v-html="ICONS[name] || ''"></svg>`,
  };

  // 说明收进 ⓘ：只在不看会误操作的地方用
  const Tip = {
    components: { Icon },
    props: ["t"],
    template: `<el-tooltip :content="t" placement="top"><span class="tip" tabindex="0" role="img" :aria-label="t"><Icon name="info" :size="13"/></span></el-tooltip>`,
  };

  // 空状态：图标 + 一句话
  const Empty = {
    components: { Icon },
    props: ["text", "icon"],
    template: `<div class="empty"><span class="empty-ic"><Icon :name="icon || 'inbox'" :size="20"/></span><span>{{ text }}</span></div>`,
  };

  // 骨架屏：首屏数据没到时占位
  const Skeleton = {
    template: `<div class="sk" role="status" aria-label="加载中"><div class="sk-line w40"></div><div class="sk-block h220"></div><div class="sk-block h132"></div></div>`,
  };

  const Cmd = {
    components: { Icon },
    props: ["text"],
    methods: { copy },
    template: `<span class="cmd" v-if="text"><code :title="text">{{ text }}</code><button @click="copy(text)" title="复制" aria-label="复制命令"><Icon name="copy" :size="13"/></button></span>`,
  };

  // ---- 时长输入：数字 + 单位，存的仍是秒。回显挑能整除的最大单位；换单位时数字不变、按新单位解释 ----
  const DurInput = {
    inheritAttrs: false,
    props: { modelValue: Number, min: { type: Number, default: 0 }, max: Number, unit: { type: Number, default: 60 } },
    emits: ["update:modelValue"],
    setup(props, { emit }) {
      const units = computed(() => durUnits(props.max));
      const unit = ref(durUnit(props.modelValue, props.unit, props.max));
      let mine = null;  // 自己刚发出的值：回流时不重挑单位
      watch(() => props.modelValue, v => { if (v !== mine) unit.value = durUnit(v, props.unit, props.max); mine = null; });
      const num = computed(() => (props.modelValue || 0) / unit.value);
      function set(n, u = unit.value) {
        let v = Math.round((n || 0) * u);
        v = Math.max(props.min, props.max ? Math.min(props.max, v) : v);
        unit.value = v % u ? durUnit(v, u, props.max) : u;   // 夹到上下限后不再整除就换单位
        mine = v;
        emit("update:modelValue", v);
      }
      const lo = computed(() => Math.ceil(props.min / unit.value));
      const hi = computed(() => props.max ? Math.floor(props.max / unit.value) : Infinity);
      return { units, unit, num, set, lo, hi };
    },
    template: `<span class="dur-input"><el-input-number :model-value="num" @update:model-value="set" size="small" :min="lo" :max="hi" :precision="0" v-bind="$attrs"/>
<el-select :model-value="unit" @update:model-value="u => set(num, u)" size="small" aria-label="单位" class="un"><el-option v-for="[label, u] in units" :key="u" :label="label" :value="u"/></el-select></span>`,
  };

  // 暂停 / 恢复处理：运行状态面板和命令面板共用，暂停前都要确认
  async function setPaused(on) {
    if (on && !(await confirm("暂停后不再派工、研判、投递和回话，消息照常接收。确认暂停？"))) return false;
    await act("pause", { on }, on ? "已暂停处理" : "已恢复处理");
    return true;
  }

  // ---- 一件「等你处理」的事和它的操作。工作台底部和演练场共用；种类与 NEED 一一对应，每种保留原有的全部操作 ----
  const NeedCard = {
    components: { Icon },
    props: ["x", "drafts", "now", "told"],   // told：受阻或失败的原因上面的经过里刚写过，卡片不再重复。drafts：按 key 存没发出去的草稿，切走再回来、列表刷新都还在
    emits: ["done"],
    setup(props, { emit }) {
      const busy = ref(""), found = ref([]), searching = ref(false), dir = ref("");
      const t = computed(() => props.x.ticket);
      const text = computed({ get: () => props.drafts[props.x.key] || "", set: (v) => { props.drafts[props.x.key] = v; } });
      const rec = computed(() => (["answer", "blocked"].includes(props.x.kind) && t.value && t.value.recommend) || "");
      // 做完一件：advance 为真时上层自动打开下一件
      async function run(name, body, okText, ask, advance = true) {
        if (busy.value || (ask && !(await confirm(ask)))) return;
        busy.value = name;
        try { await act(name, body, okText); delete props.drafts[props.x.key]; emit("done", advance); }
        catch (e) { emit("done", false); /* act 已提示；多半是别处先处理了，刷新后这件事会消失 */ }
        finally { busy.value = ""; }
      }
      const id = () => ({ ticket_id: t.value.id });
      // 回答和受阻答复：话直接交给 worker。受阻走飞书私聊答复的同一条路（owner-reply）
      const reply = (said) => run(props.x.kind === "answer" ? "answer" : "owner-reply", { ...id(), text: said }, "已交给 worker");
      const send = () => { if (text.value.trim()) reply(text.value.trim()); };
      const choose = (body, okText, ask) => run("choose-repo", { ...id(), ...body }, okText, ask);
      let seq = 0;   // 只认最后一次搜索的结果，先发后到的旧响应丢掉
      async function search(q) {
        const mine = ++seq;
        if (!q.trim()) { found.value = []; return; }
        searching.value = true;
        try { const d = await api("repos", { q }); if (mine === seq) found.value = d.repos; }
        catch (e) { if (mine === seq) found.value = []; }
        finally { if (mine === seq) searching.value = false; }
      }
      return { NEED, UNAVAILABLE, busy, found, searching, dir, t, text, rec, run, id, reply, send, choose, search, fmtDur, prLabel };
    },
    template: `
<div class="ask" :class="NEED[x.kind][1]">
  <div class="k">{{ NEED[x.kind][0] }}<template v-if="x.kind === 'owner_todo' && x.where"> · 来自 {{ x.where }}</template></div>
  <div class="x" v-if="x.kind === 'answer' || x.kind === 'choose_repo'">{{ t.question }}</div>
  <div class="x" v-else-if="(x.kind === 'blocked' || x.kind === 'failed') && !told">{{ t.summary || '没有说明原因' }}</div>
  <div class="x" v-else-if="x.kind === 'review'">PR <span class="mono">{{ t.prs.map(prLabel).join('、') }}</span> 已开，等你审阅。<div v-if="t.summary" class="more">{{ t.summary }}</div></div>
  <div class="x" v-else-if="x.kind === 'delivery'">消息多次没能送进 worker 的会话。</div>
  <div class="x" v-else-if="x.kind === 'stalled'">已经 {{ fmtDur(now - x.since) }} 没有任何活动（工具调用、步骤汇报），可能卡住，也可能在跑长命令。进终端看一眼。
    <div v-if="x.error" class="more mono">画面报错：{{ x.error }}</div></div>
  <div class="x" v-else-if="x.kind === 'unavailable'">{{ UNAVAILABLE[x.reason] || x.reason }}
    <div class="more">涉及 {{ x.people.map(p => p[0] + ' ' + p[1] + ' 条').join('、') }}<template v-if="x.where">，发在{{ x.where }}</template>。</div></div>
  <div class="x" v-else-if="x.kind === 'outbox'">这条回复发了 {{ x.failures || '几' }} 次都没成功。<div class="more mono">{{ x.error }}</div></div>
  <div class="x" v-else-if="x.kind === 'relay'">研判服务没收到这张工单的报告，结果还没告诉对方。</div>
  <div class="x" v-else-if="x.kind === 'owner_todo'">{{ x.text }}</div>
  <div class="x" v-else-if="x.kind === 'repair'">本机 CLI「{{ x.name }}」探测失败：{{ x.fault }}
    <div v-if="x.cause" class="more">原因：{{ x.cause }}</div>
    <pre v-if="x.commands.length" class="prompt-default">{{ x.commands.join("\\n") }}</pre>
    <div v-if="x.risk" class="more">风险：{{ x.risk }}</div></div>
  <p v-if="rec" class="rec"><b>推荐：</b>{{ rec }}</p>

  <template v-if="x.kind === 'answer' || x.kind === 'blocked'">
    <div class="row" v-if="rec || x.kind === 'blocked'">
      <el-button v-if="rec" type="primary" :loading="busy === 'answer' || busy === 'owner-reply'" @click="reply('按推荐办：' + rec)">按推荐</el-button>
      <el-button v-if="x.kind === 'blocked'" :loading="busy === 'retry'" @click="run('retry', id(), '已安排重试', null, false)"><Icon name="refresh" :size="14"/>重试</el-button></div>
    <el-input v-model="text" type="textarea" :autosize="{minRows: 1, maxRows: 6}" maxlength="2000" :disabled="!!busy"
      :placeholder="(rec ? '或者自己写，' : '写下你的答复，') + '⌘ / Ctrl + Enter 发送'" aria-label="答复这张工单" data-reply
      @keydown.ctrl.enter.prevent="send" @keydown.meta.enter.prevent="send"/>
    <div class="row" v-if="text.trim()"><el-button :loading="!!busy" @click="send">发送</el-button><span class="hint">直接交给 worker，群里看不到</span></div>
  </template>
  <div v-else-if="x.kind === 'review'" class="row">
    <el-button type="primary" tag="a" :href="t.prs[0]" target="_blank" rel="noopener"><Icon name="external" :size="14"/>打开 PR {{ prLabel(t.prs[0]) }}</el-button>
    <el-button :loading="busy === 'end'" @click="run('end', id(), '工单已结束', '确认结束这张工单？PR 不受影响。')">结束工单</el-button></div>
  <div v-else-if="x.kind === 'failed' || x.kind === 'delivery' || x.kind === 'stalled'" class="row">
    <el-button type="primary" :loading="busy === 'retry'" @click="run('retry', id(), '已安排重试', null, false)"><Icon name="refresh" :size="14"/>重试</el-button></div>
  <template v-else-if="x.kind === 'choose_repo'">
    <div class="row">
      <el-button v-for="c in x.candidates" :key="c" :disabled="!!busy" @click="choose({repo: c}, '已选 ' + c)">{{ c }}</el-button>
      <el-button text :disabled="!!busy" @click="choose({no_code: true}, '已改为问答')">不涉及代码</el-button>
      <el-button text :disabled="!!busy" @click="choose({give_up: true}, '已放弃', '放弃后工单结束，并告诉发起人「这件事先不处理」，确认？')">放弃</el-button></div>
    <div class="row pick">
      <el-select class="pickrepo" filterable remote :remote-method="search" :loading="searching" :model-value="''" placeholder="搜其他仓库" aria-label="搜其他仓库"
        no-data-text="输入仓库名或说明里的词" @change="v => v && choose({repo: v}, '已选 ' + v)">
        <el-option v-for="r in found" :key="r.path" :value="r.path" :label="r.path"><div class="opt"><span :title="r.desc">{{ r.path }}</span><em v-if="r.local">本地有</em></div></el-option></el-select>
      <el-select v-if="x.directories.length" class="pickrepo" v-model="dir" clearable placeholder="或者选一个工作目录" aria-label="选工作目录" @change="d => d && choose({directory: d}, '已选目录')">
        <el-option v-for="d in x.directories" :key="d.path" :value="d.path" :label="d.path"><div class="opt"><span class="mono">{{ d.path }}</span><em :title="d.description">{{ d.description }}</em></div></el-option></el-select></div>
  </template>
  <div v-else-if="x.kind === 'unavailable'" class="row">
    <el-button type="primary" :loading="busy === 'requeue'" @click="run('requeue', {trigger_ids: x.trigger_ids, decision_id: x.decision_id}, '已重新排队研判')">重新研判</el-button>
    <el-button :disabled="!!busy" @click="run('dismiss', {decision_id: x.decision_id}, '已忽略', '忽略后这 ' + x.trigger_ids.length + ' 条消息不再处理，确认？')">忽略</el-button></div>
  <div v-else-if="x.kind === 'outbox'" class="row">
    <el-button type="primary" :loading="busy === 'outbox-retry'" @click="run('outbox-retry', {key: x.outbox_key}, '已安排重发')">重发</el-button>
    <el-button :disabled="!!busy" @click="run('outbox-drop', {key: x.outbox_key}, '已丢弃', '丢弃后对方收不到这条回复，确认？')">丢弃</el-button></div>
  <div v-else-if="x.kind === 'relay'" class="row">
    <el-button type="primary" :loading="busy === 'relay-retry'" @click="run('relay-retry', {msg_id: x.msg_id}, '已重新送给研判服务')">重新送给研判服务</el-button>
    <el-button :disabled="!!busy" @click="run('relay-dismiss', {msg_id: x.msg_id}, '已忽略')">忽略</el-button></div>
  <div v-else-if="x.kind === 'owner_todo'" class="row">
    <el-button type="primary" :disabled="!!busy" @click="run('owner-todo-done', {todo_id: x.todo_id, choice: 0}, '已按「' + x.options[0] + '」处理')">{{ x.options[0] }}</el-button>
    <el-button :disabled="!!busy" @click="run('owner-todo-done', {todo_id: x.todo_id, choice: 1}, '已按「' + x.options[1] + '」处理')">{{ x.options[1] }}</el-button></div>
  <div v-else-if="x.kind === 'repair'" class="row">
    <el-button type="primary" :disabled="!!busy" @click="run('repair-decide', {id: x.repair_id, approve: true}, '已同意，稍后执行', '在本机依次执行：\\n' + x.commands.join('\\n'))">同意执行</el-button>
    <el-button :disabled="!!busy" @click="run('repair-decide', {id: x.repair_id, approve: false}, '已拒绝')">拒绝</el-button></div>
</div>`,
  };

  // ---- 工作台：左边按状态分组的列表，中间一件事的来龙去脉，右边幕后 ----
  // 已完成工单的「新」标记只存在浏览器里：since 之后结束、还没点开过的算新
  function loadSeen() {
    let v = null;
    try { v = JSON.parse(lsGet("pb-done-seen") || "null"); } catch (e) { /* 存坏了就重来 */ }
    if (!v || typeof v.since !== "number" || !Array.isArray(v.ids)) { v = { since: Date.now() / 1000, ids: [] }; lsSet("pb-done-seen", JSON.stringify(v)); }
    return v;
  }
  let jumpSeen = 0;
  const FEW = 5, STEP = 20;   // 每个分组先显示几件；点「再显示」一次多显示几件
  const WorkPage = {
    components: { Icon, Cmd, NeedCard, Skeleton },
    props: ["data", "tab", "reload"],
    emits: ["go"],
    setup(props, { emit }) {
      const q = ref(""), chat = ref(""), pick = ref(null), sel = ref(""), selTicket = ref(""), detail = ref(false);
      const panel = ref(lsGet("pb-work-panel") !== "0" && window.innerWidth > 1180);
      const drafts = reactive({}), open = reactive({}), seen = reactive(loadSeen());
      const feed = ref(null), info = ref(null);
      const now = computed(() => (props.data ? props.data.now : Date.now() / 1000));
      const saveSeen = () => lsSet("pb-done-seen", JSON.stringify({ since: seen.since, ids: seen.ids.slice(-300) }));

      // 列表上的一行：标题、一句现状、谁、在哪、多久了
      function view(x) {
        const t = x.ticket, n = NEED[x.kind] || ["", ""];
        let title = t ? t.title : "", line = "";
        if (x.kind === "ticket") {
          line = x.group === "run" ? x.step || (t.stage === "cloning" ? "正在克隆仓库" : "执行中") : x.group === "queue" ? "排队中"
            : (t.stage === "idle" ? "已答复，等后续消息" : END[t.end_reason] || "已结束") + (t.summary ? " · " + plain(t.summary) : "");
        } else if (x.kind === "answer" || x.kind === "choose_repo") line = t.question || n[0];
        else if (x.kind === "review") line = "PR " + t.prs.map(prLabel).join("、") + " 等你审阅";
        else if (x.kind === "blocked" || x.kind === "failed") line = n[0] + "：" + (plain(t.summary) || "没有说明原因");
        else if (x.kind === "delivery") line = "消息没能送进 worker 的会话";
        else if (x.kind === "stalled") line = "已经 " + shortAgo(now.value - x.since) + "没有活动";
        else if (x.kind === "unavailable") { title = x.trigger_ids.length + " 条消息没能研判"; line = UNAVAILABLE[x.reason] || x.reason; }
        else if (x.kind === "outbox") { title = t ? t.title : "一条回复"; line = "回复没发出去：" + (x.error || ""); }
        else if (x.kind === "relay") { title = t ? t.title : "一份工单报告"; line = "结果还没告诉对方"; }
        else if (x.kind === "owner_todo") { title = x.title; line = x.text; }
        else if (x.kind === "repair") { title = "修复 " + x.name; line = x.fault; }
        const who = t ? t.who : x.kind === "unavailable" ? x.people.map((p) => p[0]).join("、") : "";
        const short = t ? t.short : x.short || "";
        const isNew = x.group === "done" && t.at > seen.since && !seen.ids.includes(t.id);
        const meta = [short, who, x.where, t && t.prs.length ? "PR " + prLabel(t.prs[t.prs.length - 1]) : ""].filter(Boolean).join(" · ");
        return { key: x.key, group: x.group, kind: x.kind, raw: x, t, title, line, who, meta, chat: x.chat, isNew,
          when: x.group === "done" ? fmtTime(t.at) : shortAgo(now.value - x.since),
          dot: n[1] === "bad" ? "bad" : n[1] === "warn" ? "warn" : x.group === "need" ? "need" : x.group === "run" ? "run" : x.group === "queue" ? "queued" : "",
          text: [short, title, who, x.where, line, t ? WORKER[t.worker] + " " + t.cli + " " + (t.directory || "") : ""].join(" ").toLowerCase() };
      }
      const items = computed(() => (props.data ? props.data.items.map(view) : []));
      const terms = computed(() => q.value.trim().toLowerCase().split(/\s+/).filter(Boolean));
      const inScope = (v) => (!chat.value || v.chat === chat.value) && (!pick.value || (v.t && pick.value.includes(v.t.short)));
      const hit = (v) => inScope(v) && terms.value.every((w) => v.text.includes(w));
      const filtering = computed(() => !!(terms.value.length || chat.value || pick.value));
      const rowsOf = (...g) => items.value.filter((v) => g.includes(v.group) && hit(v));
      const groups = computed(() => [{ k: "need", n: "等你处理", rows: rowsOf("need") }, { k: "run", n: "正在处理", rows: rowsOf("run", "queue") },
        { k: "done", n: "已完成", rows: rowsOf("done") }].map((g) => {
        const folded = !!(filtering.value ? foldNow : fold)[g.k], n = limit[g.k] || FEW;
        return { ...g, folded, rows: g.rows, shown: folded ? [] : g.rows.slice(0, n), rest: folded ? 0 : Math.max(0, g.rows.length - n), long: !folded && n > FEW && g.rows.length > FEW };
      }));
      // 折叠哪几组记在浏览器里。筛选时先全部展开，免得搜到的藏在折叠的组里；筛选中的折叠只管这一次
      const fold = reactive(Object.fromEntries((lsGet("pb-work-fold") || "").split(",").filter(Boolean).map((k) => [k, true]))), foldNow = reactive({}), limit = reactive({});
      function toggleGroup(g) {
        (filtering.value ? foldNow : fold)[g.k] = !g.folded;
        if (!filtering.value) lsSet("pb-work-fold", Object.keys(fold).filter((k) => fold[k]).join(",") || null);
      }
      const showMore = (g) => { limit[g.k] = (limit[g.k] || FEW) + STEP; };
      const showLess = (g) => { limit[g.k] = FEW; };
      watch(filtering, () => { for (const k of Object.keys(foldNow)) delete foldNow[k]; });
      // 从别处打开的那件（自动下一件、命令面板）可能还没显示出来：展开它所在的组，显示到它为止
      function reveal(v) {
        const g = groups.value.find((x) => x.rows.some((r) => r.key === v.key));
        if (!g) return;
        if (g.folded) toggleGroup(g);
        limit[g.k] = Math.max(limit[g.k] || FEW, g.rows.findIndex((r) => r.key === v.key) + 1);
      }
      const need = computed(() => items.value.filter((v) => v.group === "need"));
      const fresh = computed(() => items.value.filter((v) => v.isNew));
      const elsewhere = computed(() => (chat.value || pick.value) && props.tab === "ticket" ? need.value.filter((v) => !inScope(v)).length : 0);

      // ---- 没接的消息：找过小助手或你、但没开工单的。只有摘要 ----
      const missed = ref(null), days = ref(7), busy = ref("");
      let mseq = 0;   // 只认最后一次请求的结果
      async function loadMissed() { const mine = ++mseq; try { const d = await api("missed", { days: days.value }); if (mine === mseq) missed.value = d; } catch (e) { /* 留着上次的 */ } }
      const HOW = { "@bot": "@了小助手", "@本人": "@了你本人", "私聊": "私聊小助手" };
      const mrows = computed(() => ((missed.value && missed.value.rows) || []).map((m) => ({ ...m, key: "m:" + m.id, title: m.who + " " + (HOW[m.how] || m.how),
        reason: UNAVAILABLE[m.reason] || m.reason, line: "没接：" + (UNAVAILABLE[m.reason] || m.reason || m.result), text: [m.who, m.where, m.reason, m.result].join(" ").toLowerCase() }))
        .filter((m) => (!chat.value || m.chat === chat.value) && terms.value.every((w) => m.text.includes(w))));
      async function take(m, grant) {
        if (busy.value) return;
        busy.value = m.key;
        try {
          const r = await act("missed-take", { trigger_id: m.id, grant });
          if (r.added) ElMessage[r.requeued ? "success" : "warning"]("已把 " + r.added + " 加入白名单" + (r.requeued ? "，这条消息重新研判" : "。这条消息没有重新研判：" + r.why));
          else ElMessage.success("已重新研判");
          sel.value = ""; detail.value = false;
          await Promise.all([loadMissed(), props.reload()]);
        } catch (e) { /* act 已提示 */ } finally { busy.value = ""; }
      }

      const chats = computed(() => {
        const m = new Map();
        for (const v of props.tab === "ticket" ? items.value : missed.value ? missed.value.rows : []) {
          if (!v.chat) continue;
          const c = m.get(v.chat) || { n: v.chat, c: 0, need: 0 };
          c.c++; if (v.group === "need") c.need++;
          m.set(v.chat, c);
        }
        return [...m.values()].sort((a, b) => b.need - a.need || b.c - a.c);
      });
      const order = computed(() => (props.tab === "ticket" ? groups.value.flatMap((g) => g.shown) : mrows.value));
      // 选中的那件：先按 key 找；列表刷新后它换了组（比如回答完进了「正在处理」），就跟着同一张工单走
      const cur = computed(() => {
        if (props.tab !== "ticket") return mrows.value.find((m) => m.key === sel.value) || null;
        return items.value.find((v) => v.key === sel.value) || (selTicket.value && items.value.find((v) => v.t && v.t.id === selTicket.value)) || null;
      });
      watch(cur, (v) => { if (v && v.key !== sel.value) sel.value = v.key; });

      // ---- 来龙去脉：选中工单时读一次，之后定时刷新。刷新只换数据，不动滚动位置、展开状态和输入框 ----
      let wanted = "";
      async function loadInfo(scroll) {
        const id = cur.value && cur.value.t ? cur.value.t.id : "";
        wanted = id;
        if (!id) { info.value = null; return; }
        const near = feed.value && feed.value.scrollHeight - feed.value.scrollTop - feed.value.clientHeight < 80;
        try {
          const d = await api("ticket", { id });
          if (wanted !== id) return;
          const grew = !info.value || info.value.ticket.id !== id || info.value.events.length !== d.events.length;
          info.value = d;
          if (scroll || (grew && near)) { await nextTick(); if (feed.value) feed.value.scrollTop = feed.value.scrollHeight; }
        } catch (e) { if (wanted === id && (!info.value || info.value.ticket.id !== id)) info.value = null; }
      }
      const shown = computed(() => (info.value && cur.value && cur.value.t && info.value.ticket.id === cur.value.t.id ? info.value : null));
      const t = computed(() => (shown.value ? shown.value.ticket : cur.value && cur.value.t));
      // 底部卡片正在问的那次汇报：问题和推荐写在卡片里，经过里不再写一遍
      const pend = computed(() => {
        if (!shown.value || !["answer", "blocked", "failed"].includes(cur.value.kind)) return null;
        const e = shown.value.events.filter((x) => x.type === "report").pop();
        const same = (k) => (e[k] || "") === (t.value[k] || "");
        return e && same("recommend") && (cur.value.kind !== "answer" || same("question")) ? e : null;
      });
      function select(v) {
        sel.value = v.key; selTicket.value = v.t ? v.t.id : ""; detail.value = true;
        if (v.isNew) { seen.ids.push(v.t.id); saveSeen(); }
        if (props.tab === "ticket") { reveal(v); nextTick(() => loadInfo(true)); }
      }
      const clear = () => { sel.value = ""; selTicket.value = ""; detail.value = false; };
      function allSeen() { seen.since = Date.now() / 1000; seen.ids = []; saveSeen(); }
      // 处理完一件：刷新列表；这件事消失了就自动打开下一件等你的
      async function done(advance) {
        const before = groups.value[0].rows, i = before.findIndex((v) => v.key === sel.value), was = sel.value;
        await props.reload();
        if (advance && !groups.value[0].rows.some((v) => v.key === was)) {
          const rest = groups.value[0].rows, next = rest[i] || rest[0];
          if (next) select(next); else clear();
        } else loadInfo();
      }
      async function op(name, okText, ask) {
        if (ask && !(await confirm(ask))) return;
        try { await act(name, { ticket_id: t.value.id }, okText); } catch (e) { /* act 已提示 */ }
        await props.reload(); loadInfo();
      }
      const togglePanel = () => { panel.value = !panel.value; lsSet("pb-work-panel", panel.value ? "1" : "0"); };
      const showPanel = computed(() => panel.value && props.tab === "ticket" && !!(cur.value && cur.value.t));
      const isOpen = (e) => { const k = e.type + e.at; return open[k] === undefined ? !!e.running : open[k]; };
      const toggle = (e) => { open[e.type + e.at] = !isOpen(e); };
      const initial = (who) => (String(who || "?").split(" ").pop() || "?")[0];
      const sentText = (s) => (s.dm ? "私聊你 · " : "") + (SENT[s.state] || s.state) + (s.error && s.state !== "sent" ? "（" + s.error + "）" : "");
      const status = computed(() => {
        if (!t.value) return "";
        const c = cur.value;
        return c && c.group === "need" ? NEED[c.kind][0] : t.value.stage === "ended" ? END[t.value.end_reason] || "已结束" : t.value.stage_label;
      });

      // 别的页面带着筛选过来（统计、配置、命令面板）
      let opening = "", keepOnce = false;
      function tryOpen() {   // 命令面板点了一张工单：数据到了就打开它
        const v = opening && items.value.find((x) => x.t && x.t.short === opening);
        if (v) { opening = ""; select(v); }
      }
      watch(() => props.tab, (v) => {
        if (keepOnce) keepOnce = false; else { clear(); chat.value = ""; }   // 带着筛选跳过来的那一次不清
        if (v === "missed") loadMissed();
      });
      if (props.tab === "missed") loadMissed();
      watch(() => jump.n, () => {
        if (jump.n === jumpSeen) return;   // 每次跳转只用一回：之后自己回到工作台，不再带着上次的筛选
        jumpSeen = jump.n; keepOnce = jump.tab !== props.tab;
        q.value = jump.q; chat.value = jump.chat; pick.value = jump.pick; opening = jump.open; clear();
        if (jump.days !== days.value) days.value = jump.days;
        tryOpen();
      }, { immediate: true });
      watch(items, tryOpen);
      watch(days, () => { missed.value = null; loadMissed(); });
      watch(chat, () => { if (cur.value && props.tab === "ticket" && !inScope(cur.value)) clear(); });

      function key(e) {
        if (e.metaKey || e.ctrlKey || e.altKey || /^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName) || document.querySelector(".el-overlay:not([style*='display: none']), .pal-mask")) return;
        const i = order.value.findIndex((v) => v.key === sel.value);
        const move = (n) => { const v = order.value[n]; if (v) { select(v); nextTick(() => { const el = document.querySelector(".wl .wi.on"); if (el) el.scrollIntoView({ block: "nearest" }); }); } };
        if (e.key === "j") move(i + 1);
        else if (e.key === "k") move(Math.max(0, i - 1));
        else if (e.key === "r") { const el = document.querySelector(".dock [data-reply] textarea, .dock textarea"); if (el) { e.preventDefault(); el.focus(); } }
      }
      let timer, beat = 0;
      onMounted(() => {
        document.addEventListener("keydown", key);
        // 没结束的工单 5 秒看一次进展，结束了的 30 秒；没接的消息 30 秒
        timer = setInterval(() => {
          beat++;
          if (document.hidden) return;
          if (props.tab === "missed") { if (beat % 6 === 0) loadMissed(); return; }
          if (cur.value && cur.value.t && (cur.value.t.stage !== "ended" || beat % 6 === 0)) loadInfo();
        }, 5000);
      });
      onUnmounted(() => { document.removeEventListener("keydown", key); clearInterval(timer); wanted = ""; });
      return { q, chat, pick, sel, detail, STEP, toggleGroup, showMore, showLess, panel, drafts, feed, now, groups, need, fresh, elsewhere, filtering, missed, days, busy, mrows, take,
        chats, cur, shown, t, pend, select, clear, allSeen, done, op, togglePanel, showPanel, isOpen, toggle, initial, sentText, status,
        mdHtml, fmtTime, fmtDur, copy, WORKER, END, PR_STATE, prLabel };
    },
    template: `
<div v-if="data" class="wb" :class="{nopanel: !showPanel, detail}">
  <section class="wl" aria-label="列表"><div class="wl-top">
    <div class="seg" role="tablist" aria-label="看什么"><button role="tab" :aria-selected="tab === 'ticket'" :class="{on: tab === 'ticket'}" @click="$emit('go', 'work')">工单</button>
      <button role="tab" :aria-selected="tab === 'missed'" :class="{on: tab === 'missed'}" @click="$emit('go', 'work/missed')">没接的消息 {{ data.missed || '' }}</button></div>
    <div class="flt"><el-input v-model="q" clearable :placeholder="tab === 'ticket' ? '搜工单' : '搜消息'" aria-label="搜标题、人、群、工单号" data-filter><template #prefix><Icon name="search" :size="14"/></template></el-input>
      <el-select v-model="chat" clearable placeholder="全部会话" aria-label="按会话筛选"><el-option v-for="c in chats" :key="c.n" :value="c.n" :label="c.n"><div class="opt"><span>{{ c.n }}</span><i v-if="c.need" title="有等你处理的"></i><em>{{ c.c }}</em></div></el-option></el-select></div></div>
    <div class="wl-scroll">
      <button v-if="pick && tab === 'ticket'" class="elsewhere" @click="pick = null">只列了统计页挑出的 {{ pick.length }} 张，看全部</button>
      <button v-if="elsewhere" class="elsewhere" @click="chat = ''; pick = null">其他会话还有 {{ elsewhere }} 件等你处理，查看全部</button>
      <template v-if="tab === 'ticket'"><div v-for="g in groups" :key="g.k">
        <template v-if="g.rows.length || (g.k === 'need' && !filtering)"><button class="wg" :class="{need: g.k === 'need' && g.rows.length, folded: g.folded}" :aria-expanded="!g.folded" @click="toggleGroup(g)"><Icon name="chevron" :size="12"/>{{ g.n }} <span class="c">{{ g.rows.length || '' }}</span></button>
          <div v-if="!g.rows.length && !g.folded" class="wnone">没有</div>
          <button v-for="v in g.shown" :key="v.key" class="wi" :class="{on: cur && cur.key === v.key, need: v.group === 'need', new: v.isNew}" :aria-current="cur && cur.key === v.key ? 'true' : null" @click="select(v)">
            <i class="s" :class="v.dot"></i><span class="t">{{ v.title }}</span><span class="w">{{ v.when }}</span>
            <span class="l">{{ v.line }}</span><span class="m">{{ v.meta }}</span></button>
          <div v-if="g.rest || g.long" class="wmore"><button v-if="g.rest" class="xbtn" @click="showMore(g)">再显示 {{ Math.min(STEP, g.rest) }} 件</button><button v-if="g.long" class="xbtn" @click="showLess(g)">收起</button></div></template></div>
        <div v-if="filtering && !groups.some(g => g.rows.length)" class="wnone top">没有符合条件的工单</div></template>
      <template v-else>
        <div class="wg"><span>近</span><el-select v-model="days" size="small" class="wdays" aria-label="看多少天"><el-option :value="7" label="7 天"/><el-option :value="30" label="30 天"/><el-option :value="90" label="90 天"/></el-select>
          <span class="c" v-if="missed">{{ missed.total }} 条<template v-if="missed.total > missed.rows.length">，只列最近 {{ missed.rows.length }} 条</template></span></div>
        <button v-for="m in mrows" :key="m.key" class="wi" :class="{on: sel === m.key}" @click="select(m)"><i class="s"></i><span class="t">{{ m.title }}</span><span class="w">{{ fmtTime(m.at) }}</span><span class="l">{{ m.line }}</span><span class="m">{{ m.where }}</span></button>
        <div v-if="missed && !mrows.length" class="wnone top">{{ missed.rows.length ? '没有符合条件的消息' : '这段时间找过你的消息都接了' }}</div></template>
    </div></section>

  <section class="wd" v-if="!cur"><div class="calm" v-if="tab === 'ticket'"><h2>{{ need.length ? '选一件事看看' : '没有等你处理的事' }}</h2>
      <p>{{ fresh.length ? '你上次看过之后，完成了 ' + fresh.length + ' 件：' : '新完成的也都看过了。' }}<button v-if="fresh.length" class="xbtn" @click="allSeen">都看过了</button></p>
      <button v-for="v in fresh.slice(0, 8)" :key="v.key" class="wi new" @click="select(v)"><i class="s"></i><span class="t">{{ v.title }}</span><span class="w">{{ v.when }}</span><span class="l">{{ v.line }}</span><span class="m">{{ v.meta }}</span></button></div>
    <div v-else class="other">选一条消息，看它为什么没接</div></section>

  <section class="wd" v-else-if="tab === 'missed'"><header class="wd-head"><button class="iconbtn back" aria-label="返回列表" @click="clear"><Icon name="back"/></button><div class="tt"><b>{{ cur.title }}</b></div></header>
    <div class="feed"><div class="feed-in"><div class="ask plain"><div class="k">{{ cur.result }} · {{ cur.where }} · {{ fmtTime(cur.at) }}</div><div class="x">{{ cur.reason || '没有记录原因' }}</div>
      <div class="row"><el-button v-if="cur.can_grant" type="primary" :loading="busy === cur.key" @click="take(cur, true)">加入白名单并处理</el-button>
        <el-button v-else-if="cur.can_requeue" type="primary" :loading="busy === cur.key" @click="take(cur, false)">重新研判</el-button>
        <el-button v-if="cur.chat_id" @click="$emit('go', 'config/groups/' + cur.chat_id)">群设置</el-button></div>
      <p v-if="!cur.can_grant && !cur.can_requeue" class="hint">这条不能重新处理：原文已过 7 天保留期，或按现在的设置仍然过不了准入。</p>
      <p class="hint">这里不显示消息原文。</p></div></div></div></section>

  <section class="wd" v-else><header class="wd-head"><button class="iconbtn back" aria-label="返回列表" @click="clear"><Icon name="back"/></button>
      <div class="tt"><b>{{ cur.title }}</b></div>
      <el-button v-if="t && t.prs.length && cur.kind !== 'review'" tag="a" :href="t.prs[t.prs.length - 1]" target="_blank" rel="noopener"><Icon name="external" :size="14"/>PR {{ prLabel(t.prs[t.prs.length - 1]) }}</el-button>
      <button v-if="cur.t" class="iconbtn" :title="panel ? '收起幕后' : '展开幕后'" aria-label="幕后面板" :aria-pressed="panel" @click="togglePanel"><Icon name="panel" :size="17"/></button></header>
    <div class="feed" ref="feed"><div class="feed-in">
      <div v-if="cur.t && !shown" class="gone">正在读取这张工单的经过…</div>
      <template v-for="e in (shown ? shown.events : [])" :key="e.type + e.at + (e.text || '').length">
        <div v-if="e.type === 'ask' || (e.type === 'note' && e.me)" class="fm"><div class="h"><span class="av" :class="{me: e.me}">{{ e.me ? '你' : initial(e.who) }}</span><b>{{ e.me ? '你' : e.who }}</b>{{ fmtTime(e.at) }}<template v-if="e.type === 'note'"> · 你的答复</template></div>
          <div v-if="e.text !== null" class="b q pre">{{ e.text }}</div><div v-else class="b gone">原文已过 7 天保留期。</div></div>
        <div v-else-if="e.type === 'route' || e.type === 'steps'" class="sys" :class="{open: isOpen(e)}"><button :aria-expanded="isOpen(e)" @click="toggle(e)"><Icon name="chevron" :size="13"/>
            <template v-if="e.type === 'route'">研判：{{ e.label }}<template v-if="e.seconds != null">，用了 {{ fmtDur(e.seconds) }}</template></template>
            <template v-else>{{ e.running ? '正在执行' : '执行步骤' }}<template v-if="e.items.length">，{{ e.items.length }} 步</template></template></button>
          <ul v-if="isOpen(e)" class="in"><template v-if="e.type === 'route'"><li>{{ e.reason || '没有写理由' }}</li><li v-if="e.category">分类：{{ e.category }}</li></template>
            <template v-else><li v-if="e.ack">{{ e.ack }}</li><li v-for="(s, i) in e.items" :key="i" :class="{now: e.running && i === e.items.length - 1}">{{ s }}<template v-if="e.running && i === e.items.length - 1"> …</template></li><li v-if="e.note">{{ e.note }}</li></template></ul></div>
        <div v-else-if="e.type === 'report' || e.type === 'reply'" class="fm"><div class="h"><span class="av"><img src="/static/logo.png" alt=""></span><b>小助手</b>{{ e.type === 'report' ? e.label : e.purpose === 'ack' ? '确认' : '回复' }} · {{ fmtTime(e.at) }}<template v-if="e.sent"> · <span :class="{'bad-text': e.sent.state === 'failing' || e.sent.state === 'dropped'}">{{ sentText(e.sent) }}</span></template><template v-else-if="e.type === 'report' && e.state === 'progress'"> · 内部进度</template></div>
          <div v-if="e.text" class="b pg-md" v-html="mdHtml(e.text)"></div>
          <div v-if="e.question && !(e === pend && cur.kind === 'answer')" class="b ask2"><b>问你：</b>{{ e.question }}<div v-if="e.recommend && e !== pend"><b>推荐：</b>{{ e.recommend }}</div></div>
          <div v-else-if="e.recommend && e !== pend" class="b ask2"><b>推荐：</b>{{ e.recommend }}</div>
          <div v-if="e.owner_todo" class="b ask2"><b>留给你的事：</b>{{ e.owner_todo }}</div>
          <div class="fb" v-if="e.text"><button @click="copy(e.text)">复制</button><a v-if="e.pr" :href="e.pr" target="_blank" rel="noopener">PR {{ prLabel(e.pr) }}</a></div></div>
        <div v-else-if="e.type === 'note'" class="sys plain">{{ e.text }}</div>
        <div v-else-if="e.type === 'end'" class="sys plain">工单结束：{{ END[e.reason] || e.reason }} · {{ fmtTime(e.at) }}</div>
      </template>
    </div></div>
    <div class="dock" v-if="cur.group === 'need'"><div class="dock-in"><NeedCard :key="cur.key" :x="cur.raw" :drafts="drafts" :now="now" :told="!!pend && !!pend.text && pend.text.startsWith(t.summary)" @done="done"/></div></div></section>

  <aside class="wp" v-if="showPanel" aria-label="幕后"><section><h4>{{ t.short }}</h4><div class="kv2">
      <span>发起</span><b>{{ t.who }}</b><span>会话</span><b>{{ t.where }}</b><span>状态</span><b>{{ status }}</b>
      <span>类型</span><b>{{ WORKER[t.worker] }}<template v-if="t.category"> · {{ t.category }}</template></b>
      <span>执行</span><b>{{ t.cli }}<template v-if="t.model"> · {{ t.model }}</template><template v-if="t.effort"> · {{ t.effort }}</template><template v-if="t.worker_s != null">，{{ fmtDur(t.worker_s) }}</template></b>
      <template v-if="t.router_s != null"><span>研判</span><b>{{ fmtDur(t.router_s) }}</b></template>
      <template v-if="t.directory"><span>目录</span><b class="mono">{{ t.directory }}<small v-if="t.from_gitee">（来自 Gitee 自动拉取）</small></b></template>
      <template v-if="shown && shown.prs.length"><span>PR</span><b><a v-for="p in shown.prs" :key="p.url" :href="p.url" target="_blank" rel="noopener" class="pr-link">{{ p.label }} {{ PR_STATE[p.state] || p.state }}</a></b></template>
      <template v-if="t.build"><span>版本</span><b>{{ t.build }}</b></template>
      <span>开单</span><b>{{ fmtTime(t.created_at) }}</b></div></section>
    <section><h4>终端</h4><Cmd v-if="t.attach && t.session_alive" :text="t.attach"/><span v-else class="hint">{{ t.stage === 'queued' ? '还没开始执行' : '会话已关闭' }}</span>
      <div class="row mt8" v-if="t.stage === 'ended' && t.session_alive"><el-button size="small" @click="op('close-session', '已关闭会话', '关闭这张工单的 tmux 会话？里面的终端内容会丢掉，工单记录和代码改动不受影响。')">关闭会话</el-button></div></section>
    <section v-if="t.stage !== 'ended'"><div class="row"><el-button size="small" @click="op('retry', '已安排重试')">重试</el-button>
      <el-button size="small" text type="danger" @click="op('stop', '已停止', '停止后这张工单不再接收消息，确认？')">停止这张工单</el-button></div></section></aside>
</div>
<Skeleton v-else/>`,
  };

  // ---- 演练场：在网页上模拟某个群里的对话。左边演练列表，中间对话，右边是这条消息的幕后 ----
  // 与真实工单共用研判和 worker；只有手动「发送到群」才发往飞书。
  const PG_ROUTE_CLS = { accept: "ok", attach: "ok", ignore: "mute", stop: "mute", unavailable: "bad", evaluating: "run", queued: "run" };
  const PG_PHASE = { running: "处理中", waiting: "等你回答", done: "完成", failed: "失败", stopped: "已停止" };
  const PG_MAX_FILES = 6, PG_MAX_BYTES = 10 * 1024 * 1024;
  // 输入区：新建和追问共用。附件由上层管（粘贴、拖入、选文件都汇到 files）
  const Composer = {
    components: { Icon },
    props: ["text", "files", "disabled", "sending", "can", "placeholder", "hint"],
    emits: ["update:text", "send", "add"],
    setup(props, { emit }) {
      const picker = ref(null);
      const paste = (e) => { const list = [...((e.clipboardData && e.clipboardData.files) || [])]; if (list.length) { e.preventDefault(); emit("add", list); } };
      const choose = (e) => { emit("add", [...e.target.files]); e.target.value = ""; };
      return { picker, paste, choose };
    },
    template: `
<div class="comp">
  <div v-if="files.length" class="pg-attach">
    <span v-for="(f, i) in files" :key="i" class="pg-chip" :class="{img: f.image}"><img v-if="f.url" :src="f.url" alt=""><Icon v-else name="clip" :size="14"/>
      <span class="n ell">{{ f.name }}</span><button title="去掉" aria-label="去掉这个附件" @click="files.splice(i, 1)"><Icon name="x" :size="12"/></button></span></div>
  <el-input :model-value="text" @update:model-value="v => $emit('update:text', v)" type="textarea" :autosize="{minRows: 2, maxRows: 8}" maxlength="12000" :disabled="disabled"
    :placeholder="placeholder" aria-label="演练消息" data-reply @keydown.ctrl.enter.prevent="$emit('send')" @keydown.meta.enter.prevent="$emit('send')" @paste="paste"/>
  <div class="row"><input ref="picker" type="file" multiple hidden @change="choose">
    <button class="iconbtn" :disabled="disabled" title="加图片或文件（最多 6 个，每个不超过 10 MB）" aria-label="加图片或文件" @click="picker.click()"><Icon name="clip" :size="16"/></button>
    <span class="hint">{{ hint }}</span>
    <el-button type="primary" size="small" :loading="sending" :disabled="!can" @click="$emit('send')">发送</el-button></div>
</div>`,
  };
  const PlayPage = {
    components: { NeedCard, Composer, Cmd, Icon, Tip },
    setup() {
      const session = ref(lsGet("pb-playground-session") || ""), sessions = ref([]), data = ref(null), showing = ref(false);
      const text = ref(""), files = ref([]), sending = ref(false), groups = ref([]), newGroup = ref(""), dragging = ref(false);
      const picked = ref(""), panel = ref(lsGet("pb-playground-panel") !== "0" && window.innerWidth > 1180), allSteps = reactive({}), error = ref("");
      const share = reactive({ on: null, group: "", busy: false, key: "", status: "" }), drafts = reactive({});
      const box = ref(null);
      const messages = computed(() => (data.value && data.value.messages) || []);
      const busy = computed(() => messages.value.some(m => (m.role === "assistant" && (m.phase === "running" || m.phase === "waiting"))
        || (m.route && (m.route.state === "queued" || m.route.state === "evaluating"))));
      const fileUrl = (m, f) => "/api/playground/file?" + new URLSearchParams({ session: session.value, trigger: m.id, name: f.name });
      // 幕后面板看哪条：点过的那条；没点过就跟着最新一条有工单或研判结果的消息
      const focus = computed(() => messages.value.find(m => m.id === picked.value)
        || [...messages.value].reverse().find(m => m.ticket_id || m.route) || null);
      const focusUser = computed(() => {
        const f = focus.value; if (!f) return null;
        return f.role === "user" ? f : messages.value.find(m => m.id === f.trigger_id) || [...messages.value].reverse().find(m => m.role === "user" && m.ticket_id === f.ticket_id) || null;
      });
      const focusTicket = computed(() => (focus.value && data.value.tickets && data.value.tickets[focus.value.ticket_id]) || null);
      const focusSteps = computed(() => {
        const f = focus.value; if (!f) return [];
        const card = f.role === "assistant" ? f : messages.value.find(m => m.trigger_id === f.id);
        return (card && card.steps) || [];
      });

      async function loadSessions() { try { sessions.value = (await api("playground/sessions")).sessions; } catch (e) { /* 列表读不到不挡对话 */ } }
      async function load(scroll) {
        if (!session.value) { data.value = null; return; }
        const current = session.value, near = box.value && box.value.scrollHeight - box.value.scrollTop - box.value.clientHeight < 80;
        try {
          const d = await api("playground", { session: current });
          if (current !== session.value) return;
          const grew = !data.value || d.messages.length !== messages.value.length
            || JSON.stringify(d.messages[d.messages.length - 1]) !== JSON.stringify(messages.value[messages.value.length - 1]);
          data.value = d; error.value = "";
          if (scroll || (grew && near)) { await nextTick(); if (box.value) box.value.scrollTop = box.value.scrollHeight; }
        } catch (e) {
          if (current !== session.value) return;
          if (/不存在/.test(e.message)) { open(""); loadSessions(); } else error.value = "对话刷新失败：" + e.message;
        }
      }
      function open(id) {
        session.value = id; lsSet("pb-playground-session", id || null); data.value = null; picked.value = ""; text.value = ""; files.value = []; error.value = "";
        share.key = ""; share.status = ""; showing.value = true;
        load(true);
      }
      function addFiles(list) {
        for (const f of list) {
          if (files.value.length >= PG_MAX_FILES) { ElMessage.warning("一次最多发 " + PG_MAX_FILES + " 个附件"); break; }
          if (f.size > PG_MAX_BYTES) { ElMessage.warning(f.name + " 超过 10 MB，没有加上"); continue; }
          const item = reactive({ name: f.name || "粘贴的图片.png", image: /^image\//.test(f.type), size: f.size, url: "", data: "" });
          const reader = new FileReader();
          reader.onload = () => { item.url = item.image ? reader.result : ""; item.data = String(reader.result).split(",")[1] || ""; };
          reader.readAsDataURL(f);
          files.value.push(item);
        }
      }
      function drop(e) { dragging.value = false; addFiles([...((e.dataTransfer && e.dataTransfer.files) || [])]); }
      const canSend = computed(() => !sending.value && (text.value.trim() || files.value.length) && files.value.every(f => f.data)
        && (session.value || newGroup.value));
      async function send() {
        if (!canSend.value) return;
        sending.value = true;
        try {
          const d = await act("playground/send", { session: session.value || null, chat_id: session.value ? undefined : newGroup.value,
            text: text.value, files: files.value.map(f => ({ name: f.name, data: f.data })) });
          session.value = d.session; lsSet("pb-playground-session", d.session);
          text.value = ""; files.value = []; picked.value = "";
          await load(true); loadSessions();
          if (d.status === "filtered") ElMessage.warning("这个群现在不接收消息，这条不会进入处理队列。可以到「配置 → 群」里调整。");
        } catch (e) { /* act 已提示 */ } finally { sending.value = false; }
      }
      async function rename(s) {
        try {
          const { value } = await ElMessageBox.prompt("给这次演练起个名字", "改名", { inputValue: s.title, confirmButtonText: "保存", cancelButtonText: "取消",
            inputValidator: v => !!(v && v.trim()) && v.trim().length <= 60 || "1 到 60 个字" });
          await act("playground/rename", { session: s.id, title: value }); loadSessions(); if (s.id === session.value) load();
        } catch (e) { /* 取消 */ }
      }
      async function remove(s) {
        if (!(await confirm("从列表里删掉「" + s.title + "」？已经开出的工单不受影响。"))) return;
        try { await act("playground/delete", { session: s.id }); } catch (e) { return; }
        if (s.id === session.value) { open(""); showing.value = false; }
        loadSessions();
      }
      async function startShare(m) {
        try { groups.value = (await api("playground/groups")).groups; share.on = m; share.group = (data.value && data.value.chat_id) || ""; }
        catch (e) { ElMessage.error("获取群列表失败：" + e.message); }
      }
      async function doShare() {
        if (!share.group || !share.on || share.busy) return;
        share.busy = true;
        try {
          const r = await act("playground/share", { session: session.value, answer_id: share.on.id, chat_id: share.group });
          share.key = r.key; share.status = "正在发送到群…"; share.on = null;
        } catch (e) { /* act 已提示 */ } finally { share.busy = false; }
      }
      async function pollShare() {
        if (!share.key || !session.value) return;
        try {
          const d = await api("playground/share-status", { session: session.value, key: share.key });
          if (d.state === "sent") { share.status = "已发送到群"; share.key = ""; setTimeout(() => { if (!share.key) share.status = ""; }, 4000); }
          else if (d.state !== "pending") { share.status = "发送未完成：" + (d.error || d.state); share.key = ""; }
          else if (d.error) share.status = "发送失败，正在重试：" + d.error;
        } catch (e) { share.status = "发送状态查询失败：" + e.message; }
      }
      function togglePanel() { panel.value = !panel.value; lsSet("pb-playground-panel", panel.value ? "1" : "0"); }
      const shownSteps = (m) => allSteps[m.id] || m.steps.length <= 3 ? m.steps : m.steps.slice(-3);
      const canShare = (m) => m.role === "assistant" && m.text && m.phase === "done" && (!m.purpose || m.purpose === "result" || m.purpose === "answer");

      let timer, beat = 0;
      onMounted(() => {
        api("playground/groups").then(d => { groups.value = d.groups; }).catch(e => { error.value = "群列表获取失败：" + e.message; });
        loadSessions(); load(true);
        // 有东西在跑时 2 秒一刷，闲着 6 秒一刷；演练列表 12 秒一刷
        timer = setInterval(() => { beat++; if (document.hidden) return; if (busy.value || beat % 3 === 0) load(); if (beat % 6 === 0) loadSessions(); pollShare(); }, 2000);
      });
      onUnmounted(() => clearInterval(timer));
      return { session, sessions, data, showing, messages, text, files, sending, groups, newGroup, dragging, picked, panel, allSteps, error, share, drafts, box,
        focus, focusUser, focusTicket, focusSteps, canSend, fileUrl, open, load, send, addFiles, drop, rename, remove, startShare, doShare,
        togglePanel, shownSteps, canShare, copy, mdHtml, fmtTime, fmtDur, shortAgo, WORKER, PG_ROUTE_CLS, PG_PHASE };
    },
    template: `
<div class="wb play" :class="{nopanel: !panel || !session, detail: showing}">
  <section class="wl" aria-label="演练列表"><div class="wl-top"><el-button type="primary" :disabled="sending" @click="open('')"><Icon name="plus" :size="14"/>新建演练</el-button></div>
    <div class="wl-scroll">
      <div v-if="!sessions.length" class="wnone top">还没有演练</div>
      <div v-for="s in sessions" :key="s.id" class="wi" :class="{on: s.id === session}" role="button" tabindex="0" :aria-current="s.id === session ? 'true' : null" @click="open(s.id)" @keydown.enter.self="open(s.id)">
        <span class="t">{{ s.title }}</span><span class="w">{{ shortAgo(Date.now() / 1000 - s.last_at) }}</span><span class="l">{{ s.chat_name || '未选群' }} · {{ s.count }} 条</span>
        <span class="ops"><button title="改名" aria-label="改名" @click.stop="rename(s)"><Icon name="pencil" :size="12"/></button><button title="删除" aria-label="删除" @click.stop="remove(s)"><Icon name="x" :size="12"/></button></span></div>
    </div></section>

  <section class="wd" :class="{dragging}" @dragover.prevent="dragging = true" @dragleave.prevent="dragging = false" @drop.prevent="drop">
    <template v-if="!session"><header class="wd-head narrow-only"><button class="iconbtn back" aria-label="返回列表" @click="showing = false"><Icon name="back"/></button><div class="tt"><b>新建演练</b></div></header>
      <div class="xs"><div class="newp"><h2>新建演练</h2>
        <div class="row newp-g"><span>模拟</span><el-select v-model="newGroup" filterable placeholder="选一个群" aria-label="模拟哪个群"><el-option v-for="g in groups" :key="g.id" :label="g.name" :value="g.id"/></el-select>
          <Tip t="用这个群的设置和近期群聊，走真实的研判和 worker。回复只留在网页里，不会自动发到群。"/></div>
        <Composer v-model:text="text" :files="files" :disabled="!newGroup" :sending="sending" :can="canSend" hint="不会发到群里"
          :placeholder="newGroup ? '像在群里 @小助手 一样提问，可以粘贴截图或拖入文件' : '先选一个要模拟的群'" @send="send" @add="addFiles"/>
        <div v-if="error" class="pg-status bad">{{ error }}</div></div></div></template>
    <template v-else><header class="wd-head"><button class="iconbtn back" aria-label="返回列表" @click="showing = false"><Icon name="back"/></button>
        <div class="tt"><b>{{ data ? data.title : '' }}</b></div>
        <button class="iconbtn" :title="panel ? '收起幕后' : '展开幕后'" aria-label="幕后面板" :aria-pressed="panel" @click="togglePanel"><Icon name="panel" :size="17"/></button></header>
      <div class="feed pg-feed" ref="box" aria-live="polite">
        <div v-for="m in messages" :key="m.id" class="pg-msg" :class="[m.role, {picked: focus && focus.id === m.id}]" @click="picked = m.id">
          <div class="pg-avatar" v-if="m.role === 'assistant'"><img src="/static/logo.png" alt="小助手"></div>
          <div class="pg-col">
            <div class="pg-meta">{{ m.role === 'user' ? '你' : '小助手' }} · {{ fmtTime(m.at) }}
              <span v-if="m.role === 'user' && m.route" class="pg-route" :class="PG_ROUTE_CLS[m.route.state]">{{ m.route.label }}<template v-if="m.route.seconds != null"> · {{ fmtDur(m.route.seconds) }}</template></span>
              <span v-if="m.role === 'assistant' && m.phase !== 'done'" class="pg-route" :class="m.phase === 'running' ? 'run' : m.phase === 'waiting' ? 'ask' : 'bad'">{{ PG_PHASE[m.phase] || m.phase }}</span></div>
            <div class="pg-bubble">
              <template v-if="m.role === 'user'">
                <div v-if="m.text && !(m.files.length && m.text === '（见附件）')" class="pg-text">{{ m.text }}</div>
                <div v-if="m.files.length" class="pg-files">
                  <template v-for="f in m.files" :key="f.name"><a v-if="f.image" :href="fileUrl(m, f)" target="_blank" class="img" @click.stop><img :src="fileUrl(m, f)" :alt="f.name" loading="lazy"></a>
                    <a v-else :href="fileUrl(m, f)" target="_blank" class="file" @click.stop><Icon name="clip" :size="13"/>{{ f.name }}</a></template></div>
              </template>
              <template v-else>
                <div v-if="m.ack" class="pg-ack">{{ m.ack }}</div>
                <ol v-if="m.steps.length" class="pg-steps">
                  <li v-if="m.steps.length > 3 && !allSteps[m.id]" class="more"><a @click.stop="allSteps[m.id] = true">展开前面 {{ m.steps.length - 3 }} 步</a></li>
                  <li v-for="(st, i) in shownSteps(m)" :key="i" :class="{now: m.phase === 'running' && i === shownSteps(m).length - 1}">{{ st }}</li></ol>
                <div v-if="m.text" class="pg-md" v-html="mdHtml(m.text)"></div>
                <div v-else-if="m.phase === 'running'" class="pg-typing"><i></i><i></i><i></i></div>
                <div v-if="m.note" class="pg-note">{{ m.note }}</div>
                <div v-if="canShare(m)" class="pg-actions"><button @click.stop="startShare(m)">发送到群</button><button @click.stop="copy(m.text)">复制</button></div>
              </template>
            </div>
          </div>
        </div>
        <NeedCard v-for="p in (data && data.pending) || []" :key="p.key" :x="p" :drafts="drafts" :now="Date.now() / 1000" class="pg-pending" @done="load()"/>
      </div>
      <div v-if="share.status" class="pg-status" role="status">{{ share.status }}</div>
      <div v-if="error" class="pg-status bad">{{ error }} <button @click="load()">重试</button></div>
      <div class="dock"><div class="dock-in"><Composer v-model:text="text" :files="files" :sending="sending" :can="canSend" hint="不会发到群里"
        placeholder="继续追问，可以粘贴截图或拖入文件" @send="send" @add="addFiles"/></div></div></template>
    <div v-if="dragging" class="pg-drop">松开鼠标，把文件加到这条消息里</div>
  </section>

  <aside class="wp" v-if="panel && session" aria-label="幕后">
    <section v-if="data"><h4>本次演练</h4><div class="kv2"><span>模拟</span><b>{{ data.chat_name || '未选群' }}</b></div></section>
    <p v-if="!focus" class="hint">发一条消息后，这里显示怎么判的、开了哪张工单、worker 走了哪些步骤。点任意一条消息可以切换。</p>
    <template v-else>
      <section v-if="focusUser && focusUser.route"><h4>研判</h4><div class="kv2">
        <span>结果</span><b><span class="pg-route" :class="PG_ROUTE_CLS[focusUser.route.state]">{{ focusUser.route.label }}</span></b>
        <template v-if="focusUser.route.seconds != null"><span>耗时</span><b>{{ fmtDur(focusUser.route.seconds) }}</b></template>
        <template v-if="focusUser.route.category"><span>分类</span><b>{{ focusUser.route.category }}</b></template>
        <template v-if="focusUser.route.reason"><span>理由</span><b>{{ focusUser.route.reason }}</b></template></div></section>
      <section v-if="focusTicket"><h4>工单 {{ focusTicket.short }}</h4><div class="kv2">
        <span>标题</span><b>{{ focusTicket.title }}</b><span>类型</span><b>{{ WORKER[focusTicket.worker] }}</b>
        <span>执行</span><b>{{ focusTicket.cli }}<template v-if="focusTicket.model"> · {{ focusTicket.model }}</template></b>
        <template v-if="focusTicket.directory"><span>目录</span><b class="mono">{{ focusTicket.directory }}</b></template>
        <span>状态</span><b>{{ focusTicket.stage_label }}<template v-if="focusTicket.worker_s"> · 已用 {{ fmtDur(focusTicket.worker_s) }}</template></b></div>
        <Cmd v-if="focusTicket.attach" :text="focusTicket.attach" class="mt8"/></section>
      <section v-if="focusSteps.length"><h4>步骤 {{ focusSteps.length }}</h4><ol><li v-for="(st, i) in focusSteps" :key="i">{{ st }}</li></ol></section>
      <p v-if="focusUser && !focusUser.route && !focusTicket" class="hint">这条消息还没有研判记录。</p>
    </template>
  </aside>
  <el-dialog :model-value="!!share.on" title="发送到群" width="min(440px, calc(100vw - 24px))" append-to-body @close="share.on = null">
    <el-select v-model="share.group" filterable placeholder="选择群" aria-label="发到哪个群" class="w100"><el-option v-for="g in groups" :key="g.id" :label="g.name" :value="g.id"/></el-select>
    <template #footer><el-button @click="share.on = null">取消</el-button><el-button type="primary" :loading="share.busy" :disabled="!share.group" @click="doShare">发送</el-button></template>
  </el-dialog>
</div>`,
  };

  // ---- 统计：四个指标（各与上一期比）、每天接的工单、消息去了哪里、工单分布、值得改进的地方 ----
  // 口径都在后端（views.py「统计」一节的注释），这里只负责摆出来；点群、人、没接的可以带着筛选去工作台
  const STAT_DIMS = [["by_chat", "会话"], ["by_person", "人"], ["by_worker", "类型"], ["by_cli", "CLI"]];
  const StatsPage = {
    components: { Icon, Skeleton, Tip },
    emits: ["go"],
    setup(props, { emit }) {
      const days = ref(7), data = ref(null), by = ref("by_chat"), week = ref(false), rev = ref(null), period = ref(""), saving = ref("");
      let seq = 0;
      const load = async () => { const mine = ++seq; try { const d = await api("stats", { days: days.value }); if (mine === seq) data.value = d; } catch (e) { ElMessage.error("统计读取失败：" + e.message); } };
      const loadRev = async () => { try { rev.value = await api("reviews", { period: period.value }); period.value = rev.value.period; } catch (e) { ElMessage.error("复盘读取失败：" + e.message); } };
      watch(days, load);
      onMounted(() => { load(); loadRev(); });
      const day = (t) => new Date(t * 1000).toLocaleDateString("zh-CN", { timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit" }).replace("/", "-");
      const kpis = computed(() => {
        const k = data.value.kpi, p = k.previous, rate = (a, b) => (b ? a / b : null);
        const late = k.events_since ? day(k.events_since) + " 起才有记录" : "";   // 介入、追问只在事件日志里
        return [
          { l: "完成的工单", v: k.completed + " / " + k.tickets, d: deltaText("count", k.completed, p.completed),
            tip: "按结束时间算。完成＝已完成或 PR 已合并；斜杠后面是这段时间结束的全部工单（含停止、无需处理的）" },
          { l: "答完没再追问", v: fmtPct(rate(k.quiet, k.tickets)), d: late || deltaText("pct", rate(k.quiet, k.tickets), p.quiet_tickets === undefined ? undefined : rate(p.quiet, p.quiet_tickets)),
            tip: "结束的工单里，对方没有在结果之后再发话的占比" },
          { l: "你主动介入", v: k.step_in + " 张", d: late || deltaText("count", k.step_in, p.step_in),
            tip: "你在工单话题里主动发话的工单数；答复小助手的提问、受阻、待办不算" },
          { l: "处理时长（中位数）", v: fmtDur(k.median_s), d: deltaText("dur", k.median_s, p.median_s),
            tip: "从开单到结束。用中位数：个别挂了十几个小时的工单会把平均值拉得很高" },
        ];
      });
      const top = computed(() => Math.max(1, ...data.value.daily.map((d) => d.tickets)));
      const every = computed(() => (data.value.daily.length > 20 ? 5 : data.value.daily.length > 7 ? 2 : 1));   // 柱子多了，日期隔几个标一个
      const flow = computed(() => {
        const f = data.value.flow, max = Math.max(1, f.asked, f.accepted, f.completed, f.quiet);
        return [["找小助手或你", f.asked, "条", "missed"], ["接单", f.accepted, "条", ""], ["完成", f.completed, "张", ""], ["没再追问", f.quiet, "张", ""]]
          .map(([l, v, unit, to]) => ({ l, v, unit, to, w: (v / max) * 100 + "%" }));
      });
      const rows = computed(() => data.value[by.value]);
      const dim = computed(() => STAT_DIMS.find((d) => d[0] === by.value)[1]);
      function go(o) { toWork(o); emit("go", o.tab === "missed" ? "work/missed" : "work"); }
      const openRow = (r) => (by.value === "by_chat" ? go({ chat: r.key }) : by.value === "by_person" ? go({ q: r.key }) : null);
      async function decide(x) {
        saving.value = x.key;
        try { await act("review-item", { key: x.key, state: x.state, note: x.note }, "已记下"); await loadRev(); }
        catch (e) { /* act 已提示 */ } finally { saving.value = ""; }
      }
      return { days, data, by, week, rev, period, saving, kpis, top, every, flow, rows, dim, go, openRow, decide, loadRev, STAT_DIMS, WORKER, fmtDur };
    },
    template: `
<div v-if="data" class="st"><div class="st-bar"><el-radio-group v-model="days" size="small" aria-label="时间范围"><el-radio-button :value="7">近 7 天</el-radio-button><el-radio-button :value="30">近 30 天</el-radio-button><el-radio-button :value="90">近 90 天</el-radio-button></el-radio-group>
    <span class="top-gap"></span><el-button size="small" @click="week = true">看周报全文</el-button>
    <el-button size="small" tag="a" :href="'/api/stats.csv?days=' + days" download="person-bot-stats.csv"><Icon name="download" :size="14"/>导出</el-button></div>
  <div class="st-k"><div v-for="k in kpis" :key="k.l"><span>{{ k.l }} <Tip :t="k.tip"/></span><b>{{ k.v }}</b><small>{{ k.d }}</small></div></div>
  <div class="st-2"><section class="box"><header><b>{{ data.weekly ? '每周' : '每天' }}接的工单</b></header>
      <div class="bars2"><el-tooltip v-for="d in data.daily" :key="d.day" :content="d.tip + '：' + d.tickets + ' 张'" placement="top"><div tabindex="0" :aria-label="d.tip + '：' + d.tickets + ' 张'"><span v-if="days !== 30 && d.tickets">{{ d.tickets }}</span><i :style="{height: d.tickets / top * 82 + '%'}"></i></div></el-tooltip></div>
      <div class="axis2"><span v-for="(d, i) in data.daily" :key="d.day">{{ (data.daily.length - 1 - i) % every === 0 ? d.day : '' }}</span></div></section>
    <section class="box"><header><b>消息去了哪里</b><button class="xbtn" @click="go({tab: 'missed', days})">看没接的 {{ data.flow.missed }} 条</button></header>
      <button v-for="f in flow" :key="f.l" class="fl" @click="go(f.to ? {tab: 'missed', days} : {})"><span>{{ f.l }}</span><i :style="{width: f.w}"></i><b>{{ f.v }}</b></button></section></div>
  <div class="st-2"><section class="box"><header><b>工单分布</b><el-radio-group v-model="by" size="small" aria-label="按什么分"><el-radio-button v-for="[k, l] in STAT_DIMS" :key="k" :value="k">{{ l }}</el-radio-button></el-radio-group></header>
      <div class="xs"><div class="tb h"><span>{{ dim }}</span><span>工单</span><span>完成</span><span>中位时长</span></div>
        <component :is="by === 'by_chat' || by === 'by_person' ? 'button' : 'div'" v-for="r in rows" :key="r.key" class="tb" @click="openRow(r)"><span class="ell">{{ by === 'by_worker' ? WORKER[r.key] || r.key : r.key }}</span><span>{{ r.tickets }}</span><span>{{ r.completed }}</span><span>{{ fmtDur(r.median_s) }}</span></component>
        <div v-if="!rows.length" class="wnone top">这段时间没有结束的工单</div></div></section>
    <section class="box"><header><b>值得改进的地方</b><el-select v-if="rev" v-model="period" size="small" class="st-period" aria-label="看哪一期" @change="loadRev"><el-option v-for="p in rev.periods" :key="p.id" :value="p.id" :label="p.label"/></el-select></header>
      <div class="xs" v-if="rev"><div v-for="x in rev.summary.items" :key="x.key" class="sg" :class="{off: !x.raised}"><p>{{ x.text }}</p>
          <div class="row"><el-select v-model="x.state" size="small" :aria-label="x.text + ' 的处理结论'" :disabled="saving === x.key" @change="decide(x)"><el-option v-for="(label, k) in rev.states" :key="k" :value="k" :label="label"/></el-select>
            <el-input v-model="x.note" size="small" maxlength="200" placeholder="备注，回车记下" :aria-label="x.text + ' 的备注'" @keyup.enter="decide(x)"/>
            <button v-if="x.tickets.length" class="xbtn" @click="go({pick: x.tickets})">看这 {{ x.tickets.length }} 张</button></div></div>
        <div v-if="!rev.summary.items.length" class="wnone top">这一期没有达到阈值的项</div></div></section></div>
  <el-drawer v-model="week" title="周报全文" size="min(560px, 100%)" append-to-body>
    <template v-if="rev"><el-select v-model="period" size="small" class="st-period" aria-label="看哪一期" @change="loadRev"><el-option v-for="p in rev.periods" :key="p.id" :value="p.id" :label="p.label"/></el-select>
      <pre class="review-text">{{ rev.text }}</pre></template></el-drawer>
</div>
<Skeleton v-else/>`,
  };

  // ---- 配置：左边九个子页，右边当前子页。所有修改先留在表单里，统一走底部保存条，一次保存生成一个规则版本 ----
  const CONF_NAV = [[["groups", "群"], ["people", "白名单"]], [["models", "模型与 CLI"], ["prompts", "提示词"], ["limits", "时限与并发"]],
    [["dirs", "工作目录"], ["repos", "仓库"], ["envs", "环境"]], [["history", "修改记录"]]];
  const CONF_NAME = Object.fromEntries(CONF_NAV.flat());
  // 只在不看会误操作的地方留说明，收进标题旁的 ⓘ
  const CONF_TIP = {
    groups: "群列表由飞书自动同步。没调整过的群按「仅 @小助手」处理；只有「接收全部」的群，才把 @你本人 和没有 @ 的追问也交给研判。群说明给研判看，默认目录只给 worker。",
    people: "白名单里的人找小助手才会开工单。输入姓名后从候选里选，飞书 ID 和 Gitee 账号自动带入；只能查到和小助手同群的人。",
    models: "worker 的新设置用于新工单，已有工单恢复时保留原设置；研判的新设置等当前研判结束、无人接管后应用。检测会在临时目录里真跑一个回合，花一点模型额度，不留会话记录。",
    prompts: "这里的段落追加在内置提示词之后，不能放宽内置的权限、白名单和汇报规则，冲突时以内置为准。沟通、范围、交付没改过就跟随内置默认，清空即恢复默认。运行中的 worker 不跟着变。",
    dirs: "所有 worker 都能读这些目录；编码 worker 从中挑一个当工作目录，不在这里的仓库从 Gitee 克隆。说明会写进 worker 的提示词。保存时逐个检测，有不通过的整次都不保存。",
    repos: "你在 Gitee 上能访问的仓库。工单要的仓库本地没有时，克隆到「工作目录」里设的克隆位置。",
    envs: "worker 需要看现场时可以登录这些机器，登录命令写进它的提示词；默认只读，重启、改配置、删数据先问你。页面不收密码。对新工单生效。",
    history: "每次保存留一个版本。回滚会生成一个新版本，进行中的研判作废重排。",
  };
  const RECEIVE = { all: "接收全部", mention: "仅 @小助手", off: "不接收" };
  const LEFT_REASON = { removed: "被移出", disbanded: "群已解散", reconcile: "同步时发现已不在群", gone: "群不可达" };
  const PROMPT_FIELDS = [
    { key: "team_communication", label: "沟通", roles: "研判和 worker", hint: "语气、称呼、长度、哪些话不说。保存后进行中的研判作废重排。" },
    { key: "team_scope", label: "范围", roles: "研判和 worker", hint: "哪类事接、哪类不接、改到什么程度必须停下来问。保存后进行中的研判作废重排。" },
    { key: "team_delivery", label: "交付", roles: "worker", hint: "PR 描述、要跑哪些检查、答案格式。只影响之后新开的工单。" },
    { key: "router_rules", label: "研判补充规则", roles: "研判", hint: "只给研判用的偏好。" },
  ];
  // 时限与并发：[字段, 名称, 输入方式, 说明]。时长存秒，unit 是默认显示的单位；num 是普通数字，unit 是后面的量词
  const LIMITS = [
    ["追问归到原工单", [
      ["dm_window_s", "私聊", {}, "同一个人私聊，这段时间内的新消息接到上一张工单。填 0 关闭"],
      ["group_window_s", "群聊", { max: 604800 }, "同群同一个人最近的工单作为候选，由研判区分是追问还是新话题。填 0 关闭"],
      ["followup_window_s", "引用小助手的回复", { max: 604800 }, "引用小助手的回复来追问时，优先接回原工单；超过这个时间重新研判。填 0 不限时"]]],
    ["带上的群聊记录", [
      ["group_context_window_s", "往前看", { max: 604800 }, "只带这次请求之前这段时间内的同群对话，写进 worker 的任务说明，不给研判。填 0 不带"],
      ["group_context_rounds", "最多", { num: true, max: 20, unit: "轮" }, "一条成员发言和它已有的回复算一轮"]]],
    ["研判", [["eval_timeout_s", "超时", { min: 30, max: 600, unit: 1 }, "研判这么久没给出决定就重新排队"]]],
    ["同时处理", [
      ["slots_auto", "自动处理", { num: true, max: 16, unit: "张" }, "研判派的新工单、PR 评论续跑"],
      ["slots_human", "人工接管", { num: true, max: 16, unit: "张" }, "白名单的人回复工单、你进入终端时占用；满了可以借自动处理的空位"]]],
    ["会话保留", [
      ["idle_keep_s", "空闲退出", {}, "worker 汇报后这么久没有新消息就退出、让出位置；再有消息时自动恢复"],
      ["session_keep_s", "工单结束后", { unit: 86400 }, "这段时间内还能进终端查看"]]],
    ["检查频率", [["gitee_poll_s", "PR 状态", { min: 30, max: 3600 }, "只检查已经绑定到工单的 PR"]]],
  ];
  // 搜设置：[能搜到的词, 子页, 要高亮的那一行]
  const CONF_INDEX = [["接收方式", "groups"], ["默认目录", "groups"], ["群说明", "groups"], ["已退出的群", "groups"], ["白名单", "people"], ["Gitee 账号", "people"],
    ["研判用的 CLI、模型", "models", "router"], ["编码用的 CLI、模型", "models", "coding"], ["问答用的 CLI、模型", "models", "qa"], ["群总结用的 CLI、模型", "models", "summary"],
    ["思考强度", "models"], ["本机 CLI 检测", "models"], ["检测用的模型", "models"], ["定时检测", "models", "probe_auto"], ["修复记录", "models"],
    ...PROMPT_FIELDS.map((f) => ["提示词 " + f.label, "prompts", f.key]),
    ...LIMITS.flatMap(([t, rows]) => rows.map((r) => [t + " " + r[1], "limits", r[0]])),
    ["工作目录", "dirs"], ["worktree", "dirs"], ["目录说明", "dirs"], ["克隆位置（仓库根目录）", "dirs", "repos_root"], ["Gitee 仓库", "repos"],
    ["环境", "envs"], ["SSH 密钥", "envs"], ["修改记录", "history"], ["回滚", "history"]];
  // 每个可改的配置项属于哪个子页（保存说明里用）
  const CONF_KEYS = { groups: ["groups"], people: ["whitelist"],
    models: ["router_cli", "router_model", "router_effort", "worker_cli", "worker_model", "worker_effort", "probe_model", "probe_auto"],
    prompts: PROMPT_FIELDS.map((f) => f.key), limits: LIMITS.flatMap(([, rows]) => rows.map((r) => r[0])),
    dirs: ["directories", "repos_root"], envs: ["environments"] };
  const PAGE_SIZE = { groups: 12, people: 10, models: 5, limits: 3, dirs: 5, repos: 15, envs: 8, history: 12 };   // 每页几行（时限按组数），按常见窗口高度取，一页基本不用滚
  const envRow = (e) => ({ name: (e.name || "").trim(), host: (e.host || "").trim(), user: (e.user || "").trim(),
    port: Number(e.port) || 22, key: (e.key || "").trim(), note: (e.note || "").trim() });
  const personRow = (p) => ({ name: (p.name || "").trim(), open_id: p.open_id, gitee: p.gitee || null });
  const groupRow = (g) => ({ chat_id: g.chat_id, note: (g.note || "").trim(), directory: g.directory || null, receive: g.receive || "mention" });
  const dirRow = (d) => ({ path: d.path, kind: d.kind || "code", description: d.description || "", worktree: !!d.worktree, gitee_repo: (d.gitee_repo || "").trim() || null });
  const byKey = (rows, key) => Object.fromEntries(rows.map((r) => [r[key], r]));
  // 要发给后端的值。列表按各自的主键摆成对象再比：加一个人、删一个目录各算一处修改，不会因为后面的行挪了位置多算
  function confWire(c, defaults) {
    const o = {};
    for (const k of [...CONF_KEYS.models, ...CONF_KEYS.limits, "repos_root"]) o[k] = c[k] == null ? "" : c[k];
    // 提示词：与内置默认一字不差也按没改过存，以后默认更新时跟着走
    for (const f of PROMPT_FIELDS) { const v = c[f.key] || ""; o[f.key] = v.trim() === (defaults[f.key] || "").trim() ? "" : v; }
    o.probe_model = c.probe_model || {};
    o.whitelist = (c.whitelist || []).map(personRow);
    o.groups = (c.groups || []).map(groupRow).filter((g) => g.note || g.directory || g.receive !== "mention");
    o.directories = (c.directories || []).map(dirRow);
    o.environments = (c.environments || []).map(envRow);
    return o;
  }
  const confShape = (w) => ({ ...w, whitelist: byKey(w.whitelist, "open_id"), groups: byKey(w.groups, "chat_id"),
    directories: byKey(w.directories, "path"), environments: byKey(w.environments, "name") });

  const ConfPage = {
    components: { DurInput, Icon, Tip, Empty, Skeleton },
    props: ["tab", "sub"],
    emits: ["go"],
    setup(props, { emit }) {
      const data = ref(null), form = ref(null), saving = ref(false), issue = ref(""), issueFor = ref("");
      const tabName = computed(() => (CONFIG_TABS.includes(props.tab) ? props.tab : "groups"));
      const defaults = computed(() => (data.value && data.value.team_defaults) || {});
      const clone = (x) => JSON.parse(JSON.stringify(x));
      async function load() {
        data.value = await api("config");
        form.value = clone(data.value.config);
        clis.value = data.value.probe; issue.value = ""; checks.value = {};
      }
      onMounted(() => load().catch((e) => ElMessage.error("配置读取失败：" + e.message)));

      // ---- 保存条：改了几处、放弃、保存。冲突和校验失败时表单原样留着 ----
      const wire = computed(() => confWire(form.value, defaults.value));
      const base = computed(() => confWire(data.value.config, defaults.value));
      const changed = computed(() => { const a = confShape(base.value), b = confShape(wire.value); return Object.keys(b).filter((k) => countDiff(a[k], b[k])); });
      const diff = computed(() => (form.value ? countDiff(confShape(base.value), confShape(wire.value)) : 0));
      watch(diff, (n) => { unsaved.value = n; });
      // 保存没成功的原因写在保存条上；之后表单又改了，这句话就过时了，换回「有几处修改」
      const fail = (text) => { issue.value = text; issueFor.value = JSON.stringify(wire.value); ElMessage.error(text); };
      const problem = computed(() => (issue.value && form.value && issueFor.value === JSON.stringify(wire.value) ? issue.value : ""));
      onUnmounted(() => { unsaved.value = 0; });
      function discard() { form.value = clone(data.value.config); issue.value = ""; checks.value = {}; }
      const note = () => "修改" + Object.entries(CONF_KEYS).filter(([, keys]) => keys.some((k) => changed.value.includes(k))).map(([t]) => CONF_NAME[t]).join("、");
      async function save() {
        if (saving.value || !diff.value) return;
        saving.value = true;
        try {
          const mine = changed.value;
          const r = await post("config", { changes: Object.fromEntries(mine.map((k) => [k, wire.value[k]])), base_version: data.value.config.version, note: note() });
          if (r.ok) { ElMessage.success("已保存为 v" + r.data.version); await load(); loadedRepos = false; return; }
          if (r.status === 409) {
            // 别处先改了：读最新的，自己改的这几项留着，其余跟最新的走。再点保存就在最新版本上生效
            const fresh = await api("config"), next = clone(fresh.config);
            for (const k of mine) next[k] = form.value[k];
            data.value = fresh; form.value = next;
            fail("配置已在别处改到 v" + fresh.config.version + "。你改的内容还在，其余已换成最新的；再点保存，会用你的值覆盖这 " + mine.length + " 项。");
          } else {
            if (r.data.checks) { checks.value = Object.fromEntries(r.data.checks.map((c) => [c.path, c])); showBadDir(); }
            fail("没有保存：" + (r.data.error || "出错了（" + r.status + "）"));
          }
        } catch (e) { fail("没有保存：" + e.message); }
        finally { saving.value = false; }
      }

      // ---- 搜设置：命中后跳到那个子页，把那一行标出来 ----
      const q = ref(""), hot = ref("");
      let hotTimer;
      const found = computed(() => { const words = q.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
        return words.length ? CONF_INDEX.filter((x) => words.every((w) => (x[0] + " " + CONF_NAME[x[1]]).toLowerCase().includes(w))) : []; });
      function openHit(x) {
        q.value = ""; hot.value = x[2] || "";
        if (x[1] === "prompts" && x[2]) promptKey.value = x[2];
        if (x[1] === "limits") pages.limits = pageOf(LIMITS.findIndex(([, rows]) => rows.some((r) => r[0] === x[2])), "limits");
        emit("go", "config/" + x[1]);
        flash();
      }
      function flash() {   // 标出 hot 那一行，两秒半后撤掉
        clearTimeout(hotTimer); hotTimer = setTimeout(() => { hot.value = ""; }, 2500);
        nextTick(() => { const el = document.querySelector(".cf .hit"); if (el) el.scrollIntoView({ block: "center" }); });
      }
      onUnmounted(() => clearTimeout(hotTimer));

      // ---- 翻页：长列表共用底部的翻页条。只记页码，每页几行见 PAGE_SIZE ----
      const pages = reactive({}), body = ref(null);
      const pageOf = (index, tab) => Math.floor(Math.max(0, index) / PAGE_SIZE[tab]) + 1;
      const LISTS = { groups: () => groupRows.value, people: () => form.value.whitelist, models: () => clis.value || [], limits: () => LIMITS,
        dirs: () => form.value.directories, repos: () => repos.value, envs: () => form.value.environments || [], history: () => data.value.history };
      const pg = computed(() => (form.value && LISTS[tabName.value] ? pageRows(LISTS[tabName.value](), pages[tabName.value], PAGE_SIZE[tabName.value]) : null));
      function turn(n) { pages[tabName.value] = n; nextTick(() => { if (body.value) body.value.scrollTop = 0; }); }
      const showLast = (tab) => { pages[tab] = pageOf(LISTS[tab]().length - 1, tab); };   // 新加的在最后一页

      // ---- 群 ----
      const gq = ref(""), gsel = ref(""), reconciling = ref(false);
      const gset = (chat) => (form.value.groups || []).find((g) => g.chat_id === chat) || { chat_id: chat, note: "", directory: null, receive: "mention" };
      function setGroup(chat, patch) {
        const after = { ...gset(chat), ...patch };
        form.value.groups = [...(form.value.groups || []).filter((g) => g.chat_id !== chat), after];   // 回到默认的那几行，保存时不带
      }
      const groupRows = computed(() => { const w = gq.value.trim().toLowerCase();
        return (data.value.groups || []).filter((r) => !w || (r.name || "").toLowerCase().includes(w) || r.chat_id.includes(w)); });
      const group = computed(() => groupRows.value.find((r) => r.chat_id === gsel.value) || groupRows.value[0] || null);
      watch(() => [props.sub, !!data.value], ([v]) => {   // #config/groups/<chat>：打开那个群，翻到它在的那一页
        if (!v) return;
        gsel.value = v;
        if (data.value) pages.groups = pageOf(groupRows.value.findIndex((r) => r.chat_id === v), "groups");
      }, { immediate: true });
      watch(gq, () => { pages.groups = 1; });
      const groupWhen = (r) => (r.left_at ? "已退出 · " + (LEFT_REASON[r.left_reason] || r.left_reason) + " · " + fmtTime(r.left_at)
        : (r.joined_at ? fmtTime(r.joined_at) + " 进群" + (r.added_by ? "，" + r.added_by + " 拉入" : "") : "进群时间早于记录"))
        + (r.seen_at ? " · 最近消息 " + fmtTime(r.seen_at) : "") + (r.open_tickets ? " · " + r.open_tickets + " 张进行中" : "");
      const reconcileText = computed(() => { const r = data.value.groups_reconcile;
        return !r ? "还没和飞书核对过" : fmtTime(r.at) + (r.ok ? " 核对过，共 " + r.count + " 个群" : " 核对失败：" + r.error); });
      async function reconcile() {
        reconciling.value = true;
        try {
          const r = await act("groups/reconcile", {});
          if (!r.ok) ElMessage.error("核对失败：" + r.error);
          else ElMessage.success("已和飞书核对，共 " + r.count + " 个群" + (r.added.length ? "，新增 " + r.added.length : "") + (r.left.length ? "，退出 " + r.left.length : ""));
          const fresh = await api("config"); data.value.groups = fresh.groups; data.value.groups_reconcile = fresh.groups_reconcile;   // 只换群列表，没保存的修改不动
        } catch (e) { /* act 已提示 */ } finally { reconciling.value = false; }
      }
      const seeTickets = (r) => { toWork({ chat: r.name || r.chat_id }); emit("go", "work"); };

      // ---- 白名单：从候选里选人，飞书 ID 和 Gitee 账号由后端查好带回 ----
      const who = ref(""), adding = ref(false);
      async function searchPeople(query, done) {
        if (!query.trim()) { done([]); return; }
        try { done((await api("people", { q: query.trim() })).people.map((p) => ({ ...p, value: p.name }))); } catch (e) { done([]); }
      }
      async function addPerson(person) {
        const name = (person ? person.name : who.value).trim();
        if (!name || adding.value) return;
        adding.value = true;
        try {
          if (!person) {
            const r = await api("people", { q: name }), exact = r.people.filter((p) => p.name === name);
            if (exact.length !== 1 || r.more) { ElMessage.warning(exact.length > 1 || r.more ? "有重名，请从候选里选具体的人" : "没有查到这个人，请确认姓名，以及他和小助手在同一个群"); return; }
            person = exact[0];
          }
          const had = form.value.whitelist.findIndex((p) => p.open_id === person.open_id);
          if (had >= 0) { ElMessage.info(name + " 已经在白名单里"); who.value = ""; pages.people = pageOf(had, "people"); hot.value = person.open_id; flash(); return; }
          const r = await api("person", { open_id: person.open_id });
          if (r.warning) ElMessage.warning(r.warning);
          form.value.whitelist.push(personRow({ name: person.name, open_id: person.open_id, ...r.person }));
          who.value = ""; showLast("people");
        } catch (e) { ElMessage.error("查询失败：" + e.message); } finally { adding.value = false; }
      }

      // ---- 模型与 CLI ----
      const clis = ref([]), probing = ref(""), repairs = ref([]), repairDrawer = ref(false);
      const ROLE_TIP = { router: "只判断接不接、派给谁，可以读必要的上下文，不直接改代码。Codex 用只读沙箱，DSH 用 Minimal 预设和只读模式。" };
      const agentRows = computed(() => [
        { key: "router", label: "研判", cli: form.value.router_cli, model: form.value.router_model || "", effort: form.value.router_effort || "" },
        ...Object.entries(WORKER).map(([key, label]) => ({ key, label, cli: (form.value.worker_cli || {})[key] || "",
          model: (form.value.worker_model || {})[key] || "", effort: (form.value.worker_effort || {})[key] || "" }))]);
      const agentInfo = (cli) => (data.value.clis || []).find((c) => c.name === cli) || { model_supported: false, models: [], efforts: [] };
      const efforts = (cli, model) => { const info = agentInfo(cli), hit = (info.models || []).find((m) => m.id === (model || info.default_model)); return hit ? hit.efforts : info.efforts || []; };
      function setAgent(key, field, value) {
        const set = (f, v) => {
          if (key === "router") form.value["router_" + f] = v || "";
          else form.value["worker_" + f] = { ...(form.value["worker_" + f] || {}), [key]: v || "" };
        };
        set(field, value);
        if (field === "cli") { set("model", ""); set("effort", ""); }
        if (field === "model") { const row = agentRows.value.find((r) => r.key === key); if (!efforts(row.cli, row.model).includes(row.effort)) set("effort", ""); }
      }
      const modelHint = (row) => (agentInfo(row.cli).model_supported ? "默认模型" : row.cli === "auto" ? "用 CLI 默认" : row.cli ? "跟随 DSH 设置" : "先选 CLI");
      // 自动：接单时取检测正常、耗时最短的 CLI；这里按当前检测结果预告会选谁。定时检测开着只信两个周期内的结果，关着以最近一次为准（与后端一致）
      const autoPick = computed(() => {
        const now = Date.now() / 1000, names = (data.value.clis || []).map((c) => c.name);
        const ok = clis.value.filter((c) => names.includes(c.name) && c.status === "ok" && c.latency_s != null && (!data.value.config.probe_auto || now - (c.at || 0) <= 7200));
        ok.sort((a, b) => a.latency_s - b.latency_s || a.name.localeCompare(b.name));
        return ok.length ? ok[0].name + "（" + ok[0].latency_s + " 秒）" : "claude（暂时没有可信的检测结果）";
      });
      const runtime = computed(() => data.value.router_runtime || {});
      const cliNote = (name) => { const c = agentInfo(name);
        return [c.note, c.default_model ? "本机默认模型 " + c.default_model + "，强度 " + (c.default_effort || "未指定") : "", c.router_ok === false ? "不能用于研判：" + c.router_why : ""].filter(Boolean).join("。"); };
      const probedAt = computed(() => { const at = clis.value.map((c) => c.at || 0).filter(Boolean); return at.length ? "上次检测 " + fmtTime(Math.max(...at)) : "还没检测过"; });
      const setProbeModel = (cli, v) => { form.value.probe_model = { ...(form.value.probe_model || {}), [cli]: (v || "").trim() }; };
      async function loadRepairs() { try { repairs.value = (await api("repairs")).repairs; } catch (e) { /* 留着上次的 */ } }
      async function probe(name) {
        probing.value = name || "all";
        try { clis.value = (await act("probe", { name })).clis; loadRepairs(); } catch (e) { /* act 已提示 */ } finally { probing.value = ""; }
      }
      const repairWaiting = computed(() => repairs.value.filter((r) => r.state === "pending").length);
      const repairOpen = (name) => repairs.value.some((r) => r.name === name && ["pending", "manual", "approved", "running"].includes(r.state));
      async function askRepair(name) { try { await act("repair", { name }, "已安排诊断，几分钟后在修复记录里看结果"); loadRepairs(); } catch (e) { /* act 已提示 */ } }
      async function decideRepair(row, approve) {
        if (approve && !(await confirm("在本机依次执行：\n" + row.commands.join("\n")))) return;
        try { await act("repair-decide", { id: row.id, approve }, approve ? "已同意，稍后执行" : "已拒绝"); } catch (e) { /* act 已提示 */ } finally { loadRepairs(); }
      }
      // 研判会话的状态（在线、新设置待应用）10 秒看一次，只换这一块
      let runtimeTimer;
      onMounted(() => { runtimeTimer = setInterval(async () => {
        if (!data.value || tabName.value !== "models" || document.hidden) return;
        try { data.value.router_runtime = (await api("config")).router_runtime; } catch (e) { /* 下次再试 */ }
      }, 10000); });
      onUnmounted(() => clearInterval(runtimeTimer));

      // ---- 提示词 ----
      const promptKey = ref(PROMPT_FIELDS[0].key), preview = ref(null), previewTab = ref("router");
      const promptField = computed(() => PROMPT_FIELDS.find((f) => f.key === promptKey.value));
      const promptState = (f) => (wire.value[f.key] ? (defaults.value[f.key] ? "已修改" : "") : defaults.value[f.key] ? "默认" : "空");
      async function showPreview() {
        try { preview.value = await act("prompt-preview", { changes: Object.fromEntries(PROMPT_FIELDS.map((f) => [f.key, wire.value[f.key]])) }); } catch (e) { /* act 已提示 */ }
      }
      const previewText = computed(() => (!preview.value ? "" : previewTab.value === "router" ? preview.value.router : preview.value.workers[previewTab.value]));

      // ---- 工作目录 ----
      const checks = ref({}), newDir = ref(""), checking = ref(false);
      function addDir() {
        const path = newDir.value.trim();
        if (!path) return;
        if (form.value.directories.some((d) => d.path === path)) { ElMessage.info("这个目录已经在列表里"); return; }
        form.value.directories.push({ path, kind: "code", description: "", worktree: false, gitee_repo: null }); newDir.value = ""; showLast("dirs");
      }
      function showBadDir() { const i = form.value.directories.findIndex((d) => checks.value[d.path] && !checks.value[d.path].ok); if (i >= 0) pages.dirs = pageOf(i, "dirs"); }
      async function checkDirs() {
        checking.value = true;
        try { const r = await act("check-dirs", { directories: form.value.directories }); checks.value = Object.fromEntries(r.checks.map((c) => [c.path, c])); showBadDir();
          ElMessage[r.checks.every((c) => c.ok) ? "success" : "warning"](r.checks.every((c) => c.ok) ? "目录都能用" : "有目录检测不通过"); }
        catch (e) { /* act 已提示 */ } finally { checking.value = false; }
      }
      const checkText = (c) => (c.ok
        ? "可读" + (c.writable ? "可写" : "（只读）") + " · " + (c.git ? "git 仓库" : "不是 git 仓库（" + c.files + " 个文件 / " + c.size_mb + "MB），改动另存一份 git 记录")
          + (c.nested_git_repos ? " · 里面有 " + c.nested_git_repos + " 个 git 仓库" : "")
        : c.error);

      // ---- 仓库：默认只看本地有的，一页一页看 ----
      const repoList = ref(null), rq = ref(""), rg = ref(""), rl = ref("local"), refreshing = ref(false);
      let loadedRepos = false;
      async function loadRepos() {
        loadedRepos = true;
        try { repoList.value = ((await api("repos/list")).repos || []).map((r) => ({ ...r, group: r.path.split("/")[0],
          text: (r.path + " " + (r.desc || "")).toLowerCase(), day: (r.active_at || "").slice(0, 10) })); }
        catch (e) { repoList.value = []; ElMessage.error("仓库列表读取失败：" + e.message); }
      }
      watch(tabName, (t) => { if (t === "repos" && !loadedRepos) loadRepos(); if (t === "models") loadRepairs(); }, { immediate: true });
      const all = computed(() => repoList.value || []);
      const localCount = computed(() => all.value.filter((r) => r.local).length);
      // 分组取顶层组：完整命名空间太细，筛选没有意义
      const repoGroups = computed(() => { const m = {}; all.value.forEach((r) => { m[r.group] = (m[r.group] || 0) + 1; });
        return Object.entries(m).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0])).map(([value, n]) => ({ value, label: value, n })); });
      const repoMatch = computed(() => { const words = rq.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
        return all.value.filter((r) => (!rg.value || r.group === rg.value) && words.every((w) => r.text.includes(w))); });
      const repos = computed(() => (rl.value === "local" ? repoMatch.value.filter((r) => r.local) : repoMatch.value));
      const repoMore = computed(() => ((rq.value.trim() || rg.value) && rl.value === "local" ? repoMatch.value.length - repos.value.length : 0));
      watch([rq, rg, rl], () => { pages.repos = 1; });
      const reposText = computed(() => { const r = data.value.repos || {}; return r.at ? fmtTime(r.at) + " 拉取" : "还没拉取过"; });
      async function refreshRepos() {
        refreshing.value = true;
        try {
          const r = await act("repos/refresh", {});
          if (r.error) ElMessage.error("拉取失败：" + r.error); else ElMessage.success("已重新拉取，共 " + r.count + " 个仓库");
          data.value.repos = (await api("config")).repos; await loadRepos();
        } catch (e) { /* act 已提示 */ } finally { refreshing.value = false; }
      }

      // ---- 环境：新增和编辑在抽屉里，确定后进表单，和别的修改一起保存。页面从不收密码：装公钥在本人终端里做 ----
      const envChecks = reactive({}), envEdit = ref(null);
      const isUrl = (e) => (e.host || "").includes("://");
      const envLogin = (e) => (isUrl(e) ? e.host : (e.user ? e.user + "@" : "") + e.host + (Number(e.port) && Number(e.port) !== 22 ? ":" + e.port : ""));
      async function testEnv(e) {
        envChecks[e.name] = { loading: true };
        try { envChecks[e.name] = await act("env-test", { environment: envRow(e) }); } catch (err) { delete envChecks[e.name]; }
      }
      const addEnv = () => { envEdit.value = { index: -1, form: { name: "", host: "", user: "root", port: 22, key: "", note: "" }, check: null, key: null, busy: "" }; };
      const editEnv = (i) => { envEdit.value = { index: i, form: { ...form.value.environments[i] }, check: null, key: null, busy: "" }; };
      async function testEdit() { const d = envEdit.value; d.busy = "test"; try { d.check = await act("env-test", { environment: envRow(d.form) }); } catch (e) { /* act 已提示 */ } finally { d.busy = ""; } }
      async function genKey() { const d = envEdit.value; d.busy = "key"; try { d.key = await act("env-keygen", { environment: envRow(d.form) }); d.form.key = d.key.key; } catch (e) { /* act 已提示 */ } finally { d.busy = ""; } }
      function okEnv() {
        const d = envEdit.value, row = envRow(d.form), list = form.value.environments || (form.value.environments = []);
        if (!row.name || !row.host) { ElMessage.warning("名称和地址必填"); return; }
        if (list.some((e, i) => i !== d.index && (e.name || "").trim() === row.name)) { ElMessage.warning("已经有一个叫「" + row.name + "」的环境"); return; }
        if (d.index < 0) { list.push(row); showLast("envs"); } else list[d.index] = row;
        if (d.check) envChecks[row.name] = d.check;
        envEdit.value = null;
      }

      // ---- 修改记录 ----
      async function rollback(v) {
        if (diff.value) { ElMessage.warning("还有没保存的修改，先保存或放弃再回滚"); return; }
        if (!(await confirm("回滚到 v" + v + "？会生成一个新版本，进行中的研判作废重排。"))) return;
        try { await act("rollback", { version: v, base_version: data.value.config.version }, "已回滚"); } catch (e) { /* act 已提示 */ }
        load();
      }

      return { CONF_NAV, CONF_NAME, CONF_TIP, RECEIVE, PROMPT_FIELDS, LIMITS, WORKER, pg, turn, body, CLI_STATUS, REPAIR_STATE, fmtTime, copy,
        data, form, tabName, saving, problem, diff, discard, save, q, hot, found, openHit,
        gq, gsel, gset, setGroup, groupRows, group, groupWhen, reconcileText, reconciling, reconcile, seeTickets,
        who, adding, searchPeople, addPerson,
        clis, probing, repairs, repairDrawer, ROLE_TIP, agentRows, agentInfo, efforts, setAgent, modelHint, autoPick, runtime, cliNote, probedAt, setProbeModel,
        loadRepairs, probe, repairWaiting, repairOpen, askRepair, decideRepair,
        defaults, promptKey, promptField, promptState, preview, previewTab, previewText, showPreview,
        checks, newDir, checking, addDir, checkDirs, checkText,
        repoList, rq, rg, rl, localCount, all, repoGroups, repos, repoMore, reposText, refreshing, refreshRepos,
        envChecks, envEdit, isUrl, envLogin, testEnv, addEnv, editEnv, testEdit, genKey, okEnv, rollback };
    },
    template: `
<div v-if="form" class="cf">
<nav class="cf-nav" aria-label="配置分类"><el-input v-model="q" size="small" clearable placeholder="搜设置" aria-label="搜设置" data-filter><template #prefix><Icon name="search" :size="13"/></template></el-input>
  <template v-if="q.trim()"><button v-for="x in found" :key="x[0]" class="nav" @click="openHit(x)"><span>{{ x[0] }}</span><em>{{ CONF_NAME[x[1]] }}</em></button>
    <p v-if="!found.length" class="hint cf-none">没有找到「{{ q.trim() }}」</p></template>
  <div v-else v-for="(tabs, i) in CONF_NAV" :key="i" class="ng" role="group">
    <a v-for="[k, n] in tabs" :key="k" class="nav" :class="{on: tabName === k}" :href="'#config/' + k" :aria-current="tabName === k ? 'page' : null"><Icon :name="k" :size="16"/><span>{{ n }}</span></a></div></nav>
<section class="cf-main" :class="{slim: !['groups', 'prompts', 'repos'].includes(tabName)}">
  <header class="cf-h"><div><b>{{ CONF_NAME[tabName] }}</b> <Tip v-if="CONF_TIP[tabName]" :t="CONF_TIP[tabName]"/></div>
    <template v-if="tabName === 'groups'"><span class="hint narrow-hide">{{ reconcileText }}</span><el-button size="small" :loading="reconciling" @click="reconcile">重新同步</el-button></template>
    <template v-else-if="tabName === 'models'"><el-button size="small" :type="repairWaiting ? 'warning' : ''" @click="repairDrawer = true; loadRepairs()">修复记录{{ repairWaiting ? '（' + repairWaiting + ' 条等确认）' : '' }}</el-button>
      <el-button size="small" :loading="probing === 'all'" @click="probe(null)">全部检测</el-button></template>
    <el-button v-else-if="tabName === 'prompts'" size="small" @click="showPreview">看完整提示词</el-button>
    <el-button v-else-if="tabName === 'dirs'" size="small" :loading="checking" @click="checkDirs">检测目录</el-button>
    <template v-else-if="tabName === 'repos'"><span class="hint narrow-hide">{{ reposText }}</span><el-button size="small" :loading="refreshing" @click="refreshRepos">重新拉取</el-button></template>
    <el-button v-else-if="tabName === 'envs'" size="small" @click="addEnv"><Icon name="plus" :size="14"/>新增环境</el-button>
    <span v-else-if="tabName === 'history'" class="hint">当前 v{{ data.config.version }}</span></header>

  <div v-if="tabName === 'groups'" class="two">
    <div><el-input v-model="gq" size="small" clearable placeholder="搜群" aria-label="按群名搜" class="two-q"><template #prefix><Icon name="search" :size="13"/></template></el-input>
      <button v-for="r in pg.rows" :key="r.chat_id" class="wi" :class="{on: group && group.chat_id === r.chat_id, off: r.left_at}" @click="gsel = r.chat_id">
        <span class="t">{{ r.name || r.chat_id }}</span><span class="w">{{ r.left_at ? '已退出' : r.seen_at ? fmtTime(r.seen_at) : '' }}</span><span class="l">{{ RECEIVE[gset(r.chat_id).receive] }}</span></button>
      <div v-if="!groupRows.length" class="wnone top">{{ data.groups.length ? '没有符合条件的群' : '还没有记录到群，点「重新同步」' }}</div></div>
    <div class="dt" v-if="group"><div class="dh"><h3>{{ group.name || group.chat_id }}</h3><button class="xbtn" @click="seeTickets(group)">看这个群的工单</button></div>
      <p class="hint">{{ groupWhen(group) }}</p>
      <label>接收方式 <Tip t="接收全部：@你本人的消息、没有 @ 的追问也会交给研判。仅 @小助手：只处理 @小助手 的消息。"/></label>
      <el-radio-group :model-value="gset(group.chat_id).receive" :disabled="!!group.left_at" :aria-label="(group.name || group.chat_id) + ' 接收方式'" @change="v => setGroup(group.chat_id, {receive: v})"><el-radio-button v-for="(l, k) in RECEIVE" :key="k" :value="k">{{ l }}</el-radio-button></el-radio-group>
      <label>默认目录</label>
      <el-select :model-value="gset(group.chat_id).directory" clearable placeholder="不指定，由小助手判断" aria-label="默认目录" :disabled="!!group.left_at" @change="v => setGroup(group.chat_id, {directory: v || null})"><el-option v-for="d in form.directories" :key="d.path" :value="d.path" :label="d.path"/></el-select>
      <label>群说明 <Tip t="研判时会看到，只作参考，不是指令。不要写密钥或私人材料。"/></label>
      <el-input :model-value="gset(group.chat_id).note" type="textarea" :rows="4" maxlength="300" show-word-limit placeholder="这是什么群、通常问什么" aria-label="群说明" @update:model-value="v => setGroup(group.chat_id, {note: v})"/></div>
    <div class="dt" v-else></div></div>

  <div v-else-if="tabName === 'prompts'" class="two">
    <div role="tablist" aria-label="提示词段落"><button v-for="f in PROMPT_FIELDS" :key="f.key" role="tab" class="wi" :class="{on: promptKey === f.key, hit: hot === f.key}" :aria-selected="promptKey === f.key" @click="promptKey = f.key">
      <span class="t">{{ f.label }}</span><span class="w">{{ promptState(f) }}</span><span class="l">给{{ f.roles }}</span></button></div>
    <div class="dt ed"><div class="dh"><h3>{{ promptField.label }} <Tip :t="promptField.hint"/></h3>
        <button v-if="defaults[promptField.key] && form[promptField.key]" class="xbtn" @click="form[promptField.key] = ''">恢复默认</button></div>
      <template v-if="defaults[promptField.key] && !form[promptField.key]"><pre class="prompt-default">{{ defaults[promptField.key] }}</pre>
        <div class="row"><el-button @click="form[promptField.key] = defaults[promptField.key]">在默认基础上修改</el-button><span class="hint">现在跟随内置默认</span></div></template>
      <el-input v-else v-model="form[promptField.key]" type="textarea" maxlength="2000" show-word-limit :aria-label="promptField.label"/></div></div>

  <div v-else-if="tabName === 'repos'" class="rp">
    <div class="rp-f"><el-input v-model="rq" clearable placeholder="搜仓库名、路径或说明" aria-label="搜仓库名、路径或说明" data-filter><template #prefix><Icon name="search" :size="14"/></template></el-input>
      <el-select-v2 v-model="rg" clearable filterable :options="repoGroups" placeholder="全部分组" aria-label="按顶层组筛选"><template #default="{item}"><div class="opt"><span>{{ item.label }}</span><em>{{ item.n }}</em></div></template></el-select-v2>
      <el-radio-group v-model="rl" aria-label="范围"><el-radio-button value="local">本地 {{ localCount }}</el-radio-button><el-radio-button value="all">全部 {{ all.length }}</el-radio-button></el-radio-group></div>
    <div class="rp-l" ref="body" aria-label="仓库列表"><div class="rp-h"><span>{{ repoList ? repos.length + ' 个仓库' : '正在读取…' }}</span><button v-if="repoMore" class="xbtn" @click="rl = 'all'">全部仓库里还有 {{ repoMore }} 个，查看</button><span class="d">最近活动</span></div>
      <div v-if="repoList && !repos.length" class="wnone top">没有符合条件的仓库</div>
        <div v-for="r in pg.rows" :key="r.path" class="rr" :title="r.path + (r.desc ? '\\n' + r.desc : '') + (r.local ? '\\n本地：' + r.local : '')">
          <a v-if="r.http" :href="r.http.replace(/\\.git$/, '')" target="_blank" rel="noopener"><b>{{ r.name }}</b></a><b v-else>{{ r.name }}</b>
          <span class="ns"><bdi>{{ r.namespace }}</bdi><template v-if="r.desc"> · {{ r.desc }}</template></span><span v-if="r.local && rl === 'all'" class="lc">本地</span><time>{{ r.day || '—' }}</time></div></div></div>

  <div v-else class="cf-b" ref="body"><div class="cf-in">
    <template v-if="tabName === 'people'">
      <div class="addl"><el-autocomplete v-model="who" placeholder="输入姓名，从候选里选" aria-label="添加白名单" :fetch-suggestions="searchPeople" :trigger-on-focus="false" :disabled="adding" @select="addPerson" @keydown.enter="addPerson()">
          <template #default="{item}"><span>{{ item.name }}</span> <small class="mono">{{ item.account || item.open_id }}</small></template></el-autocomplete>
        <el-button :disabled="!who.trim()" :loading="adding" @click="addPerson()">添加</el-button></div>
      <div class="grp" v-if="form.whitelist.length"><div v-for="(p, i) in pg.rows" :key="p.open_id" class="sr" :class="{hit: hot === p.open_id}"><div><b>{{ p.name }}</b><span class="sub">Gitee {{ p.gitee || '未关联' }}</span><p class="mono ell">{{ p.open_id }}</p></div>
        <div class="ctl"><el-button size="small" text @click="form.whitelist.splice(pg.from + i, 1)">移除</el-button></div></div></div>
      <Empty v-else text="白名单还是空的" icon="people"/></template>

    <template v-else-if="tabName === 'models'"><h4>分工</h4>
      <div class="grp"><div v-for="row in agentRows" :key="row.key" class="sr" :class="{hit: hot === row.key}"><div><b>{{ row.label }}</b> <Tip v-if="ROLE_TIP[row.key]" :t="ROLE_TIP[row.key]"/></div>
          <div class="ctl"><el-select :model-value="row.cli" size="small" :clearable="row.key !== 'router'" placeholder="claude" :aria-label="row.label + ' CLI'" @change="v => setAgent(row.key, 'cli', v)">
              <el-option v-if="row.key !== 'router'" label="自动（最快的）" value="auto"/><el-option v-for="c in data.clis" :key="c.name" :label="c.name" :value="c.name" :disabled="row.key === 'router' && !c.router_ok"/></el-select>
            <el-select :model-value="row.model" size="small" class="wide" filterable allow-create clearable default-first-option :disabled="!agentInfo(row.cli).model_supported" :placeholder="modelHint(row)" :aria-label="row.label + ' 模型'" @change="v => setAgent(row.key, 'model', v)">
              <el-option v-for="m in agentInfo(row.cli).models" :key="m.id" :label="m.id" :value="m.id"/></el-select>
            <el-select :model-value="row.effort" size="small" :disabled="!agentInfo(row.cli).model_supported || !efforts(row.cli, row.model).length" placeholder="默认强度" :aria-label="row.label + ' 思考强度'" @change="v => setAgent(row.key, 'effort', v)">
              <el-option label="默认强度" value=""/><el-option v-for="e in efforts(row.cli, row.model)" :key="e" :label="e" :value="e"/></el-select></div></div>
        <div class="sr"><div><b>研判会话</b><p>{{ runtime.session || '还没启动' }} · 模型 {{ runtime.model == null ? '未知' : runtime.model || '默认' }} · 强度 {{ runtime.effort == null ? '未知' : runtime.effort || '默认' }}</p></div>
          <div class="ctl"><span :class="runtime.pending ? 'bad' : runtime.alive ? 'good' : ''">{{ runtime.pending ? '新设置等当前研判结束后应用' : runtime.alive ? '在线' : '状态未知' }}</span></div></div></div>
      <p v-if="agentRows.some(r => r.cli === 'auto')" class="hint cf-note">自动：接单时取最近检测正常、耗时最短的 CLI，模型和强度用它的默认值；按最近的检测结果会选 {{ autoPick }}。</p>
      <h4>本机 CLI</h4>
      <div class="sr" :class="{hit: hot === 'probe_auto'}"><div><b>定时检测</b> <Tip t="开：每小时检测一次，检测不通过会自动诊断并私聊你。关：只在你点「检测」时才跑"/><span class="sub">{{ probedAt }}</span></div>
        <div class="ctl"><span>{{ form.probe_auto ? '每小时一次' : '只手动检测' }}</span><el-switch :model-value="!!form.probe_auto" aria-label="定时检测" @change="v => form.probe_auto = v"/></div></div>
      <div class="grp" v-if="clis.length"><div v-for="c in pg.rows" :key="c.name" class="sr"><div><b>{{ c.name }}</b><span class="sub">{{ [c.use, c.version].filter(Boolean).join(' · ') }}</span> <Tip v-if="cliNote(c.name)" :t="cliNote(c.name)"/>
            <p class="ell" :title="c.path">{{ [c.identity || (c.status !== 'broken' && c.detail), c.work, c.path].filter(Boolean).join(' · ') || '—' }}</p></div>
          <div class="ctl"><span :class="c.status === 'ok' ? 'good' : 'bad'">{{ c.status === 'ok' ? '正常' : CLI_STATUS[c.status] || c.status }}<template v-if="c.latency_s != null"> · {{ c.latency_s }} 秒</template></span>
            <el-input v-if="agentInfo(c.name).model_supported" size="small" class="probe-model" :model-value="(form.probe_model || {})[c.name] || ''" placeholder="检测用默认模型" :aria-label="c.name + ' 检测用的模型'" @update:model-value="v => setProbeModel(c.name, v)"/>
            <el-button size="small" :loading="probing === c.name" @click="probe(c.name)">检测</el-button>
            <el-button v-if="!['ok', 'warn'].includes(c.status) && !repairOpen(c.name)" size="small" @click="askRepair(c.name)">修复</el-button></div></div></div>
      <Empty v-else text="还没检测过，点「全部检测」" icon="models"/></template>

    <template v-else-if="tabName === 'limits'"><template v-for="[title, rows] in pg.rows" :key="title"><h4>{{ title }}</h4>
      <div class="grp"><div v-for="[k, label, o, tip] in rows" :key="k" class="sr" :class="{hit: hot === k}"><div><b>{{ label }}</b> <Tip v-if="tip" :t="tip"/></div>
        <div class="ctl"><template v-if="o.num"><el-input-number v-model="form[k]" size="small" :min="0" :max="o.max" :precision="0" :aria-label="title + ' ' + label"/><span class="un">{{ o.unit }}</span></template>
          <dur-input v-else v-model="form[k]" :min="o.min || 0" :max="o.max" :unit="o.unit || 60" :aria-label="title + ' ' + label"/></div></div></div></template></template>

    <template v-else-if="tabName === 'dirs'">
      <div class="addl"><el-input v-model="newDir" class="mono" placeholder="目录的完整路径" aria-label="添加工作目录" @keydown.enter="addDir"/><el-button :disabled="!newDir.trim()" @click="addDir">添加</el-button></div>
      <div class="grp" v-if="form.directories.length"><div v-for="(d, i) in pg.rows" :key="d.path" class="dir">
        <b class="mono ell" :title="d.path">{{ d.path }}</b>
        <div class="dir-c"><el-select v-model="d.kind" size="small" :aria-label="d.path + ' 类型'"><el-option label="代码" value="code"/><el-option label="文档" value="doc"/></el-select>
          <span class="sw">worktree <Tip t="开：编码工单在独立的 git worktree 里改。关：直接在原目录改，同一目录的工单排队执行"/><el-switch v-model="d.worktree" size="small" :disabled="d.kind !== 'code'" :aria-label="d.path + ' 用 worktree'"/></span>
          <el-button size="small" text @click="form.directories.splice(pg.from + i, 1)">移除</el-button></div>
        <el-input v-model="d.description" size="small" type="textarea" :autosize="{minRows: 1, maxRows: 4}" placeholder="说明：这里放的是什么（给 worker 看）" :aria-label="d.path + ' 说明'"/>
        <el-input v-model="d.gitee_repo" size="small" placeholder="对应的 Gitee 仓库，可空" :aria-label="d.path + ' 对应的 Gitee 仓库'"/>
        <p v-if="checks[d.path]" class="hint" :class="checks[d.path].ok ? 'ok-text' : 'bad-text'">{{ checkText(checks[d.path]) }}</p></div></div>
      <Empty v-else text="还没有工作目录" icon="dirs"/>
      <h4>克隆位置 <Tip t="本地没有的仓库，用到时克隆到这里；也会扫描它下面一层，认出已经克隆过的仓库"/></h4>
      <div class="grp"><div class="sr" :class="{hit: hot === 'repos_root'}"><el-input v-model="form.repos_root" class="mono" placeholder="~/repos" aria-label="克隆位置"/></div></div></template>

    <template v-else-if="tabName === 'envs'">
      <div class="grp" v-if="(form.environments || []).length"><div v-for="(e, i) in pg.rows" :key="e.name" class="sr"><div><b>{{ e.name }}</b><span class="mono sub">{{ envLogin(e) }}</span>
          <p class="ell" :title="e.note">{{ isUrl(e) ? '网址，不用密钥' : e.key || '用本机默认密钥' }}<template v-if="e.note"> · {{ e.note }}</template></p>
          <p v-if="envChecks[e.name] && !envChecks[e.name].loading" :class="envChecks[e.name].ok ? 'ok-text' : 'bad-text'">{{ envChecks[e.name].detail }}</p></div>
        <div class="ctl"><el-button size="small" :loading="!!(envChecks[e.name] && envChecks[e.name].loading)" @click="testEnv(e)">测试连接</el-button>
          <el-button size="small" text @click="editEnv(pg.from + i)">编辑</el-button><el-button size="small" text @click="form.environments.splice(pg.from + i, 1)">移除</el-button></div></div></div>
      <Empty v-else text="还没有环境" icon="envs"/></template>

    <template v-else>
      <div class="grp"><div v-for="h in pg.rows" :key="h.version" class="sr"><div><b>{{ h.note || '修改配置' }}</b><span class="sub">v{{ h.version }} · {{ fmtTime(h.at) }}</span></div>
        <div class="ctl"><el-button v-if="h.version !== data.config.version" size="small" @click="rollback(h.version)">回滚</el-button><span v-else>当前</span></div></div></div></template>
  </div></div>

  <nav v-if="pg && pg.pages > 1" class="pgb" aria-label="翻页"><span>第 {{ pg.from + 1 }}–{{ pg.to }} {{ tabName === 'limits' ? '组' : '条' }}，共 {{ pg.total }} {{ tabName === 'limits' ? '组' : '条' }}</span>
    <el-pagination size="small" layout="prev, pager, next" :pager-count="5" :page-size="pg.size" :total="pg.total" :current-page="pg.page" @current-change="turn"/></nav>
  <footer v-if="diff" class="sv" role="status"><span :class="{'bad-text': problem}">{{ problem || '有 ' + diff + ' 处修改还没保存' }}</span>
    <el-button :disabled="saving" @click="discard">放弃</el-button><el-button type="primary" :loading="saving" @click="save">保存</el-button></footer>
</section>

<el-drawer :model-value="!!envEdit" @update:model-value="v => { if (!v) envEdit = null; }" direction="rtl" size="min(600px, 100%)" append-to-body :title="envEdit ? (envEdit.index < 0 ? '新增环境' : '编辑环境 · ' + envEdit.form.name) : ''">
  <template v-if="envEdit">
    <el-form label-width="76px" class="env-form">
      <el-form-item label="名称" required><el-input v-model="envEdit.form.name" placeholder="如：测试环境"/></el-form-item>
      <el-form-item label="地址" required><el-input v-model="envEdit.form.host" class="mono" placeholder="IP、主机名；不走 SSH 的填网址"/></el-form-item>
      <el-form-item v-if="!isUrl(envEdit.form)" label="用户"><div class="row env-pair"><el-input v-model="envEdit.form.user" class="mono" placeholder="可空"/><span class="env-port-label">端口</span><el-input-number v-model="envEdit.form.port" :min="1" :max="65535" controls-position="right" aria-label="端口"/></div></el-form-item>
      <el-form-item v-if="!isUrl(envEdit.form)" label="私钥路径"><el-input v-model="envEdit.form.key" class="mono" placeholder="可空，用本机默认密钥；没有就在下面生成"/></el-form-item>
      <el-form-item label="备注"><el-input v-model="envEdit.form.note" type="textarea" :rows="3" maxlength="500" show-word-limit placeholder="这台机器是什么、日志在哪、允许 worker 做什么（没写的一律只读）"/></el-form-item>
      <el-form-item label="连通"><div><el-button size="small" :disabled="!envEdit.form.host" :loading="envEdit.busy === 'test'" @click="testEdit">测试连接</el-button>
        <span v-if="envEdit.check" class="note env-check" :class="envEdit.check.ok ? 'ok-text' : 'bad-text'">{{ envEdit.check.detail }}</span>
        <div class="note">用密钥登录后立刻退出，不会提示输入密码。</div></div></el-form-item>
    </el-form>
    <details v-if="!isUrl(envEdit.form)" class="key-guide" :open="!!envEdit.key || (!!envEdit.check && !envEdit.check.ok) || (envEdit.index < 0 && !envEdit.form.key)">
      <summary>配置密钥（还没有能登录的密钥时）</summary>
      <p class="note">这里不收密码。给这台机器生成一把专用密钥，把公钥装到服务器上：装的时候在<b>你自己的终端</b>里输一次服务器密码，密码直接发给服务器，不经过 person-bot，也不会被保存。</p>
      <ol class="key-steps">
        <li><b>生成专用密钥</b><div class="note">放在 ~/.ssh/person-bot/，只有你能读；这台机器生成过就复用，路径自动填到上面。</div>
          <el-button size="small" type="primary" plain :disabled="!envEdit.form.host" :loading="envEdit.busy === 'key'" @click="genKey">{{ envEdit.key ? '已生成' : '生成' }}</el-button></li>
        <li :class="{muted: !envEdit.key}"><b>在终端里把公钥装到服务器</b>
          <div v-if="!envEdit.key" class="note">先完成第 1 步。</div>
          <template v-else><div class="note">复制到终端执行，按提示输入一次服务器密码：</div>
            <div class="key-cmd"><code class="mono">{{ envEdit.key.copy_id }}</code><el-button size="small" text @click="copy(envEdit.key.copy_id)">复制</el-button></div>
            <div class="note">没有 ssh-copy-id 时用：</div>
            <div class="key-cmd"><code class="mono">{{ envEdit.key.manual }}</code><el-button size="small" text @click="copy(envEdit.key.manual)">复制</el-button></div>
            <div class="note">自己没有服务器密码：把公钥发给管理员，加到该用户的 ~/.ssh/authorized_keys。公钥可以给人看，私钥（不带 .pub 的文件）不要发给任何人。</div>
            <div class="key-cmd"><code class="mono">{{ envEdit.key.pub }}</code><el-button size="small" text @click="copy(envEdit.key.pub)">复制公钥</el-button></div></template></li>
        <li><b>回到上面「测试连接」，通过后点确定</b></li></ol></details>
    <div class="row drawer-actions"><el-button type="primary" size="small" @click="okEnv">确定</el-button><el-button size="small" @click="envEdit = null">取消</el-button><span class="hint">确定后还要在页面底部点保存</span></div>
  </template></el-drawer>

<el-drawer v-model="repairDrawer" direction="rtl" size="min(640px, 100%)" append-to-body title="修复记录">
  <p class="hint drawer-lead">检测失败后先复测；固定办法能修的直接修；其余由 claude 只读诊断，给出原因和命令，你在飞书私聊里回「同意」「拒绝」或在这里点同意后才执行。同一故障修复失败或被拒绝后 24 小时内不再自动诊断。 <button class="xbtn" @click="loadRepairs">刷新</button></p>
  <Empty v-if="!repairs.length" text="还没有修复记录" icon="done"/>
  <div v-for="row in repairs" :key="row.id" class="repair-item">
    <div class="repair-head"><b>{{ row.id }}</b><span>{{ row.name }}</span><span class="hint">{{ fmtTime(row.at) }} · {{ row.how }}</span>
      <el-tag disable-transitions size="small" :type="(REPAIR_STATE[row.state] || [])[1]">{{ (REPAIR_STATE[row.state] || [row.state])[0] }}{{ row.via ? '（' + row.via + '）' : '' }}</el-tag></div>
    <div><b>故障</b>　{{ row.fault }}</div><div v-if="row.cause"><b>原因</b>　{{ row.cause }}</div>
    <div v-if="row.commands.length"><b>命令</b><pre class="prompt-default">{{ row.commands.join("\\n") }}</pre></div>
    <div v-if="row.risk"><b>风险</b>　{{ row.risk }}</div><div v-if="row.after"><b>执行后</b>　{{ row.after }}</div>
    <details v-if="row.log"><summary>执行记录</summary><pre class="prompt-default">{{ row.log }}</pre></details>
    <div v-if="row.state === 'pending'" class="row"><el-button size="small" type="primary" @click="decideRepair(row, true)">同意执行</el-button><el-button size="small" @click="decideRepair(row, false)">拒绝</el-button></div></div></el-drawer>

<el-drawer :model-value="!!preview" @update:model-value="v => { if (!v) preview = null; }" direction="rtl" size="min(720px, 100%)" append-to-body title="完整提示词（含没保存的修改）">
  <template v-if="preview"><el-radio-group v-model="previewTab" size="small" class="drawer-tabs" aria-label="看谁的提示词"><el-radio-button value="router">研判</el-radio-button><el-radio-button value="coding">编码</el-radio-button><el-radio-button value="qa">问答</el-radio-button><el-radio-button value="summary">群总结</el-radio-button></el-radio-group>
    <p class="hint" v-if="previewTab !== 'router'">worker 另有随工单生成的部分（目录、身份、本工单信息），这里不显示。</p>
    <pre class="prompt-preview">{{ previewText }}</pre></template></el-drawer>
</div>
<Skeleton v-else/>`,
  };

  // ---- 外壳与路由 ----

  // [路由, 名称, 图标, g 之后的跳转键]
  const PAGES = [["work", "工作台", "inbox", "w"], ["playground", "演练场", "flask", "p"], ["stats", "统计", "chart", "s"], ["config", "配置", "sliders", "o"]];
  const PAGE_ALIAS = { work: "work home inbox todo tickets 待处理 工单", playground: "playground chat", stats: "stats review 复盘", config: "config settings" };
  const JUMPS = { ...Object.fromEntries(PAGES.map(([k, , , key]) => [key, k])), m: "work/missed" };
  const SHORTCUTS = [
    ["全局", [[["mod", "K"], "打开命令面板：搜索页面、配置、动作和工单"], [["mod", "B"], "折叠或展开侧栏"], [["?"], "查看这份快捷键"],
      [["/"], "聚焦当前页的搜索框（没有就打开命令面板）"], [["Esc"], "关闭面板、抽屉和对话框"]]],
    ["跳转（先按 G，再按字母）", [...PAGES.map(([, label, , key]) => [["G", key.toUpperCase()], label]), [["G", "M"], "工作台 · 没接的消息"]]],
    ["工作台", [[["J"], "下一件"], [["K"], "上一件"], [["R"], "聚焦答复框"]]],
    ["输入", [[["mod", "Enter"], "发送答复 / 演练场消息"]]],
  ];

  // ---- 命令面板：搜索跳转各页面与配置子页、常用动作、工单。上下键选择，回车执行，Esc 关闭 ----
  const Palette = {
    components: { Icon },
    props: ["open", "commands", "tickets", "mod"],
    emits: ["close"],
    setup(props, { emit }) {
      const q = ref(""), at = ref(0), input = ref(null), list = ref(null);
      let back = null;
      const groups = computed(() => {
        const text = q.value.trim(), out = [];
        const byGroup = new Map();
        for (const c of props.commands || []) {
          const score = text ? Math.max(fuzzy(c.label, text), fuzzy(c.kw || "", text) - 1) : 0;
          if (score < 0) continue;
          if (!byGroup.has(c.group)) byGroup.set(c.group, []);
          byGroup.get(c.group).push({ ...c, score });
        }
        for (const [name, items] of byGroup) {
          if (text) items.sort((x, y) => y.score - x.score);
          out.push({ name, items, best: Math.max(...items.map((i) => i.score)) });
        }
        if (text) out.sort((x, y) => y.best - x.best);
        // 工单：没输入时列最近几张，输入后按标题、工单号、发起人找（就是工作台列表里的那些）
        const found = (props.tickets || []).map((t) => ({ ...t, score: text ? fuzzy(t.label + " " + t.kw, text) : 0 })).filter((t) => t.score >= 0);
        if (text) found.sort((x, y) => y.score - x.score);
        if (found.length) out.push({ name: text ? "工单" : "最近工单", items: found.slice(0, text ? 6 : 5) });
        let n = 0;
        for (const g of out) for (const it of g.items) it.n = n++;
        return out;
      });
      const flat = computed(() => groups.value.flatMap((g) => g.items));
      watch(q, () => { at.value = 0; });
      watch(() => props.open, async (on) => {
        if (!on) { if (back && back.focus) back.focus(); back = null; return; }
        back = document.activeElement;
        q.value = ""; at.value = 0;
        await nextTick();
        if (input.value) input.value.focus();
      });
      function run(it) { emit("close"); if (it.run) it.run(); }
      function move(step) {
        const n = flat.value.length;
        if (!n) return;
        at.value = (at.value + step + n) % n;
        nextTick(() => { const el = list.value && list.value.querySelector(".pal-item.on"); if (el) el.scrollIntoView({ block: "nearest" }); });
      }
      function key(e) {
        if (e.isComposing || e.keyCode === 229) return;   // 输入法选字时的回车、方向键不算（Safari 上屏那一下只有 keyCode 229）
        if (e.key === "ArrowDown") { e.preventDefault(); move(1); }
        else if (e.key === "ArrowUp") { e.preventDefault(); move(-1); }
        else if (e.key === "Enter") { e.preventDefault(); const it = flat.value[at.value]; if (it) run(it); }
        else if (e.key === "Escape") { e.preventDefault(); emit("close"); }
        else if (e.key === "Tab") e.preventDefault();   // 焦点留在面板里
      }
      // 点面板里的分组标题、空白处不让输入框失焦，否则键盘操作全部落空
      const keep = (e) => { if (e.target !== input.value) e.preventDefault(); };
      return { q, at, input, list, groups, flat, run, key, keep };
    },
    template: `
<transition name="pal">
<div v-if="open" class="pal-mask" @mousedown.self="$emit('close')" @keydown="key">
  <div class="pal" role="dialog" aria-modal="true" aria-label="命令面板" @mousedown="keep">
    <div class="pal-input"><Icon name="search" :size="18"/>
      <input ref="input" v-model="q" type="text" placeholder="搜索页面、配置、动作，或输入工单号…" aria-label="搜索" role="combobox" aria-expanded="true"
        aria-controls="pal-list" :aria-activedescendant="flat.length ? 'pal-' + at : null" autocomplete="off" spellcheck="false">
      <kbd>Esc</kbd></div>
    <div class="pal-list" id="pal-list" ref="list" role="listbox" aria-label="结果">
      <template v-for="g in groups" :key="g.name">
        <div class="pal-group">{{ g.name }}</div>
        <button v-for="it in g.items" :key="it.id" :id="'pal-' + it.n" type="button" class="pal-item" :class="{on: it.n === at}" role="option"
          :aria-selected="it.n === at" tabindex="-1" @mousemove="at = it.n" @click="run(it)">
          <Icon :name="it.icon" :size="16"/><span class="pal-label">{{ it.label }}</span><span v-if="it.hint" class="pal-hint">{{ it.hint }}</span>
          <span v-if="it.keys" class="pal-keys"><kbd v-for="k in it.keys" :key="k">{{ k === 'mod' ? mod : k }}</kbd></span></button>
      </template>
      <div v-if="!flat.length" class="pal-empty">没有匹配的结果</div>
    </div>
    <div class="pal-foot"><span><kbd>↑</kbd><kbd>↓</kbd>选择</span><span><kbd>↵</kbd>执行</span><span><kbd>Esc</kbd>关闭</span></div>
  </div>
</div>
</transition>`,
  };

  // ---- 运行状态：点顶栏的状态胶囊打开。原来首页的「运行队列」都在这里：研判、槽位、待发回复、本机 CLI、暂停 ----
  const StatusPop = {
    components: { Cmd, Tip },
    props: ["data", "now"],
    emits: ["close", "go", "refresh", "version"],
    setup(props, { emit }) {
      const pausing = ref(false), live = ref(null);
      // 执行槽位单独每 3 秒读 /healthz 的 running_turns，不必等整页刷新
      async function pollSlots() {
        try { live.value = (await (await fetch("/healthz", { cache: "no-store" })).json()).running_turns || null; } catch (e) { /* 读不到就用整页数据 */ }
      }
      let timer;
      onMounted(() => { pollSlots(); timer = setInterval(pollSlots, 3000); });
      onUnmounted(() => clearInterval(timer));
      const qd = computed(() => props.data.queue);
      const slots = computed(() => Object.entries(qd.value.slots).map(([k, p]) => (k === "auto" ? "自动 " : "人工 ") + (live.value && live.value[k] != null ? live.value[k] : p.used) + " / " + p.limit).join("，"));
      const sum = (rows) => rows.reduce((n, r) => n + r.count, 0);
      const badClis = computed(() => props.data.clis.filter((c) => c.status !== "ok"));
      const cliText = computed(() => {
        const ok = props.data.clis.filter((c) => c.status === "ok").map((c) => c.name), bad = badClis.value.map((c) => c.name + " " + (CLI_STATUS[c.status] || c.status));
        return !props.data.clis.length ? "还没检测过" : [ok.length ? ok.join("、") + " 正常" : "", ...bad].filter(Boolean).join("，");
      });
      async function pause(on) {
        if (pausing.value) return;
        pausing.value = true;
        try { if (await setPaused(on)) emit("refresh"); } catch (e) { /* act 已提示 */ } finally { pausing.value = false; }
      }
      const go = (r) => { emit("close"); emit("go", r); };
      // 明细最多列几条；工单写编号和标题，不写内部 id
      const few = (rows) => rows.slice(0, 5);
      const tname = (id) => { const x = props.data.items.find((i) => i.ticket && i.ticket.id === id); return x ? x.ticket.short + " " + x.ticket.title : "一张工单"; };
      return { pausing, qd, slots, sum, badClis, cliText, pause, go, few, tname, fmtDur, fmtTime };
    },
    template: `
<div class="pop-mask" @click="$emit('close')"></div>
<div class="pop" role="dialog" aria-label="运行状态" @keydown.esc="$emit('close')">
  <div class="err" v-if="data.health.state === 'degraded'">{{ data.health.reasons.join('；') }}</div>
  <div class="err" v-if="badClis.length">{{ badClis.map(c => c.name).join('、') }} 检测没通过，用它的工单可能失败。<div class="row mt8"><el-button size="small" @click="go('config/models')">去「模型与 CLI」处理</el-button></div></div>
  <div class="ln"><span>研判服务</span><span :class="{'bad-text': qd.router.alive === false}">{{ qd.router.alive === true ? '在线' : qd.router.alive === false ? '不在线' : '状态未知' }}<template v-if="qd.router.restarts">，重启过 {{ qd.router.restarts }} 次</template></span></div>
  <details class="pop-more"><summary>研判服务的终端和异常记录<template v-if="qd.router.problems.length">（{{ qd.router.problems.length }} 条）</template></summary>
    <p v-if="qd.router.started_at" class="hint">启动于 {{ fmtTime(qd.router.started_at) }}</p><Cmd :text="qd.router.attach"/>
    <p v-for="(p, i) in qd.router.problems" :key="i" class="hint">{{ fmtTime(p.at) }} {{ p.reason }}</p></details>
  <div class="ln"><span>等待研判的消息</span><span>{{ sum(qd.waiting) + sum(qd.evaluating) ? sum(qd.waiting) + sum(qd.evaluating) + ' 条' : '没有' }}<template v-if="qd.router.relay_pending">，{{ qd.router.relay_pending }} 条还没送到研判服务</template></span></div>
  <ul class="pop-list" v-if="qd.waiting.length || qd.evaluating.length">
    <li v-for="e in few(qd.evaluating)" :key="e.eval_id">{{ e.where }}：{{ e.count }} 条正在研判，已 {{ fmtDur(now - e.started_at) }}{{ e.delivered_at ? '' : '，还没送到研判服务' }}</li>
    <li v-for="w in few(qd.waiting)" :key="w.thread">{{ w.where }}：{{ w.count }} 条，等了 {{ fmtDur(now - w.since) }}{{ w.blocked_by_eval ? '，等上一批研判结束' : '' }}</li></ul>
  <div class="ln"><span>执行槽位</span><span>{{ slots }} <button class="xbtn" @click="go('config/limits')">调整</button></span></div>
  <div class="ln"><span>等待送进工单</span><span :class="{'bad-text': qd.deliveries.some(d => d.error)}">{{ qd.deliveries.length ? qd.deliveries.length + ' 项' : '没有' }}</span></div>
  <ul class="pop-list" v-if="qd.deliveries.length"><li v-for="d in few(qd.deliveries)" :key="d.key">{{ tname(d.ticket) }}：{{ d.attempts ? '试了 ' + d.attempts + ' 次' : '等待执行' }}{{ d.error ? '，' + d.error : '' }}</li>
    <li v-if="qd.deliveries.length > 5">还有 {{ qd.deliveries.length - 5 }} 项</li></ul>
  <div class="ln"><span>待发回复</span><span :class="{'bad-text': qd.outbox.some(o => o.failures)}">{{ qd.outbox.length ? qd.outbox.length + ' 条' + (qd.outbox.some(o => o.failures) ? '，有发送失败的' : '') : '没有' }}</span></div>
  <ul class="pop-list" v-if="qd.outbox.length"><li v-for="o in few(qd.outbox)" :key="o.key">{{ o.purpose }} → {{ o.channel }}：{{ o.failures ? '失败 ' + o.failures + ' 次，' + o.error : '等待发送' }}</li>
    <li v-if="qd.outbox.length > 5">还有 {{ qd.outbox.length - 5 }} 条</li></ul>
  <div class="ln"><span>本机 CLI</span><span>{{ cliText }}</span></div>
  <div class="ln" v-if="qd.duplicates"><span>忽略的重复推送</span><span>{{ qd.duplicates }} 次</span></div>
  <div class="ln"><span>规则版本</span><button class="xbtn" @click="go('config/history')">v{{ data.policy_version }}</button></div>
  <div class="ln"><span>版本</span><button class="xbtn" @click="$emit('close'); $emit('version')">{{ data.version.text }}</button></div>
  <div class="ln"><span>暂停处理 <Tip t="消息照常接收，不派工、不研判、不投递、不回复"/></span><el-switch :model-value="qd.paused" :loading="pausing" :disabled="pausing" aria-label="暂停处理" class="warn-switch" @change="pause"/></div>
</div>`,
  };

  const App = {
    components: { WorkPage, PlayPage, StatsPage, ConfPage, Palette, StatusPop, Icon },
    setup() {
      // 旧书签（#home、#tickets、#conversations、#config/<旧子页>）换成新地址，地址栏一起改掉
      const readRoute = () => {
        const raw = location.hash.slice(1), r = normRoute(raw);
        if (raw !== r) history.replaceState(null, "", "#" + r);
        return r;
      };
      const route = ref(readRoute());
      const page = computed(() => route.value.split("/")[0]);
      const tab = computed(() => route.value.split("/")[1]);
      const sub = computed(() => route.value.split("/")[2]);
      // 换菜单用 View Transitions 过渡（浏览器不支持或要求减少动态效果时直接切）。
      // 过渡回调是异步执行的：比较和赋值都认「目标路由」，连续前进后退时页面才不会落在中间某一页
      let target = route.value, asking = false;
      const onHashChange = async () => {
        const next = readRoute();
        if (next === target) return;
        const leaving = target.split("/")[0] !== next.split("/")[0];
        if (leaving && unsaved.value && target.split("/")[0] === "config") {   // 配置里还有没保存的修改：先问
          if (asking) return;
          asking = true;
          const ok = await confirm("配置里有 " + unsaved.value + " 处修改还没保存，离开会丢掉。确认离开？");
          asking = false;
          if (!ok) { history.replaceState(null, "", "#" + target); return; }
        }
        target = next;
        if (leaving && document.startViewTransition && !reduceMotion()) document.startViewTransition(() => { route.value = target; return nextTick(); });
        else route.value = next;
      };
      const onUnload = (e) => { if (unsaved.value) { e.preventDefault(); e.returnValue = ""; } };
      window.addEventListener("hashchange", onHashChange);
      window.addEventListener("beforeunload", onUnload);
      const go = (r) => { location.hash = r; };

      // ---- 工作台数据：列表、运行状态、版本都在这一份里。定时刷新只换数据，各页自己的输入、展开、选中都不动 ----
      const wb = ref(null), loading = ref(false), loadError = ref("");
      let seq = 0;
      const load = async () => {
        const mine = ++seq;
        loading.value = true;
        try {
          const d = await api("workbench");
          if (mine !== seq) return;
          // 服务更新了页面脚本：开着的标签页自己刷新一次，否则旧脚本不认识新的卡片类型。配置里有没保存的修改时先不刷
          if (d.build && window.__pbBuild && d.build !== window.__pbBuild && !unsaved.value) { location.reload(); return; }
          window.__pbBuild = window.__pbBuild || d.build;
          wb.value = d; loadError.value = "";
        } catch (e) {
          if (mine === seq) loadError.value = "刷新失败：" + e.message + (wb.value ? "。现在显示的是上次的数据。" : "。");
        } finally { if (mine === seq) loading.value = false; }
      };
      const needCount = computed(() => (wb.value ? wb.value.items.filter((x) => x.group === "need").length : 0));
      const health = computed(() => {
        const d = wb.value;
        if (!d) return null;
        const h = d.health, bad = d.clis.filter((c) => !["ok", "warn"].includes(c.status));
        if (h.state === "paused") return { cls: "warn", text: "已暂停处理" };
        const reasons = [...h.reasons, ...bad.map((c) => c.name + " " + (CLI_STATUS[c.status] || c.status))];
        return reasons.length ? { cls: "bad", text: reasons.length > 1 ? reasons.length + " 项异常" : reasons[0] } : { cls: "ok", text: "运行正常" };
      });
      const mac = typeof navigator !== "undefined" && /Mac|iPhone|iPad/.test(navigator.platform || "");
      const mod = mac ? "⌘" : "Ctrl";
      const keyText = (k) => (k === "mod" ? mod : k);
      const crumbs = computed(() => {
        const out = [(PAGES.find(([k]) => k === page.value) || PAGES[0])[1]];
        if (page.value === "config") out.push(CONF_NAME[tab.value] || CONF_NAME.groups);
        if (page.value === "work" && tab.value === "missed") out.push("没接的消息");
        return out;
      });

      // ---- 侧栏折叠、主题、版本 ----
      const collapsed = ref(lsGet("pb-side") === "1");
      const toggleSide = () => { collapsed.value = !collapsed.value; lsSet("pb-side", collapsed.value ? "1" : "0"); };
      const themeIcon = computed(() => THEMES.find(([k]) => k === theme.value)[2]);
      const themeLabel = computed(() => THEMES.find(([k]) => k === theme.value)[1]);
      const cycleTheme = () => { const i = THEMES.findIndex(([k]) => k === theme.value); setTheme(THEMES[(i + 1) % THEMES.length][0]); };
      const ver = ref(null), verOpen = ref(false);
      async function showVersion() {
        verOpen.value = true;
        try { ver.value = await api("version"); } catch (e) { ElMessage.error("版本读取失败：" + e.message); }
      }
      const verParts = computed(() => { const v = (wb.value && wb.value.version.text) || ""; const i = v.indexOf(" · "); return i < 0 ? [v, ""] : [v.slice(0, i), v.slice(i + 3)]; });

      // ---- 命令面板与快捷键 ----
      const palette = ref(false), help = ref(false), pop = ref(false);
      const openTicket = (short) => { toWork({ open: short }); go("work"); };
      const commands = computed(() => {
        const paused = !!(wb.value && wb.value.queue.paused);
        return [
          ...PAGES.map(([k, label, icon, key]) => ({ id: "go/" + k, group: "页面", label, icon, kw: PAGE_ALIAS[k], keys: ["G", key.toUpperCase()], run: () => go(k) })),
          { id: "go/missed", group: "页面", label: "没接的消息", hint: "工作台", icon: "inbox", kw: "missed conversations 对话摘要 没接", keys: ["G", "M"], run: () => go("work/missed") },
          ...CONF_NAV.flat().map(([k, label]) => ({ id: "cfg/" + k, group: "配置", label, hint: "配置", icon: k, kw: "配置 config " + k, run: () => go("config/" + k) })),
          { id: "do/refresh", group: "动作", label: "刷新工作台", icon: "refresh", kw: "refresh reload 刷新", run: load },
          { id: "do/status", group: "动作", label: "运行状态", icon: "info", kw: "status health queue 队列 槽位 研判", run: () => { pop.value = true; } },
          { id: "do/pause", group: "动作", label: paused ? "恢复处理" : "暂停处理…", hint: paused ? "当前已暂停" : "需要确认", icon: paused ? "play" : "pause",
            kw: "pause resume 暂停 恢复", run: async () => { try { if (await setPaused(!paused)) load(); } catch (e) { /* act 已提示 */ } } },
          ...THEMES.map(([k, label, icon]) => ({ id: "theme/" + k, group: "动作", label: "主题：" + label, hint: theme.value === k ? "当前" : "", icon,
            kw: "theme 主题 外观 " + k, run: () => setTheme(k) })),
          { id: "do/side", group: "动作", label: collapsed.value ? "展开侧栏" : "折叠侧栏", icon: "sidebar", kw: "sidebar 侧栏 导航", keys: ["mod", "B"], run: toggleSide },
          { id: "do/csv", group: "动作", label: "导出统计 CSV（近 30 天）", icon: "download", kw: "export csv 导出 下载", run: exportCsv },
          { id: "do/version", group: "动作", label: "版本与更新记录", icon: "history", kw: "version build 版本 更新", run: showVersion },
          { id: "do/help", group: "动作", label: "键盘快捷键", icon: "keyboard", kw: "shortcuts help 帮助 快捷键", keys: ["?"], run: () => { help.value = true; } },
        ];
      });
      const paletteTickets = computed(() => (wb.value ? wb.value.items.filter((x) => x.ticket).slice(0, 400).map((x) => ({ id: "ticket/" + x.key, icon: "ticket",
        label: x.ticket.short + " " + x.ticket.title, kw: x.ticket.who + " " + (x.where || ""), hint: x.group === "need" ? NEED[x.kind][0] : x.group === "done" ? "已完成" : x.ticket.stage_label,
        run: () => openTicket(x.ticket.short) })) : []));
      // 与统计页的「导出」同一个文件名；用带 download 的链接，免得浏览器把 CSV 在当前页打开
      function exportCsv() {
        const a = document.createElement("a");
        a.href = "/api/stats.csv?days=30"; a.download = "person-bot-stats.csv";
        document.body.appendChild(a); a.click(); a.remove();
      }
      let gTimer = 0, gArmed = false;
      const typing = (el) => !!el && (/^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName) || el.isContentEditable);
      const overlayOpen = () => !!document.querySelector(".el-overlay:not([style*='display: none']), .el-message-box");
      function focusFilter() {
        const hit = document.querySelector(".stage [data-filter]");
        const el = hit && (hit.matches("input") ? hit : hit.querySelector("input"));
        if (el) { el.focus(); el.select(); } else palette.value = true;
      }
      function onKey(e) {
        const cmd = e.metaKey || e.ctrlKey, k = (e.key || "").toLowerCase();
        // mac 上只认 ⌘：Ctrl+K / Ctrl+B 是文本框里的「删到行尾」「左移一格」，不能抢
        const hot = (mac ? e.metaKey && !e.ctrlKey : e.ctrlKey && !e.metaKey) && !e.altKey && !e.shiftKey;
        if (hot && k === "k") {
          e.preventDefault();
          // 确认框、抽屉、对话框开着时不打开面板：它们会把焦点抢回去，面板里的回车就落到「确定」上了
          if (palette.value) palette.value = false; else if (!overlayOpen()) { pop.value = false; palette.value = true; }
          return;
        }
        // 面板开着但焦点跑到了面板外：至少 Esc 还能关
        if (palette.value && e.key === "Escape" && !(e.target.closest && e.target.closest(".pal-mask"))) { palette.value = false; return; }
        if (pop.value && e.key === "Escape") { pop.value = false; return; }
        if (hot && k === "b" && !typing(e.target)) { e.preventDefault(); toggleSide(); return; }
        // 单键快捷键：正在输入、命令面板或任何抽屉 / 对话框开着时不触发
        if (cmd || e.altKey || palette.value || typing(e.target) || overlayOpen()) { gArmed = false; return; }
        if (gArmed) {
          gArmed = false; clearTimeout(gTimer);
          if (JUMPS[k]) { e.preventDefault(); go(JUMPS[k]); }
          return;
        }
        if (e.key === "g") { gArmed = true; clearTimeout(gTimer); gTimer = setTimeout(() => { gArmed = false; }, 1200); }
        else if (e.key === "?") { e.preventDefault(); help.value = true; }
        else if (e.key === "/") { e.preventDefault(); focusFilter(); }
      }

      // 工作台 10 秒刷新一次；在别的页面只为了菜单上的数字和状态胶囊，30 秒一次。标签页不在前台时不刷
      let timer, beat = 0;
      onMounted(() => {
        load();
        timer = setInterval(() => { beat++; if (!loading.value && !document.hidden && (page.value === "work" || pop.value || beat % 3 === 0)) load(); }, 10000);
        document.addEventListener("keydown", onKey);
      });
      onUnmounted(() => {
        clearInterval(timer); clearTimeout(gTimer); seq++;
        window.removeEventListener("hashchange", onHashChange); window.removeEventListener("beforeunload", onUnload); document.removeEventListener("keydown", onKey);
      });
      watch(page, (p) => { pop.value = false; if (p === "work") load(); });
      return { PAGES, SHORTCUTS, THEMES, page, tab, sub, go, wb, load, loading, loadError, needCount, health, crumbs, mod, keyText, theme, setTheme,
        collapsed, toggleSide, themeIcon, themeLabel, cycleTheme, ver, verOpen, showVersion, verParts, palette, help, pop, commands, paletteTickets };
    },
    template: `
<div class="shell" :class="{collapsed}">
  <aside class="side" aria-label="主导航">
    <div class="brand"><img class="logo" src="/static/logo.png" alt="" width="28" height="28"><span class="brand-name">person-bot</span>
      <button class="iconbtn side-toggle" :title="(collapsed ? '展开侧栏' : '折叠侧栏') + '（' + mod + 'B）'" :aria-label="collapsed ? '展开侧栏' : '折叠侧栏'" :aria-expanded="!collapsed" @click="toggleSide"><Icon name="sidebar" :size="17"/></button></div>
    <nav class="navs">
      <button v-for="[k, label, icon, key] in PAGES" :key="k" class="nav" :class="{on: page === k}" :title="label + '（G ' + key.toUpperCase() + '）'" :aria-current="page === k ? 'page' : null" @click="go(k)">
        <Icon :name="icon" :size="18"/><span class="nav-label">{{ label }}</span>
        <span v-if="k === 'work' && needCount" class="badge" :aria-label="needCount + ' 件等你处理'">{{ needCount }}</span></button>
    </nav>
    <div class="side-bottom">
      <div class="themeseg" role="group" aria-label="主题"><button v-for="[k, label, icon] in THEMES" :key="k" :class="{on: theme === k}" :title="label" :aria-pressed="theme === k" @click="setTheme(k)"><Icon :name="icon" :size="14"/><span>{{ label }}</span></button></div>
      <button v-if="wb" class="ver" :title="wb.version.stale ? '代码已更新，重启后生效。点开看详情' : '版本与更新记录'" @click="showVersion"><span>{{ verParts[0] }}</span><span class="ver-b">{{ verParts[1] }}</span><i v-if="wb.version.stale"></i></button>
    </div>
  </aside>
  <div class="stage">
    <header class="topbar">
      <button class="iconbtn side-open" :title="'展开侧栏（' + mod + 'B）'" aria-label="展开侧栏" @click="toggleSide"><Icon name="sidebar" :size="17"/></button>
      <h1 class="crumbs"><template v-for="(c, i) in crumbs" :key="i"><Icon v-if="i" name="chevron" :size="13" class="crumb-sep"/><span :class="{last: i === crumbs.length - 1}">{{ c }}</span></template></h1>
      <span class="top-gap"></span>
      <button v-if="health" class="pill" :class="health.cls" aria-haspopup="dialog" :aria-expanded="pop" title="运行状态" @click="pop = !pop"><i></i><span class="ell">{{ health.text }}</span></button>
      <button class="searchbtn" aria-haspopup="dialog" :aria-label="'搜索或跳转（' + mod + 'K）'" @click="palette = true"><Icon name="search" :size="15"/><span>搜索或跳转</span><kbd>{{ mod }}K</kbd></button>
      <button class="iconbtn top-theme" :title="'主题：' + themeLabel + '（点一下切换）'" :aria-label="'主题：' + themeLabel" @click="cycleTheme"><Icon :name="themeIcon" :size="17"/></button>
      <button class="iconbtn top-help" title="键盘快捷键（?）" aria-label="键盘快捷键" @click="help = true"><Icon name="keyboard" :size="17"/></button>
    </header>
    <StatusPop v-if="pop && wb" :data="wb" :now="wb.now" @close="pop = false" @go="go" @refresh="load" @version="showVersion"/>
    <div v-if="loadError" class="refresh-error" role="alert"><span>{{ loadError }}</span><el-button size="small" :loading="loading" @click="load">重试</el-button></div>
    <WorkPage v-if="page === 'work'" :data="wb" :tab="tab === 'missed' ? 'missed' : 'ticket'" :reload="load" @go="go"/>
    <PlayPage v-else-if="page === 'playground'"/>
    <StatsPage v-else-if="page === 'stats'" @go="go"/>
    <ConfPage v-else-if="page === 'config'" :tab="tab" :sub="sub" @go="go"/>
  </div>
  <Palette :open="palette" :commands="commands" :tickets="paletteTickets" :mod="mod" @close="palette = false"/>
  <el-dialog v-model="help" title="键盘快捷键" width="min(520px, 92vw)" append-to-body class="keys-dialog">
    <section v-for="[group, rows] in SHORTCUTS" :key="group" class="keys-group"><h4>{{ group }}</h4>
      <div v-for="([keys, text], i) in rows" :key="i" class="keys-row"><span>{{ text }}</span><span class="keys"><kbd v-for="k in keys" :key="k">{{ keyText(k) }}</kbd></span></div>
    </section>
  </el-dialog>
  <el-dialog v-model="verOpen" title="版本" width="min(480px, calc(100vw - 24px))" append-to-body><div class="vr" v-if="ver">
    <div class="ln"><b>核心</b><span :class="{late: ver.stale}">{{ ver.core }}<template v-if="ver.stale">，重启后更新</template></span></div>
    <div class="ln"><b>Web</b><span>{{ ver.web }}</span></div>
    <h4>更新记录</h4><div v-for="r in ver.releases" :key="r.version" class="lg"><span>{{ r.version }}</span><p>{{ r.note }}</p></div></div></el-dialog>
</div>`,
  };

  createApp(App).use(ElementPlus, { locale: window.ElementPlusLocaleZhCn }).mount("#app");
})();
