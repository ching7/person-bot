"""第 5 份审阅修复的回归测试。"""
import http.client

from tests.conftest import ME, trig
from tests.test_admin import env  # noqa: F401
from tests.test_admin_http import srv  # noqa: F401
from tests.test_views import NOW, accept, env as venv  # noqa: F401
from tests.router.test_session import env as rs_env  # noqa: F401

from person_bot.model import Addressed, Assignment, AssignmentState


# I1：被直接放回队列的 unavailable（改配置、首次超时）不出卡片；重新研判失败不算忽略
def test_requeued_unavailable_not_shown(env):
    t = trig("om_u", actor=ME, addressed=Addressed.mention_bot, chat="oc_g", thread="oc_g:om_u", at=NOW - 50)
    env.intake.receive(t, now=NOW - 50)
    env.evals.start_ready(NOW - 49)
    env.admin.post("config", {"changes": {"slots_auto": 5}, "base_version": 2})  # policy_changed → 放回队列
    assert not [p for p in env.views.home()["pending"] if p["kind"] == "unavailable"]


def test_failed_requeue_does_not_dismiss(env):
    t = trig("om_u", actor=ME, addressed=Addressed.mention_bot, chat="oc_g", thread="oc_g:om_u", at=NOW - 50)
    env.intake.receive(t, now=NOW - 50)
    [b] = env.evals.start_ready(NOW - 49)
    with env.store.tx() as tx:
        env.evals._unavailable(tx, b.thread, tx.get("thread", b.thread), "timeout", NOW - 40, requeue=False)
        tx.put("thread", b.thread, {**tx.get("thread", b.thread), "evaluating": None}, active=0)
    [card] = [p for p in env.views.home()["pending"] if p["kind"] == "unavailable"]
    env.admin.post("requeue", {"trigger_ids": card["trigger_ids"], "decision_id": card["decision_id"]})
    code, _ = env.admin.post("requeue", {"trigger_ids": card["trigger_ids"], "decision_id": "other"})
    assert code == 400
    with env.store.tx() as tx:
        assert "other" not in (tx.kv_get("dismissed") or [])


# I2：worker 还活着时，重试要真的送一条消息进去；投递失败的要立刻重投
def test_retry_with_live_worker_sends_input(env):
    tid = accept(env)
    with env.store.tx() as tx:
        env.tickets.assignment_started(tx, tid, Assignment("a1", AssignmentState.running, NOW - 100, None, False,
                                                           session="pb-T-0001", cli="claude", cli_alive=True))
        before = len(env.tickets.load(tx, tid).inputs)
    assert env.admin.post("retry", {"ticket_id": tid})[0] == 200
    with env.store.tx() as tx:
        t = env.tickets.load(tx, tid)
        assert len(t.inputs) == before + 1 and "重试" in t.inputs[-1].text
        assert tx.get("effect", f"delivery:{t.inputs[-1].id}") is not None


def test_retry_resets_failed_delivery(env):
    tid = accept(env)
    with env.store.tx() as tx:
        env.effects.enqueue(tx, "delivery", "inp-x", {"ticket_id": tid, "input_id": "inp-x"}, NOW)
    from person_bot.effects import Effect
    with env.store.tx() as tx:
        e = Effect.from_json(tx.get("effect", "delivery:inp-x"))
    for _ in range(4):
        env.effects.failed(e, "boom", NOW)
        with env.store.tx() as tx:
            e = Effect.from_json(tx.get("effect", "delivery:inp-x"))
    env.admin.post("retry", {"ticket_id": tid})
    with env.store.tx() as tx:
        e = Effect.from_json(tx.get("effect", "delivery:inp-x"))
    assert e.attempts == 0 and e.due <= NOW


# I3：worker_cli 与 router_rules 真的生效
def test_worker_cli_overrides_router_choice(env):
    env.admin.post("config", {"changes": {"worker_cli": {"qa": "codex"}}, "base_version": 2})
    tid = accept(env)
    with env.store.tx() as tx:
        assert env.tickets.load(tx, tid).cli == "codex"


def test_worker_cli_validated(env):
    assert env.admin.post("config", {"changes": {"worker_cli": {"qa": "vim"}}, "base_version": 2})[0] == 400


def test_router_rules_in_prompt(rs_env):
    c = rs_env.configs.current()
    rs_env.configs.save({"router_rules": "周末不接编码工单"}, c.version, "t", 0.0)
    rs_env.rs.run_once(100.0)
    assert "周末不接编码工单" in (rs_env.tmp / "state" / "run" / "router" / "prompt.md").read_text()


# 改判为重要：页面不许被别的网站嵌入
def test_page_forbids_framing(srv):
    port, _ = srv
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    c.request("GET", "/", headers={"Host": f"127.0.0.1:{port}"})
    r = c.getresponse()
    assert r.getheader("X-Frame-Options") == "DENY"
    assert "frame-ancestors 'none'" in (r.getheader("Content-Security-Policy") or "")


def test_model_only_save_keeps_current_evaluation_valid(env):
    t = trig('om_model', actor=ME, addressed=Addressed.mention_bot, chat='oc_g', thread='oc_g:om_model', at=NOW - 5)
    env.intake.receive(t, now=NOW - 5)
    [b] = env.evals.start_ready(NOW - 4)
    code, _ = env.admin.post('config', {'changes': {'router_model': 'opus', 'router_effort': 'high'}, 'base_version': 2})
    assert code == 200
    assert len(env.evals.outstanding()) == 1
    result = env.evals.decide(b.eval_id, [{'trigger_id': t.id, 'kind': 'ignore', 'reason': 'done'}], NOW)
    assert result[0]['ok'] and not env.evals.outstanding()


def test_worker_cli_auto_picks_fastest_probed_cli(env):
    assert env.admin.post("config", {"changes": {"worker_cli": {"qa": "auto"}}, "base_version": 2})[0] == 200
    with env.store.tx() as tx:
        tx.kv_set("cli-probe", [{"name": "claude", "status": "ok", "latency_s": 9.0, "at": NOW},
                                {"name": "codex", "status": "ok", "latency_s": 3.0, "at": NOW}])
    tid = accept(env)
    with env.store.tx() as tx:
        t = env.tickets.load(tx, tid)
    assert t.cli == "codex" and t.model == ""


def test_worker_cli_auto_falls_back_to_claude_and_rejects_model(env):
    assert env.admin.post("config", {"changes": {"worker_cli": {"qa": "auto"}, "worker_model": {"qa": "x"}},
                                     "base_version": 2})[0] == 400
    env.admin.post("config", {"changes": {"worker_cli": {"qa": "auto"}}, "base_version": 2})
    tid = accept(env)   # 没有探测结果
    with env.store.tx() as tx:
        assert env.tickets.load(tx, tid).cli == "claude"


def test_probe_model_validated(env):
    assert env.admin.post("config", {"changes": {"probe_model": {"vim": "x"}}, "base_version": 2})[0] == 400
    assert env.admin.post("config", {"changes": {"probe_model": {"claude": "haiku", "codex": ""}}, "base_version": 2})[0] == 200
