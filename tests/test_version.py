"""版本只在 person_bot/version.py 定义，别处与它一致。"""
import re
import tomllib
from pathlib import Path

from person_bot import version

ROOT = Path(__file__).resolve().parents[1]


def test_version_format_and_history():
    assert re.fullmatch(r"\d{4}\.\d{2}\.\d{2} · 构建 \d+", version.TEXT)
    builds = [b for _, b, _ in version.RELEASES]
    assert builds == sorted(builds, reverse=True) and len(set(builds)) == len(builds)   # 新的在前，构建号不重复
    assert [d for d, _, _ in version.RELEASES] == sorted((d for d, _, _ in version.RELEASES), reverse=True)
    assert all(note.strip() for _, _, note in version.RELEASES)
    assert version.BUILD >= 12


def test_pyproject_and_readme_follow_version_module():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert project["version"] == version.DATE
    assert version.text(version.DATE, version.BUILD) in (ROOT / "README.md").read_text()


def test_info_compares_loaded_core_with_files_on_disk(tmp_path, monkeypatch):
    info = version.info()
    assert info["core"] == info["web"] == version.TEXT and info["stale"] is False
    assert info["releases"][0] == {"version": version.TEXT, "note": version.RELEASES[0][2]}
    newer = tmp_path / "version.py"   # 磁盘上的代码更新了、服务还没重启
    newer.write_text('RELEASES = [\n    ("2099.01.02", 99, "新功能"),\n    ("2026.12.22", 12, "旧"),\n]\n')
    assert version.on_disk(newer)[0] == ("2099.01.02", 99, "新功能")
    read = version.on_disk
    monkeypatch.setattr(version, "on_disk", lambda: read(newer))
    info = version.info()
    assert info["web"] == "2099.01.02 · 构建 99" and info["core"] == version.TEXT and info["stale"] is True
    assert read(tmp_path / "missing.py") == version.RELEASES   # 读不到就用已载入的
