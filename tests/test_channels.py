from person_bot.channels import Outcome, OutboxDispatcher
from tests.gitee.test_channel import outbox, rows  # noqa: F401
from tests.test_pause import pause


class Fake:
    def __init__(self, prefix, fail_first=False):
        self.prefix, self.fail_first, self.got = prefix, fail_first, []

    def owns(self, channel):
        return channel.startswith(self.prefix)

    def send(self, row):
        self.got.append(row["key"])
        if self.fail_first and len(self.got) == 1:
            raise RuntimeError("boom")
        return Outcome("sent")


def put(ob, store, key, channel, ticket):
    with store.tx() as tx:
        ob.queue(tx, key=key, ticket_id=ticket, worker="coding", channel=channel, purpose="answer",
                 text="x", reply_to=None, now=1.0)


def test_dispatcher_routes_by_prefix(store, outbox):
    put(outbox, store, "k2", "oc_1", "t2")
    a, g = Fake("oc_"), Fake("gitee:")
    stats = OutboxDispatcher(outbox, [a, g]).run_once(2.0)
    assert a.got == ["k2"] and g.got == ["k1"] and stats == {"sent": 2, "gone": 0, "failed": 0}


def test_dispatcher_survives_channel_exception(store, outbox):
    put(outbox, store, "k2", "gitee:r/y!1", "t2")
    g = Fake("gitee:", fail_first=True)
    stats = OutboxDispatcher(outbox, [g]).run_once(2.0)
    r = rows(store)
    assert stats == {"sent": 1, "gone": 0, "failed": 1}
    assert r["k1"]["error"] == "-1 boom" and r["k2"]["state"] == "sent"


def test_dispatcher_paused_sends_nothing(store, outbox):
    pause(store, True, 1.0)
    g = Fake("gitee:")
    assert OutboxDispatcher(outbox, [g]).run_once(2.0) == {"sent": 0, "gone": 0, "failed": 0}
    assert g.got == []
