"""One serialized JSON-RPC connection. A lost connection never replays a request."""

from collections import deque
from pathlib import Path
import re
from time import monotonic
from typing import Any

from .models import ProviderError, ServerInfo
from .transport import Message, Transport

type Notification = tuple[str, Message]


def server_error(error: Any) -> ProviderError:
    """Prefer v2 CodexErrorInfo and HTTP status to localized diagnostic prose."""
    if not isinstance(error, dict):
        return ProviderError("provider_failure")
    data = error.get("data")
    data = data if isinstance(data, dict) else {}
    info = error.get("codexErrorInfo") or data.get("codexErrorInfo")
    code = error.get("code")
    http = data.get("httpStatusCode", code)
    if isinstance(info, dict) and info:
        info, detail = next(iter(info.items()))
        if isinstance(detail, dict):
            http = detail.get("httpStatusCode", http)
    msg = str(error.get("message", "")).lower()
    if http == 429 or info in (
        "usageLimitExceeded", "rateLimitExceeded", "apiKeySpendLimitExceeded",
        "projectSpendLimitExceeded", "organizationSpendLimitExceeded", "sessionBudgetExceeded",
    ) or any(s in msg for s in ("rate limit", "usage limit", "429")):
        return ProviderError("rate_limit")
    if http in (401, 403) or info == "unauthorized" or any(
        s in msg for s in ("unauthorized", "not authenticated", "authentication expired", "401")
    ):
        return ProviderError("auth_expired")
    if info in ("httpConnectionFailed", "responseStreamConnectionFailed",
                "responseStreamDisconnected", "responseTooManyFailedAttempts") or any(
        s in msg for s in ("network", "connection reset", "connection refused", "connection timed out")
    ):
        return ProviderError("network")
    if info == "modelNotFound":
        return ProviderError("model_unavailable")
    if code == -32601:
        return ProviderError("unsupported_protocol")
    return ProviderError("provider_failure")


class Session:
    def __init__(self, transport: Transport, timeout: float):
        self.transport = transport
        self.timeout = timeout
        self.notifications: deque[Notification] = deque()
        self.account_revision = 0
        self.closed = False
        self._next_id = 0

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.notifications.clear()
            self.transport.close()

    def initialize(self, expected_home: Path) -> ServerInfo:
        result = self.rpc("initialize", {"clientInfo": {"name": "fasteranything", "version": "0.1.0"},
                                         "capabilities": {"experimentalApi": True}})
        # v2 does not return a negotiated version string. It reports CLI version in userAgent.
        version = re.search(r"/(\d+\.\d+\.\d+(?:-[\w.-]+)?)", str(result.get("userAgent", "")))
        if not version or not all(isinstance(result.get(k), str)
                                  for k in ("codexHome", "platformFamily", "platformOs")):
            raise ProviderError("unsupported_protocol")
        if Path(result["codexHome"]).resolve() != expected_home.resolve():
            raise ProviderError("unsafe_session")
        self._send({"method": "initialized", "params": {}})
        return ServerInfo(version.group(1))

    def _send(self, message: Message) -> None:
        try:
            self.transport.send(message)
        except ProviderError:
            self.close()
            raise

    def _read(self, timeout: float) -> Message | None:
        try:
            return self.transport.receive(timeout)
        except ProviderError:
            self.close()
            raise

    def _notification(self, message: Message) -> Notification | None:
        method = message.get("method")
        if not isinstance(method, str):
            self.close()
            raise ProviderError("protocol_error")
        if "id" in message:
            # This client never acts as a tool, permission approver, or token refresher.
            self._send({"id": message["id"], "error": {"code": -32601, "message": "Unsupported"}})
            return None
        params = message.get("params")
        if not isinstance(params, dict):
            return None
        if method == "account/updated" and params.get("reason") != "workspaceRoutingReady":
            self.account_revision += 1
        if method in ("account/updated", "account/login/completed", "item/agentMessage/delta",
                      "item/started", "item/completed", "turn/completed", "error"):
            return method, params
        return None

    def rpc(self, method: str, params: Message) -> Message:
        self._next_id += 1
        request_id = self._next_id
        self._send({"id": request_id, "method": method, "params": params})
        deadline = monotonic() + self.timeout
        while (remaining := deadline - monotonic()) > 0:
            msg = self._read(remaining)
            if msg is None:
                continue
            if "method" in msg:
                note = self._notification(msg)
                if note is not None:
                    if len(self.notifications) >= 256:
                        self.close()
                        raise ProviderError("protocol_error")
                    self.notifications.append(note)
                continue
            if type(msg.get("id")) is not int or msg["id"] != request_id:
                self.close()
                raise ProviderError("protocol_error")
            if "error" in msg:
                raise server_error(msg["error"])
            result = msg.get("result")
            if not isinstance(result, dict):
                self.close()
                raise ProviderError("protocol_error")
            return result
        self.close()
        raise ProviderError("timeout")

    def poll(self, timeout: float) -> Notification | None:
        if self.notifications:
            return self.notifications.popleft()
        msg = self._read(timeout)
        return self._notification(msg) if msg is not None else None
