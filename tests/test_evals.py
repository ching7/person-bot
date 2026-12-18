from types import SimpleNamespace

import pytest
from conftest import trig

from person_bot.config import ConfigStore
from person_bot.evals import Evals
from person_bot.ids import key
from person_bot.intake import queue_on_thread
from person_bot.model import Addressed, Decision, DecisionKind

THREAD = "c:root"


class FakeTicketsForEval:
    def __init__(self):
        self.accepted, self.attached, self.stopped = [], [], []

    def accept(self, tx, *, trigger, item, policy_version, now):
        self.accepted.append(item)
        return SimpleNamespace(id=key("ticket", item["eval_id"], trigger.id), channels=(trigger.threads[0],),
                               worker=SimpleNamespace(value=item["worker"]))

    def attach(self, tx, ticket_id, trigger_id, now):
        self.attached.append((ticket_id, trigger_id))

    def stop(self, tx, ticket_id, *, by_person, now):
        self.stopped.append(ticket_id)


class FakeOutbox:
    def __init__(self):
        self.queued = []

    def queue(self, tx, **kw):
        self.queued.append(kw)
        return True


class FakeRepos:
    KNOWN = ("g/known", "g/a", "g/b")

    def cached(self, path):
        return SimpleNamespace(path=path) if path in self.KNOWN else None

    def get(self, path, now):
        raise AssertionError("校验不能走会联网的 get")


@pytest.fixture
def env(store):
    cs = ConfigStore(store)
    cs.save({"directories": [{"path": "~/work/billing", "kind": "code", "description": "计费", "default_cli": "claude",
                              "worktree": True}]}, 1, "目录", 0.0)
    e = SimpleNamespace(store=store, configs=cs, fake_tickets=FakeTicketsForEval(), fake_outbox=FakeOutbox())
    e.repos = FakeRepos()
    e.evals = Evals(store, cs, e.fake_tickets, e.fake_outbox, repos=e.repos)
    return e


def queue(env, msg):
    t = trig(msg, actor=env.configs.current().owner_open_id, thread=THREAD)
    with env.store.tx() as tx:
        tx.put("trigger", t.id, t.to_json(), at=t.at)
        queue_on_thread(tx, THREAD, [t.id])


def test_legacy_join_in_queue_is_filtered_before_dispatch(env):
    join = trig("ev_add", thread=THREAD, addressed=Addressed.bot_added)
    with env.store.tx() as tx:
        tx.put("trigger", join.id, join.to_json(), at=join.at)
        queue_on_thread(tx, THREAD, [join.id])
        tx.put("disposition", join.id, {"trigger_id": join.id, "result": "queued", "at": 1})
    assert env.evals.start_ready(10) == []
    with env.store.tx() as tx:
        assert tx.get("disposition", join.id)["result"] == "filtered"
        assert not tx.select("thread", "active=1")
    queue(env, "om_request")
    [batch] = env.evals.start_ready(12)
    assert batch.trigger_ids == (key("feishu", "om_request"),)


def test_inflight_join_cannot_be_accepted_by_old_router(env):
    join = trig("ev_join", thread=THREAD, addressed=Addressed.bot_added)
    with env.store.tx() as tx:
        tx.put("trigger", join.id, join.to_json(), at=join.at)
        tx.put("thread", THREAD, {"pending": [], "subscriptions": [], "evaluating": {
            "eval_id": "old", "version": env.configs.current().version, "started_at": 1,
            "trigger_ids": [join.id], "decided": [], "delivered_at": 2}}, active=1)
    env.evals.decide("old", [accept("ev_join", worker="summary")], 3)
    assert not env.fake_tickets.accepted and not env.fake_outbox.queued
    assert not env.evals.outstanding()
    assert last_decision(env).kind == DecisionKind.ignore


def accept(msg, directory="~/work/billing", cli="claude", ack="收到", worker="coding", **kw):
    return {"trigger_id": key("feishu", msg), "kind": "accept", "worker": worker, "cli": cli, "directory": directory,
            "related_directories": [], "title": "标题", "worktree_name": "wt", "ack": ack, "question": None,
            "category": "产品 bug", "reason": "r", **kw}


def ignore(msg):
    return {"trigger_id": key("feishu", msg), "kind": "ignore", "category": "闲聊", "reason": "r"}


def last_decision(env) -> Decision:
    with env.store.tx() as tx:
        return Decision.from_json(tx.select("decision", order="rowid DESC LIMIT 1")[0])


def pending_of(env, thread):
    with env.store.tx() as tx:
        return [tx.get("trigger", t)["source_ref"] for t in tx.get("thread", thread)["pending"]]


def test_trigger_during_eval_goes_to_next_batch(env):
    queue(env, "om_1")
    [b] = env.evals.start_ready(now=1.0)
    queue(env, "om_2")
    assert env.evals.start_ready(now=2.0) == []
    env.evals.decide(b.eval_id, [ignore("om_1")], now=3.0)
    [b2] = env.evals.start_ready(now=4.0)
    assert b2.trigger_ids == (key("feishu", "om_2"),)


def test_timeout_requeues_twice_then_unavailable(env):
    queue(env, "om_1")
    for i in range(3):
        [b] = env.evals.start_ready(now=i * 1000.0)
        env.evals.mark_delivered(b.eval_id, now=i * 1000.0)
        env.evals.expire(now=i * 1000.0 + 121)
    d = last_decision(env)
    assert d.kind == DecisionKind.unavailable and d.reason == "timeout"
    assert env.evals.start_ready(now=5000.0) == []


def test_timeout_counts_from_delivery_not_start(env):
    queue(env, "om_1")
    env.evals.start_ready(now=0.0)
    assert env.evals.expire(now=500.0) == []


def test_decide_after_policy_change_is_rejected_and_requeued(env):
    queue(env, "om_1")
    [b] = env.evals.start_ready(now=1.0)
    env.configs.save({"slots_auto": 5}, env.configs.current().version, "x", 2.0)
    [r] = env.evals.decide(b.eval_id, [accept("om_1")], now=3.0)
    assert r["error"] == "policyChanged" and pending_of(env, b.thread) == ["om_1"]
    assert env.fake_tickets.accepted == []


def test_router_technical_fields_ignored_cli_from_config(env):
    """router 不做技术判断：CLI、目录、仓库、提问字段一律忽略并提示；CLI 按 worker 类型取配置，默认 claude。"""
    queue(env, "om_1")
    [b] = env.evals.start_ready(now=1.0)
    rs = env.evals.decide(b.eval_id, [accept("om_1", directory="/nope", cli="vim", gitee_repo="g/x",
                                             repo_question="哪个？", repo_candidates=["g/x"], question="问")], now=2.0)
    assert rs[0]["ok"] and set(rs[0]["ignored"]) == {"directory", "cli", "gitee_repo", "repo_question",
                                                      "repo_candidates", "question"}
    [item] = env.fake_tickets.accepted
    assert item["cli"] == "claude" and "directory" not in item and "gitee_repo" not in item


def test_person_accept_keeps_and_validates_directory(env):
    """后台人工接单（by_person）可以直接指定目录，目录仍要在配置里。"""
    queue(env, "om_1")
    [b] = env.evals.start_ready(now=1.0)
    rs = env.evals.decide(b.eval_id, [accept("om_1", directory="/nope", by_person=True)], now=2.0)
    assert rs[0]["error"] == "badDirectory" and env.fake_tickets.accepted == []


def test_accept_creates_ticket_and_queues_ack(env):
    queue(env, "om_1")
    [b] = env.evals.start_ready(now=1.0)
    env.evals.mark_delivered(b.eval_id, now=1.5)
    [r] = env.evals.decide(b.eval_id, [accept("om_1", ack="收到，在查")], now=7.5)
    assert r["ok"] and env.fake_outbox.queued[0]["purpose"] == "ack"
    assert env.fake_outbox.queued[0]["key"] == key("ack", key("feishu", "om_1"))
    assert last_decision(env).router_seconds == 6.0


def test_one_bad_item_does_not_block_others(env):
    queue(env, "om_1")
    queue(env, "om_2")
    [b] = env.evals.start_ready(now=1.0)
    rs = env.evals.decide(b.eval_id, [accept("om_1", worker="vim"), ignore("om_2")], now=2.0)
    assert [r["ok"] for r in rs] == [False, True]
    assert rs[0]["error"] == "badWorker"


def test_finished_eval_id_is_rejected(env):
    queue(env, "om_1")
    [b] = env.evals.start_ready(now=1.0)
    env.evals.decide(b.eval_id, [ignore("om_1")], now=2.0)
    [r] = env.evals.decide(b.eval_id, [ignore("om_1")], now=3.0)
    assert r["error"] == "evalFinished"


def test_attach_to_stopped_ticket_returns_error_not_crash(env):
    from person_bot.tickets import TicketStopped

    def refuse(tx, ticket_id, trigger_id, now):
        raise TicketStopped(ticket_id)
    env.fake_tickets.attach = refuse
    queue(env, "om_1")
    [b] = env.evals.start_ready(now=1.0)
    [r] = env.evals.decide(b.eval_id, [{"trigger_id": key("feishu", "om_1"), "kind": "attach", "ticket_id": "k9"}], now=2.0)
    assert r["error"] == "TicketStopped"


def test_outstanding_lists_undelivered_batches(env):
    queue(env, "om_1")
    [b] = env.evals.start_ready(now=1.0)
    assert env.evals.outstanding() == [b]


def _decide_one(env, **kw):
    queue(env, "om_1")
    [b] = env.evals.start_ready(1.0)
    return env.evals.decide(b.eval_id, [accept("om_1", **kw)], now=2.0)[0]


def _with_cards(env):
    from person_bot.cards import Cards
    from person_bot.effects import Effects
    env.cards = Cards(env.store, Effects(env.store), env.fake_outbox)
    env.evals = Evals(env.store, env.configs, env.fake_tickets, env.fake_outbox, repos=env.repos, cards=env.cards)


def _accept_one(env, **kw):
    queue(env, "om_1")
    [b] = env.evals.start_ready(now=1.0)
    env.evals.mark_delivered(b.eval_id, now=1.5)
    return env.evals.decide(b.eval_id, [accept("om_1", **kw)], now=7.5)


def test_accept_qa_opens_card_not_text(env):
    _with_cards(env)
    [r] = _accept_one(env, worker="qa", ack="收到，查一下")
    assert r["ok"], r
    assert env.fake_outbox.queued == []
    with env.store.tx() as tx:
        card = env.cards.get(tx, key("feishu", "om_1"))
    assert card["ack"] == "收到，查一下" and card["worker"] == "qa"


def test_accept_qa_without_ack_still_opens_card(env):
    _with_cards(env)
    [r] = _accept_one(env, worker="summary", ack="")
    with env.store.tx() as tx:
        assert r["ok"] and env.cards.get(tx, key("feishu", "om_1"))["ack"] == ""


def test_accept_coding_opens_card(env):
    _with_cards(env)
    [r] = _accept_one(env, ack="收到")
    assert r["ok"] and env.fake_outbox.queued == []
    with env.store.tx() as tx:
        assert env.cards.get(tx, key("feishu", "om_1"))["worker"] == "coding"
