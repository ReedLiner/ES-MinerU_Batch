"""全局测试夹具。

日志目录（%LOCALAPPDATA%\\ES MinerU Batch）里现在还放着页数账本 pages.json，
任何测试都不允许往用户真机的目录里写字——检查项自带副作用是最难查的一类坑。
需要自己指定目录的用例，在测试体内再 monkeypatch 一次即可覆盖。
"""

import pytest


@pytest.fixture(autouse=True)
def isolated_log_dir(tmp_path, monkeypatch):
    from app.core import app_log

    log_dir = tmp_path / "_applog"
    log_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(app_log, "LOG_DIR", log_dir)
    return log_dir
