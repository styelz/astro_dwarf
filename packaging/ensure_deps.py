"""Tell start scripts whether the private venv still matches pyproject.toml.

Exit 0 if packages are present and importable. Exit 1 if pip install is needed.
Prints a short reason on stdout so the start script can show it.
"""
from __future__ import annotations

import json
import re
import sys
import tomllib
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PYPROJECT = ROOT / "pyproject.toml"
EXTRA = "device"


def _requirement_name(raw: str) -> str:
    text = raw.split("#", 1)[0].strip()
    if not text:
        return ""
    if " @ " in text:
        text = text.split(" @ ", 1)[0]
    return re.split(r"[\s<>=!~;\[]", text, maxsplit=1)[0].strip()


def git_commit_pin(requirement: str) -> str:
    """Commit at the end of a ``name @ git+...@commit`` requirement."""
    text = requirement.split("#", 1)[0].strip()
    if " @ " not in text:
        return ""
    url = text.split(" @ ", 1)[1].strip().strip("'\"")
    if not url.startswith("git+"):
        return ""
    tail = url.split("://", 1)[-1]
    if "@" not in tail:
        return ""
    return tail.rsplit("@", 1)[-1].split("#", 1)[0].strip()


def vcs_pin_gap(requirement: str, installed_commit: str) -> str:
    """A start-script reason when the installed checkout is not the pin."""
    pin = git_commit_pin(requirement)
    if not pin:
        return ""
    installed = str(installed_commit or "").strip()
    if installed == pin:
        return ""
    name = _requirement_name(requirement) or requirement
    have = installed[:12] if installed else "unknown"
    return f"{name} {have} (need {pin[:12]})"


def installed_vcs_commit(name: str) -> str:
    try:
        from importlib.metadata import distribution

        raw = distribution(name).read_text("direct_url.json") or ""
        data = json.loads(raw) if raw else {}
    except Exception:
        return ""
    info = data.get("vcs_info") if isinstance(data, dict) else None
    if not isinstance(info, dict):
        return ""
    return str(info.get("commit_id") or "").strip()


def _declared_requirements() -> list[str]:
    data = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    reqs = [str(item) for item in data.get("project", {}).get("dependencies", [])]
    extras = data.get("project", {}).get("optional-dependencies", {})
    reqs.extend(str(item) for item in extras.get(EXTRA, []))
    return [item.strip() for item in reqs if item and item.strip() and not item.strip().startswith("#")]


def _missing_packages() -> list[str]:
    try:
        from packaging.requirements import Requirement
    except ImportError:
        Requirement = None  # type: ignore[assignment]

    missing: list[str] = []
    for raw in _declared_requirements():
        if Requirement is not None:
            try:
                req = Requirement(raw)
                have = version(req.name)
                if req.specifier and have not in req.specifier:
                    missing.append(f"{req.name} {have} (need {req.specifier})")
                else:
                    pin_gap = vcs_pin_gap(raw, installed_vcs_commit(req.name))
                    if pin_gap:
                        missing.append(pin_gap)
                continue
            except PackageNotFoundError:
                missing.append(_requirement_name(raw) or raw)
                continue
            except Exception:
                pass
        name = _requirement_name(raw)
        if not name:
            continue
        try:
            version(name)
        except PackageNotFoundError:
            missing.append(name)
            continue
        pin_gap = vcs_pin_gap(raw, installed_vcs_commit(name))
        if pin_gap:
            missing.append(pin_gap)
    return missing


def rewrite_latin1_sources(root: Path) -> list[Path]:
    """Save SDK sources that are not UTF-8 as UTF-8.

    dwarf_python_api on multi_V3 ships a French comment in Latin-1.
    Python 3 only accepts UTF-8 source, so that file cannot be imported
    until it is rewritten. Valid UTF-8 files are left unchanged.
    """
    if not root.is_dir():
        return []
    rewritten: list[Path] = []
    for path in root.rglob("*.py"):
        try:
            data = path.read_bytes()
        except OSError:
            continue
        try:
            data.decode("utf-8")
            continue
        except UnicodeDecodeError:
            pass
        try:
            path.write_bytes(data.decode("latin-1").encode("utf-8"))
        except OSError:
            continue
        cache = path.parent / "__pycache__"
        if cache.is_dir():
            for stale in cache.glob(f"{path.stem}*.pyc"):
                try:
                    stale.unlink()
                except OSError:
                    pass
        rewritten.append(path)
    return rewritten


def _repair_sdk_source_encoding() -> None:
    try:
        from importlib.metadata import distribution

        root = Path(distribution("dwarf_python_api").locate_file("dwarf_python_api"))
    except Exception:
        return
    rewrite_latin1_sources(root)


def _smoke_ok() -> bool:
    from contextlib import redirect_stderr, redirect_stdout
    from io import StringIO

    try:
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            import PySide6  # noqa: F401
            from dwarf_python_api.lib.dwarf_utils import (  # noqa: F401
                perform_enter_astro_mode,
                perform_read_camera_params_http_v3,
            )
    except Exception:
        return False
    return sys.version_info >= (3, 11)


def main() -> int:
    if not PYPROJECT.is_file():
        print("pyproject.toml is missing")
        return 1
    if sys.version_info < (3, 11):
        print("Python 3.11 or newer is required")
        return 1
    try:
        missing = _missing_packages()
    except Exception as exc:
        print(f"Could not read package list: {exc}")
        return 1
    if missing:
        print("Need " + ", ".join(missing))
        return 1
    _repair_sdk_source_encoding()
    if not _smoke_ok():
        print("Installed packages are incomplete or cannot be imported")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
