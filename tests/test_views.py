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
from person_bot.views import Views, p95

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
    tk = Tickets(store, configs, fx, ob)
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
    assert h["today"]["tickets"] == 1 and h["today"]["router_avg"] == pytest.approx(6.0)
    assert h["slots"] == {"auto": {"limit": 4, "used": 1}, "human": {"limit": 2, "used": 0}}
    assert h["health"]["state"] == "ok" and h["policy_version"] == 2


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


def test_tickets_filters(env):
    accept(env, "om_1")
    accept(env, "om_2", worker="summary")
    assert len(env.views.tickets_page({})["rows"]) == 2
    assert [r["worker"] for r in env.views.tickets_page({"worker": "summary"})["rows"]] == ["summary"]
    assert len(env.views.tickets_page({"search": "t-0001"})["rows"]) == 1
    assert env.views.tickets_page({"state": "queued"})["rows"][0]["stage_label"] == "排队"


def test_conversations_summary_only(env):
    accept(env)
    stranger = trig("om_s", actor="ou_stranger_long_id", addressed=Addressed.mention_bot, chat="oc_p",
                    chat_type="p2p", thread="oc_p:om_s", at=NOW - 10)
    env.intake.receive(stranger, now=NOW - 10)
    rows = env.views.conversations({})["rows"]
    assert rows[0]["result"] == "已拦下" and rows[0]["where"] == "私聊" and rows[0]["who"].endswith("…")
    assert rows[1]["result"] == "接单" and rows[1]["category"] == "咨询" and rows[1]["ticket"] == "T-0001"
    assert rows[1]["how"] == "@bot" and rows[1]["where"] == "研发群"


def test_queue_waiting_outbox_and_duplicates(env):
    t = trig("om_q", actor=ME, addressed=Addressed.mention_bot, chat="oc_g", thread="oc_g:om_q", at=NOW - 30)
    env.intake.receive(t, now=NOW - 30)
    env.intake.receive(t, now=NOW - 29)
    q = env.views.queue()
    assert q["waiting"][0]["count"] == 1 and q["duplicates"] == 1 and q["router"]["attach"] == "tmux attach -t pb-router-claude"


def test_stats_and_empty_range(env):
    s = env.views.stats(7)
    assert s["kpi"]["success_rate"] is None and s["kpi"]["router_p95"] is None and len(s["daily"]) == 7
    tid = accept(env)
    env.tickets.report(tid, Report(ReportState.ready, "好了", NOW - 100), NOW - 100)
    s = env.views.stats(30)
    assert s["kpi"]["success_rate"] == 1.0 and s["by_person"][0]["key"] == "林晓" and len(s["daily"]) == 30
    assert sum(d["tickets"] for d in s["daily"]) == 1
    csv = env.views.stats_csv(7)
    assert "worker" in csv and "qa" in csv


def test_p95():
    assert p95([]) is None and p95([5]) == 5 and p95(list(range(1, 101))) == 95


def test_views_never_include_text(env):
    tid = accept(env)
    env.tickets.report(tid, Report(ReportState.blocked, "缺权限", NOW - 100), NOW - 100)
    out = [env.views.home(), env.views.tickets_page({}), env.views.conversations({}), env.views.queue(),
           env.views.stats(7), env.views.config(), env.views.stats_csv(7)]
    assert SECRET not in json.dumps(out, ensure_ascii=False)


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
    row = next(r for r in env.views.tickets_page({})["rows"] if r["id"] == tid)
    assert row["from_gitee"] is False
    with env.store.tx() as tx:
        t = env.tickets.load(tx, tid)
        import dataclasses
        env.tickets.save(tx, dataclasses.replace(t, gitee_repo="a/x", directory="/elsewhere/x"))
        tx.kv_set("gitee-repos", {"at": NOW - 60, "repos": [{}, {}]})
    row = next(r for r in env.views.tickets_page({})["rows"] if r["id"] == tid)
    assert row["from_gitee"] is True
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


def test_home_today_candidates_counts(env):
    for i in range(2):
        _decide(env, "accept", NOW - 100, i)
    for i in range(3):
        _decide(env, "ignore", NOW - 100, 10 + i)
    _decide(env, "unavailable", NOW - 100, 20)
    _decide(env, "accept", NOW - 86400, 30)  # 昨天
    assert env.views.home()["today_candidates"] == {"accepted": 2, "ignored": 3}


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


def test_tickets_page_paginates(env):
    for i in range(25):
        accept(env, f"om_{i}", at=NOW - 3000 + i * 10)
    p2 = env.views.tickets_page({"page": "2", "size": "20"})
    assert len(p2["rows"]) == 5 and p2["total"] == 25 and p2["page"] == 2 and p2["size"] == 20
    assert len(env.views.tickets_page({})["rows"]) == 10  # 默认每页 10 条
    # 总数按筛选后算
    assert env.views.tickets_page({"search": "t-0001"})["total"] == 1


def test_conversations_paginates(env):
    for i in range(25):
        env.intake.receive(trig(f"om_c{i}", actor=ME, addressed=Addressed.mention_bot, chat="oc_g",
                                thread=f"oc_g:om_c{i}", at=NOW - 1000 + i), now=NOW - 1000 + i)
    first = env.views.conversations({})
    assert len(first["rows"]) == 10 and first["total"] == 25
    p2 = env.views.conversations({"page": "2", "size": "20"})
    assert len(p2["rows"]) == 5 and p2["rows"][0]["at"] < first["rows"][-1]["at"]


def test_page_params_clamped(env):
    accept(env)
    for fn in (env.views.tickets_page, env.views.conversations):
        r = fn({"size": "1000", "page": "abc"})
        assert r["size"] == 100 and r["page"] == 1
        r = fn({"size": "0", "page": "-3"})
        assert r["size"] == 1 and r["page"] == 1
        assert fn({"size": "x"})["size"] == 10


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


def test_conversation_rows_carry_group_chat_for_linking(env):
    accept(env)
    rows = env.views.conversations({})["rows"]
    assert rows and rows[0]["chat"] == "oc_g"


def test_owner_todo_shows_in_pending_until_owner_replies_done_in_dm(env):
    """worker 留给本人的事：进后台「待处理」；本人私聊回「已处理」后消失，并收到一句回执。"""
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


def test_home_carries_page_build_for_auto_reload(env):
    assert env.views.home(1.0)["build"] > 0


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
