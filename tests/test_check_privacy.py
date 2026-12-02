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
    "/".join(["", "home", "runner", "work"]), "/".join(["", "home", "someone", "x.csv"]), "$HOME/x and ~/x",
    "ann" + "@" + "example.com", "a" + "@" + "host.test", "git" + "@" + "github.com:o/r.git", "noreply" + "@" + "anthropic.com",
    "x" + "@" + "users.noreply.github.com", "see spec" + "@" + "notes.md", "@app.get(\"/x\")", "\\n" + "@" + "app.get",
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
