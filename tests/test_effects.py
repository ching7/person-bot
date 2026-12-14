from person_bot.effects import Effects


def enq(store, effects, kind="reply", k="k1", payload=None, now=0.0):
    with store.tx() as tx:
        effects.enqueue(tx, kind, k, payload or {"v": 1}, now)


def take(effects, kind="reply", now=1e9):
    return effects.due(kind, now, 10)[0]


def test_enqueue_is_idempotent_and_keeps_position(store):
    fx = Effects(store)
    enq(store, fx, k="a")
    enq(store, fx, k="b")
    first = take(fx)
    enq(store, fx, k="a", payload={"v": 2})
    again = take(fx)
    assert again.key == "a" and again.seq == first.seq and again.generation == first.generation + 1
    assert again.payload == {"v": 2}


def test_backoff_doubles_to_cap(store):
    fx = Effects(store)
    enq(store, fx)
    e = take(fx)
    dues = []
    for _ in range(8):
        fx.failed(e, "x", now=0.0)
        e = take(fx)
        dues.append(e.due)
    assert dues == [5, 10, 20, 40, 80, 160, 300, 300]


def test_stale_generation_done_does_not_delete_new_payload(store):
    fx = Effects(store)
    enq(store, fx)
    old = take(fx)
    enq(store, fx, payload={"v": 2})
    fx.done(old)
    assert take(fx).payload == {"v": 2}
    fx.done(take(fx))
    assert fx.due("reply", 1e9, 10) == []


def test_later_does_not_count_as_failure(store):
    fx = Effects(store)
    enq(store, fx, kind="delivery")
    e = take(fx, "delivery")
    fx.later(e, now=100.0)
    e = take(fx, "delivery")
    assert e.attempts == 0 and e.due == 102.0
    assert fx.due("delivery", 101.0, 10) == []


def test_health_error_after_three_failures(store):
    fx = Effects(store)
    enq(store, fx)
    for i in range(3):
        assert fx.health("reply") == "ok"
        fx.failed(take(fx), "x", now=0.0)
    assert fx.health("reply") == "error"


def test_launch_gives_up_after_three_transient_failures(store):
    fx = Effects(store)
    enq(store, fx, kind="launch")
    results = [fx.failed(take(fx, "launch"), "429", now=0.0, transient=True) for _ in range(3)]
    assert results == [None, None, "give_up"]
