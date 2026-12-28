"""Exercise Windows Credential Manager with one temporary, synthetic entry."""

from __future__ import annotations

import sys
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.core import credentials  # noqa: E402


def main() -> None:
    target = f"ARH/verification/{uuid4()}"
    value = "arh-synthetic-verification-value"
    if credentials.read(target) is not None:
        raise AssertionError("Temporary credential name is already used")
    try:
        credentials.write(target, value)
        assert credentials.read(target) == value
        credentials.write(target, value + "-rotated")
        assert credentials.read(target) == value + "-rotated"
    finally:
        credentials.delete(target)
    credentials.delete(target)
    assert credentials.read(target) is None
    print("Windows credential round trip passed")


if __name__ == "__main__":
    try:
        main()
    except credentials.CredentialError as exc:
        print(f"Windows credential round trip blocked: {exc.message} {exc.details}")
        raise SystemExit(1) from None
