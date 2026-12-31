"""The MCP Skills extension (SEP-2640): every skill in ``skills/`` listed, fetched and read, with digests that match."""

import hashlib

import yaml

from tests.test_mcp_apps_capability import host, settings  # noqa: F401 - fixtures
from tests.test_mcp_oauth import app, universe  # noqa: F401 - fixtures
from vault import mcp_skills


def result(res):
    body = res.json()
    assert "result" in body, body
    return body["result"]


def test_the_extension_is_declared_in_both_eras(host):
    for caps in (result(host.modern("server/discover"))["capabilities"], host.initialize({})["capabilities"]):
        assert caps["extensions"]["io.modelcontextprotocol/skills"] == {} and "resources" in caps


def test_every_skill_is_listed_fetched_and_read_with_matching_bytes(host):
    listed = result(host.modern("skills/list"))
    assert listed["resultType"] == "complete" and listed["ttlMs"] >= 0 and listed["cacheScope"] == "private"
    assert {s["frontmatter"]["name"] for s in listed["skills"]} == {p.parent.name for p in mcp_skills.ROOT.glob("*/SKILL.md")}
    for skill in listed["skills"]:
        name = skill["frontmatter"]["name"]
        assert skill["uri"] == f"skill://{name}/SKILL.md"
        got = result(host.modern("skills/get", {"uri": skill["uri"]}))
        assert got["skill"] == skill and got["ttlMs"] >= 0
        for file in skill["resources"]:
            (content,) = result(host.modern("resources/read", {"uri": file["uri"]}))["contents"]
            data = content["text"].encode()
            assert file["digest"] == "sha256:" + hashlib.sha256(data).hexdigest() and file["size"] == len(data)
        text = result(host.mcp("resources/read", {"uri": skill["uri"]}))["contents"][0]["text"]
        assert yaml.safe_load(text.split("---\n")[1]) == skill["frontmatter"]


def test_only_skill_files_can_be_named(host):
    for uri in ("skill://nope/SKILL.md", "skill://rules-judge/../../vault/config.py", "skill://rules-judge"):
        assert host.mcp("skills/get", {"uri": uri}).json()["error"]["code"] == -32602
        assert host.mcp("resources/read", {"uri": uri}).json()["error"]["code"] == -32002
