"""Exercise stdio against a synthetic child and the installed, signed-out CLI."""

import shutil
import os
from queue import Full
import subprocess
import sys
from threading import Thread

import pytest

from fasteranything.ai import CodexProvider, ProviderError
from fasteranything.ai.transport import StdioTransport


def test_child_receives_only_isolated_home_and_file_credential_store(tmp_path, monkeypatch):
    host = tmp_path / "host"
    host.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(host))
    monkeypatch.setenv("OPENAI_API_KEY", "not-a-key")
    monkeypatch.setenv("CODEX_ACCESS_TOKEN", "not-a-token")
    monkeypatch.setenv("AWS_PROFILE", "host-account")
    monkeypatch.setenv("FAKE_PROVIDER_ENDPOINT", "host-endpoint")
    private = tmp_path / "private"
    private.mkdir()
    work = tmp_path / "runtime"
    work.mkdir()
    worker = tmp_path / "fixture.py"
    worker.write_text("""
import json, os, pathlib, sys
request = json.loads(sys.stdin.readline())
print(json.dumps({"id": request["id"], "result": {
    "home": os.environ["CODEX_HOME"], "profile": os.environ["HOME"],
    "leaked": any(n in os.environ for n in
                  ("OPENAI_API_KEY", "CODEX_ACCESS_TOKEN", "AWS_PROFILE", "FAKE_PROVIDER_ENDPOINT")),
    "file": 'cli_auth_credentials_store="file"' in sys.argv,
    "stdio": "stdio://" in sys.argv, "cwd": str(pathlib.Path.cwd()),
}}), flush=True)
""", encoding="utf-8")
    transport = StdioTransport(private, work, executable=(sys.executable, "-I", str(worker)))
    try:
        transport.send({"id": 10, "method": "probe", "params": {}})
        assert transport.receive(5) == {"id": 10, "result": {
            "home": str(private), "profile": str(work), "leaked": False, "file": True,
            "stdio": True, "cwd": str(work)}}
    finally:
        transport.close()
    assert not list(host.iterdir())


def test_explicit_host_profile_is_refused_before_starting_child(tmp_path, monkeypatch):
    home = tmp_path / "host-codex"
    home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(home))
    with pytest.raises(ProviderError, match="host_profile"):
        with CodexProvider(codex_home=home):
            pytest.fail("host profile was opened")


def test_full_writer_queue_cannot_strand_shutdown(tmp_path, monkeypatch):
    child = tmp_path / "child.py"
    child.write_text("import sys\nfor line in sys.stdin: print(line.strip(), flush=True)\n",
                     encoding="utf-8")
    private = tmp_path / "private"
    private.mkdir()
    transport = StdioTransport(private, tmp_path, executable=(sys.executable, "-I", str(child)))
    transport.send({"ready": True})
    assert transport.receive(5) == {"ready": True}
    # Schedule the precise full-queue race: the close sentinel fails to enqueue,
    # then the writer consumes the last queued frame before the child is stopped.
    enqueue = transport._outgoing.put_nowait

    def full_when_closing(line):
        if line is None:
            raise Full
        enqueue(line)

    monkeypatch.setattr(transport._outgoing, "put_nowait", full_when_closing)
    closer = Thread(target=transport.close, daemon=True)
    closer.start()
    closer.join(3)
    stuck = closer.is_alive()
    if stuck:  # Release a regressed implementation so the test itself never hangs.
        enqueue(None)
        closer.join(2)
    assert not stuck


@pytest.mark.parametrize(("entry", "link_type"), [
    ("auth.json", "hardlink"), ("config.toml", "file_link"), ("credentials", "directory"),
    ("credentials/nested.json", "hardlink"),
])
def test_credential_links_cannot_escape_an_explicit_application_home(tmp_path, entry, link_type):
    private, outside = tmp_path / "private", tmp_path / "other-profile"
    private.mkdir()
    outside.mkdir()
    sentinel = outside / "credential"
    sentinel.write_bytes(b"synthetic private store")
    link = private / entry
    link.parent.mkdir(exist_ok=True)
    if link_type == "hardlink":
        os.link(sentinel, link)
    else:
        try:
            link.symlink_to(outside if link_type == "directory" else sentinel,
                            target_is_directory=link_type == "directory")
        except OSError:
            if sys.platform != "win32":
                raise
            if link_type == "file_link":
                os.link(sentinel, link)
            else:
                subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(link), str(outside)],
                               check=True, capture_output=True)
    def reject_launch(*_args):
        pytest.fail("a linked profile reached the child process")

    with pytest.raises(ProviderError, match="unsafe_profile"):
        with CodexProvider(codex_home=private, transport_factory=reject_launch):
            pass
    assert sentinel.read_bytes() == b"synthetic private store"


@pytest.mark.skipif(shutil.which("codex") is None, reason="Codex CLI is not installed")
def test_installed_app_server_reads_only_empty_private_home():
    with CodexProvider() as provider:
        assert provider.connect().protocol == "v2"
        assert provider.read_account() is None
        with pytest.raises(ProviderError, match="auth_required"):
            provider.list_models()
