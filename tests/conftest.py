"""测试隔离：生产 .env 可切 v3，但绝大多数旧测试的夹具按 v2 编写。

需要验证 v3 的测试自行 monkeypatch `config.SEG_ZS_ENGINE = "v3"`。
"""
import os
import tempfile

# 2026-11-20 日志审计：pytest 跑一遍会把几百行测试日志写进**生产** logs/monitor.log，
# 甚至把测试用例里故意制造的 WARNING（如 "db down"）混进生产审计轨迹。
# 在 import config 之前把 LOG_DIR 指到临时目录，让所有 import 期 setup_logging
# 都落在那里；生产环境的 .env 不受影响（未设置该环境变量时仍读 LOG_DIR）。
_TEST_LOG_DIR = tempfile.mkdtemp(prefix="chanlun-test-logs-")
os.environ.setdefault("LOG_DIR", _TEST_LOG_DIR)
# 最强隔离：logger.setup_logging 见到它就无条件改目录（不受 .env 的 LOG_DIR 影响）
os.environ["CHANLUN_LOG_DIR"] = _TEST_LOG_DIR

import pytest

import config


@pytest.fixture(autouse=True)
def _legacy_test_zs_engine_v2(monkeypatch):
    monkeypatch.setattr(config, "SEG_ZS_ENGINE", "v2")
