from tests.executor.test_runner import FakeTmux, env, load, make_ticket  # noqa: F401


def test_restart_resumes_interrupted_assignment_with_note(env):
    t = make_ticket(env)
    env.ex.run_once(env.clock.now)               # 回合进行中
    env.tmux.sessions.clear()                    # 「重启」后会话没了
    env.ex.recover(500.0)
    t2 = load(env, t.id)
    assert not t2.assignments[-1].cli_alive
    assert any(i.kind == "note" and "服务重启过" in (i.text or "") for i in t2.inputs)
    note = [i for i in t2.inputs if i.kind == "note"][0]
    assert note.id in [e.key for e in env.effects.due("delivery", 1e9, 10)]   # 恢复说明投递时会自动续跑
    assert env.effects.due("launch", 1e9, 10) == []                             # 不再单独排 launch
    env.ex.run_once(600.0)
    assert "--resume" in env.tmux.of("new")[-1][3]


def test_live_session_left_alone_on_recover(env):
    t = make_ticket(env)
    env.ex.run_once(env.clock.now)
    env.ex.recover(500.0)
    assert load(env, t.id).assignments[-1].cli_alive and env.effects.due("launch", 1e9, 10) == []
