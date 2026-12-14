import os
from pathlib import Path

from tests.feishu.fixtures import CFG, EV_AT_BOT

from person_bot.__main__ import build
from person_bot.feishu.translate import from_event
from person_bot.ids import key
from person_bot.model import Ticket


def test_build_wires_executor_port_and_admin_accept(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    app = build(tmp_path / "state", 18999, ("cli_x", "secret"))
    try:
        c = app.configs.current()
        app.configs.save({"directories": [{"path": str(docs), "kind": "doc", "description": "d", "default_cli": "claude",
                                           "worktree": False}]}, c.version, "测试", 0.0)
        assert app.executor.port == 18999
        app.intake.receive(from_event(EV_AT_BOT, CFG), now=1.0)
        code, data = app.admin.handle("accept", {"thread": "oc_g1:om_1", "worker": "qa", "cli": "claude",
                                                 "directory": str(docs), "title": "调试接单"})
        assert code == 200 and data["session"].startswith("pb-worker-claude-T-")
        with app.store.tx() as tx:
            t = Ticket.from_json(tx.get("ticket", data["ticket_id"]))
            assert t.mandate.trigger_id == key("feishu", "om_1")
            assert tx.get("effect", f"launch:{t.id}") is not None
    finally:
        app.store.close()


def test_admin_accept_without_pending_is_404(tmp_path):
    app = build(tmp_path / "state", 18998, ("cli_x", "secret"))
    try:
        code, _ = app.admin.handle("accept", {"thread": "oc_none:om_0", "worker": "qa", "cli": "claude"})
        assert code == 404
    finally:
        app.store.close()


def test_admin_directories_checks_and_saves(tmp_path):
    app = build(tmp_path / "state", 18997, ("cli_x", "secret"))
    try:
        ok_dir = tmp_path / "code"
        ok_dir.mkdir()
        code, data = app.admin.post("directories", {"directories": [
            {"path": str(tmp_path / "missing"), "kind": "code", "description": "x"}]})
        assert code == 400 and data["checks"][0]["ok"] is False
        code, data = app.admin.post("directories", {"directories": [
            {"path": str(ok_dir), "kind": "code", "description": "代码"}]})
        assert code == 200 and data["checks"][0]["git"] is False
        assert app.configs.current().directories[0].path == str(ok_dir)
        assert app.configs.current().directories[0].worktree is False
        code, data = app.admin.post("check-dirs", {"directories": [{"path": str(ok_dir)}]})
        assert code == 200 and data["checks"][0]["ok"]
    finally:
        app.store.close()


def test_build_wires_gitee(tmp_path):
    from person_bot.channels import OutboxDispatcher
    from person_bot.feishu.channel import FeishuChannel
    from person_bot.gitee.channel import GiteeChannel
    from person_bot.playground import WebChannel
    from person_bot.gitee.poll import PrPoller
    app = build(tmp_path / "state", 18997, ("cli_x", "secret"))
    try:
        assert isinstance(app.pr_poller, PrPoller) and app.pr_poller.api is app.gitee_api
        # 飞书、Gitee 各一个发送线程：慢的 Gitee 调用不拖住飞书回复
        assert list(app.dispatchers) == ["feishu", "gitee"]
        assert all(isinstance(d, OutboxDispatcher) and d.outbox is app.outbox for d in app.dispatchers.values())
        fs, web = app.dispatchers["feishu"].channels
        assert isinstance(web, WebChannel)
        [gc] = app.dispatchers["gitee"].channels
        assert isinstance(fs, FeishuChannel) and isinstance(gc, GiteeChannel) and gc.api is app.gitee_api
    finally:
        app.store.close()


def test_build_registers_sources(tmp_path):
    app = build(tmp_path / "state", 18996, ("cli_x", "secret"))
    try:
        assert [s.name for s in app.sources] == ["history", "gitee"]
        assert [s.interval_s for s in app.sources] == [60, 10]
    finally:
        app.store.close()


def test_build_wires_repos_into_tickets_and_cloner(tmp_path):
    from person_bot.executor.runner import Cloner
    app = build(tmp_path / "state", 18995, ("cli_x", "secret"))
    try:
        assert app.tickets.repos is app.repos and app.executor.repos is app.repos
        assert isinstance(app.cloner, Cloner) and app.cloner.repos is app.repos and app.cloner.tickets is app.tickets
    finally:
        app.store.close()


def test_build_wires_cards(tmp_path):
    app = build(tmp_path / "state", 18999, ("cli_x", "secret"))
    try:
        assert app.cards is app.tickets.cards is app.evals.cards is app.router_commands.cards is app.pbapi.cards
        assert app.cardsync.cards is app.cards and app.cardsync.api is app.api
        assert app.cardsync.run_once(1.0) == {"pushed": 0, "failed": 0, "fallback": 0, "gone": 0}
    finally:
        app.store.close()


def test_lark_env_loaded_from_zshrc_without_overriding(tmp_path, monkeypatch):
    """launchd 启动时没有 shell 环境：飞书变量从 ~/.zshrc 补进进程环境，tmux 拉起的 worker 才能继承。"""
    from person_bot.__main__ import load_credentials
    (tmp_path / ".zshrc").write_text(
        "export PATH=/x\n"
        "export LARKSUITE_CLI_BRAND='feishu'\n"
        "export LARKSUITE_CLI_USER_OPEN_ID=ak_from_file\n"
        "export LARK_TWIN_APP_ID=\"cli_file\"\n"
        "export LARK_TWIN_APP_SECRET=secret_file\n"
        "export OTHER_TOKEN=nope\n")
    monkeypatch.setenv("HOME", str(tmp_path))
    for k in ("LARKSUITE_CLI_BRAND", "LARK_TWIN_APP_ID", "LARK_TWIN_APP_SECRET", "OTHER_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("LARKSUITE_CLI_USER_OPEN_ID", "ak_from_env")

    assert load_credentials() == ("cli_file", "secret_file")
    assert os.environ["LARKSUITE_CLI_BRAND"] == "feishu"
    assert os.environ["LARKSUITE_CLI_USER_OPEN_ID"] == "ak_from_env"  # 已有的不覆盖
    assert "OTHER_TOKEN" not in os.environ                            # 只读飞书相关变量


def test_health_snapshot_reports_router_busy_and_evaluating(tmp_path):
    """bin/person-bot restart --when-idle 据此判断：router 还在处理一轮时不重启（11-10 T-0014 结论因此丢失）。"""
    app = build(tmp_path / "state", 18998, ("cli_x", "secret"))
    try:
        with app.store.tx() as tx:
            tx.kv_set("router", {"busy": True})
        snap = app.snapshot()
        assert snap["router_busy"] is True and snap["evaluating"] == 0
    finally:
        app.store.close()
