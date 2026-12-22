"""业务事件日志与运行日志限频。"""
import json
import logging

from person_bot.__main__ import RateLimit
from person_bot.events import Events
from person_bot.outbox import Outbox
from person_bot.effects import Effects


def test_events_append_jsonl_by_month_without_none_fields(tmp_path):
    ev = Events(tmp_path)
    ev.log("report", 1797480818.0, ticket="T-0042", chat="某群", actor="worker", state="ready", chars=300,
           question=None)
    ev.log("ticket_end", 1797481576.0, ticket="T-0042", chat="某群", reason="completed")
    files = sorted((tmp_path / "events").glob("events-*.jsonl"))
    assert len(files) == 1
    rows = [json.loads(l) for l in files[0].read_text(encoding="utf-8").splitlines()]
    assert [r["event"] for r in rows] == ["report", "ticket_end"]
    assert rows[0]["data"] == {"state": "ready", "chars": 300}   # None 的字段不写
    assert rows[0]["ticket"] == "T-0042" and rows[0]["chat"] == "某群"


def test_events_read_filters_by_time(tmp_path):
    ev = Events(tmp_path)
    for at in (100.0, 200.0, 300.0):
        ev.log("turn", at, ticket="T-0001")
    assert [r["at"] for r in ev.read(150.0)] == [200.0, 300.0]
    assert [r["at"] for r in ev.read(150.0, 300.0)] == [200.0]


def test_events_without_state_dir_is_noop():
    Events(None).log("turn", 1.0)
    assert Events(None).read(0) == []


def _rec(name, level, msg):
    return logging.LogRecord(name, level, __file__, 1, msg, None, None)


def test_rate_limit_merges_repeated_network_warnings():
    now = [0.0]
    f = RateLimit(window_s=600, clock=lambda: now[0])
    msg = "轮询 oc_00000000000000000000000000000001 失败：-1 Max retries exceeded"
    assert f.filter(_rec("person_bot.feishu.poll", logging.WARNING, msg)) is True
    now[0] = 30
    # 换了一个群、数字不同，仍算同一类
    other = "轮询 oc_00000000000000000000000000000002 失败：-2 Max retries exceeded"
    assert f.filter(_rec("person_bot.feishu.poll", logging.WARNING, other)) is False
    assert f.filter(_rec("person_bot.feishu.poll", logging.WARNING, msg)) is False
    now[0] = 700
    r = _rec("person_bot.feishu.poll", logging.WARNING, msg)
    assert f.filter(r) is True
    assert "同类 2 条已合并" in r.getMessage()


def test_rate_limit_leaves_business_logs_and_own_errors_alone():
    f = RateLimit(window_s=600, clock=lambda: 0.0)
    for _ in range(3):
        assert f.filter(_rec("person_bot.tickets", logging.WARNING, "工单 PR 链接无法识别")) is True
        assert f.filter(_rec("person_bot.feishu.live", logging.ERROR, "飞书长连接断开超过 300 秒")) is True
    # SDK 的重复错误也限频
    assert f.filter(_rec("Lark", logging.ERROR, "connect failed, err: x")) is True
    assert f.filter(_rec("Lark", logging.ERROR, "connect failed, err: x")) is False


def test_outbox_logs_dropped_notification(store, tmp_path):
    ev = Events(tmp_path)
    outbox = Outbox(store, Effects(store))
    outbox.events = ev
    with store.tx() as tx:
        outbox.queue(tx, key="k1", ticket_id=None, worker=None, channel="user:ou_x", purpose="attention",
                     text="提醒", reply_to=None, now=1.0)
    outbox.gone("k1", "chatGone", 2.0)
    rows = ev.read(0)
    assert rows and rows[-1]["event"] == "notify_fail"
    assert rows[-1]["chat"] == "私聊" and rows[-1]["data"]["purpose"] == "attention"


# ---- 工单生命周期里的事件（复现 T-0042：请求人追问、本人下场）----
from conftest import ME, trig
from test_tickets import FakeEffects, FakeOutbox, accepted_ticket, item  # noqa: F401
from types import SimpleNamespace

import pytest

from person_bot.model import Addressed, Report, ReportState
from person_bot.tickets import Tickets

COLLEAGUE = "ou_colleague"


@pytest.fixture
def env(store, configs, tmp_path):
    c = configs.current()
    configs.save({"whitelist": [{"open_id": COLLEAGUE, "name": "同事"}],
                  "directories": [{"path": "~/work/billing", "kind": "code", "description": "计费",
                                   "default_cli": "claude", "worktree": True}]}, c.version, "白名单", 0.0)
    e = SimpleNamespace(store=store, configs=configs, effects=FakeEffects(), outbox=FakeOutbox(),
                        events=Events(tmp_path / "ev"))
    e.tickets = Tickets(store, configs, e.effects, e.outbox, events=e.events)
    return e


def _names(env):
    return [(r["event"], r["actor"]) for r in env.events.read(0)]


def test_ticket_lifecycle_events_have_ticket_number_and_no_message_text(env):
    t = accepted_ticket(env, actor=COLLEAGUE, now=10.0)
    env.tickets.report(t.id, Report(ReportState.ready, "结论：已改好", 70.0), 70.0)
    rows = env.events.read(0)
    assert [r["event"] for r in rows] == ["ticket_open", "report", "ticket_end"]
    assert all(r["ticket"] == "T-0001" for r in rows)
    assert rows[0]["actor"] == "whitelist" and rows[0]["data"]["worker"] == "coding"
    assert rows[1]["data"] == {"state": "ready", "chars": len("结论：已改好")}
    assert rows[2]["data"]["reason"] == "completed" and rows[2]["data"]["duration_s"] == 60
    raw = "".join(f.read_text(encoding="utf-8") for f in env.events.dir.glob("events-*.jsonl"))
    assert raw and "已改好" not in raw


def test_requester_followup_and_owner_step_in_are_logged(env):
    t = accepted_ticket(env, actor=COLLEAGUE, now=10.0)
    env.tickets.report(t.id, Report(ReportState.ready, "结论", 70.0), 70.0)
    again = trig("om_again", actor=COLLEAGUE, thread=t.channels[0], addressed=Addressed.mention_bot, at=100.0)
    mine = trig("om_mine", actor=env.configs.current().owner_open_id, thread=t.channels[0],
                addressed=Addressed.mention_bot, at=130.0)
    with env.store.tx() as tx:
        for x in (again, mine):
            tx.put("trigger", x.id, x.to_json(), at=x.at)
        assert env.tickets.resume_or_reject(tx, t.id, again, 100.0)
        env.tickets.deliver(tx, t.id, mine, True, 130.0)
    rows = {r["event"]: r for r in env.events.read(0)}
    assert rows["followup"]["data"]["since_result_s"] == 30 and rows["followup"]["actor"] == "whitelist"
    assert rows["owner_step_in"]["data"]["since_result_s"] == 60 and rows["owner_step_in"]["actor"] == "owner"


# ---- 需本人处理的事（pb report --owner-todo）----
def test_owner_todo_dms_owner_lists_pending_and_survives_ticket_end(env):
    t = accepted_ticket(env, actor=COLLEAGUE, now=10.0)
    env.tickets.report(t.id, Report(ReportState.ready, "结论：脚本已改好", 70.0, owner_todo="确认是否对外发布这份脚本"), 70.0)
    with env.store.tx() as tx:
        todos = env.tickets.open_owner_todos(tx)
        ended = env.tickets.load(tx, t.id).state
    assert ended == "ended"                                   # 对方的结果不被卡住
    assert [x["text"] for x in todos] == ["确认是否对外发布这份脚本"] and todos[0]["short"] == "T-0001"
    dm = [q for q in env.outbox.queued if q["purpose"] == "attention"]
    assert len(dm) == 1 and dm[0]["channel"] == f"user:{env.configs.current().owner_open_id}"
    assert "确认是否对外发布这份脚本" in dm[0]["text"] and "T-0001" in dm[0]["text"]
    assert "回复 1：已处理" in dm[0]["text"] and "回复 2：不处理" in dm[0]["text"]     # 默认两个选项
    created = [r for r in env.events.read(0) if r["event"] == "owner_todo"]
    assert created[0]["data"]["stage"] == "created"
    assert "确认是否对外发布" not in json.dumps(created, ensure_ascii=False)   # 事件日志不含正文


def test_report_that_hands_work_to_owner_without_flag_is_rejected(env):
    t = accepted_ticket(env, actor=COLLEAGUE, now=10.0)
    with pytest.raises(ValueError, match="--owner-todo"):
        env.tickets.report(t.id, Report(ReportState.ready, "下一步：需要林晓把新脚本发到本话题", 70.0), 70.0)
    with pytest.raises(ValueError, match="--owner-todo"):
        env.tickets.report(t.id, Report(ReportState.ready, "**下一步**\n- 林晓：转发文件", 70.0), 70.0)
    # 只是提到名字、没有把事交给她的不拦
    env.tickets.report(t.id, Report(ReportState.progress, "按林晓上周定的口径核对", 71.0), 71.0)


def test_finish_owner_todo_by_label_and_single_default(env):
    a = accepted_ticket(env, actor=COLLEAGUE, msg="om_a", now=10.0)
    b = accepted_ticket(env, actor=COLLEAGUE, msg="om_b", now=11.0)
    env.tickets.report(a.id, Report(ReportState.ready, "结论", 20.0, owner_todo="事一"), 20.0)
    env.tickets.report(b.id, Report(ReportState.ready, "结论", 21.0, owner_todo="事二"), 21.0)
    with env.store.tx() as tx:
        assert [x["text"] for x in env.tickets.finish_owner_todo(tx, 31.0, "dm", label="T-0002", choice=1)] == ["事二"]
        assert [x["text"] for x in env.tickets.finish_owner_todo(tx, 80.0, "dm")] == ["事一"]   # 不带工单号取最近一条
        assert env.tickets.open_owner_todos(tx) == []
    done = [r for r in env.events.read(0) if r["event"] == "owner_todo" and r["data"]["stage"] == "done"]
    assert [(r["ticket"], r["data"]["took_s"], r["data"]["choice"]) for r in done] == [("T-0002", 10, 2), ("T-0001", 60, 1)]


def test_two_todos_on_one_ticket_pair_by_id_in_the_review(env):
    """T-0045：同一张工单先后留了两条待办，只处理了后一条。复盘按待办 id 配对，剩下的正是没处理的那条。"""
    from person_bot import review
    t = accepted_ticket(env, actor=COLLEAGUE, now=10.0)
    env.tickets.report(t.id, Report(ReportState.blocked, "文件被拦", 20.0, owner_todo="事一"), 20.0)
    env.tickets.report(t.id, Report(ReportState.blocked, "确认后仍被拦", 30.0, owner_todo="事二"), 30.0)
    with env.store.tx() as tx:
        first, second = env.tickets.open_owner_todos(tx)
        env.tickets.finish_owner_todo(tx, 40.0, "web", todo_id=second["id"])
    rows = [r["data"] for r in env.events.read(0) if r["event"] == "owner_todo"]
    assert [(d["stage"], d["todo"]) for d in rows] == [("created", first["id"]), ("created", second["id"]),
                                                       ("done", second["id"])]
    assert [e["data"]["todo"] for e in review._open_todos(env.events.read(0))] == [first["id"]]
