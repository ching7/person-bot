import pytest

from person_bot.store import Store


@pytest.fixture(autouse=True)
def no_codex_wrapper(monkeypatch, tmp_path):
    """测试不依赖本机有没有 codex 专线包装脚本、代理端口通不通。"""
    monkeypatch.setattr("person_bot.agents.codex.WRAPPER", tmp_path / "no-such-wrapper")
    monkeypatch.setattr("person_bot.config.LOCAL_PROXY_ONLY", False)


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "state")
    yield s
    s.close()


# ---- 收件、研判共用的辅助 ----
from types import SimpleNamespace

from person_bot.config import ConfigStore
from person_bot.ids import key
from person_bot.model import ActorKind, Addressed, Trigger

ME = "ou_me"


def trig(msg_id, actor=ME, addressed=None, thread=None, chat=None, chat_type="group", at=1.0,
         kind=ActorKind.person, text="正文"):
    chat = chat or ("p2p_chat" if chat_type == "p2p" else "c")
    return Trigger(key("feishu", msg_id), "feishu", msg_id, (thread or f"{chat}:{msg_id}",), actor, kind,
                   addressed, chat, chat_type, at, text, {})


def ticket(id):
    return SimpleNamespace(id=id)


def as_p2p(store, t):
    """把工单的来源消息改成私聊。群工单的提问、受阻由程序直接私聊本人（tests/test_owner_asks.py），
    经 router 转给对方的这条路只剩私聊工单在走。"""
    with store.tx() as tx:
        row = tx.get("trigger", t.mandate.trigger_id)
        tx.put("trigger", row["id"], row | {"chat_type": "p2p"}, at=row["at"])
    return t


class FakeOutbox:
    def __init__(self):
        self.queued = []

    def queue(self, tx, **row):
        self.queued.append(row)
        return True


class FakeTickets:
    def __init__(self):
        self.outbox = FakeOutbox()
        self.live, self.ended, self.dm = {}, {}, {}
        self.resume_ok = True
        self.delivered, self.subscribed, self.resumed = [], [], []

    def live_on_thread(self, tx, thread):
        return self.live.get(thread, [])

    def ended_resumable_on_thread(self, tx, thread):
        return self.ended.get(thread, [])

    def deliver(self, tx, ticket_id, trigger, owned, now):
        self.delivered.append((ticket_id, trigger.source_ref, owned))

    def resume_or_reject(self, tx, ticket_id, trigger, now):
        self.resumed.append(ticket_id)
        return self.resume_ok

    def group_candidates(self, tx, trigger, now, window_s):
        return []

    def dm_continuation(self, tx, chat_id, actor, now, window_s):
        return self.dm.get(actor)

    def subscribe(self, tx, ticket_id, thread):
        self.subscribed.append((ticket_id, thread))


@pytest.fixture
def configs(store):
    cs = ConfigStore(store)
    c = cs.current()
    cs.save({"whitelist": [p.to_json() for p in c.whitelist] + [{"name": "我", "open_id": ME}, {"name": "王磊", "open_id": "ou_w"}]},
            c.version, "测试白名单", 0.0)
    return cs


@pytest.fixture
def fake_tickets():
    return FakeTickets()


@pytest.fixture
def intake(store, configs, fake_tickets):
    from person_bot.intake import Intake
    return Intake(store, configs, fake_tickets)


def pending(intake, thread):
    with intake.store.tx() as tx:
        row = tx.get("thread", thread)
    return row["pending"] if row else []


def get_trigger(intake, msg_id):
    with intake.store.tx() as tx:
        return tx.get("trigger", key("feishu", msg_id))
