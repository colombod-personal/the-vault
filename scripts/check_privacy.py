"""Keep private data out of the public repository (owner, 2026-12-02: sanitize the repo, its build and CI).

This repository is public, so anything committed is read by anyone. The check reads every tracked text file and
refuses what names a person or opens an account: a home folder with a real user name, an email address that is not a
made-up test value, an access key, a database address with a real password.

    python scripts/check_privacy.py            # CI runs this, standard library only, before anything is installed
    python scripts/check_privacy.py --values   # the same, printing each value, to decide whether it is made up

It prints the file, the line and the kind, never the value. A made-up address or user name that a test needs goes in
``scripts/privacy_made_up.txt``, one per line (``home:name`` for a folder name): adding to it is a decision a reviewer sees.
A name that must never appear (a login, a machine, a team) is listed in ``scripts/privacy_denied.txt`` as its SHA-256, so the
list names nobody: ``python scripts/check_privacy.py --hash <name>`` prints the line to add (the hash and the length, so the
name is also found inside a longer word or a compound). A hash only hides a name from a casual reader; a short name can still
be guessed from it.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MADE_UP = Path(__file__).with_name("privacy_made_up.txt")
DENIED = Path(__file__).with_name("privacy_denied.txt")
# files that hold such values by design, or are not text anyone wrote
SKIP = {"scripts/privacy_made_up.txt", "scripts/privacy_denied.txt", "requirements-lock.txt", "package-lock.json", "web/package-lock.json"}
PLACEHOLDER_HOMES = {"user", "you", "name", "me", "x", "u", "runner", "someone", "example", "public", "shared", "linuxbrew", "default"}
PLACEHOLDER_PASSWORDS = {"vault", "password", "pass", "secret", "changeme", "postgres", "test", "xxx", "user"}
# a whole placeholder, a name made of letters: $VAR, ${VAR}, <name>, {name}, %(name)s, ****, ....
PLACEHOLDER_FORM = re.compile(r"\$\{?[A-Za-z_]+\}?|<[A-Za-z_ -]+>|\{[A-Za-z_ -]+\}|%\([A-Za-z_]+\)s|\*{3,}|\.{3,}")
RESERVED = re.compile(r"(?:^|\.)(?:example(?:\.(?:com|org|net))?|test|invalid|localhost|local)$|^users\.noreply\.github\.com$")
CODE_ENDINGS = {"js", "ts", "json", "yml", "yaml", "png", "jpg", "css", "html", "svg", "get", "post", "put", "delete", "patch"}

HOME = re.compile(  # /home and /Users are exact (a web route /users/list is not a folder); Windows and WSL paths ignore case
    r"(?<![\w.-])(?:/home/|/Users/|(?i:/mnt/[a-z]/Users/|[A-Za-z]:\\{1,2}Users\\{1,2}))(?P<name>[A-Za-z_][\w.-]*)"
)
EMAIL = re.compile(r"(?<![\w.%+-])(?P<local>[A-Za-z0-9._%+-]+)@(?P<domain>(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,})\b")
KEY = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{50,}|sk-ant-[A-Za-z0-9_-]{30,}"
    r"|sk-[A-Za-z0-9_-]{40,}|[sr]k_live_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{35}|xox[abprs]-[A-Za-z0-9-]{10,}"
    r"|re_[A-Za-z0-9_]{24,}|vcp_[A-Za-z0-9]{20,}|npg_[A-Za-z0-9]{10,})\b"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
)
DATABASE = re.compile(r"\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|mariadb)(?:\+\w+)?://[^\s:@/]+:(?P<password>[^\s@/]{3,})@", re.IGNORECASE)
TOKEN = re.compile(r"[A-Za-z0-9]+(?:[-_.][A-Za-z0-9]+)*")


def made_up() -> set[str]:
    if not MADE_UP.exists():
        return set()
    lines = (line.strip().lower() for line in MADE_UP.read_text(encoding="utf-8").splitlines())
    return {line for line in lines if line and not line.startswith("#")}


def digest(word: str) -> str:
    return hashlib.sha256(word.lower().encode("utf-8")).hexdigest()


def entry(name: str) -> str:
    """The line for scripts/privacy_denied.txt: the hash and the length, so the name can be found inside a longer word."""
    return f"{digest(name)}:{len(name)}"


def denied() -> set[str]:
    if not DENIED.exists():
        return set()
    lines = (line.split("#")[0].strip().lower() for line in DENIED.read_text(encoding="utf-8").splitlines())
    return {line for line in lines if line}


def names_in(token: str, never: set[str] | frozenset[str]) -> bool:
    """Whether a denied name is the token, a part of it, or embedded in it (a compound, or a longer word)."""
    lengths = {int(e.split(":")[1]) for e in never if ":" in e}
    hashes = {e.split(":")[0] for e in never}
    low = token.lower()
    for size in lengths:
        for start in range(0, len(low) - size + 1):
            if digest(low[start:start + size]) in hashes:
                return True
    return False


def findings(text: str, allowed: set[str], never: frozenset[str] | set[str] = frozenset()) -> list[tuple[int, str, str]]:
    """(line, kind, value) for every private-looking value in ``text`` that is not made up."""
    found: list[tuple[int, str, str]] = []
    for number, line in enumerate(text.splitlines(), 1):
        for word in TOKEN.finditer(line):
            if never and names_in(word.group(0), never):
                found.append((number, "a name on the denied list", word.group(0)))
        for m in HOME.finditer(line):
            name = m.group("name").lower()
            if name not in PLACEHOLDER_HOMES and f"home:{name}" not in allowed:
                found.append((number, "a home folder with a user name", m.group("name")))
        for m in EMAIL.finditer(line):
            if re.search(r"://[^\s:@/]+:$", line[: m.start()]):
                continue  # the password of a database address, judged below, is not an address
            address = f"{m.group('local')}@{m.group('domain')}".lower()
            domain, local = m.group("domain").lower(), m.group("local").lower()
            if domain.rsplit(".", 1)[-1] in CODE_ENDINGS or local in ("noreply", "git") or RESERVED.search(domain) or address in allowed:
                continue
            found.append((number, "an email address", address))
        for m in KEY.finditer(line):
            found.append((number, "an access key", m.group(0)[:8]))
        for m in DATABASE.finditer(line):
            password = m.group("password").lower()
            if password not in PLACEHOLDER_PASSWORDS and not PLACEHOLDER_FORM.fullmatch(m.group("password")):
                found.append((number, "a database address with a password", password[:2]))
    return found


def tracked_files(root: Path) -> list[str]:
    out = subprocess.run(["git", "ls-files", "-z"], cwd=root, capture_output=True, check=True).stdout
    return [name for name in out.decode("utf-8").split("\0") if name and name not in SKIP]


def main(argv: list[str], root: Path = ROOT) -> int:
    if "--hash" in argv:
        print(entry(argv[argv.index("--hash") + 1]))
        return 0
    show_values = "--values" in argv
    allowed, never = made_up(), denied()
    problems = 0
    for name in tracked_files(root):
        data = (root / name).read_bytes()
        if b"\0" in data:
            continue
        for number, kind, value in findings(data.decode("utf-8", errors="replace"), allowed, never):
            problems += 1
            print(f"{name}:{number}: {kind}" + (f" ({value})" if show_values else ""))
    if problems:
        print(f"\n{problems} private-looking value(s). Replace each with a made-up one; a made-up address or name a test needs "
              "goes in scripts/privacy_made_up.txt (see scripts/check_privacy.py).")
        return 1
    print("check_privacy: no private-looking value in the tracked files")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
