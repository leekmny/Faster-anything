from dataclasses import replace
from pathlib import Path
from threading import Event, Thread

import pytest

from fasteranything.ai import FixtureModelProvider, ProviderError
from fasteranything.backends import BackendCapability, native_registry
from fasteranything.core import optimizer
from fasteranything.core.local import LocalApplicationService
from fasteranything.core.repair import Policy, RepairQueue
from fasteranything.execution import LocalExecutionService

GOLDEN = Path(__file__).resolve().parents[2] / "examples/golden/01_floor_div_trap"


def options(**values):
    return {"project_path": str(GOLDEN), "targets": ["sum_half_floor"],
            "fixture": True, "policy": {"initial_per_language": 1, "max_repairs": 1,
                                        "max_model_calls": 2}, **values}


def language(root):
    capabilities = native_registry(root, LocalExecutionService(root)).capabilities()
    return next((lang for lang in ("Go", "C++", "Rust") if capabilities[lang].status == "READY"), None)


def test_interactive_confirmation_and_explicit_clone(tmp_path):
    service = LocalApplicationService(state_dir=tmp_path)
    preview = service.analyze_project(options(fixture=False))["data"]
    job = preview["job_id"]
    assert preview["state"] == "AWAITING_SELECTION"
    assert [e["payload"]["state"] for e in service.store.events(job) if e["event_type"] == "state"] == [
        "QUEUED", "PROFILING", "AWAITING_SELECTION"]
    assert not service.store.records(job, "attempt")
    with pytest.raises(ValueError, match="confirm_job_plan"):
        service.start_job(job)
    end = service.confirm_job_plan(job, ["sum_half_floor"], {"sum_half_floor": "go"}, {})["data"]
    assert end["state"] == end["outcome"] == "BLOCKED"
    clone = service.clone_job(job, {"fixture": True})["data"]
    assert clone["state"] == "QUEUED" and clone["job_id"] != job
    assert not service.store.records(clone["job_id"], "attempt")


def test_required_hard_token_budget_blocks_before_generation(tmp_path):
    class Unmetered:
        fixture = False
        def generate(self, *args, **kwargs):
            pytest.fail("hard token policy must prevent this call")
    service = LocalApplicationService(Unmetered(), state_dir=tmp_path)
    job = service.create_job(options(fixture=False, languages=["Go"],
                                     policy={"token_limit": 128}))["data"]["job_id"]
    end = service.start_job(job)["data"]
    assert end["state"] == "BLOCKED" and end["budgets"]["model_calls"]["used"] == 0
    assert end["decision"]["reason"] == "PROVIDER_CANNOT_ENFORCE_TOKEN_LIMIT"
    assert end["budgets"]["tokens"]["enforced"] is False
    assert not any(e["payload"].get("state") == "PROFILING" for e in service.store.events(job))
    assert not service.store.records(job, "attempt")


class RepairFloor(FixtureModelProvider):
    def __init__(self):
        self.calls = []

    def generate(self, request, **kwargs):
        self.calls.append(request)
        result = super().generate(request, **kwargs)
        if request.public_feedback:
            return result
        body = {"Go": "var s int64; for _, x := range xs { s += x / 2 }; return s",
                "C++": "std::int64_t s=0; for(auto x: xs) { s += x / 2; } return s;",
                "Rust": "xs.into_iter().map(|x| x / 2).sum()"}[request.language]
        return replace(result, rust_body=body)


def test_wrong_fast_floor_repaired_then_independently_checked_and_exported(tmp_path):
    provider = RepairFloor()
    service = LocalApplicationService(provider, state_dir=tmp_path)
    chosen = language(tmp_path)
    job = service.create_job(options(languages=[chosen or "Go"]))["data"]["job_id"]
    end = service.start_job(job)["data"]
    if not chosen:
        assert end["state"] == "BLOCKED" and end["unavailable_languages"]
        return
    assert end["state"] == "COMPLETED", end
    assert end["outcome"] == "INCONCLUSIVE" and end["decision"]["simulated_outcome"] == "IMPROVED"
    attempts = service.store.records(job, "attempt")
    assert len(provider.calls) == len(attempts) == 2
    assert attempts[0]["error_type"] == "dynamic_mismatch" and not attempts[0]["valid"]
    assert attempts[1]["valid"] and attempts[1]["native_calls"] > 0
    assert provider.calls[1].public_feedback.keys() == {"kind", "reason", "contract", "previous_body"}
    sampled = [r["request"] for r in service.store.records(job, "benchmark")]
    assert {a["target_id"] for r in sampled for a in r["comparison_targets"]} == {
        "baseline", attempts[1]["candidate_id"]}
    assert [r["payload"]["phase"] for r in sampled] == ["selection", "selection",
                                                         "final_confirmation", "final_confirmation"]
    reopened = LocalApplicationService(state_dir=tmp_path)
    assert reopened.get_job(job)["data"] == end
    assert reopened.export_bundle(job)["data"]["report"]["fixture"]
    assert Path(reopened.export_bundle(job, "internal")["data"]["path"]).is_file()
    with pytest.raises(ValueError):
        reopened.apply_candidate(job, attempts[1]["candidate_id"])


def test_independent_failure_does_not_restart_generation(tmp_path):
    class LiveProvider:
        fixture = False
        def generate(self, *args, **kwargs):
            pytest.fail("an offline job must never contact the injected live provider")
    service = LocalApplicationService(LiveProvider(), state_dir=tmp_path)
    chosen = language(tmp_path)
    job = service.create_job(options(languages=[chosen or "Go"], fixture_case="final_mismatch"))["data"]["job_id"]
    end = service.start_job(job)["data"]
    if not chosen:
        assert end["state"] == "BLOCKED"
        return
    assert end["outcome"] == "INCONCLUSIVE" and end["decision"]["reason"] == "INDEPENDENT_BEHAVIOR_FAILED"
    assert end["budgets"]["model_calls"]["used"] == 1
    assert not any(r["phase"] == "final_confirmation" for r in service.store.records(job, "benchmark"))
    assert service.export_bundle(job)["data"]["report"]["fixture"]


def test_cross_client_cancel_interrupts_provider_without_restart_replay(tmp_path):
    class WaitingProvider(FixtureModelProvider):
        def __init__(self):
            self.entered = Event()
            self.calls = 0

        def generate(self, request, **kwargs):
            self.calls += 1
            self.entered.set()
            if not kwargs["cancel"].wait(5):
                raise RuntimeError("cancel did not reach provider")
            raise ProviderError("cancelled")

    provider = WaitingProvider()
    first = LocalApplicationService(provider, state_dir=tmp_path)
    chosen = language(tmp_path)
    job = first.create_job(options(languages=[chosen or "Go"]))["data"]["job_id"]
    if chosen is None:
        assert first.start_job(job)["data"]["state"] == "BLOCKED"
        return
    worker = Thread(target=first.start_job, args=(job,))
    worker.start()
    try:
        assert provider.entered.wait(90)
        other = LocalApplicationService(state_dir=tmp_path)
        assert other.cancel_job(job)["data"]["state"] == "CANCELLED"
    finally:
        worker.join(10)
    assert not worker.is_alive()
    assert LocalApplicationService(state_dir=tmp_path).get_job(job)["data"]["outcome"] == "CANCELLED"
    assert provider.calls == 1


@pytest.fixture
def ready_for_generation(monkeypatch):
    class Registry:
        def capabilities(self):
            return {name: BackendCapability(name, "READY" if name == "Go" else "BLOCKED", (), {})
                    for name in ("Go", "Rust", "C++")}

        def get(self, language):
            return object()  # Provider fails before a build is possible.
    monkeypatch.setattr(optimizer, "native_registry", lambda *args, **kwargs: Registry())


def test_provider_failure_waits_for_explicit_resume(tmp_path, ready_for_generation):
    class Expired(FixtureModelProvider):
        calls = 0
        def generate(self, *args, **kwargs):
            self.calls += 1
            raise ProviderError("auth_expired")
    provider = Expired()
    first = LocalApplicationService(provider, state_dir=tmp_path)
    job = first.create_job(options(languages=["Go"]))["data"]["job_id"]
    assert first.start_job(job)["data"]["outcome"] == "BLOCKED" and provider.calls == 1
    second = LocalApplicationService(provider, state_dir=tmp_path)
    assert second.get_job(job)["data"]["outcome"] == "BLOCKED" and provider.calls == 1
    assert second.resume_job(job)["data"]["outcome"] == "BLOCKED" and provider.calls == 2
    assert [a["error_type"] for a in second.store.records(job, "attempt")] == ["provider_error"] * 2


def test_lost_last_call_is_reported_as_unobserved(tmp_path, ready_for_generation):
    service = LocalApplicationService(state_dir=tmp_path)
    policy = Policy(max_model_calls=1, initial_per_language=1)
    job = service.create_job(options(languages=["Go"], policy=policy.model_dump()))["data"]["job_id"]
    queue = RepairQueue.new([("main.py:sum_half_floor", "Go")], policy)
    lost = queue.reserve()
    service.store.begin(job)
    service.store.transition(job, "GENERATING", checkpoint={
        "active": lost, "queue": queue.data, "valid": {}, "performance_reviewed": []})
    service.store.end(job)
    reopened = LocalApplicationService(state_dir=tmp_path)
    assert reopened.get_job(job)["data"]["state"] == "INTERRUPTED"
    end = reopened.resume_job(job)["data"]
    assert end["outcome"] == "INCONCLUSIVE"
    assert end["decision"]["reason"] == "INTERRUPTED_CALL_WITHOUT_OBSERVED_RESULT"
    assert end["budgets"]["model_calls"]["unobserved"] == [1]
    assert reopened.store.records(job, "attempt") == []
