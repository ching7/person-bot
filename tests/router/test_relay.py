from person_bot.router.relay import Relay


class Fake:
    def __init__(self):
        self.pasted, self.seen_ids, self.on_seen_calls = [], set(), []

    def paste(self, text):
        self.pasted.append(text)

    def seen(self, ids):
        return {i for i in ids if i in self.seen_ids}

    def on_seen(self, item):
        self.on_seen_calls.append(item["msg_id"])


def push(store, relay, *ids):
    with store.tx() as tx:
        for i in ids:
            relay.enqueue(tx, i, f"[msg:{i}] 内容", "candidate", {"eval_id": i}, 0.0)


def step(relay, f, now):
    return relay.step(now, paste=f.paste, seen=f.seen, on_seen=f.on_seen)


def test_relay_order_and_stuck_head(store):
    r, f = Relay(store), Fake()
    push(store, r, "a", "b")
    assert step(r, f, 1.0) == "ok" and f.pasted == ["[msg:a] 内容"]
    step(r, f, 30.0)
    assert f.pasted == ["[msg:a] 内容"]                       # 等确认，不越过 a
    for i in range(10):
        res = step(r, f, 100.0 + i * 61)
    assert res == "stuck" and len(f.pasted) == 5 and "[msg:b] 内容" not in f.pasted


def test_seen_advances_and_calls_back(store):
    r, f = Relay(store), Fake()
    push(store, r, "a", "b")
    step(r, f, 1.0)
    f.seen_ids.add("a")
    step(r, f, 2.0)
    assert f.on_seen_calls == ["a"] and f.pasted[-1] == "[msg:b] 内容"


def test_enqueue_is_idempotent_even_after_done(store):
    r, f = Relay(store), Fake()
    push(store, r, "a")
    step(r, f, 1.0)
    f.seen_ids.add("a")
    step(r, f, 2.0)
    push(store, r, "a")
    assert r.pending() == []


def test_requeue_resets_paste_state(store):
    r, f = Relay(store), Fake()
    push(store, r, "a")
    step(r, f, 1.0)
    r.reset_pastes()
    step(r, f, 2.0)
    assert len(f.pasted) == 2


def test_pending_lists_in_order(store):
    r = Relay(store)
    push(store, r, "x", "y", "z")
    assert [p["msg_id"] for p in r.pending()] == ["x", "y", "z"]
