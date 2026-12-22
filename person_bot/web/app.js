/* person-bot 后台（Vue 3 + Element Plus，无构建）。数据来自 /api/*，写操作带 X-Admin-Token。 */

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
function ago(t, now) { return t ? fmtDur((now || Date.now() / 1000) - t) + "前" : ""; }

// 把 worker 回答里的 Markdown 转成 HTML（演练场用）。先整体转义再加标签，所以原文里的 HTML 不会被执行；链接只认 http(s)。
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

if (typeof module !== "undefined") module.exports = { fmtDur, fmtPct, durUnit, durUnits, mdHtml, fuzzy };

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
  function saveTheme(t) { try { localStorage.setItem("pb-theme", t); } catch (e) { /* 不存也能用 */ } }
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
    theme.value = t; saveTheme(t);
    if (!reduceMotion()) {
      root.classList.add("theming");
      clearTimeout(themingTimer); themingTimer = setTimeout(() => root.classList.remove("theming"), 360);
    }
    applyDark();
  }
  applyDark(); mq.addEventListener("change", applyDark);
  // 侧栏折叠成图标栏：状态存 localStorage
  function loadSide() { try { return localStorage.getItem("pb-side") === "1"; } catch (e) { return false; } }
  function saveSide(v) { try { localStorage.setItem("pb-side", v ? "1" : "0"); } catch (e) { /* 不存也能用 */ } }

  async function api(name, query) {
    const qs = query ? "?" + new URLSearchParams(Object.entries(query).filter(([, v]) => v !== "" && v != null)) : "";
    const r = await fetch("/api/" + name + qs);
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || r.status);
    return d;
  }
  async function act(name, body, okText) {
    const r = await fetch("/api/" + name, {
      method: "POST", headers: { "Content-Type": "application/json", "X-Admin-Token": TOKEN },
      body: JSON.stringify(body || {}),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) { ElMessage.error(d.error || "操作失败（" + r.status + "）"); throw new Error(d.error); }
    if (okText) ElMessage.success(okText);
    return d;
  }
  function copy(text) {
    navigator.clipboard.writeText(text).then(() => ElMessage.success("已复制"), () => ElMessage.error("复制失败"));
  }
  const ticketJump = ref("");   // 命令面板选中一张工单：带着工单号去工单页搜索
  async function confirm(text) {
    try { await ElMessageBox.confirm(text, "确认", { confirmButtonText: "确定", cancelButtonText: "取消", type: "warning" }); return true; }
    catch (e) { return false; }
  }

  const STAGE_TYPE = { delivery: "danger", answer: "primary", review: "info", blocked: "warning", failed: "danger",
    queued: "info", idle: "info", working: "success", ended: "info" };
  const WORKER = { coding: "编码", qa: "问答", summary: "群总结" };
  const CLI_STATUS = { warn: "身份异常", broken: "跑不通", missing: "未安装", error: "出错", timeout: "超时" };
  const REPAIR_STATE = { fixed: ["已修复", "success"], failed: ["修复失败", "danger"], pending: ["等待确认", "warning"], manual: ["需人工处理", "warning"],
    approved: ["等待执行", "primary"], running: ["执行中", "primary"], rejected: ["已拒绝", "info"], resolved: ["已自行恢复", "info"] };
  const END = { completed: "已完成", merged: "PR 已合并", closed: "PR 已关闭", dropped: "无需处理", stopped: "已停止", failed: "失败" };

  // ---- 图标：内联 SVG，24 网格、1.5 描边、颜色跟随文字 ----
  const ICONS = {
    inbox: '<path d="M22 12h-6l-2 3h-4l-2-3H2"/><path d="M5.5 5.1 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.5-6.9A2 2 0 0 0 16.8 4H7.2a2 2 0 0 0-1.7 1.1z"/>',
    flask: '<path d="M9 3h6"/><path d="M10 3v6.5L4.6 18.4A1.7 1.7 0 0 0 6.1 21h11.8a1.7 1.7 0 0 0 1.5-2.6L14 9.5V3"/><path d="M7.6 15h8.8"/>',
    ticket: '<path d="M3 9V7a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2v2a3 3 0 0 0 0 6v2a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-2a3 3 0 0 0 0-6z"/><path d="M14 5v2M14 11v2M14 17v2"/>',
    chat: '<path d="M21 15a2 2 0 0 1-2 2H8l-5 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/><path d="M8 8h8M8 12h5"/>',
    chart: '<path d="M3 3v18h18"/><path d="M8 17v-5M13 17V8M18 17v-9"/>',
    sliders: '<path d="M4 6h8M16 6h4M4 12h2M10 12h10M4 18h10M18 18h2"/><circle cx="14" cy="6" r="2"/><circle cx="8" cy="12" r="2"/><circle cx="16" cy="18" r="2"/>',
    search: '<circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/>',
    refresh: '<path d="M20 11a8 8 0 0 0-14.3-4.3L4 8.5"/><path d="M4 4v4.5h4.5"/><path d="M4 13a8 8 0 0 0 14.3 4.3L20 15.5"/><path d="M20 20v-4.5h-4.5"/>',
    chevron: '<path d="m9 6 6 6-6 6"/>',
    external: '<path d="M7 17 17 7"/><path d="M8 7h9v9"/>',
    check: '<path d="m5 12.5 4.5 4.5L19 7.5"/>',
    x: '<path d="M6 6l12 12M18 6 6 18"/>',
    sun: '<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/>',
    moon: '<path d="M20 14.5A8 8 0 0 1 9.5 4a8 8 0 1 0 10.5 10.5z"/>',
    monitor: '<rect x="3" y="4" width="18" height="12" rx="2"/><path d="M8 20h8M12 16v4"/>',
    sidebar: '<rect x="3" y="4" width="18" height="16" rx="2.5"/><path d="M9 4v16"/>',
    panel: '<rect x="3" y="4" width="18" height="16" rx="2.5"/><path d="M15 4v16"/>',
    copy: '<rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V6a2 2 0 0 1 2-2h9"/>',
    info: '<circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 8h.01"/>',
    keyboard: '<rect x="2" y="6" width="20" height="12" rx="2"/><path d="M6 10h.01M10 10h.01M14 10h.01M18 10h.01M7 14h10"/>',
    plus: '<path d="M12 5v14M5 12h14"/>',
    pencil: '<path d="M4 20h4L19 9l-4-4L4 16z"/><path d="m13.5 6.5 4 4"/>',
    clip: '<path d="m21 11-8.6 8.6a5.5 5.5 0 0 1-7.8-7.8l8.6-8.6a3.7 3.7 0 0 1 5.2 5.2l-8.5 8.5a1.8 1.8 0 0 1-2.6-2.6l7.9-7.9"/>',
    download: '<path d="M12 4v11M7 11l5 5 5-5M5 20h14"/>',
    pulse: '<path d="M3 12h4l3-8 4 16 3-8h4"/>',
    cpu: '<rect x="6" y="6" width="12" height="12" rx="2"/><path d="M9 2v4M15 2v4M9 18v4M15 18v4M2 9h4M2 15h4M18 9h4M18 15h4"/>',
    history: '<path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5M12 7v5l3 2"/>',
    pause: '<path d="M9 5v14M15 5v14"/>',
    play: '<path d="M7 4.5v15l12-7.5z"/>',
    users: '<circle cx="9" cy="8" r="3.5"/><path d="M2.5 20a6.5 6.5 0 0 1 13 0M16 4.6a3.5 3.5 0 0 1 0 6.8M18 14.5a6.5 6.5 0 0 1 3.5 5.5"/>',
    folder: '<path d="M3 7a2 2 0 0 1 2-2h4l2 2.5h8a2 2 0 0 1 2 2V17a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>',
    server: '<rect x="3" y="4" width="18" height="7" rx="2"/><rect x="3" y="13" width="18" height="7" rx="2"/><path d="M7 7.5h.01M7 16.5h.01"/>',
    text: '<path d="M5 6h14M5 10h14M5 14h9M5 18h6"/>',
    done: '<circle cx="12" cy="12" r="9"/><path d="m8 12.5 3 3 5-6"/>',
  };
  const Icon = {
    props: { name: String, size: { type: Number, default: 16 } },
    setup: () => ({ ICONS }),
    template: `<svg class="ic" :width="size" :height="size" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" v-html="ICONS[name] || ''"></svg>`,
  };

  // 数字变化时滚动过去（首页计数）；减少动态效果时直接换数
  const Num = {
    props: { value: Number },
    setup(props) {
      const shown = ref(0);
      let raf = 0;
      function tween(to) {
        if (raf) cancelAnimationFrame(raf);
        const from = shown.value;
        if (to == null || isNaN(to) || from === to || typeof requestAnimationFrame === "undefined" || reduceMotion()) { shown.value = to || 0; return; }
        const start = performance.now();
        const step = (now) => {
          const p = Math.min(1, (now - start) / 480), ease = 1 - Math.pow(1 - p, 3);
          shown.value = Math.round(from + (to - from) * ease);
          raf = p < 1 ? requestAnimationFrame(step) : 0;
        };
        raf = requestAnimationFrame(step);
      }
      onMounted(() => tween(props.value));
      watch(() => props.value, tween);
      onUnmounted(() => { if (raf) cancelAnimationFrame(raf); });
      return { shown };
    },
    template: `<span class="num">{{ shown }}</span>`,
  };

  // 空状态：图标 + 一句话（表格的 #empty 插槽和各卡片共用）
  const Empty = {
    components: { Icon },
    props: ["text", "icon"],
    template: `<div class="empty"><span class="empty-ic"><Icon :name="icon || 'inbox'" :size="20"/></span><span>{{ text }}</span></div>`,
  };

  // 骨架屏：首屏数据没到时占位，替代「加载中…」
  const Skeleton = {
    props: ["kind"],
    template: `
<div class="sk" role="status" aria-label="加载中">
  <template v-if="kind === 'home'">
    <div class="sk-line w40"></div><div class="sk-block h132"></div>
    <div class="sk-cols"><div class="sk-block h220"></div><div class="sk-block h220"></div></div>
  </template>
  <template v-else-if="kind === 'form'">
    <div class="sk-line w30"></div><div class="sk-cols side"><div class="sk-block h220"></div><div class="sk-block h320"></div></div>
  </template>
  <template v-else>
    <div class="sk-block sk-table"><i v-for="n in 9" :key="n"></i></div>
  </template>
</div>`,
  };

  const Cmd = {
    components: { Icon },
    props: ["text"],
    methods: { copy },
    template: `<span class="cmd" v-if="text"><code :title="text">{{ text }}</code><button @click="copy(text)" title="复制" aria-label="复制命令"><Icon name="copy" :size="13"/></button></span>`,
  };

  // 「选仓库」卡片：候选、搜索 Gitee 仓库、允许目录、不涉及代码、放弃（与林晓的飞书私聊先到者生效）
  const ChooseRepo = {
    props: ["p"],
    emits: ["done"],
    setup(props, { emit }) {
      const q = ref(""), found = ref([]), dir = ref("");
      let t, seq = 0;  // seq：只认最后一次搜索的结果，先发后到的旧响应丢掉
      watch(q, (v) => {
        clearTimeout(t);
        const mine = ++seq;
        if (!v.trim()) { found.value = []; return; }
        t = setTimeout(async () => {
          const d = await api("repos", { q: v });
          if (mine === seq) found.value = d.repos;
        }, 300);
      });
      async function choose(body, text, ask) {
        if (ask && !(await confirm(ask))) { dir.value = ""; return; }
        try { await act("choose-repo", { ticket_id: props.p.ticket.id, ...body }, text); }
        catch (e) { dir.value = ""; /* act 已提示错误 */ }
        emit("done");
      }
      return { q, found, dir, choose };
    },
    template: `
<div><div class="row">
  <el-button v-for="c in p.candidates" :key="c" type="primary" size="small" @click="choose({repo: c}, '已选 ' + c)">{{ c }}</el-button>
  <el-input v-model="q" size="small" placeholder="搜索 Gitee 仓库" clearable class="w200"/>
  <el-select v-model="dir" size="small" placeholder="允许目录" clearable class="w200" @change="d => d && choose({directory: d}, '已选目录')">
    <el-option v-for="d in p.directories" :key="d.path" :label="d.path" :value="d.path"><span class="mono">{{ d.path }}</span> <span class="muted">{{ d.description }}</span></el-option></el-select>
  <el-button size="small" @click="choose({no_code: true}, '已改为问答')">不涉及代码</el-button>
  <el-button size="small" text @click="choose({give_up: true}, '已放弃', '放弃后工单结束，并告诉发起人「这件事先不处理」，确认？')">放弃</el-button>
</div>
<div v-if="found.length" class="row mt8">
  <el-button v-for="r in found" :key="r.path" size="small" :title="r.desc" @click="choose({repo: r.path}, '已选 ' + r.path)">{{ r.path }}<span v-if="r.local" class="muted">（本地有）</span></el-button>
</div></div>`,
  };

  // ---- 时长输入：数字 + 单位，存的仍是秒。回显挑能整除的最大单位；换单位时数字不变、按新单位解释 ----
  // 「等你回答」卡片：在后台直接回答，答案送给 worker；飞书话题里先有人回复时这张卡片会在下次刷新消失
  const AnswerBox = {
    props: ["p"],
    emits: ["done"],
    setup(props, { emit }) {
      const text = ref(""), sending = ref(false);
      async function send() {
        if (!text.value.trim() || sending.value) return;
        sending.value = true;
        try { await act("answer", { ticket_id: props.p.ticket.id, text: text.value }, "已把回答交给 worker"); text.value = ""; }
        catch (e) { /* act 已提示；409 表示别处已回答，刷新后卡片消失 */ }
        finally { sending.value = false; emit("done"); }
      }
      return { text, sending, send };
    },
    template: `
<div class="answer-box">
  <el-input v-model="text" type="textarea" :autosize="{minRows: 2, maxRows: 8}" maxlength="2000" show-word-limit :disabled="sending"
    placeholder="在这里回答，按 Ctrl / ⌘ + Enter 发送；在飞书话题里回复也可以" aria-label="回答这张工单的问题"
    @keydown.ctrl.enter.prevent="send" @keydown.meta.enter.prevent="send"/>
  <div class="row"><el-button type="primary" size="small" :loading="sending" :disabled="!text.trim()" @click="send">回答</el-button>
    <span class="muted fs12">答案直接交给 worker 继续处理<template v-if="p.where">；问题发在 {{ p.where }}</template></span></div>
</div>`,
  };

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
<el-select :model-value="unit" @update:model-value="u => set(num, u)" size="small" aria-label="单位"><el-option v-for="[label, u] in units" :key="u" :label="label" :value="u"/></el-select></span>`,
  };

  // 暂停 / 恢复处理：首页开关和命令面板共用，暂停前都要确认
  async function setPaused(on) {
    if (on && !(await confirm("暂停后不再派工、研判、投递和回话，消息照常接收。确认暂停？"))) return false;
    await act("pause", { on }, on ? "已暂停处理" : "已恢复处理");
    return true;
  }

  // ---- 首页运行队列：与待处理共用刷新周期，明细按阶段展开 ----
  const QueueStatus = {
    components: { Cmd, Icon, Num, Empty },
    props: ["data", "counts", "now"],
    emits: ["refresh", "go"],
    setup(props, { emit }) {
      const selected = ref(""), pausing = ref(false);
      // 执行槽位单独每 3 秒读 /healthz 的 running_turns 实时刷新，不必等整页 10 秒刷新
      const live = ref(null);
      async function pollSlots() {
        if (document.hidden) return;
        try {
          const r = await fetch("/healthz", { cache: "no-store" });
          live.value = (await r.json()).running_turns || null;
        } catch (e) { /* 读不到就沿用整页数据 */ }
      }
      let slotTimer;
      onMounted(() => { slotTimer = setInterval(pollSlots, 3000); });
      onUnmounted(() => clearInterval(slotTimer));
      const slots = computed(() => Object.entries(props.data.slots).map(([key, p]) => {
        const used = live.value && live.value[key] != null ? live.value[key] : p.used;
        return { key, label: key === "auto" ? "自动化" : "人工", used, limit: p.limit, cells: Math.max(used, p.limit) };
      }));
      const stages = computed(() => {
        const q = props.data;
        return [
          { key: "waiting", label: "待研判", count: q.waiting.length, unit: "话题", hint: q.waiting.reduce((n, w) => n + w.count, 0) + " 条消息等待研判" },
          { key: "evaluating", label: "研判中", count: q.evaluating.length, unit: "批", hint: q.evaluating.reduce((n, e) => n + e.count, 0) + " 条消息正在研判" },
          { key: "deliveries", label: "待送入工单", count: q.deliveries.length, unit: "项", hint: "启动或投递等待执行", warning: q.deliveries.some(d => d.error) },
          { key: "working", label: "执行中", count: slots.value.reduce((n, p) => n + p.used, 0), unit: "槽位", hint: (props.counts.queued || 0) + " 张工单排队中" },
          { key: "outbox", label: "待发回复", count: q.outbox.length, unit: "条", hint: "等待发送到对应会话", warning: q.outbox.some(o => o.failures) },
        ];
      });
      async function pause(on) {
        if (pausing.value) return;
        pausing.value = true;
        try { if (await setPaused(on)) emit("refresh"); }
        catch (e) { ElMessage.error("更新暂停状态失败，请刷新后重试"); }
        finally { pausing.value = false; }
      }
      // 明细放右侧抽屉：原地展开会把下面的待处理整块往下推
      const drawerOpen = computed({ get: () => !!selected.value, set: (v) => { if (!v) selected.value = ""; } });
      const vw = ref(typeof window !== "undefined" ? window.innerWidth : 1440);
      const onResize = () => { vw.value = window.innerWidth; };
      onMounted(() => window.addEventListener("resize", onResize));
      onUnmounted(() => window.removeEventListener("resize", onResize));
      const drawerSize = computed(() => (vw.value < 640 ? "100%" : "540px"));
      const tabs = computed(() => [...stages.value.map((s) => ({ key: s.key, label: s.label, count: s.count, warning: s.warning })),
        { key: "router", label: "研判服务", count: props.data.router.problems.length, warning: props.data.router.problems.length > 0 }]);
      const current = computed(() => tabs.value.find((t) => t.key === selected.value) || {});
      return { slots, selected, pausing, stages, pause, fmtDur, fmtTime, drawerOpen, drawerSize, tabs, current };
    },
    template: `
<section class="card flow" aria-label="消息队列运行情况">
  <div class="flow-head">
    <h2>运行队列</h2>
    <span class="pill" :class="data.router.alive === true ? 'ok' : data.router.alive === false ? 'bad' : 'mute'"><i></i>研判服务{{ data.router.alive === true ? '在线' : data.router.alive === false ? '离线' : '状态未知' }}</span>
    <span v-if="data.router.relay_pending" class="queue-warning">{{ data.router.relay_pending }} 条消息待送达研判服务</span>
    <div class="queue-control"><span>{{ data.paused ? '已暂停处理' : '暂停处理' }}</span><el-switch :model-value="data.paused" :loading="pausing" :disabled="pausing" @change="pause" aria-label="暂停处理" class="warn-switch"/></div>
  </div>
  <p v-if="data.paused" class="queue-notice">已暂停派工、研判、投递和回话，消息仍会接收。关闭暂停后恢复处理。</p>
  <div class="flow-track">
    <template v-for="(s, i) in stages" :key="s.key">
      <span v-if="i" class="flow-link" :class="{live: stages[i - 1].count > 0}" aria-hidden="true"></span>
      <button class="flow-stage" :class="{selected: selected === s.key, active: s.count > 0, warning: s.warning}" aria-haspopup="dialog" @click="selected = s.key">
        <span class="stage-label"><span class="stage-order">{{ i + 1 }}</span>{{ s.label }}</span>
        <span class="stage-value"><Num :value="s.count"/><small>{{ s.unit }}</small></span>
        <span class="stage-hint">{{ s.warning ? '存在失败重试 · 点击查看' : s.hint }}</span>
      </button>
    </template>
  </div>
  <el-drawer v-model="drawerOpen" direction="rtl" :size="drawerSize" append-to-body class="queue-drawer" :title="(current.label || '') + '明细'">
    <el-radio-group v-model="selected" size="small" class="drawer-tabs" aria-label="切换阶段">
      <el-radio-button v-for="t in tabs" :key="t.key" :value="t.key">{{ t.label }} <span :class="{'queue-warning': t.warning}">{{ t.count }}</span></el-radio-button>
    </el-radio-group>
    <template v-if="selected === 'router'">
      <div class="router-info"><span class="muted">启动于 {{ fmtTime(data.router.started_at) }} · 重启 {{ data.router.restarts }} 次</span><Cmd :text="data.router.attach"/>
        <Empty v-if="!data.router.problems.length" text="没有异常记录" icon="done"/>
        <div v-for="(p, i) in data.router.problems" :key="i" class="note">{{ fmtTime(p.at) }} {{ p.reason }}</div></div>
    </template>
    <template v-else-if="selected === 'working'">
      <div class="row"><span>当前 {{ counts.working || 0 }} 张工单执行中，{{ counts.queued || 0 }} 张排队，{{ counts.idle || 0 }} 张等待后续消息。</span><el-button size="small" @click="$emit('go', 'tickets')">查看工单</el-button></div>
    </template>
    <template v-else-if="data[selected]">
      <Empty v-if="!data[selected].length" :text="'当前没有' + current.label + '的消息'" icon="inbox"/>
      <div class="queue-items" v-else>
        <template v-if="selected === 'waiting'"><div class="queue-item" v-for="w in data.waiting" :key="w.thread"><b>{{ w.where }}</b><span>{{ w.count }} 条 · 等了 {{ fmtDur(now - w.since) }}{{ w.blocked_by_eval ? ' · 等上一批研判结束' : '' }}</span></div></template>
        <template v-else-if="selected === 'evaluating'"><div class="queue-item" v-for="e in data.evaluating" :key="e.eval_id"><b>{{ e.where }}</b><span>{{ e.count }} 条 · 已 {{ fmtDur(now - e.started_at) }}{{ e.delivered_at ? '' : ' · 未送达研判服务' }}</span></div></template>
        <template v-else-if="selected === 'deliveries'"><div class="queue-item" v-for="d in data.deliveries" :key="d.key"><b>{{ d.ticket }}</b><span :class="{'queue-warning': d.error}">重试 {{ d.attempts }} 次{{ d.error ? ' · ' + d.error : '' }}</span></div></template>
        <template v-else-if="selected === 'outbox'"><div class="queue-item" v-for="o in data.outbox" :key="o.key"><b>{{ o.purpose }} → {{ o.channel }}</b><span :class="{'queue-warning': o.failures}">{{ o.failures ? '失败 ' + o.failures + ' 次 · ' + o.error : '等待发送' }}</span></div></template>
      </div>
    </template>
  </el-drawer>
  <div class="flow-foot">
    <div class="queue-capacity"><span class="muted">执行槽位</span><span v-for="s in slots" :key="s.key" class="slot-pool" :title="s.label + '：' + s.used + ' 个回合在跑，上限 ' + s.limit + (s.used > s.limit ? '（借用了空闲的自动化槽位）' : '')">{{ s.label }}
      <span class="slot-cells" role="img" :aria-label="s.label + ' ' + s.used + ' / ' + s.limit"><i v-for="n in s.cells" :key="n" class="slot" :class="{on: n <= s.used, over: n > s.limit}"></i></span>
      <b>{{ s.used }} / {{ s.limit }}</b></span><el-button size="small" text @click="$emit('go', 'config/runtime')">调整</el-button></div>
    <button class="router-link" aria-haspopup="dialog" @click="selected = 'router'">研判服务详情<span v-if="data.router.problems.length" class="queue-warning"> · {{ data.router.problems.length }} 条异常记录</span><Icon name="chevron" :size="13"/></button>
  </div>
</section>`,
  };

  // ---- 待处理（首页） ----
  const Home = {
    components: { Cmd, ChooseRepo, AnswerBox, QueueStatus, Icon, Num, Empty, Skeleton },
    props: ["data", "loading", "updatedAt"],
    emits: ["refresh", "go"],
    setup(props, { emit }) {
      const pendingTitle = (p) => ({ answer: "等你回答", review: "等你审阅", blocked: "受阻", failed: "失败",
        delivery: "投递失败", unavailable: "研判失败", outbox: "回复发送失败", choose_repo: "选仓库", relay: "router 漏收", stalled: "疑似卡住", owner_todo: "等你处理" })[p.kind];
      const cls = (p) => ({ review: "info", outbox: "bad", delivery: "bad", failed: "bad", unavailable: "warn", blocked: "warn", relay: "bad", stalled: "warn" })[p.kind] || "";
      const unavailableReason = (r) => ({ timeout: "router 多次超时没有决定", policyChanged: "规则已变更",
        relayDropped: "消息多次送进 router 都没被确认，已移出研判" })[r] || r;
      async function run(name, body, text, ask) {
        if (ask && !(await confirm(ask))) return;
        await act(name, body, text); emit("refresh");
      }
      async function probe() { await act("probe", {}, "已重新探测"); emit("refresh"); }
      const candidatesText = computed(() => {
        const c = props.data && props.data.today_candidates;
        const n = c ? c.accepted + c.ignored : 0;
        return n ? `今天收到 ${n} 条候选：接 ${c.accepted} 条，忽略 ${c.ignored} 条` : "今天还没有收到候选";
      });
      // 成功率圆环：周长 2π·15；最近事件按结果上色
      const ring = computed(() => { const r = props.data && props.data.week.success_rate; return ((r || 0) * 94.25).toFixed(1) + " 94.25"; });
      const evCls = (r) => ({ "接单": "ok", "送入工单": "ok", "已拦下": "bad", "研判失败": "warn" })[r] || "";
      return { pendingTitle, cls, unavailableReason, run, probe, fmtDur, fmtPct, fmtTime, ago, WORKER, CLI_STATUS, candidatesText, emit, ring, evCls };
    },
    template: `
<div v-if="data" class="page home-page">
  <div class="hero">
    <span class="hero-mark" :class="{busy: data.pending.length}"><Icon :name="data.pending.length ? 'inbox' : 'done'" :size="22"/></span>
    <div class="hero-text">
      <h2 class="hero-title"><template v-if="data.pending.length"><Num :value="data.pending.length"/> 件事等你决定</template><template v-else>没有等你处理的事</template></h2>
      <p class="sub">{{ candidatesText }} · 规则版本 v{{ data.policy_version }}</p>
    </div>
    <div class="page-actions inline-actions" role="toolbar" aria-label="首页操作"><el-button size="small" :loading="loading" @click="$emit('refresh')"><Icon name="refresh" :size="14"/>刷新</el-button></div>
  </div>
  <QueueStatus :data="data.queue" :counts="data.counts" :now="data.now" @refresh="$emit('refresh')" @go="(r) => $emit('go', r)"/>
  <div class="bento">
    <section class="b-work" :class="{'has-pending': data.pending.length}">
      <h2 v-if="data.pending.length" class="section-title">需要你处理 <span class="count">{{ data.pending.length }}</span></h2>
      <div v-if="!data.pending.length" class="card pad done">
        <h3>最近 48 小时完成 <a @click="emit('go', 'tickets')">全部工单<Icon name="chevron" :size="12"/></a></h3>
        <Empty v-if="!data.recent_done.length" text="最近 48 小时没有完成的工单" icon="ticket"/>
        <div v-for="r in data.recent_done" :key="r.id" class="drow">
          <span class="wtag" :class="'w-' + r.worker">{{ WORKER[r.worker] }}</span>
          <div class="r1"><div class="ell">{{ r.title }}<template v-if="r.result"> · {{ r.result }}</template></div>
            <div class="m ell">{{ r.who }} · {{ r.where }} · 耗时 {{ fmtDur(r.worker_s) }}</div></div>
          <span class="time">{{ r.when }}</span></div>
      </div>
      <div v-for="p in data.pending" :key="p.todo_id || p.msg_id || (p.ticket && p.ticket.id) || p.decision_id || p.key" class="todo" :class="cls(p)">
        <div class="top">
          <el-tag disable-transitions size="small" class="st" :type="cls(p) === 'bad' ? 'danger' : cls(p) === 'warn' ? 'warning' : cls(p) === 'info' ? 'info' : 'primary'">{{ pendingTitle(p) }}</el-tag>
          <b v-if="p.ticket && p.ticket.short">#{{ p.ticket.short }} {{ p.ticket.title }}</b>
          <b v-else-if="p.kind === 'unavailable'">{{ p.where }} · {{ p.trigger_ids.length }} 条消息</b>
          <b v-else-if="p.kind === 'outbox'">{{ p.purpose }} 回复</b>
          <b v-else-if="p.kind === 'relay'">工单报告</b>
          <b v-else-if="p.kind === 'owner_todo'">#{{ p.short }} {{ p.title }}</b>
          <span class="who"><template v-if="p.ticket && p.ticket.who">{{ p.ticket.who }} · {{ WORKER[p.ticket.worker] }} · </template>{{ ago(p.since, data.now) }}</span>
        </div>
        <div class="q" v-if="p.kind === 'relay'">router 没收到这张工单的报告，结果还没告诉对方。</div>
        <div class="q" v-else-if="p.kind === 'owner_todo'">{{ p.text }}<div class="muted" v-if="p.where">来自：{{ p.where }}</div></div>
        <div class="q" v-else-if="p.kind === 'stalled'">已经 {{ fmtDur(data.now - p.since) }} 没有任何活动（工具调用、步骤汇报），可能卡住，也可能在跑长命令。attach 进去看一眼。
          <div class="mono muted" v-if="p.error">画面报错：{{ p.error }}</div></div>
        <div class="q" v-else-if="p.kind === 'answer' || p.kind === 'choose_repo'">{{ p.ticket.question }}
          <div class="muted" v-if="p.kind === 'answer' && p.ticket.recommend">推荐：{{ p.ticket.recommend }}</div></div>
        <div class="q" v-else-if="p.kind === 'review'">PR：<span class="mono">{{ p.ticket.prs.join('、') }}</span>
          <div class="muted" v-if="p.ticket.summary">{{ p.ticket.summary }}</div></div>
        <div class="q" v-else-if="p.ticket && p.ticket.summary">{{ p.ticket.summary }}
          <div class="muted" v-if="p.kind === 'blocked' && p.ticket.recommend">推荐：{{ p.ticket.recommend }}</div></div>
        <div class="q mono" v-else-if="p.kind === 'outbox'">{{ p.error }}</div>
        <div class="q" v-else-if="p.kind === 'unavailable'">原因：{{ unavailableReason(p.reason) }}</div>
        <ChooseRepo v-if="p.kind === 'choose_repo'" :p="p" @done="$emit('refresh')" class="stack"/>
        <AnswerBox v-if="p.kind === 'answer'" :p="p" @done="$emit('refresh')" class="stack"/>
        <div class="row">
          <template v-if="p.kind === 'review'">
            <el-button type="primary" size="small" tag="a" :href="p.ticket.prs[0]" target="_blank"><Icon name="external" :size="14"/>打开 PR</el-button>
            <el-button size="small" @click="run('end', {ticket_id: p.ticket.id}, '已结束', '确认结束这张工单？')"><Icon name="check" :size="14"/>结束工单</el-button>
          </template>
          <template v-if="p.kind === 'blocked' || p.kind === 'failed' || p.kind === 'delivery' || p.kind === 'stalled'">
            <el-button type="primary" size="small" @click="run('retry', {ticket_id: p.ticket.id}, '已安排重试')"><Icon name="refresh" :size="14"/>重试</el-button>
          </template>
          <Cmd v-if="p.ticket && p.ticket.attach" :text="p.ticket.attach" />
          <el-button v-if="p.ticket && p.ticket.id" size="small" text @click="run('stop', {ticket_id: p.ticket.id}, '已停止', '停止后这张工单不再接收消息，确认？')">停止</el-button>
          <template v-if="p.kind === 'unavailable'">
            <el-button type="primary" size="small" @click="run('requeue', {trigger_ids: p.trigger_ids, decision_id: p.decision_id}, '已重新排队研判')"><Icon name="refresh" :size="14"/>重新研判</el-button>
            <el-button size="small" text @click="run('dismiss', {decision_id: p.decision_id}, '已忽略')">忽略</el-button>
          </template>
          <template v-if="p.kind === 'owner_todo'">
            <el-button type="primary" size="small" @click="run('owner-todo-done', {todo_id: p.todo_id, choice: 0}, '已按「' + p.options[0] + '」处理')">{{ p.options[0] }}</el-button>
            <el-button size="small" @click="run('owner-todo-done', {todo_id: p.todo_id, choice: 1}, '已按「' + p.options[1] + '」处理')">{{ p.options[1] }}</el-button>
          </template>
          <template v-if="p.kind === 'relay'">
            <el-button type="primary" size="small" @click="run('relay-retry', {msg_id: p.msg_id}, '已重新送给 router')"><Icon name="refresh" :size="14"/>重新送给 router</el-button>
            <el-button size="small" text @click="run('relay-dismiss', {msg_id: p.msg_id}, '已忽略')">忽略</el-button>
          </template>
          <template v-if="p.kind === 'outbox'">
            <el-button type="primary" size="small" @click="run('outbox-retry', {key: p.key}, '已安排重发')"><Icon name="refresh" :size="14"/>重试</el-button>
            <el-button size="small" text @click="run('outbox-drop', {key: p.key}, '已丢弃', '丢弃后这条回复不再发送，确认？')">丢弃</el-button>
          </template>
        </div>
      </div>
    </section>
    <section class="card pad b-stats"><h3>今日概览 <a @click="$emit('go','stats')">统计<Icon name="chevron" :size="12"/></a></h3>
      <div class="kpis">
        <div class="kpi"><div class="n"><Num :value="data.today.tickets"/></div><div class="l">今日工单</div></div>
        <div class="kpi with-ring"><svg class="ring" viewBox="0 0 36 36" width="40" height="40" aria-hidden="true"><circle class="ring-bg" cx="18" cy="18" r="15"/><circle class="ring-fg" cx="18" cy="18" r="15" :stroke-dasharray="ring"/></svg>
          <div><div class="n">{{ fmtPct(data.week.success_rate) }}</div><div class="l">7 天成功率</div></div></div>
      </div>
      <table class="dur"><tr><th>近 7 天耗时</th><th>平均</th><th>P95</th></tr>
        <tr><td>router</td><td><b>{{ fmtDur(data.week.router_avg) }}</b></td><td><b>{{ fmtDur(data.week.router_p95) }}</b></td></tr>
        <tr><td>worker</td><td><b>{{ fmtDur(data.week.worker_avg) }}</b></td><td><b>{{ fmtDur(data.week.worker_p95) }}</b></td></tr></table>
    </section>
    <section class="card pad b-cli"><h3>本机 CLI <span class="h3-tools"><span v-if="data.clis.length" class="muted fs12" title="每小时自动探测，worker 用的 CLI 会真跑一个回合">{{ ago(Math.max(...data.clis.map(c => c.at || 0))) }}</span><el-button size="small" text @click="probe"><Icon name="refresh" :size="13"/>探测</el-button><a @click="$emit('go','config/agents')">详情<Icon name="chevron" :size="12"/></a></span></h3>
      <div class="clis"><div v-for="c in data.clis" :key="c.name" :class="'s-' + c.status" :title="[c.identity, c.work, c.detail].filter(Boolean).join(' · ')"><i></i><b>{{ c.name }}</b><span class="v">{{ c.status === 'ok' ? (c.version || '').replace(/^[^0-9]*/, '').split(/[ ,]/)[0] : CLI_STATUS[c.status] }}</span></div></div>
    </section>
    <section class="card b-events"><h3>最近事件 <span class="muted fs12">最近 {{ data.queue.events.length }} 条</span></h3>
      <div class="events home-events"><div v-for="(e, i) in data.queue.events" :key="i" class="ev" :class="evCls(e.result)"><time class="mono">{{ fmtTime(e.at) }}</time><span><b>{{ e.result }}</b><span v-if="e.reason" class="muted"> · {{ e.reason }}</span></span></div>
        <Empty v-if="!data.queue.events.length" text="还没有事件" icon="pulse"/></div>
      <div class="event-note">已忽略 {{ data.queue.duplicates }} 次重复推送</div>
    </section>
  </div>
</div>
<Skeleton v-else-if="loading" kind="home"/>`,
  };

  // ---- 翻页列表首屏可见：表格最大高度 = 视口剩下的高度（留出翻页条和底部留白）；行多了在表格内滚动、表头不动。
  // 重算时机：表格出现、每次读完数据、窗口变化、表格上方的筛选行高度变化（ResizeObserver） ----
  const LIST_RESERVE = 66;  // 翻页条 12 + 32，.main 底部留白 20，再留 2 给边线
  function useFillHeight(data) {
    const box = ref(null), head = ref(null), height = ref(480);
    // 内容区（.main）自己滚动：底边取它的下沿；窄屏底部有标签栏时也就不会被挡住
    const fit = () => {
      if (!box.value) return;
      const host = box.value.closest(".main");
      const bottom = host ? host.getBoundingClientRect().bottom : window.innerHeight;
      height.value = Math.max(240, Math.floor(bottom - box.value.getBoundingClientRect().top - LIST_RESERVE));
    };
    const ro = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(() => fit());
    watch(box, fit);
    watch(data, () => nextTick(fit));
    watch(head, (el, old) => { if (!ro) return; if (old) ro.unobserve(old); if (el) ro.observe(el); });
    onMounted(() => window.addEventListener("resize", fit));
    onUnmounted(() => { window.removeEventListener("resize", fit); if (ro) ro.disconnect(); });
    return { box, head, height };
  }

  // ---- 前端翻页：数据已全量在手的列表（统计分组、白名单、工作目录、版本历史）。rows 是原数组元素的引用，可直接 v-model 编辑 ----
  function useLocalPage(src) {
    const pg = reactive({ page: 1, size: 10 });
    const total = computed(() => (src() || []).length);
    const lastPage = () => Math.max(1, Math.ceil(total.value / pg.size));
    watch(total, () => { if (pg.page > lastPage()) pg.page = lastPage(); });
    return reactive({
      pg, total,
      rows: computed(() => (src() || []).slice((pg.page - 1) * pg.size, pg.page * pg.size)),
      offset: computed(() => (pg.page - 1) * pg.size),
      turn: (p, s) => { pg.page = p; pg.size = s; },
      last: () => { pg.page = lastPage(); },
    });
  }

  // ---- 翻页（所有列表共用，放在每页底栏的右侧）----
  const Pager = {
    props: ["total", "page", "size"],
    emits: ["change"],
    template: `
<div class="pager"><el-pagination small background layout="total, sizes, prev, pager, next" :total="total" :current-page="page"
  :page-size="size" :page-sizes="[10, 20, 50, 100]"
  @current-change="(p) => $emit('change', p, size)" @size-change="(s) => $emit('change', 1, s)"/></div>`,
  };

  // ---- 工单 ----
  const Tickets = {
    components: { Pager, Icon, Empty, Skeleton },
    setup() {
      const q = reactive({ state: "", worker: "", directory: "", search: ticketJump.value });
      ticketJump.value = "";
      const pg = reactive({ page: 1, size: 10 });
      const data = ref(null), loading = ref(false), loadError = ref("");
      let timer, debounce = null, request = 0, active = true;
      const load = async () => {
        if (!active) return;
        clearTimeout(debounce); debounce = null;
        const mine = ++request;
        loading.value = true;
        try {
          const result = await api("tickets", { ...q, ...pg });
          if (mine !== request) return;
          data.value = result; loadError.value = "";
        } catch (e) {
          if (mine === request) loadError.value = "刷新失败：" + e.message + (data.value ? "。当前保留上次结果。" : "");
        } finally {
          if (mine === request) loading.value = false;
        }
      };
      watch(q, () => {
        pg.page = 1; ++request; loading.value = false;
        clearTimeout(debounce); debounce = setTimeout(load, 300);
      });
      watch(ticketJump, (v) => { if (v) { q.search = v; ticketJump.value = ""; } });   // 已在工单页时从命令面板跳过来
      onMounted(() => {
        load();
        timer = setInterval(() => { if (!loading.value && debounce === null) load(); }, 5000);
      });
      onUnmounted(() => { active = false; ++request; clearInterval(timer); clearTimeout(debounce); });
      const turn = (p, s) => { pg.page = p; pg.size = s; load(); };
      async function run(name, id, text, ask) { if (ask && !(await confirm(ask))) return; await act(name, { ticket_id: id }, text); load(); }
      const { box, head, height } = useFillHeight(data);
      return { q, pg, data, loading, loadError, load, turn, run, copy, box, head, height, fmtDur, fmtTime, WORKER, END, STAGE_TYPE };
    },
    template: `
<div class="page listpage"><p class="sub">每个工单 = 一个 tmux 会话 + 一个工作目录 · 每 5 秒自动刷新</p>
  <div v-if="loadError" class="refresh-error" role="alert"><span>{{ loadError }}</span><el-button size="small" :loading="loading" @click="load">重试</el-button></div>
  <div class="row filters" ref="head">
    <el-select v-model="q.state" placeholder="全部状态" clearable class="w140">
      <el-option label="进行中" value="open"/><el-option label="执行中" value="working"/><el-option label="排队" value="queued"/>
      <el-option label="等你回答" value="answer"/><el-option label="等你审阅" value="review"/><el-option label="受阻" value="blocked"/>
      <el-option label="失败" value="failed"/><el-option label="等待后续" value="idle"/><el-option label="已结束" value="ended"/></el-select>
    <el-select v-model="q.worker" placeholder="全部 worker" clearable class="w130">
      <el-option v-for="(l, k) in WORKER" :key="k" :label="l" :value="k"/></el-select>
    <el-select v-model="q.directory" placeholder="全部目录" clearable class="w220">
      <el-option v-for="d in (data ? data.directories : [])" :key="d" :label="d" :value="d"/></el-select>
    <el-input v-model="q.search" placeholder="搜索标题 / 工单号" clearable class="grow" data-filter><template #prefix><Icon name="search" :size="14"/></template></el-input>
  </div>
  <div v-if="data" class="tbl" ref="box"><el-table :data="data.rows" :max-height="height"><template #empty><Empty text="没有符合条件的工单" icon="ticket"/></template>
    <el-table-column label="工单" min-width="150"><template #default="{row}"><div class="ell2" :title="'#' + row.short + ' ' + row.title"><b>#{{ row.short }}</b> {{ row.title }}</div><div class="muted fs12 ell">{{ fmtTime(row.created_at) }} · {{ row.category }}</div></template></el-table-column>
    <el-table-column label="发起" prop="who" width="120" show-overflow-tooltip/>
    <el-table-column label="worker · CLI" width="110"><template #default="{row}"><el-tooltip placement="top"><template #content>接单时的启动设置<br>模型：{{ row.model || '跟随 CLI 默认' }}<br>思考强度：{{ row.effort || '跟随 CLI 默认' }}<br>实际值尚未由 CLI 回报</template><span>{{ WORKER[row.worker] }} · {{ row.cli }}</span></el-tooltip></template></el-table-column>
    <el-table-column label="目录" min-width="130"><template #default="{row}"><div class="mono ell lead" :title="row.directory"><bdi>{{ row.directory || '—' }}</bdi></div><div v-if="row.from_gitee" class="note">来自 Gitee 自动拉取</div></template></el-table-column>
    <el-table-column label="状态" width="96"><template #default="{row}"><el-tag disable-transitions size="small" class="st" :type="STAGE_TYPE[row.stage]">{{ row.stage === 'ended' ? (END[row.end_reason] || '已结束') : row.stage_label }}</el-tag></template></el-table-column>
    <el-table-column label="研判 / worker" width="110" class-name="nw"><template #default="{row}"><span class="muted">{{ fmtDur(row.router_s) }}</span> / {{ fmtDur(row.worker_s) }}</template></el-table-column>
    <el-table-column label="产出" width="80"><template #default="{row}"><a v-for="p in row.prs" :key="p" :href="p" target="_blank" :title="p" class="mono pr-link ell">{{ p.split('/').slice(-1)[0] ? 'PR !' + p.split('/').slice(-1)[0] : p }}</a><span v-if="!row.prs.length" class="muted">—</span></template></el-table-column>
    <el-table-column label="" width="180" fixed="right"><template #default="{row}"><div class="acts">
      <el-tooltip v-if="row.attach && row.session_alive" :content="'复制 ' + row.attach" placement="top"><el-button size="small" text @click="copy(row.attach)"><Icon name="copy" :size="13"/>attach</el-button></el-tooltip>
      <template v-if="row.stage !== 'ended'">
        <el-button size="small" text type="primary" @click="run('retry', row.id, '已安排重试')">重试</el-button>
        <el-button size="small" text @click="run('stop', row.id, '已停止', '停止后这张工单不再接收消息，确认？')">停止</el-button></template>
      <el-button v-else-if="row.session_alive" size="small" text @click="run('close-session', row.id, '已关闭会话', '关闭这张工单的 tmux 会话？里面的终端内容会丢掉，工单记录和代码改动不受影响。')">关闭会话</el-button>
    </div></template></el-table-column>
  </el-table></div>
  <Skeleton v-else/>
  <div v-if="data" class="footbar"><Pager :total="data.total" :page="pg.page" :size="pg.size" @change="turn"/></div>
</div>`,
  };

  // ---- 对话摘要 ----
  const Conversations = {
    components: { Pager, Empty, Skeleton },
    setup() {
      const data = ref(null);
      const pg = reactive({ page: 1, size: 10 });
      const load = async () => { data.value = await api("conversations", pg); };
      const turn = (p, s) => { pg.page = p; pg.size = s; load(); };
      onMounted(load);
      const type = (r) => ({ "接单": "success", "送入工单": "primary", "已拦下": "danger", "研判失败": "warning", "忽略": "info" })[r] || "info";
      const { box, height } = useFillHeight(data);
      return { data, pg, turn, box, height, fmtTime, type };
    },
    template: `
<div class="page listpage"><p class="sub">只存摘要：谁、何时、哪类问题、结果。不显示消息原文。</p>
  <div v-if="data" class="tbl" ref="box"><el-table :data="data.rows" :max-height="height"><template #empty><Empty text="还没有消息" icon="chat"/></template>
    <el-table-column label="时间" width="110"><template #default="{row}">{{ fmtTime(row.at) }}</template></el-table-column>
    <el-table-column label="谁" prop="who" width="130"/>
    <el-table-column label="在哪" min-width="160"><template #default="{row}"><a v-if="row.chat" class="group-link" :href="'#config/groups/' + row.chat" title="打开这个群的设置">{{ row.where }}</a><template v-else>{{ row.where }}</template> <span class="muted">· {{ row.how }}</span></template></el-table-column>
    <el-table-column label="问题类型" prop="category" width="120"/>
    <el-table-column label="研判结果" width="120"><template #default="{row}"><el-tag disable-transitions size="small" class="st" :type="type(row.result)">{{ row.result }}</el-tag></template></el-table-column>
    <el-table-column label="说明" prop="reason" min-width="140"/>
    <el-table-column label="工单" width="90"><template #default="{row}">{{ row.ticket ? '#' + row.ticket : '—' }}</template></el-table-column>
  </el-table></div>
  <Skeleton v-else/>
  <div v-if="data" class="footbar"><Pager :total="data.total" :page="pg.page" :size="pg.size" @change="turn"/></div>
</div>`,
  };

  // ---- 统计 ----
  const STAT_GROUPS = [["by_worker", "按 worker 类型", "worker 类型"], ["by_cli", "按 CLI", "CLI"], ["by_person", "按人", "发起人"], ["by_directory", "按目录", "目录"]];
  // 复盘：统计页的第二个视图。数字每次从事件日志重算，记下来的只有本人对每条建议的结论
  const Reviews = {
    components: { Icon, Empty, Skeleton },
    emits: ["go"],
    setup() {
      const data = ref(null), period = ref(""), saving = ref("");
      const load = async () => { data.value = await api("reviews", { period: period.value }); period.value = data.value.period; };
      onMounted(load);
      async function decide(item) {
        saving.value = item.key;
        try { await act("review-item", { key: item.key, state: item.state, note: item.note }, "已记下"); await load(); }
        finally { saving.value = ""; }
      }
      const day = (t) => new Date(t * 1000).toLocaleDateString("zh-CN", { timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit" });
      return { data, period, saving, load, decide, day, fmtDur, fmtPct };
    },
    template: `
<template v-if="data">
  <div class="review-bar"><el-select v-model="period" size="small" class="review-period" aria-label="复盘周期" @change="load">
    <el-option v-for="p in data.periods" :key="p.id" :value="p.id" :label="p.label"/></el-select>
    <span class="muted">每周一 9 点（北京时间）切一期，周报私聊发给你的就是上一期</span></div>
  <div class="grid4">
    <div class="card pad kpi-card"><div class="l">工单 完成 / 总数</div><div class="n">{{ data.summary.completed }} <span class="n-sep">/</span> {{ data.summary.tickets }}</div></div>
    <div class="card pad kpi-card"><div class="l">开单到结束 / worker 干活</div><div class="n">{{ fmtDur(data.summary.avg_duration_s) }} <span class="n-sep">/</span> {{ fmtDur(data.summary.work_avg_s) }}</div></div>
    <div class="card pad kpi-card"><div class="l">本人主动下场 / 结果后被追问</div><div class="n">{{ fmtPct(data.summary.step_in_rate) }} <span class="n-sep">/</span> {{ fmtPct(data.summary.followup_rate) }}</div></div>
    <div class="card pad kpi-card"><div class="l">点赞 / 点踩（{{ data.summary.feedback_tickets }} 张工单有反馈）</div><div class="n">{{ data.summary.votes_up }} <span class="n-sep">/</span> {{ data.summary.votes_down }}</div></div>
  </div>
  <section class="card pad review-card"><h3>建议与处理结论</h3>
    <p class="desc">标了「已修」的，以后只看标记之后有没有再出现；标了「不做」的不再提。</p>
    <div v-for="x in data.summary.items" :key="x.key" class="review-item" :class="{off: !x.raised}">
      <div class="t">{{ x.text }}<span v-if="x.decided_at" class="muted">　{{ day(x.decided_at) }} 记</span></div>
      <el-select v-model="x.state" size="small" :aria-label="x.text + ' 的处理结论'"><el-option v-for="(label, k) in data.states" :key="k" :value="k" :label="label"/></el-select>
      <el-input v-model="x.note" size="small" maxlength="200" placeholder="备注：怎么修的，或为什么不做" @keyup.enter="decide(x)"/>
      <el-button size="small" :loading="saving === x.key" @click="decide(x)">记下</el-button>
    </div>
    <Empty v-if="!data.summary.items.length" text="这一期没有达到阈值的项" icon="chart"/>
  </section>
  <section v-if="data.summary.todo_open.length" class="card pad review-card"><h3>本人待办还没处理 <a @click="$emit('go','home')">待处理<Icon name="chevron" :size="12"/></a></h3>
    <div v-for="([ticket, chat, age], i) in data.summary.todo_open" :key="i" class="review-todo">{{ ticket }}（{{ chat }}），已等 {{ fmtDur(age) }}</div>
  </section>
  <section class="card pad review-card"><h3>周报全文</h3><pre class="review-text">{{ data.text }}</pre></section>
</template>
<Skeleton v-else/>`,
  };

  const Stats = {
    components: { Pager, Icon, Empty, Skeleton, Reviews },
    emits: ["go"],
    setup() {
      const days = ref(7), data = ref(null), group = ref("by_worker"), view = ref("stats");
      const load = async () => { data.value = await api("stats", { days: days.value }); };
      watch(days, load); onMounted(load);
      const max = computed(() => Math.max(1, ...(data.value ? data.value.daily.map((d) => d.tickets) : [1])));
      const list = useLocalPage(() => (data.value ? data.value[group.value] : []));
      watch(group, () => list.turn(1, list.pg.size));
      const { box, height } = useFillHeight(computed(() => [data.value, group.value]));
      return { days, data, group, view, max, list, box, height, STAT_GROUPS, fmtDur, fmtPct, WORKER };
    },
    template: `
<div class="page stats-page"><div class="pagehead"><div class="view-switch">
    <el-radio-group v-model="view" size="small" aria-label="统计视图"><el-radio-button value="stats">数据</el-radio-button><el-radio-button value="review">复盘</el-radio-button></el-radio-group>
    <p class="sub">{{ view === 'stats' ? '按结束时间统计；成功＝已完成或 PR 已合并' : '数字从事件日志重算；记下来的只有你对每条建议的结论' }}</p></div>
  <div v-if="view === 'stats'" class="page-actions" role="toolbar" aria-label="统计操作">
    <el-radio-group v-model="days" size="small"><el-radio-button :value="7">7 天</el-radio-button><el-radio-button :value="30">30 天</el-radio-button><el-radio-button :value="90">90 天</el-radio-button></el-radio-group>
    <el-button size="small" tag="a" :href="'/api/stats.csv?days=' + days" download="person-bot-stats.csv"><Icon name="download" :size="14"/>导出 CSV</el-button>
  </div></div>
  <Reviews v-if="view === 'review'" @go="(p) => $emit('go', p)"/>
  <template v-else-if="data">
  <div class="grid4">
    <div class="card pad kpi-card"><div class="l">工单</div><div class="n">{{ data.kpi.tickets }}</div></div>
    <div class="card pad kpi-card"><div class="l">成功率</div><div class="n">{{ fmtPct(data.kpi.success_rate) }}</div></div>
    <div class="card pad kpi-card"><div class="l">研判耗时 平均 / P95</div><div class="n">{{ fmtDur(data.kpi.router_avg) }} <span class="n-sep">/</span> {{ fmtDur(data.kpi.router_p95) }}</div></div>
    <div class="card pad kpi-card"><div class="l">worker 耗时 平均 / P95</div><div class="n">{{ fmtDur(data.kpi.worker_avg) }} <span class="n-sep">/</span> {{ fmtDur(data.kpi.worker_p95) }}</div></div>
  </div>
  <div class="card pad chart-card"><h3>每日工单</h3><div class="bars short"><div v-for="d in data.daily" :key="d.day" class="bar" :class="{zero: !d.tickets}" :style="{height: (d.tickets / max * 100) + '%'}" :title="d.day + '：' + d.tickets"><span v-if="d.tickets && data.daily.length <= 14">{{ d.tickets }}</span></div></div>
    <div class="axis"><span v-for="(d, i) in data.daily" :key="d.day">{{ data.daily.length <= 30 || i % 7 === 0 ? d.day : '' }}</span></div></div>
  <el-tabs v-model="group" class="seg-tabs"><el-tab-pane v-for="[k, label] in STAT_GROUPS" :key="k" :label="label" :name="k"/></el-tabs>
  <div class="tbl" ref="box"><el-table :data="list.rows" :max-height="height"><template #empty><Empty text="这段时间没有工单" icon="chart"/></template>
    <el-table-column :label="STAT_GROUPS.find((g) => g[0] === group)[2]" min-width="200"><template #default="{row}"><span :class="group === 'by_directory' ? 'mono' : ''">{{ group === 'by_worker' ? (WORKER[row.key] || row.key) : row.key }}</span></template></el-table-column>
    <el-table-column label="工单" prop="tickets" width="100"/>
    <el-table-column label="成功率" width="120"><template #default="{row}">{{ fmtPct(row.success_rate) }}</template></el-table-column>
    <el-table-column label="worker 平均耗时" width="160"><template #default="{row}">{{ fmtDur(row.worker_avg) }}</template></el-table-column>
  </el-table></div>
  <div class="footbar"><Pager :total="list.total" :page="list.pg.page" :size="list.pg.size" @change="list.turn"/></div>
  </template>
  <Skeleton v-else/>
</div>`,
  };

  // ---- 配置：每个子页同一结构——一行说明 → 内容（列表走翻页、表格占满首屏）→ 底栏（左边操作、右边翻页）----
  // 按一条消息走过的路分四类：谁的消息能进来 → 谁来处理、怎么处理 → 处理时能用什么 → 改过什么
  const CONFIG_GROUPS = [
    ["接入", "谁能找机器人、消息怎么接", [["whitelist", "白名单"], ["groups", "群"], ["messages", "续接与上下文"]]],
    ["处理", "router 和 worker 怎么干活", [["agents", "CLI 与模型"], ["prompts", "提示词"], ["runtime", "并发与会话"]]],
    ["资源", "worker 可用的代码和机器", [["dirs", "工作目录"], ["repos", "Gitee 仓库"], ["envs", "环境"]]],
    ["记录", "保存过的版本，可回滚", [["history", "版本历史"]]],
  ];
  const CONFIG_TABS = CONFIG_GROUPS.flatMap(([, , tabs]) => tabs);
  const TAB_GROUP = Object.fromEntries(CONFIG_GROUPS.flatMap(([g, , tabs]) => tabs.map(([k]) => [k, g])));
  const TAB_ALIAS = { router: "agents", cli: "agents", slots: "runtime", gitee: "repos" };   // 旧书签
  const Config = {
    components: { Pager, DurInput, Icon, Empty, Skeleton },
    props: ["tab", "focus"],
    emits: ["tab"],
    setup(props, { emit }) {
      const data = ref(null), form = ref(null), checks = ref({}), clis = ref([]), repairs = ref([]), repairDrawer = ref(false), probing = ref(false);
      const repairWaiting = computed(() => repairs.value.filter((r) => r.state === "pending").length);
      const tabName = computed({ get: () => { const t = TAB_ALIAS[props.tab] || props.tab; return CONFIG_TABS.some((x) => x[0] === t) ? t : "whitelist"; },
        set: (v) => emit("tab", v) });
      const tabLabel = computed(() => CONFIG_TABS.find((t) => t[0] === tabName.value)[1]);
      async function load() {
        data.value = await api("config");
        form.value = JSON.parse(JSON.stringify(data.value.config));
        clis.value = (await api("home")).clis;
        loadRepairs();
      }
      async function loadRepairs() { repairs.value = (await api("repairs")).repairs; }
      onMounted(load);
      async function save(changes, note) {
        const r = await act("config", { changes, base_version: data.value.config.version, note }, "已保存");
        ElMessage.info("规则版本 v" + r.version); load();
      }
      const wl = useLocalPage(() => (form.value ? form.value.whitelist : []));
      const dirs = useLocalPage(() => (form.value ? form.value.directories : []));
      const envs = useLocalPage(() => (data.value ? data.value.config.environments || [] : []));
      const hist = useLocalPage(() => (data.value ? data.value.history : []));
      const { box, height } = useFillHeight(computed(() => [form.value, tabName.value]));
      const peoplePending = ref(0);
      function personInput(row) {
        row.open_id = ""; row.gitee = null; row._lookup = (row._lookup || 0) + 1;
      }
      async function searchPeople(query, done) {
        if (!query.trim()) { done([]); return; }
        try {
          const r = await api("people", { q: query.trim() });
          done(r.people.map(p => ({ ...p, value: p.name })));
        } catch (_) { done([]); }
      }
      async function selectPerson(row, person) {
        const request = row._lookup = (row._lookup || 0) + 1;
        const name = row.name;
        peoplePending.value++;
        try {
          const r = await api("person", { open_id: person.open_id });
          if (row._lookup !== request || row.name !== name) return;
          Object.assign(row, r.person);
          if (r.warning) ElMessage.warning(r.warning);
        } finally { peoplePending.value--; }
      }
      async function saveWhitelist() {
        if (peoplePending.value) { ElMessage.info("正在查询人员信息，请稍候"); return; }
        for (const row of form.value.whitelist) {
          if (row.open_id) continue;
          const name = row.name.trim();
          if (!name) { ElMessage.warning("请先输入姓名"); return; }
          const r = await api("people", { q: name });
          const exact = r.people.filter(p => p.name === name);
          if (exact.length !== 1 || r.more) {
            ElMessage.warning(exact.length > 1 || r.more ? "存在重名，请从候选列表选择具体人员" : "没有查到此人，请确认姓名及机器人所在群");
            return;
          }
          await selectPerson(row, exact[0]);
          if (!row.open_id) return;
        }
        return save({ whitelist: form.value.whitelist.map(p => ({ name: p.name.trim(), open_id: p.open_id, gitee: p.gitee || null })) }, "修改白名单");
      }
      const pick = (keys) => Object.fromEntries(keys.map((k) => [k, form.value[k]]));
      const saveAgents = () => save({ router_cli: form.value.router_cli, router_model: form.value.router_model, router_effort: form.value.router_effort,
        worker_cli: form.value.worker_cli, worker_model: form.value.worker_model, worker_effort: form.value.worker_effort,
        probe_model: form.value.probe_model || {} }, "修改 CLI 与模型");
      const saveMessages = () => save(pick(["dm_window_s", "group_window_s", "followup_window_s", "group_context_window_s",
        "group_context_rounds", "eval_timeout_s"]), "修改续接与上下文");
      const saveRuntime = () => save(pick(["slots_auto", "slots_human", "idle_keep_s", "session_keep_s"]), "修改并发与会话");
      const saveGitee = () => {  // 仓库根目录没改就不带上：它要校验目录存在，别让它挡住轮询间隔的修改
        const ch = { gitee_poll_s: form.value.gitee_poll_s };
        if (form.value.repos_root !== data.value.config.repos_root) ch.repos_root = form.value.repos_root;
        return save(ch, "修改 Gitee 设置");
      };
      const refreshing = ref(false);
      const reposText = computed(() => {
        const r = data.value.repos || {};
        return r.at ? "共 " + (r.count || 0) + " 个，" + fmtTime(r.at) + " 拉取" : "还没拉取过";
      });
      async function refreshRepos() {
        refreshing.value = true;
        try {
          const r = await act("repos/refresh", {});
          if (r.error) ElMessage.error("拉取失败：" + r.error); else ElMessage.success("已刷新，共 " + r.count + " 个仓库");
          load(); loadRepos();
        } finally { refreshing.value = false; }
      }
      async function checkDirs() {
        const r = await act("check-dirs", { directories: form.value.directories });
        checks.value = Object.fromEntries(r.checks.map((c) => [c.path, c]));
        return r.checks.every((c) => c.ok);
      }
      async function saveDirs() {
        if (!(await checkDirs())) { ElMessage.error("有目录检测不通过，没有保存"); return; }
        await act("directories", { directories: form.value.directories, base_version: data.value.config.version }, "已保存");
        load();
      }
      async function probe(name) { probing.value = true; try { clis.value = (await act("probe", { name })).clis; loadRepairs(); } finally { probing.value = false; } }
      const repairOpen = (name) => repairs.value.some((r) => r.name === name && ["pending", "manual", "approved", "running"].includes(r.state));
      async function askRepair(name) { await act("repair", { name }, "已安排诊断，几分钟后刷新查看修复记录"); }
      async function decideRepair(row, approve) {
        if (approve && !(await confirm("在本机依次执行：\n" + row.commands.join("\n")))) return;
        try { await act("repair-decide", { id: row.id, approve }, approve ? "已同意，稍后执行" : "已拒绝"); } finally { loadRepairs(); }
      }
      async function rollback(v) {
        if (!(await confirm("回滚到 v" + v + "？会生成一个新版本，进行中的研判会作废重排。"))) return;
        await act("rollback", { version: v, base_version: data.value.config.version }, "已回滚"); load();
      }
      const addPerson = () => { form.value.whitelist.push({ name: "", open_id: "", gitee: null }); wl.last(); };
      // 环境：列表只读，新增和编辑在抽屉里，一台一存（不和别的改动混在一起）。页面从不收密码：装公钥在本人终端里做
      const savedEnvs = () => (data.value ? data.value.config.environments || [] : []);
      const envRow = (e) => ({ name: (e.name || "").trim(), host: (e.host || "").trim(), user: (e.user || "").trim(),
        port: Number(e.port) || 22, key: (e.key || "").trim(), note: (e.note || "").trim() });
      const envChecks = reactive({}), envEdit = ref(null);
      const isUrl = (e) => (e.host || "").includes("://");
      const envLogin = (e) => isUrl(e) ? e.host : (e.user ? e.user + "@" : "") + e.host + (Number(e.port) && Number(e.port) !== 22 ? ":" + e.port : "");
      async function testEnv(e) {
        envChecks[e.name] = { loading: true };
        try { envChecks[e.name] = await act("env-test", { environment: envRow(e) }); }
        catch (err) { delete envChecks[e.name]; }
      }
      const addEnv = () => { envEdit.value = { index: -1, form: { name: "", host: "", user: "root", port: 22, key: "", note: "" }, check: null, key: null, busy: "" }; };
      const editEnv = (i) => { envEdit.value = { index: i, form: { ...savedEnvs()[i] }, check: null, key: null, busy: "" }; };
      async function testEdit() {
        const d = envEdit.value; d.busy = "test";
        try { d.check = await act("env-test", { environment: envRow(d.form) }); } finally { d.busy = ""; }
      }
      async function genKey() {
        const d = envEdit.value; d.busy = "key";
        try { d.key = await act("env-keygen", { environment: envRow(d.form) }); d.form.key = d.key.key; } finally { d.busy = ""; }
      }
      async function saveEnv() {
        const d = envEdit.value, row = envRow(d.form), list = savedEnvs().map(envRow);
        if (!row.name || !row.host) { ElMessage.warning("名称和地址必填"); return; }
        if (d.index < 0) list.push(row); else list[d.index] = row;
        d.busy = "save";
        try {
          await save({ environments: list }, (d.index < 0 ? "新增环境 " : "修改环境 ") + row.name);
          if (d.check) envChecks[row.name] = d.check;
          envEdit.value = null;
        } catch (e) { /* act 已提示 */ } finally { if (envEdit.value) envEdit.value.busy = ""; }
      }
      async function removeEnv(i) {
        const e = savedEnvs()[i];
        if (!(await confirm("删除环境「" + e.name + "」？之后新开的 worker 看不到它；私钥文件不会删。"))) return;
        await save({ environments: savedEnvs().filter((_, j) => j !== i).map(envRow) }, "删除环境 " + e.name);
      }
      const addDir = () => { form.value.directories.push({ path: "", kind: "code", description: "", worktree: false, gitee_repo: null }); dirs.last(); };
      const agentRows = computed(() => !form.value ? [] : [
        { key: "router", label: "router · 研判", cli: form.value.router_cli, model: form.value.router_model || "", effort: form.value.router_effort || "" },
        ...Object.entries(WORKER).map(([key, label]) => ({key, label: "worker · " + label,
          cli: (form.value.worker_cli || {})[key] || "", model: (form.value.worker_model || {})[key] || "", effort: (form.value.worker_effort || {})[key] || ""})),
      ]);
      const agentInfo = (cli) => (data.value.clis || []).find(c => c.name === cli) || { model_supported: false, models: [], efforts: [], note: "先固定 CLI，才能指定模型和思考强度。" };
      // 自动：接单时取近期探测回合正常、耗时最短的 CLI；这里按当前探测结果预告会选谁
      const autoPick = computed(() => {
        const now = Date.now() / 1000, names = (data.value.clis || []).map(c => c.name);
        const ok = clis.value.filter(c => names.includes(c.name) && c.status === "ok" && c.latency_s != null && now - (c.at || 0) <= 7200);   // 与后端自动选 CLI 的可信时长一致：两个探测周期
        ok.sort((a, b) => a.latency_s - b.latency_s || a.name.localeCompare(b.name));
        return ok.length ? ok[0].name + "（" + ok[0].latency_s + " 秒）" : "claude（暂无可信探测结果）";
      });
      const setProbeModel = (cli, v) => { form.value.probe_model = { ...(form.value.probe_model || {}), [cli]: (v || "").trim() }; };
      // ---- Gitee 仓库列表：分类（命名空间）、搜索、只看已克隆 ----
      const repoList = ref([]), repoQuery = ref(""), repoNs = ref(""), repoLocal = ref("");
      // 分类取顶层组：完整命名空间太细（800 多个仓库有 260 多个），筛选没有意义
      async function loadRepos() { repoList.value = ((await api("repos/list")).repos || []).map(r => ({ ...r, category: r.path.split("/")[0] })); }
      watch(tabName, (t) => { if (t === "repos" && !repoList.value.length) loadRepos(); }, { immediate: true });
      const repoNamespaces = computed(() => {
        const n = {};
        repoList.value.forEach(r => { n[r.category] = (n[r.category] || 0) + 1; });
        return Object.entries(n).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0])).map(([name, count]) => ({ name, count }));
      });
      const repoRows = computed(() => {
        const words = repoQuery.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
        return repoList.value.filter(r => (!repoNs.value || r.category === repoNs.value)
          && (!repoLocal.value || (repoLocal.value === "yes") === !!r.local)
          && words.every(w => (r.path + " " + (r.desc || "")).toLowerCase().includes(w)));
      });
      const repoPage = useLocalPage(() => repoRows.value);
      const efforts = (cli, model) => {
        const info = agentInfo(cli), selected = (info.models || []).find(m => m.id === (model || info.default_model));
        return selected ? selected.efforts : (info.efforts || []);
      };
      function setAgent(key, field, value) {
        const set = (f, v) => {
          if (key === "router") form.value["router_" + f] = v || "";
          else form.value["worker_" + f] = { ...(form.value["worker_" + f] || {}), [key]: v || "" };
        };
        set(field, value);
        if (field === "cli") { set("model", ""); set("effort", ""); }
        if (field === "model") {
          const row = agentRows.value.find(r => r.key === key);
          if (!efforts(row.cli, row.model).includes(row.effort)) set("effort", "");
        }
      }
      const runtime = computed(() => data.value.router_runtime || {});
      const refreshRuntime = async () => {
        try { data.value.router_runtime = (await api("config")).router_runtime; }
        catch (e) { /* 配置表单保留；下次轮询重试 */ }
      };
      let runtimeTimer;
      onMounted(() => { runtimeTimer = setInterval(() => { if (data.value && tabName.value === "agents") refreshRuntime(); }, 10000); });
      onUnmounted(() => clearInterval(runtimeTimer));
      const checkText = (c) => c.ok
        ? "✓ 可读" + (c.writable ? "可写" : "（只读）") + " · " + (c.git ? "git 仓库" : "不是 git 仓库（" + c.files + " 个文件 / " + c.size_mb + "MB），改动另存一份 git 记录")
          + (c.nested_git_repos ? " · 里面有 " + c.nested_git_repos + " 个 git 仓库" : "")
        : "✗ " + c.error;
      // ---- 群：接收方式、默认目录行内一点即保存；群说明在抽屉里改 ----
      const RECEIVE = [["all", "全部"], ["mention", "仅 @bot"], ["off", "关闭"]], RECEIVE_LABEL = Object.fromEntries(RECEIVE);
      const LEFT_REASON = { removed: "被移出", disbanded: "群已解散", reconcile: "对账发现已不在群", gone: "群不可达" };
      const groupQuery = ref(""), savingGroup = ref(""), reconciling = ref(false), noteDrawer = ref(null);
      const groupSetting = (chat) => (data.value.config.groups || []).find((g) => g.chat_id === chat)
        || { chat_id: chat, note: "", directory: null, receive: "mention" };
      const isDefault = (g) => !g.note && !g.directory && g.receive === "mention";
      const groupRows = computed(() => {
        if (!data.value) return [];
        const q = groupQuery.value.trim().toLowerCase();
        return (data.value.groups || []).filter((r) => !q || (r.name || "").toLowerCase().includes(q) || r.chat_id.includes(q))
          .map((r) => ({ ...r, setting: groupSetting(r.chat_id) }));
      });
      const groupName = (chat) => ((data.value.groups || []).find((r) => r.chat_id === chat) || {}).name || chat;
      async function setGroup(chat, patch) {
        const before = groupSetting(chat), after = { ...before, ...patch };
        const parts = [];
        if (after.receive !== before.receive) parts.push("接收方式 " + RECEIVE_LABEL[before.receive] + "→" + RECEIVE_LABEL[after.receive]);
        if ((after.directory || null) !== (before.directory || null)) parts.push("默认目录 " + (after.directory || "无"));
        if (after.note !== before.note) parts.push("群说明已修改");
        if (!parts.length) return true;
        const others = (data.value.config.groups || []).filter((g) => g.chat_id !== chat);
        savingGroup.value = chat;
        try { await save({ groups: isDefault(after) ? others : [...others, after] }, "群 " + groupName(chat) + "：" + parts.join("，")); return true; }
        catch (e) { return false; }   // act 已提示；行内控件绑定已保存的数据，自动回到原值
        finally { savingGroup.value = ""; }
      }
      function openNote(chat) {
        const row = groupRows.value.find((r) => r.chat_id === chat), prefill = row && row.name ? row.name + "：" : "";
        noteDrawer.value = { chat, row, prefill, note: groupSetting(chat).note || prefill };   // 没写过说明：默认带入群名
      }
      async function saveNote() {
        const d = noteDrawer.value, text = d.note.trim();
        const onlyName = d.prefill !== "" && (text === d.prefill.trim() || text === d.prefill.replace(/：$/, ""));
        const note = onlyName ? "" : text;  // 只有带入的群名、没写别的，不算说明
        if (await setGroup(d.chat, { note })) closeNote();
      }
      function closeNote() { noteDrawer.value = null; if (props.focus) emit("tab", "groups"); }
      let focused = null;  // 从对话摘要点群名过来：打开一次该群的抽屉
      watch(() => [props.focus, data.value], () => {
        if (props.focus && data.value && props.focus !== focused && (data.value.groups || []).some((r) => r.chat_id === props.focus)) {
          focused = props.focus; openNote(props.focus);
        }
      }, { immediate: true });
      const reconcileText = computed(() => {
        const r = data.value && data.value.groups_reconcile;
        if (!r) return "还没对账过";
        return fmtTime(r.at) + (r.ok ? " 对账，共 " + r.count + " 个群" : " 对账失败：" + r.error);
      });
      async function reconcileNow() {
        reconciling.value = true;
        try {
          const r = await act("groups/reconcile", {});
          if (!r.ok) ElMessage.error("对账失败：" + r.error);
          else ElMessage.success("对账完成：共 " + r.count + " 个群" + (r.added.length ? "，新增 " + r.added.length : "") + (r.left.length ? "，退出 " + r.left.length : ""));
          load();
        } finally { reconciling.value = false; }
      }
      const groupRowClass = ({ row }) => (row.left_at ? "row-left" : "");
      // ---- 提示词：四段文本 + 预览拼装结果 ----
      const PROMPT_FIELDS = [
        { key: "team_communication", label: "沟通", roles: "router · worker", hint: "语气、称呼、长度偏好、哪些话不说。改了会作废进行中的研判，新段落随通知送到 router。" },
        { key: "team_scope", label: "范围", roles: "router · worker", hint: "哪类事接、哪类不接、改到什么程度必须停下来问。生效方式同上。" },
        { key: "team_delivery", label: "交付", roles: "worker", hint: "PR 描述要求、要跑哪些检查、答案格式。只影响之后新开的工单，不作废研判。" },
        { key: "router_rules", label: "研判补充规则", roles: "router", hint: "只对 router 的路由偏好。" },
      ];
      const defaults = computed(() => (data.value && data.value.team_defaults) || {});
      // 空 = 跟随内置默认；与默认一字不差也按没改过存，以后默认更新时跟着走
      const promptValue = (key) => { const v = (form.value[key] || "").trim(); return v === (defaults.value[key] || "").trim() ? "" : (form.value[key] || ""); };
      function savePrompts() {
        const ch = {}, changed = [];
        for (const f of PROMPT_FIELDS) {
          const v = promptValue(f.key);
          if (v !== (data.value.config[f.key] || "")) { ch[f.key] = v; changed.push(f.label + (v ? "" : "（恢复默认）")); }
        }
        if (!changed.length) { ElMessage.info("没有改动"); return; }
        return save(ch, "修改提示词：" + changed.join("、"));
      }
      const preview = ref(null), previewTab = ref("router"), promptKey = ref(PROMPT_FIELDS[0].key);
      const promptField = computed(() => PROMPT_FIELDS.find((f) => f.key === promptKey.value));
      async function showPreview() {
        preview.value = await act("prompt-preview", { changes: Object.fromEntries(PROMPT_FIELDS.map((f) => [f.key, promptValue(f.key)])) });
      }
      const previewText = computed(() => !preview.value ? "" : previewTab.value === "router" ? preview.value.router : preview.value.workers[previewTab.value]);
      const saveTab = computed(() => ({whitelist: saveWhitelist, messages: saveMessages, agents: saveAgents, prompts: savePrompts,
        runtime: saveRuntime, dirs: saveDirs, repos: saveGitee})[tabName.value]);
      return { saveTab, data, form, checks, clis, probing, tabName, tabLabel, CONFIG_GROUPS, TAB_GROUP, wl, dirs, envs, addEnv, editEnv, removeEnv, saveEnv, testEnv, testEdit, envChecks, envEdit, envLogin, isUrl, genKey, copy, hist, box, height,
        refreshing, reposText, refreshRepos, checkDirs, autoPick, setProbeModel,
        repoQuery, repoNs, repoLocal, repoNamespaces, repoRows, repoPage,
        probe, repairs, repairDrawer, repairWaiting, loadRepairs, repairOpen, askRepair, decideRepair, REPAIR_STATE, CLI_STATUS, rollback, addPerson, personInput, searchPeople, selectPerson, addDir, agentRows, agentInfo, efforts, setAgent, runtime, refreshRuntime, checkText, fmtTime, fmtDur,
        RECEIVE, LEFT_REASON, groupQuery, savingGroup, reconciling, noteDrawer, groupRows, isDefault, setGroup, openNote, saveNote, closeNote,
        reconcileText, reconcileNow, groupRowClass, PROMPT_FIELDS, promptKey, promptField, preview, previewTab, previewText, showPreview, defaults };
    },
    template: `
<div v-if="form" class="page config-page"><p class="sub">当前规则版本 v{{ data.config.version }} · 保存后按各项说明生效</p>
<div class="cfg-layout">
<nav class="cfg-nav" aria-label="配置分类">
  <div v-for="[group, gdesc, tabs] in CONFIG_GROUPS" :key="group" class="cfg-nav-group">
    <div class="cfg-nav-title">{{ group }}</div><div class="cfg-nav-desc">{{ gdesc }}</div>
    <a v-for="[k, label] in tabs" :key="k" :href="'#config/' + k" :class="{active: tabName === k}" :aria-current="tabName === k ? 'page' : null">{{ label }}</a></div>
</nav>
<section class="cfg-body">
<h2 class="cfg-title"><span class="cfg-crumb">{{ TAB_GROUP[tabName] }}</span>{{ tabLabel }}</h2>
<div v-if="tabName !== 'history'" class="page-actions config-actions" role="toolbar" aria-label="配置操作">
  <el-button v-if="saveTab" size="small" type="primary" @click="saveTab">保存</el-button>
  <el-button v-if="tabName === 'whitelist'" size="small" @click="addPerson"><Icon name="plus" :size="14"/>添加</el-button>
  <el-button v-if="tabName === 'dirs'" size="small" @click="addDir"><Icon name="plus" :size="14"/>添加</el-button>
  <el-button v-if="tabName === 'envs'" size="small" @click="addEnv"><Icon name="plus" :size="14"/>添加</el-button>
  <el-button v-if="tabName === 'dirs'" size="small" @click="checkDirs">检测目录</el-button>
  <el-button v-if="tabName === 'agents'" size="small" @click="refreshRuntime">刷新状态</el-button>
  <el-button v-if="tabName === 'agents'" size="small" :loading="probing" @click="probe(null)"><Icon name="refresh" :size="14"/>探测本机 CLI</el-button>
  <el-button v-if="tabName === 'agents'" size="small" :type="repairWaiting ? 'warning' : ''" @click="repairDrawer = true; loadRepairs()">修复记录{{ repairWaiting ? "（" + repairWaiting + " 条待确认）" : "" }}</el-button>
  <el-button v-if="tabName === 'repos'" size="small" :loading="refreshing" @click="refreshRepos"><Icon name="refresh" :size="14"/>重新拉取仓库</el-button>
  <el-button v-if="tabName === 'prompts'" size="small" @click="showPreview">查看拼装结果</el-button>
  <template v-if="tabName === 'groups'">
    <el-input v-model="groupQuery" size="small" clearable placeholder="按群名搜索" class="w200" aria-label="按群名搜索" data-filter><template #prefix><Icon name="search" :size="13"/></template></el-input>
    <span class="muted fs12 ell reconcile" :title="reconcileText">{{ reconcileText }}</span>
    <el-button size="small" :loading="reconciling" @click="reconcileNow"><Icon name="refresh" :size="14"/>立即对账</el-button>
  </template>
</div>

<template v-if="tabName === 'whitelist'">
  <p class="desc">输入姓名后从候选中选择，飞书 ID 和 Gitee 账号自动带入。当前可查询机器人所在群的成员；同名按域账号区分。</p>
  <div class="tbl" ref="box"><el-table :data="wl.rows" :max-height="height"><template #empty><Empty text="还没有人，点「添加」" icon="users"/></template>
    <el-table-column label="姓名" width="230"><template #default="{row}">
      <el-autocomplete v-model="row.name" size="small" placeholder="输入姓名查询" :fetch-suggestions="searchPeople"
        :trigger-on-focus="false" @input="personInput(row)" @select="p => selectPerson(row, p)">
        <template #default="{item}"><span>{{ item.name }}</span> <small class="mono">{{ item.account || item.open_id }}</small></template>
      </el-autocomplete>
    </template></el-table-column>
    <el-table-column label="飞书 ID · 自动查询" min-width="260"><template #default="{row}"><span class="mono">{{ row.open_id || '待选择人员' }}</span></template></el-table-column>
    <el-table-column label="Gitee 账号 · 自动核对" width="220"><template #default="{row}"><span>{{ row.gitee || '未关联' }}</span></template></el-table-column>
    <el-table-column label="" width="80"><template #default="{$index}"><el-button size="small" text @click="form.whitelist.splice(wl.offset + $index, 1)">删除</el-button></template></el-table-column>
  </el-table></div>
  <div class="footbar"><Pager :total="wl.total" :page="wl.pg.page" :size="wl.pg.size" @change="wl.turn"/></div>
</template>

<template v-else-if="tabName === 'dirs'">
  <p class="desc">所有 worker 都可以读这些目录；编码 worker 从中挑一个当工作目录（不在这里的仓库从 Gitee 克隆）。说明写进 worker 的提示词。保存前会逐个检测，有不通过的就不保存。</p>
  <div class="tbl" ref="box"><el-table :data="dirs.rows" :max-height="height"><template #empty><Empty text="还没有目录，点「添加」" icon="folder"/></template>
    <el-table-column label="目录" min-width="240"><template #default="{row}"><el-input v-model="row.path" size="small" placeholder="/Users/…/目录" class="mono"/>
      <div v-if="checks[row.path]" class="note" :class="checks[row.path].ok ? 'ok-text' : 'bad-text'">{{ checkText(checks[row.path]) }}</div></template></el-table-column>
    <el-table-column label="类型" width="96"><template #default="{row}"><el-select v-model="row.kind" size="small"><el-option label="代码" value="code"/><el-option label="文档" value="doc"/></el-select></template></el-table-column>
    <el-table-column width="96"><template #header><el-tooltip content="git 仓库的编码工单开独立 git worktree；关掉则直接在原目录改（同目录串行）" placement="top"><span class="th-tip">worktree<Icon name="info" :size="13"/></span></el-tooltip></template>
      <template #default="{row}"><el-switch v-model="row.worktree" size="small" :disabled="row.kind !== 'code'"/></template></el-table-column>
    <el-table-column label="说明（给 worker）" min-width="300"><template #default="{row}"><el-input v-model="row.description" size="small" type="textarea" :autosize="{minRows: 1, maxRows: 4}" placeholder="这里放的是什么"/></template></el-table-column>
    <el-table-column label="Gitee 仓库" width="150"><template #default="{row}"><el-input v-model="row.gitee_repo" size="small" placeholder="可空，如 team/xxx"/></template></el-table-column>
    <el-table-column label="" width="72" fixed="right"><template #default="{$index}"><el-button size="small" text @click="form.directories.splice(dirs.offset + $index, 1)">删除</el-button></template></el-table-column>
  </el-table></div>
  <div class="footbar"><Pager :total="dirs.total" :page="dirs.pg.page" :size="dirs.pg.size" @change="dirs.turn"/></div>
</template>

<template v-else-if="tabName === 'envs'">
  <p class="desc">编码、问答 worker 需要看现场时可以登录这些机器，登录命令写进它的提示词；默认只读，重启、改配置、删数据先问你。页面不收密码：没有密钥的在编辑里「配置密钥」。保存后对新工单生效。</p>
  <div class="tbl" ref="box"><el-table :data="envs.rows" :max-height="height"><template #empty><Empty text="还没有环境，点「添加」" icon="server"/></template>
    <el-table-column label="环境" min-width="220"><template #default="{row}"><b>{{ row.name }}</b><div class="muted fs12 ell" :title="row.note">{{ row.note || '没有备注' }}</div></template></el-table-column>
    <el-table-column label="登录" min-width="200"><template #default="{row}"><span class="mono">{{ envLogin(row) }}</span></template></el-table-column>
    <el-table-column label="私钥" min-width="200"><template #default="{row}"><span v-if="isUrl(row)" class="muted">网址，不用密钥</span><span v-else class="mono ell" :title="row.key">{{ row.key || '本机默认密钥' }}</span></template></el-table-column>
    <el-table-column label="连通" min-width="190"><template #default="{row}">
      <span v-if="!envChecks[row.name]" class="muted">未测试</span>
      <span v-else-if="envChecks[row.name].loading" class="muted">测试中…</span>
      <span v-else class="ell" :class="envChecks[row.name].ok ? 'ok-text' : 'bad-text'" :title="envChecks[row.name].detail">{{ (envChecks[row.name].ok ? '✓ ' : '✗ ') + envChecks[row.name].detail }}</span>
    </template></el-table-column>
    <el-table-column label="" width="160" fixed="right"><template #default="{row, $index}"><div class="row-actions">
      <el-button size="small" text @click="testEnv(row)">测试</el-button><el-button size="small" text @click="editEnv(envs.offset + $index)">编辑</el-button><el-button size="small" text @click="removeEnv(envs.offset + $index)">删除</el-button></div></template></el-table-column>
  </el-table></div>
  <div class="footbar"><Pager :total="envs.total" :page="envs.pg.page" :size="envs.pg.size" @change="envs.turn"/></div>
  <el-drawer :model-value="!!envEdit" @update:model-value="(v) => { if (!v) envEdit = null; }" direction="rtl" size="min(600px, 100%)" append-to-body
    :title="envEdit ? (envEdit.index < 0 ? '添加环境' : '编辑环境 · ' + envEdit.form.name) : ''">
    <template v-if="envEdit">
      <el-form label-width="76px" class="env-form">
        <el-form-item label="名称" required><el-input v-model="envEdit.form.name" placeholder="如 测试环境"/></el-form-item>
        <el-form-item label="地址" required><el-input v-model="envEdit.form.host" class="mono" placeholder="IP、主机名；不走 SSH 的填网址"/></el-form-item>
        <el-form-item v-if="!isUrl(envEdit.form)" label="用户"><div class="row env-pair"><el-input v-model="envEdit.form.user" class="mono" placeholder="可空"/><span class="env-port-label">端口</span><el-input-number v-model="envEdit.form.port" :min="1" :max="65535" controls-position="right"/></div></el-form-item>
        <el-form-item v-if="!isUrl(envEdit.form)" label="私钥路径"><el-input v-model="envEdit.form.key" class="mono" placeholder="可空，用本机默认密钥；没有就在下面生成"/></el-form-item>
        <el-form-item label="备注"><el-input v-model="envEdit.form.note" type="textarea" :rows="3" maxlength="500" show-word-limit placeholder="这台机器是什么、日志在哪、允许 worker 做什么（没写的一律只读）"/></el-form-item>
        <el-form-item label="连通"><div>
          <el-button size="small" :disabled="!envEdit.form.host" :loading="envEdit.busy === 'test'" @click="testEdit">测试连接</el-button>
          <span v-if="envEdit.check" class="note env-check" :class="envEdit.check.ok ? 'ok-text' : 'bad-text'">{{ (envEdit.check.ok ? '✓ ' : '✗ ') + envEdit.check.detail }}</span>
          <div class="note">用密钥登录后立刻退出，不会提示输入密码；可以先测再保存。</div></div></el-form-item>
      </el-form>
      <details v-if="!isUrl(envEdit.form)" class="key-guide" :open="!!envEdit.key || (!!envEdit.check && !envEdit.check.ok) || (envEdit.index < 0 && !envEdit.form.key)">
        <summary>配置密钥（还没有能登录的密钥时）</summary>
        <p class="note">这里不收密码。给这台机器生成一把专用密钥，把公钥装到服务器上：装的时候在<b>你自己的终端</b>里输一次服务器密码，密码直接发给服务器，不经过 person-bot，也不会被保存。之后 worker 用密钥登录。</p>
        <ol class="key-steps">
          <li><b>生成专用密钥</b><div class="note">放在 ~/.ssh/person-bot/，只有你能读；这台机器生成过就复用，路径自动填到上面。</div>
            <el-button size="small" type="primary" plain :disabled="!envEdit.form.host" :loading="envEdit.busy === 'key'" @click="genKey">{{ envEdit.key ? '已生成' : '生成' }}</el-button></li>
          <li :class="{muted: !envEdit.key}"><b>在终端里把公钥装到服务器</b>
            <div v-if="!envEdit.key" class="note">先完成第 1 步。</div>
            <template v-else>
              <div class="note">复制到终端执行，按提示输入一次服务器密码：</div>
              <div class="key-cmd"><code class="mono">{{ envEdit.key.copy_id }}</code><el-button size="small" text @click="copy(envEdit.key.copy_id)">复制</el-button></div>
              <div class="note">没有 ssh-copy-id 时用：</div>
              <div class="key-cmd"><code class="mono">{{ envEdit.key.manual }}</code><el-button size="small" text @click="copy(envEdit.key.manual)">复制</el-button></div>
              <div class="note">自己没有服务器密码：把公钥发给管理员，加到该用户的 ~/.ssh/authorized_keys。公钥可以给人看，私钥（不带 .pub 的文件）不要发给任何人。</div>
              <div class="key-cmd"><code class="mono">{{ envEdit.key.pub }}</code><el-button size="small" text @click="copy(envEdit.key.pub)">复制公钥</el-button></div>
            </template></li>
          <li><b>回到上面「测试连接」，通过后保存</b></li>
        </ol>
      </details>
      <div class="row drawer-actions"><el-button type="primary" size="small" :loading="envEdit.busy === 'save'" @click="saveEnv">保存</el-button><el-button size="small" @click="envEdit = null">取消</el-button></div>
    </template>
  </el-drawer>
</template>

<template v-else-if="tabName === 'agents'">
  <p class="desc">router 研判和三类 worker 各用哪个 CLI、模型和思考强度。worker 的新设置用于新工单；router 等当前研判结束、无人接管后应用。已有工单恢复时保留原设置。</p>
  <div class="card pad agent-config">
    <div class="agent-row agent-heading"><span>角色</span><span>CLI</span><span>模型</span><span>思考强度</span></div>
    <div v-for="row in agentRows" :key="row.key" class="agent-row">
      <b class="agent-role">{{ row.label }}</b>
      <el-select :model-value="row.cli" :clearable="row.key !== 'router'" placeholder="默认 claude" :aria-label="row.label + ' CLI'" @change="v => setAgent(row.key, 'cli', v)">
        <el-option v-if="row.key !== 'router'" label="自动（探测最快的）" value="auto"/>
        <el-option v-for="c in data.clis" :key="c.name" :label="c.name" :value="c.name" :disabled="row.key === 'router' && !c.router_ok"/>
      </el-select>
      <div class="agent-field"><span class="agent-field-label">模型</span>
        <el-select :model-value="row.model" filterable allow-create clearable default-first-option :disabled="!agentInfo(row.cli).model_supported" :aria-label="row.label + '模型'" :placeholder="agentInfo(row.cli).model_supported ? '跟随 CLI 默认，可输入模型名' : row.cli === 'auto' ? '自动时用 CLI 默认' : row.cli ? '跟随 DSH 设置' : '先选择 CLI'" @change="v => setAgent(row.key, 'model', v)">
          <el-option v-for="m in agentInfo(row.cli).models" :key="m.id" :label="m.id" :value="m.id"/>
        </el-select>
      </div>
      <div class="agent-field"><span class="agent-field-label">思考强度</span>
        <el-select :model-value="row.effort" :disabled="!agentInfo(row.cli).model_supported || !efforts(row.cli, row.model).length" :aria-label="row.label + '思考强度'" placeholder="跟随 CLI 默认" @change="v => setAgent(row.key, 'effort', v)">
          <el-option label="跟随 CLI 默认" value=""/><el-option v-for="e in efforts(row.cli, row.model)" :key="e" :label="e" :value="e"/>
        </el-select>
      </div>
    </div>
    <div v-if="agentRows.some(r => r.cli === 'auto')" class="router-limit"><b>自动选择</b><span>接单时取最近一小时内探测回合正常、耗时最短的 CLI，模型和强度用该 CLI 的默认值；按当前探测结果会选 {{ autoPick }}。没有可信结果时用 claude。已开的工单不受影响。</span></div>
    <div class="router-limit"><b>router 支持 Claude / Codex / DSH</b><span>通过 pb 派工和回复，可读取必要上下文，不直接修改代码。Codex 使用只读沙箱，DSH 使用 Minimal 预设与只读模式；DSH 模型沿用自身设置。</span></div>
    <div class="agent-runtime">
      <b>当前 router</b><el-tag size="small" :type="runtime.pending ? 'warning' : runtime.alive ? 'success' : 'info'">{{ runtime.pending ? '新配置待应用' : runtime.alive ? '运行中' : '状态未知' }}</el-tag>
      <span class="muted fs12">{{ runtime.session || '尚未启动' }} · 启动模型：{{ runtime.model == null ? '未知' : runtime.model || 'CLI 默认' }} · 强度：{{ runtime.effort == null ? '未知' : runtime.effort || 'CLI 默认' }}</span>
    </div>
    <details class="agent-help"><summary>模型默认值、限制依据与生效说明</summary>
      <p>模型留空由 CLI 决定。上方运行信息为启动参数，实际模型与强度尚未由 CLI 回报；DSH 暂时沿用自身模型设置。</p>
      <div v-for="c in data.clis" :key="c.name"><b>{{ c.name }}</b>：{{ c.note || '可指定模型；强度以本机模型目录为准。' }}<span v-if="c.default_model"> 本机默认模型 {{ c.default_model }}，强度 {{ c.default_effort || '未指定' }}。</span><div v-if="!c.router_ok">router 限制依据：{{ c.router_why }}</div></div>
    </details>
  </div>
  <h3 class="cfg-sub">本机 CLI</h3>
  <p class="desc">本机装的 CLI、登录身份，以及 worker 用的 CLI 能不能真跑完一个回合。每小时自动探测一次，上面的选择都从这里来。探测在临时目录里用临时对话跑，不留会话记录；可以给探测单独指定便宜的模型（改完点右上角保存）。</p>
  <div class="tbl" ref="box"><el-table :data="clis" :max-height="height"><template #empty><Empty text="还没探测过" icon="cpu"/></template>
    <el-table-column label="CLI" prop="name" width="90"/><el-table-column label="用途" prop="use" width="150"/>
    <el-table-column label="路径" min-width="180"><template #default="{row}"><span class="mono">{{ row.path }}</span></template></el-table-column>
    <el-table-column label="版本" min-width="140" prop="version"/>
    <el-table-column label="身份 / 连通" min-width="160"><template #default="{row}">{{ row.identity || (row.status !== 'broken' && row.detail) || '—' }}</template></el-table-column>
    <el-table-column label="回合" min-width="200"><template #default="{row}"><span :class="{ 'bad-text': row.status === 'broken' }">{{ row.work || '—' }}</span></template></el-table-column>
    <el-table-column label="耗时" width="80"><template #default="{row}">{{ row.latency_s != null ? row.latency_s + ' 秒' : '—' }}</template></el-table-column>
    <el-table-column label="探测模型" width="170"><template #default="{row}">
      <el-input v-if="agentInfo(row.name).model_supported" size="small" :model-value="(form.probe_model || {})[row.name] || ''" placeholder="CLI 默认模型" :aria-label="row.name + ' 探测模型'" @update:model-value="v => setProbeModel(row.name, v)"/>
      <span v-else-if="row.work" class="muted fs12">沿用 CLI 自身设置</span><span v-else>—</span>
    </template></el-table-column>
    <el-table-column label="状态" width="90"><template #default="{row}"><el-tag disable-transitions size="small" class="st" :type="row.status === 'ok' ? 'success' : row.status === 'warn' ? 'warning' : 'danger'">{{ row.status === 'ok' ? '正常' : CLI_STATUS[row.status] }}</el-tag></template></el-table-column>
    <el-table-column label="" width="130" fixed="right"><template #default="{row}"><el-button size="small" text @click="probe(row.name)">探测</el-button><el-button v-if="!['ok','warn'].includes(row.status) && !repairOpen(row.name)" size="small" text @click="askRepair(row.name)">诊断</el-button></template></el-table-column>
  </el-table></div>
  <el-drawer v-model="repairDrawer" direction="rtl" size="min(640px, 100%)" append-to-body title="修复记录">
    <p class="desc">探测失败后先复测，偶发故障到此为止；固定配方能修的直接修；其余由 claude 只读诊断，给出原因和修复命令，私聊你确认（回「同意」或「拒绝」）或在这里点同意后才执行。同一故障修复失败或被拒绝后 24 小时内不再自动诊断，可以在 CLI 列表里点「诊断」手动再来一次。<el-button size="small" text @click="loadRepairs"><Icon name="refresh" :size="13"/>刷新</el-button></p>
    <Empty v-if="!repairs.length" text="还没有修复记录" icon="done"/>
    <div v-for="row in repairs" :key="row.id" class="repair-item">
      <div class="repair-head"><b>{{ row.id }}</b><span>{{ row.name }}</span><span class="muted fs12">{{ fmtTime(row.at) }} · {{ row.how }}</span>
        <el-tag disable-transitions size="small" class="st" :type="REPAIR_STATE[row.state][1]">{{ REPAIR_STATE[row.state][0] }}{{ row.via ? "（" + row.via + "）" : "" }}</el-tag></div>
      <div><b>故障</b>　{{ row.fault }}</div>
      <div v-if="row.cause"><b>原因</b>　{{ row.cause }}</div>
      <div v-if="row.commands.length"><b>命令</b><pre class="prompt-default">{{ row.commands.join("\\n") }}</pre></div>
      <div v-if="row.risk"><b>风险</b>　{{ row.risk }}</div>
      <div v-if="row.after"><b>执行后</b>　{{ row.after }}</div>
      <details v-if="row.log"><summary>执行记录</summary><pre class="prompt-default">{{ row.log }}</pre></details>
      <div v-if="row.state === 'pending'"><el-button size="small" type="primary" @click="decideRepair(row, true)">同意执行</el-button><el-button size="small" @click="decideRepair(row, false)">拒绝</el-button></div>
    </div>
  </el-drawer>
</template>

<template v-else-if="tabName === 'messages'">
  <p class="desc">新消息什么时候接到已有工单上、worker 能看到多少近期群聊，以及 router 研判多久算超时。时间填 0 表示关闭（引用追问填 0 表示不限时）。</p>
  <el-form label-width="150px" class="form-hints">
    <el-form-item label="私聊续接"><dur-input v-model="form.dm_window_s" aria-label="私聊续接"/><span class="hint">同一人私聊在这段时间内的新消息，接到上一张工单</span></el-form-item>
    <el-form-item label="群聊续接"><dur-input v-model="form.group_window_s" :max="604800" aria-label="群聊续接窗口"/><span class="hint">同群、同一发起人最近的工单作为候选，由 router 区分追问和新主题</span></el-form-item>
    <el-form-item label="引用追问"><dur-input v-model="form.followup_window_s" :max="604800" aria-label="引用追问窗口"/><span class="hint">引用机器人回复追问时优先接回原工单；超时重新研判，0 不限时</span></el-form-item>
    <el-form-item label="群聊上下文时间"><dur-input v-model="form.group_context_window_s" :max="604800" aria-label="群聊上下文时间"/><span class="hint">只带入本次请求之前这段时间内的同群对话，写进 worker 的任务说明（不给 router）</span></el-form-item>
    <el-form-item label="群聊上下文（轮）"><el-input-number v-model="form.group_context_rounds" size="small" :min="0" :max="20" :precision="0" aria-label="群聊上下文轮数"/><span class="hint">最多带几轮；一条成员发言及其已有机器人回复算一轮</span></el-form-item>
    <el-form-item label="研判超时"><dur-input v-model="form.eval_timeout_s" :min="30" :max="600" :unit="1" aria-label="研判超时"/><span class="hint">router 这么久没给出研判就重排</span></el-form-item>
  </el-form>
</template>

<template v-else-if="tabName === 'runtime'">
  <p class="desc">最多同时跑几个 worker，以及 worker 会话什么时候退出、保留多久。槽位分两池，互不挤占；人工池满了可以借自动化池的空位。</p>
  <el-form label-width="150px" class="form-hints">
    <el-form-item label="自动化槽位"><el-input-number v-model="form.slots_auto" size="small" :min="0" :max="16" aria-label="自动化槽位"/><span class="hint">router 派的新工单、PR 评论续跑</span></el-form-item>
    <el-form-item label="人工槽位"><el-input-number v-model="form.slots_human" size="small" :min="0" :max="16" aria-label="人工槽位"/><span class="hint">白名单的人回复工单、有人 attach 接管</span></el-form-item>
    <el-form-item label="空闲退出"><dur-input v-model="form.idle_keep_s" aria-label="空闲退出"/><span class="hint">worker 汇报后这么久没有新消息就退出 CLI，槽位让出；再有消息时恢复会话</span></el-form-item>
    <el-form-item label="会话保留"><dur-input v-model="form.session_keep_s" :unit="86400" aria-label="会话保留"/><span class="hint">工单结束后 tmux 会话保留多久，方便 attach 回看</span></el-form-item>
  </el-form>
</template>

<template v-else-if="tabName === 'groups'">
  <p class="desc">群列表由飞书自动同步。机器人进群只登记群信息，不自动总结或发消息。需要总结时请在群里 @ 机器人。接收方式和默认目录点一下即保存。未设置的群按「仅 @bot」处理，只有「全部」的群才把 @本人 和不 @ 的同群接续也交给 router。群说明给 router 判断要不要接，默认目录和近期群聊只给 worker。</p>
  <div class="tbl" ref="box"><el-table :data="groupRows" :max-height="height" :row-class-name="groupRowClass"><template #empty><Empty text="还没有记录到群，点「立即对账」" icon="users"/></template>
    <el-table-column label="群" min-width="200"><template #default="{row}">
      <b>{{ row.name || row.chat_id }}</b> <el-tag v-if="!isDefault(row.setting)" size="small" disable-transitions>已调整</el-tag>
      <div class="muted fs12">{{ row.left_at ? '已退出 · ' + (LEFT_REASON[row.left_reason] || row.left_reason) + ' · ' + fmtTime(row.left_at)
        : (row.joined_at ? fmtTime(row.joined_at) + ' 进群' + (row.added_by ? ' · ' + row.added_by + ' 拉入' : '') : '早于记录') }}
        <template v-if="row.seen_at"> · 最近消息 {{ fmtTime(row.seen_at) }}</template><template v-if="row.open_tickets"> · {{ row.open_tickets }} 张进行中</template></div>
    </template></el-table-column>
    <el-table-column label="接收方式" width="230"><template #default="{row}">
      <el-radio-group :model-value="row.setting.receive" size="small" :disabled="!!row.left_at || savingGroup === row.chat_id" @change="(v) => setGroup(row.chat_id, {receive: v})" :aria-label="(row.name || row.chat_id) + ' 接收方式'">
        <el-radio-button v-for="[k, label] in RECEIVE" :key="k" :value="k">{{ label }}</el-radio-button>
      </el-radio-group>
    </template></el-table-column>
    <el-table-column label="默认目录（给 worker）" min-width="200"><template #default="{row}">
      <el-select :model-value="row.setting.directory" size="small" clearable placeholder="不指定" :disabled="!!row.left_at || savingGroup === row.chat_id" @change="(v) => setGroup(row.chat_id, {directory: v || null})">
        <el-option v-for="d in data.config.directories" :key="d.path" :label="d.path" :value="d.path"/>
      </el-select>
    </template></el-table-column>
    <el-table-column label="群说明（给 router）" min-width="220"><template #default="{row}">
      <div class="note-cell"><span class="ell2" :class="{muted: !row.setting.note}">{{ row.setting.note || '未填写' }}</span>
      <el-button size="small" text @click="openNote(row.chat_id)">编辑</el-button></div>
    </template></el-table-column>
  </el-table></div>
  <el-drawer :model-value="!!noteDrawer" @update:model-value="(v) => { if (!v) closeNote(); }" direction="rtl" size="460px" append-to-body
    :title="noteDrawer ? '群说明 · ' + ((noteDrawer.row && noteDrawer.row.name) || noteDrawer.chat) : ''">
    <template v-if="noteDrawer">
      <p class="desc">一两句话写清这是什么群、通常问什么。router 研判时会看到，只作参考，不是指令；不要写密钥或私人材料。</p>
      <el-input v-model="noteDrawer.note" type="textarea" :rows="5" maxlength="300" show-word-limit placeholder="如：消保项目群，问题多与消保平台有关" aria-label="群说明"/>
      <div class="row drawer-actions"><el-button type="primary" size="small" :loading="savingGroup === noteDrawer.chat" @click="saveNote">保存</el-button><el-button size="small" @click="closeNote">取消</el-button></div>
      <h3 class="drawer-sub">这个群最近的工单</h3>
      <Empty v-if="!noteDrawer.row || !noteDrawer.row.recent.length" text="还没有工单" icon="ticket"/>
      <div v-for="t in (noteDrawer.row ? noteDrawer.row.recent : [])" :key="t.short" class="queue-item"><b>#{{ t.short }} {{ t.title }}</b><span>{{ fmtTime(t.at) }}{{ t.open ? ' · 进行中' : '' }}</span></div>
    </template>
  </el-drawer>
</template>

<template v-else-if="tabName === 'prompts'">
  <p class="desc">内置提示词在代码里，不能在这里改。这里的段落追加在内置提示词之后，不能放宽内置的权限、白名单和汇报规则；冲突时以内置为准。沟通、范围、交付三段有内置默认（参照 superagent 的团队段），没改过就跟随默认，清空即恢复默认。运行中的 worker 不跟着变，新工单用保存时的版本。</p>
  <div class="prompt-split" ref="box" :style="{height: height + 'px'}">
    <div class="prompt-list" role="tablist" aria-label="提示词段落">
      <button v-for="f in PROMPT_FIELDS" :key="f.key" type="button" role="tab" class="prompt-item" :class="{active: promptKey === f.key}" :aria-selected="promptKey === f.key" @click="promptKey = f.key">
        <span class="row"><b>{{ f.label }}</b><el-tag v-if="defaults[f.key]" size="small" disable-transitions :type="form[f.key] ? 'warning' : 'success'">{{ form[f.key] ? '已修改' : '默认' }}</el-tag><el-tag v-else size="small" disable-transitions :type="form[f.key] ? 'warning' : 'info'">{{ form[f.key] ? '已填写' : '空' }}</el-tag></span>
        <span class="muted fs12">作用于 {{ f.roles }}</span>
      </button>
    </div>
    <div class="card pad prompt-editor" role="tabpanel">
      <div class="row"><b>{{ promptField.label }}</b><el-tag size="small" disable-transitions type="info">作用于 {{ promptField.roles }}</el-tag>
        <el-button v-if="defaults[promptField.key] && form[promptField.key]" size="small" text @click="form[promptField.key] = ''">恢复默认</el-button></div>
      <p class="muted fs12">{{ promptField.hint }}</p>
      <template v-if="defaults[promptField.key] && !form[promptField.key]">
        <div class="prompt-default">{{ defaults[promptField.key] }}</div>
        <div><el-button size="small" class="prompt-edit" @click="form[promptField.key] = defaults[promptField.key]">在默认基础上修改</el-button></div>
      </template>
      <el-input v-else v-model="form[promptField.key]" type="textarea" class="prompt-text" maxlength="2000" show-word-limit :aria-label="promptField.label"/>
    </div>
  </div>
  <el-drawer :model-value="!!preview" @update:model-value="(v) => { if (!v) preview = null; }" direction="rtl" size="min(720px, 100%)" append-to-body title="拼装结果（含未保存的改动）">
    <template v-if="preview">
      <el-radio-group v-model="previewTab" size="small" class="drawer-tabs">
        <el-radio-button value="router">router</el-radio-button><el-radio-button value="coding">编码 worker</el-radio-button>
        <el-radio-button value="qa">问答 worker</el-radio-button><el-radio-button value="summary">群总结 worker</el-radio-button>
      </el-radio-group>
      <p class="muted fs12" v-if="previewTab !== 'router'">worker 另有程序生成的部分（目录、身份、本工单信息），随工单不同，这里不显示。</p>
      <pre class="prompt-preview">{{ previewText }}</pre>
    </template>
  </el-drawer>
</template>

<template v-else-if="tabName === 'repos'">
  <p class="desc">只轮询已绑定到工单的 PR（CI 状态和新 Issue 暂不接入）。工单要的仓库本地没有时，从 Gitee 克隆到仓库根目录。</p>
  <el-form label-width="170px" class="form-narrow">
    <el-form-item label="PR 轮询间隔"><dur-input v-model="form.gitee_poll_s" :min="30" :max="3600" aria-label="PR 轮询间隔"/></el-form-item>
    <el-form-item label="仓库根目录"><el-input v-model="form.repos_root" class="mono w360" placeholder="~/repos"/>
      <div class="note">新克隆的仓库放这里；也会扫描它下面一层，认出已经克隆过的仓库</div></el-form-item>
    <el-form-item label="我能访问的仓库"><span>{{ reposText }}</span>
</el-form-item>
  </el-form>
  <div class="repo-filters">
    <el-input v-model="repoQuery" size="small" clearable placeholder="搜索仓库名或说明，空格分隔多个词" class="w360" aria-label="搜索仓库" data-filter><template #prefix><Icon name="search" :size="13"/></template></el-input>
    <el-select v-model="repoNs" size="small" clearable filterable placeholder="全部分类" class="w200" aria-label="按分类筛选">
      <el-option v-for="n in repoNamespaces" :key="n.name" :label="n.name + '（' + n.count + '）'" :value="n.name"/>
    </el-select>
    <el-select v-model="repoLocal" size="small" clearable placeholder="本地有没有" class="w200" aria-label="按本地是否已克隆筛选">
      <el-option label="本地已克隆" value="yes"/><el-option label="本地没有" value="no"/>
    </el-select>
    <span class="muted fs12">{{ repoRows.length }} 个</span>
  </div>
  <div class="tbl" ref="box"><el-table :data="repoPage.rows" :max-height="height"><template #empty><Empty text="没有符合条件的仓库" icon="folder"/></template>
    <el-table-column label="仓库" min-width="200"><template #default="{row}"><a v-if="row.http" :href="row.http.replace(/\.git$/, '')" target="_blank" rel="noopener" class="mono">{{ row.name }}</a><span v-else class="mono">{{ row.name }}</span></template></el-table-column>
    <el-table-column label="分类" width="150"><template #default="{row}"><a class="mono" @click="repoNs = row.category">{{ row.category }}</a></template></el-table-column>
    <el-table-column label="所在组" min-width="180"><template #default="{row}"><div class="mono ell" :title="row.namespace"><bdi>{{ row.namespace }}</bdi></div></template></el-table-column>
    <el-table-column label="说明" min-width="240"><template #default="{row}"><div class="ell" :title="row.desc">{{ row.desc || '—' }}</div></template></el-table-column>
    <el-table-column label="最近活动" width="120"><template #default="{row}">{{ (row.active_at || '').slice(0, 10) || '—' }}</template></el-table-column>
    <el-table-column label="本地目录" min-width="220"><template #default="{row}"><span v-if="row.local" class="mono ell" :title="row.local"><bdi>{{ row.local }}</bdi></span><span v-else class="muted fs12">没有，需要时自动克隆</span></template></el-table-column>
  </el-table></div>
  <div class="footbar"><Pager :total="repoPage.total" :page="repoPage.pg.page" :size="repoPage.pg.size" @change="repoPage.turn"/></div>
</template>

<template v-else-if="tabName === 'history'">
  <p class="desc">每次保存都会留一个版本，可以回滚到任一版本（回滚本身也生成新版本）。</p>
  <div class="tbl" ref="box"><el-table :data="hist.rows" :max-height="height"><template #empty><Empty text="还没有版本" icon="history"/></template>
    <el-table-column label="版本" width="80"><template #default="{row}">v{{ row.version }}</template></el-table-column>
    <el-table-column label="时间" width="140"><template #default="{row}">{{ fmtTime(row.at) }}</template></el-table-column>
    <el-table-column label="说明" prop="note" min-width="200" show-overflow-tooltip/>
    <el-table-column label="" width="100"><template #default="{row}"><el-button v-if="row.version !== data.config.version" size="small" text type="primary" @click="rollback(row.version)">回滚到此</el-button><span v-else class="muted">当前</span></template></el-table-column>
  </el-table></div>
  <div class="footbar"><Pager :total="hist.total" :page="hist.pg.page" :size="hist.pg.size" @change="hist.turn"/></div>
</template>
</section></div>
</div>
<Skeleton v-else kind="form"/>`,
  };

  // 演练场与真实工单共用 router / worker；只有手动分享才发往飞书。
  function loadPracticeSession() { try { return localStorage.getItem("pb-playground-session") || ""; } catch (e) { return ""; } }
  function savePracticeSession(s) { try { if (s) localStorage.setItem("pb-playground-session", s); else localStorage.removeItem("pb-playground-session"); } catch (e) {} }
  // ---- 演练场：在网页上模拟某个群里的对话。左边会话列表，中间仿群聊消息流，右边是这条消息的幕后 ----
  const PG_ROUTE_CLS = { accept: "ok", attach: "ok", ignore: "mute", stop: "mute", unavailable: "bad", evaluating: "run", queued: "run" };
  const PG_PHASE = { running: "处理中", waiting: "等你回答", done: "完成", failed: "失败", stopped: "已停止" };
  const PG_PENDING = { answer: "等你回答", choose_repo: "选仓库", owner_todo: "等你处理", review: "等你审阅", blocked: "受阻", failed: "失败",
    delivery: "投递失败", stalled: "疑似卡住" };
  const PG_MAX_FILES = 6, PG_MAX_BYTES = 10 * 1024 * 1024;
  function loadPgPanel() { try { return localStorage.getItem("pb-playground-panel") !== "0"; } catch (e) { return true; } }
  const Playground = {
    components: { ChooseRepo, AnswerBox, Cmd, Icon, Empty },
    setup() {
      const session = ref(loadPracticeSession()), sessions = ref([]), data = ref(null);
      const text = ref(""), files = ref([]), sending = ref(false), groups = ref([]), newGroup = ref(""), dragging = ref(false);
      const picked = ref(""), panel = ref(loadPgPanel()), allSteps = reactive({}), error = ref("");
      const share = reactive({ on: null, group: "", busy: false, key: "", status: "" });
      const box = ref(null), picker = ref(null);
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
        session.value = id; savePracticeSession(id); data.value = null; picked.value = ""; text.value = ""; files.value = []; error.value = "";
        share.key = ""; share.status = "";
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
      function paste(e) {
        const list = [...((e.clipboardData && e.clipboardData.files) || [])];
        if (list.length) { e.preventDefault(); addFiles(list); }
      }
      function drop(e) { dragging.value = false; addFiles([...((e.dataTransfer && e.dataTransfer.files) || [])]); }
      function choose(e) { addFiles([...e.target.files]); e.target.value = ""; }
      const canSend = computed(() => !sending.value && (text.value.trim() || files.value.length) && files.value.every(f => f.data)
        && (session.value || newGroup.value));
      async function send() {
        if (!canSend.value) return;
        sending.value = true;
        try {
          const d = await act("playground/send", { session: session.value || null, chat_id: session.value ? undefined : newGroup.value,
            text: text.value, files: files.value.map(f => ({ name: f.name, data: f.data })) });
          session.value = d.session; savePracticeSession(d.session);
          text.value = ""; files.value = []; picked.value = "";
          await load(true); loadSessions();
          if (d.status === "filtered") ElMessage.warning("该群当前关闭接收，消息不会进入处理队列；请在群设置中调整。");
        } catch (e) { /* act 已提示 */ } finally { sending.value = false; }
      }
      async function rename(s) {
        try {
          const { value } = await ElMessageBox.prompt("给这段对话起个名字", "重命名", { inputValue: s.title, confirmButtonText: "保存", cancelButtonText: "取消",
            inputValidator: v => !!(v && v.trim()) && v.trim().length <= 60 || "1 到 60 个字" });
          await act("playground/rename", { session: s.id, title: value }); loadSessions(); if (s.id === session.value) load();
        } catch (e) { /* 取消 */ }
      }
      async function remove(s) {
        if (!(await confirm("从列表里删掉「" + s.title + "」？已经开出的工单不受影响。"))) return;
        try { await act("playground/delete", { session: s.id }); } catch (e) { return; }
        if (s.id === session.value) open("");
        loadSessions();
      }
      async function run(name, body, okText) { try { await act(name, body, okText); } catch (e) { return; } load(); }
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
      function togglePanel() { panel.value = !panel.value; try { localStorage.setItem("pb-playground-panel", panel.value ? "1" : "0"); } catch (e) { /* 不存也能用 */ } }
      const shownSteps = (m) => allSteps[m.id] || m.steps.length <= 3 ? m.steps : m.steps.slice(-3);
      const canShare = (m) => m.role === "assistant" && m.text && m.phase === "done" && (!m.purpose || m.purpose === "result" || m.purpose === "answer");

      let timer, beat = 0;
      onMounted(() => {
        api("playground/groups").then(d => { groups.value = d.groups; }).catch(e => { error.value = "群列表获取失败：" + e.message; });
        loadSessions(); load(true);
        // 有东西在跑时 2 秒一刷，闲着 6 秒一刷；会话列表 12 秒一刷
        timer = setInterval(() => { beat++; if (document.hidden) return; if (busy.value || beat % 3 === 0) load(); if (beat % 6 === 0) loadSessions(); pollShare(); }, 2000);
      });
      onUnmounted(() => clearInterval(timer));
      return { session, sessions, data, messages, text, files, sending, groups, newGroup, dragging, picked, panel, allSteps, error, share, box, picker,
        focus, focusUser, focusTicket, focusSteps, canSend, fileUrl, open, load, send, paste, drop, choose, rename, remove, run, startShare, doShare,
        togglePanel, shownSteps, canShare, copy, mdHtml, fmtTime, fmtDur, ago, WORKER, PG_ROUTE_CLS, PG_PHASE, PG_PENDING };
    },
    template: `
<div class="pg" :class="{'no-panel': !panel}">
  <aside class="pg-list">
    <div class="pg-list-head"><b>对话</b><el-button size="small" type="primary" :disabled="sending" @click="open('')"><Icon name="plus" :size="14"/>新建对话</el-button></div>
    <p class="sub">在网页上模拟某个群里的对话，走真实的 router 和 worker，不会自动发到群里。</p>
    <div class="pg-sessions">
      <Empty v-if="!sessions.length" text="还没有对话" icon="chat"/>
      <div v-for="s in sessions" :key="s.id" class="pg-item" :class="{on: s.id === session}" @click="open(s.id)">
        <div class="t ell">{{ s.title }}</div>
        <div class="m ell">{{ s.chat_name || '未选群' }} · {{ s.count }} 条 · {{ ago(s.last_at) }}</div>
        <span class="ops"><button title="重命名" aria-label="重命名" @click.stop="rename(s)"><Icon name="pencil" :size="12"/></button><button title="删除" aria-label="删除" @click.stop="remove(s)"><Icon name="x" :size="12"/></button></span>
      </div>
    </div>
  </aside>
  <section class="pg-chat card" :class="{dragging}" @dragover.prevent="dragging = true" @dragleave.prevent="dragging = false" @drop.prevent="drop">
    <header class="pg-head">
      <template v-if="session && data"><div class="ell"><b>{{ data.title }}</b><span class="muted"> · 模拟群：{{ data.chat_name || '未选群' }}</span></div></template>
      <template v-else><span>模拟哪个群</span><el-select v-model="newGroup" filterable size="small" placeholder="先选择一个群" class="pg-group"><el-option v-for="g in groups" :key="g.id" :label="g.name" :value="g.id"/></el-select>
        <span class="muted fs12">用这个群的设置和近期群聊上下文</span></template>
      <el-button size="small" text class="pg-panel-btn" :class="{on: panel}" @click="togglePanel" :aria-pressed="panel"><Icon name="panel" :size="15"/>幕后</el-button>
    </header>
    <div class="pg-feed" ref="box" aria-live="polite">
      <div v-if="!messages.length" class="pg-empty"><img src="/static/logo.png" alt="" width="56" height="56"><h2>从一个问题开始</h2>
        <p>像在群里 @ 机器人一样提问或派活，可以粘贴截图、拖文件进来。</p></div>
      <div v-for="m in messages" :key="m.id" class="pg-msg" :class="[m.role, {picked: focus && focus.id === m.id}]" @click="picked = m.id">
        <div class="pg-avatar" v-if="m.role === 'assistant'"><img src="/static/logo.png" alt="person-bot"></div>
        <div class="pg-col">
          <div class="pg-meta">{{ m.role === 'user' ? '你' : 'person-bot' }} · {{ fmtTime(m.at) }}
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
      <div v-for="p in (data && data.pending) || []" :key="p.todo_id || (p.ticket && p.ticket.id) + p.kind" class="pg-pending todo card">
        <div class="top"><el-tag disable-transitions size="small" class="st" type="primary">{{ PG_PENDING[p.kind] || p.kind }}</el-tag>
          <b v-if="p.ticket">#{{ p.ticket.short }} {{ p.ticket.title }}</b><b v-else>#{{ p.short }} {{ p.title }}</b></div>
        <div class="q" v-if="p.kind === 'owner_todo'">{{ p.text }}</div>
        <div class="q" v-else-if="p.ticket && p.ticket.question">{{ p.ticket.question }}
          <div class="muted" v-if="p.kind === 'answer' && p.ticket.recommend">推荐：{{ p.ticket.recommend }}</div></div>
        <div class="q" v-else-if="p.ticket && p.ticket.summary">{{ p.ticket.summary }}
          <div class="muted" v-if="p.kind === 'blocked' && p.ticket.recommend">推荐：{{ p.ticket.recommend }}</div></div>
        <ChooseRepo v-if="p.kind === 'choose_repo'" :p="p" @done="load" class="stack"/>
        <AnswerBox v-if="p.kind === 'answer'" :p="p" @done="load" class="stack"/>
        <div class="row" v-if="p.kind === 'owner_todo'">
          <el-button type="primary" size="small" @click="run('owner-todo-done', {todo_id: p.todo_id, choice: 0}, '已按「' + p.options[0] + '」处理')">{{ p.options[0] }}</el-button>
          <el-button size="small" @click="run('owner-todo-done', {todo_id: p.todo_id, choice: 1}, '已按「' + p.options[1] + '」处理')">{{ p.options[1] }}</el-button></div>
        <div class="row" v-if="p.kind === 'blocked' || p.kind === 'failed' || p.kind === 'delivery' || p.kind === 'stalled'">
          <el-button type="primary" size="small" @click="run('retry', {ticket_id: p.ticket.id}, '已安排重试')"><Icon name="refresh" :size="14"/>重试</el-button></div>
      </div>
    </div>
    <div v-if="share.status" class="pg-status" role="status">{{ share.status }}</div>
    <div v-if="error" class="pg-status bad">{{ error }} <button @click="load()">重试</button></div>
    <footer class="pg-compose">
      <div v-if="files.length" class="pg-attach">
        <span v-for="(f, i) in files" :key="i" class="pg-chip" :class="{img: f.image}"><img v-if="f.url" :src="f.url" alt=""><Icon v-else name="clip" :size="14"/>
          <span class="n ell">{{ f.name }}</span><button title="去掉" aria-label="去掉这个附件" @click="files.splice(i, 1)"><Icon name="x" :size="12"/></button></span></div>
      <el-input v-model="text" type="textarea" :autosize="{minRows: 2, maxRows: 8}" maxlength="12000" :disabled="!session && !newGroup"
        :placeholder="!session && !newGroup ? '先在上面选一个要模拟的群' : '输入消息，Ctrl / ⌘ + Enter 发送；可以粘贴截图或把文件拖进来'"
        @keydown.ctrl.enter.prevent="send" @keydown.meta.enter.prevent="send" @paste="paste"/>
      <div class="pg-compose-row"><input ref="picker" type="file" multiple hidden @change="choose">
        <el-button size="small" :disabled="!session && !newGroup" @click="picker.click()"><Icon name="clip" :size="14"/>图片或文件</el-button>
        <span class="muted fs12">最多 6 个，每个不超过 10 MB</span>
        <el-button type="primary" :loading="sending" :disabled="!canSend" @click="send">发送</el-button></div>
    </footer>
    <div v-if="dragging" class="pg-drop">松开鼠标，把文件加到这条消息里</div>
  </section>
  <aside class="pg-side card" v-if="panel">
    <h3>幕后</h3>
    <div v-if="!focus" class="muted fs12">发一条消息后，这里显示 router 怎么判的、开了哪张工单、worker 走了哪些步骤。点任意一条消息可以切换。</div>
    <template v-else>
      <section v-if="focusUser && focusUser.route"><h4>router 研判</h4>
        <div class="kv"><span>结果</span><b class="pg-route" :class="PG_ROUTE_CLS[focusUser.route.state]">{{ focusUser.route.label }}</b></div>
        <div class="kv" v-if="focusUser.route.seconds != null"><span>耗时</span><b>{{ fmtDur(focusUser.route.seconds) }}</b></div>
        <div class="kv" v-if="focusUser.route.category"><span>分类</span><b>{{ focusUser.route.category }}</b></div>
        <div class="kv" v-if="focusUser.route.reason"><span>理由</span><b>{{ focusUser.route.reason }}</b></div></section>
      <section v-if="focusTicket"><h4>工单</h4>
        <div class="kv"><span>编号</span><b class="mono">{{ focusTicket.short }}</b></div>
        <div class="kv"><span>标题</span><b>{{ focusTicket.title }}</b></div>
        <div class="kv"><span>类型</span><b>{{ WORKER[focusTicket.worker] }}</b></div>
        <div class="kv"><span>CLI</span><b>{{ focusTicket.cli }}<template v-if="focusTicket.model"> · {{ focusTicket.model }}</template></b></div>
        <div class="kv" v-if="focusTicket.directory"><span>目录</span><b class="mono brk">{{ focusTicket.directory }}</b></div>
        <div class="kv"><span>状态</span><b>{{ focusTicket.stage_label }}<template v-if="focusTicket.worker_s"> · 已用 {{ fmtDur(focusTicket.worker_s) }}</template></b></div>
        <Cmd v-if="focusTicket.attach" :text="focusTicket.attach"/></section>
      <section v-if="focusSteps.length"><h4>worker 的步骤 <span class="muted">{{ focusSteps.length }}</span></h4>
        <ol class="pg-timeline"><li v-for="(st, i) in focusSteps" :key="i">{{ st }}</li></ol></section>
      <div v-if="focusUser && !focusUser.route && !focusTicket" class="muted fs12">这条消息还没有研判记录。</div>
    </template>
  </aside>
  <el-dialog :model-value="!!share.on" title="发送回答到群" width="440px" @close="share.on = null">
    <p class="muted">选择接收这条回答的群。发送后将进入消息队列。</p>
    <el-select v-model="share.group" filterable placeholder="选择群聊" class="w100"><el-option v-for="g in groups" :key="g.id" :label="g.name" :value="g.id"/></el-select>
    <template #footer><el-button @click="share.on = null">取消</el-button><el-button type="primary" :loading="share.busy" :disabled="!share.group" @click="doShare">发送</el-button></template>
  </el-dialog>
</div>`,
  };

  // ---- 外壳与路由 ----

  // [路由, 名称, 图标, g 之后的跳转键]
  const PAGES = [["home", "待处理", "inbox", "h"], ["playground", "演练场", "flask", "p"], ["tickets", "工单", "ticket", "t"],
    ["conversations", "对话摘要", "chat", "c"], ["stats", "统计", "chart", "s"], ["config", "配置", "sliders", "o"]];
  const PAGE_ALIAS = { home: "home inbox todo", playground: "playground chat", tickets: "tickets", conversations: "conversations summary",
    stats: "stats", config: "config settings" };
  const TAB_ICON = { whitelist: "users", groups: "chat", messages: "text", agents: "cpu", prompts: "pencil", runtime: "pulse",
    dirs: "folder", repos: "folder", envs: "server", history: "history" };
  const SHORTCUTS = [
    ["全局", [[["mod", "K"], "打开命令面板：搜索页面、配置、动作和工单"], [["mod", "B"], "折叠或展开侧栏"], [["?"], "查看这份快捷键"],
      [["/"], "聚焦当前页的搜索框（没有就打开命令面板）"], [["Esc"], "关闭面板、抽屉和对话框"]]],
    ["跳转（先按 G，再按字母）", PAGES.map(([, label, , key]) => [["G", key.toUpperCase()], label])],
    ["输入", [[["mod", "Enter"], "发送回答 / 演练场消息"]]],
  ];

  // ---- 命令面板：搜索跳转各页面与配置子页、常用动作、最近工单。上下键选择，回车执行，Esc 关闭 ----
  const Palette = {
    components: { Icon },
    props: ["open", "commands", "mod"],
    emits: ["close", "ticket"],
    setup(props, { emit }) {
      const q = ref(""), at = ref(0), input = ref(null), list = ref(null), tickets = ref([]);
      let seq = 0, timer, back = null;
      // 工单：打开时取最近几张，输入后按标题 / 工单号搜（都是工单页已有的查询）
      async function loadTickets(search) {
        const mine = ++seq;
        try {
          const d = await api("tickets", { search, page: 1, size: search ? 6 : 5 });
          if (mine === seq) tickets.value = d.rows || [];
        } catch (e) { if (mine === seq) tickets.value = []; }
      }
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
        if (tickets.value.length) out.push({ name: text ? "工单" : "最近工单", items: tickets.value.map((t) => ({ id: "ticket/" + t.id, icon: "ticket",
          label: "#" + t.short + " " + t.title, hint: t.stage === "ended" ? "已结束" : t.stage_label, ticket: t.short })) });
        let n = 0;
        for (const g of out) for (const it of g.items) it.n = n++;
        return out;
      });
      const flat = computed(() => groups.value.flatMap((g) => g.items));
      watch(q, (v) => {
        at.value = 0; seq++; tickets.value = [];   // 换了关键词：上一次搜到的工单先撤掉，免得对不上
        clearTimeout(timer); timer = setTimeout(() => loadTickets(v.trim()), v.trim() ? 220 : 0);
      });
      watch(() => props.open, async (on) => {
        clearTimeout(timer);
        if (!on) { seq++; if (back && back.focus) back.focus(); back = null; return; }
        back = document.activeElement;
        q.value = ""; at.value = 0; loadTickets("");
        await nextTick();
        if (input.value) input.value.focus();
      });
      onUnmounted(() => { clearTimeout(timer); seq++; });
      function run(it) {
        emit("close");
        if (it.ticket) emit("ticket", it.ticket); else if (it.run) it.run();
      }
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

  const App = {
    components: { Home, Playground, Tickets, Conversations, Stats, Config, Palette, Icon },
    setup() {
      // 兼容旧的消息队列书签，统一落到首页。
      const readRoute = () => {
        const r = location.hash.slice(1) || "home";
        if (r.split("/")[0] !== "queue") return r;
        history.replaceState(null, "", "#home");
        return "home";
      };
      const route = ref(readRoute());
      // 切页用 View Transitions 过渡（浏览器不支持或要求减少动态效果时直接切）。
      // 过渡回调是异步执行的：比较和赋值都认「目标路由」，连续前进后退时页面才不会落在中间某一页
      let target = route.value;
      const onHashChange = () => {
        const next = readRoute();
        if (next === target) return;
        target = next;
        if (document.startViewTransition && !reduceMotion()) document.startViewTransition(() => { route.value = target; return nextTick(); });
        else route.value = next;
      };
      window.addEventListener("hashchange", onHashChange);
      const page = computed(() => route.value.split("/")[0]);
      const tab = computed(() => route.value.split("/")[1]);
      const sub = computed(() => route.value.split("/")[2]);
      const go = (r) => { location.hash = r; };
      const home = ref(null), loading = ref(false), loadError = ref(""), updatedAt = ref(null);
      let seq = 0;
      const loadHome = async () => {
        const mine = ++seq;
        loading.value = true;
        try {
          const [summary, queue] = await Promise.all([api("home"), api("queue")]);
          if (mine !== seq) return;
          // 服务更新了页面脚本：开着的标签页自己刷新一次，否则旧脚本不认识新的卡片类型（会显示成空白卡片）
          if (summary.build && window.__pbBuild && summary.build !== window.__pbBuild) { location.reload(); return; }
          window.__pbBuild = window.__pbBuild || summary.build;
          home.value = { ...summary, queue };
          updatedAt.value = Date.now() / 1000;
          loadError.value = "";
        } catch (e) {
          if (mine === seq) loadError.value = "刷新失败：" + e.message + (home.value ? "。当前显示上次数据。" : "。请重试。");
        } finally { if (mine === seq) loading.value = false; }
      };
      // 「刷新」按钮只在手动点的时候转圈：后台每 10 秒的轮询也让它转，按钮会跟着一闪一闪地变宽
      const refreshing = ref(false);
      const refresh = async () => { refreshing.value = true; try { await loadHome(); } finally { refreshing.value = false; } };

      // ---- 顶栏：面包屑、全局状态 ----
      const crumbs = computed(() => {
        const found = PAGES.find(([k]) => k === page.value);
        const out = [found ? found[1] : "待处理"];
        if (page.value === "config") {
          const t = TAB_ALIAS[tab.value] || tab.value, hit = CONFIG_TABS.find((x) => x[0] === t) || CONFIG_TABS[0];
          out.push(TAB_GROUP[hit[0]], hit[1]);
        }
        return out;
      });
      const pageIcon = computed(() => (PAGES.find(([k]) => k === page.value) || PAGES[0])[2]);
      const health = computed(() => {
        const h = home.value && home.value.health;
        if (!h) return null;
        return h.state === "ok" ? { cls: "ok", text: "运行正常" } : h.state === "paused" ? { cls: "warn", text: "已暂停处理" }
          : { cls: "bad", text: h.reasons.length > 1 ? h.reasons.length + " 项异常" : h.reasons[0] || "运行异常", reasons: h.reasons };
      });
      const mac = typeof navigator !== "undefined" && /Mac|iPhone|iPad/.test(navigator.platform || "");
      const mod = mac ? "⌘" : "Ctrl";
      const keyText = (k) => (k === "mod" ? mod : k);

      // ---- 侧栏折叠、主题 ----
      const collapsed = ref(loadSide());
      const toggleSide = () => { collapsed.value = !collapsed.value; saveSide(collapsed.value); };
      const themeIcon = computed(() => THEMES.find(([k]) => k === theme.value)[2]);
      const themeLabel = computed(() => THEMES.find(([k]) => k === theme.value)[1]);
      const cycleTheme = () => { const i = THEMES.findIndex(([k]) => k === theme.value); setTheme(THEMES[(i + 1) % THEMES.length][0]); };

      // ---- 命令面板与快捷键 ----
      const palette = ref(false), help = ref(false);
      const commands = computed(() => {
        const paused = !!(home.value && home.value.queue && home.value.queue.paused);
        return [
          ...PAGES.map(([k, label, icon, key]) => ({ id: "go/" + k, group: "页面", label, icon, kw: PAGE_ALIAS[k], keys: ["G", key.toUpperCase()], run: () => go(k) })),
          ...CONFIG_GROUPS.flatMap(([group, , tabs]) => tabs.map(([k, label]) => ({ id: "cfg/" + k, group: "配置", label: label, hint: "配置 · " + group,
            icon: TAB_ICON[k] || "sliders", kw: "配置 " + group + " " + k + " config", run: () => go("config/" + k) }))),
          { id: "do/refresh", group: "动作", label: "刷新首页数据", icon: "refresh", kw: "refresh reload 刷新", run: refresh },
          { id: "do/pause", group: "动作", label: paused ? "恢复处理" : "暂停处理…", hint: paused ? "当前已暂停" : "需要确认", icon: paused ? "play" : "pause",
            kw: "pause resume 暂停 恢复", run: async () => { try { if (await setPaused(!paused)) loadHome(); } catch (e) { /* act 已提示 */ } } },
          ...THEMES.map(([k, label, icon]) => ({ id: "theme/" + k, group: "动作", label: "主题：" + label, hint: theme.value === k ? "当前" : "", icon,
            kw: "theme 主题 外观 " + k, run: () => setTheme(k) })),
          { id: "do/side", group: "动作", label: collapsed.value ? "展开侧栏" : "折叠侧栏", icon: "sidebar", kw: "sidebar 侧栏 导航", keys: ["mod", "B"], run: toggleSide },
          { id: "do/csv", group: "动作", label: "导出统计 CSV（近 30 天）", icon: "download", kw: "export csv 导出 下载", run: exportCsv },
          { id: "do/help", group: "动作", label: "键盘快捷键", icon: "keyboard", kw: "shortcuts help 帮助 快捷键", keys: ["?"], run: () => { help.value = true; } },
        ];
      });
      const openTicket = (short) => { ticketJump.value = short; go("tickets"); };
      // 与统计页的「导出 CSV」同一个文件名；用带 download 的链接，免得浏览器把 CSV 在当前页打开
      function exportCsv() {
        const a = document.createElement("a");
        a.href = "/api/stats.csv?days=30"; a.download = "person-bot-stats.csv";
        document.body.appendChild(a); a.click(); a.remove();
      }
      let gTimer = 0, gArmed = false;
      const typing = (el) => !!el && (/^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName) || el.isContentEditable);
      const overlayOpen = () => !!document.querySelector(".el-overlay:not([style*='display: none']), .el-message-box");
      function focusFilter() {
        const hit = document.querySelector(".main [data-filter]");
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
          if (palette.value) palette.value = false; else if (!overlayOpen()) palette.value = true;
          return;
        }
        // 面板开着但焦点跑到了面板外：至少 Esc 还能关
        if (palette.value && e.key === "Escape" && !(e.target.closest && e.target.closest(".pal-mask"))) { palette.value = false; return; }
        if (hot && k === "b" && !typing(e.target)) { e.preventDefault(); toggleSide(); return; }
        // 单键快捷键：正在输入、命令面板或任何抽屉 / 对话框开着时不触发
        if (cmd || e.altKey || palette.value || typing(e.target) || overlayOpen()) { gArmed = false; return; }
        if (gArmed) {
          gArmed = false; clearTimeout(gTimer);
          const hit = PAGES.find(([, , , key]) => key === k);
          if (hit) { e.preventDefault(); go(hit[0]); }
          return;
        }
        if (e.key === "g") { gArmed = true; clearTimeout(gTimer); gTimer = setTimeout(() => { gArmed = false; }, 1200); }
        else if (e.key === "?") { e.preventDefault(); help.value = true; }
        else if (e.key === "/") { e.preventDefault(); focusFilter(); }
      }

      // 首页与队列一起刷新；离开首页停止轮询，写操作后同步刷新两部分。
      let timer;
      onMounted(() => {
        loadHome();
        timer = setInterval(() => { if (!loading.value && page.value === "home") loadHome(); }, 10000);
        document.addEventListener("keydown", onKey);
      });
      onUnmounted(() => {
        clearInterval(timer); clearTimeout(gTimer); seq++;
        window.removeEventListener("hashchange", onHashChange); document.removeEventListener("keydown", onKey);
      });
      watch(page, () => loadHome());
      return { PAGES, SHORTCUTS, page, tab, sub, go, home, loadHome, refresh, refreshing, loading, loadError, updatedAt, THEMES, theme, setTheme, fmtTime,
        crumbs, pageIcon, health, mod, keyText, collapsed, toggleSide, themeIcon, themeLabel, cycleTheme, palette, help, commands, openTicket };
    },
    template: `
<div class="shell" :class="{collapsed}">
  <aside class="side" aria-label="主导航">
    <div class="brand"><img class="logo" src="/static/logo.png" alt="" width="28" height="28"><span class="brand-name">person-bot</span>
      <button class="iconbtn side-toggle" :title="(collapsed ? '展开侧栏' : '折叠侧栏') + '（' + mod + 'B）'" :aria-label="collapsed ? '展开侧栏' : '折叠侧栏'" :aria-expanded="!collapsed" @click="toggleSide"><Icon name="sidebar" :size="17"/></button></div>
    <nav class="navs">
      <button v-for="[k, label, icon, key] in PAGES" :key="k" class="nav" :class="{on: page === k}" :title="label + '（G ' + key.toUpperCase() + '）'" :aria-current="page === k ? 'page' : null" @click="go(k)">
        <Icon :name="icon" :size="18"/><span class="nav-label">{{ label }}</span>
        <span v-if="k === 'home' && home && home.pending.length" class="badge">{{ home.pending.length }}</span></button>
    </nav>
    <div class="side-bottom">
      <div class="themeseg" role="group" aria-label="主题"><button v-for="[k, label, icon] in THEMES" :key="k" :class="{on: theme === k}" :title="label" :aria-pressed="theme === k" @click="setTheme(k)"><Icon :name="icon" :size="14"/><span>{{ label }}</span></button></div>
      <div class="foot"><template v-if="home"><span class="dot" :class="health.cls"></span><span class="foot-text" :title="health.reasons ? health.reasons.join(' · ') : null">{{ health.text }} · 规则 v{{ home.policy_version }} · worker {{ home.slots.auto.used }}/{{ home.slots.auto.limit }}</span></template></div>
    </div>
  </aside>
  <div class="stage">
    <header class="topbar">
      <button class="iconbtn side-open" :title="'展开侧栏（' + mod + 'B）'" aria-label="展开侧栏" @click="toggleSide"><Icon name="sidebar" :size="17"/></button>
      <h1 class="crumbs"><Icon :name="pageIcon" :size="16" class="crumb-ic"/><template v-for="(c, i) in crumbs" :key="i"><Icon v-if="i" name="chevron" :size="13" class="crumb-sep"/><span :class="{last: i === crumbs.length - 1}">{{ c }}</span></template></h1>
      <span class="top-gap"></span>
      <span v-if="page === 'home' && updatedAt" class="live" :class="{busy: loading}" title="每 10 秒自动刷新"><i></i>{{ fmtTime(updatedAt) }} 更新</span>
      <button v-if="health && health.reasons" class="pill bad" :title="health.reasons.join(' · ') + '（点开在首页看全）'" @click="go('home')"><i></i><span class="ell">{{ health.text }}</span></button>
      <span v-else-if="health" class="pill" :class="health.cls"><i></i><span class="ell">{{ health.text }}</span></span>
      <button class="searchbtn" aria-haspopup="dialog" :aria-label="'搜索或跳转（' + mod + 'K）'" @click="palette = true"><Icon name="search" :size="15"/><span>搜索或跳转</span><kbd>{{ mod }}K</kbd></button>
      <button class="iconbtn top-theme" :title="'主题：' + themeLabel + '（点一下切换）'" :aria-label="'主题：' + themeLabel" @click="cycleTheme"><Icon :name="themeIcon" :size="17"/></button>
      <button class="iconbtn top-help" title="键盘快捷键（?）" aria-label="键盘快捷键" @click="help = true"><Icon name="keyboard" :size="17"/></button>
    </header>
    <main class="main" :class="{'home-main': page === 'home', 'config-main': page === 'config', 'pg-main': page === 'playground'}">
      <div v-if="loadError" class="refresh-error" role="alert"><span>{{ loadError }}</span><el-button size="small" :loading="loading" @click="loadHome">重试</el-button></div>
      <div v-if="page === 'home' && health && health.reasons" class="health-note" role="status"><Icon name="info" :size="15"/><span>{{ health.reasons.join(' · ') }}</span></div>
      <Home v-if="page === 'home'" :data="home" :loading="refreshing || (loading && !home)" :updated-at="updatedAt" @refresh="refresh" @go="go"/>
      <Playground v-else-if="page === 'playground'"/>
      <Tickets v-else-if="page === 'tickets'"/>
      <Conversations v-else-if="page === 'conversations'"/>
      <Stats v-else-if="page === 'stats'" @go="go"/>
      <Config v-else-if="page === 'config'" :tab="tab" :focus="sub" @tab="(t) => go('config/' + t)"/>
    </main>
  </div>
  <Palette :open="palette" :commands="commands" :mod="mod" @close="palette = false" @ticket="openTicket"/>
  <el-dialog v-model="help" title="键盘快捷键" width="min(520px, 92vw)" append-to-body class="keys-dialog">
    <section v-for="[group, rows] in SHORTCUTS" :key="group" class="keys-group"><h4>{{ group }}</h4>
      <div v-for="([keys, text], i) in rows" :key="i" class="keys-row"><span>{{ text }}</span><span class="keys"><kbd v-for="k in keys" :key="k">{{ keyText(k) }}</kbd></span></div>
    </section>
  </el-dialog>
</div>`,
  };

  createApp(App).use(ElementPlus, { locale: window.ElementPlusLocaleZhCn }).mount("#app");
})();
