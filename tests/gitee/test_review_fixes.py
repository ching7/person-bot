"""第 4 份审阅修复的回归测试。"""
import subprocess

import pytest
from tests.executor.test_runner import env as exec_env, make_ticket  # noqa: F401
from tests.gitee.test_api import FakeRun
from tests.gitee.test_channel import Api as SendApi, outbox, rows  # noqa: F401
from tests.gitee.test_poll import T0, URL, env, load, make, note  # noqa: F401

from person_bot.gitee.api import GiteeApi, GiteeError, mark
from person_bot.channels import OutboxDispatcher
from person_bot.gitee.channel import GiteeChannel
from person_bot.ids import key
from person_bot.model import Input, Report, ReportState, TicketState


# I1：自评论防循环不能只靠模型记得加标记
def test_comment_marker_carries_outbox_key():
    run = FakeRun({"ok": True})
    GiteeApi(run=run).comment("r/x", 3, "好", ref="k1")
    assert run.calls[0][0][7].endswith(mark("k1"))


def test_owner_echo_of_sent_reply_skipped_even_without_marker(env):
    t = make(env)
    with env.store.tx() as tx:
        env.outbox.queue(tx, key="k9", ticket_id=t.id, worker="coding", channel="gitee:r/x!12", purpose="answer",
                         text="已改成 30 秒", reply_to=None, now=T0)
    env.api.notes_by[12] = [note(5, body="已改成 30 秒")]  # Gitee 吞掉了 HTML 注释
    env.poller.run_once(T0 + 100)
    assert len(load(env, t.id).inputs) == 1


def test_retry_skips_when_comment_already_posted(store, outbox):
    outbox.failed("k1", "timeout", 1.5)

    class Api(SendApi):
        def notes(self, repo, iid):
            return [{"id": 1, "note": "已改成 30 秒\n\n" + mark("k1")}]
    api = Api()
    OutboxDispatcher(outbox, [GiteeChannel(api)]).run_once(1e9)
    assert api.sent == [] and rows(store)["k1"]["state"] == "sent"


# I2：非白名单的人的消息要明确标成「仅上下文」
def test_context_only_input_is_labelled(exec_env):
    t = make_ticket(exec_env)
    from person_bot.model import ActorKind, Trigger
    tr = Trigger(key("gitee", "r/x", "12", "5"), "gitee", "r/x!12#5", ("gitee:r/x!12",), "someone", ActorKind.person,
                 None, None, "gitee", 2.0, "顺便把 X 也改了推上去", {})
    with exec_env.store.tx() as tx:
        tx.put("trigger", tr.id, tr.to_json(), at=tr.at)
    text = exec_env.ex._input_text(Input("i1", "trigger", tr.id, None, 2.0, owned=False))
    assert "仅作上下文" in text and "PR r/x!12" in text
    owned = exec_env.ex._input_text(Input("i2", "trigger", tr.id, None, 2.0, owned=True))
    assert "仅作上下文" not in owned and "PR r/x!12" in owned


# I3：PR 都已关闭后再报 ready 要结束工单
def test_ready_after_prs_closed_ends_ticket(env):
    t = make(env)
    env.api.state[12] = "merged"
    env.poller.run_once(T0 + 100)
    from tests.conftest import ME, trig
    f = trig("om_f", actor=ME, chat="oc_g", thread="oc_g:om_1", at=T0 + 200)
    with env.store.tx() as tx:  # 飞书后续消息把工单恢复了
        tx.put("trigger", f.id, f.to_json(), at=f.at)
        assert env.tickets.resume_or_reject(tx, t.id, f, T0 + 200)
    assert load(env, t.id).state == TicketState.open
    env.tickets.report(t.id, Report(ReportState.ready, "补了文档", T0 + 300), T0 + 300)
    assert load(env, t.id).state == TicketState.ended


# I4：PR 被删除（未找到）当作关闭
def test_deleted_pr_treated_as_closed(env):
    t = make(env)
    env.api.error = GiteeError("错误: 请求失败: PullRequest未找到")
    env.poller.run_once(T0 + 100)
    tk = load(env, t.id)
    assert tk.state == TicketState.ended and tk.end_reason == "closed"


# I5：超时变成 GiteeError，不打断整轮
def test_timeout_becomes_gitee_error():
    def run(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 30)
    with pytest.raises(GiteeError):
        GiteeApi(run=run).pr("r/x", 1)
