"""Verification command of the quickstart mission.

It checks the recorded output against the mission objective instead of trusting
that the runtime reported success.
"""

from __future__ import annotations

import json
import sys


def main() -> int:
    mission = json.load(sys.stdin)
    expected = f"quickstart:{mission['objective']}"
    actual = mission["output"].get("result")
    if actual == expected:
        return 0
    print(f"expected {expected!r}, got {actual!r}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
