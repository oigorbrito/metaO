from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import sys
import tempfile
import time
import unittest

from metao.acceptance import AcceptanceContext
from metao.adapters.langgraph import normalize_evidence
from metao.control_plane import MissionStatus
from metao.core import (
    ExecutionRequest,
    ExecutionResult,
    ExecutionStatus,
    ExecutionUsage,
    HealthReport,
    HealthStatus,
    Mission,
    OrchestratorDescriptor,
    OrchestratorRegistry,
)
from metao.execution_handle import InMemoryExecutionHandleStore
from metao.governance import AcceptanceBudget, evaluate_policy
from metao.mission_store import InMemoryMissionStore, MissionInterrupted
from metao.operator import MissionNotRecoverable, MissionOperator
from metao.run_journal import MissionRunLost
from metao.sqlite_store import SQLiteMissionStore
from metao.strategy import OrchestratorPoolState, OrchestratorStatus
from metao.verification import CommandVerifier, VerificationSpec


class Runtime:
    def __init__(self, orchestrator_id, *results, hook=None):
        self.descriptor = OrchestratorDescriptor(orchestrator_id, "1", frozenset({"workflow"}))
        self.results = list(results)
        self.hook = hook
        self.calls = []
        self.cancelled = []

    def health(self):
        return HealthReport(HealthStatus.HEALTHY)

    def execute(self, request):
        self.calls.append(request.execution_id)
        if self.hook is not None:
            self.hook()
        status, usage = self.results.pop(0) if self.results else (ExecutionStatus.SUCCEEDED, None)
        return ExecutionResult(
            request.execution_id, self.descriptor.orchestrator_id, status, {"r": 1}, usage=usage
        )

    def cancel(self, execution_id):
        self.cancelled.append(execution_id)


def prefer_b(pools, now_epoch):
    return "B" if any(pool.orchestrator_id == "B" for pool in pools) else "A"


PASS = VerificationSpec((sys.executable, "-c", "pass"))
CONTEXT = AcceptanceContext("s", "st", "v", "p", frozenset({"execution_result"}))
BUDGET = AcceptanceBudget(10.0, 100, 60.0, 5)


def build(*runtimes, store=None, cost=1.0, selection_policy=None, normalizer=normalize_evidence):
    registry = OrchestratorRegistry()
    for runtime in runtimes:
        registry.register(runtime)
    names = [runtime.descriptor.orchestrator_id for runtime in runtimes]
    pools = tuple(
        OrchestratorPoolState(
            name, OrchestratorStatus.HEALTHY, frozenset({"workflow"}), quality=1 - index / 10, cost=cost
        )
        for index, name in enumerate(names)
    )
    operator = MissionOperator(
        registry=registry,
        store=store or InMemoryMissionStore(),
        pools=pools,
        normalizers=dict.fromkeys(names, normalizer),
        selection_policy=selection_policy,
    )
    return operator.configure_execution_handles(InMemoryExecutionHandleStore())


def run(operator, *, budget=BUDGET, require_human=False, **kwargs):
    kwargs.setdefault("verification", PASS)
    return operator.run(
        Mission("m", "o"),
        policy=evaluate_policy(policy_bundle_id="p", allowed=True, require_human=require_human),
        budget=budget,
        acceptance_context=CONTEXT,
        **kwargs,
    )


class SelectionTests(unittest.TestCase):
    def test_resume_uses_the_same_selection_policy_as_run(self):
        direct = run(build(Runtime("A"), Runtime("B"), selection_policy=prefer_b))
        operator = build(Runtime("A"), Runtime("B"), selection_policy=prefer_b)
        run(operator, require_human=True)
        operator.approve("m", approver_id="h")
        self.assertEqual((direct.executor_id, operator.resume("m").executor_id), ("B", "B"))


class VerificationTests(unittest.TestCase):
    def _verdict(self, *command, timeout_s=10.0):
        request = ExecutionRequest("e", Mission("m", "o"))
        execution = ExecutionResult("e", "A", ExecutionStatus.SUCCEEDED, {"r": 1})
        return CommandVerifier(VerificationSpec(command))(request, execution, timeout_s)

    def test_only_exit_code_zero_passes(self):
        self.assertTrue(self._verdict("{python}", "-c", "pass").passed)
        failed = self._verdict("{python}", "-c", "print('why'); raise SystemExit(3)")
        self.assertFalse(failed.passed)
        self.assertEqual(failed.reason, "verification_failed:exit_code=3: why")

    def test_missing_command_and_timeout_fail_closed(self):
        self.assertIn("verification_not_started", self._verdict("/no/such/command").reason)
        started = time.monotonic()
        verdict = self._verdict("{python}", "-c", "import time; time.sleep(30)", timeout_s=0.3)
        self.assertIn("verification_timeout", verdict.reason)
        self.assertLess(time.monotonic() - started, 10)

    def test_rejected_result_fails_over_to_another_executor(self):
        with tempfile.TemporaryDirectory() as root:
            marker = str(Path(root) / "seen")
            check = f"import os,sys; p={marker!r}; ok=os.path.exists(p); open(p,'w').close(); sys.exit(not ok)"
            outcome = run(
                build(Runtime("A"), Runtime("B")),
                verification=VerificationSpec((sys.executable, "-c", check)),
            )
        self.assertEqual(outcome.attempted_orchestrators, ("A", "B"))
        self.assertIs(outcome.state.status, MissionStatus.ACCEPTED)

    def test_verification_survives_approval_and_restart(self):
        with tempfile.TemporaryDirectory() as root:
            store = SQLiteMissionStore(Path(root) / "m.db")
            failing = VerificationSpec((sys.executable, "-c", "raise SystemExit(1)"), 5.0, root)
            run(build(Runtime("A"), store=store), require_human=True, verification=failing)
            resumed = build(Runtime("A"), store=SQLiteMissionStore(Path(root) / "m.db"))
            self.assertEqual(resumed.inspect("m").run_context.verification, failing)
            resumed.approve("m", approver_id="h")
            outcome = resumed.resume("m")
            self.assertIsNot(outcome.state.status, MissionStatus.ACCEPTED)
            self.assertIn("verification_failed:exit_code=1", outcome.state.attempts[0].reasons)


class BudgetTests(unittest.TestCase):
    def test_reported_usage_replaces_the_catalog_cost(self):
        usage = ExecutionUsage(tokens=40, money=2.5)
        outcome = run(build(Runtime("A", (ExecutionStatus.SUCCEEDED, usage))))
        self.assertEqual((outcome.budget.money_used, outcome.budget.tokens_used), (2.5, 40))

    def test_overrun_blocks_and_does_not_fail_over(self):
        for usage, name in ((ExecutionUsage(tokens=101), "tokens"), (ExecutionUsage(money=11.0), "money")):
            for status in (ExecutionStatus.SUCCEEDED, ExecutionStatus.FAILED):
                with self.subTest(name=name, status=status):
                    second = Runtime("B")
                    outcome = run(build(Runtime("A", (status, usage)), second))
                    self.assertIs(outcome.state.status, MissionStatus.BLOCKED)
                    self.assertIn(f"budget_exhausted:{name}", outcome.acceptance.reasons)
                    self.assertEqual(second.calls, [])

    def test_failed_attempts_are_charged(self):
        failed = (ExecutionStatus.FAILED, ExecutionUsage(tokens=30))
        passed = (ExecutionStatus.SUCCEEDED, ExecutionUsage(tokens=30))
        outcome = run(build(Runtime("A", failed), Runtime("B", passed)))
        self.assertEqual((outcome.budget.money_used, outcome.budget.tokens_used), (2.0, 60))

    def test_runtime_is_asked_to_cancel_at_the_wall_time_limit(self):
        runtime = Runtime("A", hook=lambda: time.sleep(0.4))
        outcome = run(build(runtime), budget=replace(BUDGET, wall_time_limit_s=0.1))
        self.assertEqual(runtime.cancelled, ["m-exec-1"])
        self.assertIn("budget_exhausted:wall_time", outcome.acceptance.reasons)


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        self.store = SQLiteMissionStore(Path(tempdir.name) / "m.db")

    def _crash(self, *runtimes):
        def normalizer(**kwargs):
            raise KeyboardInterrupt

        operator = build(*runtimes, store=self.store, normalizer=normalizer)
        with self.assertRaises(KeyboardInterrupt):
            run(operator)
        return operator

    def test_interrupted_mission_keeps_earlier_attempts_and_their_cost(self):
        operator = self._crash(Runtime("A", (ExecutionStatus.FAILED, None)), Runtime("B"))
        with self.assertRaises(MissionInterrupted):
            run(operator)
        record = operator.recover("m")
        self.assertIs(record.status, MissionStatus.WAITING_APPROVAL)
        self.assertEqual([item.execution_id for item in record.outcome.state.attempts], ["m-exec-1", "m-exec-2"])
        self.assertEqual(record.outcome.budget.money_used, 2.0)

    def test_cancel_ends_an_interrupted_mission(self):
        self.assertIs(self._crash(Runtime("A")).cancel("m").status, MissionStatus.CANCELLED)

    def test_live_and_finished_missions_are_not_recoverable(self):
        errors = []

        def recover_while_running():
            try:
                operator.recover("m")
            except MissionNotRecoverable as exc:
                errors.append(str(exc))

        operator = build(Runtime("A", hook=recover_while_running), store=self.store)
        run(operator)
        self.assertEqual(errors, ["mission is still running: m"])
        with self.assertRaises(MissionNotRecoverable):
            operator.recover("m")

    def test_late_owner_cannot_overwrite_a_recovered_resume(self):
        late = Runtime("A")
        operator = build(late, store=self.store)
        run(operator, require_human=True)
        operator.approve("m", approver_id="h")
        late.hook = lambda: operator.recover("m", stale_after_s=-1)
        with self.assertRaises(MissionRunLost):
            operator.resume("m")
        self.assertEqual(operator.inspect("m").approval_request.approval_id, "m:approval:2")

    def test_invalid_run_that_never_dispatched_leaves_no_trace(self):
        operator = build(Runtime("A"), store=self.store)
        with self.assertRaises(ValueError):
            run(operator, now_epoch=-1.0)
        self.assertIs(run(operator).state.status, MissionStatus.ACCEPTED)


if __name__ == "__main__":
    unittest.main()
