"""Framework-neutral mission record storage boundary.

The port is the product boundary; in-memory, SQLite or another durable backend
can replace one another without changing control-plane or orchestrator contracts.
Mission records may also carry the framework-neutral run/approval context needed
for a truthful approval resume after process restart.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from threading import Lock
from typing import Protocol, runtime_checkable

from .acceptance import AcceptanceContext
from .control_plane import MissionAttempt, MissionOutcome, MissionStatus
from .core import Mission
from .governance import AcceptanceBudget, ApprovalRecord, ApprovalRequest, PolicyDecision
from .verification import VerificationSpec


class MissionAlreadyExists(RuntimeError):
    """Raised when a mission id is created more than once."""


class MissionInterrupted(MissionAlreadyExists):
    """Raised when a mission id belongs to a run whose process died."""

    def __str__(self) -> str:
        return f"mission {self.args[0]} was interrupted; run: metao recover {self.args[0]}"


class MissionNotFound(KeyError):
    """Raised when a mission record does not exist."""

    def __str__(self) -> str:
        return f"mission not found: {self.args[0]}" if self.args else "mission not found"


@dataclass(frozen=True)
class MissionRunContext:
    policy: PolicyDecision
    budget: AcceptanceBudget
    acceptance_context: AcceptanceContext
    execution_id_prefix: str
    max_attempts: int = 2
    verification: VerificationSpec | None = None

    def __post_init__(self) -> None:
        if not self.execution_id_prefix:
            raise ValueError("mission run context requires execution_id_prefix")
        if self.max_attempts < 1:
            raise ValueError("mission run context max_attempts must be at least 1")


@dataclass(frozen=True)
class MissionRecord:
    mission: Mission
    outcome: MissionOutcome
    revision: int = 1
    run_context: MissionRunContext | None = None
    approval_request: ApprovalRequest | None = None
    approval_record: ApprovalRecord | None = None

    def __post_init__(self) -> None:
        if self.mission.mission_id != self.outcome.mission_id:
            raise ValueError("mission record ids must match")
        if self.outcome.state is None:
            raise ValueError("mission record requires an auditable mission state")
        if self.revision < 1:
            raise ValueError("mission record revision must be positive")
        if self.approval_request is not None and self.approval_request.mission_id != self.mission.mission_id:
            raise ValueError("approval request mission id mismatch")
        if self.approval_record is not None:
            if self.approval_request is None:
                raise ValueError("approval record requires approval request")
            request = self.approval_request
            record = self.approval_record
            bindings = (
                request.approval_id == record.approval_id,
                request.mission_id == record.mission_id,
                request.execution_id == record.execution_id,
                request.subject_state_id == record.subject_state_id,
                request.policy_bundle_id == record.policy_bundle_id,
            )
            if not all(bindings):
                raise ValueError("approval record bindings do not match request")

    @property
    def mission_id(self) -> str:
        return self.mission.mission_id

    @property
    def status(self) -> MissionStatus:
        assert self.outcome.state is not None
        return self.outcome.state.status


@dataclass(frozen=True)
class MissionRunIntent:
    """Durable proof that a process started running a mission.

    It exists from before the first dispatch until the outcome is stored, so an
    intent without a living owner means the run was interrupted.
    """

    mission: Mission
    run_context: MissionRunContext
    owner_id: str
    budget: AcceptanceBudget
    attempts: tuple[MissionAttempt, ...] = ()
    heartbeat_at_epoch: float = 0.0
    released: bool = False

    @property
    def mission_id(self) -> str:
        return self.mission.mission_id

    def is_interrupted(self, *, now_epoch: float, stale_after_s: float) -> bool:
        return self.released or now_epoch - self.heartbeat_at_epoch > stale_after_s


@runtime_checkable
class MissionStorePort(Protocol):
    def contains(self, mission_id: str) -> bool: ...
    def create(self, record: MissionRecord) -> None: ...
    def get(self, mission_id: str) -> MissionRecord: ...
    def replace(self, record: MissionRecord) -> MissionRecord: ...
    def list(self) -> tuple[MissionRecord, ...]: ...

    # Run intents. ``create`` and ``replace`` also remove the mission's intent,
    # in the same transaction as the outcome.
    def begin_run(self, intent: MissionRunIntent) -> None: ...
    def get_run_intent(self, mission_id: str) -> MissionRunIntent | None: ...
    def update_run_intent(self, intent: MissionRunIntent) -> bool: ...
    def heartbeat_run(self, mission_id: str, owner_id: str, *, now_epoch: float) -> bool: ...
    def discard_run(self, mission_id: str, owner_id: str) -> None: ...


class InMemoryMissionStore:
    """Deterministic process-local MissionStorePort implementation."""

    def __init__(self) -> None:
        self._records: dict[str, MissionRecord] = {}
        self._intents: dict[str, MissionRunIntent] = {}
        self._intents_lock = Lock()

    def contains(self, mission_id: str) -> bool:
        return mission_id in self._records

    def create(self, record: MissionRecord) -> None:
        if record.mission_id in self._records:
            raise MissionAlreadyExists(record.mission_id)
        self._records[record.mission_id] = record
        self._intents.pop(record.mission_id, None)

    def get(self, mission_id: str) -> MissionRecord:
        try:
            return self._records[mission_id]
        except KeyError as exc:
            raise MissionNotFound(mission_id) from exc

    def replace(self, record: MissionRecord) -> MissionRecord:
        current = self.get(record.mission_id)
        updated = replace(record, revision=current.revision + 1)
        self._records[record.mission_id] = updated
        self._intents.pop(record.mission_id, None)
        return updated

    def list(self) -> tuple[MissionRecord, ...]:
        return tuple(self._records[key] for key in sorted(self._records))

    def begin_run(self, intent: MissionRunIntent) -> None:
        with self._intents_lock:
            if intent.mission_id in self._intents:
                raise MissionAlreadyExists(intent.mission_id)
            self._intents[intent.mission_id] = intent

    def get_run_intent(self, mission_id: str) -> MissionRunIntent | None:
        return self._intents.get(mission_id)

    def update_run_intent(self, intent: MissionRunIntent) -> bool:
        with self._intents_lock:
            current = self._intents.get(intent.mission_id)
            if current is None or current.owner_id != intent.owner_id:
                return False
            self._intents[intent.mission_id] = intent
            return True

    def heartbeat_run(self, mission_id: str, owner_id: str, *, now_epoch: float) -> bool:
        with self._intents_lock:
            current = self._intents.get(mission_id)
            if current is None or current.owner_id != owner_id:
                return False
            self._intents[mission_id] = replace(current, heartbeat_at_epoch=now_epoch)
            return True

    def discard_run(self, mission_id: str, owner_id: str) -> None:
        with self._intents_lock:
            current = self._intents.get(mission_id)
            if current is not None and current.owner_id == owner_id:
                del self._intents[mission_id]


__all__ = [
    "MissionAlreadyExists",
    "MissionInterrupted",
    "MissionNotFound",
    "MissionRunContext",
    "MissionRunIntent",
    "MissionRecord",
    "MissionStorePort",
    "InMemoryMissionStore",
]
