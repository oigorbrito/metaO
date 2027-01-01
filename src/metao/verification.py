"""Independent mission verification.

An executor only claims that work is done. The verifier runs a command that the
mission author declared, outside the executor, and trusts its exit code: the
same idea as the SWE-bench harness, which grades a patch by running the
repository's tests instead of reading the agent's answer.
"""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
from math import isfinite
import os
import signal
import subprocess
import sys
import tempfile
from typing import Callable

from .core import ExecutionRequest, ExecutionResult


COMMAND_VERIFIER_ID = "metao-command-verifier"
PYTHON_TOKEN = "{python}"
_DETAIL_LIMIT = 300


@dataclass(frozen=True)
class VerificationSpec:
    """Command that decides whether a mission result is acceptable."""

    command: tuple[str, ...]
    timeout_s: float = 300.0
    cwd: str | None = None

    def __post_init__(self) -> None:
        if not self.command or any(not isinstance(item, str) or not item for item in self.command):
            raise ValueError("verification command must be a non-empty list of strings")
        if not isfinite(self.timeout_s) or self.timeout_s <= 0:
            raise ValueError("verification timeout_s must be positive and finite")


@dataclass(frozen=True)
class VerificationVerdict:
    passed: bool
    verifier_id: str
    provenance_root: str
    payload_digest: str
    reason: str = ""


# Called as verifier(request, execution, timeout_s). timeout_s is the wall time
# the mission budget still allows.
MissionVerifier = Callable[[ExecutionRequest, ExecutionResult, float], VerificationVerdict]


def _stop_process_tree(process: subprocess.Popen) -> None:
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    else:
        process.kill()
    process.wait()


class CommandVerifier:
    """Run the declared command; exit code 0 is the only passing result.

    The command receives the mission and the executor output as JSON on stdin.
    ``{python}`` expands to the running interpreter. No shell is involved.
    """

    def __init__(self, spec: VerificationSpec) -> None:
        self._spec = spec

    def __call__(
        self,
        request: ExecutionRequest,
        execution: ExecutionResult,
        timeout_s: float,
    ) -> VerificationVerdict:
        payload = json.dumps(
            {
                "mission_id": request.mission.mission_id,
                "objective": request.mission.objective,
                "execution_id": execution.execution_id,
                "orchestrator_id": execution.orchestrator_id,
                "output": dict(execution.output),
            },
            sort_keys=True,
            default=str,
        ).encode()
        command = [sys.executable if item == PYTHON_TOKEN else item for item in self._spec.command]
        limit = min(self._spec.timeout_s, timeout_s)

        # Files instead of pipes: a grandchild that keeps a pipe open must not
        # be able to hold the verifier past its timeout.
        with tempfile.TemporaryFile() as stdin, tempfile.TemporaryFile() as log:
            stdin.write(payload)
            stdin.seek(0)
            try:
                process = subprocess.Popen(
                    command,
                    stdin=stdin,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    cwd=self._spec.cwd,
                    start_new_session=os.name == "posix",
                )
            except OSError as exc:
                return self._verdict(execution, payload, b"", f"verification_not_started:{exc}")
            try:
                exit_code = process.wait(timeout=limit)
                reason = "" if exit_code == 0 else f"verification_failed:exit_code={exit_code}"
            except subprocess.TimeoutExpired:
                reason = f"verification_timeout:{limit:g}s"
            finally:
                _stop_process_tree(process)
            log.seek(0)
            output = log.read()
        return self._verdict(execution, payload, output, reason)

    def _verdict(
        self,
        execution: ExecutionResult,
        payload: bytes,
        output: bytes,
        reason: str,
    ) -> VerificationVerdict:
        digest = sha256()
        for part in (json.dumps(self._spec.command).encode(), payload, output, reason.encode()):
            digest.update(sha256(part).digest())
        detail = output.decode(errors="replace").strip()[-_DETAIL_LIMIT:]
        return VerificationVerdict(
            passed=not reason,
            verifier_id=COMMAND_VERIFIER_ID,
            provenance_root=f"command-verifier:{execution.execution_id}",
            payload_digest=digest.hexdigest(),
            reason=f"{reason}: {detail}" if reason and detail else reason,
        )


__all__ = [
    "COMMAND_VERIFIER_ID",
    "VerificationSpec",
    "VerificationVerdict",
    "MissionVerifier",
    "CommandVerifier",
]
