from types import SimpleNamespace

import pytest
from tests.conftest import ME, trig

from person_bot.config import ConfigStore, Person
from person_bot.effects import Effects
from person_bot.gitee.api import MARK, GiteeError
from person_bot.gitee.poll import PrPoller, from_note
from person_bot.intake import Intake
from person_bot.model import ActorKind, Addressed, Report, ReportState, Ticket, TicketState
from person_bot.outbox import Outbox
from person_bot.tickets import Tickets

URL = "https://gitee.example.com/osc/_source/r/x/-/pull_requests/12"
URL2 = "https://gitee.example.com/osc/_source/r/x/-/pull_requests/13"


class FakeApi:
    def __init__(self):
        self.notes_by, self.state, self.error = {}, {}, None

    def notes(self, repo, iid):
        if self.error:
            raise self.error
        return self.notes_by.get(iid, [])

    def pr(self, repo, iid):
        if self.error:
            raise self.error
        return {"iid": iid, "state": self.state.get(iid, "opened")}


def note(i, user="linxiao", body="请把超时改成 30 秒", at="2026-11-06T12:00:10.000000+08:00"):
    return {"id": i, "note": body, "author": {"username": user, "name": user}, "created_at": at}


T0 = 1793937600.0  # 2026-11-06T12:00:00+08:00


@pytest.fixture
def env(store):
    configs = ConfigStore(store)
    c = configs.current()
    configs.save({"whitelist": [{"name": "林晓", "open_id": ME, "gitee": "linxiao"}],
                  "owner_open_id": ME, "gitee_poll_s": 60}, c.version, "t", 0.0)
    effects = Effects(store)
    outbox = Outbox(store, effects)
    tickets = Tickets(store, configs, effects, outbox)
    e = SimpleNamespace(store=store, configs=configs, effects=effects, outbox=outbox, tickets=tickets,
                        intake=Intake(store, configs, tickets), api=FakeApi())
    e.poller = PrPoller(store, configs, e.intake, tickets, outbox, e.api)
    return e


def make(env, msg="om_1", prs=(URL,)):
    t = trig(msg, actor=ME, addressed=Addressed.mention_bot, chat="oc_g", thread=f"oc_g:{msg}")
    item = {"eval_id": f"ev-{msg}", "kind": "accept", "worker": "coding", "cli": "claude", "directory": None,
            "title": "修超时", "category": "产品 bug"}
    with env.store.tx() as tx:
        tx.put("trigger", t.id, t.to_json(), at=t.at)
        tk = env.tickets.accept(tx, trigger=t, item=item, policy_version=2, now=T0)
    for p in prs:
        env.tickets.report(tk.id, Report(ReportState.progress, "PR 已开", T0, pr=p), T0)
    return tk


def load(env, tid) -> Ticket:
    with env.store.tx() as tx:
        return env.tickets.load(tx, tid)


def test_from_note_fields(env):
    c = env.configs.current()
    t = from_note("r/x", 12, note(5), c)
    assert t.source == "gitee" and t.source_ref == "r/x!12#5" and t.threads == ("gitee:r/x!12",)
    assert t.actor == "linxiao" and t.actor_kind == ActorKind.person and t.chat_type == "gitee" and t.addressed is None
    assert from_note("r/x", 12, note(6, user="project_1_bot"), c).actor_kind == ActorKind.bot


def test_marked_and_empty_notes_skipped(env):
    c = env.configs.current()
    assert from_note("r/x", 12, note(5, body=f"好的\n\n{MARK}"), c) is None
    assert from_note("r/x", 12, note(5, body="  "), c) is None


def test_new_comment_from_whitelisted_wakes_ticket(env):
    t = make(env)
    env.api.notes_by[12] = [note(5)]
    env.poller.run_once(T0 + 100)
    inp = load(env, t.id).inputs[-1]
    assert inp.kind == "trigger" and inp.owned
    assert env.effects.due("delivery", T0 + 101, 10)


def test_comment_from_stranger_is_context(env):
    t = make(env)
    env.api.notes_by[12] = [note(5, user="someone")]
    env.poller.run_once(T0 + 100)
    assert not load(env, t.id).inputs[-1].owned


def test_only_notes_after_binding(env):
    t = make(env)
    env.api.notes_by[12] = [note(4, at="2026-11-06T11:00:00.000000+08:00"), note(5)]
    env.poller.run_once(T0 + 100)
    assert [i.trigger_id for i in load(env, t.id).inputs].count(None) == 0
    assert len(load(env, t.id).inputs) == 2


def test_cursor_advances_and_dedups(env):
    t = make(env)
    env.api.notes_by[12] = [note(5)]
    env.poller.run_once(T0 + 100)
    env.poller.run_once(T0 + 200)
    assert len(load(env, t.id).inputs) == 2
    with env.store.tx() as tx:
        assert tx.kv_get("gitee-pr:r/x!12")["cursor"] == 5


def test_merged_ends_ticket_and_notifies_once(env):
    t = make(env)
    env.api.state[12] = "merged"
    env.poller.run_once(T0 + 100)
    env.poller.run_once(T0 + 200)
    tk = load(env, t.id)
    assert tk.state == TicketState.ended and tk.end_reason == "merged"
    with env.store.tx() as tx:
        rows = [r for r in tx.select("outbox") if r["purpose"] == "notice"]
    assert [r["text"] for r in rows] == ["PR !12 已合并"] and rows[0]["channel"] == "oc_g:om_1"
    assert rows[0]["reply_to"] == "om_1"


def test_ticket_with_two_prs_ends_after_both(env):
    t = make(env, prs=(URL, URL2))
    env.api.state[12] = "closed"
    env.poller.run_once(T0 + 100)
    assert load(env, t.id).state == TicketState.open
    env.api.state[13] = "merged"
    env.poller.run_once(T0 + 200)
    tk = load(env, t.id)
    assert tk.state == TicketState.ended and tk.end_reason == "merged"


def test_all_closed_reason_closed(env):
    t = make(env)
    env.api.state[12] = "closed"
    env.poller.run_once(T0 + 100)
    assert load(env, t.id).end_reason == "closed"


def test_api_error_keeps_cursor(env):
    make(env)
    env.api.error = GiteeError("dial tcp: no such host")
    env.poller.run_once(T0 + 100)
    with env.store.tx() as tx:
        assert tx.kv_get("gitee-poll-error:r/x!12")["error"].startswith("dial tcp")
        assert tx.kv_get("gitee-pr:r/x!12")["cursor"] is None


def test_throttled_by_poll_interval(env):
    t = make(env)
    env.poller.run_once(T0 + 100)
    env.api.notes_by[12] = [note(5)]
    env.poller.run_once(T0 + 130)
    assert len(load(env, t.id).inputs) == 1
    env.poller.run_once(T0 + 161)
    assert len(load(env, t.id).inputs) == 2
