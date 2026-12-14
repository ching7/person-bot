import stat

from person_bot import environments
from person_bot.config import Environment


def test_keygen_creates_private_key_once(tmp_path, monkeypatch):
    monkeypatch.setattr(environments, "KEY_DIR", tmp_path / "keys")
    e = Environment("staging", "10.0.0.49", "root", 2222)
    r = environments.keygen(e)
    key = tmp_path / "keys" / "root_10.0.0.49_ed25519"
    assert r["key"] == str(key) and r["pub"].startswith("ssh-ed25519 ") and "person-bot@root@10.0.0.49" in r["pub"]
    assert stat.S_IMODE(key.stat().st_mode) == 0o600 and stat.S_IMODE((tmp_path / "keys").stat().st_mode) == 0o700
    assert r["copy_id"] == f"ssh-copy-id -i {key}.pub -p 2222 root@10.0.0.49"
    assert "authorized_keys" in r["manual"] and "-p 2222" in r["manual"]
    assert environments.keygen(e)["pub"] == r["pub"]  # 已有就复用，不覆盖已装到服务器上的那把


def test_keygen_rejects_url():
    import pytest
    with pytest.raises(ValueError):
        environments.keygen(Environment("web", "http://10.0.0.1:8080"))


def test_check_explains_failures():
    r = environments.check(Environment("closed", "127.0.0.1", "nobody", 1))
    assert not r["ok"] and "端口没开" in r["detail"]
    r = environments.check(Environment("web", "http://127.0.0.1:1"))
    assert not r["ok"] and "连不上" in r["detail"]


def test_check_never_prompts_for_password(monkeypatch):
    seen = {}

    def run(argv, **kw):
        seen.update(argv=argv, kw=kw)
        import subprocess
        return subprocess.CompletedProcess(argv, 255, "", "root@h: Permission denied (publickey,password).")
    monkeypatch.setattr(environments.subprocess, "run", run)
    r = environments.check(Environment("h", "h", "root"))
    assert "BatchMode=yes" in seen["argv"] and seen["kw"]["stdin"] is environments.subprocess.DEVNULL
    assert not r["ok"] and "配置密钥" in r["detail"] and "Permission denied" in r["detail"]
