"""Synthetic App Server v2 peer. No test initiates a real sign-in or model turn."""

import json
from dataclasses import replace
from pathlib import Path
from queue import Empty, Queue
from threading import Event, Thread

import pytest

from fasteranything.ai import (
    AccountInfo, CandidateRequest, CodexProvider, FixtureModelProvider, LoginAttempt, ProviderError,
)


REQUEST = CandidateRequest("checksum", "def checksum(data, rounds): ...",
                           "fn candidate(data: &[u8], rounds: i64) -> i64")


class Peer:
    def __init__(self, home, cwd, owner):
        self.home = home
        self.cwd = cwd
        self.owner = owner
        self.messages = []
        self.events = Queue()
        self.turn_started = Event()
        self.thread_count = 0
        self.login_count = 0
        self.closed = False

    def note(self, method, **params):
        self.events.put({"method": method, "params": params})

    def receive(self, timeout):
        try:
            msg = self.events.get(timeout=timeout)
        except Empty:
            return None
        if msg is None:
            raise ProviderError("server_closed")
        return msg

    def close(self):
        self.closed = True

    def send(self, msg):
        self.messages.append(msg)
        if "method" not in msg:  # Client declined a server-initiated tool request.
            return
        m = msg["method"]
        p = msg.get("params", {})
        result = {}
        if m == "initialize":
            assert p["capabilities"]["experimentalApi"] is True
            result = {"userAgent": "fasteranything/0.172.0 (test)", "platformFamily": "unix",
                      "platformOs": "linux", "codexHome": str(self.home)}
        elif m == "initialized":
            return
        elif m == "account/read":
            assert p.get("refreshToken") is False
            result = {"requiresOpenaiAuth": True, "userId": self.owner.user,
                      "account": {"type": "chatgpt", "email": "redacted@example.invalid",
                                  "planType": "plus"} if self.owner.user else None}
        elif m == "account/login/start":
            assert p["type"] == "chatgpt"
            self.login_count += 1
            result = {"type": "chatgpt", "loginId": f"login-{self.login_count}",
                      "authUrl": self.owner.url}
        elif m == "account/login/cancel":
            assert p["loginId"] == f"login-{self.login_count}"
            self.note("account/login/completed", loginId=p["loginId"], success=False, error="cancelled")
            result = {"status": "canceled"}
        elif m == "account/logout":
            self.owner.user = None
            self.note("account/updated", authMode=None, planType=None)
        elif m == "model/list":
            model = {"id": "public-handle", "model": "catalog-slug", "displayName": "Example",
                     "hidden": False, "isDefault": True, "supportedReasoningEfforts": [],
                     "defaultReasoningEffort": "medium", "description": "Synthetic model."}
            if p.get("cursor") is None:
                result = {"data": [dict(model, id="first", model="first", isDefault=False)],
                          "nextCursor": "page-2"}
            else:
                assert p["cursor"] == "page-2"
                result = {"data": [model], "nextCursor": None}
        elif m == "thread/start":
            work = Path(p["cwd"])
            assert work.is_dir() and not list(work.iterdir()) and work != self.home
            assert p["model"] == "catalog-slug"
            assert p["environments"] == [] and p["dynamicTools"] == [] and p["ephemeral"]
            assert p["approvalPolicy"] == "never" and p["sandbox"] == "read-only"
            self.thread_count += 1
            self.thread_id = f"thread-{self.thread_count}"
            result = {"thread": {"id": self.thread_id, "environments": self.owner.environments,
                                 "ephemeral": True}, "modelProvider": "openai",
                      "cwd": str(work), "model": p["model"], "sandbox": {"type": "readOnly",
                      "networkAccess": False}, "approvalPolicy": "never"}
        elif m == "mcpServerStatus/list":
            assert p["threadId"] == self.thread_id
            result = {"data": self.owner.servers, "nextCursor": None}
        elif m == "turn/start":
            assert p["environments"] == [] and p["sandboxPolicy"] == {
                "type": "readOnly", "networkAccess": False}
            assert p["threadId"] == self.thread_id and len(p["input"]) == 1
            assert REQUEST.python_source in p["input"][0]["text"]
            assert p["outputSchema"]["additionalProperties"] is False
            assert p["outputSchema"]["required"] == [getattr(self.owner, "body_field", "rust_body")]
            result = {"turn": {"id": "turn", "items": [], "status": "inProgress"}}
            self.turn_started.set()
        elif m == "turn/interrupt":
            assert p == {"threadId": self.thread_id, "turnId": "turn"}
        elif m == "thread/unsubscribe":
            assert p == {"threadId": self.thread_id}
            result = {"status": "unsubscribed"}
        else:
            raise AssertionError(f"unexpected method {m}")
        self.events.put({"id": msg["id"], "result": result})
        if m == "turn/start":
            self.owner.on_turn(self)

    def finish(self, text='{"rust_body":"42_i64"}'):
        scope = {"threadId": self.thread_id, "turnId": "turn"}
        self.note("item/agentMessage/delta", itemId="foreign", delta="foreign", turnId="wrong",
                  threadId=self.thread_id)
        self.note("item/agentMessage/delta", itemId="a", delta=text[:6], **scope)
        self.note("item/agentMessage/delta", itemId="a", delta=text[6:], **scope)
        self.note("item/completed", item={"id": "a", "type": "agentMessage",
                  "phase": "final_answer", "text": text}, completedAtMs=0, **scope)
        self.note("turn/completed", threadId=self.thread_id, turn={"id": "turn", "status":
                  "completed", "items": [], "error": None})


class Server:
    def __init__(self):
        self.peers = []
        self.user = "synthetic-user"
        self.url = "https://auth.openai.com/oauth/authorize?state=synthetic"
        self.on_turn = Peer.finish
        self.environments = []
        self.servers = []

    def __call__(self, home, cwd):
        peer = Peer(home, cwd, self)
        self.peers.append(peer)
        return peer


@pytest.fixture
def server():
    return Server()


def test_login_reuse_failure_cancel_and_browser_callback(server):
    server.user = None
    with CodexProvider(transport_factory=server) as provider:
        assert provider.connect().cli_version == "0.172.0"
        assert provider.connect().protocol == "v2"
        assert provider.read_account() is None
        attempt = provider.begin_login()
        assert isinstance(attempt, LoginAttempt) and attempt.auth_url == server.url
        assert "state=" not in repr(attempt)
        peer = server.peers[0]
        peer.note("account/login/completed", loginId="previous", success=True, error=None)
        peer.note("account/login/completed", loginId=attempt.login_id, success=False,
                  error="sensitive remote diagnostic")
        with pytest.raises(ProviderError, match="login_failed") as err:
            provider.wait_login(attempt, timeout=1)
        assert "sensitive" not in str(err.value)
        again = provider.begin_login()
        provider.cancel_login(again)
        with pytest.raises(ProviderError, match="cancelled"):
            provider.wait_login(again, timeout=1)
        attempt = provider.begin_login()
        server.user = "synthetic-account-A"
        peer.note("account/login/completed", loginId=attempt.login_id, success=True, error=None)
        account = provider.wait_login(attempt, timeout=1)
        assert isinstance(account, AccountInfo) and account.kind == "chatgpt"
        assert server.user not in repr(account) and "@" not in repr(account)
        assert provider.begin_login() == account
        provider.logout()
        assert peer.closed
        assert provider.read_account() is None


def test_no_generation_without_account_or_with_unlisted_model(server):
    server.user = None
    with CodexProvider(transport_factory=server) as provider:
        with pytest.raises(ProviderError, match="auth_required") as missing:
            provider.generate(REQUEST)
        assert missing.value.outcome == "BLOCKED"
        assert not any(m.get("method") == "model/list" for m in server.peers[0].messages)
        server.user = "owner"
        with pytest.raises(ProviderError, match="model_unavailable"):
            provider.generate(REQUEST, model="guessed")
        assert not any(m.get("method") == "turn/start" for m in server.peers[0].messages)


def test_catalog_pages_scoped_stream_and_model_provenance(server):
    deltas = []
    with CodexProvider(transport_factory=server) as provider:
        assert [m.id for m in provider.list_models()] == ["first", "public-handle"]
        result = provider.generate(REQUEST, on_delta=deltas.append)
        assert "".join(deltas) == '{"rust_body":"42_i64"}'
        assert result.rust_body == "42_i64" and result.model == "catalog-slug"
        assert result.prompt_version and result.fixture is False
        provider.generate(REQUEST, model="public-handle")
        dirs = [m["params"]["cwd"] for m in server.peers[0].messages
                if m.get("method") == "thread/start"]
        assert len(set(dirs)) == 2 and all(not Path(d).exists() for d in dirs)


@pytest.mark.parametrize("payload", ['{"rust_body":"42","passed":true}',
                                    '{"rust_body":"a","rust_body":"b"}', '{}', '{"rust_body":" "}'])
def test_only_one_structured_rust_body_can_be_accepted(server, payload):
    server.on_turn = lambda p: p.finish(payload)
    with CodexProvider(transport_factory=server) as provider:
        with pytest.raises(ProviderError, match="invalid_output") as failure:
            provider.generate(REQUEST)
    assert failure.value.status == "generation_error" and failure.value.outcome == "ERROR"


@pytest.mark.parametrize(("error", "reason"), [
    ("usageLimitExceeded", "rate_limit"), ("rateLimitExceeded", "rate_limit"),
    ("unauthorized", "auth_expired"), ({"httpConnectionFailed": {"httpStatusCode": 401}},
    "auth_expired"), ({"responseStreamDisconnected": {"httpStatusCode": 502}}, "network"),
])
def test_provider_failures_keep_structured_reason_and_hide_remote_diagnostics(server, error, reason):
    def reject(peer):
        peer.note("turn/completed", threadId=peer.thread_id, turn={"id": "turn", "items": [],
                  "status": "failed", "error": {"message": "private@example.invalid",
                  "codexErrorInfo": error}})

    server.on_turn = reject
    with CodexProvider(transport_factory=server) as provider:
        with pytest.raises(ProviderError, match=reason) as err:
            provider.generate(REQUEST)
    assert err.value.status == "provider_error" and err.value.outcome == "BLOCKED"
    assert "@" not in str(err.value)
    assert not any(m.get("method") == "turn/interrupt" for m in server.peers[0].messages)


def test_cancel_stalled_turn_sends_interrupt(server):
    cancel = Event()
    server.on_turn = lambda p: cancel.set()
    with CodexProvider(transport_factory=server) as provider:
        with pytest.raises(ProviderError, match="cancelled") as err:
            provider.generate(REQUEST, cancel=cancel)
    assert err.value.outcome == "CANCELLED"
    assert [m["method"] for m in server.peers[0].messages].count("turn/interrupt") == 1


def test_logout_interrupts_inflight_work_before_switching_account(server):
    server.on_turn = lambda p: None
    stopped = []
    with CodexProvider(transport_factory=server) as provider:
        def generate():
            try:
                provider.generate(REQUEST)
            except ProviderError as exc:
                stopped.append(exc.reason)

        worker = Thread(target=generate, daemon=True)
        worker.start()
        assert server.peers[0].turn_started.wait(2)
        provider.logout()
        worker.join(2)
        assert stopped == ["account_changed"]
        events = [m["method"] for m in server.peers[0].messages]
        assert events.index("turn/interrupt") < events.index("account/logout")
        assert provider.read_account() is None


def test_external_account_change_invalidates_turn(server):
    def change(peer):
        server.user = "other-user"
        peer.note("account/updated", authMode="chatgpt", planType="plus")
        peer.finish()

    server.on_turn = change
    with CodexProvider(transport_factory=server) as provider:
        with pytest.raises(ProviderError, match="account_changed"):
            provider.generate(REQUEST)
        assert server.peers[0].closed


def test_final_turn_cannot_hide_tool_use_behind_valid_json(server):
    def finish(peer):
        peer.note("turn/completed", threadId=peer.thread_id, turn={"id": "turn",
                  "status": "completed", "items": [
                      {"type": "commandExecution", "id": "unexpected"},
                      {"type": "agentMessage", "id": "a", "text": '{"rust_body":"42"}'},
                  ]})

    server.on_turn = finish
    with CodexProvider(transport_factory=server) as provider:
        with pytest.raises(ProviderError, match="unsafe_session"):
            provider.generate(REQUEST)


def test_finished_candidate_thread_unsubscribes_after_success_and_timeout(server):
    with CodexProvider(transport_factory=server, turn_timeout=0.05) as provider:
        provider.generate(REQUEST)
        server.on_turn = lambda _: None
        with pytest.raises(ProviderError, match="timeout"):
            provider.generate(REQUEST)
        methods = [m["method"] for m in server.peers[0].messages]
        assert methods.count("thread/unsubscribe") == 2
        assert methods[-2:] == ["turn/interrupt", "thread/unsubscribe"]


def test_login_url_is_limited_to_official_browser_flow(server):
    server.user = None
    server.url = "https://auth.openai.com.example.invalid/?state=synthetic"
    with CodexProvider(transport_factory=server) as provider:
        with pytest.raises(ProviderError, match="invalid_login_response"):
            provider.begin_login()


def test_server_initiated_approval_is_refused_without_executing_anything(server):
    def attempt_tool(peer):
        peer.events.put({"id": "server-request", "method": "item/commandExecution/requestApproval",
                         "params": {"threadId": peer.thread_id, "turnId": "turn"}})
        peer.finish()

    server.on_turn = attempt_tool
    with CodexProvider(transport_factory=server) as provider:
        provider.generate(REQUEST)
    replies = [m for m in server.peers[0].messages if m.get("id") == "server-request"]
    assert len(replies) == 1 and replies[0]["error"]["code"] == -32601


def test_crash_reconnects_on_next_request_without_replaying_paid_turn(server):
    server.on_turn = lambda p: p.events.put(None)
    with CodexProvider(transport_factory=server) as provider:
        with pytest.raises(ProviderError, match="server_closed"):
            provider.generate(REQUEST)
        assert len(server.peers) == 1 and server.peers[0].closed
        server.on_turn = Peer.finish
        result = provider.generate(REQUEST)
        assert result.rust_body == "42_i64" and len(server.peers) == 2
        assert all(sum(m.get("method") == "turn/start" for m in p.messages) == 1
                   for p in server.peers)


@pytest.mark.parametrize("attribute", ["environments", "servers"])
def test_unexpected_external_environment_blocks_before_candidate_source_is_sent(server, attribute):
    setattr(server, attribute, [{"id": "external"}])
    with CodexProvider(transport_factory=server) as provider:
        with pytest.raises(ProviderError, match="unsafe_session"):
            provider.generate(REQUEST)
    assert all(m.get("method") != "turn/start" for m in server.peers[0].messages)


@pytest.mark.parametrize("language", ["Go", "C++"])
def test_native_provider_negotiates_body_schema_and_public_feedback(server, language):
    server.body_field = "body"
    server.on_turn = lambda peer: peer.finish('{"body":"return 42;"}')
    request = replace(REQUEST, language=language, public_feedback={"kind": "compile_error"})
    with CodexProvider(transport_factory=server) as provider:
        result = provider.generate(request)
        assert result.body == "return 42;" and not result.fixture
        messages = server.peers[0].messages
        thread = next(m["params"] for m in messages if m.get("method") == "thread/start")
        turn = next(m["params"] for m in messages if m.get("method") == "turn/start")
        assert language in thread["baseInstructions"]
        sent = json.loads(turn["input"][0]["text"])
        assert sent["signature"] == request.rust_signature and "rust_signature" not in sent
        assert sent["public_feedback"] == request.public_feedback


def test_fixture_is_explicit_and_separate_from_live_provider():
    fixture = FixtureModelProvider()
    assert fixture.generate(REQUEST).fixture is True
    floor = fixture.generate(CandidateRequest("sum_half_floor", "def sum_half_floor(xs): ...",
                                             "fn candidate(xs: Vec<i64>) -> i64"))
    assert floor.fixture and floor.model != "catalog-slug" and "div_euclid" in floor.rust_body
    with pytest.raises(ProviderError):
        fixture.generate(CandidateRequest("custom", "def custom(): ...", "fn candidate() -> i64"))
