"""Whether a dispatch may pass pi's --auto-approve flag.

The flag is registered by the pi-permission-system extension, not by pi itself:
`pi --no-extensions --auto-approve` exits with "Unknown option". Passing it
unconditionally therefore couples every dispatch to an extension the agent dir
may not carry, so the caller asks this module first.
"""

from __future__ import annotations

import json
import os

AUTO_APPROVE_FLAG = "--auto-approve"
EXTENSION_NAME = "pi-permission-system"

# Distinguishes "could not read" from "read and found nothing": only the first
# may fail toward the flag.
_UNREADABLE = object()


def permission_flags(agent_dir: str | None) -> list[str]:
    """Return ["--auto-approve"] when this agent dir installs and enables the extension.

    Unreadable settings fail TOWARD the flag: a wrong flag makes pi die at once
    (the launch poll reports it), while a missing flag with the extension
    present stalls the worker on a permission ask nobody answers.
    """
    base = agent_dir or _default_agent_dir()
    if not _extension_installed(base):
        return []
    if _extension_disabled(base):
        return []
    return [AUTO_APPROVE_FLAG]


def _extension_installed(base: str) -> bool:
    """Readable settings list the extension; unreadable settings count as installed."""
    settings = _read_json(os.path.join(base, "settings.json"))
    if settings is _UNREADABLE:
        return True
    if not isinstance(settings, dict):
        return False
    packages = settings.get("packages")
    if not isinstance(packages, list):
        return False
    return any(_names_extension(package) for package in packages)


def _names_extension(package: object) -> bool:
    """Match on the extension name alone: the registry prefix stays free."""
    return isinstance(package, str) and package.endswith(EXTENSION_NAME)


def _extension_disabled(base: str) -> bool:
    """True only when the master switch reads as off; unreadable config stays enabled."""
    config = _read_json(os.path.join(base, "extensions", EXTENSION_NAME, "config.json"))
    return isinstance(config, dict) and config.get("enabled") is False


def _default_agent_dir() -> str:
    """pi's own default agent dir, resolved now rather than at import."""
    return os.path.join(os.path.expanduser("~"), ".pi", "agent")


def _read_json(path: str) -> object:
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return _UNREADABLE
