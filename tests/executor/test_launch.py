import json
from pathlib import Path

import pytest
from tests.executor.test_workdir import ticket

from person_bot.config import Config, Directory
from person_bot.agents import adapter_for
from person_bot.executor.launch import compose_prompt, first_message
from person_bot.ids import key
from person_bot.probe import _spec
from person_bot.model import ActorKind, Addressed, Trigger

PROMPTS = Path(__file__).resolve().parents[2] / "prompts"

PB = Path("/p/bin/pb")


def test_claude_new_session_argv(tmp_path):
    argv = adapter_for("claude").argv(session_id="sid", prompt_file=tmp_path / "p.md", settings_file=tmp_path / "s.json",
                       add_dirs=["/a", "/b"], first_message="hello", pb=PB, resume=False)
    assert argv == ["claude", "--dangerously-skip-permissions", "--settings", str(tmp_path / "s.json"),
                    "--append-system-prompt-file", str(tmp_path / "p.md"), "--session-id", "sid",
                    "--add-dir", "/a", "--add-dir", "/b", "--", "hello"]


def test_claude_resume_argv(tmp_path):
    argv = adapter_for("claude").argv(session_id="sid", prompt_file=tmp_path / "p.md", settings_file=tmp_path / "s.json",
                       add_dirs=[], first_message="hello", pb=PB, resume=True)
    assert "--resume" in argv and argv[argv.index("--resume") + 1] == "sid" and "hello" not in argv
    assert "--session-id" not in argv


def test_codex_new_and_resume_argv(tmp_path):
    (tmp_path / "p.md").write_text('规则 "引号"\n第二行')
    new = adapter_for("codex").argv(session_id=None, prompt_file=tmp_path / "p.md", settings_file=tmp_path / "s.json",
                      add_dirs=[], first_message="hello", pb=PB, resume=False)
    assert new[:2] == ["codex", "--dangerously-bypass-approvals-and-sandbox"]
    assert "notify=[]" in new
    for event in ("SessionStart", "UserPromptSubmit", "Stop", "Interrupt", "PreToolUse"):
        assert any(arg.startswith(f"hooks.{event}=") for arg in new)
    assert any(arg.startswith("hooks.PreToolUse=") and "codex-tool" in arg for arg in new)  # 工具调用作心跳
    assert "--dangerously-bypass-hook-trust" in new
    di = [a for a in new if a.startswith("developer_instructions=")][0]
    assert str(tmp_path / "p.md") in json.loads(di.split("=", 1)[1])  # 规则走文件，命令行只放指引
    assert new[-1] == "hello"
    res = adapter_for("codex").argv(session_id="th-1", prompt_file=tmp_path / "p.md", settings_file=tmp_path / "s.json",
                      add_dirs=[], first_message="hello", pb=PB, resume=True)
    assert res[:3] == ["codex", "resume", "th-1"] and "hello" not in res


def test_dsh_argv_uses_dst_with_overlay(tmp_path):
    (tmp_path / "p.md").write_text("工作规则")
    new = adapter_for("dsh").argv(session_id=None, prompt_file=tmp_path / "p.md", settings_file=tmp_path / "o.yml",
                      add_dirs=[], first_message="[input:x] hello", pb=PB, resume=False, workdir=Path("/w/t1"))
    dst = str(Path.home() / ".local/bin/dst")
    assert _spec("dsh")["bin"] == dst
    assert new[:5] == [dst, "--patch", str(tmp_path / "o.yml"), "/w/t1", "--"]
    assert new[5].startswith("[input:x] hello") and "工作规则" in new[5]
    res = adapter_for("dsh").argv(session_id=None, prompt_file=tmp_path / "p.md", settings_file=tmp_path / "o.yml",
                      add_dirs=[], first_message="x", pb=PB, resume=True, workdir=Path("/w/t1"))
    assert res == [dst, "--patch", str(tmp_path / "o.yml"), "/w/t1", "-c"]


def test_dst_overlay_enables_bell(tmp_path):
    text = adapter_for("dsh").write_config(tmp_path, PB, guard=False).read_text()
    assert "id: dsh-tui" in text and "taskNotifications: always" in text and "notificationMethod: bel" in text


def test_unknown_cli_rejected(tmp_path):
    with pytest.raises(ValueError):
        adapter_for("vim").argv(session_id=None, prompt_file=tmp_path / "p", settings_file=tmp_path / "s",
                    add_dirs=[], first_message="x", pb=PB, resume=False)


def test_claude_settings_hooks(tmp_path):
    p = adapter_for("claude").write_config(tmp_path, PB, guard=False)
    d = json.loads(p.read_text())
    assert d["hooks"]["Stop"][0]["hooks"][0]["command"] == "/p/bin/pb hook claude-stop"
    assert d["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"] == "/p/bin/pb hook claude-prompt"
    assert d["hooks"]["PreToolUse"][0]["hooks"][0]["command"] == "/p/bin/pb hook claude-tool"


def test_compose_prompt_lists_all_dirs_and_ticket(tmp_path):
    prompts = Path(__file__).resolve().parents[2] / "prompts"
    c = Config(directories=(Directory("~/work/billing", "code", "计费后端", True),
                            Directory("~/docs", "doc", "制度文档", False)))
    text = compose_prompt(ticket(directory="~/work/billing"), c, prompts, workdir=Path("/w/fix-csv"), pb=PB)
    for s in ("~/work/billing", "计费后端", "~/docs", "制度文档", "/w/fix-csv", "pb report", "pb ack",
              "`/p/bin/pb`", "不要在这些目录里写文件或提交"):
        assert s in text
    assert "编码" in text


def trig(text):
    return Trigger(key("feishu", "om_1"), "feishu", "om_1", ("oc_g:om_1",), "ou_w", ActorKind.person,
                   Addressed.mention_bot, "oc_g", "group", 1.0, text, {})


def test_first_message_prefix_and_truncation():
    t = ticket()
    m = first_message(t, trig("帮忙看下导出错位"), note="王磊说今天要")
    assert m.startswith(f"[input:{key('input', t.id, 'trigger', key('feishu', 'om_1'))}] ")
    assert "帮忙看下导出错位" in m and "王磊说今天要" in m
    long = first_message(t, trig("字" * 5000), note=None)
    assert "pb read" in long and len(long) < 4300


def test_pb_wrapper_carries_port_and_token(tmp_path):
    import os
    import stat
    from person_bot.executor.launch import write_pb_wrapper
    w = write_pb_wrapper(tmp_path / "pb", real=PB, port=18787, token="tok-abc")
    text = w.read_text()
    assert "PB_PORT=18787" in text and "PB_TOKEN=tok-abc" in text and f'exec {PB} "$@"' in text
    assert os.stat(w).st_mode & stat.S_IXUSR and not os.stat(w).st_mode & stat.S_IROTH


def test_prompt_lists_identities_and_gitee_repo(tmp_path):
    from person_bot.config import Person
    prompts = Path(__file__).resolve().parents[2] / "prompts"
    c = Config(whitelist=(Person("林晓", "ou_me", "linxiao"), Person("王磊", "ou_w", None)),
               directories=(Directory("~/work/billing", "code", "计费后端", True, "team/billing"),))
    text = compose_prompt(ticket(directory="~/work/billing"), c, prompts, workdir=Path("/w/x"), pb=PB)
    assert "## 身份对应" in text and "林晓：飞书 ou_me，Gitee linxiao" in text and "王磊：飞书 ou_w" in text
    assert "Gitee 仓库 team/billing" in text and "<!-- person-bot -->" in text


def test_prompt_for_cloned_repo_names_repo_and_description(tmp_path):
    import dataclasses
    prompts = Path(__file__).resolve().parents[2] / "prompts"
    t = dataclasses.replace(ticket(directory="/root/x"), gitee_repo="ns/x")
    text = compose_prompt(t, Config(), prompts, workdir=Path("/root/x"), pb=PB, repo_desc="计费前端")
    assert text.count("## 代码托管") == 1 and "Gitee 仓库 ns/x" in text and "<!-- person-bot -->" in text
    assert "计费前端" in text and "## 你在原目录里工作" in text


def test_team_section_order_header_and_roles():
    from person_bot.config import Config
    from person_bot.executor.launch import team_section
    c = Config(version=7, team_communication="说话简短", team_scope="只改一个模块", team_delivery="PR 附截图")
    worker = team_section(c, "worker", PROMPTS)
    assert worker.startswith("## 团队约定（v7）") and "不能放宽上文" in worker
    assert worker.index("说话简短") < worker.index("只改一个模块") < worker.index("PR 附截图")
    assert "### 沟通（后台修改）" in worker
    router = team_section(c, "router", PROMPTS)
    assert "说话简短" in router and "只改一个模块" in router and "PR 附截图" not in router


def test_team_section_falls_back_to_builtin_defaults():
    """没改过的段跟随内置默认（参照 superagent 的 team 段）：清空即恢复默认。"""
    from person_bot.config import Config
    from person_bot.executor.launch import team_defaults, team_section
    defaults = team_defaults(PROMPTS)
    assert set(defaults) == {"team_communication", "team_scope", "team_delivery"}
    assert all(0 < len(t) <= 2000 for t in defaults.values())
    text = team_section(Config(version=3, team_scope="只接消保平台"), "worker", PROMPTS)
    assert "### 沟通（默认）" in text and defaults["team_communication"].strip() in text
    assert "### 范围（后台修改）" in text and "只接消保平台" in text and defaults["team_scope"].strip() not in text
    assert "### 交付（默认）" in text


def test_environments_only_for_coding_and_qa(tmp_path):
    from person_bot.config import Environment
    c = Config(environments=(Environment("测试环境", "10.0.0.49", "root", 2222, "~/.ssh/k", "日志在 /data/logs"),
                             Environment("客户压测", "http://10.0.0.4:30009")))
    for kind in ("coding", "qa"):
        text = compose_prompt(ticket(worker=kind, directory="/x"), c, PROMPTS, workdir=Path("/w"), pb=PB)
        assert "## 可访问的环境" in text and "日志在 /data/logs" in text and "地址 http://10.0.0.4:30009" in text
        assert "-p 2222" in text and "root@10.0.0.49" in text and "BatchMode=yes" in text
        assert str(Path("~/.ssh/k").expanduser()) in text and "~/.ssh/k" not in text  # 引号里的 ~ 不会展开
        assert ("默认只读" in text and "pb report progress --question" in text) if kind == "coding" else "不做任何修改" in text
    assert "## 可访问的环境" not in compose_prompt(ticket(worker="summary"), c, PROMPTS, workdir=Path("/w"), pb=PB)
    assert "## 可访问的环境" not in compose_prompt(ticket(worker="qa"), Config(), PROMPTS, workdir=Path("/w"), pb=PB)


def test_ssh_command_defaults():
    from person_bot.config import Environment
    from person_bot.environments import ssh_command
    assert ssh_command(Environment("a", "h")) == ("ssh -o BatchMode=yes -o ConnectTimeout=10 "
                                                   "-o StrictHostKeyChecking=accept-new h")
