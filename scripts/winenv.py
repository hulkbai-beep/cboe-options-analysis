"""
Settings that a process does not find in its environment: variables saved with `setx` on Windows, and the key file of
the claude.ai package.

load_user_env() fills the missing MARKETDATA_TOKEN, FMP_*, MASSIVE_* and OA_* variables and SSL_CERT_FILE from the
registry (HKCU\\Environment, then the machine environment written by `setx /M`), then a missing token or key from
api_keys.txt. ui/server.py, scripts/analyze.py, scripts/snapshot.py and the data clients' own command lines call it at
start-up, so a terminal or a scheduled task that predates `setx` still sees the values. The registry part does nothing
on macOS and Linux.

api_keys.txt lies in the skill folder of the package that `package_skill.py --with-keys` builds: claude.ai and the
phone app give a skill no environment variables. Each line is NAME=value with a name of KEY_NAMES; anything else is
ignored. The values are never printed.
"""
from __future__ import annotations

import os
from pathlib import Path

import config as C

ENV_NAMES = ("MARKETDATA_TOKEN", "MARKETDATA", "FMP_API_KEY", "FMP_BASE_URL", "FMP_PATH_PREFIX", "FMP_AUTH_STYLE",
             "FMP_TLS_VERIFY", "FMP_MAX_PER_MIN", "FMP_TIMEOUT", "FMP_CACHE_DIR", "MASSIVE_API_KEY",
             "MASSIVE_MAX_PER_MIN", "MASSIVE_MAX_WAIT", "MASSIVE_TIMEOUT", "MASSIVE_CACHE_DIR", "OA_DATA_DIR",
             "OA_CACHE_DIR", "SSL_CERT_FILE")
KEY_FILE = Path(__file__).resolve().parent.parent / "api_keys.txt"
KEY_NAMES = ("MARKETDATA_TOKEN", "FMP_API_KEY", "MASSIVE_API_KEY")


def load_user_env(names=ENV_NAMES) -> list[str]:
    """Fill missing variables from the Windows registry (values saved with setx), then from the key file. Returns the
    names loaded."""
    return _from_registry(names) + _from_key_file()


def _from_registry(names) -> list[str]:
    if os.name != "nt":
        return []
    import winreg
    roots = ((winreg.HKEY_CURRENT_USER, r"Environment"),
             (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"))
    loaded = []
    for name in names:
        if os.environ.get(name):
            continue
        for root, subkey in roots:
            try:
                with winreg.OpenKey(root, subkey) as key:
                    value, kind = winreg.QueryValueEx(key, name)
            except OSError:
                continue
            if kind == winreg.REG_EXPAND_SZ:
                value = winreg.ExpandEnvironmentStrings(value)
            os.environ[name] = str(value)
            loaded.append(name)
            break
    return loaded


def _from_key_file() -> list[str]:
    try:
        lines = KEY_FILE.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeDecodeError):                  # no key file: every installation except the claude.ai one
        return []
    loaded = []
    for line in lines:
        name, _, value = (part.strip() for part in line.partition("="))
        same = C.MARKETDATA_TOKEN_ENV if name in C.MARKETDATA_TOKEN_ENV else (name,)    # the token has two names
        if name in KEY_NAMES and value and not any(os.environ.get(n) for n in same):
            os.environ[name] = value
            loaded.append(name)
    return loaded
