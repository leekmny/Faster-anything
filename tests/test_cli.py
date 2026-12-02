import os
import subprocess
import sys

import pytest

from fasteranything.cli import main


def test_reserved_gui(capsys):
    assert main(["gui"]) == 2
    assert "NOT_CONFIGURED" in capsys.readouterr().err


@pytest.mark.parametrize("name", ["optimize", "inspect", "export"])
def test_job_commands_require_an_input(name, capsys):
    with pytest.raises(SystemExit) as missing:
        main([name])
    assert missing.value.code == 2
    assert "required" in capsys.readouterr().err


def test_module_entrypoint():
    result = subprocess.run(
        [sys.executable, "-m", "fasteranything", "--help"], capture_output=True, check=True,
    )
    assert b"selftest" in result.stdout


@pytest.mark.parametrize(("command", "expected", "marker"), [
    ("selftest", 0, b"SELFTEST OK"),
    ("doctor", 0, b"Core tools"),
    ("optimize", 2, b"required"),
])
def test_redirected_windows_output(command, expected, marker, tmp_path):
    isolated = tmp_path / "codex"
    isolated.mkdir()
    (isolated / "config.toml").write_text('cli_auth_credentials_store = "file"\n')
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("CODEX_", "OPENAI_", "CHATGPT_", "AZURE_OPENAI_"))}
    result = subprocess.run(
        [sys.executable, "-m", "fasteranything", command],
        env={**env, "CODEX_HOME": str(isolated), "PYTHONIOENCODING": "cp1252:strict"},
        capture_output=True, timeout=60,
    )
    assert result.returncode == expected, result.stderr
    assert marker in result.stdout + result.stderr
