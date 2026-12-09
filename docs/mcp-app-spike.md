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
| Every modern POST carries `MCP-Protocol-Version` and `Mcp-Method`; `Mcp-Name` is required only for `tools/call`, `resources/read` and `prompts/get`. Headers are checked against the body (mismatch: 400, -32020) | New validation, but it **must be era-aware**: a legacy request may have no `MCP-Protocol-Version` (a server may treat it as 2025-03-26) and has no `_meta` version. A dual-era server tells the eras apart by the body: a request with the modern `_meta` protocol version is modern and gets the header checks; `initialize` (and a request that carries a legacy session id) is legacy and is served as today. |
| GET stream, `Last-Event-ID`, server-initiated requests, `ping`, `logging/setLevel` removed; `subscriptions/listen` is a POST with a held-open SSE response | Nothing to remove here (the server sends nothing on its own). A held-open stream does not fit a 60 s function. |
| Elicitation and sampling become `InputRequiredResult` (`resultType: "input_required"`) | Not used by the Vault today. |
| Every result carries `resultType`; lists and reads carry `ttlMs`, `cacheScope`; resource-not-found is -32602 | Small changes to the `tools/list`, `resources/*` and `prompts/*` answers. |
| Old revisions: a dual-era server answers `initialize` with legacy semantics and modern `_meta` requests statelessly; an unsupported version is a 400 `UnsupportedProtocolVersionError` (-32022) | **Dual-era is possible and is the only safe route**: a modern-only server cannot be reached by legacy clients. |

Conclusion: moving to 2026-07-28 is additive (new `server/discover`, header checks, `_meta` capability reading) if the legacy path
stays as it is. The existing `initialize` log line and the signed session id stay for older hosts.

## 2. Which real hosts speak it, and advertise skills, events or apps

The [client matrix](https://modelcontextprotocol.io/extensions/client-matrix) (check marks are SVG; read from the page itself, after an
earlier pass read them as empty) lists, for the hosts that matter here: **Claude (web)**: Apps, Skills, Tasks; **Claude Desktop**:
Apps only; **Claude Code**: Skills, Tasks (no Apps); **VS Code GitHub Copilot**: Apps, Skills; **ChatGPT**: Apps, Skills "Partial",
Events "Webhook"; **Cursor**: Apps. **Codex is not listed.** Other clients list events too (fast-agent: "Poll, push"; OpenCode and
Docker Agent: "Push"; Hermes Agent, OpenClaw and Eve: "Webhook"), so "no host calls `events/poll`" is true only of the big hosts.
A matrix row says what a host claims, not what this server saw; the log below is what this server saw.

**What the production log shows** (read-only, `vercel logs --environment production --since 7d`, 2026-12-09, a rolling window that
moves every hour: about 2,650 rows from 2026-12-02 16:18 to 2026-12-09 15:29 UTC, under the 5,000-row limit so nothing was cut
off). Counts are "about": an independent pull an hour later (about 2,600 rows, 12-02 17:20 to 12-09 16:23) saw the same clients
but fewer Codex lines (0.174.0 six times; 0.171 and 0.173 had left the window).

| Client in the `MCP initialize from` line | Connections (this pull) | Apps extension |
|---|---|---|
| `codex-mcp-client` 0.171.0, 0.173.0, 0.174.0 (alpha builds) | about 15 | not advertised (each also got the compact tool list) |
| `mcp` 0.1.0 (a generic client) | 4 | not advertised |

What this window **cannot** show: claude.ai and ChatGPT did not connect at all in these 7 days, so the only record of them is the
older lines in `docs/mcp-apps.md` (October: claude.ai, 25 lines; ChatGPT `openai-mcp/1.0.0`, advertised the Apps extension). The
log line records only the client name, version and the Apps extension; **it does not record the protocol revision, nor whether a
client advertises the skills or events extensions**, so those columns cannot be read from this log. To learn them the server would
log them first (a one-line change, for the build bead). Claude Code, Cursor and Copilot do not appear in the window.

| Host | Protocol revision | Skills over MCP | Events | MCP Apps (`ui://`) |
|---|---|---|---|---|
| ChatGPT | Accepts `initialize` on Streamable HTTP **or** 2026-07-28 ([MCP events](https://developers.openai.com/plugins/build/mcp-events)); its server page names only 2025-06-18 | Matrix: "Partial": skills are imported **once, as a snapshot, when the plugin is submitted** ("Scan Tools"); ChatGPT and Codex "do not fetch these files from your MCP server at runtime" (search snippet of [the MCP server page](https://developers.openai.com/plugins/build/mcp-server); the section itself could not be fetched); one community report of the import not working is unresolved | **Webhook only**, and **reported, unconfirmed** to be limited to Work chats and workspace-controlled plugins (the independent review read this on the OpenAI page; this spike did not re-read it); no poll, push, `gap`, `terminated`; needs `events/list`, `events/subscribe`, `events/unsubscribe`; "implements the draft Events spec" | Yes, in the Vault's own log and checks (`docs/mcp-apps.md`, 2026-10-08/09) |
| Claude Code | v2 runtime adds 2026-07-28 and falls back to v1 ([docs](https://code.claude.com/docs/en/mcp)) | **Yes, public beta**, "Use skills from MCP servers" in the same page (matrix: Skills, Tasks, no Apps) (v2.1.331+, a recent model; 100 skills per server, 100 KB per text file, 400 KB per skill; an admin must enable it on Team and Enterprise; not in cloud sessions, `claude -p`, the Agent SDK or GitHub Actions). Also in the Desktop app's Code tab, **not** for connectors or `claude_desktop_config.json` servers | Not mentioned | `_meta.ui` views mentioned |
| claude.ai | "Rolling out soon" ([post](https://claude.com/blog/bringing-mcp-2026-07-28-to-claude)); no per-surface detail | Matrix (Claude web): Skills | Matrix: not listed | Yes, in the Vault's own log (`docs/mcp-apps.md`) and the matrix |
| Cursor | 2025-11-25 and older, still opens with `initialize`; staff 2026-09-25: "No timeline at the moment", and still no update on 2026-11-17 ([forum](https://forum.cursor.com/t/mcp-client-cannot-connect-to-modern-only-2026-07-28-streamable-http-servers-legacy-initialize-rejected/172536)) | Matrix: not listed | Matrix: not listed | Matrix: Apps |
| GitHub Copilot (VS Code) | Not confirmed | VS Code 1.147+ loads `skill://` skills from MCP servers, setting `chat.agentHost.mcpSkills.enabled` ([post](https://techcommunity.microsoft.com/blog/azuredevcommunityblog/skills-over-mcp-are-now-available-in-vs-code/4574580), 2026-11-18) | Matrix: not listed | Matrix: Apps (a GitHub changelog snippet agrees) |
| Codex | Not documented; the log lines do not carry it | Not documented | Not documented | **No**: not advertised in all 15 connections of 2026-12-02 to 12-09 |

Two things follow. A modern-only server would lock out Cursor today. And among the big hosts the only confirmed events path is
ChatGPT, by webhook (reported, unconfirmed: only in Work chats and workspace-controlled plugins); smaller clients list poll or push.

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

## 4. Events: is anything worth building today? No.

The [events extension](https://modelcontextprotocol.io/extensions/events/overview) (SEP-3415, Beta, needs 2026-07-28) offers
`events/poll` (stateless: cursor in, events and a new cursor out), signed webhooks (a subscription with a secret and a TTL, an
endpoint the server must verify and defend against SSRF) and a held-open `events/stream` (which does not fit a 60 s function).
The owner's direction (2026-12-09, their words): "if webhooks are contemplated by the mcp events extension we might do signed
webhooks (but if we have events, at this point do we have any events worth pushing? my request was to make sure the extension
and mcp protocol are modernised, but not to push for things we do not need, remember the principle of frugality)".

| Candidate event | Data exists today | Why not now |
|---|---|---|
| A legality or ban change | `legality_changes` | No host of the big ones polls; ChatGPT takes webhooks only (reported limited to Work chats); no player has asked |
| Price movement on owned cards | `price_snapshots` (daily, per owned printing) | Same, plus a new threshold and per-person ranking to design |
| An import finished | `imports` | Mostly the person's own action |
| A new set | catalog sets | Same as the first row |

Poll would cost no server state and no outbound traffic; a webhook would cost a subscription table (personal data: it would
then join `vault.privacy.personal_data`, `export_archive` and `docs/gdpr.md`), outbound delivery from the daily jobs, endpoint
verification and SSRF defences, and it is the one mode where the Vault itself sends a request (desire A9, "does not reach out for
now").

**Recommendation: build no events and no webhooks now**, and declare no events capability in `server/discover`, so no host sees a
promise the server does not keep. **What would revive it** (all three): (1) a real player request for a notification, recorded in a
bead or a public issue in their words; (2) a host confirmed, in its docs, the matrix or the production log, to consume the mode we
would build, poll first; (3) for a webhook, the owner's reading of A9. Nothing in this section changes what the Vault stores.

## 5. Privacy and desire A9

With no events built, the Vault sends nothing to anyone and stores no subscription: no new personal data, nothing to add to
`docs/gdpr.md`.

## 6. How much of the skill content must be vendored in the plugins, and can the hosts get it over MCP alone?

The question (owner, 2026-12-09): "there is the need to understand then how much of those skills needs to be vendored in the
plugins for chatgpt and claude for example, can they discover and get the skills guidance via just the mcp?"

### What the server returns today (read from the code on this commit)

| Channel | What it carries | Size |
|---|---|---|
| `initialize` result `instructions` | How to start, grounding rules, provenance, the preview-before-change rule | 10,257 characters (plus a 476-character note for a compact-tool-list client) |
| `prompts/list`, `prompts/get` | 10 prompts: `vault_start` and one per flow (`rules_judge`, `explain_interaction`, `upgrade_deck`, `shopping_help`, `council_review`, `evaluate_deck`, `import_collection`, `organise_collection`, `reset_or_undo`) | 7.6 to 9.5 KB each; each carries the flow's steps and the grounding rules |
| Tools | 85 tools; `council_brief` and `expert_brief` return the council's panel and each expert's full brief (14 briefs, 1.8 to 3.9 KB each, plus the chair's procedure) | |
| `resources` | Only the 7 `ui://` views | |
| Every tool answer | A `provenance` block on third-party data | |
| `skills/*` | **Nothing yet** (section 3: the 8 files could be served unchanged) | 77 KB in 8 files |

### What the hosts do with it (sources in the research notes of the bead; "not confirmed" means no source found)

| Host | `instructions` | `prompts` | `resources` | Skills over MCP | Plugin-defined agents |
|---|---|---|---|---|---|
| Claude Code | Used, **cut at 4,096 characters** (2,048 before v2.1.296) ([docs](https://code.claude.com/docs/en/mcp)) | To the person, as `/server:prompt`; not to the model on its own (not confirmed) | Model can list and read them (`ui://` excluded) | Yes, public beta (section 2) | Yes, `agents/*.md` in a plugin ([docs](https://code.claude.com/docs/en/sub-agents)) |
| ChatGPT | Used; OpenAI says "keep the most important details in the first 512 characters" ([docs](https://developers.openai.com/plugins/build/mcp-server)); a hard cut is not confirmed | Not confirmed | Only for UI components | Snapshot import at submission, unconfirmed for this server | Not confirmed |
| Codex | Used; same 512-character advice ([docs](https://learn.chatgpt.com/docs/extend/mcp.md?surface=cli)) | Not confirmed | Not confirmed | Same snapshot note; not confirmed | Agents are standalone TOML files; plugin shipping not stated |
| claude.ai chat, Claude Desktop chat | Not confirmed | An older support article snippet says prompts and resources are supported; how they show was not confirmed | Same snippet | Matrix: Claude (web) lists Skills, Claude Desktop does not; how claude.ai surfaces them was not confirmed; Claude Code docs exclude connectors in Desktop | Not confirmed |

**A finding the owner did not ask for but which matters here.** `instructions` is 10,257 characters; Claude Code reads the first
4,096 and ChatGPT's own advice is the first 512. The rules for destructive actions come early and are inside Claude Code's window
(reset the collection: a confirmation first, at about character 1,930; sign out: confirm only after a yes, at about 2,770). But
the general rule, "tools that change something first return a preview: show it, and run the change only once the person has said
yes" sits at about character 9,890 (the import-specific preview at about 9,060), and the provenance rule at about 4,050. So the
general preview rule is outside Claude Code's window and far outside ChatGPT's 512. Whatever the plugin vendors, a host reading the
connector alone may not see it. Reordering `instructions` so the general data-changing and grounding rules come first, and keeping
the whole under 4,096 characters, is a small change with no new surface; it helps every host without any plugin.

### Per skill: served by MCP alone, what is lost, what stays vendored

"Today" is what the server serves now through prompts and tools. "Loss" is what a person would miss if only MCP were used.

| Skill (size) | Served by MCP alone today | Loss without the plugin | Recommendation |
|---|---|---|---|
| `rules-judge` (6.0 KB) | Prompt `rules_judge`, the rules tools, `expert_brief` judge | The model is not told by the host to use it when a rules question comes up: prompts are chosen by the person; a skill's `description` is what lets a host load it on its own | Serve as `skill://rules-judge`; keep vendored until Claude Code and ChatGPT are checked |
| `interaction-explainer` (3.7 KB) | Prompt `explain_interaction` | Same (no automatic trigger) | Same |
| `deck-upgrader` (10.4 KB) | Prompt `upgrade_deck`; the upgrade and validate tools enforce the budget in code | Same; the budget is enforced by the server, so nothing safety-relevant is lost | Same |
| `shopping-assistant` (7.4 KB) | Prompt `shopping_help` | Same | Same |
| `archidekt-deck-helper` (7.2 KB) | Prompt `evaluate_deck` | Same | Same |
| `expert-council` (13.6 KB) | Prompt `council_review`, tool `council_brief` (panel, briefs, chair's procedure) | The chair's procedure runs in one model context; with agents each expert has a separate context (see agents below) | Same; keep the agents vendored |
| `collection-analyst` (24.4 KB, the largest) | Three flows have prompts (`import_collection`, `organise_collection`, `reset_or_undo`); the rest (value, P&L, spares, sharing, small edits) is only in `instructions` and tool descriptions | The largest gap: roughly the non-flow part of 24 KB has no prompt | Serve as a skill; this is the one where MCP alone is weakest today |
| `vault-attribution` (4.4 KB) | Yes: `instructions`, every prompt and the `provenance` block on every tool answer | Almost nothing: the rule travels with the data | Serve as a skill (the extension needs it listed) but no host needs it vendored |

The test `tests/test_capabilities.py` checks that each prompt names the same tools as its flow. **Nothing checks that a prompt carries
the skill's other rules, so "the prompt is equivalent to the skill" is not shown**, only "the flow's tools match".

### Per agent: can MCP alone replace it?

The plugin's agents (`plugins/the-vault/agents/`) are a **separate build** of `agents/*.md`: the generator writes an explicit `tools:` list of
`mcp__plugin_the-vault_the-vault__<tool>` names into each, where the source files carry a `vault-tools:` list. That list is what a
brief served over MCP cannot enforce.

No host is confirmed to take a **subagent definition** from MCP: the skills extension carries skills, not agents, and Claude Code
runs plugin agents only from a plugin. All 14 are, however, **served as briefs** by `expert_brief` (and the council panel by
`council_brief`), which any host that can call tools can use.

| Agents | Served by MCP alone | Lost if only MCP is used | Recommendation |
|---|---|---|---|
| Council seats: `vault-judge`, `vault-devils-advocate`, `vault-synergy-analyst`, `vault-collection-analyst`, and the format experts `vault-commander-expert`, `vault-casual-table`, `vault-limited-expert`, `vault-pauper-expert`, `vault-pioneer-expert`, `vault-standard-expert`, `vault-two-headed-giant-expert` (11) | Yes: brief by id; panel chosen by format and goal | A separate context and independent view per expert, parallel delegation, a per-agent tool allow-list (`vault-tools`), and model choice. With a brief the same model plays each part in one context, which is weaker for "independent views" and the devil's advocate | Keep in the Claude Code plugin (the one host confirmed to run plugin agents); other hosts use the briefs |
| Workers: `vault-deckbuilder`, `vault-buyer`, `vault-curator` (3) | Yes: brief by id | Same, plus the isolation of a long job from the main chat | Keep in the Claude Code plugin; others use the briefs |

### What this means for the plugin

- **Nothing can be removed today.** The skills extension is not built, ChatGPT's import is unconfirmed for this server, and claude.ai
  chat is listed for Skills in the matrix but how it uses a connector's skills was not confirmed (Claude Desktop is not listed).
- **What can shrink, after the host checks below:** the vendored `skills/` in the Claude Code plugin (the host consumes
  `skill://` over MCP, with the limits above), and in the ChatGPT package if "Scan Tools" imports them. The 14 agents stay: no
  host takes them from MCP.
- **The cheapest thing that helps every host now** is the `instructions` reorder above. It needs no plugin and no new protocol.

### Checks only the owner's apps can settle (one request through the Chief of Staff, one session at a time)

1. **claude.ai chat, Claude Desktop chat and ChatGPT, connector only (no plugin), fresh chat:** ask "save this deck from <link>" and
   "delete my deck". Does the assistant show a preview and wait for a yes? (Tests whether the general preview rule, at about character 9,890, is honoured by a host that does not read that far.) Then open
   the prompt picker: are the 10 Vault prompts listed?
2. **Claude Code 2.1.331 or later, MCP skills on, connector only**, after a prototype serves `skill://`: do the 8 skills appear as
   `/<server>:<skill>` (Claude Code prefixes connector and plugin servers, for example `claude_ai_Docs:pdf`; read the real prefix), and does a rules question trigger `rules-judge` by itself?
3. **ChatGPT "Scan Tools" on a prototype:** are the 8 skills imported, and does a fresh chat use them?
4. **Codex:** do `prompts` or `resources` appear?

## 7. Recommendation (smallest set that serves what the Vault needs)

The owner's aim: modernise the protocol and the extensions, "but not to push for things we do not need" (frugality). In order:

1. **Reorder and trim `instructions`** (data-changing and grounding rules first, under 4,096 characters). Smallest change, every host.
2. **Move the endpoint to also speak 2026-07-28** (dual-era: `server/discover`, header checks, `_meta` capabilities; `initialize`
   and the signed session id stay for older hosts). Log the protocol revision and the extensions each client advertises on
   `initialize`/`server/discover`, so the next spike reads facts instead of searching. The owner asked for this modernisation.
3. **Serve the 8 skills under the skills extension**, only after step 2 (the extension needs the 2026-07-28 request shape) and after
   owner-app check 2 (Claude Code, MCP skills, a prototype) passes. It benefits Claude Code only until check 3 (ChatGPT "Scan Tools"
   import, unverified) passes. The 8 files are shown to work unchanged; the plugin stays as the fallback until the checks pass,
   then it shrinks.
4. **Events and webhooks: do not build** (section 4), with the three-part trigger that revives them.

The impact decision (N/8 live features) belongs to the build bead; steps 1 and 3 add; step 2 touches the MCP endpoint only.

## 8. Not settled by this spike

- The production log was read for one 7-day window only (section 2): claude.ai and ChatGPT did not connect in it, and the log line
  does not record the protocol revision or the skills and events extensions, so those are unknown for every host.
- Host cells marked "not confirmed" (the matrix says what a host claims, not what it does with this server); several OpenAI and Anthropic
  pages were seen only as search snippets (marked above).
- The rest of SEP-3415 (the last 41k characters) and agentskills.io's naming rules.
- Whether a prompt is equivalent to its skill (only the tools are tested), and every item of the owner-app checks above.
