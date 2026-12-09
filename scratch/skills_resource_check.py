"""Throwaway spike (vault-liz): could the repo's SKILL.md files be served unchanged under io.modelcontextprotocol/skills?
Checks the Agent Skills rules (name == directory, name pattern/length, description length) and builds the manifest the extension
asks for (uri, size, sha256 digest) from the bytes as they are on disk."""
import hashlib, json, re, sys
from pathlib import Path
import yaml

root = Path("skills")
report, bad = [], 0
for d in sorted(p for p in root.iterdir() if p.is_dir()):
    raw = (d / "SKILL.md").read_bytes()
    text = raw.decode("utf-8")
    m = re.match(r"---\n(.*?)\n---\n", text, re.S)
    fm = yaml.safe_load(m.group(1)) if m else {}
    name, desc = fm.get("name", ""), fm.get("description", "")
    meta = fm.get("metadata") or {}
    problems = []
    if not m: problems.append("no frontmatter")
    if name != d.name: problems.append("name != directory")
    if not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", name) or len(name) > 64: problems.append("name pattern/length")
    if not desc or len(desc) > 1024: problems.append(f"description length {len(desc)} (limit 1024)")
    if any(not isinstance(v, str) for v in meta.values()): problems.append("metadata value not a string")
    files = [f for f in d.rglob("*") if f.is_file()]
    manifest = [{"uri": f"skill://{name}/{f.relative_to(d).as_posix()}", "size": f.stat().st_size,
                 "digest": "sha256:" + hashlib.sha256(f.read_bytes()).hexdigest()[:12] + "..."} for f in files]
    bad += bool(problems)
    report.append({"skill": d.name, "files": len(files), "bytes": len(raw), "desc_len": len(desc), "problems": problems, "manifest": manifest[:1]})
print(json.dumps(report, indent=1)); sys.exit(1 if bad else 0)
