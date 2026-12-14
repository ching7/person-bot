"""worker 执行巡检：拉起上限、异常结束上报、疑似卡住预警（不只靠超时发现问题）。"""
from person_bot.model import ReportState
from tests.executor.test_runner import env, follow_up, load, make_ticket  # noqa: F401


def last(env, t):
    return load(env, t.id).assignments[-1]


def reports(env, t):
    return [r.state for r in load(env, t.id).reports]


def dying_cli(env):
    """CLI 一启动就退出（如 resume 找不到会话）。"""
    orig = env.tmux.new

    def new(name, *a, **k):
        orig(name, *a, **k)
        env.tmux.dead.add(name)
    env.tmux.new = new


# 1. 拉起上限：起不来就别无限重拉（11-09 的 9 号工单 6 分钟拉起 526 次）
def test_relaunch_storm_stops_after_three_and_reports_failed_once(env):
    t = make_ticket(env)
    env.ex.run_once(100.0)
    follow_up(env, t)
    dying_cli(env)
    env.tmux.dead.add(last(env, t).session)
    now = 200.0
    for _ in range(30):
        env.ex.run_once(now)
        now += 2.2
    tk = load(env, t.id)
    assert len(tk.assignments) <= 4
    assert [r.state for r in tk.reports].count(ReportState.failed) == 1
    assert "启动后立即退出" in [r for r in tk.reports if r.state == ReportState.failed][0].summary
    # 失败只报一次，之后的人的消息也不再触发拉起风暴
    follow_up(env, t, msg="om_f2")
    for _ in range(10):
        env.ex.run_once(now)
        now += 2.2
    assert len(load(env, t.id).assignments) == len(tk.assignments)
    assert reports(env, t).count(ReportState.failed) == 1


def test_manual_retry_bypasses_relaunch_cap(env):
    t = make_ticket(env)
    env.ex.run_once(100.0)
    follow_up(env, t)
    dying_cli(env)
    env.tmux.dead.add(last(env, t).session)
    now = 200.0
    for _ in range(10):
        env.ex.run_once(now)
        now += 2.2
    n = len(load(env, t.id).assignments)
    with env.store.tx() as tx:
        env.effects.enqueue(tx, "launch", t.id, {"ticket_id": t.id, "resume": True, "pool": "human", "manual": True}, now)
    env.ex.run_once(now)
    assert len(load(env, t.id).assignments) == n + 1


# 2. 跑了一阵后中途异常结束：报 blocked 送 router（会告诉人），不再静默补 waiting
def test_cli_exit_mid_turn_reports_blocked(env):
    t = make_ticket(env)
    env.ex.run_once(100.0)
    env.tmux.dead.add(last(env, t).session)
    env.ex.run_once(400.0)
    assert reports(env, t)[-1] == ReportState.blocked   # blocked 由 Tickets.report 送 router


def test_cli_exit_while_person_attached_stays_waiting(env):
    t = make_ticket(env)
    env.ex.run_once(100.0)
    s = last(env, t).session
    env.tmux.attached_names.add(s)
    env.tmux.dead.add(s)
    env.ex.run_once(400.0)
    assert reports(env, t)[-1] == ReportState.waiting


def test_frozen_screen_reports_blocked(env):
    t = make_ticket(env)
    env.ex.run_once(100.0)
    env.tmux.screen = "同一屏"
    env.ex.run_once(200.0)
    env.ex.run_once(200.0 + 901)
    assert reports(env, t)[-1] == ReportState.blocked


# 3. 画面在动但长时间没有任何活动（工具回调、pb 命令）：预警、私聊本人一次，不结束回合
def test_no_activity_marks_stall_and_notifies_owner_once(env):
    t = make_ticket(env)
    env.ex.run_once(100.0)
    now = 100.0
    while now < 100.0 + 1300:
        env.tmux.screen = f"✻ Working… ({int(now)}s)"   # 计时一直在跳
        env.ex.run_once(now)
        now += 30
    a = last(env, t)
    assert a.in_turn and reports(env, t) == []        # 不结束回合、不打扰提问人
    with env.store.tx() as tx:
        stall = tx.kv_get(f"stall:{t.id}")
        dms = [r for r in tx.select("outbox") if r["channel"].startswith("user:")]
    assert stall["assignment"] == a.id and stall["error"] is None
    assert len(dms) == 1 and "疑似卡住" in dms[0]["text"] and a.session in dms[0]["text"]


def test_activity_heartbeat_prevents_stall(env):
    t = make_ticket(env)
    env.ex.run_once(100.0)
    now = 100.0
    while now < 100.0 + 1300:
        env.tmux.screen = f"✻ Working… ({int(now)}s)"
        with env.store.tx() as tx:
            env.tickets.assignment_update(tx, t.id, active_at=now)   # 工具回调 / pb step
        env.ex.run_once(now)
        now += 30
    with env.store.tx() as tx:
        assert tx.kv_get(f"stall:{t.id}") is None


# 4. 画面出现 API 报错：3 分钟没活动就预警，附上报错原文
def test_api_error_on_screen_flags_stall_early(env):
    t = make_ticket(env)
    env.ex.run_once(100.0)
    now = 100.0
    while now < 100.0 + 400:
        env.tmux.screen = f"some output\n  ⎿  API Error: 529 {{\"type\":\"overloaded_error\"}} · Retrying in {int(now) % 9}s"
        env.ex.run_once(now)
        now += 10
    with env.store.tx() as tx:
        stall = tx.kv_get(f"stall:{t.id}")
    assert stall is not None and "API Error: 529" in stall["error"]


def test_api_error_patterns_ignore_code_identifiers():
    from person_bot.executor.runner import api_error_line
    for screen in ("└ Read quota_enforce.py, database.py, errors.py, deps.py",       # 11-10 T-0014 误报
                   "Search acquire_concurrent|check_qps|monthly_tokens_quota in ontology_agent",
                   "def check_rate_limit(user):", "overloaded = queue.size() > limit"):
        assert api_error_line(screen) is None, screen
    for screen in ("└ Stream disconnected before completion: Upstream service temporarily unavailable",
                   '⎿  API Error: 529 {"type":"overloaded_error"}', "■ You've hit your usage limit.",
                   "error: 429 Too Many Requests"):
        assert api_error_line(screen), screen


def test_stall_notifies_owner_at_most_once_per_turn(env):
    t = make_ticket(env)
    env.ex.run_once(100.0)
    now = 100.0
    for _ in range(3):                                  # 卡住 → 有活动 → 又卡住，反复三次
        end = now + 1300
        while now < end:
            env.tmux.screen = f"✻ Working… ({int(now)}s)"
            env.ex.run_once(now)
            now += 30
        with env.store.tx() as tx:
            env.tickets.assignment_update(tx, t.id, active_at=now)
    with env.store.tx() as tx:
        dms = [r for r in tx.select("outbox") if r["channel"].startswith("user:")]
        stall = tx.kv_get(f"stall:{t.id}")
    assert len(dms) == 1
    assert stall["at"] > 100.0 + 2600                   # 后台卡片仍按最新一次更新


def test_transient_api_error_needs_five_minutes(env):
    t = make_ticket(env)
    env.ex.run_once(100.0)
    now = 100.0
    while now < 100.0 + 290:
        env.tmux.screen = f"└ Stream disconnected before completion · retrying {int(now)}"
        env.ex.run_once(now)
        now += 10
    with env.store.tx() as tx:
        assert tx.kv_get(f"stall:{t.id}") is None       # CLI 自己能恢复的短暂中断不打扰人
