"""Real ``metao`` processes: verification, budget and crash recovery."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest


PLUGIN = '''
import os, time
from metao.core import (ExecutionResult, ExecutionStatus, HealthReport, HealthStatus,
                        OrchestratorDescriptor)
from metao.adapters.langgraph import LangGraphOrchestratorAdapter, normalize_evidence
from metao.runtime_factory import RuntimePlugin

class Graph:
    def invoke(self, *args, **kwargs):
        with open("calls.txt", "a") as stream:
            stream.write("call\\n")
        time.sleep(float(os.environ.get("RUNTIME_SLEEP", "0")))
        return {"tests_passed": os.environ.get("RUNTIME_PASSED") == "1"}

def create_plugin():
    return RuntimePlugin(LangGraphOrchestratorAdapter(Graph(), orchestrator_id="fake"), normalize_evidence)
'''

CHECK = "import json,sys; sys.exit(0 if json.load(sys.stdin)['output']['tests_passed'] else 1)"


class OperatorCliTests(unittest.TestCase):
    def setUp(self) -> None:
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        self.root = Path(tempdir.name)
        (self.root / "issue_782_plugin.py").write_text(PLUGIN, encoding="utf-8")
        self.env = {
            **os.environ,
            "PYTHONPATH": os.pathsep.join([str(self.root), *filter(None, sys.path)]),
            "METAO_OPERATOR_FACTORY": "metao.runtime_factory:create_operator",
            "METAO_RUNTIME_CATALOG": str(self.root / "catalog.json"),
            "METAO_RUNTIME_CONTROL_DB": str(self.root / "control.db"),
            "RUNTIME_PASSED": "1",
        }
        self._catalog(cost=0.5)

    def _catalog(self, *, cost: float) -> None:
        entry = {
            "factory": "issue_782_plugin:create_plugin", "cost": cost, "latency_ms": 1.0,
            "success_rate": 1.0, "quality": 1.0, "reliability": 1.0, "trust_profile": "test",
        }
        (self.root / "catalog.json").write_text(json.dumps({"runtimes": [entry]}), encoding="utf-8")

    def _mission(self, **overrides) -> str:
        spec = {
            "mission": {"mission_id": "m", "objective": "fix it", "required_capabilities": ["workflow"]},
            "policy": {"policy_bundle_id": "p", "allowed": True},
            "budget": {"money_limit": 2.0, "token_limit": 100, "wall_time_limit_s": 60,
                       "verifier_attempt_limit": 3},
            "verification": {"command": ["{python}", "-c", CHECK]},
            "acceptance_context": {
                "subject_id": "s", "subject_state_id": "st", "verification_context_id": "v",
                "policy_bundle_id": "p", "required_obligations": ["execution_result"],
            },
            "max_attempts": 1,
        }
        for key, value in overrides.items():
            if value is None:
                spec.pop(key)
            else:
                spec[key] = {**spec[key], **value}
        path = self.root / "mission.json"
        path.write_text(json.dumps(spec), encoding="utf-8")
        return str(path)

    def _command(self, *args: str) -> list[str]:
        return [sys.executable, "-m", "metao.entrypoint", "--db", str(self.root / "m.db"), *args]

    def _metao(self, *args: str, code: int = 0, **env: str) -> dict:
        done = subprocess.run(
            self._command(*args), cwd=self.root, env={**self.env, **env},
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        return json.loads(done.stdout if code == 0 else done.stderr)

    def _calls(self) -> int:
        path = self.root / "calls.txt"
        return len(path.read_text().splitlines()) if path.exists() else 0

    def _kill_during_run(self) -> None:
        """SIGKILL the real process while the runtime is executing."""

        process = subprocess.Popen(
            self._command("run", self._mission()), cwd=self.root,
            env={**self.env, "RUNTIME_SLEEP": "60"},
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        deadline = time.monotonic() + 30
        while self._calls() == 0:
            self.assertLess(time.monotonic(), deadline, "runtime was never dispatched")
            time.sleep(0.05)
        process.kill()
        process.wait()

    def test_result_that_fails_verification_is_not_accepted(self) -> None:
        self._metao("run", self._mission(), RUNTIME_PASSED="0")
        record = self._metao("inspect", "m")
        self.assertEqual(record["execution"]["status"], "SUCCEEDED")
        self.assertEqual(record["status"], "BLOCKED")
        self.assertIn("failed_obligation:execution_result", record["acceptance"]["reasons"])

    def test_verified_result_is_accepted_and_charged(self) -> None:
        self._metao("run", self._mission())
        record = self._metao("inspect", "m")
        self.assertEqual(record["status"], "ACCEPTED")
        self.assertEqual(record["budget"]["money_used"], 0.5)
        self.assertGreater(record["budget"]["wall_time_used_s"], 0)

    def test_mission_without_verification_is_rejected_before_dispatch(self) -> None:
        error = self._metao("run", self._mission(verification=None), code=2)
        self.assertIn("verification is required", error["message"])
        self.assertEqual(self._calls(), 0)

    def test_runtime_dearer_than_the_budget_is_never_dispatched(self) -> None:
        self._catalog(cost=50.0)
        self._metao("run", self._mission())
        record = self._metao("inspect", "m")
        self.assertEqual(record["acceptance"]["reasons"], ["budget_exhausted:money"])
        self.assertEqual(self._calls(), 0)

    def test_wall_time_overrun_blocks_the_mission(self) -> None:
        self._metao("run", self._mission(budget={"wall_time_limit_s": 0.1}), RUNTIME_SLEEP="0.5")
        record = self._metao("inspect", "m")
        self.assertEqual(record["status"], "BLOCKED")
        self.assertIn("budget_exhausted:wall_time", record["acceptance"]["reasons"])

    def test_killed_mission_is_recovered_only_through_approval(self) -> None:
        self._kill_during_run()
        # A fresh heartbeat means the owner may be alive, so recovery must refuse.
        refused = self._metao("recover", "m", code=2)
        self.assertEqual(refused["error"], "MissionNotRecoverable")

        self._metao("run", self._mission(), code=2)
        kinds = [event["kind"] for event in self._metao("events", "m")]
        self.assertEqual(kinds.count("MISSION_CREATED"), 1)

        recovered = self._metao("recover", "m", "--stale-after-s", "0")
        self.assertEqual(recovered["status"], "WAITING_APPROVAL")
        self.assertEqual(self._calls(), 1)
        self._metao("resume", "m", code=2)

        self._metao("approve", "m", "--approver", "human")
        self._metao("resume", "m")
        record = self._metao("inspect", "m")
        self.assertEqual(record["status"], "ACCEPTED")
        self.assertEqual(self._calls(), 2)
        self.assertEqual(
            [(item["execution_id"], item["acceptance_decision"]) for item in record["attempts"]],
            [("m-exec-1", "BLOCK"), ("m-exec-2", "ACCEPT")],
        )
        # Both attempts are paid for: a crash does not refund the budget.
        self.assertEqual(record["budget"]["money_used"], 1.0)

    def test_killed_mission_can_be_ended(self) -> None:
        self._kill_during_run()
        self._metao("recover", "m", "--stale-after-s", "0")
        self.assertEqual(self._metao("cancel", "m")["status"], "CANCELLED")
        self.assertEqual(self._calls(), 1)


if __name__ == "__main__":
    unittest.main()
