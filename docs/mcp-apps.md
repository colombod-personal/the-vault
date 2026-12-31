# MCP Apps views

The Vault can show small interactive pages inside the chat of hosts that support
[MCP Apps](https://github.com/modelcontextprotocol/ext-apps) (the `io.modelcontextprotocol/ui` extension,
stable 2026-01-26): the host fetches a `ui://` page, shows it in a sandboxed frame next to the tool's result,
and the page can call the Vault's tools back through the host. Hosts without support ignore all of this and
show the tool's normal text answer, which has the same information.

| View (`ui://vault/...`) | Tool | What it shows |
|---|---|---|
| `card` | `get_card_oracle` | The card image (whole, artist credited), Oracle text, price (dated), legalities, Tagger tags labelled as opinion, rulings on request (calls `get_rulings`) |
| `deck` | `deck_stats` | Mana curve, roles, color identity, estimated cost, unknown cards. **Legality is shown on opening** (calls `deck_legality` for the deck's own format, or asks for one; all 20 formats the server checks), and a "Find combos" button (calls `find_combos`, attributed to Commander Spellbook). Works for a saved deck (`deck_id`) and for pasted text |
| `combos` | `find_combos` | Combos in the deck and combos one card short, each with its cards, what it produces, Commander Spellbook's description and a link to its page; the tool's limits ("finding none does not mean there are no infinite combos") are shown. When the answer carries `possible_loops` (`include_possible_loops`) the view shows it under its own heading, "Possible loops: the Vault's reading, not Commander Spellbook's", with the steps, the arithmetic and what it assumes; when Spellbook could not be asked it says so instead of "0 combo(s)" |
| `upgrades` | `find_upgrades` | Candidates per role with prices; each add is **paired with a cut** (the least-played card is suggested, changeable) and shows the **price difference** of the swap; "Check this plan" calls `validate_deck_changes` and shows the net price change and the deck's cost before and after; the **budget slider re-calls the validator** for the plan and `find_upgrades` for new candidates (the plan is kept). Works for a saved deck (`deck_id`) and for pasted text |
| `steps` | `present_steps` | A numbered walkthrough; each step's cited rules expand to their verbatim text, unknown rule numbers are flagged |
| `shopping` | `shopping_list` | The list with dated prices, a copy button, **a download as a text file** (a Blob link made in the page; if the host blocks downloads the text stays on screen and the page says so), a chooser when the tool returns several store formats, and the notes about stores |
| `printings` | `update_owned_cards`, `show_owned_printings` | Printing pictures and the choice of printing (#205) |

## How it works here

- `tools/list` gives each such tool `_meta.ui = {resourceUri, visibility: ["model", "app"]}` **only to a client that
  advertised the extension** (#50, #51). The specification says clients advertise it in `initialize`
  (`capabilities.extensions["io.modelcontextprotocol/ui"] = {"mimeTypes": ["text/html;profile=mcp-app"]}`) and that
  servers "SHOULD check client capabilities" and keep a text fallback. The server is stateless, so what the client said
  comes back in a signed `Mcp-Session-Id` returned by `initialize` (`vault/api/mcp_session.py`: a version, two bits (the
  extension, and whether the client gets the compact tool list of `docs/plugin-delivery-and-testing.md`), a
  random part and an HMAC under the server secret; no person, no token, nothing stored). Streamable HTTP clients send
  it on every later request. **Fail open:** a request with no session id (a client that ignores ids, or a connection from
  before this existed) or an id that does not verify is treated as "unknown" and gets the view links exactly as before. Only
  an id this server signed, saying the client connected without the extension, hides them. A host without the
  extension gets the same tools and the same text answers, only without `_meta.ui`. `initialize` logs one line per
  connection (`MCP initialize from <client>/<version>: MCP Apps extension advertised|not advertised`: name and version only), so the
  log shows what each real host says.
- **Two protocol eras, one endpoint** (vault-4q3.2; `vault/api/mcp_modern.py`). The endpoint answers the 2026-07-28 revision as well
  as 2025-06-18 and older. A modern request has no `initialize` and no session id: it carries the version, the client and its
  capabilities in `_meta` and the headers `MCP-Protocol-Version`, `Mcp-Method` and (call, prompt, read) `Mcp-Name` (plain, or
  `=?base64?...?=`). The era is told by the body (modern `_meta`, or `server/discover`), never by one header; `initialize`, a request
  with no modern `_meta` and a batch are served as before. A header that disagrees with the body is `400` `-32020`; an unknown
  version `400` `-32022` with the supported list; an unknown method `404` `-32601`. Results carry `resultType`, and the lists
  `ttlMs` (60 s) and `cacheScope` `private`. Only `io.modelcontextprotocol/protocolVersion` in `_meta` (or `server/discover`) makes a body modern; other `io.modelcontextprotocol/` keys (such as `related-task`) stay legacy. `supportedVersions` and the `-32022` `supported` list include the legacy versions, but a per-request (modern) call naming one of them gets `-32022` again: those versions are spoken with `initialize`. **Which hosts are offered the views does not change**: in the modern era the same
  rule reads the capabilities of the request instead of the signed id. `initialize`, `server/discover` and `tools/list` (modern) log
  `MCP <method> from <client>/<version>: protocol <revision>, extensions <names>`. Skills and webhook events are built (vault-4q3.3, `docs/mcp-extensions.md`); tasks are not.
- **Enforcement is on by default** (#50, #51; `MCP_APPS_REQUIRE_CAPABILITY=0` turns it off). It was switched on once the
  production log showed both hosts advertising the extension: claude.ai (25 initialize lines) and ChatGPT
  (`openai-mcp/1.0.0: MCP Apps extension advertised`, 2026-10-08 20:35 UTC).
- **Risk to watch after a deploy:** a host that renders the views but does not advertise the extension would lose them after
  reconnecting. The matrix below says which hosts were seen to render; re-check each after the release (reconnect the
  connector first: hosts keep the tool list from when they connected) and read the log line above.
- `resources/list` and `resources/read` serve the pages (`text/html;profile=mcp-app`) with `_meta.ui.csp`:
  no network at all, except `resourceDomains: ["https://cards.scryfall.io"]` for the card image. Nothing else
  is loaded: no scripts, fonts or stylesheets from elsewhere. The same domains are also under ChatGPT's own key,
  `_meta["openai/widgetCSP"]` (`resource_domains`, `connect_domains`), and the policy is on the listing as well as on the page.
  `tests/test_mcp_apps.py` fails if a page names a host its policy does not declare (or the policy declares one the page never
  names), and `tests/test_mcp_apps_run.py` reads back every picture a view draws on real tool answers.
- **A view's address carries a digest of its page and its policy**: `ui://vault/card-1a2b3c4d`. OpenAI: "Treat the resource URI as
  a cache key. When you make a breaking change to the HTML, JavaScript, or CSS, publish a new URI and update every tool that
  references it" ([Apps SDK, Add UI](https://developers.openai.com/apps-sdk/build/chatgpt-ui)). #446 changed the policy under
  an unchanged address. The address from before (`ui://vault/card`) and any older digest are still served (with the current
  page), so a host that kept a tool list from an earlier release does not break.
- Each page does the handshake (`ui/initialize`, then `ui/notifications/initialized`), receives
  `ui/notifications/tool-input` and `ui/notifications/tool-result`, reports its size
  (`ui/notifications/size-changed`), applies the host's theme, calls tools with `tools/call` and opens links
  with `ui/open-link`. It only listens to messages from its parent frame.
- The pages are in `vault/api/mcp_ui.py` (plain HTML and JS, no build step, about 4 KB of shared code plus
  each view).

## Rules the views keep

- **Provenance is always shown.** Every view ends with a footer listing the result's `provenance` blocks (source,
  origin, date, version, link), what the Vault computed and from which inputs, the Fan Content notice when a
  block carries it, and that the Vault is not produced or endorsed by Scryfall, Wizards or the sources.
- **Text only.** Data from tool results is inserted with `textContent`; no `innerHTML`, `eval`, `fetch`,
  storage or navigation (`tests/test_mcp_apps.py` fails on any of them). Links go through the host.
- **Card images** are Scryfall's own link, shown whole with the artist and "Image: Scryfall"; never cropped.
- **Nothing is invented in the UI.** Numbers come from tool output; prices carry their date; roles are
  labelled as a community's opinion; popularity is not presented as power.

## Pictures in the ChatGPT desktop app (2026-10-11, bead vault-eb1)

What the owner saw: grey boxes with a picture icon beside each card in ChatGPT's own answer ("Sliver Swarm: optimized Commander
tuning", "Key interactions verified"). Read from the installed app (`app.asar`, build 26.1007) and its logs, on the owner's PC:

- Those rows are the **assistant's own answer layout**, not a Vault view. The app draws a remote picture in an answer only when
  the signed-in client gets `safe: true` from ChatGPT's `POST /ecosystem/url_safe` for that link (links on openai.com, chatgpt.com
  and chat.com skip the check), and never when external egress is restricted (the app's code ties that to Lockdown Mode);
  otherwise it shows its grey "Image unavailable" box. A view's policy has no say in that, so no change to `resourceDomains` can
  fix it, and the Vault cannot make ChatGPT accept `cards.scryfall.io` links in an answer's text. Which of the two applied to the
  owner's chat could not be read from the PC: the `url_safe` answer is not logged.
- **The views do load Scryfall pictures in this app.** The app's reader of a view's policy (`function W` in the bundle) takes
  `_meta.ui.csp.resourceDomains`, then `_meta["openai/widgetCSP"].resource_domains`: the Vault declares both. The app's MCP-app
  sandbox cache on the same PC holds three Scryfall card JPEGs (Lavabelly Sliver, Sliver Queen, Harmonic Sliver: HTTP 200,
  `image/jpeg`, byte counts equal to the cached files, JPEG headers) written at 05:26 BST on 2026-10-11 by a Vault view that the
  app's log shows running (`server=the-vault`). The app logs every console warning and error a view's sandbox raises (first 50 per
  view); across 2026-10-06 to 2026-10-11 that log holds 139 warnings (two iframe-sandbox notices) and no error: no view was
  blocked by its policy in any of those runs, including the ten views the chat of 03:41 BST opened (`server=codex_apps`, the app's own connector for the Vault).
- Scryfall's image server answers HTTP 403 `restricted` to any User-Agent containing `ChatGPT`, `GPTBot` or `OAI-SearchBot`
  (checked with curl, 2026-10-11) and 200 to browser and Electron User-Agents. If ChatGPT ever fetches a card picture on a
  person's behalf from its own servers, Scryfall refuses it. This was not seen happening; it is a second reason not to count
  on pictures written into an answer.
- What the Vault does about it: the server instructions tell the assistant to show pictures only through the views and
  otherwise to name the card and link its Scryfall page, never to write picture links into the answer.

## Checked, and not checked

Checked on 2026-10-04:

- All seven pages parse as JavaScript (`node --check`, in the tests) and pass the safety checks above.
- Each view is also **run** (`tests/test_mcp_apps_run.py`, `tests/mcp_view_harness.js`): its script executes under node
  against a small DOM stub and a fake host, on what the real tools answered (a saved deck by `deck_id` and a pasted list), and
  the tests read what a person would see and which tools the view called with which arguments (legality on opening, combos,
  pairs and deltas, the budget slider re-calling `validate_deck_changes` and `find_upgrades`, copy and download). A stub is not a
  browser: no layout, no CSS, no real sandbox; the browser run below is the check for those.
- The capability check is tested with the client twin (`twins/mcp_client.py`, `tests/test_mcp_apps_capability.py`):
  advertised, not advertised, no session id, forged ids, odd capability shapes, batches. The twin sends the payload the
  specification gives; **the payloads claude.ai and ChatGPT really send have not been captured yet** (the log line above
  will show them), so the twin is the specification's client, not yet a recording of a real one.
- Export (#55): the specification lists no download request and does not mention `allow-downloads` for the host's frame, so the
  page makes a Blob link itself; whether a given host's sandbox allows it is not known until tried in each host.
- A small test host (a page that speaks the host side of the protocol, in a sandboxed frame) drove every view in a
  real browser: the handshake, tool-input and tool-result, size reports, `tools/call` for the legality check,
  the plan validator and rulings, light and dark themes, and the real Scryfall image loading.
- The wire format follows the published specification (ext-apps `2026-01-26`).

Checked in a real host so far: Claude on the web (below). The specification and this implementation were read, not run against ChatGPT,
VS Code, Cursor or Goose. Their rendering, CSP handling and quirks may differ; the matrix below stays empty until
someone has opened a view in each.

| Host | View renders | Tool calls from the view | Notes |
|---|---|---|---|
| Claude (web, claude.ai) | **yes**: `shopping`, `deck` (2026-10-06); `deck`, `card`, `upgrades` again on production with the demo account on 2026-10-08 | **yes**: in `upgrades`, moving the budget slider ($15 to $50) and ticking a card gave a plan (add Mind Stone, cut Frenzy Sliver), and 'Check this plan' ran the Vault's validation from inside the view: 'Valid. The adds cost $0.21 of $50.00; the deck has 100 cards', '$674.57 before, $674.48 after', with its 'Computed by The Vault' line (2026-10-08) | Views appear inline under the tool call. 2026-10-08, https://claude.ai/chat/92c6b5c3-211f-412c-b9d9-078f43344b26: the deck panel (header 'Sliver Swarm (demo), Commander, Commander: Sliver Overlord, 100 cards, colour identity WUBRG', statistics, mana curve, roles marked as a community's opinion), the card panel (picture, 'Illustrated by Chris Rahn. Image: Scryfall.', a dated price 'not a store's price today', legal-in chips, Tagger tags 'community opinion, not rules', a rulings button, a Scryfall link, the source footer), and the upgrade view. Screenshots: `docs/screenshots/claude-deck-dashboard-2026-10-08.jpg`, `claude-card-panel-2026-10-08.jpg`, `claude-upgrades-2026-10-08.jpg`, `claude-upgrades-check-plan-2026-10-08.jpg`. `steps`, the phone layout and Claude desktop are not yet checked (#56) |
| Claude: the `printings` view (#205) | **yes** (2026-10-08) | **yes**: tapping a printing composes the message 'For Sol Ring: it's the Commander 2021 #263, non-foil.' in the chat box (claude.ai shows its own caution banner for prompts a view composes) and sending it ran the preview view | https://claude.ai/chat/7f9966b3-1927-42ed-9e9b-393a669627e5: twelve printings with pictures, artist credit and 'you own 1 non-foil' on the owned one, listed first; then 'Ready to apply: nothing has changed yet'. Screenshots: `claude-printing-picker-2026-10-08.jpg`, `claude-printing-picker-all-2026-10-08.jpg`, `claude-printing-preview-2026-10-08.jpg` |
| ChatGPT (web) | **yes**: `shopping`, `deck` and `upgrades` rendered inline as 'Opened Shopping list', 'Opened Deck stats', 'Opened Find upgrades' in one chat (2026-10-09, the owner's ChatGPT, the Vault app, demo reviewer, https://chatgpt.com/c/6ac8f644-3368-83eb-8441-844bc432b274); the shopping list view headed 'Sliver Swarm (demo), Commander: Sliver Overlord, 100 cards, colour identity WUBRG' with dated prices and a Copy list button. Also `deck` and `upgrades` in the council review of the same day (https://chatgpt.com/c/6ac83103-c9e0-83eb-8a33-c1f4746aa303). ChatGPT advertises the extension: `openai-mcp/1.0.0: MCP Apps extension advertised` in the production log (2026-10-08 20:35 UTC) | not tried (the download link of the shopping view and tool calls from a view are not tried in ChatGPT; the earlier gallery of cropped card pictures, 2026-10-06, was before the app's tool list had the views) | Connected 2026-10-06 (#77). Each view panel carried a 'CSP off' chip in ChatGPT (what it means was not looked into). Not yet seen: the `printings` view and `card` view in ChatGPT |
| VS Code | not tried | not tried | |
| Cursor | not tried | not tried | |
| Goose | not tried | not tried | |
