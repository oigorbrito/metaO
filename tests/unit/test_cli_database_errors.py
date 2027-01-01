from __future__ import annotations

from io import StringIO
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from metao.entrypoint import main


class CliDatabaseErrorTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        control = {"METAO_RUNTIME_CONTROL_DB": str(self.root / "control.db")}
        patcher = patch.dict("os.environ", control)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _error(self, *args: str) -> dict:
        stdout, stderr = StringIO(), StringIO()
        code = main(["--db", str(self.root / "metao.db"), *args], stdout=stdout, stderr=stderr)
        self.assertEqual(code, 2)
        self.assertEqual(stdout.getvalue(), "")
        return json.loads(stderr.getvalue())

    def _lock(self, name: str) -> None:
        connection = sqlite3.connect(self.root / name, isolation_level=None)
        self.addCleanup(connection.close)
        connection.execute("BEGIN EXCLUSIVE")
        # Same failure as a real wait, without the five seconds.
        connect = sqlite3.connect
        patcher = patch("sqlite3.connect", lambda path, **_: connect(path, timeout=0.0))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_mission_command_reports_a_busy_database(self) -> None:
        self._lock("metao.db")
        error = self._error("list")
        self.assertEqual(error["error"], "DatabaseBusy")
        self.assertIn("try again", error["message"])

    def test_runtime_command_reports_a_busy_database(self) -> None:
        self._lock("control.db")
        error = self._error("runtime-quarantine", "x", "--reason", "r", "--actor", "a", "--now-epoch", "1")
        self.assertEqual(error["error"], "DatabaseBusy")

    def test_file_that_is_not_a_database_is_not_reported_as_busy(self) -> None:
        (self.root / "metao.db").write_text("this is a text file, not a SQLite database\n" * 20)
        error = self._error("list")
        self.assertEqual(error["error"], "DatabaseError")
        self.assertIn("not a database", error["message"])


if __name__ == "__main__":
    unittest.main()
