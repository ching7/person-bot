import json
from types import SimpleNamespace

import pytest
from tests.conftest import ME, trig

from person_bot.config import ConfigStore
from person_bot.effects import Effects
from person_bot.evals import Evals
from person_bot.intake import Intake
from person_bot.model import Addressed, Report, ReportState
from person_bot.outbox import Outbox
from person_bot.router.relay import Relay
from person_bot.store import set_paused
from person_bot.tickets import Tickets
from person_bot.events import Events
from person_bot.views import Views

SECRET = "机密原文XYZ"
NOW = 1793937600.0 + 3600  # 2026-11-06 13:00 +08:00


@pytest.fixture
def env(store, tmp_path):
    configs = ConfigStore(store)
    c = configs.current()
    configs.save({"whitelist": [{"name": "林晓", "open_id": ME, "gitee": "linxiao"}], "owner_open_id": ME,
                  "directories": [{"path": str(tmp_path), "kind": "doc", "description": "d", "default_cli": "claude",
                                   "worktree": False}]}, c.version, "t", 0.0)
    fx = Effects(store)
    ob = Outbox(store, fx)
    tk = Tickets(store, configs, fx, ob, events=Events(tmp_path / "state"))
    ev = Evals(store, configs, tk, ob)
    e = SimpleNamespace(store=store, configs=configs, effects=fx, outbox=ob, tickets=tk, evals=ev,
                        intake=Intake(store, configs, tk), relay=Relay(store), dir=str(tmp_path))
    e.views = Views(store, configs, tk, e.relay, running_turns=lambda pool: 1 if pool == "auto" else 0,
                    snapshot=lambda: {"live": True, "router_alive": True}, clock=lambda: NOW)
    with store.tx() as tx:
        tx.kv_set("feishu-chats", {"oc_g": "group", "oc_p": "p2p"})
        tx.kv_set("feishu-chat-names", {"oc_g": "研发群"})
    return e


def accept(env, msg="om_1", at=NOW - 600, worker="qa"):
    t = trig(msg, actor=ME, addressed=Addressed.mention_bot, chat="oc_g", thread=f"oc_g:{msg}", at=at, text=SECRET)
    env.intake.receive(t, now=at)
    [b] = [b for b in env.evals.start_ready(at + 1) if b.thread == f"oc_g:{msg}"]
    env.evals.mark_delivered(b.eval_id, at + 2)
    [r] = env.evals.decide(b.eval_id, [{"trigger_id": t.id, "kind": "accept", "worker": worker, "cli": "claude",
                                         "directory": env.dir, "title": "查客户", "ack": "收到",
                                         "category": "咨询", "reason": "r"}], at + 8)
    assert r["ok"], r
    return r["ticket_id"]


def test_home_pending_review_and_kpis(env):
    tid = accept(env)
    env.tickets.report(tid, Report(ReportState.ready, "好了", NOW - 100,
                                   pr="https://gitee.example.com/osc/_source/r/x/-/pull_requests/1"), NOW - 100)
    h = env.views.home()
    [p] = [p for p in h["pending"] if p["kind"] == "review"]
    assert p["ticket"]["short"] == "T-0001" and p["ticket"]["prs"]
    assert p["ticket"]["router_s"] == pytest.approx(6.0)
    assert env.views.queue()["slots"] == {"auto": {"limit": 4, "used": 1}, "human": {"limit": 2, "used": 0}}
    assert h["health"]["state"] == "ok" and h["policy_version"] == 2
    assert set(h) == {"pending", "health", "active", "recent_done", "clis", "evaluating", "build", "policy_version"}


def test_home_lists_active_tickets_and_evaluating(env):
    """后台概况：router 正在研判几批、哪些工单在进行（哪种 CLI、什么阶段）。"""
    t = trig("om_e", actor=ME, addressed=Addressed.mention_bot, chat="oc_g", thread="oc_g:om_e", at=NOW - 50)
    env.intake.receive(t, now=NOW - 50)
    env.evals.start_ready(NOW - 49)
    h = env.views.home()
    assert "scene" not in h and h["build"] > 0
    assert h["evaluating"] == 1 and h["active"] == []
    tid = accept(env)
    h = env.views.home()
    [a] = h["active"]
    assert a == {"id": tid, "short": "T-0001", "title": "查客户", "cli": "claude", "model": "", "worker": "qa", "stage": a["stage"], "step": None}
    assert a["stage"] in ("working", "queued")
    from person_bot.cards import Cards
    cards = Cards(env.store, env.effects, env.outbox)
    with env.store.tx() as tx:   # worker 报了进度：带上最近一步
        cards.open(tx, trigger=trig("om_1", chat="oc_g", thread="oc_g:om_1"), ticket_id=tid, worker="qa", ack="收到", now=NOW - 400)
        cards.step(tx, tid, "搜代码", NOW - 300)
        cards.step(tx, tid, "读日志", NOW - 200)
    assert env.views.home()["active"][0]["step"] == "读日志"
    env.tickets.report(tid, Report(ReportState.ready, "好了", NOW - 100), NOW - 100)
    assert env.views.home()["active"] == []   # 交差后不再算进行中


def test_home_unavailable_card_and_dismiss(env):
    t = trig("om_u", actor=ME, addressed=Addressed.mention_bot, chat="oc_g", thread="oc_g:om_u", at=NOW - 50)
    env.intake.receive(t, now=NOW - 50)
    [b] = env.evals.start_ready(NOW - 49)
    with env.store.tx() as tx:  # router 研判失败（多次超时）时 Evals 记的就是这种决定，批次不再排队
        row = tx.get("thread", b.thread)
        env.evals._unavailable(tx, b.thread, row, "timeout", NOW - 40, requeue=False)
        tx.put("thread", b.thread, row, active=0)
    cards = [p for p in env.views.home()["pending"] if p["kind"] == "unavailable"]
    assert len(cards) == 1 and cards[0]["where"] == "研发群"
    with env.store.tx() as tx:
        tx.kv_set("dismissed", [cards[0]["decision_id"]])
    assert not [p for p in env.views.home()["pending"] if p["kind"] == "unavailable"]


def test_health_paused(env):
    with env.store.tx() as tx:
        set_paused(tx, True, NOW)
    assert env.views.home()["health"]["state"] == "paused"


def groups(env, **kw):
    out = {}
    for x in env.views.workbench(**kw)["items"]:
        out.setdefault(x["group"], []).append(x)
    return out


def test_workbench_groups_tickets_by_state_and_never_twice(env):
    """工作台：等你处理、正在处理（含排队）、已完成；一张工单只在一组里。"""
    waiting = accept(env, "om_1")
    env.tickets.report(waiting, Report(ReportState.blocked, "缺权限", NOW - 100, recommend="先只读"), NOW - 100)
    queued = accept(env, "om_2", worker="summary")
    done = accept(env, "om_3")
    env.tickets.report(done, Report(ReportState.ready, "好了", NOW - 50), NOW - 50)
    g = groups(env)
    assert [(x["kind"], x["ticket"]["id"]) for x in g["need"]] == [("blocked", waiting)]
    assert g["need"][0]["ticket"]["recommend"] == "先只读" and g["need"][0]["chat"] == "研发群"
    assert [x["ticket"]["id"] for x in g["queue"]] == [queued] and g["queue"][0]["ticket"]["stage_label"] == "排队"
    assert [x["ticket"]["id"] for x in g["done"]] == [done] and g["done"][0]["ticket"]["end_reason"] == "completed"
    ids = [x["ticket"]["id"] for x in env.views.workbench()["items"]]
    assert sorted(ids) == sorted({waiting, queued, done})
    row = g["done"][0]["ticket"]
    assert row["short"] == "T-0003" and row["where"] == "研发群" and row["worker"] == "qa" and row["at"] == NOW - 50


def test_workbench_covers_every_pending_kind_of_home(env):
    """首页 pending 里有的，「等你处理」里一件不少；等确认的 CLI 修复另加一件。"""
    tid = accept(env)
    env.tickets.report(tid, Report(ReportState.ready, "好了", NOW - 100, owner_todo="给审批接口加重试",
                                   pr="https://gitee.example.com/osc/_source/r/x/-/pull_requests/1"), NOW - 100)
    with env.store.tx() as tx:
        tx.kv_set("relay-dropped", [{"msg_id": "m1", "at": NOW - 5, "ref": {"ticket_id": tid}, "text": "", "kind": "report"}])
        tx.kv_set("cli-repairs", [{"id": "R-0001", "seq": 1, "name": "codex", "fault": "登录过期", "at": NOW - 3,
                                   "cause": "令牌失效", "commands": ["codex login"], "risk": "", "state": "pending"},
                                  {"id": "R-0002", "seq": 2, "name": "dsh", "fault": "x", "at": NOW - 2, "cause": "",
                                   "commands": [], "risk": "", "state": "fixed"}])
    home = env.views.home()["pending"]
    need = groups(env)["need"]
    assert sorted(p["kind"] for p in home) == ["owner_todo", "relay", "review"]
    assert sorted(x["kind"] for x in need) == ["owner_todo", "relay", "repair", "review"]
    assert len({x["key"] for x in need}) == 4 and all(x["ticket"]["id"] == tid for x in need if x["kind"] != "repair")
    repair = next(x for x in need if x["kind"] == "repair")
    assert repair["repair_id"] == "R-0001" and repair["commands"] == ["codex login"] and repair["ticket"] is None
    assert "done" not in groups(env) and "run" not in groups(env)   # 有事等本人的工单不再列到别的组


def test_workbench_unavailable_and_outbox_items_have_no_ticket_row(env):
    t = trig("om_u", actor=ME, addressed=Addressed.mention_bot, chat="oc_g", thread="oc_g:om_u", at=NOW - 50)
    env.intake.receive(t, now=NOW - 50)
    [b] = env.evals.start_ready(NOW - 49)
    with env.store.tx() as tx:
        row = tx.get("thread", b.thread)
        env.evals._unavailable(tx, b.thread, row, "timeout", NOW - 40, requeue=False)
        tx.put("thread", b.thread, row, active=0)
        env.outbox.queue(tx, key="k1", ticket_id=None, worker=None, channel="oc_g", purpose="notice", text="x",
                         reply_to=None, now=NOW - 30)
    for _ in range(3):
        env.outbox.failed("k1", "不在群里", NOW - 20)
    need = {x["kind"]: x for x in groups(env)["need"]}
    assert need["unavailable"]["people"] == [[env.views._who(ME), 1]] and need["unavailable"]["chat"] == "研发群"
    assert need["outbox"]["outbox_key"] == "k1" and need["outbox"]["key"] == "outbox:k1" and need["outbox"]["error"] == "不在群里"


def test_missed_lists_addressed_messages_without_ticket_and_no_text(env):
    """没接的消息：找过 bot 或本人但没开工单的。普通群聊不列，开了工单的不列，不带原文。"""
    accept(env)   # 开了工单
    stranger = trig("om_s", actor="ou_stranger_long_id", addressed=Addressed.mention_bot, chat="oc_g",
                    thread="oc_g:om_s", at=NOW - 10, text=SECRET)
    env.intake.receive(stranger, now=NOW - 10)
    chatter = trig("om_c", actor=ME, addressed=None, chat="oc_g", thread="oc_g:om_c", at=NOW - 9, text=SECRET)
    env.intake.receive(chatter, now=NOW - 9)
    owner = trig("om_o", actor=ME, addressed=Addressed.mention_owner, chat="oc_g", thread="oc_g:om_o", at=NOW - 8)
    env.intake.receive(owner, now=NOW - 8)
    old = trig("om_old", actor="ou_stranger_long_id", addressed=Addressed.mention_bot, chat="oc_g",
               thread="oc_g:om_old", at=NOW - 20 * 86400)
    env.intake.receive(old, now=NOW - 20 * 86400)
    m = env.views.missed()
    assert m["total"] == 2 and m["days"] == 7 and [r["id"] for r in m["rows"]] == [owner.id, stranger.id]
    mine, theirs = m["rows"]
    assert theirs["result"] == "已拦下" and theirs["reason"] == "不在白名单" and theirs["how"] == "@bot"
    assert theirs["where"] == "研发群" and theirs["chat_id"] == "oc_g" and theirs["who"].endswith("…")
    assert theirs["can_grant"] is True and theirs["can_requeue"] is False
    assert mine["how"] == "@本人" and mine["can_grant"] is False and mine["can_requeue"] is False   # 该群仅 @bot 才接
    assert SECRET not in json.dumps(m, ensure_ascii=False)
    assert env.views.workbench()["missed"] == 2
    assert env.views.missed(30)["total"] == 3
    assert env.views.missed(30)["rows"][-1]["can_grant"] is False   # 原文已过保留期，重新处理也读不到


def test_missed_lists_ignored_decisions_and_can_requeue(env):
    t = trig("om_i", actor=ME, addressed=Addressed.mention_bot, chat="oc_g", thread="oc_g:om_i", at=NOW - 60)
    env.intake.receive(t, now=NOW - 60)
    [b] = env.evals.start_ready(NOW - 59)
    env.evals.mark_delivered(b.eval_id, NOW - 58)
    env.evals.decide(b.eval_id, [{"trigger_id": t.id, "kind": "ignore", "reason": "只是道谢", "category": "其他"}], NOW - 50)
    [row] = env.views.missed()["rows"]
    assert row["result"] == "忽略" and row["reason"] == "只是道谢" and row["can_requeue"] is True


def test_ticket_detail_gives_text_only_for_its_own_messages_within_keep(env):
    """来龙去脉：这张工单自己的提问给原文；过了 7 天保留期只说没有；别的消息不在里面。"""
    tid = accept(env)
    other = trig("om_x", actor="ou_stranger_long_id", addressed=Addressed.mention_bot, chat="oc_g",
                 thread="oc_g:om_x", at=NOW - 500, text="别人的原文")
    env.intake.receive(other, now=NOW - 500)
    env.tickets.report(tid, Report(ReportState.ready, "**结论**：好了", NOW - 100), NOW - 100)
    d = env.views.ticket(tid)
    kinds = [e["type"] for e in d["events"]]
    assert kinds == ["ask", "route", "reply", "report", "end"]
    ask, route, ack, report, end = d["events"]
    assert ack["purpose"] == "ack" and ack["text"] == "收到" and ack["sent"] == {"state": "pending", "error": None, "dm": False}
    assert ask["text"] == SECRET and ask["me"] is True
    assert route["label"] == "接单" and route["reason"] == "r" and route["seconds"] == pytest.approx(6.0)
    assert report["text"] == "**结论**：好了" and report["label"] == "结果" and end["reason"] == "completed"
    assert d["ticket"]["short"] == "T-0001" and d["ticket"]["where"] == "研发群" and d["ticket"]["build"] == ""
    assert "别人的原文" not in json.dumps(d, ensure_ascii=False)
    late = env.views.ticket(tid, now=NOW + 7 * 86400)
    assert late["events"][0]["type"] == "ask" and late["events"][0]["text"] is None
    assert SECRET not in json.dumps(late, ensure_ascii=False)
    assert late["events"][3]["text"] == "**结论**：好了"   # 小助手自己的结果还在
    env.intake.purge_text(NOW + 8 * 86400)
    assert env.views.ticket(tid, now=NOW)["events"][0]["text"] is None   # 库里清掉后同样不给
    assert env.views.ticket("nope") is None


def test_ticket_detail_shows_replies_answers_and_pr_state(env):
    tid = accept(env)
    env.tickets.report(tid, Report(ReportState.progress, "在查", NOW - 300, question="用哪个分支？", recommend="release"),
                       NOW - 300)
    with env.store.tx() as tx:
        env.tickets.answer(tx, tid, "用 release", NOW - 200)
    pr = "https://gitee.example.com/osc/_source/r/x/-/pull_requests/9"
    env.tickets.report(tid, Report(ReportState.ready, "开了 PR", NOW - 100, pr=pr), NOW - 100)
    d = env.views.ticket(tid)
    assert [e["type"] for e in d["events"]] == ["ask", "route", "reply", "report", "note", "report"]
    asked, note = d["events"][3], d["events"][4]
    assert asked["question"] == "用哪个分支？" and asked["recommend"] == "release"
    assert asked["sent"] == {"state": "withdrawn", "error": None, "dm": True}   # 群工单的提问私聊本人；还没发出就答了，撤回
    assert note["me"] is True and "用 release" in note["text"]
    assert d["prs"] == [{"url": pr, "label": "!9", "state": "opened"}]
    assert env.views.ticket(tid, now=NOW + 8 * 86400)["events"][4]["text"] is None


def test_workbench_and_lists_never_include_text(env):
    tid = accept(env)
    env.tickets.report(tid, Report(ReportState.blocked, "缺权限", NOW - 100), NOW - 100)
    out = [env.views.home(), env.views.workbench(), env.views.missed(90), env.views.queue(),
           env.views.stats(7), env.views.config(), env.views.stats_csv(7), env.views.reviews()]
    assert SECRET not in json.dumps(out, ensure_ascii=False)
    assert SECRET in json.dumps(env.views.ticket(tid), ensure_ascii=False)   # 只有工单详情给原文


def test_queue_waiting_outbox_and_duplicates(env):
    t = trig("om_q", actor=ME, addressed=Addressed.mention_bot, chat="oc_g", thread="oc_g:om_q", at=NOW - 30)
    env.intake.receive(t, now=NOW - 30)
    env.intake.receive(t, now=NOW - 29)
    q = env.views.queue()
    assert q["waiting"][0]["count"] == 1 and q["duplicates"] == 1 and q["router"]["attach"] == "tmux attach -t pb-router-claude"


def test_stats_empty_range_says_nothing_to_compare(env):
    s = env.views.stats(7)
    assert s["kpi"] == {"tickets": 0, "completed": 0, "quiet": 0, "step_in": 0, "median_s": None, "previous": {},
                        "events_since": None}
    assert len(s["daily"]) == 7 and not s["weekly"] and s["flow"]["asked"] == 0
    assert len(env.views.stats(30)["daily"]) == 30
    s = env.views.stats(90)
    assert len(s["daily"]) == 13 and s["weekly"] and s["daily"][0]["tip"].endswith("起一周")


def _finish(env, msg, opened, took, reason="completed", worker="qa"):
    tid = accept(env, msg, at=opened, worker=worker)
    with env.store.tx() as tx:
        env.tickets.end(tx, tid, reason, env.tickets.load(tx, tid).created_at + took)
    return tid


def test_stats_kpis_follow_review_definitions(env):
    """完成的工单、没再追问、主动介入、时长中位数：口径和每周复盘一致，并与上一期比。"""
    a = _finish(env, "om_a", NOW - 3 * 3600, 60)
    _finish(env, "om_b", NOW - 2 * 3600, 600)
    _finish(env, "om_c", NOW - 3600, 59400, reason="stopped")   # 一张挂了 16.5 小时的：平均值会被拉高，中位数不会
    _finish(env, "om_p1", NOW - 9 * 86400, 120)                 # 上一期
    _finish(env, "om_first", NOW - 20 * 86400, 30)              # 更早：说明上一期开始时已有数据
    env.tickets.events.log("followup", NOW - 3000, ticket="T-0001")
    env.tickets.events.log("owner_step_in", NOW - 2900, ticket="T-0002")
    env.tickets.events.log("ticket_end", NOW - 20 * 86400, ticket="T-0005")   # 事件日志在上一期之前就有
    s = env.views.stats(7, now=NOW + 60000)
    k = s["kpi"]
    assert (k["tickets"], k["completed"], k["quiet"], k["step_in"], k["median_s"]) == (3, 2, 2, 1, 600)
    assert k["previous"] == {"tickets": 1, "completed": 1, "median_s": 120, "quiet": 1, "step_in": 0, "quiet_tickets": 1}
    assert k["events_since"] is None
    from person_bot import review
    week = review.summarize(env.tickets.events.read(NOW - 86400), NOW)   # 复盘对同一段事件的算法
    assert week["tickets"] == k["tickets"] and week["completed"] == k["completed"]
    assert week["step_in"] == k["step_in"] and week["tickets"] - week["followup"] == k["quiet"]
    assert sum(d["tickets"] for d in s["daily"]) == 3
    by = lambda dim: {r["key"]: (r["tickets"], r["completed"], r["median_s"]) for r in s[dim]}
    assert by("by_chat") == {"研发群": (3, 2, 600)} and by("by_worker") == {"qa": (3, 2, 600)}
    assert by("by_person") == {"林晓": (3, 2, 600)} and by("by_cli") == {"claude": (3, 2, 600)}
    # 消息去向的最后一格只数「完成且没再追问」：完成的两张里 T-0001 被追问过，剩一张；一层不会比上一层多
    assert a and s["flow"] == {"asked": 3, "accepted": 3, "missed": 0, "completed": 2, "quiet": 1}
    csv = env.views.stats_csv(7, now=NOW + 60000)
    assert "处理时长中位数（秒）,600" in csv and "会话,研发群,3,2,600" in csv and "类型,qa,3,2,600" in csv


def test_stats_does_not_compare_without_earlier_data(env):
    _finish(env, "om_a", NOW - 3600, 60)
    _finish(env, "om_p", NOW - 9 * 86400, 60)   # 上一期中途才有第一张工单：不够比
    assert env.views.stats(7, now=NOW)["kpi"]["previous"] == {}
    _finish(env, "om_f", NOW - 30 * 86400, 60)
    log = next((env.tickets.events.dir).glob("*.jsonl"))   # 事件日志是后来才开始记的：只留最近两天
    for old in env.tickets.events.dir.glob("*.jsonl"):
        keep = [x for x in old.read_text().splitlines() if json.loads(x)["at"] > NOW - 2 * 86400]
        old.write_text("".join(x + "\n" for x in keep))
    assert log.exists()
    k = env.views.stats(7, now=NOW)["kpi"]
    assert k["previous"] == {"tickets": 1, "completed": 1, "median_s": 60}   # 介入、追问没有那时的事件日志，不比
    assert k["events_since"] is not None and k["events_since"] > NOW - 7 * 86400


def test_stats_flow_counts_only_addressed_messages(env):
    accept(env)
    for i, how in enumerate((Addressed.mention_bot, None)):
        env.intake.receive(trig(f"om_s{i}", actor="ou_stranger_long_id", addressed=how, chat="oc_g",
                                thread=f"oc_g:om_s{i}", at=NOW - 10), now=NOW - 10)
    flow = env.views.stats(7)["flow"]
    assert (flow["asked"], flow["accepted"], flow["missed"]) == (2, 1, 1)
    assert flow["missed"] == env.views.missed(7)["total"]   # 统计页的「没接」和工作台的列表对得上


def test_config_view(env):
    c = env.views.config()
    assert c["config"]["version"] == 2 and c["history"][0]["version"] == 2
    by = {x["name"]: x for x in c["clis"]}  # 每个 CLI 能否当 router 及原因（配置页置灰用）
    assert by["claude"]["router_ok"] and by["claude"]["router_why"] == ""
    assert by["codex"]["router_ok"] is True and by["codex"]["router_why"] == ""
    assert by["dsh"]["router_ok"] is True and by["dsh"]["router_why"] == ""


def test_fill_chat_names(store):
    from person_bot.feishu.poll import fill_chat_names
    with store.tx() as tx:
        tx.kv_set("feishu-chats", {"oc_a": "group", "oc_b": "group", "oc_p": "p2p"})
        tx.kv_set("feishu-chat-names", {"oc_a": "老名字"})
    asked = []

    class Api:
        def chat_name(self, c):
            asked.append(c)
            return "新群"
    assert fill_chat_names(store, Api(), 1.0) == 1 and asked == ["oc_b"]
    with store.tx() as tx:
        assert tx.kv_get("feishu-chat-names") == {"oc_a": "老名字", "oc_b": "新群"}


def test_home_pending_choose_repo(env):
    import dataclasses
    from person_bot.model import Attention
    tid = accept(env)
    with env.store.tx() as tx:
        t = env.tickets.load(tx, tid)
        env.tickets.save(tx, dataclasses.replace(t, waiting="choose_repo",
                                                 attention=Attention("a", "哪个仓库？", None, ("ns/x",))))
    [p] = [p for p in env.views.home()["pending"] if p["kind"] == "choose_repo"]
    assert p["ticket"]["stage_label"] == "等选仓库" and p["ticket"]["question"] == "哪个仓库？"


def test_home_pending_has_choose_repo_card(env, tmp_path):
    import dataclasses
    from person_bot.model import Attention
    code = tmp_path / "code"
    code.mkdir()
    c = env.configs.current()
    env.configs.save({"directories": [d.to_json() for d in c.directories] + [
        {"path": str(code), "kind": "code", "description": "计费", "default_cli": "claude", "worktree": False}]},
        c.version, "t", 0.0)
    from person_bot.model import WorkerKind
    tid = accept(env)
    with env.store.tx() as tx:
        t = env.tickets.load(tx, tid)
        env.tickets.save(tx, dataclasses.replace(t, worker=WorkerKind.coding, directory=None, waiting="choose_repo",
                                                 attention=Attention("a", "哪个仓库？", None, ("ns/x", "ns/y"))))
    [p] = [p for p in env.views.home()["pending"] if p["kind"] == "choose_repo"]
    assert p["candidates"] == ["ns/x", "ns/y"]
    assert p["directories"] == [{"path": str(code), "description": "计费"}]   # 编码工单只列代码目录
    with env.store.tx() as tx:
        env.tickets.save(tx, dataclasses.replace(env.tickets.load(tx, tid), waiting="cloning", attention=None))
    h = env.views.home()
    assert not [p for p in h["pending"] if p.get("ticket", {}).get("id") == tid]


def test_router_failure_visible_even_when_tmux_is_alive(env):
    env.views.router_info = lambda: {"failure": "Router 的 Claude 登录已失效", "token": SECRET}
    assert env.views.home()["health"] == {"state": "degraded", "reasons": ["Router 的 Claude 登录已失效"]}
    env.views.router_info = lambda: {"failure": None}
    assert env.views.home()["health"]["state"] == "ok"


def test_health_shows_repo_error(env):
    assert env.views.home()["health"]["state"] == "ok"
    with env.store.tx() as tx:
        tx.kv_set("gitee-repos-error", {"at": NOW, "error": "x"})
    h = env.views.home()["health"]
    assert h["state"] == "degraded" and "Gitee 仓库列表拉取失败" in h["reasons"]


def test_ticket_row_from_gitee_and_repos_status(env):
    tid = accept(env)
    row = lambda: next(x["ticket"] for x in env.views.workbench()["items"] if x["ticket"]["id"] == tid)
    assert row()["from_gitee"] is False
    with env.store.tx() as tx:
        t = env.tickets.load(tx, tid)
        import dataclasses
        env.tickets.save(tx, dataclasses.replace(t, gitee_repo="a/x", directory="/elsewhere/x"))
        tx.kv_set("gitee-repos", {"at": NOW - 60, "repos": [{}, {}]})
    assert row()["from_gitee"] is True
    assert env.views.config()["repos"] == {"at": NOW - 60, "count": 2}


# ---- 首页：今日候选与最近完成 ----
def _decide(env, kind, at, n=0):
    from person_bot.model import Decision, DecisionKind
    d = Decision(f"d{n}-{kind}-{at}", "e", "oc_g:x", (f"t{n}",), DecisionKind(kind), "r", at, None, None, None)
    with env.store.tx() as tx:
        tx.put("decision", d.id, d.to_json(), at=at)


def _end(env, tid, at, reason="completed"):
    with env.store.tx() as tx:
        env.tickets.end(tx, tid, reason, at)


def test_recent_done_window_and_limit(env):
    ids = [accept(env, f"om_{i}", at=NOW - 47 * 3600 + i * 10) for i in range(12)]
    for i, tid in enumerate(ids):
        _end(env, tid, NOW - 47 * 3600 + 100 + i * 60)
    old = accept(env, "om_old", at=NOW - 60 * 3600)
    _end(env, old, NOW - 49 * 3600)
    done = env.views.home()["recent_done"]
    assert len(done) == 10 and old not in [d["id"] for d in done]
    assert [d["ended_at"] for d in done] == sorted((d["ended_at"] for d in done), reverse=True)
    assert done[0]["id"] == ids[-1]
    d = done[0]
    assert d["worker"] == "qa" and d["title"] == "查客户" and d["where"] == "研发群" and d["who"] == "林晓"
    assert SECRET not in json.dumps(env.views.home(), ensure_ascii=False)


def test_recent_done_result_prefers_pr(env):
    a = accept(env, "om_a", at=NOW - 3000)
    b = accept(env, "om_b", at=NOW - 2900)
    env.tickets.report(a, Report(ReportState.ready, "好了" * 30, NOW - 2000,
                                 pr="https://gitee.example.com/osc/_source/r/x/-/pull_requests/7"), NOW - 2000)
    env.tickets.report(b, Report(ReportState.ready, "结论" * 30, NOW - 1900), NOW - 1900)
    _end(env, a, NOW - 1000)
    _end(env, b, NOW - 900)
    by = {d["id"]: d for d in env.views.home()["recent_done"]}
    assert by[a]["result"] == "PR !7"
    assert by[b]["result"] == ("结论" * 30)[:30]


def test_recent_done_day_labels(env):
    import time
    from person_bot.views import day_start
    midnight = day_start(NOW)
    now = midnight + 30 * 60  # 00:30
    late = accept(env, "om_l", at=midnight - 7200)
    early = accept(env, "om_e", at=midnight - 7100)
    older = accept(env, "om_o", at=midnight - 3 * 86400)
    _end(env, late, midnight - 60)       # 昨天 23:59
    _end(env, early, midnight + 10 * 60)  # 今天 00:10
    _end(env, older, midnight - 40 * 3600)  # 前天 08:00，在 48 小时内
    by = {d["id"]: d["when"] for d in env.views.home(now=now)["recent_done"]}
    assert by[late] == "昨天" and by[early] == "00:10"
    lt = time.localtime(midnight - 40 * 3600)
    assert by[older] == f"{lt.tm_mon}月{lt.tm_mday}日"


def test_workbench_lists_all_recent_tickets_newest_done_first(env):
    """列表不翻页：90 天内的工单都在，已完成按结束时间倒序；更早结束的不再列。"""
    ids = [accept(env, f"om_{i}", at=NOW - 3000 + i * 10) for i in range(25)]
    for i, tid in enumerate(ids):
        _end(env, tid, NOW - 2000 + i)
    old = accept(env, "om_old", at=NOW - 100 * 86400)
    _end(env, old, NOW - 99 * 86400)
    done = groups(env)["done"]
    assert [x["ticket"]["id"] for x in done] == ids[::-1]


def test_fill_user_names_and_who(env):
    from person_bot.feishu.poll import fill_user_names
    with env.store.tx() as tx:
        tx.kv_set("feishu-chats", {"oc_a": "group", "oc_b": "group", "oc_p": "p2p"})
        tx.kv_set("feishu-user-names", {"ou_old": "老人 laoren"})

    class Api:
        def chat_members(self, c):
            if c == "oc_b":
                raise RuntimeError("群不可达")
            return {"ou_jy": "周航 hangzhou1", "ou_x": "外包"}
    assert fill_user_names(env.store, Api(), 1.0) == 2
    env.views._load()
    assert env.views._who("ou_jy") == "hangzhou1 周航"      # 域账号在前
    assert env.views._who("ou_old") == "laoren 老人"       # 失败的群不清掉旧名字
    assert env.views._who("ou_x") == "外包"                # 没有域账号就原样
    assert env.views._who("ou_unknown_123456").endswith("…")


def test_config_reports_router_launch_settings_without_token(env):
    env.views.router_info = lambda: {'cli': 'claude', 'session': 'pb-router-claude', 'model': '', 'effort': '', 'token': 'private-token'}
    env.configs.save({'router_model': 'opus'}, env.configs.current().version, 'model', NOW)
    data = env.views.config()
    assert data['router_runtime']['pending'] is True
    assert data['router_runtime']['session'] == 'pb-router-claude'
    assert 'private-token' not in json.dumps(data)
    assert env.views.queue()['router']['attach'] == 'tmux attach -t pb-router-claude'


def test_home_shows_report_router_never_received(env):
    tid = accept(env)
    with env.store.tx() as tx:
        tx.kv_set("relay-dropped", [{"msg_id": "rp-x-1", "kind": "report", "ref": {"ticket_id": tid},
                                     "text": "[msg:rp-x-1] 报告", "at": NOW - 30}])
    [p] = [p for p in env.views.home()["pending"] if p["kind"] == "relay"]
    assert p["msg_id"] == "rp-x-1" and p["ticket"]["id"] == tid and p["since"] == NOW - 30


def test_home_shows_stalled_worker_until_activity_resumes(env):
    from person_bot.model import Assignment, AssignmentState
    tid = accept(env)
    with env.store.tx() as tx:
        env.tickets.assignment_started(tx, tid, Assignment("a1", AssignmentState.running, NOW - 1500, None, False,
                                                           session="pb-worker-claude-T-0001", cli="claude",
                                                           token="tk", turn_started_at=NOW - 1500))
        tx.kv_set(f"stall:{tid}", {"assignment": "a1", "turn": NOW - 1500, "at": NOW - 200, "error": "API Error: 529"})
    [p] = [p for p in env.views.home()["pending"] if p["kind"] == "stalled"]
    assert p["ticket"]["id"] == tid and p["error"] == "API Error: 529" and p["since"] == NOW - 1500
    with env.store.tx() as tx:                       # 之后有了新活动：不再显示
        env.tickets.assignment_update(tx, tid, active_at=NOW - 100)
    assert not [p for p in env.views.home()["pending"] if p["kind"] == "stalled"]
    with env.store.tx() as tx:                       # 旧回合的预警不算
        env.tickets.assignment_update(tx, tid, turn_started_at=NOW - 50, active_at=None)
    assert not [p for p in env.views.home()["pending"] if p["kind"] == "stalled"]


def test_config_lists_groups_with_facts_settings_and_recent_tickets(env):
    tid = accept(env)                      # 话题在 oc_g
    with env.store.tx() as tx:
        tx.kv_set("feishu-groups", {"oc_g": {"joined_at": NOW - 900, "added_by": ME, "left_at": None, "left_reason": None,
                                             "seen_at": NOW - 60},
                                    "oc_left": {"joined_at": None, "added_by": None, "left_at": NOW - 30,
                                                "left_reason": "removed", "seen_at": NOW - 10}})
        tx.kv_set("feishu-groups-reconcile", {"at": NOW - 5, "ok": True, "count": 1, "added": [], "left": []})
    data = env.views.config()
    rows = data["groups"]
    assert [r["chat_id"] for r in rows] == ["oc_g", "oc_left"]   # 在群的排前面
    g = rows[0]
    assert g["name"] == "研发群" and g["added_by"] == env.views._who(ME) and g["open_tickets"] == 1
    assert g["recent"][0]["title"] and g["recent"][0]["open"] is True
    assert rows[1]["left_reason"] == "removed"
    assert data["groups_reconcile"]["ok"] is True


def test_owner_todo_shows_in_pending_until_owner_replies_done_in_dm(env):
    """worker 留给本人的事：进后台「工作台」；本人私聊回「已处理」后消失，并收到一句回执。"""
    from conftest import trig
    from person_bot.model import Addressed, Report, ReportState
    t0 = trig("om_todo", actor=ME, addressed=Addressed.mention_bot)
    with env.store.tx() as tx:
        tx.put("trigger", t0.id, t0.to_json(), at=t0.at)
        t = env.tickets.accept(tx, trigger=t0, policy_version=1, now=10.0, item={
            "eval_id": "ev-todo", "worker": "qa", "cli": "claude", "title": "改脚本", "category": "其他"})
    env.tickets.report(t.id, Report(ReportState.ready, "结论", 20.0, owner_todo="确认对外口径"), 20.0)
    pending = [p for p in env.views.home(30.0)["pending"] if p["kind"] == "owner_todo"]
    assert len(pending) == 1 and pending[0]["text"] == "确认对外口径" and pending[0]["short"] == "T-0001"
    assert pending[0]["options"] == ["已处理", "不处理"]                  # 页面按这两个选项画按钮

    # 普通私聊不算回执
    assert env.intake.receive(trig("om_chat", actor=ME, chat_type="p2p", text="已处理的那个问题再看下", at=40.0), 40.0) != "owner-todo"
    assert env.intake.receive(trig("om_done", actor=ME, chat_type="p2p", text="确认", at=50.0), 50.0) == "owner-todo"
    assert [p for p in env.views.home(60.0)["pending"] if p["kind"] == "owner_todo"] == []
    with env.store.tx() as tx:
        notices = [r["text"] for r in tx.select("outbox") if r["purpose"] == "notice"]
    assert any("T-0001 已按「已处理」处理" in x for x in notices)


@pytest.mark.parametrize("said,choice", [("1", 0), ("确认", 0), ("同意", 0), ("放行", 0), ("好的", 0), ("OK", 0),
                                         ("1 T-0001", 0), ("放行，发给对方", 0),
                                         ("2", 1), ("不发", 1), ("拒绝", 1), ("T-0001 2", 1)])
def test_owner_dm_quick_replies_pick_one_of_two_options(env, said, choice):
    from conftest import trig
    from person_bot.model import Addressed, Report, ReportState
    t0 = trig("om_q", actor=ME, addressed=Addressed.mention_bot)
    with env.store.tx() as tx:
        tx.put("trigger", t0.id, t0.to_json(), at=t0.at)
        t = env.tickets.accept(tx, trigger=t0, policy_version=1, now=10.0, item={
            "eval_id": "ev-q", "worker": "qa", "cli": "claude", "title": "发文件", "category": "其他"})
        env.tickets.add_owner_todo(tx, t, "文件 db.env 被拦下，是否放行？", 20.0, options=("放行，发给对方", "不发"),
                                   action={"type": "file", "path": "/tmp/none/db.env", "name": "db.env"})
    assert env.intake.receive(trig("om_r", actor=ME, chat_type="p2p", text=said, at=50.0), 50.0) == "owner-todo"
    with env.store.tx() as tx:
        todo = (tx.kv_get("owner-todos") or [])[-1]
        released = tx.kv_get("file-releases") or []
    assert todo["choice"] == choice and todo["done_at"] == 50.0
    assert len(released) == (1 if choice == 0 else 0)


def test_workbench_carries_page_build_and_version_for_auto_reload(env):
    from person_bot import version
    w = env.views.workbench(1.0)
    assert w["build"] > 0 and w["version"] == {"text": version.TEXT, "stale": False}


@pytest.mark.parametrize("ambiguous", [False, True])
def test_boundary_old_or_ambiguous_reply_cannot_release_a_file(env, ambiguous):
    tid = accept(env)
    with env.store.tx() as tx:
        t = env.tickets.load(tx, tid)
        if ambiguous:
            env.tickets.add_owner_todo(tx, t, "确认需求", NOW-10)
        env.tickets.add_owner_todo(tx, t, "是否放行文件", NOW-5,
                                   options=("放行", "拒绝"), action={"type":"file","path":"/tmp/demo"})
    env.intake.receive(trig("om_new", actor=ME, chat_type="p2p", text="同意", at=NOW if ambiguous else NOW-7), NOW)
    with env.store.tx() as tx:
        assert not tx.kv_get("file-releases")
        assert len(env.tickets.open_owner_todos(tx)) == 1 + int(ambiguous)
