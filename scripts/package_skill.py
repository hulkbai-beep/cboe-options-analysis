#!/usr/bin/env python3
"""
Build the ZIP that installs this skill on claude.ai (Customize > Skills > + > Create skill > Upload a skill), from where
the phone app and Claude Duet use it too.

  python scripts/package_skill.py [--with-keys] [--out FILE]

  --with-keys  put the token and the keys of this computer into the ZIP (api_keys.txt, read by winenv.py): a skill gets no
               environment variables on claude.ai. MARKETDATA_TOKEN is needed, FMP_API_KEY and MASSIVE_API_KEY are taken
               when they are set. The ZIP then holds them in plain text: it is for the owner's own account only.
  --out        the ZIP to write (default dist/marketdata-options-analysis.zip, or dist/marketdata-options-analysis-with-keys.zip)

The keys come from the environment or, on Windows, from the values saved with setx; the script prints their names, never
their values, and writes no other file. Only the skill's own files go in (FILES): no tests, caches or analysis output.

Exit codes: 0 done; 1 MARKETDATA_TOKEN is not set, a key cannot be sent as it is, or the ZIP cannot be written; 2 bad
arguments.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
import zipfile
from pathlib import Path

import config as C
from winenv import KEY_FILE, KEY_NAMES, load_user_env

SKILL_DIR = Path(__file__).resolve().parent.parent
FILES = ("SKILL.md", "README.md", "requirements.txt", "references/*.md", "scripts/*.py", "ui/*.py", "ui/*.html",
         "ui/*.css", "ui/*.js")


class PackageError(Exception):
    """The ZIP cannot be built; the message says what to do."""


def skill_files() -> list[Path]:
    return sorted(p for pattern in FILES for p in SKILL_DIR.glob(pattern))


def read_keys() -> dict[str, str]:
    """{name: value} of the token and the keys that are set on this computer."""
    load_user_env()
    keys = {}
    for name in KEY_NAMES:
        same = C.MARKETDATA_TOKEN_ENV if name in C.MARKETDATA_TOKEN_ENV else (name,)    # the token has two names
        value = next((v for v in (os.environ.get(n, "").strip() for n in same) if v), "")
        if name in C.MARKETDATA_TOKEN_ENV:
            value = value.removeprefix("Bearer ").strip()
        if not value:
            continue
        if not (value.isascii() and value.isprintable()) or " " in value:
            raise PackageError(f"{name} contains characters that cannot be sent (typographic quotes, spaces or invisible "
                               "characters copied with it?): set it again with the key alone")
        keys[name] = value
    if "MARKETDATA_TOKEN" not in keys:
        raise PackageError('MARKETDATA_TOKEN is not set on this computer (Windows: setx MARKETDATA_TOKEN "your_token"). '
                           "Set it, then run this again")
    return keys


def build(out: Path, keys: dict[str, str]) -> int:
    """Write the ZIP (one folder named like the skill, as claude.ai asks for) and return its number of files."""
    entries = {p.relative_to(SKILL_DIR).as_posix(): p.read_bytes().replace(b"\r\n", b"\n") for p in skill_files()}
    if keys:
        entries[KEY_FILE.name] = "".join(f"{name}={value}\n" for name, value in keys.items()).encode("ascii")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.unlink(missing_ok=True)
    out.touch(mode=0o600)                                       # with keys inside, nobody else on this computer reads it
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in entries.items():
            info = zipfile.ZipInfo(f"{C.SKILL_NAME}/{name}", time.localtime()[:6])
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16                    # readable for whichever user runs the unpacked skill
            z.writestr(info, data)
    return len(entries)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Build the ZIP that installs this skill on claude.ai.")
    ap.add_argument("--with-keys", action="store_true",
                    help="put this computer's MARKETDATA_TOKEN, FMP_API_KEY and MASSIVE_API_KEY into the ZIP")
    ap.add_argument("--out", type=Path, help="the ZIP to write (default: in dist/ of the skill folder)")
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    out = args.out or SKILL_DIR / "dist" / f"{C.SKILL_NAME}{'-with-keys' if args.with_keys else ''}.zip"
    try:
        keys = read_keys() if args.with_keys else {}
        n = build(out, keys)
    except (PackageError, OSError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    print(f"Wrote {out} ({n} files, {out.stat().st_size / 1024:,.0f} KB)")
    if keys:
        missing = [name for name in KEY_NAMES if name not in keys]
        print(f"Keys inside: {', '.join(keys)}" + (f" (not set on this computer: {', '.join(missing)})" if missing else ""))
        print("The ZIP holds them in plain text: upload it to your own claude.ai account, never share or commit it.")
    print("Next: README.md, section 1, step 10 (upload it on claude.ai, allow the hosts, start a new chat).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
