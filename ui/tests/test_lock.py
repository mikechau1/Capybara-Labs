"""The UI image installs exactly the packages in requirements-lock.txt (card M5-03, "all
dependency versions pinned"), and pyproject.toml agrees with it."""

import re
import tomllib
from pathlib import Path

UI = Path(__file__).resolve().parents[1]


def _lock() -> dict[str, str]:
    pins = {}
    for line in (UI / "requirements-lock.txt").read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.startswith("#"):
            name, sep, version = line.partition("==")
            assert sep, f"not an exact pin: {line}"
            assert re.fullmatch(r"[0-9][0-9A-Za-z.+!-]*", version), f"not a version: {line}"
            pins[_normal(name)] = version
    return pins


def _normal(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def test_every_dependency_is_in_the_lock_at_its_pinned_version():
    lock = _lock()
    project = tomllib.loads((UI / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    for requirement in project["dependencies"]:
        requirement = requirement.split(";")[0].strip()
        name, sep, version = requirement.partition("==")
        assert sep, f"not an exact pin in pyproject.toml: {requirement}"
        name = _normal(name.split("[")[0])
        assert name in lock, f"{name} is not in requirements-lock.txt"
        assert lock[name] == version, f"{name}: pyproject {version}, lock {lock[name]}"


def test_the_lock_holds_what_the_auth_extra_brings():
    """streamlit[auth] needs Authlib for st.login; a lock made without the extra would build an
    image whose login fails at run time."""
    assert "authlib" in _lock()


def test_the_lock_holds_no_test_tools():
    """The lock is the image's contents; pytest and ruff come from the dev extra only."""
    assert not {"pytest", "ruff"} & set(_lock())


def test_the_image_installs_the_lock_and_nothing_else():
    dockerfile = (UI / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY requirements-lock.txt ." in dockerfile
    install = r"RUN pip install --no-cache-dir --no-deps -r requirements-lock\.txt"
    assert re.search(install, dockerfile), "the image must install the lock with --no-deps"
    assert re.search(r"requirements-lock\.txt \\\n\s+&& pip check", dockerfile), "then pip check"
    # Installing the project itself would let pip resolve dependencies again, unpinned.
    assert not re.search(r"pip install[^\n]*\s\.(\s|$)", dockerfile)
