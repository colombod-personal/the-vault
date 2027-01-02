# MCP extensions: Skills and Events (bead vault-4q3.3)

The Vault's MCP server implements two extensions, so an assistant can discover its skills and hear about changes:

- **Skills** (SEP-2640, `io.modelcontextprotocol/skills`): `skills/list`, `skills/get`, `resources/read` of `skill://` files.
- **Events** (SEP-3415, `io.modelcontextprotocol/events`, Beta): `events/list`, `events/subscribe`, `events/unsubscribe`, as
  [the specification](https://github.com/modelcontextprotocol/ext-events/blob/main/specification/beta/events/events.mdx)
  has them, from revision 2026-07-28. Nothing outside the specification is offered.

## What a person can do (acceptance criteria)

1. In an assistant with the Vault connected that implements Events: "tell me when a card I own is banned" (or "when my deck
   changes", "when my collection changes"); it subscribes and later acts on the event without being asked to look.
2. In a host that loads MCP skills, the Vault's skills appear from the connector, without installing the plugin.
3. Stopping the monitoring stops delivery; disconnecting the Vault does too.

None is verified in a real app yet. After deploy each host must reconnect.

## Skills

`vault/mcp_skills.py` serves `skills/<name>/` as `skill://<name>/<file>`. Digests and sizes come from the bytes served. Not
offered: `resources/directory/read` (optional).

## Events

`vault/events.py` (subscribing), `vault/event_types.py` (what can be subscribed to), `vault/event_delivery.py` (sending and
retrying), `vault/webhook_sender.py` (the signed POST).

| Event | Fires when | Read from | Arguments |
|---|---|---|---|
| `collection.changed` | an import, an assistant's change, a move, a reset or an undo | `imports` | none |
| `deck.changed` | a saved deck's cards change | `deck_versions` | `deck_id` |
| `legality.changed` | a card in the collection changes legality | `legality_changes` | `format` |

Choices the specification leaves to the server:

- **Delivery mode: webhook only.** A serverless function cannot hold a push stream; `events/poll` and `events/stream` answer
  `Unsupported`.
- **No worker and no queue.** The cursor is a row id in a table that already exists. What is pending is sent after a request
  that changed something, and at every subscribe or refresh. A failed delivery is tried again no sooner than 30 seconds later,
  doubling, 5 attempts in all; the event is then abandoned and the next refresh answers `truncated: true`. So retries wait
  for such a request and can fall later than the schedule, and a legality change found by the daily job arrives at the next
  refresh or change.
- Before reading, the sender waits for writers in flight (a per-person advisory lock the writers share), because row ids are
  not committed in order.
- **Lifetime** 1 hour by default, 5 minutes to 24 hours; a request for no expiry gets 24 hours. 10 subscriptions a person,
  30 subscribe calls a minute, 8 sends at once across everyone (2 per account), about 8 seconds of delivery added to a change at most.
- Each event is retried on its own and later ones are not held back; the cursor stays before the oldest one still failing.
  With 3 events waiting for a retry the endpoint counts as down and new ones wait too. One that does not answer at all is left
  until the next time, so the person's other subscriptions are served.
- Not sent: `deliveryStatus` and `gap` envelopes (both optional here: `truncated` says events were skipped).
- A change whose row is removed before it is sent (old deck versions, a deleted deck, imports cleared by a reset) is not sent;
  the next refresh answers `truncated: true`. A deck deleted is not an event. A `deck.changed` the assistant caused itself
  is delivered too, so an instruction that edits decks on it can loop.

## Who can use it today

Events is a Beta extension. OpenAI's [MCP Events page](https://developers.openai.com/plugins/build/mcp-events) (read
2026-12-31) says ChatGPT implements an earlier draft, so ChatGPT and dots may not discover these events until they follow the
specification. No host has been tried: the tests run against `twins/webhook_receiver.py`.
