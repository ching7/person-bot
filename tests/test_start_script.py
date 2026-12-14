import shutil
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize('cwd, command', [('bin', './person-bot'), ('.', 'bin/person-bot')])
def test_background_service_runs_independently_of_caller(tmp_path, cwd, command):
    # 使用真实脚本和解释器，仅替换飞书服务。探针读一次标准输入后正常退出。
    script = Path(__file__).resolve().parents[1] / 'bin/person-bot'
    (tmp_path / 'bin').mkdir()
    shutil.copy2(script, tmp_path / 'bin/person-bot')
    python = tmp_path / '.venv/bin/python'
    python.parent.mkdir(parents=True)
    python.symlink_to(sys.executable)
    (tmp_path / 'person_bot.py').write_text(
        "from pathlib import Path\nimport sys\n"
        "Path('probe').write_bytes(sys.stdin.buffer.read(1))\n"
    )
    subprocess.run([command, 'start', '--state', str(tmp_path / 'state'), '--port', '0'],
                   cwd=tmp_path / cwd, input=b'x', capture_output=True, timeout=15)
    probe = tmp_path / 'probe'
    assert probe.exists(), (tmp_path / 'state/person-bot.out').read_text()
    assert probe.read_bytes() == b''  # 后台服务不能依赖调用者的终端或管道。
