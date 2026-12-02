import subprocess

import pytest

from fasteranything import doctor
from fasteranything.cli import main


@pytest.mark.parametrize(
    ("help_text", "login_text", "login_code", "expected"),
    [
        ("Usage: codex app-server [OPTIONS] [COMMAND]", "Logged in using ChatGPT", 0, "READY"),
        (
            "Usage: codex app-server [OPTIONS]",
            "Logged in using an API key - test-secret",
            0,
            "READY",
        ),
        ("Usage: codex app-server [OPTIONS]", "Not logged in", 0, "BLOCKED"),
        ("Usage: codex app-server [OPTIONS]", "Logged in using ChatGPT", 1, "BLOCKED"),
        (
            "Usage: codex [OPTIONS]\nCommands:\n  app-server",
            "Logged in using ChatGPT",
            0,
            "BLOCKED",
        ),
    ],
)
def test_doctor_requires_app_server_help_and_positive_login(
    monkeypatch, capsys, help_text, login_text, login_code, expected
):
    outputs = {
        ("--version",): (0, "codex-cli 0.172.0"),
        ("app-server", "--help"): (0, help_text),
        ("login", "status"): (login_code, login_text),
    }
    monkeypatch.setattr(doctor.shutil, "which", lambda name: "codex" if name == "codex" else None)

    def run(argv, **kwargs):
        code, output = outputs[tuple(argv[1:])]
        return subprocess.CompletedProcess(argv, code, stdout=output)

    monkeypatch.setattr(doctor.subprocess, "run", run)
    assert main(["doctor"]) == 0
    report = capsys.readouterr().out
    lines = [line.split() for line in report.splitlines()]
    assert ["Codex", "CLI/auth", expected] in lines
    assert "test-secret" not in report
    for target in ("Zig", "Nim", "Mojo", "Julia", "WHOLE_PROJECT"):
        assert [target, "UNSUPPORTED"] in lines


@pytest.mark.parametrize(("banner", "expected"), [("TDM-GCC 9.2.0", "BLOCKED"), ("UCRT 16.2.0", "READY")])
def test_windows_native_toolchain_reports_the_selected_runtime(monkeypatch, banner, expected):
    from fasteranything.backends.native_tools import NANOBIND

    tools = {"go": "go1.27.4", "gcc": "16.2.0", "g++": banner.split()[-1],
             "cmake": "3.31.10", "ninja": "1.13.0"}
    def probe(argv, pattern):
        if "tdm64" in pattern:
            return "tdm64-1) 9.2.0" if "TDM" in banner else None
        return tools.get(argv[0])
    monkeypatch.setattr(doctor, "_probe", probe)
    monkeypatch.setattr(doctor.platform, "machine", lambda: "AMD64")
    monkeypatch.setattr(doctor, "os", type("Win", (), {"name": "nt"}))
    monkeypatch.setattr(doctor.importlib.util, "find_spec", lambda name: name == "nanobind")
    monkeypatch.setattr(doctor.importlib.metadata, "version", lambda name: NANOBIND)
    tools_seen, capabilities = doctor.inspect_tools(include_provider=False)
    assert tools_seen["nanobind"] == NANOBIND
    assert capabilities["Go tools (Windows)"] == "READY"
    assert capabilities["C++ tools (Windows)"] == expected
