"""在仅安装 rg2 和独立 QQ V2 适配器的临时宿主中运行群聊用例。"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


def copy_plugin(source, destination, *patterns):
    for pattern in ("main.py", "metadata.yaml", "_conf_schema.json", *patterns):
        for path in source.glob(pattern):
            target = destination / path.relative_to(source)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)


@pytest.mark.parametrize(
    "case", ["ws-buttons", "ws-reject-load", "ws-reject-reply", "webhook-text"]
)
def test_v2_group_game(tmp_path, case):
    repo = Path(__file__).resolve().parents[1]
    v2_name = "astrbot_plugin_qq_official_v2adapter"
    configured = os.environ.get("QQ_V2_SOURCE")
    v2 = Path(configured) if configured is not None else repo.parent / v2_name
    in_ci = any(
        os.getenv(flag, "").lower() in ("true", "1")
        for flag in ("CI", "GITHUB_ACTIONS")
    )
    if configured is None and not in_ci and not v2.exists():
        pytest.skip(f"请设置 QQ_V2_SOURCE 或将 {v2_name} 检出到插件同级目录")
    required = ("main.py", "v2/adapter.py")
    if configured == "" or not all((v2 / name).is_file() for name in required):
        origin = "QQ_V2_SOURCE" if configured is not None else "同级检出"
        pytest.fail(f"{origin} 未指向完整的 QQ V2 适配器源码：{v2}", pytrace=False)

    data = tmp_path / "data"
    for directory in ("config", "temp", "plugins", "plugin_data"):
        (data / directory).mkdir(parents=True)
    plugins = data / "plugins"
    copy_plugin(
        repo,
        plugins / "astrbot_plugin_rg2",
        "__init__.py",
        "service_protocol.py",
        "contract/**/*.pyi",
        "text_manager.py",
        "revolver_game_texts.yml",
        "core/**/*.py",
        "tools/**/*.py",
    )
    copy_plugin(
        v2,
        plugins / v2_name,
        "api.py",
        "v2/**/*.py",
        "requirements.txt",
        "assets/qq.png",
        "pages/control/index.html",
    )
    (data / "config" / "astrbot_plugin_rg2_config.json").write_text(
        '{"max_bullet_count": 1, "min_ban_seconds": 30, "max_ban_seconds": 30}',
        encoding="utf-8",
    )
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            str(Path(__file__).with_name("qq_v2_host_case.py")),
            case,
        ],
        cwd=tmp_path,
        env={
            **os.environ,
            "ASTRBOT_ROOT": str(tmp_path),
            "HOME": str(tmp_path),
            "USERPROFILE": str(tmp_path),
            "TMPDIR": str(data / "temp"),
            "PIP_NO_INDEX": "1",
            "UV_OFFLINE": "1",
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=90,
    )
    assert result.returncode == 0, result.stdout
