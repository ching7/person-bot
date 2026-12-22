from pathlib import Path

import pytest

from person_bot.agents import UnknownCli, adapter_for

PB = Path("/p/bin/pb")


def _argv(name, **kw):
    base = dict(session_id="sid", prompt_file=Path("/p.md"), settings_file=Path("/s"), add_dirs=[],
                first_message="hi", pb=PB, resume=False, workdir=Path("/w"))
    return adapter_for(name).argv(**{**base, **kw})


@pytest.mark.parametrize("n", ["claude", "codex", "dsh"])
def test_registry_returns_three(n):
    assert adapter_for(n).name == n


def test_unknown_cli():
    with pytest.raises(UnknownCli, match="不支持的 CLI：vim"):
        adapter_for("vim")


def test_claude_restricted_argv():
    argv = _argv("claude", restricted=True)
    flags = ["--permission-mode", "dontAsk", "--allowedTools", f"Bash({PB}:*)"]
    assert any(argv[i:i + 4] == flags for i in range(len(argv)))
    assert "--dangerously-skip-permissions" not in argv


def test_model_flags():
    assert _argv("claude", model="m")[1:3] == ["--model", "m"]
    assert _argv("codex", model="m")[1:3] == ["-m", "m"]
    with pytest.raises(ValueError, match="不能可靠指定"):
        _argv("dsh", model="m")


def test_session_rules():
    assert len(adapter_for("claude").new_session_id()) == 36
    assert adapter_for("codex").new_session_id() is None and adapter_for("dsh").new_session_id() is None
    assert adapter_for("dsh").can_resume(None) is True
    assert adapter_for("claude").can_resume(None) is False and adapter_for("codex").can_resume("x") is True


@pytest.mark.parametrize("name", ["claude", "codex", "dsh"])
def test_router_support_per_cli(name):
    assert adapter_for(name).restricted_ok and adapter_for(name).restricted_why == ""


def test_codex_restricted_argv(tmp_path):
    """router 只读权限档：允许本机和公司域名、不弹框、关闭插件与 MCP、钩子防阻塞。"""
    (tmp_path / "config.toml").write_text('[mcp_servers.pencil]\ncommand = "x"\n[mcp_servers."my.srv"]\ncommand = "y"\n')
    prompt = tmp_path / "prompt.md"
    prompt.write_text("# router 规则全文")
    argv = adapter_for("codex", codex_sessions=tmp_path / "sessions").argv(
        session_id=None, prompt_file=prompt, settings_file=Path("/s"), add_dirs=[], first_message="hi", pb=PB,
        resume=False, workdir=Path("/w"), restricted=True)
    pairs = {(argv[i], argv[i + 1]) for i in range(len(argv) - 1)}
    assert argv[0] == "codex" and argv[-1] == "hi"
    assert "--dangerously-bypass-approvals-and-sandbox" not in argv and "-s" not in argv
    assert ("-a", "never") in pairs
    assert ("-c", 'default_permissions="pb_router"') in pairs
    assert ("-c", 'permissions.pb_router.filesystem={":root"="read"}') in pairs
    assert ("-c", 'permissions.pb_router.network={enabled=true, allow_local_binding=true, '
                  'domains={"127.0.0.1"="allow", "localhost"="allow", "*.example.com"="allow"}}') in pairs
    assert {("--enable", "network_proxy"), ("--enable", "hooks")} <= pairs
    for f in ("plugins", "apps", "browser_use", "computer_use", "multi_agent", "image_generation", "memories",
              "goals", "view_image"):
        assert ("--disable", f) in pairs, f
    assert ("-c", "mcp_servers.pencil.enabled=false") in pairs
    assert ("-c", 'mcp_servers."my.srv".enabled=false') in pairs
    assert "--dangerously-bypass-hook-trust" in argv
    assert ("-c", 'hooks.PreToolUse=[{hooks=[{type="command", command="/p/bin/pb guard"}]}]') in pairs
    # 规则全文直接给，恢复后也不依赖工具读文件
    assert any(a.startswith("developer_instructions=") and "router 规则全文" in a for a in argv)


def test_codex_restricted_resume_keeps_restrictions(tmp_path):
    prompt = tmp_path / "prompt.md"
    prompt.write_text("规则")
    argv = adapter_for("codex", codex_sessions=tmp_path / "sessions").argv(
        session_id="t-1", prompt_file=prompt, settings_file=Path("/s"), add_dirs=[], first_message="hi", pb=PB,
        resume=True, restricted=True)
    assert argv[:3] == ["codex", "resume", "t-1"] and "hi" not in argv
    assert "--dangerously-bypass-hook-trust" in argv and "-a" in argv
    assert "--dangerously-bypass-approvals-and-sandbox" not in argv


@pytest.mark.parametrize('resume', [False, True])
def test_explicit_effort_reaches_cli(resume):
    claude = _argv('claude', model='opus', effort='high', resume=resume)
    assert claude[claude.index('--model') + 1] == 'opus'
    assert claude[claude.index('--effort') + 1] == 'high'
    codex = _argv('codex', model='m', effort='xhigh', resume=resume)
    assert codex[codex.index('-m') + 1] == 'm'
    assert 'model_reasoning_effort="xhigh"' in codex
    if resume:
        assert '--resume' in claude and 'resume' in codex


def test_codex_options_use_local_model_capabilities(tmp_path, monkeypatch):
    import json
    monkeypatch.setenv('CODEX_HOME', str(tmp_path))
    (tmp_path / 'config.toml').write_text('model="test-model"\nmodel_reasoning_effort="high"\nmodel_catalog_json="catalog.json"')
    (tmp_path / 'catalog.json').write_text(json.dumps({'models': [{'slug': 'test-model',
        'supported_reasoning_levels': [{'effort': 'none'}, {'effort': 'high'}]}]}))
    a = adapter_for('codex')
    assert a.options()['models'][0]['efforts'] == ['none', 'high']
    a.validate_options('', 'high')
    with pytest.raises(ValueError, match='xhigh'):
        a.validate_options('test-model', 'xhigh')
    with pytest.raises(ValueError):
        a.validate_options('unknown', 'high')


def test_dsh_router_uses_private_history_and_minimal_readonly(tmp_path):
    a = adapter_for('dsh')
    settings = a.write_config(tmp_path, PB, guard=True)
    text = settings.read_text()
    assert 'preset: minimal' in text and 'mode: read-only' in text and 'policy: never' in text
    env = a.router_environment(tmp_path)
    assert env['DSH_TUI_PRESET'] == 'minimal' and env['DSH_PERMISSION_MODE'] == 'read-only'
    assert env['DSH_TUI_BACKEND'] == 'dsh'
    assert Path(env['DSH_TUI_SESSION_ROOT']).parent == tmp_path
    argv = _argv('dsh', restricted=True, resume=True, session_id='own-session')
    assert argv[-2:] == ['--resume', 'own-session'] and '-c' not in argv
    with pytest.raises(ValueError, match='自己的会话 ID'):
        _argv('dsh', restricted=True, resume=True, session_id=None)


def test_dsh_resume_id_never_uses_global_history(tmp_path):
    a = adapter_for('dsh')
    assert a.resume_id(None, tmp_path) is None
    sid = '12345678-1234-1234-1234-123456789abc'
    folder = tmp_path / 'dsh-sessions' / 'workspace' / ('session-' + sid)
    folder.mkdir(parents=True)
    (folder / 'session.v4.jsonl.zstd').write_bytes(b'fixture')
    assert a.resume_id(None, tmp_path) == sid
    assert a.resume_id(sid, tmp_path) == sid
    assert a.resume_id('someone-elses-session', tmp_path) is None


def test_codex_trusts_workdir(tmp_path):
    """启动目录声明为已信任，不弹「Trust this folder?」：免审批参数跳不过这个框，没人在场会一直停在那里。
    用内联表：点号写法 projects."<目录>".trust_level 会被按点切开，路径里有点就报错退出（0.179.0 实测）。"""
    prompt = tmp_path / "p.md"
    prompt.write_text("规则")
    adapter = adapter_for("codex", codex_sessions=tmp_path / "sessions")
    base = dict(session_id="sid", prompt_file=prompt, settings_file=Path("/s"), add_dirs=[], first_message="hi", pb=PB)
    want = ("-c", 'projects={"/w/a.b"={trust_level="trusted"}}')
    for kw in ({"resume": False}, {"resume": True}, {"resume": False, "restricted": True}):
        argv = adapter.argv(**base, workdir=Path("/w/a.b"), **kw)
        assert want in set(zip(argv, argv[1:]))
    assert not any(a.startswith("projects=") for a in adapter.argv(**base, resume=False))


def test_codex_worker_runs_without_the_personal_memories_feature():
    """用户自己的 Codex 配置开了 memories：worker 会去整理 ~/.codex/memories，被「只写工作目录」拦下后报 blocked（T-0053）。
    router 模式本来就关（DISABLED），worker 模式同样关掉。"""
    argv = _argv("codex")
    assert ("--disable", "memories") in set(zip(argv, argv[1:]))


def test_claude_message_queued_behind_the_current_step_is_not_read_yet(tmp_path):
    """回合进行中贴进去的消息，Claude 先记一条排队，等当前工具调用结束才交给模型（T-0055）。"""
    queued = '{"type":"queue-operation","operation":"enqueue","content":"[input:i1] 具体的报错可以参考这个"}\n'
    taken = '{"parentUuid":"p","attachment":{"type":"queued_command","prompt":"[input:i1] 具体的报错可以参考这个"}}\n'
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(queued)
    claude = adapter_for("claude")
    landed = claude.received(["i1", "i2"], "input", screen=lambda: "", transcript=str(transcript), started_at=0,
                             session_id="s")
    assert landed == {"i1"} and claude.taken(["i1"], "input", transcript=str(transcript)) == set()
    transcript.write_text(queued + queued.replace("enqueue", "remove") + taken)
    assert claude.taken(["i1"], "input", transcript=str(transcript)) == {"i1"}


@pytest.mark.parametrize("n", ["codex", "dsh"])
def test_other_clis_count_a_received_message_as_read(n):
    assert adapter_for(n).taken(["i1"], "input", transcript=None) == {"i1"}
