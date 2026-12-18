"""Local-only account login configuration loader.

Only reads the five ordinary-user login keys below from the process
environment and the optional ``runtime/auth.env`` file (environment wins).
It never reads ``runtime/cloudflare.env``, never logs values, and returns a
plain dict for server-side use only.  Keep this module server-side; do not
serialize its result into responses sent to the browser.
"""
from __future__ import annotations

import os
import re
import stat
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ENV_FILE = ROOT / "runtime" / "auth.env"
AUTH_KEYS = (
    "RESEND_API_KEY",
    "AUTH_EMAIL_FROM",
    "GITHUB_CLIENT_ID",
    "GITHUB_CLIENT_SECRET",
    "AUTH_ORIGIN",
)
KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
CONFIG_ERROR_MESSAGE = "登录配置不可用"


class AccountConfigError(RuntimeError):
    """Fail-closed account config error; message never includes path or values.

    Callers should map this error to HTTP 503 without exposing details.
    """


def _fail() -> "AccountConfigError":
    return AccountConfigError(CONFIG_ERROR_MESSAGE)


def _strip_quotes(raw: str, strict: bool = False) -> str:
    value = raw.strip()
    if value[:1] in ("'", '"') or value[-1:] in ("'", '"'):
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        elif strict:
            raise _fail() from None
    return value.strip()


def _read_optional_env_file(path: Path) -> dict[str, str]:
    """Only absent regular file is unconfigured; all other failures fail closed."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return {}
    except OSError:
        raise _fail() from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise _fail() from None
    try:
        raw_bytes = path.read_bytes()
    except FileNotFoundError:
        return {}
    except OSError:
        raise _fail() from None
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeError:
        raise _fail() from None

    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("export "):
            line = line[7:].strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise _fail() from None
        key, value = line.split("=", 1)
        key = key.strip()
        if not KEY_RE.fullmatch(key) or key in values:
            raise _fail() from None
        if key in AUTH_KEYS:
            values[key] = _strip_quotes(value, strict=True)
    return values


def auth_config(env_file: Path | str | None = None, environ=None) -> dict[str, str]:
    """Return only the five account login keys; environment values take priority."""
    path = Path(env_file) if env_file is not None else DEFAULT_ENV_FILE
    source = os.environ if environ is None else environ
    values = _read_optional_env_file(path)
    result: dict[str, str] = {}
    for key in AUTH_KEYS:
        env_value = source.get(key) if source is not None else None
        if isinstance(env_value, str) and env_value.strip():
            result[key] = _strip_quotes(env_value)
        else:
            result[key] = values.get(key, "")
    return result
