import pytest

from person_bot.store import Store, StoreLocked


def test_put_get_roundtrip(store):
    with store.tx() as tx:
        tx.put("ticket", "t1", {"title": "x"}, open=1, created_at=1.0)
    with store.tx() as tx:
        assert tx.get("ticket", "t1") == {"title": "x"}
        assert tx.select("ticket", "open=1")[0]["title"] == "x"


def test_insert_new_does_not_overwrite(store):
    with store.tx() as tx:
        assert tx.insert_new("trigger", "a", {"v": 1}, at=1.0) is True
        assert tx.insert_new("trigger", "a", {"v": 2}, at=1.0) is False
        assert tx.get("trigger", "a") == {"v": 1}


def test_rollback_on_error(store):
    with pytest.raises(RuntimeError):
        with store.tx() as tx:
            tx.kv_set("k", 1)
            raise RuntimeError
    with store.tx() as tx:
        assert tx.kv_get("k") is None


def test_second_store_on_same_dir_is_locked(tmp_path):
    s = Store(tmp_path / "s")
    with pytest.raises(StoreLocked):
        Store(tmp_path / "s")
    s.close()


def test_nested_tx_joins_outer_and_rolls_back_together(store):
    with pytest.raises(RuntimeError):
        with store.tx() as outer:
            with store.tx() as inner:
                assert inner is outer
                inner.kv_set("k", 1)
            raise RuntimeError
    with store.tx() as tx:
        assert tx.kv_get("k") is None


def test_failed_begin_does_not_leave_store_in_fake_tx(tmp_path):
    import sqlite3
    s = Store(tmp_path / "s")
    s.db.execute("PRAGMA busy_timeout=0")
    other = sqlite3.connect(tmp_path / "s" / "person-bot.db", isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    with pytest.raises(sqlite3.OperationalError):
        with s.tx():
            pass
    other.execute("ROLLBACK")
    other.close()
    with pytest.raises(RuntimeError):
        with s.tx() as tx:
            tx.kv_set("k", 1)
            raise RuntimeError
    with s.tx() as tx:
        assert tx.kv_get("k") is None
    s.close()


def test_store_is_safe_across_threads(store):
    import threading
    errors = []

    def bump():
        try:
            for _ in range(50):
                with store.tx() as tx:
                    tx.kv_set("n", (tx.kv_get("n") or 0) + 1)
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    threads = [threading.Thread(target=bump) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    with store.tx() as tx:
        assert tx.kv_get("n") == 200


def test_tx_after_close_raises_cleanly(tmp_path):
    from person_bot.store import StoreClosed
    s = Store(tmp_path / "s")
    s.close()
    with pytest.raises(StoreClosed):
        with s.tx():
            pass
