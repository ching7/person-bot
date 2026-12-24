import pytest
from tests.conftest import ME, trig
from tests.test_views import NOW, accept, env as venv  # noqa: F401

from person_bot.admin import Admin
from person_bot.config import OWNER_OPEN_ID
from person_bot.model import Addressed, TicketState
from person_bot.router.commands import RouterCommands
from person_bot.store import is_paused


@pytest.fixture
def env(venv):
    e = venv
    e.admin = Admin(e.store, e.evals, e.tickets, clock=lambda: NOW, configs=e.configs, outbox=e.outbox,
                    relay=e.relay, views=e.views,
                    router_commands=RouterCommands(e.store, e.configs, e.evals, e.tickets, e.outbox, clock=lambda: NOW),
                    probe=lambda name: [{"name": name or "all"}])
    return e


def owner_list(*extra):
    return [{"name": "林晓", "open_id": OWNER_OPEN_ID, "gitee": "linxiao"}, *extra]


def test_save_config_triggers_policy_chain(env):
    # 发起人 ME 不在新白名单里 → 他的活工单收到规则变更；研判中的批次作废重排；router 收到规则卡片
    tid = accept(env)
    t = trig("om_e", actor=ME, addressed=Addressed.mention_bot, chat="oc_g", thread="oc_g:om_e", at=NOW - 5)
    env.intake.receive(t, now=NOW - 5)
    [b] = env.evals.start_ready(NOW - 4)
    code, res = env.admin.post("config", {"changes": {"whitelist": owner_list()}, "base_version": 2, "note": "收紧"})
    assert code == 200 and res["version"] == 3
    with env.store.tx() as tx:
        tk = env.tickets.load(tx, tid)
        row = tx.get("thread", "oc_g:om_e")
    assert any(i.kind == "policy_changed" for i in tk.inputs)
    assert row["evaluating"] is None and t.id in row["pending"]
    assert any(p["msg_id"] == "pol-3" for p in env.relay.pending())


def test_save_config_conflict_409(env):
    env.admin.post("config", {"changes": {"slots_auto": 5}, "base_version": 2})
    code, res = env.admin.post("config", {"changes": {"slots_auto": 6}, "base_version": 2})
    assert code == 409 and "v3" in res["error"]


def test_config_rejects_unknown_keys_and_bad_values(env):
    assert env.admin.post("config", {"changes": {"bot_app_id": "x"}, "base_version": 2})[0] == 400
    assert env.admin.post("config", {"changes": {"slots_auto": -1}, "base_version": 2})[0] == 400


def test_owner_cannot_be_removed(env):
    code, res = env.admin.post("config", {"changes": {"whitelist": [{"name": "王", "open_id": "ou_w"}]},
                                          "base_version": 2})
    assert code == 400 and "本人" in res["error"]
    code, res = env.admin.post("config", {"changes": {"whitelist": owner_list({"name": "王", "open_id": "x1"})},
                                          "base_version": 2})
    assert code == 400 and "ou_" in res["error"]


def test_stop_and_retry(env):
    tid = accept(env)
    assert env.admin.post("retry", {"ticket_id": tid})[0] == 200
    assert env.admin.post("stop", {"ticket_id": tid})[0] == 200
    with env.store.tx() as tx:
        t = env.tickets.load(tx, tid)
    assert t.state == TicketState.ended and t.stopped_by_person
    assert env.admin.post("retry", {"ticket_id": tid})[0] == 400


def test_requeue_and_dismiss_unavailable(env):
    t = trig("om_u", actor=ME, addressed=Addressed.mention_bot, chat="oc_g", thread="oc_g:om_u", at=NOW - 50)
    env.intake.receive(t, now=NOW - 50)
    [b] = env.evals.start_ready(NOW - 49)
    with env.store.tx() as tx:
        env.evals._unavailable(tx, b.thread, tx.get("thread", b.thread), "timeout", NOW - 40, requeue=False)
        tx.put("thread", b.thread, {**tx.get("thread", b.thread), "evaluating": None}, active=0)
    [card] = [p for p in env.views.home()["pending"] if p["kind"] == "unavailable"]
    code, _ = env.admin.post("requeue", {"trigger_ids": card["trigger_ids"], "decision_id": card["decision_id"]})
    assert code == 200
    with env.store.tx() as tx:
        assert t.id in tx.get("thread", "oc_g:om_u")["pending"]
    assert not [p for p in env.views.home()["pending"] if p["kind"] == "unavailable"]


def test_outbox_retry_and_drop(env):
    with env.store.tx() as tx:
        env.outbox.queue(tx, key="k1", ticket_id=None, worker=None, channel="oc_g:om_1", purpose="ack", text="收到",
                         reply_to="om_1", now=NOW)
    for _ in range(3):
        env.outbox.failed("k1", "boom", NOW)
    assert [p for p in env.views.home()["pending"] if p["kind"] == "outbox"]
    assert env.admin.post("outbox-retry", {"key": "k1"})[0] == 200
    assert [r["key"] for r in env.outbox.sendable(NOW)] == ["k1"]
    assert env.admin.post("outbox-drop", {"key": "k1"})[0] == 200
    assert env.outbox.sendable(NOW) == []


def test_pause_toggle(env):
    env.admin.post("pause", {"on": True})
    with env.store.tx() as tx:
        assert is_paused(tx)
    env.admin.post("pause", {"on": False})
    with env.store.tx() as tx:
        assert not is_paused(tx)


def test_rollback(env):
    env.admin.post("config", {"changes": {"slots_auto": 7}, "base_version": 2})
    code, res = env.admin.post("rollback", {"version": 2, "base_version": 3})
    assert code == 200 and env.configs.current().slots_auto == 4 and res["version"] == 4


def test_get_pages_and_probe(env):
    for page in ("home", "workbench", "missed", "stats", "config", "reviews", "version"):
        assert env.admin.get(page, {})[0] == 200, page
    for gone in ("tickets", "conversations", "queue"):   # 改版后并进了 workbench、missed
        assert env.admin.get(gone, {})[0] == 404, gone
    assert env.admin.post("directories", {"directories": []})[0] == 404   # 工作目录并进了 config
    tid = accept(env)
    assert env.admin.get("ticket", {"id": tid})[1]["ticket"]["id"] == tid
    assert env.admin.get("ticket", {"id": "nope"})[0] == 404 and env.admin.get("ticket", {})[0] == 404
    assert isinstance(env.admin.get("stats.csv", {"days": "30"})[1], str)
    assert env.admin.get("nope", {})[0] == 404
    assert env.admin.post("probe", {"name": "git"})[1] == {"clis": [{"name": "git"}]}


def test_end_ticket(env):
    tid = accept(env)
    assert env.admin.post("end", {"ticket_id": tid})[0] == 200
    with env.store.tx() as tx:
        t = env.tickets.load(tx, tid)
    assert t.state == TicketState.ended and t.end_reason == "completed" and not t.stopped_by_person


def test_router_cli_editable_and_checked(env):
    """三种已实现的 router 可以保存，未知 CLI 仍拒绝。"""
    for cli in ("dsh", "codex", "claude"):
        code, res = env.admin.post("config", {"changes": {"router_cli": cli}, "base_version": env.configs.current().version})
        assert code == 200 and env.configs.current().router_cli == cli
    assert env.admin.post("config", {"changes": {"router_cli": "missing"}, "base_version": env.configs.current().version})[0] == 400


def test_config_rejects_relative_repos_root(env, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "rel").mkdir()
    before = env.configs.current().repos_root
    code, res = env.admin.post("config", {"changes": {"repos_root": "rel"}, "base_version": 2})
    assert (code, res["error"]) == (400, "仓库根目录必须是绝对路径")
    assert env.configs.current().repos_root == before


def test_config_saves_repos_root(env, tmp_path):
    code, res = env.admin.post("config", {"changes": {"repos_root": str(tmp_path / "nope")}, "base_version": 2})
    assert code == 400 and "目录不存在" in res["error"]
    (tmp_path / "repos").mkdir()
    code, res = env.admin.post("config", {"changes": {"repos_root": str(tmp_path / "repos")}, "base_version": 2})
    assert code == 200 and env.configs.current().repos_root == str(tmp_path / "repos")


def test_refresh_repos_endpoint(env):
    from person_bot.repos import RepoCatalog

    class Api:
        def list_repos(self, page, per_page):
            return [{"path_with_namespace": "a/x", "description": "", "http_url_to_repo": "u",
                     "last_activity_at": "2026"}], 1

    import threading
    free = []

    def probe_tx():
        with env.store.tx():
            free.append(True)

    cat = RepoCatalog(env.store, env.configs, Api())
    orig = cat._fetch

    def fetch():  # 拉取期间别的线程应能立刻开事务：说明处理器没把拉取包在 tx 里
        th = threading.Thread(target=probe_tx)
        th.start()
        th.join(2)
        return orig()
    cat._fetch = fetch
    env.tickets.repos = cat
    code, res = env.admin.post("repos/refresh", {})
    assert code == 200 and res["count"] == 1 and res["at"] == NOW and res["error"] is None
    assert free == [True]


class FakeTmux:
    def __init__(self, live=(), attached=()):
        self.live, self.att, self.killed = set(live), set(attached), []

    def has(self, s): return s in self.live
    def attached(self, s): return s in self.att
    def sessions(self): return set(self.live)

    def kill(self, s):
        self.killed.append(s)
        self.live.discard(s)


def _with_session(env, tid, session="pb-t1"):
    from person_bot.model import Assignment, AssignmentState
    with env.store.tx() as tx:
        env.tickets.assignment_started(tx, tid, Assignment("a1", AssignmentState.running, NOW - 100, None, False,
                                                           session=session))


def test_close_session_only_for_ended_and_unattached(env):
    tid = accept(env)
    _with_session(env, tid)
    env.admin.tmux = fake = FakeTmux(live={"pb-t1"}, attached={"pb-t1"})
    assert env.admin.post("close-session", {"ticket_id": tid})[0] == 400   # 还没结束
    env.admin.post("stop", {"ticket_id": tid})
    assert env.admin.post("close-session", {"ticket_id": tid})[0] == 409   # 有人连着
    fake.att.clear()
    code, res = env.admin.post("close-session", {"ticket_id": tid})
    assert code == 200 and fake.killed == ["pb-t1"]
    code, res = env.admin.post("close-session", {"ticket_id": tid})        # 已经不在：幂等
    assert code == 200 and res["how"] == "会话已经不在了"


def test_workbench_marks_live_sessions_and_records_build(env):
    from person_bot import version
    tid = accept(env)
    _with_session(env, tid)
    env.views.sessions = lambda: {"pb-t1"}
    [item] = env.views.workbench()["items"]
    assert item["ticket"]["session_alive"] and item["ticket"]["build"] == version.TEXT   # 开始执行时记下版本
    assert env.views.ticket(tid)["ticket"]["session_alive"]
    env.views.sessions = set
    assert not env.views.workbench()["items"][0]["ticket"]["session_alive"]


def test_old_ticket_without_build_field_still_loads(env):
    """旧数据没有 build 字段：照常读，显示时为空。"""
    tid = accept(env)
    with env.store.tx() as tx:
        row = tx.get("ticket", tid)
        row.pop("build")
        tx.put("ticket", tid, row, open=1, created_at=row["created_at"])
    assert env.views.workbench()["items"][0]["ticket"]["build"] == ""
    assert env.views.ticket(tid)["ticket"]["build"] == ""


def test_people_search_keeps_duplicate_names_and_resolves_verified_account(env):
    from types import SimpleNamespace
    env.admin.feishu_api = SimpleNamespace(chat_members=lambda chat: {
        "ou_a": "王磊 wanglei", "ou_b": "王磊 wanglei2", "ou_c": "李明 liming"})
    env.admin.gitee_api = SimpleNamespace(user=lambda account: {"username": account} if account == "wanglei" else None)
    with env.store.tx() as tx:
        tx.kv_set("feishu-chats", {"oc_g": "group", "oc_dm": "p2p"})
    code, result = env.admin.get("people", {"q": "王磊"})
    assert code == 200 and len(result["people"]) == 2
    assert {p["open_id"] for p in result["people"]} == {"ou_a", "ou_b"}
    code, selected = env.admin.get("person", {"open_id": "ou_a"})
    assert code == 200 and selected["person"] == {"name": "王磊", "open_id": "ou_a", "gitee": "wanglei"}
    code, selected = env.admin.get("person", {"open_id": "ou_b"})
    assert code == 200 and selected["person"]["gitee"] is None
    assert selected["warning"]


def test_people_lookup_never_accepts_unknown_id(env):
    code, result = env.admin.get("person", {"open_id": "ou_unknown"})
    assert code == 404


def test_conversation_config_saved_and_read_back(env):
    changes = {"group_window_s": 900, "followup_window_s": 3600,
               "group_context_window_s": 7200, "group_context_rounds": 5}
    code, _ = env.admin.post("config", {"changes": changes, "base_version": env.configs.current().version})
    assert code == 200
    code, result = env.admin.get("config", {})
    assert code == 200
    assert {key: result["config"][key] for key in changes} == changes



def test_router_launch_policy_notice_uses_card_id_for_relay_confirmation(env):
    current = env.configs.current()
    code, result = env.admin.post("config", {"changes": {"router_cli": current.router_cli, "router_model": "new-model",
                                                    "router_effort": current.router_effort},
                                  "base_version": current.version})
    assert code == 200
    pending = env.relay.pending()
    assert pending[-1]["msg_id"] == f"pol-{result['version']}"
    assert pending[-1]["text"].startswith(f"[msg:pol-{result['version']}]")


def test_relay_dropped_retry_and_dismiss(env):
    with env.store.tx() as tx:
        tx.kv_set("relay-dropped", [
            {"msg_id": "rp-a-1", "kind": "report", "ref": {"ticket_id": "a"}, "text": "[msg:rp-a-1] 报告 a", "at": 1.0},
            {"msg_id": "rp-b-1", "kind": "report", "ref": {"ticket_id": "b"}, "text": "[msg:rp-b-1] 报告 b", "at": 2.0}])
    assert env.admin.post("relay-retry", {"msg_id": "rp-a-1"}) == (200, {"ok": True})
    [again] = env.relay.pending()
    assert again["msg_id"] != "rp-a-1" and again["kind"] == "report" and again["ref"] == {"ticket_id": "a"}
    assert again["text"] == f"[msg:{again['msg_id']}] 报告 a"   # 新 id 才能按会话记录确认送达
    assert env.admin.post("relay-dismiss", {"msg_id": "rp-b-1"}) == (200, {"ok": True})
    with env.store.tx() as tx:
        assert tx.kv_get("relay-dropped") == []
    assert env.admin.post("relay-retry", {"msg_id": "rp-a-1"})[0] == 400   # 已处理过的不能再发


def test_team_delivery_change_does_not_void_evaluations(env):
    t = trig("om_td", actor=ME, addressed=Addressed.mention_bot, chat="oc_g", thread="oc_g:om_td", at=NOW - 5)
    env.intake.receive(t, now=NOW - 5)
    [b] = env.evals.start_ready(NOW - 4)
    v = env.configs.current().version
    assert env.admin.post("config", {"changes": {"team_delivery": "PR 附截图"}, "base_version": v})[0] == 200
    assert env.evals.outstanding() and not env.relay.pending()
    assert env.admin.post("config", {"changes": {"team_scope": "只接消保平台"}, "base_version": v + 1})[0] == 200
    assert not env.evals.outstanding()
    [card] = env.relay.pending()
    assert "只接消保平台" in card["text"]


def test_prompt_preview_composes_unsaved_changes(env):
    code, data = env.admin.post("prompt-preview", {"changes": {"team_communication": "说话简短", "team_delivery": "附截图"}})
    assert code == 200
    assert "说话简短" in data["router"] and "附截图" not in data["router"]
    assert set(data["workers"]) == {"coding", "qa", "summary"}
    assert "说话简短" in data["workers"]["qa"] and "附截图" in data["workers"]["coding"]
    assert env.configs.current().team_communication == ""   # 预览不保存


def test_group_settings_must_reference_known_groups(env):
    v = env.configs.current().version
    code, data = env.admin.post("config", {"changes": {"groups": [{"chat_id": "oc_unknown"}]}, "base_version": v})
    assert code == 400 and "oc_unknown" in data["error"]
    with env.store.tx() as tx:
        tx.kv_set("feishu-chats", {"oc_g": "group"})
    assert env.admin.post("config", {"changes": {"groups": [{"chat_id": "oc_g", "receive": "off"}]},
                                     "base_version": v})[0] == 200


def test_reconcile_groups_now(env):
    calls = []
    env.admin.reconcile = lambda now: calls.append(now) or {"ok": True, "count": 3, "added": [], "left": []}
    assert env.admin.post("groups/reconcile", {}) == (200, {"ok": True, "count": 3, "added": [], "left": []})
    assert calls == [NOW]


def _env_row(**kw):
    return {"name": "staging", "host": "10.0.0.49", "user": "root", "port": 22, "key": "", "note": ""} | kw


def test_environments_saved_and_key_checked(env, tmp_path):
    key = tmp_path / "id_test"
    key.write_text("x")
    key.chmod(0o644)
    code, res = env.admin.post("config", {"changes": {"environments": [_env_row(key=str(key))]}, "base_version": 2})
    assert code == 400 and "chmod 600" in res["error"]  # ssh 会拒绝权限过宽的私钥
    code, res = env.admin.post("config", {"changes": {"environments": [_env_row(key=str(tmp_path / "none"))]}, "base_version": 2})
    assert code == 400 and "不存在" in res["error"]
    code, res = env.admin.post("config", {"changes": {"environments": [_env_row(key="id_rsa")]}, "base_version": 2})
    assert code == 400 and "绝对路径" in res["error"]
    key.chmod(0o600)
    code, res = env.admin.post("config", {"changes": {"environments": [_env_row(key=str(key), name=" staging ")]}, "base_version": 2})
    assert code == 200
    [e] = env.configs.current().environments
    assert e.name == "staging" and e.key == str(key)
    # 只影响之后启动的 worker：不作废研判、不发规则变更卡
    assert not any(p["msg_id"] == f"pol-{res['version']}" for p in env.relay.pending())


def test_environments_reject_pasted_key_and_bad_values(env):
    pasted = "-----BEGIN OPENSSH PRIVATE KEY-----\nabc"
    for row, word in ((_env_row(key=pasted), "私钥内容"), (_env_row(host=""), "不能为空"), (_env_row(port=0), "端口")):
        code, res = env.admin.post("config", {"changes": {"environments": [row]}, "base_version": 2})
        assert code == 400 and word in res["error"], res
    code, res = env.admin.post("config", {"changes": {"environments": [_env_row(), _env_row()]}, "base_version": 2})
    assert code == 400 and "重复" in res["error"]


def test_environment_test_and_keygen_endpoints(env, tmp_path, monkeypatch):
    from person_bot import environments
    monkeypatch.setattr(environments, "KEY_DIR", tmp_path / "keys")
    code, res = env.admin.post("env-keygen", {"environment": _env_row(host=" 10.1.2.3 ", port="22")})
    assert code == 200 and res["key"].endswith("root_10.1.2.3_ed25519") and "ssh-copy-id" in res["copy_id"]
    assert env.admin.post("env-keygen", {"environment": _env_row(host="")})[0] == 400
    code, res = env.admin.post("env-test", {"environment": _env_row(key=str(tmp_path / "none"))})
    assert code == 200 and not res["ok"] and "不存在" in res["detail"]  # 私钥问题先说清，不去连
    calls = []
    monkeypatch.setattr("person_bot.admin.check", lambda e: calls.append(e) or {"ok": True, "detail": "登录成功"})
    code, res = env.admin.post("env-test", {"environment": _env_row(key=res and "", port="2200")})
    assert res["ok"] and calls[0].port == 2200


# ---- 后台回答工单的问题；飞书话题里有人回复时同步清掉「等你回答」 ----
def _asking(env):
    from person_bot.model import Report, ReportState
    tid = accept(env)
    env.tickets.report(tid, Report(ReportState.progress, "", NOW - 50, question="是哪个环境？"), NOW - 50)
    assert [p["kind"] for p in env.views.home(NOW)["pending"]] == ["answer"]
    return tid


def test_answer_from_admin_goes_to_worker_once(env):
    tid = _asking(env)
    assert env.admin.post("answer", {"ticket_id": tid, "text": "  "})[0] == 400
    assert env.admin.post("answer", {"ticket_id": tid, "text": " 生产环境 "}) == (200, {"ok": True})
    with env.store.tx() as tx:
        t = env.tickets.load(tx, tid)
        effects = [e["key"] for e in tx.select("effect", "kind='delivery'")]
    last = t.inputs[-1]
    assert t.attention is None and last.owned and "是哪个环境？" in last.text and last.text.endswith("：生产环境")
    assert last.id in effects
    assert env.views.home(NOW)["pending"] == []
    assert env.admin.post("answer", {"ticket_id": tid, "text": "再答一次"})[0] == 409


def test_reply_in_feishu_thread_clears_waiting_answer(env):
    tid = _asking(env)
    reply = trig("om_reply", actor=ME, chat="oc_g", thread="oc_g:om_1", at=NOW - 10, text="生产环境")
    assert env.intake.receive(reply, now=NOW - 10) == "delivered"
    with env.store.tx() as tx:
        assert env.tickets.load(tx, tid).attention is None
    assert env.views.home(NOW)["pending"] == []
    assert env.admin.post("answer", {"ticket_id": tid, "text": "晚了"})[0] == 409


@pytest.mark.parametrize("revoke", [False, True])
def test_boundary_paused_followup_rechecks_authority_before_resuming(env, revoke):
    tid = accept(env)
    with env.store.tx() as tx:
        env.tickets.end(tx, tid, "completed", NOW - 10)
    env.admin.post("pause", {"on": True})
    tr = trig("om_late", actor=ME, addressed=Addressed.mention_bot, chat="oc_g", thread="oc_g:om_1", at=NOW)
    env.intake.receive(tr, NOW)
    with env.store.tx() as tx:
        assert env.tickets.load(tx, tid).state == TicketState.ended
    if revoke:
        assert env.admin.post("config", {"changes": {"whitelist": owner_list()}, "base_version": 2})[0] == 200
    env.admin.post("pause", {"on": False})
    with env.store.tx() as tx:
        t = env.tickets.load(tx, tid)
        assert (t.state == TicketState.open) == (not revoke)
        assert sum(i.trigger_id == tr.id for i in t.inputs) == int(not revoke)


def test_failed_manual_accept_does_not_strand_the_batch(env):
    t = trig("retry", actor=ME, addressed=Addressed.mention_bot, at=NOW)
    env.intake.receive(t, now=NOW)
    assert env.admin.accept({"thread": t.threads[0], "directory": "/not-allowed"})[0] == 400
    assert not env.evals.outstanding()
    assert env.admin.accept({"thread": t.threads[0], "worker": "qa", "directory": env.dir})[0] == 200


# ---- 统计页「复盘」：数字从事件日志重算，记下来的只有本人对每条建议的结论 ----
def test_review_page_lists_periods_and_remembers_decisions(env, tmp_path):
    from datetime import datetime
    from person_bot import review
    from person_bot.events import Events
    bj = lambda day, hour: datetime(2026, 12, day, hour, tzinfo=review.BEIJING).timestamp()
    ev = env.tickets.events = Events(tmp_path / "ev")
    for i, ticket in enumerate(("T-0053", "T-0054")):                        # 上周四：两张工单登不上客户环境
        ev.log("gap", bj(17, 13) + i, ticket=ticket, chat="某群", actor="worker", kind="no_access", text="不在授权清单")
        ev.log("ticket_end", bj(17, 14) + i, ticket=ticket, chat="某群", reason="completed", duration_s=600)
    now = bj(22, 9)                                                          # 周二上午打开页面
    env.admin.clock = env.views.clock = lambda: now

    code, page = env.admin.get("reviews", {})
    assert code == 200 and [p["id"] for p in page["periods"]] == ["current", "2026-W52"]
    assert page["period"] == "2026-W52" and page["summary"]["tickets"] == 2    # 默认看最近一份周报那一期
    assert [(x["key"], x["state"], x["raised"]) for x in page["summary"]["items"]] == [("gap:no_access", "pending", True)]
    assert "「no_access」出现在 2 张工单" in page["text"] and page["states"]["dropped"] == "不做"

    assert env.admin.post("review-item", {"key": "gap:no_access", "state": "dropped", "note": "客户现场的机器"})[0] == 200
    item = env.admin.get("reviews", {"period": "2026-W52"})[1]["summary"]["items"][0]
    assert (item["state"], item["raised"], item["note"], item["decided_at"]) == ("dropped", False, "客户现场的机器", now)
    assert "「no_access」" not in env.admin.get("reviews", {})[1]["text"].split("建议立项")[1]

    assert env.admin.get("reviews", {"period": "current"})[1]["summary"]["tickets"] == 0   # 本周至今
    for bad in ({"key": "gap:no_access", "state": "done"}, {"key": "../x", "state": "fixed"},
                {"key": "step_in", "state": "fixed", "note": "长" * 201}):
        assert env.admin.post("review-item", bad)[0] == 400


# ---- 工作台：受阻答复、没接的消息、统一保存 ----
def _blocked(env):
    from person_bot.model import Report, ReportState
    tid = accept(env, worker="coding")
    env.tickets.report(tid, Report(ReportState.blocked, "测试环境连不上", NOW - 100, recommend="先只跑单元测试"), NOW - 100)
    assert [p["kind"] for p in env.views.home(NOW)["pending"]] == ["blocked"]
    return tid


def test_owner_reply_from_workbench_takes_the_same_path_as_dm(env):
    """受阻工单：网页上答复和飞书私聊里答复走同一条路，话作为本人输入送回 worker，工单不再算受阻。"""
    tid = _blocked(env)
    assert env.admin.post("owner-reply", {"ticket_id": tid, "text": " "})[0] == 400
    assert env.admin.post("owner-reply", {"ticket_id": tid, "text": "按推荐办：先只跑单元测试"}) == (200, {"ok": True})
    with env.store.tx() as tx:
        t = env.tickets.load(tx, tid)
        effects = [e["key"] for e in tx.select("effect", "kind='delivery'")]
    last = t.inputs[-1]
    assert last.owned and last.kind == "note" and last.text == "林晓在后台里答复了你报的受阻：按推荐办：先只跑单元测试"
    assert last.id in effects and env.views.home(NOW)["pending"] == []
    assert env.admin.post("owner-reply", {"ticket_id": tid, "text": "再说一次"})[0] == 409   # 已经不在等答复
    with env.store.tx() as tx:   # 私聊里答复用的是同一个方法
        dm = env.tickets.load(tx, _blocked_again(env, tid))
    assert dm.inputs[-1].text == "林晓在私聊里答复了你报的受阻：换个环境"


def _blocked_again(env, tid):
    from person_bot.model import Report, ReportState
    env.tickets.report(tid, Report(ReportState.blocked, "还是连不上", NOW - 50, recommend="换个环境"), NOW - 50)
    with env.store.tx() as tx:
        env.tickets.owner_reply(tx, tid, "换个环境", NOW - 40)
    return tid


def test_owner_reply_answers_a_pending_question_too(env):
    tid = _asking(env)
    assert env.admin.post("owner-reply", {"ticket_id": tid, "text": "生产环境"})[0] == 200
    with env.store.tx() as tx:
        t = env.tickets.load(tx, tid)
    assert t.attention is None and "林晓在后台回答了你的问题" in t.inputs[-1].text


def _stranger(env, how=Addressed.mention_bot, msg="om_s"):
    with env.store.tx() as tx:
        tx.kv_set("feishu-user-names", {"ou_x": "赵敏 zhaomin"})
    t = trig(msg, actor="ou_x", addressed=how, chat="oc_g", thread=f"oc_g:{msg}", at=NOW - 60)
    assert env.intake.receive(t, now=NOW - 60) == "filtered"
    return t


def test_missed_take_grants_whitelist_then_requeues(env):
    """没接的消息「加入白名单并处理」：只追加白名单，再把那条消息放回研判。"""
    t = _stranger(env)
    assert env.admin.post("missed-take", {"trigger_id": t.id})[0] == 400   # 不加白名单过不了准入
    assert not env.configs.current().is_whitelisted("ou_x")
    code, res = env.admin.post("missed-take", {"trigger_id": t.id, "grant": True})
    assert (code, res) == (200, {"added": "赵敏", "requeued": True, "why": None})
    people = env.configs.current().whitelist
    assert [p.name for p in people] == ["林晓", "赵敏"] and people[1].open_id == "ou_x"
    with env.store.tx() as tx:
        assert t.id in tx.get("thread", "oc_g:om_s")["pending"]
    assert env.views.missed()["rows"] == []   # 回到研判队列，不再算没接
    assert env.admin.post("missed-take", {"trigger_id": "nope"})[0] == 404


def test_missed_take_reports_when_message_still_cannot_be_judged(env):
    """加了白名单，但那条消息只 @ 了本人、群又只接 @bot：白名单照加，并说明这条为什么没重新研判。"""
    t = _stranger(env, Addressed.mention_owner)
    code, res = env.admin.post("missed-take", {"trigger_id": t.id, "grant": True})
    assert code == 200 and res["added"] == "赵敏" and res["requeued"] is False and "没有通过准入" in res["why"]


def test_config_saves_directories_with_other_changes_as_one_version(env, tmp_path):
    """配置页一次保存只生成一个版本：工作目录和别的设置一起存，目录检测不过整次都不存。"""
    ok = tmp_path / "code"
    ok.mkdir()
    base = env.configs.current().version
    dirs = [{"path": str(ok), "kind": "code", "description": "代码", "worktree": True, "gitee_repo": ""}]
    code, res = env.admin.post("config", {"changes": {"slots_auto": 6, "directories": dirs + [
        {"path": str(tmp_path / "missing"), "kind": "code", "description": "x"}]}, "base_version": base})
    assert code == 400 and "missing" in res["error"] and res["checks"][1]["ok"] is False
    assert env.configs.current().version == base and env.configs.current().slots_auto == 4
    code, res = env.admin.post("config", {"changes": {"slots_auto": 6, "directories": dirs}, "base_version": base,
                                          "note": "修改：工作目录、时限与并发"})
    assert code == 200 and res["version"] == base + 1
    c = env.configs.current()
    assert c.slots_auto == 6 and c.directories[0].worktree is True and c.directories[0].gitee_repo is None
    assert env.configs.history()[0]["note"] == "修改：工作目录、时限与并发"
