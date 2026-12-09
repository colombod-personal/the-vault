# Spike: the Vault as an MCP app with the skills and events extensions (bead vault-liz)

The owner's ask (2026-12-09): "I want the MCP to graduate to something more interesting and become an MCP app so that the
consuming agent applications can potentially expose us from it directly, and give it support for the MCP skill and MCP event
extensions." This document is the spike: answers, not a build. The only code is `scratch/skills_resource_check.py`, a throwaway
check. Facts were read on 2026-12-09; the spec and the hosts move, so check them again before building.

## 1. What revision 2026-07-28 changes

Sources: the [changelog](https://modelcontextprotocol.io/specification/2026-07-28/changelog),
[lifecycle](https://modelcontextprotocol.io/specification/2026-07-28/basic/lifecycle) and
[Streamable HTTP](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/streamable-http) pages. The official
changelog compares with **2025-11-25**; this server speaks 2025-06-18 at newest (`PROTOCOL_VERSIONS` in `vault/api/mcp.py`), so the
gap is larger than the changelog says.

| Change | What it means for this server |
|---|---|
| No `initialize`, no `Mcp-Session-Id`; every request carries `_meta` `io.modelcontextprotocol/protocolVersion` and `.../clientCapabilities` | Good fit: the server is already stateless. The signed session id (`vault/api/mcp_session.py`), which carries "the client advertised the Apps extension", is replaced by reading the capabilities from each request. |
| `server/discover` is required (versions, capabilities incl. `extensions`, `serverInfo`, `ttlMs`, `cacheScope`) | New method. This is where the skills and events extensions are declared. |
| Every POST carries `MCP-Protocol-Version`, `Mcp-Method`, `Mcp-Name`, checked against the body (mismatch: 400, -32020) | New validation on every request. |
| GET stream, `Last-Event-ID`, server-initiated requests, `ping`, `logging/setLevel` removed; `subscriptions/listen` is a POST with a held-open SSE response | Nothing to remove here (the server sends nothing on its own). A held-open stream does not fit a 60 s function. |
| Elicitation and sampling become `InputRequiredResult` (`resultType: "input_required"`) | Not used by the Vault today. |
| Every result carries `resultType`; lists and reads carry `ttlMs`, `cacheScope`; resource-not-found is -32602 | Small changes to the `tools/list`, `resources/*` and `prompts/*` answers. |
| Old revisions: a dual-era server answers `initialize` with legacy semantics and modern `_meta` requests statelessly; an unsupported version is a 400 `UnsupportedProtocolVersionError` (-32022) | **Dual-era is possible and is the only safe route**: a modern-only server cannot be reached by legacy clients. |

Conclusion: moving to 2026-07-28 is additive (new `server/discover`, header checks, `_meta` capability reading) if the legacy path
stays as it is. The existing `initialize` log line and the signed session id stay for older hosts.

## 2. Which real hosts speak it, and advertise skills, events or apps

The [client matrix](https://modelcontextprotocol.io/extensions/client-matrix) rendered with its check-mark cells empty, so a blank
below means **not confirmed, not "unsupported"**.

**What the production log shows** (read-only, `vercel logs --environment production --since 7d`, 2026-12-09; 2,652 rows from
2026-12-02 16:18 to 2026-12-09 15:29 UTC, under the 5,000-row limit so nothing was cut off; counted by this spike and by a second
session, with the same result):

| Client in the `MCP initialize from` line | Connections | Apps extension |
|---|---|---|
| `codex-mcp-client` 0.171.0, 0.173.0, 0.174.0 (alpha builds) | 15 | not advertised (all 15; each also got the compact tool list) |
| `mcp` 0.1.0 (a generic client) | 4 | not advertised |

What this window **cannot** show: claude.ai and ChatGPT did not connect at all in these 7 days, so the only record of them is the
older lines in `docs/mcp-apps.md` (October: claude.ai, 25 lines; ChatGPT `openai-mcp/1.0.0`, advertised the Apps extension). The
log line records only the client name, version and the Apps extension; **it does not record the protocol revision, nor whether a
client advertises the skills or events extensions**, so those columns cannot be read from this log. To learn them the server would
log them first (a one-line change, for the build bead). Claude Code, Cursor and Copilot do not appear in the window.

| Host | Protocol revision | Skills over MCP | Events | MCP Apps (`ui://`) |
|---|---|---|---|---|
| ChatGPT | Accepts `initialize` on Streamable HTTP **or** 2026-07-28 ([MCP events](https://developers.openai.com/plugins/build/mcp-events)); its server page names only 2025-06-18 | Matrix: "Partial" (detail not retrievable) | **Webhook only** (no poll, push, `gap`, `terminated`); needs `events/list`, `events/subscribe`, `events/unsubscribe`; "implements the draft Events spec" | Yes, in the Vault's own log and checks (`docs/mcp-apps.md`, 2026-10-08/09) |
| Claude Code | v2 runtime adds 2026-07-28 and falls back to v1 ([docs](https://code.claude.com/docs/en/mcp)) | Not mentioned | Not mentioned | `_meta.ui` views mentioned |
| claude.ai | "Rolling out soon" ([post](https://claude.com/blog/bringing-mcp-2026-07-28-to-claude)); no per-surface detail | Not confirmed | Not confirmed | Yes, in the Vault's own log (`docs/mcp-apps.md`) |
| Cursor | 2025-11-25 and older, still opens with `initialize`; staff 2026-09-25: "No timeline at the moment" ([forum](https://forum.cursor.com/t/mcp-client-cannot-connect-to-modern-only-2026-07-28-streamable-http-servers-legacy-initialize-rejected/172536)) | Not confirmed | Not confirmed | Not confirmed |
| GitHub Copilot (VS Code) | Not confirmed | VS Code 1.147+ loads `skill://` skills from MCP servers, setting `chat.agentHost.mcpSkills.enabled` ([post](https://techcommunity.microsoft.com/blog/azuredevcommunityblog/skills-over-mcp-are-now-available-in-vs-code/4574580), 2026-11-18) | Not confirmed | A search snippet of a GitHub changelog says yes; the page was not fetched |
| Codex | Not documented; the log lines do not carry it | Not documented | Not documented | **No**: not advertised in all 15 connections of 2026-12-02 to 12-09 |

Two things follow. A modern-only server would lock out Cursor today. And the only host with a **confirmed** events path is
ChatGPT, by webhook; no host was confirmed to call `events/poll`.

## 3. Can the 8 SKILL.md files be served unchanged?

The [skills extension](https://modelcontextprotocol.io/extensions/skills/overview) (SEP-2640, Final; needs 2026-07-28 `_meta`)
wants `skills/list` (paged), `skills/get {uri}` and `resources/read`; each entry is `{uri, frontmatter (all fields, unchanged),
resources}` where `resources` is a manifest of `{uri, digest "sha256:...", size}` for `SKILL.md` and every supporting file,
computed from the bytes served. URI: `skill://<name>/SKILL.md` (SHOULD). Rules: frontmatter has `name` and `description`; the
directory name equals `name`; at most 512 files and 16 MiB per skill.

`scratch/skills_resource_check.py` ran against `skills/` on this commit: **all 8 pass**, with no problem found.

| Skill | Files | Bytes | Description length (limit 1024) |
|---|---|---|---|
| archidekt-deck-helper | 1 | 7,200 | 307 |
| collection-analyst | 1 | 24,436 | 889 |
| deck-upgrader | 1 | 10,400 | 312 |
| expert-council | 1 | 13,637 | 397 |
| interaction-explainer | 1 | 3,706 | 290 |
| rules-judge | 1 | 6,002 | 288 |
| shopping-assistant | 1 | 7,362 | 270 |
| vault-attribution | 1 | 4,429 | 288 |

Also true: every `metadata` value is a string, so the `vault-tools` key survives as-is. The 77 KB total is far inside the limits.
So yes: served unchanged, with the digest manifest computed at build time from the same bytes the plugin ships (one source of
truth; the plugin stays as the fallback). Two things the spike did not settle: the `agentskills.io` `name` rules were not fetched
(the script used the common ones: lowercase, hyphens, at most 64), and how a host treats `metadata.vault-tools` when the tools are
reached through `vault_tools`/`vault_call` rather than named tools.

## 4. Events: what matters to a player, and what each delivery mode costs

The [events extension](https://modelcontextprotocol.io/extensions/events/overview) (SEP-3415, Beta, needs 2026-07-28): `events/list`
declares events with the delivery modes each supports; `events/poll` is stateless on the server (cursor in, events and a new
cursor out); `events/subscribe` registers a webhook (https URL, a `whsec_` secret, a TTL, refresh before `refreshBefore`);
deliveries are signed (Standard Webhooks, HMAC-SHA256) and at-least-once; `events/stream` is a held-open SSE stream. The server
must verify a webhook endpoint, validate against SSRF and not follow redirects, and check authorisation at subscribe **and** at
delivery. (Only the first 100k of the SEP's 141k characters were read.)

### Events the server could offer (what exists today)

| Event | Source in the Vault today | Gap |
|---|---|---|
| A legality or ban change for a format | `legality_changes` (written by the daily catalog job; `vault/catalog_sync.py`) | None for "any card"; "only cards the person owns or has in a deck" is a join per request. |
| Price movement on owned cards | `price_snapshots` (one row per owned printing per day, integer cents) | Threshold and ranking logic is new; a per-person query must stay bounded (`maxEvents`). `oracle_prices` has no history. |
| An import finished | `imports` rows (kind `import`, `assistant`, `undo`), per person | Mostly the person's own action; useful when it was started from another app. |
| A new set | Catalog sets (`/api/v1/catalog/sets`) | An event row is new; the data is there. |

All four are derived from rows with a day or an id, so a poll cursor can be a (day or id) position: no new per-client server state.

### Cost per delivery mode on Vercel Hobby (60 s) over Postgres

| Mode | Fits? | What it costs |
|---|---|---|
| `events/poll` | **Yes** | No server state. One bounded indexed query per call. Needs a cursor format and a per-person scope check. The host decides how often to poll (`nextPollMs` is a hint from the server). No confirmed host calls it yet. |
| Webhook | Yes, with new state and new outbound traffic | A subscription table (principal, url, event, arguments, secret, TTL, verification status). Deliveries must be sent by the daily jobs (GitHub Actions or Vercel jobs), not held in a request. New: SSRF and redirect defences, endpoint verification, retries and `gap` bodies, secret storage, a cost line. **The only mode with a confirmed host (ChatGPT).** |
| `events/stream` (push) | **No** | A held-open response does not fit a 60 s function; it would need a different host. Not recommended. |

## 5. Privacy and the owner's earlier decision (desire A9)

A9 (2026-10-10): the Vault "does not reach out for now". Reading for each mode:

- **Poll**: the consuming app asks, the Vault answers. The Vault reaches out to nobody; A9 holds without question.
- **Webhook**: the Vault itself sends an HTTP request to an address the person's app gave it, on a subscription the person made.
  The request is the consuming app's, but the sender is the Vault. Whether that counts as "reaching out" is the owner's reading
  to make; this document does not assume it.
- **GDPR** (`docs/gdpr.md`): a subscription (url, secret, event, arguments, expiry) is personal data. If built, the table goes in
  `vault.privacy.personal_data` and `export_archive`, in `docs/gdpr.md` and `public/privacy.html`, and the person can list, edit
  and delete their subscriptions (an MCP tool and an API endpoint per the agent-first rule). Events carry only the person's own
  data, scoped by the signed-in user at subscribe time and again at delivery.

## 6. Recommendation, and the one question for the owner

1. **Skills first.** Cheapest, confirmed useful (VS Code today, ChatGPT partial), and already proven to work unchanged. It needs
   the 2026-07-28 request shape, so it comes with the dual-era step below.
2. **Dual-era protocol step** (additive, keeps every current host working): `server/discover`, header validation, `_meta`
   capabilities; the legacy `initialize` path stays. Impact is on the MCP endpoint only; the impact decision (N/8 live features)
   is for the build bead, not this spike.
3. **Events: poll first**, since it fits the host and needs no new state; but no host is confirmed to poll. Webhook is where the
   one confirmed host (ChatGPT) is, and it is the mode that touches A9.

**The one question for the owner (via the Chief of Staff):** is the Vault sending a signed webhook to an app the person has
connected, on a subscription the person made and can delete, inside "does not reach out for now"? Recommendation: no webhook
until the owner says yes; build skills and the dual-era step, and poll, and re-check the hosts then.

## 7. Not settled by this spike

- The production log was read for one 7-day window only (section 2): claude.ai and ChatGPT did not connect in it, and the log line does not record the protocol revision or the skills and events extensions, so those are unknown for every host.
- Host cells marked "not confirmed" above; the extension client matrix did not render its check marks.
- The rest of SEP-3415 (the last 41k characters) and agentskills.io's naming rules.
- The real hosts have not been tried against a prototype; that needs the owner's apps (a real-app row, `vault-wxy.7`).
