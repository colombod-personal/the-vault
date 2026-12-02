"""The check that keeps private values out of the repository (scripts/check_privacy.py): this public repository holds no real person's user name, address or key,
and a new one fails CI (owner, 2026-12-02)."""

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import check_privacy as privacy  # noqa: E402

# put together here, so that this file holds none of them itself
HOME = "/".join(["", "home", "zed", "notes.md"])
WINDOWS_HOME = "C:" + "\\" + "Users" + "\\" + "zed" + "\\" + "x"
MAIL = "zed.q" + "@" + "corp-mail.com"
KEY = "ghp_" + "Zq9" * 12
DATABASE = "postgresql://" + "app:" + "s3cr3t-pw" + "@db.internal/app"


def kinds(text, allowed=frozenset()):
    return [kind for _, kind, _ in privacy.findings(text, set(allowed))]


def test_each_kind_of_private_value_is_found_with_its_line():
    text = f"fine\nsee {HOME}\n{WINDOWS_HOME}\nwrite {MAIL}\n{KEY}\n{DATABASE}\n"
    found = privacy.findings(text, set())
    assert [(line, kind) for line, kind, _ in found] == [
        (2, "a home folder with a user name"), (3, "a home folder with a user name"), (4, "an email address"),
        (5, "an access key"), (6, "a database address with a password"),
    ]


@pytest.mark.parametrize("fine", [
    "/".join(["", "home", "runner", "work"]), "/".join(["", "users", "profile"]), "fetch(\"/users/list\")", "/".join(["", "Users", "Public", "x"]), "/".join(["", "home", "linuxbrew", "x"]), "/".join(["", "home", "someone", "x.csv"]), "$HOME/x and ~/x",
    "ann" + "@" + "example.com", "a" + "@" + "host.test", "git" + "@" + "github.com:o/r.git", "noreply" + "@" + "anthropic.com",
    "x" + "@" + "users.noreply.github.com", "@app.get(\"/x\")", "\\n" + "@" + "app.get",
    "postgresql://" + "vault:vault" + "@localhost/vault", "postgresql://" + "u:" + "$PASSWORD" + "@h/db", "ghp_short",
])
def test_placeholders_and_reserved_values_are_not_found(fine):
    assert kinds(fine) == []


def test_a_made_up_value_passes_only_when_it_is_in_the_list():
    assert kinds(MAIL) == ["an email address"]
    assert kinds(MAIL, {MAIL.lower()}) == []
    assert kinds(HOME) == ["a home folder with a user name"]
    assert kinds(HOME, {"home:zed"}) == []


def test_it_prints_the_place_and_the_kind_but_never_the_value(tmp_path, capsys):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "notes.md").write_text(f"a\nwrite {MAIL}\n", encoding="utf-8")
    subprocess.run(["git", "add", "notes.md"], cwd=tmp_path, check=True)
    assert privacy.main([], root=tmp_path) == 1
    out = capsys.readouterr().out
    assert "notes.md:2: an email address" in out
    assert MAIL not in out and "corp-mail" not in out
    assert privacy.main(["--values"], root=tmp_path) == 1
    assert MAIL.lower() in capsys.readouterr().out


def test_binary_and_listed_files_are_skipped(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "image.bin").write_bytes(b"\0" + MAIL.encode())
    (tmp_path / "requirements-lock.txt").write_text(MAIL, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    assert privacy.main([], root=tmp_path) == 0


def test_the_tracked_files_of_this_repository_are_clean():
    if subprocess.run(["git", "rev-parse", "--git-dir"], cwd=ROOT, capture_output=True).returncode != 0:
        pytest.skip("not a git checkout")
    assert privacy.main([]) == 0


def test_other_shapes_of_the_same_values_are_found():
    macos = "/".join(["", "Users", "zed", "x"])
    wsl = "/".join(["", "mnt", "c", "Users", "zed", "x"])
    wsl_lower = "/".join(["", "mnt", "d", "users", "zed", "x"])
    lower_windows = "c:" + "\\" + "users" + "\\" + "zed"
    for value in (macos, wsl, wsl_lower, lower_windows):
        assert kinds(value) == ["a home folder with a user name"], value
    # an address straight after an escaped line break, as in a Python or JSON string
    assert kinds("print('a\\" + "n" + MAIL + "')") == ["an email address"]
    assert kinds("'a\\" + "t" + MAIL + "'") == ["an email address"]


@pytest.mark.parametrize("key", [
    "gho_" + "Zq9" * 12, "ghs_" + "Zq9" * 12, "sk-proj-" + "Zq9" * 12, "sk_live_" + "Zq9" * 8, "re_" + "Zq9" * 10,
    "AIza" + "Zq9" * 11 + "ab", "-----BEGIN " + "RSA PRIVATE KEY-----", "-----BEGIN " + "PRIVATE KEY-----",
])
def test_more_kinds_of_key_are_found(key):
    assert kinds(f"token = {key}") == ["an access key"]


@pytest.mark.parametrize("address", [
    "POSTGRESQL://" + "app:" + "abc" + "@db.internal/app", "postgres://" + "app:" + "s3cr3t-pw" + "@db.internal/app",
])
def test_a_database_address_with_a_password_is_found_in_any_case_and_with_a_short_password(address):
    assert kinds(address) == ["a database address with a password"]


def test_a_denied_name_is_found_in_any_case_inside_a_longer_word_or_a_compound_and_without_printing_it():
    name = "zedbox" + "7"
    assert privacy.findings("a-" * 5000 + name, set(), {privacy.entry(name)}), "even inside a very long token"
    never = {privacy.entry(name)}
    for text in (name, name.upper(), f"deploy to {name}-team", f"{name}.example.org", f"x_{name}", f"{name}2", f"my{name}pc", f"{name}_team"):
        found = privacy.findings(text, set(), never)
        assert [kind for _, kind, _ in found] == ["a name on the denied list"], text
    assert privacy.findings("a different box", set(), never) == []
    # a compound name is denied as a whole, and its parts alone are not
    compound = {privacy.entry("zedbox" + "-team")}
    assert privacy.findings("the " + "zedbox" + "-team", set(), compound)
    assert privacy.findings("a team", set(), compound) == []


def test_the_denied_list_holds_only_hashes_and_lengths_and_the_hash_command_matches_the_check(capsys):
    lines = [line.split("#")[0].strip() for line in privacy.DENIED.read_text(encoding="utf-8").splitlines()]
    entries = [line for line in lines if line]
    assert entries
    for line in entries:
        digest, size = line.split(":")
        assert len(digest) == 64 and set(digest) <= set("0123456789abcdef") and size.isdigit()
    assert privacy.main(["--hash", "Probe"]) == 0
    assert capsys.readouterr().out.strip() == privacy.entry("probe") == privacy.entry("PROBE") == privacy.digest("probe") + ":5"


@pytest.mark.parametrize("secret", [
    "sk-svcacct-" + "Zq9" * 14, "sk-proj-" + "Zq9_" * 12,
    "postgresql+psycopg://" + "app:" + "Zq9r8w7v" + "@db.internal/app", "mysql+pymysql://" + "app:" + "Zq9r8w7v" + "@db.internal/app",
    "postgresql://" + "app:" + ".Zq9r8w7v" + "@h/db", "postgresql://" + "app:" + "$Zq9r8w7v" + "@h/db",
    "postgresql://" + "app:" + "{Zq9r8w7v}" + "@h/db", "postgresql://" + "app:" + "<Zq9r8w7v>" + "@h/db",
    "zed.q" + "@" + "corp-mail.md", "zed.q" + "@" + "corp-mail.py",
])
def test_these_gaps_found_by_review_are_closed(secret):
    assert kinds(secret) != []


@pytest.mark.parametrize("placeholder", [
    "postgresql://" + "app:" + "$PASSWORD" + "@h/db", "postgresql://" + "app:" + "${DB_PASSWORD}" + "@h/db",
    "postgresql+psycopg://" + "app:" + "<password>" + "@h/db", "postgresql://" + "app:" + "{password}" + "@h/db",
    "postgresql://" + "app:" + "****" + "@h/db", "postgresql://" + "app:" + "%(password)s" + "@h/db",
])
def test_whole_placeholders_in_a_database_address_are_not_found(placeholder):
    assert kinds(placeholder) == []
