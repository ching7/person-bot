from tests.executor.test_runner import env as exec_env, make_ticket  # noqa: F401
from tests.router.test_session import env as rs_env  # noqa: F401
from tests.gitee.test_channel import outbox  # noqa: F401
from tests.feishu.fixtures import CFG, EV_AT_BOT

from person_bot.channels import OutboxDispatcher
from person_bot.feishu.channel import FeishuChannel
from person_bot.feishu.translate import from_event
from person_bot.gitee.channel import GiteeChannel
from person_bot.store import Store, is_paused, set_paused


def pause(store, on, now):
    with store.tx() as tx:
        return set_paused(tx, on, now)


def test_paused_executor_skips_launch_and_delivery(exec_env):
    make_ticket(exec_env)
    pause(exec_env.store, True, 50.0)
    exec_env.ex.run_once(100.0)
    assert not exec_env.tmux.of("new")
    pause(exec_env.store, False, 120.0)
    exec_env.ex.run_once(121.0)
    assert len(exec_env.tmux.of("new")) == 1


def test_paused_router_no_cards(rs_env):
    rs_env.rs.run_once(100.0)
    pause(rs_env.store, True, 100.0)
    rs_env.intake.receive(from_event(EV_AT_BOT, CFG), now=100.5)
    assert rs_env.rs.run_once(101.0) == "paused"
    assert not rs_env.relay.pending() and not rs_env.evals.outstanding()


def test_paused_senders_send_nothing(store, outbox):
    sent = []
    pause(store, True, 1.0)
    OutboxDispatcher(outbox, [GiteeChannel(type("A", (), {"comment": lambda s, *a: sent.append(a)})())]).run_once(2.0)
    OutboxDispatcher(outbox, [FeishuChannel(type("A", (), {"reply": lambda s, *a, **k: sent.append(a)})())]).run_once(2.0)
    assert sent == []


def test_resume_shifts_delivered_at(rs_env):
    rs_env.rs.run_once(100.0)
    rs_env.intake.receive(from_event(EV_AT_BOT, CFG), now=100.5)
    rs_env.rs.run_once(101.0)
    [b] = rs_env.evals.outstanding()
    rs_env.evals.mark_delivered(b.eval_id, 101.0)
    pause(rs_env.store, True, 102.0)
    paused_s = pause(rs_env.store, False, 1102.0)
    assert paused_s == 1000.0
    rs_env.evals.shift_delivered(paused_s)
    assert rs_env.evals.expire(1150.0) == []


def test_pause_survives_restart(tmp_path):
    s = Store(tmp_path / "st")
    with s.tx() as tx:
        set_paused(tx, True, 5.0)
    s.close()
    s = Store(tmp_path / "st")
    with s.tx() as tx:
        assert is_paused(tx)
    s.close()
