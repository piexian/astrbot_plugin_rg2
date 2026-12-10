"""在独立的 AstrBot 进程中验证两个 QQ 官方适配器。"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("adapter", ["qq_official", "qq_official_webhook", "napcat"])
def test_group_game_through_host(tmp_path, adapter):
    run_host(tmp_path, adapter)


def run_host(tmp_path, case):
    repo = Path(__file__).resolve().parents[1]
    plugins = {"astrbot_plugin_rg2": repo}
    if case != "napcat":
        provider_name = "astrbot_plugin_qqoffice_expand"
        provider = Path(os.environ.get("QQOFFICE_SOURCE", repo.parent / provider_name))
        if not provider.is_dir() and not (
            os.environ.get("CI") or os.environ.get("QQOFFICE_SOURCE")
        ):
            pytest.skip("设置 QQOFFICE_SOURCE 或将 QQ 扩展源码放在插件同级目录")
        assert (provider / "office_protocol.py").is_file(), (
            f"需要 1.0 版本的 QQ 扩展源码：{provider}"
        )
        plugins[provider_name] = provider

    data = tmp_path / "data"
    for name in ("config", "temp", "plugins", "plugin_data"):
        (data / name).mkdir(parents=True)
    for name, source in plugins.items():
        shutil.copytree(
            source,
            data / "plugins" / name,
            ignore=shutil.ignore_patterns(
                ".*", "__pycache__", "data", "docs", "tests", "plan", "plans"
            ),
        )
    (data / "config" / "astrbot_plugin_rg2_config.json").write_text(
        '{"max_bullet_count": 1, "qq_card_enabled": false}', encoding="utf-8"
    )
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            str(Path(__file__).with_name("qq_host_case.py")),
            case,
        ],
        cwd=tmp_path,
        env={
            **os.environ,
            "ASTRBOT_ROOT": str(tmp_path),
            "HOME": str(tmp_path),
            "USERPROFILE": str(tmp_path),
            "PIP_NO_INDEX": "1",
            "UV_OFFLINE": "1",
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=90,
    )
    assert result.returncode == 0, result.stdout
