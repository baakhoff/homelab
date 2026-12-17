"""The running interpreter holds exactly the pinned packages (requirements*.txt)."""
import re
import sys
from importlib import metadata
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PIN = re.compile(r"([A-Za-z0-9_.-]+)(?:\[[a-z,]+\])?==([^\s;#]+)")


def pins(name):
    lines = [ln.strip() for ln in (ROOT / name).read_text().splitlines()]
    lines = [ln for ln in lines if ln and not ln.startswith("#")]
    assert all(PIN.fullmatch(ln) for ln in lines), "every requirement is one exact pin"
    return dict(PIN.fullmatch(ln).groups() for ln in lines)


def test_python_is_3_13():
    assert sys.version_info[:2] == (3, 13)


@pytest.mark.parametrize("name", ["requirements.txt", "requirements-test.txt"])
def test_installed_versions_match_the_pins(name):
    for package, version in pins(name).items():
        assert metadata.version(package) == version, package


def test_the_contract_pins_hold():
    runtime = pins("requirements.txt")
    assert runtime["httpx"] == "0.28.1"
    assert runtime["psycopg"].startswith("3.") and runtime["psycopg-binary"] == runtime["psycopg"]
    assert {"fastapi", "uvicorn", "starlette", "pydantic"} <= runtime.keys()
    assert "pytest" not in runtime
