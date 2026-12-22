"""The claude.ai package (package_skill.py) and its key file (winenv.py): what goes into the ZIP, that keys go in only when
asked for and are never printed, and that the scripts read them where a skill has no environment variables."""
import os
import zipfile

import pytest

import config as C
import package_skill as P
import winenv
from conftest import SKILL

KEYS = {"MARKETDATA_TOKEN": "md-SECRET-1", "FMP_API_KEY": "fmp-SECRET-2", "MASSIVE_API_KEY": "mass-SECRET-3"}
ROOT = f"{C.SKILL_NAME}/"


@pytest.fixture
def env(monkeypatch):
    """set(NAME=value, ...) with every key variable removed first; the registry of this computer is not read."""
    for name in {*winenv.KEY_NAMES, *C.MARKETDATA_TOKEN_ENV}:
        monkeypatch.setenv(name, "")                # setenv first, so that what a test loads is undone afterwards
        monkeypatch.delenv(name)
    monkeypatch.setattr(P, "load_user_env", lambda: [])
    return lambda **values: [monkeypatch.setenv(k, v) for k, v in values.items()]


def names(file) -> list[str]:
    with zipfile.ZipFile(file) as z:
        assert z.testzip() is None
        return z.namelist()


# ---------------------------------------------------------------------------- the ZIP
def test_the_package_holds_the_skill_and_nothing_else(tmp_path, env, capsys):
    env(**KEYS)
    out = tmp_path / "skill.zip"
    assert P.main(["--out", str(out)]) == 0
    got = names(out)
    assert all(n.startswith(ROOT) for n in got) and len(set(got)) == len(got)
    inside = {n.removeprefix(ROOT) for n in got}
    want = {"SKILL.md", "README.md", "requirements.txt"}
    for folder in ("scripts", "references", "ui"):
        want |= {f"{folder}/{p.name}" for p in (SKILL / folder).iterdir() if p.is_file() and p.suffix != ".pyc"}
    assert inside == want                                          # no tests, no caches and, without --with-keys, no keys
    with zipfile.ZipFile(out) as z:
        assert b"SECRET" not in b"".join(z.read(n) for n in got)
        assert b"\r\n" not in z.read(ROOT + "SKILL.md")
        assert all(i.external_attr >> 16 == 0o644 for i in z.infolist())
    assert "SECRET" not in capsys.readouterr().out


def test_with_keys(tmp_path, env, capsys):
    env(MARKETDATA="Bearer md-SECRET-1", FMP_API_KEY=" fmp-SECRET-2 ")      # the token's other name, as it was pasted
    out = tmp_path / "new" / "skill.zip"
    assert P.main(["--with-keys", "--out", str(out)]) == 0
    with zipfile.ZipFile(out) as z:
        assert z.read(ROOT + "api_keys.txt") == b"MARKETDATA_TOKEN=md-SECRET-1\nFMP_API_KEY=fmp-SECRET-2\n"
    if os.name == "posix":
        assert out.stat().st_mode & 0o777 == 0o600
    said = capsys.readouterr().out
    assert "Keys inside: MARKETDATA_TOKEN, FMP_API_KEY (not set on this computer: MASSIVE_API_KEY)" in said
    assert "SECRET" not in said
    assert not (SKILL / "api_keys.txt").exists()                    # the keys are written into the ZIP only


@pytest.mark.parametrize("values, why", [
    ({"FMP_API_KEY": "fmp-SECRET-2"}, "MARKETDATA_TOKEN is not set on this computer"),
    ({"MARKETDATA_TOKEN": "md-SECRET-1", "FMP_API_KEY": "“fmp-SECRET-2”"}, "FMP_API_KEY contains characters"),
    ({"MARKETDATA_TOKEN": "md SECRET"}, "MARKETDATA_TOKEN contains characters"),
])
def test_keys_that_cannot_work_stop_it(values, why, tmp_path, env, capsys):
    env(**values)
    assert P.main(["--with-keys", "--out", str(tmp_path / "skill.zip")]) == 1
    said = capsys.readouterr()
    assert why in said.err and "SECRET" not in said.err + said.out
    assert not (tmp_path / "skill.zip").exists()


def test_git_ignores_the_keys_and_the_packages():
    ignored = (SKILL / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert {"api_keys.txt", "dist/"} <= set(ignored)


# ---------------------------------------------------------------------------- the key file
def test_the_scripts_read_the_packaged_keys(tmp_path, env, monkeypatch):
    env(**KEYS)
    assert P.main(["--with-keys", "--out", str(tmp_path / "skill.zip")]) == 0
    with zipfile.ZipFile(tmp_path / "skill.zip") as z:
        z.extractall(tmp_path)
    monkeypatch.setattr(winenv, "KEY_FILE", tmp_path / C.SKILL_NAME / winenv.KEY_FILE.name)
    for name in KEYS:
        monkeypatch.delenv(name)
    assert winenv._from_key_file() == list(KEYS)
    assert {name: os.environ[name] for name in KEYS} == KEYS
    assert winenv._from_key_file() == []                            # set now: the environment wins


def test_the_key_file_only_fills_missing_keys(tmp_path, env, monkeypatch):
    file = tmp_path / "api_keys.txt"
    monkeypatch.setattr(winenv, "KEY_FILE", file)
    assert winenv._from_key_file() == []                            # no file
    file.write_text("\ufeff# my keys\n\nMARKETDATA_TOKEN = from-file \nFMP_API_KEY=\nPATH=/tmp\nnonsense\n"
                    "MASSIVE_API_KEY=a=b\n", encoding="utf-8")
    env(MARKETDATA="from-environment")                              # the token under its other name
    path = os.environ["PATH"]
    assert winenv._from_key_file() == ["MASSIVE_API_KEY"]
    assert os.environ["MASSIVE_API_KEY"] == "a=b" and os.environ["PATH"] == path
    assert "MARKETDATA_TOKEN" not in os.environ and "FMP_API_KEY" not in os.environ
