# MCP extensions: Skills and Events (bead vault-4q3.3)

The owner's ask (2026-12-31): "I want the mcp later of the vault server to implement the skill and events mcp extensions. This
will allow the agents like dot duet and muse to consume the skill directly", then "Focus on dot for the moment ... and
investigate if having mcp app would help dots work too (specially on some visdyalizarion)".

## What a person can do (acceptance criteria)

1. In a dot or a ChatGPT cloud chat with the Vault connected: "tell me when a card I own is banned" (or "when my Atraxa deck
   changes", "when my collection changes"); the dot subscribes and later acts on the event without being asked to look.
2. In Claude (hosts that load MCP skills), the Vault's skills appear from the connector, without installing the plugin.
3. Stopping the monitoring in the host stops delivery; disconnecting the Vault does too.

None is verified in a real app yet (see "Not verified").

## What the hosts do (read 2026-12-31)

| | Skills over MCP (SEP-2640, final) | Events (SEP-3415, beta) | MCP Apps views |
|---|---|---|---|
| OpenAI dots and ChatGPT | Not documented: OpenAI's pages ship skills inside the plugin (`plugins/the-vault-openai`) | **Documented**: webhooks only, on the draft wire format ([MCP Events](https://developers.openai.com/plugins/build/mcp-events)) | ChatGPT: yes. Dots: not documented, and see below |
| Claude | Documented ([Serve skills from your MCP server](https://claude.com/docs/connectors/building/skills)) | Claude Code only, in beta | yes |
| Meta Muse | not found | not found | not found |

**Do MCP Apps help dots?** Not today, as far as the sources go. OpenAI documents no widget support in a dot, and an open,
unanswered report says even OpenAI's own example widget shows "The widget is unavailable" in a dot while rendering in ChatGPT
([openai-apps-sdk-examples#269](https://github.com/openai/openai-apps-sdk-examples/issues/269); one report, not reproduced
by us). The Vault already has seven views (deck curve, combos, shopping list, ...) with a text answer behind each, so nothing
breaks in a dot either way. No new view is built for dots. To settle it: ask a dot connected to the Vault to run a deck's
statistics and see whether the `deck` view draws. A dot has its own computer, so it can also draw its own chart from the
numbers the tools return.

## Skills

`vault/mcp_skills.py` serves `skills/<name>/` as `skill://<name>/<file>`: `skills/list`, `skills/get`, `resources/read`, declared
as `extensions["io.modelcontextprotocol/skills"]` in `initialize` and `server/discover`. Digests and sizes come from the bytes
served. Not offered: `resources/directory/read` (optional). Skill files are not added to `resources/list`, which hosts do not
need (`skills/list` is the discovery).

## Events

`vault/events.py` (sending: `vault/webhook_sender.py`). Capability `events: {}` (what ChatGPT reads) and `extensions["io.modelcontextprotocol/events"]` (the
standard). `events/list`, `events/subscribe`, `events/unsubscribe` in both protocol eras.

| Event | Fires when | Read from | Arguments |
|---|---|---|---|
| `collection.changed` | an import, an assistant's change, a move, a reset or an undo | `imports` | none |
| `deck.changed` | a saved deck's cards change | `deck_versions` | `deck_id` |
| `legality.changed` | a card in the collection changes legality | `legality_changes` | `format` |

Choices, and why:

- **Webhook only.** Dots take nothing else, and a serverless function cannot hold a push stream. Poll is not offered yet.
- **Where ChatGPT's draft and SEP-3415 differ, ChatGPT wins**: `webhook-id` is the `eventId` (made unique per subscription),
  the callback error is `-32015`, the capability key is `events`.
- **No worker and no queue.** The cursor is a row id in a table that already exists. What is pending is sent after a request
  that changed something, and at every subscribe or refresh. A failed delivery is tried again no sooner than 30 seconds
  later, doubling up to 30 minutes; after 8 tries it is skipped and the next refresh answers `truncated: true`. A refresh does not restart the count
  unless the signing key changed. Before reading, the sender waits for writers in flight (a per-person advisory lock the
  writers share), because row ids are not committed in order. A legality change to a card not owned when it was checked
  is passed over, not delivered when the card is added. So a legality change found by the daily job arrives at the next refresh (at most 24 hours; 1 hour by default) or change.
- **Limits**: 10 subscriptions a person; lifetime 1 hour by default, 5 minutes to 24 hours, never unlimited; 30 subscribe calls
  a minute; about 8 seconds of delivery added to a change, at most; 8 sends at once across everyone.
- Events are a nudge to read again, not a history: a change whose row is removed before it is sent (a deck's versions past
  the newest 20, imports cleared by a collection reset) is not sent, and `truncated` does not say so.
- A deck deleted is not an event, and a `deck.changed` a dot caused itself is delivered too: an instruction that edits decks on
  `deck.changed` can loop.

## Not verified

- No real dot, ChatGPT or Claude has connected to this: the tests run against `twins/webhook_receiver.py`, which is OpenAI's
  documentation as read, not the live service.
- Claude's skills need the connector to answer revision 2026-07-28 (it does); Claude says new skills can take a day to show.
- After deploy each host must reconnect (claude.ai: reconnect; ChatGPT: rescan or re-add the app).
