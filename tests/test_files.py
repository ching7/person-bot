"""worker 交付文件（pb file）：默认传云文档发链接；拦下的由本人二选一，放行后程序自己发。"""
import dataclasses
import json
from types import SimpleNamespace

import pytest
from conftest import ME, trig
from test_tickets import FakeEffects

from person_bot.events import Events
from person_bot.feishu.api import Sent
from person_bot.files import Archive, FileDelivery, scan
from person_bot.model import Addressed, Assignment, AssignmentState
from person_bot.tickets import Tickets

COLLEAGUE = "ou_colleague"


class FakeOutbox:
    def __init__(self):
        self.queued, self.withdrawn = [], []

    def queue(self, tx, **kw):
        self.queued.append(kw)
        return True

    def withdraw(self, key, now):
        self.withdrawn.append(key)


class FakeApi:
    def __init__(self, ok=True):
        self.ok, self.sent = ok, []

    def send_file(self, reply_to, path, uuid):
        self.sent.append((reply_to, str(path)))
        return Sent(True, False, 0, "ok", "om_file") if self.ok else Sent(False, False, 99, "boom", None)


class FakeArchive:
    def __init__(self, fail=False):
        self.fail, self.put_calls, self.user_grants = fail, [], []

    def put(self, file, chat, chat_id=None):
        if self.fail:
            raise RuntimeError("云空间不可用")
        self.put_calls.append((file.name, chat, chat_id))
        return {"token": "boxtoken", "url": "https://x.example/file/boxtoken"}

    def grant_user(self, token, open_id):
        self.user_grants.append((token, open_id))


def make_env(store, configs, tmp_path, chat_type="group"):
    work = tmp_path / "work"
    work.mkdir()
    c = configs.current()
    configs.save({"whitelist": [{"open_id": COLLEAGUE, "name": "周航"}]}, c.version, "白名单", 0.0)
    e = SimpleNamespace(store=store, configs=configs, events=Events(tmp_path / "ev"), work=work, api=FakeApi(),
                        archive=FakeArchive(), outbox=FakeOutbox(), effects=FakeEffects())
    e.tickets = Tickets(store, configs, e.effects, e.outbox, events=e.events)
    t0 = trig("om_root", actor=COLLEAGUE, addressed=Addressed.mention_bot, chat="oc_group", chat_type=chat_type,
              thread="oc_group:om_root")
    with store.tx() as tx:
        tx.put("trigger", t0.id, t0.to_json(), at=t0.at)
        tx.kv_set("feishu-chat-names", {"oc_group": "项目交付群"})
        tx.kv_set("feishu-user-names", {COLLEAGUE: "周航 hangzhou1"})
        t = e.tickets.accept(tx, trigger=t0, policy_version=1, now=1.0, item={
            "eval_id": "ev", "worker": "coding", "cli": "claude", "title": "改脚本", "category": "其他"})
        a = Assignment("a1", AssignmentState.running, 1.0, None, False, workdir=str(work), token="tok")
        e.tickets.save(tx, dataclasses.replace(t, assignments=(a,)))
        e.ticket = e.tickets.load(tx, t.id)
    e.files = FileDelivery(store, e.tickets, e.api, e.archive, outbox=e.outbox)
    return e


@pytest.fixture
def env(store, configs, tmp_path):
    return make_env(store, configs, tmp_path)


def file_events(env):
    return [r["data"] for r in env.events.read(0) if r["event"] == "file"]


def links(env):
    return [q for q in env.outbox.queued if q["channel"] == "oc_group:om_root"]


def owner_dms(env):
    return [q for q in env.outbox.queued if q["purpose"] == "attention"]


# ---- 默认：传云文档，话题里发链接，不发文件消息 ----
def test_file_is_uploaded_to_group_folder_and_link_posted_in_thread(env):
    (env.work / "minio_migrate.sh").write_text("#!/bin/bash\necho ok\n")
    code, out = env.files.deliver(env.ticket, {"path": "minio_migrate.sh"}, 5.0)
    assert code == 200 and out["url"] == "https://x.example/file/boxtoken"
    assert env.archive.put_calls == [("minio_migrate.sh", "项目交付群", "oc_group")]   # 群文件夹，对该群可读
    assert env.api.sent == []                                                               # 不再往群里发文件消息
    assert len(links(env)) == 1 and "minio_migrate.sh" in links(env)[0]["text"]
    assert "https://x.example/file/boxtoken" in links(env)[0]["text"]
    assert file_events(env)[-1]["queued"] is True and file_events(env)[-1]["to"] == "云文档链接"


def test_private_chat_file_is_granted_to_the_requester_only(store, configs, tmp_path):
    env = make_env(store, configs, tmp_path, chat_type="p2p")
    (env.work / "a.md").write_text("文档")
    assert env.files.deliver(env.ticket, {"path": "a.md"}, 5.0)[0] == 200
    assert env.archive.put_calls == [("a.md", "私聊", None)]            # 私聊文件夹不对任何群开放
    assert env.archive.user_grants == [("boxtoken", COLLEAGUE)]        # 只授权给对方本人


def test_falls_back_to_file_message_when_cloud_docs_unavailable(env):
    env.files.archive = FakeArchive(fail=True)
    (env.work / "a.md").write_text("文档")
    code, out = env.files.deliver(env.ticket, {"path": "a.md"}, 5.0)
    assert code == 200 and len(env.api.sent) == 1 and links(env) == []
    assert file_events(env)[-1]["to"] == "文件消息" and "云空间不可用" in file_events(env)[-1]["archive_error"]


def test_both_channels_failing_is_reported_to_worker(env):
    env.files.archive, env.files.api = FakeArchive(fail=True), FakeApi(ok=False)
    (env.work / "a.md").write_text("文档")
    assert env.files.deliver(env.ticket, {"path": "a.md"}, 5.0)[0] == 502


def test_missing_file_is_a_plain_error(env):
    code, out = env.files.deliver(env.ticket, {"path": "nope.txt"}, 5.0)
    assert code == 400 and "找不到" in out["error"] and owner_dms(env) == []


# ---- 拦下：程序直接问本人，两个选项 ----
@pytest.mark.parametrize("content", [
    "SRC_SK=Abcd1234efgh\n", "password: hunter2hunter2\n", "-----BEGIN RSA PRIVATE KEY-----\nxx\n",
    "Cookie: bk_token=0123456789abcdef0123456789\n", "mongodb://admin:S3cretPw@10.0.0.1:27017/db\n",
    "DB_PASSWORD=Test123456\n"])
def test_sensitive_file_is_held_and_owner_is_asked_with_two_options(env, content):
    (env.work / "db.env").write_text(content)
    code, out = env.files.deliver(env.ticket, {"path": "db.env"}, 5.0)
    assert code == 202 and out["held"] is True and "不要重试" in out["note"]
    assert [(d["sent"], d["name"]) for d in file_events(env)] == [(False, "db.env")]   # 带文件名，复盘按文件去重
    assert env.archive.put_calls == [] and env.api.sent == [] and links(env) == []
    dm = owner_dms(env)
    assert len(dm) == 1 and "回复 1：放行，发给对方" in dm[0]["text"] and "回复 2：不发" in dm[0]["text"]
    assert "db.env" in dm[0]["text"] and "周航" in dm[0]["text"]
    assert "/work/" not in dm[0]["text"]                      # 私聊里不出现本机路径
    with env.store.tx() as tx:
        todo = env.tickets.open_owner_todos(tx)[0]
    assert todo["action"] == {"type": "file", "path": str((env.work / "db.env").resolve()), "name": "db.env"}


def test_worker_retry_of_held_file_does_not_ask_owner_twice(env):
    (env.work / "db.env").write_text("DB_PASSWORD=Test123456\n")
    env.files.deliver(env.ticket, {"path": "db.env"}, 5.0)
    env.files.deliver(env.ticket, {"path": "db.env"}, 6.0)
    with env.store.tx() as tx:
        assert len(env.tickets.open_owner_todos(tx)) == 1
    assert len(owner_dms(env)) == 1


def test_file_outside_workdir_is_held_too(env, tmp_path):
    other = tmp_path / "private.docx"
    other.write_text("别的项目的材料")
    code, out = env.files.deliver(env.ticket, {"path": str(other)}, 5.0)
    assert code == 202 and "不在本工单的工作目录" in owner_dms(env)[0]["text"]


def test_owner_release_publishes_the_held_file_without_the_worker(env):
    """T-0045：本人放行后，程序自己上传并发链接；不再过扫描，也不需要 worker 重发。"""
    (env.work / "db.env").write_text("DB_PASSWORD=Test123456\n")
    env.files.deliver(env.ticket, {"path": "db.env"}, 5.0)
    with env.store.tx() as tx:
        todo = env.tickets.open_owner_todos(tx)[0]
        assert env.tickets.finish_owner_todo(tx, 60.0, "web", todo_id=todo["id"], choice=0)
    assert env.files.run_once(61.0) == 1
    assert env.archive.put_calls == [("db.env", "项目交付群", "oc_group")]
    assert len(links(env)) == 1 and "db.env" in links(env)[0]["text"]
    assert env.files.run_once(62.0) == 0                                   # 只发一次
    with env.store.tx() as tx:
        assert env.tickets.open_owner_todos(tx) == []
    assert file_events(env)[-1]["queued"] is True
    assert not any(k == "launch" for k, _ in env.effects.enqueued[1:])     # 没有再拉起 worker


def test_owner_decline_tells_the_thread_and_sends_nothing(env):
    (env.work / "db.env").write_text("DB_PASSWORD=Test123456\n")
    env.files.deliver(env.ticket, {"path": "db.env"}, 5.0)
    with env.store.tx() as tx:
        todo = env.tickets.open_owner_todos(tx)[0]
        env.tickets.finish_owner_todo(tx, 60.0, "dm", todo_id=todo["id"], choice=1)
    assert env.files.run_once(61.0) == 0 and env.archive.put_calls == []
    assert len(links(env)) == 1 and "不发" in links(env)[0]["text"]


def test_release_of_a_vanished_file_tells_the_owner(env):
    f = env.work / "db.env"
    f.write_text("DB_PASSWORD=Test123456\n")
    env.files.deliver(env.ticket, {"path": "db.env"}, 5.0)
    with env.store.tx() as tx:
        env.tickets.finish_owner_todo(tx, 60.0, "web", choice=0)
    f.unlink()
    env.files.run_once(61.0)
    assert any("没发出去" in q["text"] and q["channel"].startswith("user:") for q in env.outbox.queued)


@pytest.mark.parametrize("content", [
    "SRC_SK=<智能体MinIO密码>\n", 'DST_SK="${DST_SK}"\n', "password: ***\n", "token = your_token_here\n",
    "# 填 access-key 和 secret-key 两项\n"])
def test_placeholders_are_not_treated_as_secrets(env, content):
    f = env.work / "template.env"
    f.write_text(content)
    assert scan(f) is None


# ---- 云空间留档 ----
def test_archive_creates_group_folder_once_and_uploads_relative_path(tmp_path):
    calls = []

    def run(cmd, cwd=None, env=None, **kw):
        calls.append((cmd[2:], cwd))
        if cmd[1] == "api":
            return SimpleNamespace(stdout=json.dumps({"code": 0, "msg": "Success"}), stderr="")
        data = ({"folder_token": "fld_new"} if cmd[2] == "+create-folder"
                else {"file_token": "box_new", "url": "https://x/file/box_new"})
        return SimpleNamespace(stdout='[WARN] x\n' + json.dumps({"ok": True, "data": data}), stderr="")

    (tmp_path / "bot-files.json").write_text(json.dumps({"root": "root_tok", "folders": {"老群": "fld_old"}}))
    f = tmp_path / "out" / "报告.md"
    f.parent.mkdir()
    f.write_text("x")
    arc = Archive(tmp_path, run=run)
    assert arc.put(f, "新群/带斜杠") == {"token": "box_new", "url": "https://x/file/box_new"}
    assert calls[0][0] == ["+create-folder", "--name", "新群 带斜杠", "--folder-token", "root_tok"]
    assert calls[1] == (["+upload", "--file", "./报告.md", "--folder-token", "fld_new"], str(f.parent))
    assert arc.put(f, "老群")["token"] == "box_new" and len(calls) == 3
    registry = json.loads((tmp_path / "bot-files.json").read_text())
    assert registry["by_chat"]["private"] == "fld_new" and registry["folders"]["老群"] == "fld_old"


def test_archive_grants_group_read_on_folder_once(tmp_path):
    calls = []

    def run(cmd, cwd=None, env=None, **kw):
        calls.append(cmd[1:])
        if cmd[1] == "api":
            return SimpleNamespace(stdout=json.dumps({"code": 0, "msg": "Success"}), stderr="")
        return SimpleNamespace(stdout=json.dumps({"ok": True, "data": {"file_token": "box", "url": "u"}}), stderr="")

    (tmp_path / "bot-files.json").write_text(json.dumps({"root": "r", "folders": {"某群": "fld"}}))
    f = tmp_path / "a.md"
    f.write_text("x")
    arc = Archive(tmp_path, run=run)
    arc.put(f, "某群", "oc_x")
    arc.put(f, "某群", "oc_x")
    grants = [c for c in calls if c[0] == "api"]
    assert len(grants) == 1                                                     # 每个文件夹只授权一次
    assert grants[0][1:3] == ["POST", "/open-apis/drive/v1/permissions/box/members"]  # 旧目录 fld 不追加授权
    assert json.loads(grants[0][grants[0].index("--data") + 1]) == {
        "member_type": "openchat", "member_id": "oc_x", "perm": "view"}
    assert json.loads(grants[0][grants[0].index("--params") + 1])["need_notification"] is False
    arc.put(f, "私聊")                                                            # 私聊不授权
    assert len([c for c in calls if c[0] == "api"]) == 1
    arc.grant_user("box", "ou_someone")                                          # 私聊工单：单独授权给对方
    last = calls[-1]
    assert json.loads(last[last.index("--data") + 1]) == {"member_type": "openid", "member_id": "ou_someone", "perm": "view"}


def test_grant_failure_still_uploads(tmp_path):
    def run(cmd, cwd=None, env=None, **kw):
        if cmd[1] == "api":
            return SimpleNamespace(stdout=json.dumps({"code": 1063001, "msg": "no permission"}), stderr="")
        return SimpleNamespace(stdout=json.dumps({"ok": True, "data": {"file_token": "box", "url": "u"}}), stderr="")

    (tmp_path / "bot-files.json").write_text(json.dumps({"root": "r", "folders": {"某群": "fld"}}))
    f = tmp_path / "a.md"
    f.write_text("x")
    assert Archive(tmp_path, run=run).put(f, "某群", "oc_x")["token"] == "box"
    assert json.loads((tmp_path / "bot-files.json").read_text()).get("granted") in (None, {})


# ---- pb 入口：file / gap / effect / report ----
def test_pbapi_dispatches_file_gap_and_effect(env):
    from person_bot.pbapi import PbApi
    api = PbApi(env.store, env.tickets, clock=lambda: 9.0)
    api.files = env.files
    (env.work / "doc.md").write_text("文档")
    assert api.handle("file", "tok", {"path": "doc.md"})[0] == 200
    assert api.handle("gap", "tok", {"kind": "send_file", "text": "发不了文件"})[0] == 200
    assert api.handle("effect", "tok", {"kind": "ssh", "text": "登录 94 改了 OCR 地址并重启 docuparse"})[0] == 200
    code, out = api.handle("gap", "tok", {"kind": "随便写", "text": "x"})
    assert code == 400 and "send_file" in out["error"]
    rows = {r["event"]: r for r in env.events.read(0)}
    assert rows["gap"]["data"] == {"kind": "send_file", "text": "发不了文件"} and rows["gap"]["ticket"] == "T-0001"
    assert rows["effect"]["data"]["kind"] == "ssh"


def test_pbapi_report_passes_owner_todo_and_options(env):
    from person_bot.pbapi import PbApi
    api = PbApi(env.store, env.tickets, clock=lambda: 9.0)
    code, out = api.handle("report", "tok", {"state": "ready", "summary": "下一步：请林晓确认口径"})
    assert code == 400 and "--owner-todo" in out["error"]              # 退回重写
    code, out = api.handle("report", "tok", {"state": "progress", "summary": "等决定", "owner_todo": "要不要同步给贵州",
                                             "owner_options": "只有一个"})
    assert code == 400 and "两个选项" in out["error"]
    code, _ = api.handle("report", "tok", {"state": "progress", "summary": "等决定", "owner_todo": "要不要同步给贵州现场",
                                          "owner_options": "同步|先不同步"})
    assert code == 200
    with env.store.tx() as tx:
        todo = env.tickets.open_owner_todos(tx)[0]
    assert todo["options"] == ["同步", "先不同步"]
    assert "回复 1：同步" in owner_dms(env)[0]["text"] and "回复 2：先不同步" in owner_dms(env)[0]["text"]


def test_owner_choice_on_worker_options_goes_back_to_the_worker(env):
    env.tickets.report(env.ticket.id, __import__("person_bot.model", fromlist=["Report"]).Report(
        __import__("person_bot.model", fromlist=["ReportState"]).ReportState.ready, "结论", 9.0,
        owner_todo="要不要同步给贵州现场", owner_options="同步|先不同步"), 9.0)   # ready：工单已结束
    with env.store.tx() as tx:
        env.tickets.finish_owner_todo(tx, 20.0, "dm", choice=1)
        t = env.tickets.load(tx, env.ticket.id)
    assert t.state == "open"                                           # 恢复工单
    note = [i for i in t.inputs if i.kind == "note"][-1]
    assert "先不同步" in note.text and note.owned is True
    assert ("launch", t.id) in env.effects.enqueued[1:]


# ---- 本人决定执行完后，停在「受阻」的工单自动收尾（T-0045）----
def _blocked(env, at=6.0):
    from person_bot.model import Report, ReportState
    env.tickets.report(env.ticket.id, Report(ReportState.blocked, "文件被拦下，发不出去", at), at)
    with env.store.tx() as tx:  # 回合已结束，worker 在等人
        env.tickets.assignment_update(tx, env.ticket.id, turn_started_at=1.0, turn_ended_at=at)


def _state(env):
    with env.store.tx() as tx:
        t = env.tickets.load(tx, env.ticket.id)
    return t.state, t.end_reason


def test_blocked_ticket_is_completed_after_released_file_is_sent(env):
    (env.work / "db.env").write_text("DB_PASSWORD=Test123456\n")
    env.files.deliver(env.ticket, {"path": "db.env"}, 5.0)
    _blocked(env)
    with env.store.tx() as tx:
        env.tickets.finish_owner_todo(tx, 60.0, "dm", choice=0)
    assert _state(env) == ("open", None)             # 文件还没真发出去，先不收尾
    from person_bot.effects import Effects
    from person_bot.outbox import Outbox
    env.files.outbox = Outbox(env.store, Effects(env.store))
    env.files.run_once(61.0)
    assert _state(env) == ("open", None)
    [queued] = env.files.outbox.sendable(62.0)
    env.files.outbox.sent(queued["key"], 63.0)
    env.files.run_once(64.0)
    assert len(env.archive.put_calls) == 1
    assert file_events(env)[-1]["sent"] is True
    assert _state(env) == ("ended", "completed")


def test_blocked_ticket_is_completed_when_owner_declines(env):
    (env.work / "db.env").write_text("DB_PASSWORD=Test123456\n")
    env.files.deliver(env.ticket, {"path": "db.env"}, 5.0)
    _blocked(env)
    with env.store.tx() as tx:
        env.tickets.finish_owner_todo(tx, 60.0, "dm", choice=1)
    assert _state(env) == ("ended", "completed")


def test_ticket_stays_open_when_release_fails_or_worker_is_still_working(env):
    f = env.work / "db.env"
    f.write_text("DB_PASSWORD=Test123456\n")
    env.files.deliver(env.ticket, {"path": "db.env"}, 5.0)
    _blocked(env)
    with env.store.tx() as tx:
        env.tickets.finish_owner_todo(tx, 60.0, "web", choice=0)
    f.unlink()
    env.files.run_once(61.0)
    assert _state(env) == ("open", None)             # 没发出去：留着让人看到

    with env.store.tx() as tx:                       # worker 正在一个回合里：不动它
        env.tickets.assignment_update(tx, env.ticket.id, turn_started_at=70.0, turn_ended_at=None)
        assert env.tickets.settle_after_owner(tx, env.ticket.id, 71.0) is False


def test_archive_does_not_mix_groups_or_private_files_with_same_name(tmp_path):
    seen = []
    created = []
    def run(cmd, **kw):
        if "+create-folder" in cmd:
            created.append(cmd)
            token = "fld" + str(len(created))
        else:
            token = "file"
            if "+upload" in cmd:
                seen.append(cmd[cmd.index("--folder-token") + 1])
        return SimpleNamespace(stdout=json.dumps({"code": 0, "data": {"token": token}}), stderr="")
    arc = Archive(tmp_path, run=run)
    for chat_id in ["oc_one", "oc_two", None, "oc_one"]:
        arc.put(tmp_path / "demo.txt", "私聊", chat_id)
    assert len(set(seen)) == 3 and seen[0] == seen[-1]


def test_boundary_file_release_survives_pause_and_interruption(env, monkeypatch):
    from person_bot.store import set_paused
    (env.work / "db.env").write_text("DB_PASSWORD=Test123456\n")
    env.files.deliver(env.ticket, {"path":"db.env"}, 5)
    with env.store.tx() as tx:
        todo = env.tickets.open_owner_todos(tx)[0]
        env.tickets.finish_owner_todo(tx, 60, "web", todo_id=todo["id"], choice=0)
        set_paused(tx, True, 61)
    assert env.files.run_once(62) == 0 and not env.archive.put_calls
    with env.store.tx() as tx:
        set_paused(tx, False, 63)
    def interrupted(*args, **kwargs):
        raise RuntimeError("interrupted")
    with monkeypatch.context() as patch:
        patch.setattr(env.files, "_publish", interrupted)
        with pytest.raises(RuntimeError):
            env.files.run_once(64)
    assert env.files.run_once(65) == 1 and len(env.archive.put_calls) == 1
    assert env.files.run_once(66) == 0
