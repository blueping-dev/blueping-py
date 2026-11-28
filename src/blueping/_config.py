"""Where credentials come from, and the file where ``blueping login`` saves the key."""

import json
import os
from pathlib import Path
from typing import Any, Dict, Mapping, NamedTuple, Optional

DEFAULT_BASE_URL = "https://blueping.dev"


class Credentials(NamedTuple):
    api_key: Optional[str]
    base_url: str
    source: str
    """``"argument"``, ``"environment"``, ``"config"``, or ``"none"`` when no key was found."""


def config_path() -> Path:
    """``$XDG_CONFIG_HOME/blueping/config.json``, or ``~/.config/blueping/config.json``."""
    base = os.environ.get("XDG_CONFIG_HOME", "").strip()
    return (Path(base) if base else Path.home() / ".config") / "blueping" / "config.json"


def load_config() -> Dict[str, str]:
    """The saved settings, or an empty dict when there is no usable file."""
    try:
        data = json.loads(config_path().read_text(encoding="utf-8"))
    except (OSError, ValueError, RuntimeError, KeyError):
        # RuntimeError and KeyError: no home directory, as in some containers.
        return {}
    if not isinstance(data, dict):
        return {}
    return {key: value.strip() for key, value in data.items() if isinstance(value, str) and value.strip()}


def save_config(api_key: str, base_url: Optional[str] = None) -> Path:
    """Save the key in a file only the current user can read (mode 600)."""
    path = config_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    data = {"api_key": api_key}
    if base_url and base_url.rstrip("/") != DEFAULT_BASE_URL:
        data["base_url"] = base_url.rstrip("/")
    # Write a private temporary file, then swap it in, so a crash never leaves half a key.
    temporary = path.with_name(path.name + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        os.chmod(temporary, 0o600)  # a leftover temporary file may have looser permissions
        handle.write(json.dumps(data, indent=2) + "\n")
    os.replace(temporary, path)
    return path


def _pending_login_path() -> Path:
    return config_path().with_name("login.json")


def save_pending_login(state: Mapping[str, Any]) -> Path:
    """Keep a sign-in started with ``login --start`` for ``login --check``. Holds a secret: mode 600."""
    path = _pending_login_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        os.chmod(temporary, 0o600)
        handle.write(json.dumps(dict(state), indent=2) + "\n")
    os.replace(temporary, path)
    return path


def load_pending_login() -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(_pending_login_path().read_text(encoding="utf-8"))
    except (OSError, ValueError, RuntimeError, KeyError):
        return None
    if isinstance(data, dict) and isinstance(data.get("poll_token"), str) and isinstance(data.get("base_url"), str):
        return data
    return None


def delete_pending_login() -> None:
    try:
        _pending_login_path().unlink()
    except FileNotFoundError:
        pass


def delete_config() -> bool:
    try:
        config_path().unlink()
    except FileNotFoundError:
        return False
    return True


def resolve(api_key: Optional[str] = None, base_url: Optional[str] = None) -> Credentials:
    """Arguments win, then ``BLUEPING_API_KEY`` and ``BLUEPING_BASE_URL``, then the saved file.

    A base URL saved by ``blueping login`` only applies together with the key
    saved next to it, so a key from the environment never goes to a saved
    development server.
    """
    saved_base_url: Optional[str] = None
    if api_key and api_key.strip():
        api_key, source = api_key.strip(), "argument"
    elif os.environ.get("BLUEPING_API_KEY", "").strip():
        api_key, source = os.environ["BLUEPING_API_KEY"].strip(), "environment"
    else:
        saved = load_config()
        api_key = saved.get("api_key")
        saved_base_url = saved.get("base_url")
        source = "config" if api_key else "none"
    resolved_base_url = (
        (base_url or "").strip()
        or os.environ.get("BLUEPING_BASE_URL", "").strip()
        or saved_base_url
        or DEFAULT_BASE_URL
    )
    return Credentials(api_key or None, resolved_base_url, source)
