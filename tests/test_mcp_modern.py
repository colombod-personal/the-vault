"""vault-4q3.2: the endpoint answers the 2026-07-28 revision as well as the older ones (a dual-era server).

A modern request carries the protocol version, the client and its capabilities in ``_meta`` on every request, plus the headers
``MCP-Protocol-Version``, ``Mcp-Method`` and (for a call, a prompt or a read) ``Mcp-Name``; there is no ``initialize`` and no session
id. The era is told apart by what the request carries, never by a header alone: ``initialize``, a request with no modern ``_meta``
and a batch are served exactly as before. The Apps decision (which hosts are offered the views) is the same rule in both eras: it
must not change for any host (owner's hold, dec-delivery-lead-000003)."""

import logging

import pytest

from tests.test_mcp_apps_capability import FILE_TOOL, VIEW_TOOLS, host, listed, settings, views_of  # noqa: F401 - fixtures
from tests.test_mcp_oauth import app, universe  # noqa: F401 - fixtures
from twins.mcp_client import APPS_CAPABILITIES, MODERN, SESSION_HEADER, mcp_name_header
from vault.api import mcp

SERVER_INFO = "io.modelcontextprotocol/serverInfo"


def ok(res):
    assert res.status_code == 200, res.text
    return res.json()["result"]


def modern_tools(host, **kw) -> dict:
    return {t["name"]: t for t in ok(host.modern("tools/list", **kw))["tools"]}


def refused(res, status, code):
    assert res.status_code == status, res.text
    assert res.json()["error"]["code"] == code, res.text
    return res.json()["error"]


def test_server_discover_names_the_versions_the_capabilities_and_the_instructions(host):
    result = ok(host.modern("server/discover"))
    assert result["resultType"] == "complete"
    assert result["supportedVersions"][0] == MODERN and set(mcp.PROTOCOL_VERSIONS) <= set(result["supportedVersions"])
    assert {"tools", "prompts", "resources"} <= set(result["capabilities"])
    assert result["_meta"][SERVER_INFO]["name"] == "the-vault"
    assert result["instructions"] == mcp.INSTRUCTIONS
    assert isinstance(result["ttlMs"], int) and result["ttlMs"] >= 0 and result["cacheScope"] == "private"


def test_every_cacheable_list_carries_its_hints_and_every_result_its_type(host):
    for method, key in (("tools/list", "tools"), ("prompts/list", "prompts"), ("resources/list", "resources"),
                        ("resources/templates/list", "resourceTemplates")):
        result = ok(host.modern(method))
        assert result["resultType"] == "complete" and key in result, method
        assert result["ttlMs"] >= 0 and result["cacheScope"] == "private", method
    assert ok(host.modern("prompts/get", {"name": "vault_start"}))["resultType"] == "complete"
    called = ok(host.modern("tools/call", {"name": "whoami", "arguments": {}}))
    assert called["resultType"] == "complete" and called["isError"] is False and "ttlMs" not in called


def test_a_modern_request_mints_no_session_id_and_ignores_one(host):
    host.initialize({})  # a legacy connection that said it cannot show Apps: its id says "no views"
    legacy_id = host.session_id
    res = host.modern("tools/list", capabilities=APPS_CAPABILITIES, headers={SESSION_HEADER: legacy_id})
    assert SESSION_HEADER.lower() not in res.headers
    assert views_of({t["name"]: t for t in res.json()["result"]["tools"]}) == VIEW_TOOLS  # what the request says wins
    assert SESSION_HEADER.lower() not in host.modern("server/discover").headers


def test_the_views_go_to_exactly_the_hosts_that_get_them_today_in_both_eras(host):
    """The hold: nothing about which host is offered the views may change. The same rule, read from the request instead of the id."""
    host.initialize(APPS_CAPABILITIES)
    legacy_with = listed(host)
    host.initialize({})
    legacy_without = listed(host)
    host.session_id = None
    legacy_unknown = listed(host)  # no session id: fail open, as before
    assert views_of(legacy_with) == VIEW_TOOLS and views_of(legacy_without) == set() and views_of(legacy_unknown) == VIEW_TOOLS
    modern_with, modern_without = modern_tools(host, capabilities=APPS_CAPABILITIES), modern_tools(host, capabilities={})
    assert views_of(modern_with) == VIEW_TOOLS and views_of(modern_without) == set()
    assert modern_with == legacy_with and modern_without == legacy_without  # the same entries, byte for byte


def test_a_modern_client_with_a_short_tool_list_gets_the_same_list_as_a_legacy_one(host):
    host.initialize({}, name="codex-mcp-client")
    legacy = listed(host)
    host.session_id = None
    assert modern_tools(host, name="codex-mcp-client") == legacy and len(legacy) < len(mcp.TOOLS)
    assert ok(host.modern("server/discover", name="codex-mcp-client"))["instructions"].startswith(mcp.INSTRUCTIONS)
    assert ok(host.modern("server/discover", name="codex-mcp-client"))["instructions"] != mcp.INSTRUCTIONS


def test_a_tool_call_in_the_modern_era_runs_the_same_tool(host):
    modern = ok(host.modern("tools/call", {"name": "whoami", "arguments": {}}))
    host.initialize(APPS_CAPABILITIES)
    legacy = host.mcp("tools/call", {"name": "whoami", "arguments": {}}).json()["result"]
    assert modern["structuredContent"] == legacy["structuredContent"]


@pytest.mark.parametrize("method,params,header,wrong", [
    ("tools/call", {"name": "whoami", "arguments": {}}, "Mcp-Name", "list_decks"),
    ("tools/call", {"name": "whoami", "arguments": {}}, "Mcp-Method", "tools/list"),
    ("tools/list", {}, "Mcp-Method", "tools/call"),
    ("prompts/get", {"name": "vault_start"}, "Mcp-Name", "rules_judge"),
    ("resources/read", {"uri": "ui://vault/card"}, "Mcp-Name", "ui://vault/deck"),
    ("tools/list", {}, "MCP-Protocol-Version", "2025-06-18"),
])
def test_a_header_that_disagrees_with_the_body_is_refused_with_header_mismatch(host, method, params, header, wrong):
    refused(host.modern(method, params, headers={header: wrong}), 400, -32020)


@pytest.mark.parametrize("method,params,missing", [
    ("tools/call", {"name": "whoami", "arguments": {}}, "Mcp-Name"),
    ("tools/call", {"name": "whoami", "arguments": {}}, "Mcp-Method"),
    ("tools/list", {}, "Mcp-Method"),
    ("prompts/get", {"name": "vault_start"}, "Mcp-Name"),
    ("resources/read", {"uri": "ui://vault/card"}, "Mcp-Name"),
    ("tools/list", {}, "MCP-Protocol-Version"),
])
def test_a_missing_required_header_is_refused_with_header_mismatch(host, method, params, missing):
    refused(host.modern(method, params, drop=(missing,)), 400, -32020)


def test_a_name_in_the_base64_form_is_decoded_before_it_is_compared(host):
    odd = "résumé"  # not plain ASCII: a client must send it in the sentinel form
    assert mcp_name_header(odd).startswith("=?base64?")
    res = host.modern("prompts/get", {"name": odd})
    assert res.status_code == 200 and res.json()["error"]["code"] == -32602  # compared equal, then: no such prompt
    refused(host.modern("prompts/get", {"name": odd}, headers={"Mcp-Name": mcp_name_header("other")}), 400, -32020)
    refused(host.modern("prompts/get", {"name": odd}, headers={"Mcp-Name": "=?base64?!!!?="}), 400, -32020)  # not base64


def test_a_plain_name_that_looks_like_the_sentinel_must_itself_be_encoded(host):
    tricky = "=?base64?AAAA?="
    assert mcp_name_header(tricky) != tricky
    refused(host.modern("prompts/get", {"name": tricky}, headers={"Mcp-Name": tricky}), 400, -32020)


def test_an_unsupported_version_names_the_versions_that_work(host):
    err = refused(host.modern("tools/list", version="1900-01-01"), 400, -32022)
    assert err["data"]["requested"] == "1900-01-01" and err["data"]["supported"][0] == MODERN
    assert set(mcp.PROTOCOL_VERSIONS) <= set(err["data"]["supported"])


@pytest.mark.parametrize("meta", [
    {"io.modelcontextprotocol/protocolVersion": MODERN},  # no capabilities
    {"io.modelcontextprotocol/clientCapabilities": {}},  # no version
    {"io.modelcontextprotocol/protocolVersion": MODERN, "io.modelcontextprotocol/clientCapabilities": "no"},
])
def test_a_modern_request_missing_a_required_field_of_its_meta_is_invalid_params(host, meta):
    refused(host.modern("tools/list", meta=meta), 400, -32602)


def test_a_modern_header_with_no_modern_meta_is_a_header_mismatch_not_a_legacy_request(host):
    res = host.api.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                        headers={"Authorization": f"Bearer {host.tokens['access_token']}", "MCP-Protocol-Version": MODERN,
                                 "Mcp-Method": "tools/list"})
    refused(res, 400, -32020)


def test_an_unknown_method_in_the_modern_era_is_not_found_with_the_json_rpc_code(host):
    refused(host.modern("tools/nope"), 404, -32601)
    assert host.mcp("tools/nope").json()["error"]["code"] == -32601  # the legacy answer is unchanged (HTTP 200)


def test_a_missing_resource_is_invalid_params_in_the_modern_era_and_the_old_code_before(host):
    refused(host.modern("resources/read", {"uri": "ui://vault/nope"}), 200, -32602)
    assert host.mcp("resources/read", {"uri": "ui://vault/nope"}).json()["error"]["code"] == -32002


def test_the_old_era_is_served_exactly_as_before(host):
    result = host.initialize(APPS_CAPABILITIES)
    assert result["protocolVersion"] == "2025-06-18" and host.session_id.startswith("v1.1.")
    assert "resultType" not in result and result["instructions"] == mcp.INSTRUCTIONS
    first = host.mcp("tools/list").json()["result"]
    assert "resultType" not in first and "ttlMs" not in first
    no_headers = host.api.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                               headers={"Authorization": f"Bearer {host.tokens['access_token']}"})
    assert no_headers.status_code == 200 and "tools" in no_headers.json()["result"]  # no version header: a legacy request
    batch = host.api.post("/api/mcp", json=[{"jsonrpc": "2.0", "id": i, "method": "ping"} for i in (1, 2)],
                          headers={"Authorization": f"Bearer {host.tokens['access_token']}"})
    assert [a["id"] for a in batch.json()] == [1, 2]


def test_initialize_is_legacy_even_if_a_client_puts_modern_fields_in_it(host):
    res = host.api.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "x", "version": "1"},
        "_meta": {"io.modelcontextprotocol/protocolVersion": MODERN, "io.modelcontextprotocol/clientCapabilities": {}}}},
        headers={"Authorization": f"Bearer {host.tokens['access_token']}"})
    assert res.status_code == 200 and res.json()["result"]["protocolVersion"] == "2025-06-18"


def test_an_unsigned_modern_request_is_still_asked_to_sign_in(host):
    res = host.api.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {}},
                        headers={"MCP-Protocol-Version": MODERN, "Mcp-Method": "server/discover"})
    assert res.status_code == 401 and "WWW-Authenticate" in res.headers


def test_get_and_delete_are_still_not_allowed(host):
    assert host.api.get("/api/mcp").status_code == 405 and host.api.delete("/api/mcp").status_code == 405


def test_the_log_says_which_revision_and_which_extensions_each_connection_used(host, caplog):
    caplog.set_level(logging.INFO)
    host.initialize(APPS_CAPABILITIES, name="apps-host")
    host.modern("server/discover", name="modern-host", capabilities=APPS_CAPABILITIES)
    host.modern("tools/list", name="modern-host", capabilities={"extensions": {"io.modelcontextprotocol/skills": {}}})
    lines = [r.getMessage() for r in caplog.records]
    assert "MCP initialize from apps-host/1: protocol 2025-06-18, extensions io.modelcontextprotocol/ui" in lines
    assert "MCP discover from modern-host/1: protocol 2026-07-28, extensions io.modelcontextprotocol/ui" in lines
    assert "MCP tools/list from modern-host/1: protocol 2026-07-28, extensions io.modelcontextprotocol/skills" in lines
    assert any(line == "MCP initialize from apps-host/1: MCP Apps extension advertised" for line in lines)  # the old line stays


def test_the_log_line_is_bounded_and_carries_no_control_characters(host, caplog):
    caplog.set_level(logging.INFO)
    host.modern("server/discover", name="x\nINJECTED", capabilities={"extensions": {f"e{i}\r\n" + "z" * 200: {} for i in range(20)}})
    lines = [r.getMessage() for r in caplog.records if "MCP discover from" in r.getMessage()]
    assert len(lines) == 1 and "\n" not in lines[0] and "\r" not in lines[0] and len(lines[0]) < 500


@pytest.mark.parametrize("method,params", [("tools/list", {}), ("tools/call", {"name": "whoami", "arguments": {}})])
def test_a_legacy_request_with_another_modelcontextprotocol_meta_key_is_still_a_legacy_request(host, method, params):
    """2025-11-25 clients put ``io.modelcontextprotocol/related-task`` in ``_meta``: only the version key makes a request modern."""
    host.initialize(APPS_CAPABILITIES)
    plain = host.mcp(method, params)
    tagged = host.mcp(method, {**params, "_meta": {"io.modelcontextprotocol/related-task": {"taskId": "t1"}, "progressToken": 1}})
    assert tagged.status_code == 200 and "resultType" not in tagged.json()["result"]
    assert tagged.json()["result"].keys() == plain.json()["result"].keys()
    assert views_of({t["name"]: t for t in tagged.json()["result"]["tools"]}) == VIEW_TOOLS if method == "tools/list" else True
