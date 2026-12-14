from types import SimpleNamespace

import pytest

from person_bot.effects import Effects
from person_bot.channels import OutboxDispatcher
from person_bot.feishu.channel import FeishuChannel
from person_bot.gitee.api import GiteeError
from person_bot.gitee.channel import GiteeChannel
from person_bot.outbox import Outbox


class Api:
    def __init__(self, error=None):
        self.sent, self.error = [], error

    def comment(self, repo, iid, body, ref=None):
        if self.error:
            raise self.error
        self.sent.append((repo, iid, body))


@pytest.fixture
def outbox(store):
    ob = Outbox(store, Effects(store))
    with store.tx() as tx:
        ob.queue(tx, key="k1", ticket_id="t1", worker="coding", channel="gitee:r/x!12", purpose="answer",
                 text="已改成 30 秒", reply_to="r/x!12#5", now=1.0)
    return ob


def rows(store):
    with store.tx() as tx:
        return {r["key"]: r for r in tx.select("outbox")}


def test_sender_posts_comment(store, outbox):
    api = Api()
    OutboxDispatcher(outbox, [GiteeChannel(api)]).run_once(2.0)
    assert api.sent == [("r/x", 12, "已改成 30 秒")] and rows(store)["k1"]["state"] == "sent"


def test_sender_gone_drops(store, outbox):
    OutboxDispatcher(outbox, [GiteeChannel(Api(GiteeError("错误: 请求失败: PullRequest未找到")))]).run_once(2.0)
    assert rows(store)["k1"]["state"] == "dropped"


def test_sender_transient_failure_retries(store, outbox):
    OutboxDispatcher(outbox, [GiteeChannel(Api(GiteeError("dial tcp")))]).run_once(2.0)
    r = rows(store)["k1"]
    assert r["state"] == "pending" and r["failures"] == 1


def test_feishu_sender_ignores_gitee_rows(store, outbox):
    api = SimpleNamespace(reply=lambda *a, **k: pytest.fail("不该发飞书"), create=lambda *a, **k: pytest.fail("x"))
    OutboxDispatcher(outbox, [FeishuChannel(api)]).run_once(2.0)
    assert rows(store)["k1"]["state"] == "pending"
