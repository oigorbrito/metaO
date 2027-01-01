from __future__ import annotations

import unittest

from metao.capacity import CapacityStatus
from metao.core import (
    ExecutionRequest,
    ExecutionStatus,
    ExecutorContract,
    HealthStatus,
    Mission,
)
from metao.adapters.harnessrouter_uhp import (
    HarnessRouterHttpError,
    HarnessRouterUhpAdapter,
)

HARNESS = "chrn_test"


def _request(execution_id: str = "exec-1", **context: object) -> ExecutionRequest:
    return ExecutionRequest(
        execution_id=execution_id,
        mission=Mission(mission_id="m-1", objective="Summarise README.md"),
        context=context,
    )


def _completed(text: str = "- a\n- b", **metadata: object) -> dict:
    return {
        "id": "resp_1",
        "status": "completed",
        "model": "claude-sonnet-4.6",
        "output": [
            {"type": "reasoning", "content": []},
            {
                "type": "message",
                "content": [{"type": "output_text", "text": text, "annotations": []}],
            },
        ],
        "usage": {"input_tokens": 1, "output_tokens": 2, "total_tokens": 3},
        "metadata": {"harness_id": HARNESS, **metadata},
    }


class FakeUhp:
    """Scripted UHP server: records calls and replays canned answers."""

    def __init__(self, *, create=None, polls=None, cancel_ok=True):
        self.calls: list[tuple[str, str, object]] = []
        self.create = create if create is not None else {"id": "resp_1", "status": "in_progress"}
        self.polls = list(polls) if polls is not None else [_completed()]
        self.cancel_ok = cancel_ok

    def __call__(self, method, path, body):
        self.calls.append((method, path, body))
        if method == "GET" and path == "/v1/uhp":
            return {"protocol": "uhp"}
        if method == "GET" and path == f"/v1/harnesses/{HARNESS}":
            return {"id": HARNESS}
        if method == "POST" and path == "/v1/responses":
            if isinstance(self.create, Exception):
                raise self.create
            return self.create
        if method == "GET" and path == "/v1/responses/resp_1":
            return self.polls.pop(0) if len(self.polls) > 1 else self.polls[0]
        if method == "POST" and path == "/v1/responses/resp_1/cancel":
            return {"id": "resp_1", "status": "cancelled"}
        raise AssertionError(f"unexpected call {method} {path}")

    def paths(self, method: str) -> list[str]:
        return [p for m, p, _ in self.calls if m == method]


def _adapter(fake: FakeUhp, **kwargs) -> HarnessRouterUhpAdapter:
    options = dict(
        base_url="https://hr.example/",
        harness_id=HARNESS,
        api_token="secret-token",
        transport=fake,
        sleep=lambda _s: None,
        poll_interval_s=0.01,
    )
    options.update(kwargs)
    return HarnessRouterUhpAdapter(**options)


class HarnessRouterUhpAdapterTests(unittest.TestCase):
    def test_satisfies_executor_contract_and_descriptor(self) -> None:
        adapter = _adapter(FakeUhp())
        self.assertIsInstance(adapter, ExecutorContract)
        self.assertEqual(adapter.descriptor.orchestrator_id, "harnessrouter")
        self.assertEqual(adapter.descriptor.metadata["harness_id"], HARNESS)
        self.assertEqual(adapter.descriptor.capabilities, frozenset({"agent"}))

    def test_success_polls_until_completed_and_returns_text(self) -> None:
        fake = FakeUhp(polls=[{"id": "resp_1", "status": "in_progress"}, _completed()])
        result = _adapter(fake).execute(_request())

        self.assertIs(result.status, ExecutionStatus.SUCCEEDED)
        self.assertEqual(result.output["result"], "- a\n- b")
        self.assertEqual(result.output["response_id"], "resp_1")
        self.assertIs(result.output["model_fallback"], False)
        self.assertEqual(fake.paths("GET").count("/v1/responses/resp_1"), 2)

    def test_create_body_is_background_non_streaming_with_harness_and_trace(self) -> None:
        fake = FakeUhp(polls=[_completed()])
        _adapter(fake, model="claude-sonnet-4.6", timeout_seconds=300).execute(_request(subject="x"))

        _, _, body = next(c for c in fake.calls if c[1] == "/v1/responses")
        self.assertEqual(body["metadata"], {"harness_id": HARNESS, "metao_execution_id": "exec-1"})
        self.assertIs(body["background"], True)
        self.assertIs(body["stream"], False)
        self.assertEqual(body["model"], "claude-sonnet-4.6")
        self.assertEqual(body["timeout_seconds"], 300)
        self.assertTrue(body["input"].startswith("Summarise README.md"))
        self.assertIn('"subject":"x"', body["input"])

    def test_incomplete_is_not_success(self) -> None:
        fake = FakeUhp(polls=[{"id": "resp_1", "status": "incomplete",
                               "incomplete_details": {"reason": "max_step"}, "metadata": {}}])
        result = _adapter(fake).execute(_request())
        self.assertIs(result.status, ExecutionStatus.FAILED)
        self.assertIn("max_step", result.error)

    def test_failed_task_carries_error_message(self) -> None:
        fake = FakeUhp(polls=[{"id": "resp_1", "status": "failed",
                               "error": {"type": "harness_error", "code": "harness_error",
                                         "message": "harness crashed"}, "metadata": {}}])
        result = _adapter(fake).execute(_request())
        self.assertIs(result.status, ExecutionStatus.FAILED)
        self.assertEqual(result.error, "harness crashed")

    def test_model_substitution_fails_closed_by_default(self) -> None:
        fake = FakeUhp(polls=[_completed(model_fallback=True, requested_model="gpt-x")])
        result = _adapter(fake).execute(_request())
        self.assertIs(result.status, ExecutionStatus.FAILED)
        self.assertIn("substituted", result.error)

    def test_model_substitution_allowed_is_reported_not_hidden(self) -> None:
        fake = FakeUhp(polls=[_completed(model_fallback=True, requested_model="gpt-x")])
        result = _adapter(fake, allow_model_fallback=True).execute(_request())
        self.assertIs(result.status, ExecutionStatus.SUCCEEDED)
        self.assertIs(result.output["model_fallback"], True)

    def test_ignored_fields_are_surfaced(self) -> None:
        fake = FakeUhp(polls=[_completed(ignored_fields=["tools"])])
        result = _adapter(fake).execute(_request())
        self.assertEqual(result.output["ignored_fields"], ["tools"])

    def test_missing_response_id_fails_without_polling(self) -> None:
        fake = FakeUhp(create={"status": "in_progress"})
        result = _adapter(fake).execute(_request())
        self.assertIs(result.status, ExecutionStatus.FAILED)
        self.assertEqual(fake.paths("GET"), [])

    def test_http_errors_map_to_capacity(self) -> None:
        cases = [
            (401, CapacityStatus.AUTHENTICATION_FAILURE),
            (429, CapacityStatus.TEMPORARILY_RATE_LIMITED),
            (503, CapacityStatus.PROVIDER_UNAVAILABLE),
            (418, CapacityStatus.UNKNOWN),
        ]
        for status, expected in cases:
            with self.subTest(status=status):
                err = HarnessRouterHttpError(status, {"error": {"code": "x", "message": "m"}})
                fake = FakeUhp(create=err)
                result = _adapter(fake).execute(_request())
                self.assertIs(result.status, ExecutionStatus.FAILED)
                self.assertIsNotNone(result.capacity_observation)
                self.assertIs(result.capacity_observation.capacity_status, expected)

    def test_retry_after_becomes_recovery_time(self) -> None:
        err = HarnessRouterHttpError(429, {}, headers={"Retry-After": "30"})
        adapter = _adapter(FakeUhp(create=err), )
        result = adapter.execute(_request(created_at_epoch=1000.0))
        recovery = result.capacity_observation.recovery
        self.assertIsNotNone(recovery)
        self.assertEqual(recovery.recover_at_epoch, 1030.0)

    def test_client_error_is_not_a_capacity_signal(self) -> None:
        fake = FakeUhp(create=HarnessRouterHttpError(422, {"error": {"code": "model_unavailable"}}))
        result = _adapter(fake).execute(_request())
        self.assertIs(result.status, ExecutionStatus.FAILED)
        self.assertIsNone(result.capacity_observation)
        self.assertEqual(result.output["error_code"], "model_unavailable")

    def test_error_text_never_contains_token(self) -> None:
        fake = FakeUhp(create=HarnessRouterHttpError(401, {"error": {"message": "bad"}}))
        result = _adapter(fake).execute(_request())
        self.assertNotIn("secret-token", result.error)

    def test_transport_error_is_contained(self) -> None:
        fake = FakeUhp(create=OSError("connection refused"))
        result = _adapter(fake).execute(_request())
        self.assertIs(result.status, ExecutionStatus.FAILED)
        self.assertIn("OSError", result.error)
        self.assertNotIn("connection refused", result.error)

    def test_malformed_response_is_protocol_violation(self) -> None:
        fake = FakeUhp(polls=["not-an-object"])
        result = _adapter(fake).execute(_request())
        self.assertIs(result.status, ExecutionStatus.FAILED)
        self.assertIn("protocol violation", result.error)

    def test_deadline_cancels_upstream_and_fails(self) -> None:
        now = [0.0]

        def clock() -> float:
            now[0] += 100.0
            return now[0]

        fake = FakeUhp(polls=[{"id": "resp_1", "status": "in_progress"}])
        result = _adapter(fake, clock=clock, max_wait_s=50.0).execute(_request())
        self.assertIs(result.status, ExecutionStatus.FAILED)
        self.assertIn("no terminal state", result.error)
        self.assertIn("/v1/responses/resp_1/cancel", fake.paths("POST"))

    def test_cancel_before_dispatch_skips_upstream(self) -> None:
        fake = FakeUhp()
        adapter = _adapter(fake)
        adapter.cancel("exec-1")
        result = adapter.execute(_request())
        self.assertIs(result.status, ExecutionStatus.CANCELLED)
        self.assertEqual(fake.paths("POST"), [])

    def test_cancel_during_flight_reaches_upstream(self) -> None:
        fake = FakeUhp(polls=[{"id": "resp_1", "status": "in_progress"}])
        adapter = _adapter(fake)
        calls = {"n": 0}

        def sleep_then_cancel(_s: float) -> None:
            calls["n"] += 1
            if calls["n"] == 1:
                adapter.cancel("exec-1")
            elif calls["n"] == 2:
                fake.polls = [{"id": "resp_1", "status": "cancelled", "metadata": {}}]

        adapter._sleep = sleep_then_cancel
        result = adapter.execute(_request())
        self.assertIn("/v1/responses/resp_1/cancel", fake.paths("POST"))
        self.assertIs(result.status, ExecutionStatus.CANCELLED)

    def test_health_unconfigured_token_is_unhealthy(self) -> None:
        adapter = HarnessRouterUhpAdapter(base_url="https://hr.example", harness_id=HARNESS)
        self.assertIs(adapter.health().status, HealthStatus.UNHEALTHY)

    def test_health_missing_harness_is_unhealthy(self) -> None:
        def transport(method, path, body):
            if path == "/v1/uhp":
                return {}
            raise HarnessRouterHttpError(404, {"error": {"code": "harness_not_found"}})

        adapter = HarnessRouterUhpAdapter(base_url="https://hr.example", harness_id=HARNESS,
                                          api_token="t", transport=transport)
        self.assertIs(adapter.health().status, HealthStatus.UNHEALTHY)

    def _health_with(self, answers: dict[str, object], harness_id: str = "codex"):
        def transport(method, path, body):
            answer = answers.get(path, HarnessRouterHttpError(404))
            if isinstance(answer, Exception):
                raise answer
            return answer

        return HarnessRouterUhpAdapter(
            base_url="https://hr.example", harness_id=harness_id, api_token="t", transport=transport
        ).health()

    def test_health_finds_built_in_harnesses(self) -> None:
        bases = {"bases": [
            {"id": "codex", "status": "ready"},
            {"id": "aider", "status": "not_installed", "statusReason": "Aider is not installed"},
        ]}
        answers = {"/v1/uhp": {}, "/v1/bases": bases}
        self.assertIs(self._health_with(answers).status, HealthStatus.HEALTHY)
        missing = self._health_with(answers, "aider")
        self.assertIs(missing.status, HealthStatus.UNHEALTHY)
        self.assertIn("not installed", missing.reason)
        self.assertIs(self._health_with(answers, "nope").status, HealthStatus.UNHEALTHY)

    def test_health_rejected_token_is_unhealthy(self) -> None:
        answers = {"/v1/uhp": {}, "/v1/harnesses/codex": HarnessRouterHttpError(401)}
        self.assertIs(self._health_with(answers).status, HealthStatus.UNHEALTHY)

    def test_health_address_that_does_not_speak_json_is_unhealthy(self) -> None:
        answers = {"/v1/uhp": ValueError("not JSON")}
        self.assertIs(self._health_with(answers).status, HealthStatus.UNHEALTHY)

    def test_health_healthy_when_reachable_and_present(self) -> None:
        self.assertIs(_adapter(FakeUhp()).health().status, HealthStatus.HEALTHY)

    def test_health_unreachable_is_unhealthy(self) -> None:
        def transport(method, path, body):
            raise OSError("down")

        adapter = HarnessRouterUhpAdapter(base_url="https://hr.example", harness_id=HARNESS,
                                          api_token="t", transport=transport)
        self.assertIs(adapter.health().status, HealthStatus.UNHEALTHY)

    def test_invalid_configuration_is_rejected(self) -> None:
        cases = [
            {"base_url": " ", "harness_id": HARNESS},
            {"base_url": "https://x", "harness_id": " "},
            {"base_url": "https://x", "harness_id": HARNESS, "model": " "},
            {"base_url": "https://x", "harness_id": HARNESS, "poll_interval_s": 0},
        ]
        for kwargs in cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    HarnessRouterUhpAdapter(**kwargs)

    def _poll_failing_with(self, *errors: Exception):
        """Polls raise the given errors first, then the task completes."""

        fake, pending = FakeUhp(), list(errors)

        def transport(method, path, body):
            if method == "GET" and path == "/v1/responses/resp_1" and pending:
                fake.calls.append((method, path, body))
                raise pending.pop(0)
            return fake(method, path, body)

        return fake, _adapter(fake, transport=transport).execute(_request())

    def test_short_outage_while_polling_does_not_lose_the_task(self) -> None:
        for error in (OSError("blip"), HarnessRouterHttpError(503), HarnessRouterHttpError(429)):
            with self.subTest(error=error):
                fake, result = self._poll_failing_with(error, error)
                self.assertIs(result.status, ExecutionStatus.SUCCEEDED)
                self.assertNotIn("/v1/responses/resp_1/cancel", fake.paths("POST"))

    def test_giving_up_while_polling_cancels_the_remote_task(self) -> None:
        cases = {
            "long outage": [OSError("down")] * 50,
            "request refused": [HarnessRouterHttpError(404)],
            "malformed answer": [ValueError("bad json")],
        }
        for name, errors in cases.items():
            with self.subTest(name):
                fake, result = self._poll_failing_with(*errors)
                self.assertIs(result.status, ExecutionStatus.FAILED)
                self.assertEqual(fake.paths("POST").count("/v1/responses/resp_1/cancel"), 1)

    def test_malformed_cancel_answer_keeps_the_original_failure(self) -> None:
        def transport(method, path, body):
            if path == "/v1/responses":
                return {"id": "resp_1", "status": "in_progress"}
            raise ValueError("bad json")

        result = _adapter(FakeUhp(), transport=transport).execute(_request())
        self.assertIs(result.status, ExecutionStatus.FAILED)
        self.assertIn("protocol violation", result.error)

    def test_reported_tokens_reach_the_budget_even_when_the_task_fails(self) -> None:
        for state in ("completed", "failed", "incomplete", "cancelled"):
            with self.subTest(state):
                fake = FakeUhp(polls=[{**_completed(), "status": state}])
                result = _adapter(fake).execute(_request())
                self.assertIsNotNone(result.usage)
                self.assertEqual(result.usage.tokens, 3)

    def test_infinite_retry_after_is_not_a_recovery_time(self) -> None:
        fake = FakeUhp(create=HarnessRouterHttpError(429, {}, headers={"Retry-After": "inf"}))
        result = _adapter(fake).execute(_request())
        self.assertIsNone(result.capacity_observation.recovery)


if __name__ == "__main__":
    unittest.main()
