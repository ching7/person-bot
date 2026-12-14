import dataclasses
from types import SimpleNamespace

import pytest
from conftest import ME, trig

from person_bot.evals import Evals
from person_bot.ids import key
from person_bot.intake import Intake, queue_on_thread
from person_bot.model import (Assignment, AssignmentState, Report, ReportState, Stage, Ticket, TicketState,
                              Addressed)
from person_bot.tickets import TicketStopped, Tickets


class FakeEffects:
    def __init__(self):
        self.enqueued = []

    def enqueue(self, tx, kind, key, payload, now):
        self.enqueued.append((kind, key))


class FakeOutbox:
    def __init__(self):
        self.queued, self.withdrawn = [], []

    def queue(self, tx, **kw):
        self.queued.append(kw)
        return True

    def withdraw(self, key, now):
        self.withdrawn.append(key)


@pytest.fixture
def env(store, configs):
    cs = configs
    c = cs.current()
    cs.save({"directories": [{"path": "~/work/billing", "kind": "code", "description": "计费", "default_cli": "claude",
                              "worktree": True}]}, c.version, "目录", 0.0)
    e = SimpleNamespace(store=store, configs=cs, effects=FakeEffects(), outbox=FakeOutbox())
    e.tickets = Tickets(store, cs, e.effects, e.outbox)
    return e


def item(**kw):
    return {"eval_id": "ev", "kind": "accept", "worker": "coding", "cli": "claude", "directory": "~/work/billing",
            "related_directories": [], "title": "标题", "worktree_name": "wt", "ack": "收到", "question": None,
            "category": "产品 bug", **kw}


def accepted_ticket(env, actor=ME, msg="om_src", chat="c", chat_type="group", now=1.0, **kw) -> Ticket:
    """接单；带 gitee_repo / repo_question 时，再模拟定位阶段的 worker 用 pb workspace 申请（router 不再选仓库）。"""
    repo, question, candidates = kw.pop("gitee_repo", None), kw.pop("repo_question", None), kw.pop("repo_candidates", None)
    t = trig(msg, actor=actor, chat=chat, chat_type=chat_type, addressed=Addressed.mention_bot)
    with env.store.tx() as tx:
        tx.put("trigger", t.id, t.to_json(), at=t.at)
        ticket = env.tickets.accept(tx, trigger=t, item=item(eval_id=f"ev-{msg}", **kw), policy_version=2, now=now)
    if question:
        assert env.tickets.request_workspace(ticket.id, {"ask": question, "candidates": candidates or []}, now)[0] == 200
    elif repo:
        assert env.tickets.request_workspace(ticket.id, {"gitee": repo}, now)[0] == 200
    return load(env, ticket.id)


def load(env, tid) -> Ticket:
    with env.store.tx() as tx:
        return Ticket.from_json(tx.get("ticket", tid))


def store_trigger(env, t):
    with env.store.tx() as tx:
        tx.put("trigger", t.id, t.to_json(), at=t.at)


def pending(env, thread):
    with env.store.tx() as tx:
        row = tx.get("thread", thread)
        return row["pending"] if row else []


def test_removed_sender_cannot_resume_ended_ticket(env):
    t = accepted_ticket(env, actor="ou_w")
    env.tickets.report(t.id, Report(ReportState.ready, "done", 2.0), now=2.0)
    env.configs.save({"whitelist": [{"name": "我", "open_id": ME}]}, env.configs.current().version, "移除", 3.0)
    with env.store.tx() as tx:
        assert env.tickets.resume_or_reject(tx, t.id, trig("om_9", actor="ou_w"), now=4.0) is False
    assert load(env, t.id).state == TicketState.ended


def test_ready_without_pr_ends_ticket(env):
    t = accepted_ticket(env)
    env.tickets.report(t.id, Report(ReportState.ready, "done", 2.0), now=2.0)
    t = load(env, t.id)
    assert t.state == TicketState.ended and t.end_reason == "completed"


def test_ready_with_pr_keeps_ticket_open(env):
    t = accepted_ticket(env)
    env.tickets.report(t.id, Report(ReportState.ready, "done", 2.0, pr="https://code/pr/218"), now=2.0)
    t = load(env, t.id)
    assert t.state == TicketState.open and t.prs == ("https://code/pr/218",)
    assert env.tickets.stage(t, delivery_failed=False) == Stage.review


def test_dropped_ends_without_reply(env):
    t = accepted_ticket(env)
    before = len(env.outbox.queued)
    env.tickets.report(t.id, Report(ReportState.dropped, "不复现", 2.0), now=2.0)
    assert load(env, t.id).end_reason == "dropped" and len(env.outbox.queued) == before


def test_question_sets_attention_and_new_question_withdraws_old(env):
    t = accepted_ticket(env)
    env.tickets.report(t.id, Report(ReportState.progress, "s", 2.0, question="要发版本说明吗？"), now=2.0)
    first = load(env, t.id).attention
    assert first.question == "要发版本说明吗？"
    env.tickets.report(t.id, Report(ReportState.progress, "s", 3.0, question="要发版本说明吗？"), now=3.0)
    assert load(env, t.id).attention.id == first.id and env.outbox.withdrawn == []
    env.tickets.report(t.id, Report(ReportState.progress, "s", 4.0, question="改成哪一列？"), now=4.0)
    assert load(env, t.id).attention.id != first.id
    assert env.outbox.withdrawn == [key("attention", first.id)]


def test_ready_with_question_is_rejected(env):
    t = accepted_ticket(env)
    with pytest.raises(ValueError):
        env.tickets.report(t.id, Report(ReportState.ready, "s", 2.0, question="?"), now=2.0)


def test_end_releases_unread_owned_inputs_to_eval(env):
    t = accepted_ticket(env)
    follow = trig("om_follow", thread=t.subscriptions[0])
    store_trigger(env, follow)
    with env.store.tx() as tx:
        env.tickets.deliver(tx, t.id, follow, True, now=2.0)
        released = env.tickets.end(tx, t.id, "completed", now=3.0)
    assert released == [follow.id]
    assert pending(env, t.subscriptions[0]) == [follow.id]


def test_handback_requeues_only_when_no_owner_left(env):
    a = accepted_ticket(env, msg="om_a")
    b = accepted_ticket(env, msg="om_b")
    thread = a.subscriptions[0]
    with env.store.tx() as tx:
        env.tickets.subscribe(tx, b.id, thread)
    msg = trig("om_x", thread=thread)
    store_trigger(env, msg)
    with env.store.tx() as tx:
        env.tickets.deliver(tx, a.id, msg, True, now=2.0)
        env.tickets.deliver(tx, b.id, msg, True, now=2.0)
    env.tickets.handback(a.id, msg.id, "不是这单", now=3.0)
    assert pending(env, thread) == []
    env.tickets.handback(b.id, msg.id, "也不是", now=4.0)
    assert pending(env, thread) == [msg.id]


def test_stopped_by_person_never_resumes(env):
    t = accepted_ticket(env)
    with env.store.tx() as tx:
        env.tickets.stop(tx, t.id, by_person=True, now=2.0)
    later = trig("om_later", thread=t.subscriptions[0])
    store_trigger(env, later)
    with pytest.raises(TicketStopped):
        with env.store.tx() as tx:
            env.tickets.attach(tx, t.id, later.id, now=3.0)
    with env.store.tx() as tx:
        assert env.tickets.resume_or_reject(tx, t.id, later, now=3.0) is False
        assert env.tickets.ended_resumable_on_thread(tx, t.subscriptions[0]) == []


def test_dm_continuation_window(env):
    t = accepted_ticket(env, actor="ou_w", chat="p2p_1", chat_type="p2p", now=0.0)
    with env.store.tx() as tx:
        env.tickets.end(tx, t.id, "completed", now=100.0)
    with env.store.tx() as tx:
        assert env.tickets.dm_continuation(tx, "p2p_1", "ou_w", now=100.0 + 1800, window_s=1800).id == t.id
        assert env.tickets.dm_continuation(tx, "p2p_1", "ou_w", now=100.0 + 1801, window_s=1800) is None
        assert env.tickets.dm_continuation(tx, "p2p_1", ME, now=100.0, window_s=1800) is None


def test_policy_change_notifies_only_affected_tickets(env):
    a = accepted_ticket(env, actor="ou_w", msg="om_a")
    b = accepted_ticket(env, actor=ME, msg="om_b")
    env.configs.save({"whitelist": [{"name": "我", "open_id": ME}]}, env.configs.current().version, "移除", 3.0)
    with env.store.tx() as tx:
        assert env.tickets.notify_policy_changed(tx, env.configs.current().version, now=4.0) == [a.id]
    assert any(i.kind == "policy_changed" for i in load(env, a.id).inputs)
    assert not any(i.kind == "policy_changed" for i in load(env, b.id).inputs)


def test_stage_order(env):
    base = accepted_ticket(env)
    run = Assignment("as1", AssignmentState.running, 1.0, None, False)
    st = env.tickets.stage
    assert st(base, delivery_failed=True) == Stage.delivery
    assert st(dataclasses.replace(base, attention=load_attention()), False) == Stage.answer
    assert st(dataclasses.replace(base, reports=(Report(ReportState.ready, "s", 2.0),), prs=("p",)), False) == Stage.review
    assert st(dataclasses.replace(base, reports=(Report(ReportState.blocked, "s", 2.0),), assignments=(run,)), False) == Stage.blocked
    assert st(dataclasses.replace(base, reports=(Report(ReportState.failed, "s", 2.0),), assignments=(run,)), False) == Stage.failed
    assert st(base, False) == Stage.queued
    assert st(dataclasses.replace(base, reports=(Report(ReportState.waiting, "s", 2.0),), assignments=(run,)), False) == Stage.idle
    assert st(dataclasses.replace(base, assignments=(run,)), False) == Stage.working


def load_attention():
    from person_bot.model import Attention
    return Attention("a1", "?", None)


def test_real_tickets_wire_into_intake_and_evals(env):
    intake = Intake(env.store, env.configs, env.tickets)
    t = trig("om_1", addressed=Addressed.mention_bot)
    assert intake.receive(t, now=1.0) == "queued"
    evals = Evals(env.store, env.configs, env.tickets, env.outbox)
    [b] = evals.start_ready(now=2.0)
    [r] = evals.decide(b.eval_id, [item(trigger_id=t.id) | {"reason": "r"}], now=3.0)
    assert r["ok"]
    follow = trig("om_2", thread=t.threads[0])
    assert intake.receive(follow, now=4.0) == "delivered"
    assert follow.id in [i.trigger_id for i in load(env, r["ticket_id"]).inputs]


# ---- 审阅修复 ----
def test_dm_followup_resumes_recently_ended_ticket(env):
    intake = Intake(env.store, env.configs, env.tickets)
    t = accepted_ticket(env, actor="ou_w", chat="p2p_1", chat_type="p2p", now=0.0)
    with env.store.tx() as tx:
        env.tickets.end(tx, t.id, "completed", now=10.0)
    msg = trig("om_dm2", actor="ou_w", chat="p2p_1", chat_type="p2p", addressed=Addressed.direct)
    assert intake.receive(msg, now=20.0) == "resumed"
    assert load(env, t.id).state == TicketState.open


def test_refused_attach_leaves_no_partial_writes(env):
    a = accepted_ticket(env, actor="ou_w", msg="om_a")
    with env.store.tx() as tx:
        env.tickets.end(tx, a.id, "completed", now=2.0)
    env.configs.save({"whitelist": [{"name": "我", "open_id": ME}]}, env.configs.current().version, "移除", 3.0)
    y = trig("om_y", thread="other:om_y")
    store_trigger(env, y)
    with env.store.tx() as tx:
        queue_on_thread(tx, "other:om_y", [y.id])
    evals = Evals(env.store, env.configs, env.tickets, env.outbox)
    [b] = evals.start_ready(now=4.0)
    [r] = evals.decide(b.eval_id, [{"trigger_id": y.id, "kind": "attach", "ticket_id": a.id}], now=5.0)
    assert r["error"] == "AttachRefused"
    assert "other:om_y" not in load(env, a.id).subscriptions


def test_end_releases_each_follow_up_only_once(env):
    t = accepted_ticket(env)
    thread = t.subscriptions[0]
    follow = trig("om_follow", thread=thread)
    store_trigger(env, follow)
    with env.store.tx() as tx:
        env.tickets.deliver(tx, t.id, follow, True, now=2.0)
        assert env.tickets.end(tx, t.id, "completed", now=3.0) == [follow.id]
        assert env.tickets.end(tx, t.id, "stopped", now=3.5) == []
        row = tx.get("thread", thread)
        row["pending"] = []
        tx.put("thread", thread, row, active=0, subscribed=1)
        env.tickets.resume_or_reject(tx, t.id, trig("om_again", thread=thread), now=4.0)
    store_trigger(env, trig("om_again", thread=thread))
    with env.store.tx() as tx:
        assert follow.id not in env.tickets.end(tx, t.id, "completed", now=5.0)


# ---- 仓库：等选仓库、克隆中（第 7 份 Task 3）----
from pathlib import Path

from person_bot.repos import Repo
from person_bot.tickets import AlreadyResolved


class FakeRepos:
    def __init__(self, local=None):
        self.local = dict(local or {})

    def local_dir(self, path, config):
        return Path(self.local[path]) if path in self.local else None

    def cached(self, path):
        return Repo(path, "描述", f"https://gitee.example.com/{path}.git", "")


def repo_env(env, local=None):
    env.tickets.repos = FakeRepos(local)
    return env


def kinds(env):
    return [k for k, _ in env.effects.enqueued]


def test_workspace_repo_local_launches_directly(env):
    repo_env(env, {"ns/x": "/r/x"})
    t = accepted_ticket(env, directory=None, gitee_repo="ns/x")
    assert (t.directory, t.gitee_repo, t.waiting) == ("/r/x", "ns/x", None)
    assert ("launch", t.id) in env.effects.enqueued and "clone" not in kinds(env)


def test_workspace_repo_prefers_allowed_directory_path_as_written(env):
    repo_env(env)
    c = env.configs.current()
    env.configs.save({"directories": [d.to_json() | {"gitee_repo": "ns/b"} for d in c.directories]}, c.version,
                     "t", 0.0)
    t = accepted_ticket(env, directory=None, gitee_repo="ns/b")
    assert t.directory == "~/work/billing" and t.waiting is None


def test_workspace_repo_missing_enqueues_clone(env):
    repo_env(env)
    t = accepted_ticket(env, directory=None, gitee_repo="ns/x")
    assert (t.directory, t.gitee_repo, t.waiting) == (None, "ns/x", "cloning")
    assert kinds(env) == ["launch", "clone"]   # 先拉起定位阶段的 worker，它申请后才克隆
    assert env.tickets.stage(t, False) == Stage.cloning


def test_workspace_repo_question_waits_for_choice_only_dms_owner(env):
    repo_env(env)
    t = accepted_ticket(env, directory=None, repo_question="是哪个仓库？", repo_candidates=["ns/a", "ns/b"],
                        ack=None)
    assert t.waiting == "choose_repo"
    assert t.attention.question == "是哪个仓库？" and t.attention.candidates == ("ns/a", "ns/b")
    # 不在话题里问发起人：唯一一条出站是私聊林晓
    assert [m["channel"] for m in env.outbox.queued] == [f"user:{env.configs.current().owner_open_id}"]
    assert kinds(env) == ["launch"]   # 只有定位阶段的那次启动
    assert env.tickets.stage(t, False) == Stage.choose_repo


def resolve(env, t, choice, now=5.0):
    with env.store.tx() as tx:
        env.tickets.resolve_repo(tx, t.id, choice, now)
    return load(env, t.id)


def waiting_ticket(env, local=None):
    repo_env(env, local)
    return accepted_ticket(env, directory=None, repo_question="哪个？", repo_candidates=["ns/x"])


def test_resolve_repo_local_launches(env):
    t = resolve(env, waiting_ticket(env, {"ns/x": "/r/x"}), {"repo": "ns/x"})
    assert (t.directory, t.gitee_repo, t.waiting, t.attention) == ("/r/x", "ns/x", None, None)
    assert ("launch", t.id) in env.effects.enqueued


def test_resolve_repo_missing_clones(env):
    t = resolve(env, waiting_ticket(env), {"repo": "ns/x"})
    assert (t.gitee_repo, t.waiting, t.attention) == ("ns/x", "cloning", None)
    assert ("clone", t.id) in env.effects.enqueued and kinds(env).count("launch") == 1   # 只有定位阶段那一次


def test_resolve_directory_and_no_code(env):
    c = env.configs.current()
    env.configs.save({"directories": [d.to_json() | {"gitee_repo": "ns/b"} for d in c.directories]}, c.version,
                     "t", 0.0)
    w = waiting_ticket(env)
    with env.store.tx() as tx:   # 克隆 ns/x 失败后转人工，再改选允许目录：仓库名跟着目录走
        env.tickets.save(tx, dataclasses.replace(env.tickets.load(tx, w.id), gitee_repo="ns/x"))
    t = resolve(env, w, {"directory": "~/work/billing"})
    assert (t.directory, t.gitee_repo, t.waiting, t.attention) == ("~/work/billing", "ns/b", None, None)
    assert ("launch", t.id) in env.effects.enqueued
    t2 = accepted_ticket(env, msg="om_2", directory=None, repo_question="哪个？")
    t2 = resolve(env, t2, {"no_code": True})
    assert (t2.worker.value, t2.directory, t2.waiting) == ("qa", None, None)
    assert ("launch", t2.id) in env.effects.enqueued


def test_resolve_rejects_unknown_directory(env):
    t = waiting_ticket(env)
    with pytest.raises(ValueError):
        resolve(env, t, {"directory": "/not/allowed"})
    assert load(env, t.id).waiting == "choose_repo"


def test_resolve_give_up_drops_and_tells_requester(env):
    t = resolve(env, waiting_ticket(env), {"give_up": True})
    assert (t.state, t.end_reason, t.waiting) == (TicketState.ended, "dropped", None)
    [m] = [m for m in env.outbox.queued if m["purpose"] == "result"]
    assert (m["text"], m["reply_to"], m["channel"]) == ("这件事先不处理", "om_src", t.channels[0])


def test_resolve_twice_or_not_waiting_raises(env):
    t = waiting_ticket(env)
    resolve(env, t, {"no_code": True})
    with pytest.raises(AlreadyResolved):
        resolve(env, t, {"give_up": True})
    normal = accepted_ticket(env, msg="om_n")
    with pytest.raises(AlreadyResolved):
        resolve(env, normal, {"no_code": True})


def test_waiting_stage_after_delivery_before_answer(env):
    base = accepted_ticket(env)
    w = dataclasses.replace(base, waiting="choose_repo", attention=load_attention())
    assert env.tickets.stage(w, True) == Stage.delivery
    assert env.tickets.stage(w, False) == Stage.choose_repo
    assert env.tickets.stage(dataclasses.replace(base, waiting="cloning"), False) == Stage.cloning


def test_policy_change_ignores_cloned_repo_dir(env, tmp_path):
    root = tmp_path / "root"
    (root / "x").mkdir(parents=True)
    c = env.configs.current()
    env.configs.save({"repos_root": str(root)}, c.version, "t", 0.0)
    repo_env(env, {"ns/x": str(root / "x")})
    accepted_ticket(env, directory=None, gitee_repo="ns/x")
    with env.store.tx() as tx:
        assert env.tickets.notify_policy_changed(tx, 9, now=3.0) == []


def test_give_up_is_a_person_stop_reply_does_not_revive(env):
    w = waiting_ticket(env)
    t = resolve(env, w, {"give_up": True})
    assert t.stopped_by_person
    thread = t.subscriptions[0]
    reply = trig("om_reply", thread=thread)
    store_trigger(env, reply)
    with env.store.tx() as tx:
        assert env.tickets.ended_resumable_on_thread(tx, thread) == []
        assert env.tickets.resume_or_reject(tx, t.id, reply, now=6.0) is False
    assert load(env, t.id).state == TicketState.ended
    assert kinds(env).count("launch") == 1   # 只有定位阶段那一次，放弃后不再拉起


def test_resume_coding_ticket_without_directory_asks_owner(env):
    repo_env(env)
    t = accepted_ticket(env, directory=None, gitee_repo="ns/x")   # 还在克隆就结束了：没有目录
    with env.store.tx() as tx:
        env.tickets.end(tx, t.id, "completed", now=2.0)
    env.effects.enqueued.clear()
    env.outbox.queued.clear()
    later = trig("om_later", thread=t.subscriptions[0])
    store_trigger(env, later)
    with env.store.tx() as tx:
        assert env.tickets.resume_or_reject(tx, t.id, later, now=3.0) is True
    t = load(env, t.id)
    assert (t.state, t.waiting, t.directory) == (TicketState.open, "choose_repo", None)
    assert t.attention is not None and t.attention.candidates == ("ns/x",)
    assert [m["channel"] for m in env.outbox.queued] == [f"user:{env.configs.current().owner_open_id}"]
    assert "launch" not in kinds(env)


@pytest.mark.parametrize("new_assignment", [False, True])
def test_new_active_turn_supersedes_old_waiting_report(env, new_assignment):
    base = accepted_ticket(env)
    old_report = Report(ReportState.waiting, "CLI 已退出", 10.0)
    a = Assignment("a2", AssignmentState.running, 20.0 if new_assignment else 1.0, None,
                   new_assignment, turn_started_at=20.0, turn_ended_at=None if new_assignment else 10.0)
    t = dataclasses.replace(base, assignments=(a,), reports=(old_report,))
    assert env.tickets.stage(t, False) == Stage.working
    assert t.reports == (old_report,)  # 历史记录保留


@pytest.mark.parametrize("fields", [
    {"cli_alive": False}, {"turn_ended_at": 21.0}, {"turn_started_at": 10.0},
    {"turn_started_at": None}, {"state": AssignmentState.ended},
])
def test_waiting_report_is_not_cleared_without_a_new_active_turn(env, fields):
    base = accepted_ticket(env)
    a = Assignment("a2", AssignmentState.running, 20.0, None, True, turn_started_at=20.0)
    t = dataclasses.replace(base, assignments=(dataclasses.replace(a, **fields),),
                            reports=(Report(ReportState.waiting, "等待后续", 10.0),))
    assert env.tickets.stage(t, False) == Stage.idle


def test_current_turn_waiting_report_stays_idle(env):
    base = accepted_ticket(env)
    a = Assignment("a2", AssignmentState.running, 20.0, None, True, turn_started_at=20.0)
    t = dataclasses.replace(base, assignments=(a,), reports=(Report(ReportState.waiting, "等待后续", 22.0),))
    assert env.tickets.stage(t, False) == Stage.idle


def test_resume_located_only_ticket_relaunches_without_asking(env):
    # 定位阶段就给出结论、正常完成的编码工单：没有目录也没选过仓库，追问时直接续跑，不打扰林晓选仓库
    t = accepted_ticket(env, directory=None)
    with env.store.tx() as tx:
        env.tickets.end(tx, t.id, "completed", now=2.0)
    env.effects.enqueued.clear()
    env.outbox.queued.clear()
    later = trig("om_later", thread=t.subscriptions[0])
    store_trigger(env, later)
    with env.store.tx() as tx:
        assert env.tickets.resume_or_reject(tx, t.id, later, now=3.0) is True
    t = load(env, t.id)
    assert (t.state, t.waiting, t.attention) == (TicketState.open, None, None)
    assert ("launch", t.id) in env.effects.enqueued and env.outbox.queued == []


def test_give_up_after_resume_is_silent(env):
    # 恢复时才问的选仓库：发起人早已拿到过结果或没人在等，放弃时不往来源话题发「这件事先不处理」
    repo_env(env)
    t = accepted_ticket(env, directory=None, gitee_repo="ns/x")
    with env.store.tx() as tx:
        env.tickets.end(tx, t.id, "completed", now=2.0)
    later = trig("om_later", thread=t.subscriptions[0])
    store_trigger(env, later)
    with env.store.tx() as tx:
        env.tickets.resume_or_reject(tx, t.id, later, now=3.0)
    env.outbox.queued.clear()
    t = resolve(env, t, {"give_up": True})
    assert (t.state, t.end_reason, t.stopped_by_person) == (TicketState.ended, "dropped", True)
    assert [m for m in env.outbox.queued if m["purpose"] == "result"] == []

