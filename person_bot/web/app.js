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

if (typeof module !== "undefined") module.exports = { fmtDur, fmtPct, durUnit, durUnits, mdHtml };

if (typeof window !== "undefined" && window.Vue) (function () {
  const { createApp, reactive, ref, computed, onMounted, onUnmounted, watch, nextTick } = Vue;
  const { ElMessage, ElMessageBox } = ElementPlus;
  const TOKEN = document.querySelector('meta[name="admin-token"]').content;

  // 主题三档：auto 跟随系统，light / dark 固定；默认 light。选择存 localStorage（读写都可能抛错，吞掉）
  const THEMES = [["auto", "跟随系统"], ["light", "浅色"], ["dark", "深色"]];
  const mq = window.matchMedia("(prefers-color-scheme: dark)");
  function loadTheme() {
    try { const t = localStorage.getItem("pb-theme"); return THEMES.some(([k]) => k === t) ? t : "light"; }
    catch (e) { return "light"; }
  }
  function saveTheme(t) { try { localStorage.setItem("pb-theme", t); } catch (e) { /* 不存也能用 */ } }
  const theme = Vue.ref(loadTheme());
  const applyDark = () => document.documentElement.classList.toggle("dark", theme.value === "dark" || (theme.value === "auto" && mq.matches));
  function setTheme(t) { theme.value = t; saveTheme(t); applyDark(); }
  applyDark(); mq.addEventListener("change", applyDark);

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

  const Cmd = {
    props: ["text"],
    methods: { copy },
    template: `<span class="cmd" v-if="text"><code :title="text">{{ text }}</code><button @click="copy(text)">复制</button></span>`,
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

  // ---- 首页运行队列：与待处理共用刷新周期，明细按阶段展开 ----
  const QueueStatus = {
    components: { Cmd },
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
        try {
          if (on && !(await confirm("暂停后不再派工、研判、投递和回话，消息照常接收。确认暂停？"))) return;
          await act("pause", { on }, on ? "已暂停处理" : "已恢复处理");
          emit("refresh");
        } catch (e) { ElMessage.error("更新暂停状态失败，请刷新后重试"); }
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
<section class="card queue-panel" aria-label="消息队列运行情况">
  <div class="queue-head">
    <h2>运行队列</h2>
    <el-tag disable-transitions size="small" :type="data.router.alive === true ? 'success' : data.router.alive === false ? 'danger' : 'info'">研判服务{{ data.router.alive === true ? '在线' : data.router.alive === false ? '离线' : '状态未知' }}</el-tag>
    <span v-if="data.router.relay_pending" class="queue-warning">{{ data.router.relay_pending }} 条消息待送达研判服务</span>
    <div class="queue-control"><span>{{ data.paused ? '已暂停处理' : '暂停处理' }}</span><el-switch :model-value="data.paused" :loading="pausing" :disabled="pausing" @change="pause" aria-label="暂停处理" class="warn-switch"/></div>
  </div>
  <p v-if="data.paused" class="queue-notice">已暂停派工、研判、投递和回话，消息仍会接收。关闭暂停后恢复处理。</p>
  <div class="queue-stages">
    <button v-for="(s, i) in stages" :key="s.key" class="queue-stage" :class="{selected: selected === s.key, active: s.count > 0, warning: s.warning}" aria-haspopup="dialog" @click="selected = s.key">
      <span class="stage-label"><span class="stage-order">{{ i + 1 }}</span>{{ s.label }}<span class="stage-chevron">›</span></span>
      <span class="stage-value">{{ s.count }}<small>{{ s.unit }}</small></span>
      <span class="stage-hint">{{ s.warning ? '存在失败重试 · 点击查看' : s.hint }}</span>
    </button>
  </div>
  <el-drawer v-model="drawerOpen" direction="rtl" :size="drawerSize" append-to-body class="queue-drawer" :title="(current.label || '') + '明细'">
    <el-radio-group v-model="selected" size="small" class="drawer-tabs" aria-label="切换阶段">
      <el-radio-button v-for="t in tabs" :key="t.key" :value="t.key">{{ t.label }} <span :class="{'queue-warning': t.warning}">{{ t.count }}</span></el-radio-button>
    </el-radio-group>
    <template v-if="selected === 'router'">
      <div class="router-info"><span class="muted">启动于 {{ fmtTime(data.router.started_at) }} · 重启 {{ data.router.restarts }} 次</span><Cmd :text="data.router.attach"/>
        <div v-if="!data.router.problems.length" class="queue-empty">没有异常记录</div>
        <div v-for="(p, i) in data.router.problems" :key="i" class="note">{{ fmtTime(p.at) }} {{ p.reason }}</div></div>
    </template>
    <template v-else-if="selected === 'working'">
      <div class="row"><span>当前 {{ counts.working || 0 }} 张工单执行中，{{ counts.queued || 0 }} 张排队，{{ counts.idle || 0 }} 张等待后续消息。</span><el-button size="small" @click="$emit('go', 'tickets')">查看工单</el-button></div>
    </template>
    <template v-else>
      <div v-if="!data[selected].length" class="queue-empty">当前没有{{ stages.find(s => s.key === selected).label }}的消息</div>
      <div class="queue-items" v-else>
        <template v-if="selected === 'waiting'"><div class="queue-item" v-for="w in data.waiting" :key="w.thread"><b>{{ w.where }}</b><span>{{ w.count }} 条 · 等了 {{ fmtDur(now - w.since) }}{{ w.blocked_by_eval ? ' · 等上一批研判结束' : '' }}</span></div></template>
        <template v-else-if="selected === 'evaluating'"><div class="queue-item" v-for="e in data.evaluating" :key="e.eval_id"><b>{{ e.where }}</b><span>{{ e.count }} 条 · 已 {{ fmtDur(now - e.started_at) }}{{ e.delivered_at ? '' : ' · 未送达研判服务' }}</span></div></template>
        <template v-else-if="selected === 'deliveries'"><div class="queue-item" v-for="d in data.deliveries" :key="d.key"><b>{{ d.ticket }}</b><span :class="{'queue-warning': d.error}">重试 {{ d.attempts }} 次{{ d.error ? ' · ' + d.error : '' }}</span></div></template>
        <template v-else-if="selected === 'outbox'"><div class="queue-item" v-for="o in data.outbox" :key="o.key"><b>{{ o.purpose }} → {{ o.channel }}</b><span :class="{'queue-warning': o.failures}">{{ o.failures ? '失败 ' + o.failures + ' 次 · ' + o.error : '等待发送' }}</span></div></template>
      </div>
    </template>
  </el-drawer>
  <div class="queue-foot">
    <div class="queue-capacity"><span class="muted">执行槽位</span><span v-for="s in slots" :key="s.key" class="slot-pool" :title="s.label + '：' + s.used + ' 个回合在跑，上限 ' + s.limit + (s.used > s.limit ? '（借用了空闲的自动化槽位）' : '')">{{ s.label }}
      <span class="slot-cells" role="img" :aria-label="s.label + ' ' + s.used + ' / ' + s.limit"><i v-for="n in s.cells" :key="n" class="slot" :class="{on: n <= s.used, over: n > s.limit}"></i></span>
      <b>{{ s.used }} / {{ s.limit }}</b></span><el-button size="small" text @click="$emit('go', 'config/runtime')">调整</el-button></div>
    <button class="router-link" aria-haspopup="dialog" @click="selected = 'router'">研判服务详情<span v-if="data.router.problems.length" class="queue-warning"> · {{ data.router.problems.length }} 条异常记录</span> ›</button>
  </div>
</section>`,
  };

  // ---- 待处理（首页） ----
  const Home = {
    components: { Cmd, ChooseRepo, AnswerBox, QueueStatus },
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
      return { pendingTitle, cls, unavailableReason, run, probe, fmtDur, fmtPct, fmtTime, ago, WORKER, CLI_STATUS, candidatesText, emit };
    },
    template: `
<div v-if="data">
  <div class="homehead">
    <div><div class="page-title-row"><h1>待处理</h1><div class="page-actions inline-actions" role="toolbar" aria-label="首页操作"><el-button size="small" :loading="loading" @click="$emit('refresh')">刷新</el-button></div></div>
      <p class="sub">{{ data.pending.length ? data.pending.length + ' 件事等你决定' : '没有等你处理的事' }} · 规则版本 v{{ data.policy_version }}</p></div>
    <div class="row home-refresh"><span class="muted fs12">{{ fmtTime(updatedAt) }} 更新 · 每 10 秒刷新</span>
    <el-tag disable-transitions :type="data.health.state === 'ok' ? 'success' : data.health.state === 'paused' ? 'warning' : 'danger'" round>
      ● {{ data.health.state === 'ok' ? '运行正常' : data.health.reasons.join(' · ') }}</el-tag></div>
  </div>
  <QueueStatus :data="data.queue" :counts="data.counts" :now="data.now" @refresh="$emit('refresh')" @go="(r) => $emit('go', r)"/>
  <div class="home">
    <div class="home-primary">
      <h2 v-if="data.pending.length" class="section-title">需要你处理 <span class="muted">{{ data.pending.length }}</span></h2>
      <div v-if="!data.pending.length" class="card banner home-banner"><span class="okdot"></span><div><div class="t">没有等你处理的事</div>
        <div class="s">{{ candidatesText }}</div></div></div>
      <div class="home-work" :class="{'has-pending': data.pending.length}">
      <template v-if="!data.pending.length">
        <div class="card pad done">
          <h3>最近 48 小时完成 <a @click="emit('go', 'tickets')">全部工单 ›</a></h3>
          <div v-if="!data.recent_done.length" class="muted">最近 48 小时没有完成的工单</div>
          <div v-for="r in data.recent_done" :key="r.id" class="drow">
            <span class="wtag" :class="'w-' + r.worker">{{ WORKER[r.worker] }}</span>
            <div class="r1"><div class="ell">{{ r.title }}<template v-if="r.result"> · {{ r.result }}</template></div>
              <div class="m ell">{{ r.who }} · {{ r.where }} · 耗时 {{ fmtDur(r.worker_s) }}</div></div>
            <span class="time">{{ r.when }}</span></div>
        </div>
      </template>
      <div v-for="p in data.pending" :key="p.todo_id || p.msg_id || (p.ticket && p.ticket.id) || p.decision_id || p.key" class="todo" :class="cls(p)">
        <div class="top">
          <el-tag disable-transitions size="small" :type="cls(p) === 'bad' ? 'danger' : cls(p) === 'warn' ? 'warning' : cls(p) === 'info' ? 'info' : 'primary'">{{ pendingTitle(p) }}</el-tag>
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
        <div class="q" v-else-if="p.kind === 'answer' || p.kind === 'choose_repo'">{{ p.ticket.question }}</div>
        <div class="q" v-else-if="p.kind === 'review'">PR：<span class="mono">{{ p.ticket.prs.join('、') }}</span>
          <div class="muted" v-if="p.ticket.summary">{{ p.ticket.summary }}</div></div>
        <div class="q" v-else-if="p.ticket && p.ticket.summary">{{ p.ticket.summary }}</div>
        <div class="q mono" v-else-if="p.kind === 'outbox'">{{ p.error }}</div>
        <div class="q" v-else-if="p.kind === 'unavailable'">原因：{{ unavailableReason(p.reason) }}</div>
        <ChooseRepo v-if="p.kind === 'choose_repo'" :p="p" @done="$emit('refresh')" class="stack"/>
        <AnswerBox v-if="p.kind === 'answer'" :p="p" @done="$emit('refresh')" class="stack"/>
        <div class="row">
          <template v-if="p.kind === 'review'">
            <el-button type="primary" size="small" tag="a" :href="p.ticket.prs[0]" target="_blank">↗ 打开 PR</el-button>
            <el-button size="small" @click="run('end', {ticket_id: p.ticket.id}, '已结束', '确认结束这张工单？')">✓ 结束工单</el-button>
          </template>
          <template v-if="p.kind === 'blocked' || p.kind === 'failed' || p.kind === 'delivery' || p.kind === 'stalled'">
            <el-button type="primary" size="small" @click="run('retry', {ticket_id: p.ticket.id}, '已安排重试')">↻ 重试</el-button>
          </template>
          <Cmd v-if="p.ticket && p.ticket.attach" :text="p.ticket.attach" />
          <el-button v-if="p.ticket && p.ticket.id" size="small" text @click="run('stop', {ticket_id: p.ticket.id}, '已停止', '停止后这张工单不再接收消息，确认？')">停止</el-button>
          <template v-if="p.kind === 'unavailable'">
            <el-button type="primary" size="small" @click="run('requeue', {trigger_ids: p.trigger_ids, decision_id: p.decision_id}, '已重新排队研判')">↻ 重新研判</el-button>
            <el-button size="small" text @click="run('dismiss', {decision_id: p.decision_id}, '已忽略')">忽略</el-button>
          </template>
          <template v-if="p.kind === 'owner_todo'">
            <el-button type="primary" size="small" @click="run('owner-todo-done', {todo_id: p.todo_id, choice: 0}, '已按「' + p.options[0] + '」处理')">{{ p.options[0] }}</el-button>
            <el-button size="small" @click="run('owner-todo-done', {todo_id: p.todo_id, choice: 1}, '已按「' + p.options[1] + '」处理')">{{ p.options[1] }}</el-button>
          </template>
          <template v-if="p.kind === 'relay'">
            <el-button type="primary" size="small" @click="run('relay-retry', {msg_id: p.msg_id}, '已重新送给 router')">↻ 重新送给 router</el-button>
            <el-button size="small" text @click="run('relay-dismiss', {msg_id: p.msg_id}, '已忽略')">忽略</el-button>
          </template>
          <template v-if="p.kind === 'outbox'">
            <el-button type="primary" size="small" @click="run('outbox-retry', {key: p.key}, '已安排重发')">↻ 重试</el-button>
            <el-button size="small" text @click="run('outbox-drop', {key: p.key}, '已丢弃', '丢弃后这条回复不再发送，确认？')">丢弃</el-button>
          </template>
        </div>
      </div>
      </div>
      <div class="mini home-stats"><h3>今日概览 <a @click="$emit('go','stats')">统计 ›</a></h3>
        <div class="home-stats-body"><div class="k2"><div><div class="n">{{ data.today.tickets }}</div><div class="l">工单</div></div>
          <div><div class="n">{{ fmtPct(data.week.success_rate) }}</div><div class="l">7 天成功率</div></div></div>
        <table class="dur"><tr><th class="muted">近 7 天耗时</th><th class="muted">平均</th><th class="muted">P95</th></tr>
          <tr><td>router</td><td><b>{{ fmtDur(data.week.router_avg) }}</b></td><td><b>{{ fmtDur(data.week.router_p95) }}</b></td></tr>
          <tr><td>worker</td><td><b>{{ fmtDur(data.week.worker_avg) }}</b></td><td><b>{{ fmtDur(data.week.worker_p95) }}</b></td></tr></table></div>
      </div>
    </div>
    <div class="home-aside">
      <div class="mini"><h3>最近事件 <span class="muted fs12">最近 {{ data.queue.events.length }} 条</span></h3>
        <div class="events home-events"><div v-for="(e, i) in data.queue.events" :key="i"><time class="muted mono">{{ fmtTime(e.at) }}</time><span>{{ e.result }}<span v-if="e.reason" class="muted"> · {{ e.reason }}</span></span></div>
          <div v-if="!data.queue.events.length" class="queue-empty">还没有事件</div></div>
        <div class="event-note">已忽略 {{ data.queue.duplicates }} 次重复推送</div>
      </div>
      <div class="mini"><h3>本机 CLI <span><span v-if="data.clis.length" class="muted fs12" title="每 30 分钟自动探测，worker 用的 CLI 会真跑一个回合">{{ ago(Math.max(...data.clis.map(c => c.at || 0))) }}</span><el-button size="small" text @click="probe">↻ 探测</el-button><a @click="$emit('go','config/agents')">详情 ›</a></span></h3>
        <div class="clis"><div v-for="c in data.clis" :key="c.name" :class="'s-' + c.status" :title="[c.identity, c.work, c.detail].filter(Boolean).join(' · ')">{{ c.name }}<span class="v">{{ c.status === 'ok' ? (c.version || '').replace(/^[^0-9]*/, '').split(/[ ,]/)[0] : CLI_STATUS[c.status] }}</span></div></div>
      </div>
    </div>
  </div>
</div>
<div v-else-if="loading" class="loading">加载中…</div>`,
  };

  // ---- 翻页列表首屏可见：表格最大高度 = 视口剩下的高度（留出翻页条和底部留白）；行多了在表格内滚动、表头不动。
  // 重算时机：表格出现、每次读完数据、窗口变化、表格上方的筛选行高度变化（ResizeObserver） ----
  const LIST_RESERVE = 92;  // 翻页条 16 + 28，.main 底部留白 48
  function useFillHeight(data) {
    const box = ref(null), head = ref(null), height = ref(480);
    const fit = () => { if (box.value) height.value = Math.max(240, Math.floor(window.innerHeight - box.value.getBoundingClientRect().top - LIST_RESERVE)); };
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
    components: { Pager },
    setup() {
      const q = reactive({ state: "", worker: "", directory: "", search: "" });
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
<div class="listpage"><h1>工单</h1><p class="sub">每个工单 = 一个 tmux 会话 + 一个工作目录 · 每 5 秒自动刷新</p>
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
    <el-input v-model="q.search" placeholder="搜索标题 / 工单号" clearable class="grow"/>
  </div>
  <div v-if="data" class="tbl" ref="box"><el-table :data="data.rows" :max-height="height" stripe empty-text="没有工单">
    <el-table-column label="工单" min-width="150"><template #default="{row}"><div class="ell2" :title="'#' + row.short + ' ' + row.title"><b>#{{ row.short }}</b> {{ row.title }}</div><div class="muted fs12 ell">{{ fmtTime(row.created_at) }} · {{ row.category }}</div></template></el-table-column>
    <el-table-column label="发起" prop="who" width="120" show-overflow-tooltip/>
    <el-table-column label="worker · CLI" width="110"><template #default="{row}"><el-tooltip placement="top"><template #content>接单时的启动设置<br>模型：{{ row.model || '跟随 CLI 默认' }}<br>思考强度：{{ row.effort || '跟随 CLI 默认' }}<br>实际值尚未由 CLI 回报</template><span>{{ WORKER[row.worker] }} · {{ row.cli }}</span></el-tooltip></template></el-table-column>
    <el-table-column label="目录" min-width="130"><template #default="{row}"><div class="mono ell lead" :title="row.directory"><bdi>{{ row.directory || '—' }}</bdi></div><div v-if="row.from_gitee" class="note">来自 Gitee 自动拉取</div></template></el-table-column>
    <el-table-column label="状态" width="96"><template #default="{row}"><el-tag disable-transitions size="small" :type="STAGE_TYPE[row.stage]">{{ row.stage === 'ended' ? (END[row.end_reason] || '已结束') : row.stage_label }}</el-tag></template></el-table-column>
    <el-table-column label="研判 / worker" width="110"><template #default="{row}"><span class="muted">{{ fmtDur(row.router_s) }}</span> / {{ fmtDur(row.worker_s) }}</template></el-table-column>
    <el-table-column label="产出" width="80"><template #default="{row}"><a v-for="p in row.prs" :key="p" :href="p" target="_blank" :title="p" class="mono pr-link ell">{{ p.split('/').slice(-1)[0] ? 'PR !' + p.split('/').slice(-1)[0] : p }}</a><span v-if="!row.prs.length" class="muted">—</span></template></el-table-column>
    <el-table-column label="" width="180" fixed="right"><template #default="{row}"><div class="acts">
      <el-tooltip v-if="row.attach && row.session_alive" :content="'复制 ' + row.attach" placement="top"><el-button size="small" text @click="copy(row.attach)">⧉ attach</el-button></el-tooltip>
      <template v-if="row.stage !== 'ended'">
        <el-button size="small" text type="primary" @click="run('retry', row.id, '已安排重试')">重试</el-button>
        <el-button size="small" text @click="run('stop', row.id, '已停止', '停止后这张工单不再接收消息，确认？')">停止</el-button></template>
      <el-button v-else-if="row.session_alive" size="small" text @click="run('close-session', row.id, '已关闭会话', '关闭这张工单的 tmux 会话？里面的终端内容会丢掉，工单记录和代码改动不受影响。')">关闭会话</el-button>
    </div></template></el-table-column>
  </el-table></div>
  <div v-else class="loading">加载中…</div>
  <div v-if="data" class="footbar"><Pager :total="data.total" :page="pg.page" :size="pg.size" @change="turn"/></div>
</div>`,
  };

  // ---- 对话摘要 ----
  const Conversations = {
    components: { Pager },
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
<div class="listpage"><h1>对话摘要</h1><p class="sub">只存摘要：谁、何时、哪类问题、结果。不显示消息原文。</p>
  <div v-if="data" class="tbl" ref="box"><el-table :data="data.rows" :max-height="height" stripe empty-text="还没有消息">
    <el-table-column label="时间" width="110"><template #default="{row}">{{ fmtTime(row.at) }}</template></el-table-column>
    <el-table-column label="谁" prop="who" width="130"/>
    <el-table-column label="在哪" min-width="160"><template #default="{row}"><a v-if="row.chat" class="group-link" :href="'#config/groups/' + row.chat" title="打开这个群的设置">{{ row.where }}</a><template v-else>{{ row.where }}</template> <span class="muted">· {{ row.how }}</span></template></el-table-column>
    <el-table-column label="问题类型" prop="category" width="120"/>
    <el-table-column label="研判结果" width="120"><template #default="{row}"><el-tag disable-transitions size="small" :type="type(row.result)">{{ row.result }}</el-tag></template></el-table-column>
    <el-table-column label="说明" prop="reason" min-width="140"/>
    <el-table-column label="工单" width="90"><template #default="{row}">{{ row.ticket ? '#' + row.ticket : '—' }}</template></el-table-column>
  </el-table></div>
  <div v-else class="loading">加载中…</div>
  <div v-if="data" class="footbar"><Pager :total="data.total" :page="pg.page" :size="pg.size" @change="turn"/></div>
</div>`,
  };

  // ---- 统计 ----
  const STAT_GROUPS = [["by_worker", "按 worker 类型", "worker 类型"], ["by_cli", "按 CLI", "CLI"], ["by_person", "按人", "发起人"], ["by_directory", "按目录", "目录"]];
  const Stats = {
    components: { Pager },
    setup() {
      const days = ref(7), data = ref(null), group = ref("by_worker");
      const load = async () => { data.value = await api("stats", { days: days.value }); };
      watch(days, load); onMounted(load);
      const max = computed(() => Math.max(1, ...(data.value ? data.value.daily.map((d) => d.tickets) : [1])));
      const list = useLocalPage(() => (data.value ? data.value[group.value] : []));
      watch(group, () => list.turn(1, list.pg.size));
      const { box, height } = useFillHeight(computed(() => [data.value, group.value]));
      return { days, data, group, max, list, box, height, STAT_GROUPS, fmtDur, fmtPct, WORKER };
    },
    template: `
<div><div class="homehead"><div><h1>统计</h1><p class="sub">按结束时间统计；成功＝已完成或 PR 已合并</p></div></div>
  <div class="page-actions" role="toolbar" aria-label="统计操作">
    <el-button size="small" tag="a" :href="'/api/stats.csv?days=' + days" download="person-bot-stats.csv">↓ 导出 CSV</el-button>
    <el-radio-group v-model="days" size="small"><el-radio-button :value="7">7 天</el-radio-button><el-radio-button :value="30">30 天</el-radio-button><el-radio-button :value="90">90 天</el-radio-button></el-radio-group>
  </div>
  <template v-if="data">
  <div class="grid4">
    <div class="card pad"><div class="n">{{ data.kpi.tickets }}</div><div class="l">工单</div></div>
    <div class="card pad"><div class="n">{{ fmtPct(data.kpi.success_rate) }}</div><div class="l">成功率</div></div>
    <div class="card pad"><div class="n">{{ fmtDur(data.kpi.router_avg) }} / {{ fmtDur(data.kpi.router_p95) }}</div><div class="l">研判耗时 平均 / P95</div></div>
    <div class="card pad"><div class="n">{{ fmtDur(data.kpi.worker_avg) }} / {{ fmtDur(data.kpi.worker_p95) }}</div><div class="l">worker 耗时 平均 / P95</div></div>
  </div>
  <div class="card pad mt16"><h3>每日工单</h3><div class="bars short"><div v-for="d in data.daily" :key="d.day" :style="{height: (d.tickets / max * 100) + '%'}" :title="d.day + '：' + d.tickets"></div></div>
    <div class="axis"><span v-for="(d, i) in data.daily" :key="d.day">{{ data.daily.length <= 30 || i % 7 === 0 ? d.day : '' }}</span></div></div>
  <el-tabs v-model="group" class="mt16"><el-tab-pane v-for="[k, label] in STAT_GROUPS" :key="k" :label="label" :name="k"/></el-tabs>
  <div class="tbl" ref="box"><el-table :data="list.rows" :max-height="height" stripe empty-text="这段时间没有工单">
    <el-table-column :label="STAT_GROUPS.find((g) => g[0] === group)[2]" min-width="200"><template #default="{row}"><span :class="group === 'by_directory' ? 'mono' : ''">{{ group === 'by_worker' ? (WORKER[row.key] || row.key) : row.key }}</span></template></el-table-column>
    <el-table-column label="工单" prop="tickets" width="100"/>
    <el-table-column label="成功率" width="120"><template #default="{row}">{{ fmtPct(row.success_rate) }}</template></el-table-column>
    <el-table-column label="worker 平均耗时" width="160"><template #default="{row}">{{ fmtDur(row.worker_avg) }}</template></el-table-column>
  </el-table></div>
  <div class="footbar"><Pager :total="list.total" :page="list.pg.page" :size="list.pg.size" @change="list.turn"/></div>
  </template>
  <div v-else class="loading">加载中…</div>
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
    components: { Pager, DurInput },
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
        const ok = clis.value.filter(c => names.includes(c.name) && c.status === "ok" && c.latency_s != null && now - (c.at || 0) <= 3600);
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
<div v-if="form" class="config-page"><h1>配置</h1><p class="sub">当前规则版本 v{{ data.config.version }} · 保存后按各项说明生效</p>
<div class="cfg-layout">
<nav class="cfg-nav" aria-label="配置分类">
  <div v-for="[group, gdesc, tabs] in CONFIG_GROUPS" :key="group" class="cfg-nav-group">
    <div class="cfg-nav-title">{{ group }}</div><div class="cfg-nav-desc">{{ gdesc }}</div>
    <a v-for="[k, label] in tabs" :key="k" :href="'#config/' + k" :class="{active: tabName === k}" :aria-current="tabName === k ? 'page' : null">{{ label }}</a></div>
</nav>
<section class="cfg-body">
<h2 class="cfg-title"><span class="cfg-crumb">{{ TAB_GROUP[tabName] }} ›</span> {{ tabLabel }}</h2>
<div v-if="tabName !== 'history'" class="page-actions config-actions" role="toolbar" aria-label="配置操作">
  <el-button v-if="saveTab" size="small" type="primary" @click="saveTab">保存</el-button>
  <el-button v-if="tabName === 'whitelist'" size="small" @click="addPerson">+ 添加</el-button>
  <el-button v-if="tabName === 'dirs'" size="small" @click="addDir">+ 添加</el-button>
  <el-button v-if="tabName === 'envs'" size="small" @click="addEnv">+ 添加</el-button>
  <el-button v-if="tabName === 'dirs'" size="small" @click="checkDirs">检测目录</el-button>
  <el-button v-if="tabName === 'agents'" size="small" @click="refreshRuntime">刷新状态</el-button>
  <el-button v-if="tabName === 'agents'" size="small" :loading="probing" @click="probe(null)">↻ 探测本机 CLI</el-button>
  <el-button v-if="tabName === 'agents'" size="small" :type="repairWaiting ? 'warning' : ''" @click="repairDrawer = true; loadRepairs()">修复记录{{ repairWaiting ? "（" + repairWaiting + " 条待确认）" : "" }}</el-button>
  <el-button v-if="tabName === 'repos'" size="small" :loading="refreshing" @click="refreshRepos">↻ 重新拉取仓库</el-button>
  <el-button v-if="tabName === 'prompts'" size="small" @click="showPreview">查看拼装结果</el-button>
  <template v-if="tabName === 'groups'">
    <el-input v-model="groupQuery" size="small" clearable placeholder="按群名搜索" class="w200" aria-label="按群名搜索"/>
    <span class="muted fs12">{{ reconcileText }}</span>
    <el-button size="small" :loading="reconciling" @click="reconcileNow">↻ 立即对账</el-button>
  </template>
</div>

<template v-if="tabName === 'whitelist'">
  <p class="desc">输入姓名后从候选中选择，飞书 ID 和 Gitee 账号自动带入。当前可查询机器人所在群的成员；同名按域账号区分。</p>
  <div class="tbl" ref="box"><el-table :data="wl.rows" :max-height="height" empty-text="还没有人">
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
  <div class="tbl" ref="box"><el-table :data="dirs.rows" :max-height="height" empty-text="还没有目录">
    <el-table-column label="目录" min-width="240"><template #default="{row}"><el-input v-model="row.path" size="small" placeholder="/Users/…/目录" class="mono"/>
      <div v-if="checks[row.path]" class="note" :class="checks[row.path].ok ? 'ok-text' : 'bad-text'">{{ checkText(checks[row.path]) }}</div></template></el-table-column>
    <el-table-column label="类型" width="96"><template #default="{row}"><el-select v-model="row.kind" size="small"><el-option label="代码" value="code"/><el-option label="文档" value="doc"/></el-select></template></el-table-column>
    <el-table-column width="96"><template #header><el-tooltip content="git 仓库的编码工单开独立 git worktree；关掉则直接在原目录改（同目录串行）" placement="top"><span>worktree ⓘ</span></el-tooltip></template>
      <template #default="{row}"><el-switch v-model="row.worktree" size="small" :disabled="row.kind !== 'code'"/></template></el-table-column>
    <el-table-column label="说明（给 worker）" min-width="300"><template #default="{row}"><el-input v-model="row.description" size="small" type="textarea" :autosize="{minRows: 1, maxRows: 4}" placeholder="这里放的是什么"/></template></el-table-column>
    <el-table-column label="Gitee 仓库" width="150"><template #default="{row}"><el-input v-model="row.gitee_repo" size="small" placeholder="可空，如 team/xxx"/></template></el-table-column>
    <el-table-column label="" width="72" fixed="right"><template #default="{$index}"><el-button size="small" text @click="form.directories.splice(dirs.offset + $index, 1)">删除</el-button></template></el-table-column>
  </el-table></div>
  <div class="footbar"><Pager :total="dirs.total" :page="dirs.pg.page" :size="dirs.pg.size" @change="dirs.turn"/></div>
</template>

<template v-else-if="tabName === 'envs'">
  <p class="desc">编码、问答 worker 需要看现场时可以登录这些机器，登录命令写进它的提示词；默认只读，重启、改配置、删数据先问你。页面不收密码：没有密钥的在编辑里「配置密钥」。保存后对新工单生效。</p>
  <div class="tbl" ref="box"><el-table :data="envs.rows" :max-height="height" empty-text="还没有环境，点「+ 添加」">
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
  <p class="desc">本机装的 CLI、登录身份，以及 worker 用的 CLI 能不能真跑完一个回合。每 30 分钟自动探测一次，上面的选择都从这里来。探测在临时目录里用临时对话跑，不留会话记录；可以给探测单独指定便宜的模型（改完点右上角保存）。</p>
  <div class="tbl" ref="box"><el-table :data="clis" :max-height="height" empty-text="还没探测过">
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
    <el-table-column label="状态" width="90"><template #default="{row}"><el-tag disable-transitions size="small" :type="row.status === 'ok' ? 'success' : row.status === 'warn' ? 'warning' : 'danger'">{{ row.status === 'ok' ? '正常' : CLI_STATUS[row.status] }}</el-tag></template></el-table-column>
    <el-table-column label="" width="130"><template #default="{row}"><el-button size="small" text @click="probe(row.name)">探测</el-button><el-button v-if="!['ok','warn'].includes(row.status) && !repairOpen(row.name)" size="small" text @click="askRepair(row.name)">诊断</el-button></template></el-table-column>
  </el-table></div>
  <el-drawer v-model="repairDrawer" direction="rtl" size="min(640px, 100%)" append-to-body title="修复记录">
    <p class="desc">探测失败后先复测，偶发故障到此为止；固定配方能修的直接修；其余由 claude 只读诊断，给出原因和修复命令，私聊你确认（回「同意」或「拒绝」）或在这里点同意后才执行。同一故障修复失败或被拒绝后 24 小时内不再自动诊断，可以在 CLI 列表里点「诊断」手动再来一次。<el-button size="small" text @click="loadRepairs">↻ 刷新</el-button></p>
    <div v-if="!repairs.length" class="muted">还没有修复记录</div>
    <div v-for="row in repairs" :key="row.id" class="repair-item">
      <div class="repair-head"><b>{{ row.id }}</b><span>{{ row.name }}</span><span class="muted fs12">{{ fmtTime(row.at) }} · {{ row.how }}</span>
        <el-tag disable-transitions size="small" :type="REPAIR_STATE[row.state][1]">{{ REPAIR_STATE[row.state][0] }}{{ row.via ? "（" + row.via + "）" : "" }}</el-tag></div>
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
  <p class="desc">机器人所在的群由飞书自动同步（进群、被移出、群解散、每小时对账）。接收方式和默认目录点一下即保存；没设置的群按「仅 @bot」处理：@ 你本人不会触发，只有「全部」的群才把 @本人 和不 @ 的同群接续也交给 router。群说明给 router 判断要不要接，默认目录和近期群聊只给 worker。</p>
  <div class="tbl" ref="box"><el-table :data="groupRows" :max-height="height" :row-class-name="groupRowClass" empty-text="还没有记录到群，点「立即对账」">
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
      <div v-if="!noteDrawer.row || !noteDrawer.row.recent.length" class="muted">还没有工单</div>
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
    <el-input v-model="repoQuery" size="small" clearable placeholder="搜索仓库名或说明，空格分隔多个词" class="w360" aria-label="搜索仓库"/>
    <el-select v-model="repoNs" size="small" clearable filterable placeholder="全部分类" class="w200" aria-label="按分类筛选">
      <el-option v-for="n in repoNamespaces" :key="n.name" :label="n.name + '（' + n.count + '）'" :value="n.name"/>
    </el-select>
    <el-select v-model="repoLocal" size="small" clearable placeholder="本地有没有" class="w200" aria-label="按本地是否已克隆筛选">
      <el-option label="本地已克隆" value="yes"/><el-option label="本地没有" value="no"/>
    </el-select>
    <span class="muted fs12">{{ repoRows.length }} 个</span>
  </div>
  <div class="tbl" ref="box"><el-table :data="repoPage.rows" :max-height="height" stripe empty-text="没有符合条件的仓库">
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
  <div class="tbl" ref="box"><el-table :data="hist.rows" :max-height="height" stripe empty-text="还没有版本">
    <el-table-column label="版本" width="80"><template #default="{row}">v{{ row.version }}</template></el-table-column>
    <el-table-column label="时间" width="140"><template #default="{row}">{{ fmtTime(row.at) }}</template></el-table-column>
    <el-table-column label="说明" prop="note" min-width="200" show-overflow-tooltip/>
    <el-table-column label="" width="100"><template #default="{row}"><el-button v-if="row.version !== data.config.version" size="small" text type="primary" @click="rollback(row.version)">回滚到此</el-button><span v-else class="muted">当前</span></template></el-table-column>
  </el-table></div>
  <div class="footbar"><Pager :total="hist.total" :page="hist.pg.page" :size="hist.pg.size" @change="hist.turn"/></div>
</template>
</section></div>
</div>
<div v-else class="loading">加载中…</div>`,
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
    components: { ChooseRepo, AnswerBox, Cmd },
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
        togglePanel, shownSteps, canShare, copy, mdHtml, fmtTime, fmtDur, ago, WORKER, PG_ROUTE_CLS, PG_PHASE, PG_PENDING, MASCOT };
    },
    template: `
<div class="pg" :class="{'no-panel': !panel}">
  <aside class="pg-list">
    <div class="pg-list-head"><h1>演练场</h1><el-button size="small" type="primary" :disabled="sending" @click="open('')">＋ 新建对话</el-button></div>
    <p class="sub">在网页上模拟某个群里的对话，走真实的 router 和 worker，不会自动发到群里。</p>
    <div class="pg-sessions">
      <div v-if="!sessions.length" class="muted fs12">还没有对话</div>
      <div v-for="s in sessions" :key="s.id" class="pg-item" :class="{on: s.id === session}" @click="open(s.id)">
        <div class="t ell">{{ s.title }}</div>
        <div class="m ell">{{ s.chat_name || '未选群' }} · {{ s.count }} 条 · {{ ago(s.last_at) }}</div>
        <span class="ops"><button title="重命名" @click.stop="rename(s)">✎</button><button title="删除" @click.stop="remove(s)">✕</button></span>
      </div>
    </div>
  </aside>
  <section class="pg-chat card" :class="{dragging}" @dragover.prevent="dragging = true" @dragleave.prevent="dragging = false" @drop.prevent="drop">
    <header class="pg-head">
      <template v-if="session && data"><div class="ell"><b>{{ data.title }}</b><span class="muted"> · 模拟群：{{ data.chat_name || '未选群' }}</span></div></template>
      <template v-else><span>模拟哪个群</span><el-select v-model="newGroup" filterable size="small" placeholder="先选择一个群" class="pg-group"><el-option v-for="g in groups" :key="g.id" :label="g.name" :value="g.id"/></el-select>
        <span class="muted fs12">用这个群的设置和近期群聊上下文</span></template>
      <el-button size="small" text class="pg-panel-btn" @click="togglePanel">{{ panel ? '收起幕后 ›' : '‹ 幕后' }}</el-button>
    </header>
    <div class="pg-feed" ref="box" aria-live="polite">
      <div v-if="!messages.length" class="pg-empty"><img :src="MASCOT + 'avatar.webp'" alt="" width="56" height="56"><h2>从一个问题开始</h2>
        <p>像在群里 @ 机器人一样提问或派活，可以粘贴截图、拖文件进来。</p></div>
      <div v-for="m in messages" :key="m.id" class="pg-msg" :class="[m.role, {picked: focus && focus.id === m.id}]" @click="picked = m.id">
        <div class="pg-avatar" v-if="m.role === 'assistant'"><img :src="MASCOT + 'avatar.webp'" alt="person-bot"></div>
        <div class="pg-col">
          <div class="pg-meta">{{ m.role === 'user' ? '你' : 'person-bot' }} · {{ fmtTime(m.at) }}
            <span v-if="m.role === 'user' && m.route" class="pg-route" :class="PG_ROUTE_CLS[m.route.state]">{{ m.route.label }}<template v-if="m.route.seconds != null"> · {{ fmtDur(m.route.seconds) }}</template></span>
            <span v-if="m.role === 'assistant' && m.phase !== 'done'" class="pg-route" :class="m.phase === 'running' ? 'run' : m.phase === 'waiting' ? 'ask' : 'bad'">{{ PG_PHASE[m.phase] || m.phase }}</span></div>
          <div class="pg-bubble">
            <template v-if="m.role === 'user'">
              <div v-if="m.text && !(m.files.length && m.text === '（见附件）')" class="pg-text">{{ m.text }}</div>
              <div v-if="m.files.length" class="pg-files">
                <template v-for="f in m.files" :key="f.name"><a v-if="f.image" :href="fileUrl(m, f)" target="_blank" class="img" @click.stop><img :src="fileUrl(m, f)" :alt="f.name" loading="lazy"></a>
                  <a v-else :href="fileUrl(m, f)" target="_blank" class="file" @click.stop>📎 {{ f.name }}</a></template></div>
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
        <div class="top"><el-tag disable-transitions size="small" type="primary">{{ PG_PENDING[p.kind] || p.kind }}</el-tag>
          <b v-if="p.ticket">#{{ p.ticket.short }} {{ p.ticket.title }}</b><b v-else>#{{ p.short }} {{ p.title }}</b></div>
        <div class="q" v-if="p.kind === 'owner_todo'">{{ p.text }}</div>
        <div class="q" v-else-if="p.ticket && p.ticket.question">{{ p.ticket.question }}</div>
        <div class="q" v-else-if="p.ticket && p.ticket.summary">{{ p.ticket.summary }}</div>
        <ChooseRepo v-if="p.kind === 'choose_repo'" :p="p" @done="load" class="stack"/>
        <AnswerBox v-if="p.kind === 'answer'" :p="p" @done="load" class="stack"/>
        <div class="row" v-if="p.kind === 'owner_todo'">
          <el-button type="primary" size="small" @click="run('owner-todo-done', {todo_id: p.todo_id, choice: 0}, '已按「' + p.options[0] + '」处理')">{{ p.options[0] }}</el-button>
          <el-button size="small" @click="run('owner-todo-done', {todo_id: p.todo_id, choice: 1}, '已按「' + p.options[1] + '」处理')">{{ p.options[1] }}</el-button></div>
        <div class="row" v-if="p.kind === 'blocked' || p.kind === 'failed' || p.kind === 'delivery' || p.kind === 'stalled'">
          <el-button type="primary" size="small" @click="run('retry', {ticket_id: p.ticket.id}, '已安排重试')">↻ 重试</el-button></div>
      </div>
    </div>
    <div v-if="share.status" class="pg-status" role="status">{{ share.status }}</div>
    <div v-if="error" class="pg-status bad">{{ error }} <button @click="load()">重试</button></div>
    <footer class="pg-compose">
      <div v-if="files.length" class="pg-attach">
        <span v-for="(f, i) in files" :key="i" class="pg-chip" :class="{img: f.image}"><img v-if="f.url" :src="f.url" alt=""><span v-else>📎</span>
          <span class="n ell">{{ f.name }}</span><button title="去掉" @click="files.splice(i, 1)">✕</button></span></div>
      <el-input v-model="text" type="textarea" :autosize="{minRows: 2, maxRows: 8}" maxlength="12000" :disabled="!session && !newGroup"
        :placeholder="!session && !newGroup ? '先在上面选一个要模拟的群' : '输入消息，Ctrl / ⌘ + Enter 发送；可以粘贴截图或把文件拖进来'"
        @keydown.ctrl.enter.prevent="send" @keydown.meta.enter.prevent="send" @paste="paste"/>
      <div class="pg-compose-row"><input ref="picker" type="file" multiple hidden @change="choose">
        <el-button size="small" :disabled="!session && !newGroup" @click="picker.click()">📎 图片或文件</el-button>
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

  // ---- 右下角立绘：router 常驻；每张进行中的工单出一个 worker，立绘按它用的 CLI 换 ----
  const MASCOT = "/static/mascot/";
  const POSES = ["base", "wave", "think", "dispatch", "cheer", "panic", "wrench", "pause", "sleep", "poke"];
  const FUN_POSES = ["sip", "stretch", "music", "read", "cookie", "peek", "cat", "phone"];   // 空闲时随机做的小动作
  const WORKER_POSES = ["work", "search", "ask", "wait", "done"];   // worker 的工作状态图：worker-<cli>-<状态>.webp，缺图退回标准立绘
  function loadMascotOn() { try { return localStorage.getItem("pb-mascot-on") !== "0"; } catch (e) { return true; } }
  const mascotOn = Vue.ref(loadMascotOn());
  function setMascotOn(v) { mascotOn.value = v; try { localStorage.setItem("pb-mascot-on", v ? "1" : "0"); } catch (e) { /* 不存也能用 */ } }
  const WORKER_NAME = { claude: "Claude", codex: "Codex", dsh: "DeepSeek" };
  const WORKER_WAIT = { answer: "等你回答", choose_repo: "等你选仓库", review: "等你审阅", blocked: "受阻", failed: "失败", delivery: "投递失败" };
  const WORKER_QUEUE = { queued: "排队中", cloning: "克隆仓库中" };
  const PENDING_SAY = { answer: "等你回答", review: "等你审阅", choose_repo: "等你选仓库", owner_todo: "等你处理", stalled: "疑似卡住",
    blocked: "受阻", failed: "失败", delivery: "投递失败", unavailable: "研判失败", outbox: "回复发送失败", relay: "router 漏收", repair: "修复待确认" };
  const MASCOT_MAX_WORKERS = 3, SLEEP_AFTER_MS = 20 * 60 * 1000;
  function mascotPrefs() {
    try { return { right: 16, bottom: 16, collapsed: window.innerWidth < 900, ...JSON.parse(localStorage.getItem("pb-mascot") || "{}") }; }
    catch (e) { return { right: 16, bottom: 16, collapsed: false }; }
  }
  // 演示用的假数据：逐个摆出各状态，不碰真实工单
  const MASCOT_DEMO = [
    ["空闲", {}],
    ["空闲时的小动作（随机轮换）", { fun: true }],
    ["router 研判中", { evaluating: 1 }],
    ["派给 Claude", { active: [{ id: "d1", short: "T-0101", title: "查一下登录报错", cli: "claude", stage: "working", step: "搜代码里的登录接口" }] }],
    ["再派给 Codex 和 DeepSeek", { active: [{ id: "d1", short: "T-0101", title: "查一下登录报错", cli: "claude", stage: "working", step: "读登录服务的日志，找 302 跳转的原因" },
      { id: "d2", short: "T-0102", title: "改迁移脚本", cli: "codex", stage: "working" }, { id: "d3", short: "T-0103", title: "群总结", cli: "dsh", stage: "queued" }] }],
    ["worker 有问题要问你", { active: [{ id: "d1", short: "T-0101", title: "查一下登录报错", cli: "claude", stage: "answer" },
      { id: "d2", short: "T-0102", title: "改迁移脚本", cli: "codex", stage: "working" }], pending: [{ kind: "answer", ticket: { short: "T-0101" } }] }],
    ["一张工单完成", { active: [{ id: "d2", short: "T-0102", title: "改迁移脚本", cli: "codex", stage: "working" }],
      recent_done: [{ id: "d1", short: "T-0101", worker_s: 133 }] }],
    ["CLI 探测异常", { clis: [{ name: "dsh", status: "broken" }] }],
    ["服务异常", { health: { state: "degraded", reasons: ["飞书长连接断开"] } }],
    ["已暂停", { health: { state: "paused", reasons: ["已暂停处理"] } }],
    ["没事可做，打瞌睡", { asleep: true }],
  ];
  const Mascot = {
    props: ["home"], emits: ["go"],
    setup(props, { emit }) {
      const prefs = reactive(mascotPrefs());
      const save = () => { try { localStorage.setItem("pb-mascot", JSON.stringify(prefs)); } catch (e) { /* 不存也能用 */ } };
      const demo = ref(null), demoName = ref("");
      const data = computed(() => demo.value || props.home || {});
      const flash = ref(null);      // 一次性动作：{pose, text}，几秒后回到常态
      const tip = ref(null);        // 点出来的气泡：{who: 'router' | 工单 id, text, go}
      const blink = ref(false), fun = ref(null), shown = ref([]), missing = reactive({}), menu = ref(false);
      const lastChange = ref(Date.now()), clock = ref(Date.now());
      let flashTimer, tipTimer, timers = [], known = null, knownPending = 0, pokes = [];

      // 跑不通、未安装之类才举扳手；「身份异常」只在点开时提一句，不常驻报警
      const badCli = computed(() => (data.value.clis || []).find(c => c.status && c.status !== "ok" && c.status !== "warn"));
      const warnCli = computed(() => (data.value.clis || []).filter(c => c.status === "warn").map(c => c.name));
      const pending = computed(() => data.value.pending || []);
      const health = computed(() => data.value.health || { state: "ok", reasons: [] });
      const busy = computed(() => (data.value.active || []).length > 0 || (data.value.evaluating || 0) > 0);
      const asleep = computed(() => data.value.asleep || (!busy.value && !pending.value.length &&
        (new Date(clock.value).getHours() < 7 || clock.value - lastChange.value > SLEEP_AFTER_MS)));
      // 常态姿势：越靠前越要紧
      const steady = computed(() => health.value.state === "degraded" ? "panic" : health.value.state === "paused" ? "pause"
        : pending.value.length ? "wave" : badCli.value ? "wrench" : data.value.evaluating ? "think" : asleep.value ? "sleep" : "base");
      const pose = computed(() => (flash.value && flash.value.pose) || (steady.value === "base" && fun.value) || steady.value);
      const blinking = computed(() => blink.value && pose.value === "base");   // 眨眼只在眼睛位置叠一小块图，底图不动
      const alertText = computed(() => {
        if (health.value.state === "degraded") return health.value.reasons[0];
        if (health.value.state === "paused") return "已暂停处理";
        if (pending.value.length) {
          const p = pending.value[0], what = PENDING_SAY[p.kind] || "等你处理";
          return (p.ticket && p.ticket.short ? p.ticket.short + " " : "") + what + (pending.value.length > 1 ? "，共 " + pending.value.length + " 件" : "");
        }
        if (badCli.value) return badCli.value.name + " " + (CLI_STATUS[badCli.value.status] || "异常");
        return "";
      });
      const routerSay = computed(() => (flash.value && flash.value.text) || (tip.value && tip.value.who === "router" && tip.value.text) || alertText.value
        || (data.value.evaluating ? "研判中…" : ""));
      const summary = () => {
        const h = data.value, n = (h.active || []).length;
        if (!n && warnCli.value.length && !asleep.value) return warnCli.value.join("、") + " 身份异常，其余正常";
        if (n) return n + " 张工单在处理" + (h.slots ? "，槽位 " + h.slots.auto.used + "/" + h.slots.auto.limit : "");
        if (asleep.value) return "没活儿，眯一会儿…";
        return h.today ? "今天 " + h.today.tickets + " 单" + (h.week && h.week.success_rate != null ? "，7 天成功率 " + fmtPct(h.week.success_rate) : "") : "值班中";
      };

      function act1(poseName, text, ms) {
        clearTimeout(flashTimer); flash.value = { pose: poseName, text };
        flashTimer = setTimeout(() => { flash.value = null; }, ms || 4200);
      }
      function say(who, text, go) { clearTimeout(tipTimer); tip.value = { who, text, go }; tipTimer = setTimeout(() => { tip.value = null; }, 5000); }
      const view = (a, extra) => ({ ...a, name: WORKER_NAME[a.cli] || a.cli || "worker", wait: WORKER_WAIT[a.stage], queue: WORKER_QUEUE[a.stage], ...extra });
      // worker 头顶那行字：在等什么，或它最近报的一步（pb step）；没报过就写「处理中」
      const workerNote = (w) => w.leaving ? (w.ok ? "完成" : "已结束") : w.wait || w.queue || w.step || "处理中";
      // worker 当前该用哪张图：交差 done、等人 ask、排队 wait、干活时在 work / search 之间换；没有那张图就用标准立绘
      const alt = reactive({});
      function workerPose(w) {
        const want = w.leaving ? (w.ok ? "done" : "") : w.wait ? "ask" : w.queue ? "wait" : w.entering ? "" : alt[w.id] ? "search" : "work";
        return want && !missing[w.cli + "-" + want] ? want : "";
      }

      // 工单进出场：新来的 = router 递出工单，worker 入场；走掉的 = worker 把结果交回来，router 收下
      watch(() => (data.value.active || []), (list) => {
        const first = known === null, ids = new Set(list.map(a => a.id)), before = known || new Set();
        const done = new Map((data.value.recent_done || []).map(d => [d.id, d]));
        const next = [];
        for (const a of list.slice(0, MASCOT_MAX_WORKERS)) {
          const old = shown.value.find(w => w.id === a.id && !w.leaving);
          const fresh = !first && !before.has(a.id);
          next.push(view(a, { entering: fresh || !!(old && old.entering) }));
          if (fresh) {
            act1("dispatch", a.short + " 交给 " + (WORKER_NAME[a.cli] || a.cli) + " 了");
            timers.push(setTimeout(() => { const w = shown.value.find(x => x.id === a.id); if (w) w.entering = false; }, 1800));
          }
        }
        for (const w of shown.value) {
          if (ids.has(w.id) || w.leaving) { if (w.leaving) next.push(w); continue; }
          const d = done.get(w.id);
          next.push({ ...w, leaving: true, wait: null, queue: null, ok: !!d });
          if (d) act1("cheer", w.short + " 搞定" + (d.worker_s ? "，用时 " + fmtDur(d.worker_s) : ""), 5000);
          timers.push(setTimeout(() => { shown.value = shown.value.filter(x => !(x.id === w.id && x.leaving)); }, 1700));
        }
        shown.value = next; known = ids;
        if (!first) lastChange.value = Date.now();
      }, { immediate: true, deep: true });
      watch(() => pending.value.length, (n) => {
        if (n > knownPending && known !== null && knownPending >= 0) act1("wave", alertText.value, 4500);
        if (n !== knownPending) lastChange.value = Date.now();
        knownPending = n;
      });
      watch(() => data.value.evaluating, () => { lastChange.value = Date.now(); });
      const more = computed(() => Math.max(0, (data.value.active || []).length - MASCOT_MAX_WORKERS));

      function clickRouter() {
        if (moved) return;
        const now = Date.now(); pokes = pokes.filter(t => now - t < 1500); pokes.push(now);
        if (pokes.length >= 3) { pokes = []; return act1("poke", "别戳啦，在值班呢", 1800); }
        if (pending.value.length || health.value.state !== "ok") return say("router", alertText.value, "home");
        if (badCli.value) return say("router", alertText.value, "config/agents");
        say("router", summary());
      }
      function clickWorker(w) { if (!moved) say(w.id, w.short + " " + (w.title || "") + " · " + workerNote(w), "tickets"); }
      function follow() { const t = tip.value; if (t && t.go) { emit("go", t.go); tip.value = null; } else if (alertText.value && !flash.value) clickRouter(); }

      // 拖动：按住 router 拖到别处，位置记在浏览器里
      let drag = null, moved = false;
      function down(e) { if (e.button) return; drag = { x: e.clientX, y: e.clientY, right: prefs.right, bottom: prefs.bottom }; moved = false;
        window.addEventListener("pointermove", move); window.addEventListener("pointerup", up, { once: true }); window.addEventListener("pointercancel", up, { once: true }); }
      function move(e) {
        if (!(e.buttons & 1)) return up();   // 松开事件可能收不到（Ctrl+点按弹菜单、窗口失焦），不能一直跟着鼠标跑
        const dx = e.clientX - drag.x, dy = e.clientY - drag.y;
        if (!moved && Math.abs(dx) + Math.abs(dy) < 5) return;
        moved = true;
        prefs.right = Math.max(0, Math.min(window.innerWidth - 80, drag.right - dx));
        prefs.bottom = Math.max(0, Math.min(window.innerHeight - 80, drag.bottom - dy));
      }
      function up() { window.removeEventListener("pointermove", move); window.removeEventListener("pointerup", up); window.removeEventListener("pointercancel", up); if (moved) { save(); setTimeout(() => { moved = false; }, 0); } }
      function collapse(v) { prefs.collapsed = v; menu.value = false; save(); }
      function reset() { prefs.right = 16; prefs.bottom = 16; menu.value = false; save(); }

      let demoTimer, demoAt = 0;
      const demoHold = ref(false);
      function stopDemo() { clearTimeout(demoTimer); demo.value = null; demoName.value = ""; demoHold.value = false; known = null; shown.value = []; }
      function holdDemo() { demoHold.value = !demoHold.value; clearTimeout(demoTimer); if (!demoHold.value) playDemo(demoAt + 1); }
      function nextDemo() { clearTimeout(demoTimer); playDemo(demoAt + 1); }
      function playDemo(i) {
        menu.value = false; clearTimeout(demoTimer); demoAt = i;
        if (i >= MASCOT_DEMO.length) return stopDemo();
        const [name, patch] = MASCOT_DEMO[i];
        if (i === 0) { known = null; shown.value = []; }
        demoName.value = "演示 " + (i + 1) + "/" + MASCOT_DEMO.length + "：" + name;
        demo.value = { active: [], pending: [], clis: [], recent_done: [], evaluating: 0, health: { state: "ok", reasons: [] },
          today: { tickets: 4 }, week: { success_rate: 0.83 }, slots: { auto: { used: (patch.active || []).length, limit: 4 } }, ...patch };
        if (!demoHold.value) demoTimer = setTimeout(() => playDemo(i + 1), 5200);
      }

      let blinkTimer, minute, ping, funTimer, funOff;
      const pinging = ref(null);   // 干活中的 worker 隔一阵向 router 报个平安
      onMounted(() => {
        const loop = () => { blinkTimer = setTimeout(() => { blink.value = true; setTimeout(() => { blink.value = false; loop(); }, 170); }, 2600 + Math.random() * 3400); };
        loop();
        minute = setInterval(() => { clock.value = Date.now(); }, 60000);
        // 空闲时隔一阵随机做个小动作，几秒后回到站姿；演示里的那一步连着换，方便看全
        const play = () => {
          const quick = !!data.value.fun;
          funTimer = setTimeout(() => {
            if (steady.value === "base" && !flash.value && !document.hidden) {
              const rest = FUN_POSES.filter(p => p !== play.last && !missing["router-" + p]);
              play.last = fun.value = rest[Math.floor(Math.random() * rest.length)] || null;
              funOff = setTimeout(() => { fun.value = null; }, quick ? 1500 : 5000 + Math.random() * 3000);
            }
            play();
          }, quick ? 1700 : 14000 + Math.random() * 16000);
        };
        play();
        watch(() => !!data.value.fun, () => { clearTimeout(funTimer); play(); });
        ping = setInterval(() => {
          const ws = shown.value.filter(w => !w.leaving && !w.wait && !w.queue);
          if (!ws.length || flash.value) return;
          pinging.value = ws[Math.floor(Math.random() * ws.length)].id;
          for (const w of ws) if (Math.random() < 0.5) alt[w.id] = !alt[w.id];
          timers.push(setTimeout(() => { pinging.value = null; }, 1500));
        }, 20000);
      });
      onUnmounted(() => { up(); [blinkTimer, flashTimer, tipTimer, demoTimer, funTimer, funOff, ...timers].forEach(clearTimeout); clearInterval(minute); clearInterval(ping); });
      return { MASCOT, POSES, FUN_POSES, WORKER_POSES, workerPose, workerNote, blinking, setMascotOn, prefs, pose, steady, routerSay, tip, shown, more, missing, menu, pending, demoName, pinging, alertText,
        clickRouter, clickWorker, follow, down, collapse, reset, playDemo, stopDemo, holdDemo, nextDemo, demoHold };
    },
    template: `
<div class="mascot" :class="{collapsed: prefs.collapsed}" :style="{right: prefs.right + 'px', bottom: prefs.bottom + 'px'}" aria-live="polite">
  <button v-if="prefs.collapsed" class="mascot-mini" @click="collapse(false)" title="展开值班助手">
    <img :src="MASCOT + 'avatar.webp'" alt="值班助手" width="48" height="48"><span v-if="pending.length" class="badge">{{ pending.length }}</span>
    <span v-else-if="shown.length" class="dot"></span></button>
  <template v-else>
    <div v-if="demoName" class="mascot-demo">{{ demoName }} <button @click="holdDemo">{{ demoHold ? '继续' : '暂停' }}</button><button @click="nextDemo">下一个</button><button @click="stopDemo">停止</button></div>
    <div class="mascot-stage">
      <span v-if="more" class="mascot-more" title="还有工单在处理">+{{ more }}</span>
      <div v-for="(w, i) in shown" :key="w.id + (w.leaving ? '-out' : '')" class="mascot-worker"
           :class="{['lv' + (shown.length - 1 - i) % 3]: true, entering: w.entering, leaving: w.leaving, waiting: w.wait, queued: w.queue, working: !w.wait && !w.queue && !w.leaving, pinging: pinging === w.id}"
           @click="clickWorker(w)" :title="w.short + ' · ' + w.name">
        <div v-if="tip && tip.who === w.id" class="mascot-bubble" @click.stop="follow">{{ tip.text }}</div>
        <span v-if="w.entering" class="mascot-card in">{{ w.short }}</span>
        <span v-if="w.leaving" class="mascot-card out">{{ w.ok ? '✓' : '×' }}</span>
        <span v-if="pinging === w.id" class="mascot-card ping">…</span>
        <div v-if="!(tip && tip.who === w.id)" class="mascot-note" :class="{ask: w.wait, wait: w.queue, done: w.leaving}">
          <b>{{ w.short }}</b><span :key="workerNote(w)" class="txt">{{ workerNote(w) }}</span>
          <span v-if="!w.wait && !w.queue && !w.leaving" class="typing" aria-hidden="true"><i></i><i></i><i></i></span></div>
        <div v-if="!missing[w.cli]" class="mascot-art">
          <img class="std" :class="{on: !workerPose(w)}" :src="MASCOT + 'worker-' + w.cli + '.webp'" :alt="w.name" draggable="false" @error="missing[w.cli] = true">
          <template v-for="p in WORKER_POSES" :key="p"><img v-if="!missing[w.cli + '-' + p]" :class="{on: workerPose(w) === p}"
            :src="MASCOT + 'worker-' + w.cli + '-' + p + '.webp'" alt="" draggable="false" @error="missing[w.cli + '-' + p] = true"></template>
        </div>
        <span v-else class="mascot-chip">{{ w.name }}</span>
      </div>
      <div class="mascot-router" :class="'is-' + pose" @pointerdown="down" @click="clickRouter" @contextmenu.prevent="menu = !menu" title="点一下看状态，右键更多，可拖动">
        <div v-if="routerSay" class="mascot-bubble" :class="{alert: alertText && routerSay === alertText}" @click.stop="follow">{{ routerSay }}</div>
        <img v-for="p in POSES" :key="p" :src="MASCOT + 'router-' + p + '.webp'" :class="{on: pose === p}" alt="" draggable="false">
        <template v-for="p in FUN_POSES" :key="p"><img v-if="!missing['router-' + p]" :src="MASCOT + 'router-' + p + '.webp'" :class="{on: pose === p}"
          alt="" draggable="false" @error="missing['router-' + p] = true"></template>
        <img class="blink" :class="{on: blinking}" :src="MASCOT + 'router-blink.webp'" alt="" draggable="false">
        <div v-if="menu" class="mascot-menu" @click.stop @pointerdown.stop>
          <button @click="collapse(true)">收起</button><button @click="playDemo(0)">演示各状态</button><button @click="reset">回到右下角</button>
          <button @click="setMascotOn(false)">关闭立绘（侧栏可再打开）</button></div>
      </div>
    </div>
  </template>
</div>`,
  };

  const PAGES = [["home", "◐ 待处理"], ["playground", "✳ 演练场"], ["tickets", "▤ 工单"], ["conversations", "☰ 对话摘要"],
    ["stats", "▥ 统计"], ["config", "⚙ 配置"]];
  const App = {
    components: { Home, Playground, Tickets, Conversations, Stats, Config, Mascot },
    setup() {
      // 兼容旧的消息队列书签，统一落到首页。
      const readRoute = () => {
        const r = location.hash.slice(1) || "home";
        if (r.split("/")[0] !== "queue") return r;
        history.replaceState(null, "", "#home");
        return "home";
      };
      const route = ref(readRoute());
      const onHashChange = () => { route.value = readRoute(); };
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
      // 首页与队列一起刷新；离开首页停止轮询，写操作后同步刷新两部分。
      let timer; onMounted(() => { loadHome(); let beat = 0;
      timer = setInterval(() => { beat++; if (!loading.value && (page.value === "home" || (mascotOn.value && beat % 3 === 0))) loadHome(); }, 10000); });  // 其他页面 30 秒一次，供右下角立绘用
      onUnmounted(() => { clearInterval(timer); window.removeEventListener("hashchange", onHashChange); seq++; });
      watch(page, () => loadHome());
      return { PAGES, page, tab, sub, go, home, loadHome, refresh, refreshing, loading, loadError, updatedAt, THEMES, theme, setTheme, mascotOn, setMascotOn };
    },
    template: `
<div class="shell">
  <aside class="side">
    <div class="brand"><img class="logo" src="/static/logo.png" alt="" width="32" height="32">person-bot</div>
    <button v-for="[k, label] in PAGES" :key="k" class="nav" :class="{on: page === k}" @click="go(k)">{{ label }}
      <span v-if="k === 'home' && home && home.pending.length" class="badge">{{ home.pending.length }}</span></button>
    <div class="themeseg"><button v-for="[k, label] in THEMES" :key="k" :class="{on: theme === k}" @click="setTheme(k)">{{ label }}</button></div>
    <label class="side-switch">右下角立绘<el-switch size="small" :model-value="mascotOn" @update:model-value="setMascotOn" aria-label="右下角立绘"/></label>
    <div class="foot" v-if="home">{{ home.health.state === 'ok' ? '● 运行正常' : home.health.state === 'paused' ? '⏸ 已暂停处理' : '● ' + home.health.reasons[0] }}<br>
      规则版本 v{{ home.policy_version }} · worker {{ home.slots.auto.used }}/{{ home.slots.auto.limit }}</div>
  </aside>
  <main class="main" :class="{'home-main': page === 'home', 'config-main': page === 'config', 'pg-main': page === 'playground'}">
    <div v-if="loadError" class="refresh-error" role="alert"><span>{{ loadError }}</span><el-button size="small" :loading="loading" @click="loadHome">重试</el-button></div>
    <Home v-if="page === 'home'" :data="home" :loading="refreshing || (loading && !home)" :updated-at="updatedAt" @refresh="refresh" @go="go"/>
    <Playground v-else-if="page === 'playground'"/>
    <Tickets v-else-if="page === 'tickets'"/>
    <Conversations v-else-if="page === 'conversations'"/>
    <Stats v-else-if="page === 'stats'"/>
    <Config v-else-if="page === 'config'" :tab="tab" :focus="sub" @tab="(t) => go('config/' + t)"/>
  </main>
  <Mascot v-if="mascotOn" :home="home" @go="go"/>
</div>`,
  };

  createApp(App).use(ElementPlus, { locale: window.ElementPlusLocaleZhCn }).mount("#app");
})();
