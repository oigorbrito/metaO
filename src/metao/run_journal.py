"""Detect mission runs whose process died.

A run intent is stored before the first dispatch and refreshed by a heartbeat
while the process lives. An intent that stops being refreshed marks the run as
interrupted. Nothing here re-executes work: the interrupted attempt may already
have caused external effects, so recovery always goes through human approval.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from threading import Event, Lock, Thread
from time import time
from typing import Iterator
from uuid import uuid4

from .control_plane import MissionAttempt
from .core import Mission
from .governance import AcceptanceBudget
from .mission_store import (
    MissionAlreadyExists,
    MissionInterrupted,
    MissionRunContext,
    MissionRunIntent,
    MissionStorePort,
)


HEARTBEAT_INTERVAL_S = 2.0
DEFAULT_STALE_AFTER_S = 15.0


class MissionRunLost(RuntimeError):
    """Raised when another process recovered the mission while this one ran."""

    def __str__(self) -> str:
        return f"mission run ownership lost: {self.args[0]}"


class ActiveRun:
    def __init__(self, store: MissionStorePort, intent: MissionRunIntent) -> None:
        self._store = store
        self._intent = intent
        self._lock = Lock()
        self.dispatched = False

    def attempt_started(self) -> None:
        self.dispatched = True

    def progress(self, attempts: tuple[MissionAttempt, ...], budget: AcceptanceBudget) -> None:
        self._update(attempts=attempts, budget=budget)

    def release(self) -> None:
        self._update(released=True)

    def heartbeat(self) -> bool:
        intent = self._intent
        return self._store.heartbeat_run(intent.mission_id, intent.owner_id, now_epoch=time())

    def assert_owner(self) -> None:
        if not self.heartbeat():
            raise MissionRunLost(self._intent.mission_id)

    def discard(self) -> None:
        self._store.discard_run(self._intent.mission_id, self._intent.owner_id)

    def _update(self, **changes: object) -> None:
        with self._lock:
            self._intent = replace(self._intent, heartbeat_at_epoch=time(), **changes)
            if not self._store.update_run_intent(self._intent):
                raise MissionRunLost(self._intent.mission_id)


class RunJournal:
    def __init__(self, store: MissionStorePort, *, stale_after_s: float = DEFAULT_STALE_AFTER_S) -> None:
        self._store = store
        self._stale_after_s = stale_after_s

    def interrupted(
        self, mission_id: str, *, stale_after_s: float | None = None
    ) -> MissionRunIntent | None:
        intent = self._store.get_run_intent(mission_id)
        limit = self._stale_after_s if stale_after_s is None else stale_after_s
        if intent is None or not intent.is_interrupted(now_epoch=time(), stale_after_s=limit):
            return None
        return intent

    def assert_startable(self, mission_id: str) -> None:
        if self._store.get_run_intent(mission_id) is None:
            return
        if self.interrupted(mission_id) is not None:
            raise MissionInterrupted(mission_id)
        raise MissionAlreadyExists(mission_id)

    @contextmanager
    def track(
        self,
        mission: Mission,
        run_context: MissionRunContext,
        budget: AcceptanceBudget,
    ) -> Iterator[ActiveRun]:
        """Keep the intent alive; storing the outcome is what removes it."""

        self.assert_startable(mission.mission_id)
        intent = MissionRunIntent(
            mission, run_context, uuid4().hex, budget, heartbeat_at_epoch=time()
        )
        self._store.begin_run(intent)
        run = ActiveRun(self._store, intent)
        stop = Event()

        def beat() -> None:
            while not stop.wait(HEARTBEAT_INTERVAL_S):
                try:
                    if not run.heartbeat():
                        return
                except Exception:
                    continue  # a busy database must not end the heartbeat

        thread = Thread(target=beat, name=f"metao-heartbeat-{mission.mission_id}", daemon=True)
        thread.start()
        try:
            yield run
        except BaseException:
            try:
                if run.dispatched:
                    run.release()
                else:
                    run.discard()
            except Exception:
                pass  # keep the original error; a stale heartbeat still reveals the run
            raise
        finally:
            stop.set()
            thread.join(timeout=1.0)


__all__ = ["DEFAULT_STALE_AFTER_S", "ActiveRun", "MissionRunLost", "RunJournal"]
