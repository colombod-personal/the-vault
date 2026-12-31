# GDPR and multi-tenancy

How the Vault handles personal data, and what to keep true when changing it.
This is an engineering document, not legal advice: have the privacy notice
(`public/privacy.html`) reviewed before opening the app to other people.

## Principles

1. **Private by default.** A user's collection, imports, decks and value history
   are visible only to that user.
2. **Sharing is explicit and revocable.** The owner creates a one-time invite link
   for their collection or for one deck. The recipient accepts it while signed in,
   and access is bound to their account. The owner can revoke it and the recipient
   can leave. Prices paid stay hidden unless the owner opts in.
3. **Everything can be exported and erased.** "Download my data" returns the whole
   account as a ZIP. "Delete my account" offers that download first, then removes
   every row.

## Data map

| Table | Personal? | Contents | Export | Erasure |
|---|---|---|---|---|
| `users` | yes | display name, e-mail (from the sign-in provider) | `account.json` | `purge_user` |
| `identities` | yes | provider, provider user id, e-mail, whether the provider vouched for that e-mail (`email_verified`: the address a confirmation code may be sent to, #347), and when it was linked to the account (`linked_at`) | `account.json` | `purge_user` |
| `imports` | yes | file name, date, change summary | `imports.json` | `purge_user` |
| `collection_baselines` | yes | the cards (copies, condition, folder, price and date paid) of the last file you imported, so the next import can tell what changed in your app from what was edited here | `last_import_cards.json` | `purge_user` |
| `bucket_baselines` | yes | the same record as `collection_baselines`, for a file imported into one bucket (#124): the cards of the last file imported into that bucket, so a re-import of that bucket applies only what changed in your app; one per bucket, replaced by the next import into it, forgotten by the next whole-collection import | `last_import_cards.json` (`by_bucket`) | `purge_user` (before the buckets), and with its bucket (`ON DELETE CASCADE`) |
| `entries` | yes | collection rows, incl. purchase price/date and folders, and the bucket each copy is in | `collection.csv` (Dragon Shield), `collection-moxfield.csv`, `collection-generic.csv`, `collection.json` | `purge_user` |
| `buckets` | yes | the places your copies are grouped in (#121): one per folder of your files, and "Unsorted"; the name, its kind and position, and notes (`vault_metadata`) written by you or an assistant | `buckets.json` (with how many copies each holds) | `purge_user` (after the entries) |
| `tag_assignments` | yes | tags you, or an assistant you allowed, put on cards (keyed by the card, not a printing): the card's id, the tag, who wrote it (person, assistant or system, and which app) and notes (`vault_metadata`) | `tags.json` | `purge_user` |
| `card_annotations` | yes | notes about a card written by you or an assistant (`vault_metadata`, at most 8 KB), keyed by the card | `card_annotations.json` | `purge_user` |
| `reset_snapshots` | yes | the undo of the latest reset of the collection or of one bucket (#129): the copies it removed (every column of each row, with its bucket and folder), the baselines of that scope and, when the reset cleared them, the tags, notes and import history it removed, as zlib-compressed JSON; one per person (the next reset replaces it), at most 20 MB of JSON, **valid 7 days** | `last_reset.json` (the removed rows readable, while it exists) | deleted by the daily retention job when its 7 days are over, when the undo is used, when the next reset replaces it, and by `purge_user` |
| `recovery_items` | yes | what was deleted in the last 30 days and can be put back (vault-wxy.18): today a saved deck, as zlib-compressed JSON (its name, list, source link and author, format and saved versions), with who deleted it (the person, or the app's name), the time, and a count of the shares it had (no grantee and no invite token are kept; a restore never reopens a share); at most 200 items and 8 MB stored a person, **kept 30 days from the deletion, also after a restore** | `recently_deleted.json` (each item with its data, while it exists) | deleted by the daily retention job when its 30 days are over, when the person removes it for good (Account, Recently deleted) and by `purge_user` |
| `buy_settings` | yes | where you buy (#212): the country you chose (two letters) and up to three shops you typed for the "Where to buy" menu (a name, a web address and, if you pasted one, a search address). Shown as links and never requested. Nothing else: no postcode, address, coordinates, IP address or browser language. It can say roughly where you live, so it is personal data | `buy_settings.json` (the country and the shops as typed) | `purge_user`, and Account → Where I buy → Remove (`DELETE /api/v1/me/buy-settings`) |
| `decks` | yes | saved decklists, with the link and author of the deck they came from | `decks.json`, `decks/*.txt` | `purge_user` |
| `deck_versions` | via its deck | each saved deck's earlier lists (at most 20 a deck): the decklist text, when and from what | `decks.json` (`versions` of each deck) | deleted with the deck (`ON DELETE CASCADE`), so with the account; the copy kept for a deleted deck for 30 days (`recovery_items`) holds them too |
| `shares` | yes | who shared what with whom | `shares.json` (given and received) | `purge_user` (both directions) |
| `api_sessions` | yes | signed-in apps: client, device name, dates, token hashes | `app_sessions.json` (no hashes) | `purge_user` |
| `retired_refresh_tokens` | yes | hashes of already-rotated app refresh tokens, kept until they would expire, to detect a copied token | – (hashes only) | `purge_user`, and with their app session |
| `passkeys` | yes | WebAuthn credentials: public key, name, dates (the private key never leaves the person's device) | `passkeys.json` (names and dates) | `purge_user` |
| `oauth_grants` | yes | one row per connection of an app the person connected with OAuth (ChatGPT, Claude, ...; each device or re-add is one): client id, scopes allowed, resource, dates, and hashes of the current access and refresh token | `connected_apps.json` (one entry per connection, no hashes) | `purge_user`; disconnecting an app deletes all its rows; a connection nobody refreshes stops working after 30 days and its row is deleted the next time the person opens Connected apps or anyone connects an app |
| `oauth_retired_refresh_tokens` | yes | hashes of already-rotated OAuth refresh tokens, kept until they would expire, to detect a copied token | – (hashes only) | `purge_user`, and with their grant |
| `oauth_consents` | yes | a consent screen shown and not yet answered: hash of a one-time nonce, the authorization request (client, redirect URI, scopes), 10 minutes | – (expire in minutes) | `purge_user`; deleted when answered or expired |
| `oauth_codes` | yes | one-time authorization codes (hash, client, redirect URI, challenge; 60 seconds) | – (expire in a minute) | `purge_user`; deleted when expired |
| `oauth_clients` | no | what an AI app said about itself: its client id (a metadata URL or a registered id), name, redirect URIs. No person is named | – | deleted when unused and expired (a day for registrations and cached documents) |
| `event_subscriptions` | yes | what you, or your assistant, asked to be told about (MCP events): the event, its filter, the callback address the assistant gave, its signing key (encrypted), how far delivery got, and dates. Events sent there carry ids and facts (a card name, a format), never a list or a file name | `event_subscriptions.json` (no key) | on unsubscribe; by the daily retention job once it has expired (at most 24 hours, unless renewed); at the next change if the connection that made it was revoked (no event is sent to it from the moment of revoking; it gets one signed notice that the subscription ended); and by `purge_user` |
| `access_tokens` | yes | personal access tokens: name, prefix, scopes, dates, hash | `access_tokens.json` (no hashes) | `purge_user` |
| `idempotent_requests` | yes | stored answers to retried POSTs and PUTs (24 hours, deleted by the daily retention job; the answer of a saved "Where I buy" setting holds none of it) | – (short-lived copies of answers already in the export) | `purge_user` |
| `staged_uploads` | yes | a collection file an assistant asked the person to upload (the file itself, its name, when, and the bucket it goes into, if any), until it is applied or its link expires (one hour); only a hash of the link is stored | – (the person's own file, gone within the hour; the import it becomes is in the export) | applied, deleted when expired (the daily job, and whenever someone starts a link), `purge_user` |
| `staged_upload_parts` | via `staged_uploads` (no column of its own names a person; it belongs to a staged upload) | one part of the text of a collection file that a coding assistant sent in ordered parts (its number, a hash of it and its text), kept only until every part has arrived and been checked | – (the person's own file; once complete, only the assembled file remains, in `staged_uploads`) | the same lifetime as its staged upload: deleted with it (`ON DELETE CASCADE`: when it expires after one hour, the daily job, when applied or replaced, `purge_user`), and by the Vault as soon as the file is complete |
| `auth_codes` | yes | one-time sign-in codes for apps (2 minutes) | – (expire in minutes) | `purge_user` |
| `email_codes` | yes | a code and link e-mailed to the address on the account to confirm it is the person before a serious account action (#347): only keyed hashes of the code, of the link's token and of the browser session that asked, what asked (a coarse browser and system such as "Chrome on Windows", never an IP address), tries and times. The code works for **10 minutes**, once; the row is kept **2 days** only because the send caps (3 an hour per account, a daily total) count it | – (hashes of short-lived secrets, no profile data) | the daily retention job after 2 days; `purge_user` |
| `collection_values` | yes | daily market value and cost | `value_history.json` | `purge_user` |
| `native_nonces` | no | hashes of used native sign-in nonces and Facebook data-deletion requests, until they would expire | – | deleted when expired |
| `passkey_challenges` | no | a passkey ceremony someone tried to finish (random id, five minutes; the challenge itself is in the session cookie), naming no one | – | deleted once expired |
| `rate_hits` | no | per-minute request counts to the sign-in endpoints, keyed by a keyed hash of endpoint and IP (no IP address stored) | – | deleted after a few minutes |
| `cards`, `price_snapshots` | no | public Scryfall card data and prices | – | kept (not about people) |

`tests/test_privacy.py::test_every_table_referencing_users_is_purged` fails if a table
that references `users` is missing from `vault.privacy.personal_data`. When adding a
per-user table:

- add it to `personal_data` (erasure)
- add it to `export_archive` (access and portability)
- add it to the table above and to the privacy notice

## Where to buy: what is held, and what is not (#212)

The "Where to buy" menu (`docs/where-to-buy-design.md`) builds plain links to shops. Everything it keeps is in `buy_settings` (the table above):
the **country** the person chose and **up to three shops they typed**. A country is one of 249 values and is never taken from the request's
IP address or the browser: before one is set, the browser picks the order of the shops from its own language and tells the server nothing
(`tests/test_buy_links.py` fails if the server reads an address or a language header for this). A typed address is checked for shape
(https only, a real host name, no user name or password, at most 300 characters) and only ever shown as a link: the Vault never requests it,
and no shop or the Wizards store locator is ever contacted. No postcode or place is stored or typed in the Vault at all: the menu opens the
locator's own page and the person types their town there. The setting is read and changed only from the person's own signed-in session
(`GET`, `PUT` and `DELETE /api/v1/me/buy-settings`: a personal token or a connected app cannot, and an assistant's `where_to_buy` tool only
reads the order it produces), is exported as `buy_settings.json`, can be removed on its own, and is erased with the account.

## Resetting the collection versus erasing the account

A **reset** (Account → Reset collection, `POST /api/v1/collection/reset`, the MCP tool `reset_collection`; #129) empties the whole
inventory or one bucket. It is not erasure: the account, the buckets (left empty), the saved decks, the shares, the sign-in methods and
the connected apps stay; tags, notes and the import history stay unless the person asks to clear them (they are the person's own work).
What it removes is the copies (`entries`) of its scope, and their baseline: it is an import with an empty target in replace mode
(`docs/collections.md`, decision 6), added to the import history as an entry of its own kind (`reset`).

To make that undoable the reset keeps **one snapshot per person** in `reset_snapshots`, for **7 days**, and only the latest (the next
reset replaces it; the undo uses it up). The snapshot holds the same personal data the removed copies held, so it is listed in the data map,
exported (`last_reset.json`), erased with the account, and deleted by the daily retention job (`vault/retention.py`) when its 7 days
are over, whether or not anyone asked. A person who wants the copies gone at once uses `no_undo` (nothing is kept) or deletes the
account; the 7 days are stated in the privacy notice. Database backups (Neon point-in-time restore) still hold deleted rows for their
own window, as for any deletion (see the checklist below). **Erasure** (`DELETE /api/v1/me`) removes every row, the snapshot included.

## Recently deleted (vault-wxy.18)

Deleting a saved deck, in the web app or through an assistant, keeps a copy in `recovery_items` for **30 days** so it can be put back
(Account, "Recently deleted", or the tools `list_recently_deleted` and `restore_deleted`). The copy holds the same personal data the deck
held (its name, list, source link and author, saved versions), so it is in the data map, exported (`recently_deleted.json`), erased with
the account, and deleted by the daily retention job (`vault/retention.py`, `prune_recovery_items`) when its 30 days are over, whether or
not anyone asked. The job runs inside the daily price-sync job, so if that job fails the rows wait; restoring stops at `expires_at` whatever
the job does, and the person's own next listing or deletion removes that person's expired items at once. A **restore does not delete the copy**:
it stays, marked restored, until its 30 days from the deletion are over (so editing the restored deck and deleting it again can never lose the
original); the person can remove it for good at any time. Any assistant with the read permission can list the deleted decks' names (not their
text), who deleted them and when, with `list_recently_deleted`. Only the person, in the web app, can remove an item for good before then (no token has the
account scope); an assistant can neither purge nor, when the space is full, make room by discarding earlier items. A deck's shares are
counted, not kept: a restore never reopens access. The 30 days are stated in the privacy notice. Database backups (Neon point-in-time
restore) still hold deleted rows for their own window, as for any deletion (see the checklist below). **Erasure** (`DELETE /api/v1/me`)
removes every row, the recovery items included.

## Tenant isolation

- Every endpoint gets the signed-in user (session or token) and scopes its queries by
  `user_id` (`vault/api/v1.py`).
- Another user's data is reachable only through `/api/v1/shared/{share_id}/…`
  (`/collection/…` or `/deck`), which checks that the share was granted to the caller
  (`sharing.incoming_share`).
- Ids that aren't yours answer **404, not 403**, so other tenants' ids can't be probed.
- A deck share gives access to that deck only, never to the owner's collection.
  Coverage for a shared deck is computed against the *viewer's* own collection.
- `tests/test_tenancy.py` covers the cross-tenant cases. Extend it with every new
  endpoint that takes an id.

- Sign-in methods are listed with the date each was added (`GET /api/v1/me/sign-in-methods`; nothing new is stored, `created_at` was
  already kept and exported as `linked_at`). From Account, Sign out everywhere the person ends the other browsers' sessions, sees every
  method with its date, and removes what is not theirs (`DELETE /api/v1/me/identities/{id}` for a provider linked in the last 24 hours,
  `DELETE /api/v1/me/passkeys/{id}`, `DELETE /api/v1/me/sign-in-methods/recent` for everything added in the last 24 hours). The last
  sign-in method can't be removed, and neither can a method while no OTHER method older than 24 hours would remain: a **change in what
  the person can erase**, made so that a copied session cannot replace the owner's methods with its own. It means an account whose only
  old method is one passkey, or an account whose methods were all added today, cannot remove it yet (the response says why); deleting
  the whole account (`DELETE /api/v1/me`) is unchanged and erases every method. An account holds at most 20 passkeys. **Built (#347):** the serious account actions (deleting the account, exporting
  everything, creating a personal access token, connecting an AI app, adding a passkey, removing a passkey older than 24 hours, linking a provider)
  need a sign-in within the last 10 minutes; a person without one confirms with a one-time code and link e-mailed to a verified address of a provider
  linked for a day (the code lasts 10 minutes, works once, is limited to 3 a hour and 10 a day for an account, and only a keyed hash of it is kept in
  `email_codes`), or with a passkey or provider sign-in when the account has no such address. Resend sends the mail and is named here, in
  `public/privacy.html` and `public/credits.html` as a processor of the address and the code; nothing is sent unless `RESEND_API_KEY` is set and the
  person asks. Design and attacks: `docs/mcp-oauth-threat-model.md`. Step 1 of Sign out everywhere also deletes the account's app sessions (`api_sessions`, with their retired refresh tokens) and
  unused hand-over codes, and the personal access tokens and connected-app grants made in the last 24 hours (rows the person can already delete one by one); nothing new is stored. Only the
  person's own methods are read or removed, and another person's id is a 404 (`tests/test_recent_sign_in_methods.py`). #347.

- OAuth grants are listed (grouped by app) and revoked by their owner only (`/api/v1/me/apps`, 404 otherwise) and, like personal access
  tokens, never carry account-level powers (`docs/mcp-oauth-threat-model.md`).

## Rights, and where they're implemented

| Right (GDPR article) | How |
|---|---|
| Information (13) | `public/privacy.html`, linked from the sign-in screen, the footer and the account panel; `public/credits.html` lists every service and what it receives |
| Access and portability (15, 20) | Account → Download my data → `GET /api/v1/me/export` (ZIP of CSV and JSON). Account → Move your collection exports to Dragon Shield, Moxfield, Archidekt, generic CSV or text, so people can switch apps. Spreadsheet safety (#351): a card name, folder or note you imported can start with `=`, `+`, `-`, `@`, a tab or a carriage return, which a spreadsheet would run as a formula; in the Moxfield, Archidekt and generic CSV files (and the copies of them in the ZIP) such a cell is written with one single quote in front, and the Vault's own import removes it again, so the data is unchanged. The Dragon Shield file (`collection.csv` in the ZIP) is your data exactly as imported and is not changed; `collection.json` and the other JSON files are not spreadsheets |
| Rectification (16) | edit display name (`PATCH /api/v1/me`); re-import the collection |
| Erasure (17) | Account → Delete my account (download offered first) → `DELETE /api/v1/me` with `{"confirm": "DELETE"}`; also Meta's data-deletion callback for Facebook sign-ins (deletes the account when Facebook is its only sign-in, otherwise only the Facebook link and the e-mail it brought; requests older than an hour are refused); and linking a sign-in that has its own *empty* account to another account (docs/developing.md → "Sign-in providers") deletes that empty account once it has no sign-in left, through the same `personal_data` statements |
| Restriction / objection (18, 21) | by e-mail to the controller (the only processing is providing the service) |

## Operational checklist before going public

- [ ] Fill in the controller name and contact e-mail in `public/privacy.html`.
- [ ] Sign the data processing agreements (DPAs) of Vercel, Neon and GitHub. Their
      standard DPAs cover EU transfers (SCCs / EU-US Data Privacy Framework).
- [ ] Neon point-in-time restore keeps deleted rows until the history window passes.
      Keep the window short (e.g. 7 days) and state it in the privacy notice.
- [ ] Vercel request logs contain IP addresses. Keep the default short retention and
      don't log request bodies.
- [ ] The daily price job runs on GitHub Actions and reads collection rows (card names,
      sets, collector numbers, quantities and prices), not account names or e-mail addresses.
      Keep the `DATABASE_URL` secret restricted to that workflow.
- [ ] The browser loads card images and set icons from Scryfall's CDN, so Scryfall sees the
      user's IP. This is disclosed in the notice. Card data and prices come from the Vault
      (it calls Scryfall's API itself, without user data).
- [ ] The recipients of data, read from the code on 2026-10-08 (`grep` for the hosts in `vault/` and `jobs/`), and where the privacy
      notice names each: Vercel (hosting, request logs, Web Analytics and Speed Insights, which are anonymous and cookieless; the
      DPA covers them), Neon, GitHub (the price job), the four sign-in providers in `vault/auth.py` (Google, Microsoft, Apple,
      Facebook) and passkeys (no third party), Scryfall (card images in the browser; identifiers only from the server),
      Commander Spellbook (`vault/combos.py` sends a deck's card names and nothing that identifies the person), Archidekt
      (a GET of a public deck by number), the file host of the chat app (`vault/file_fetch.py`, vault-0n9.3: a GET of the temporary
      address ChatGPT hands the tool for a file the person dropped in the chat, on OpenAI's own domains; it sends nothing about the person
      and the bytes land in the existing staged upload: unusable after an hour, deleted when applied or by the daily retention job), Resend (`vault/email.py`: the account's e-mail address and a one-time code, only when the
      person asks for one and only once `RESEND_API_KEY` is set) and the AI assistant the person connects (their own choice, scoped, revocable).
      `tests/test_legal_pages.py` fails if the notice stops naming one of them. Add any new outbound host here and in the notice.
- [ ] **Resend** (`vault/email.py`, only when `RESEND_API_KEY` is set) receives the account's e-mail address and the confirmation
      message (a six-digit code and a link). Before the key is set: sign Resend's DPA, and check what Resend retains. Read from Resend's
      own pages on 2026-10-09 (not legal advice, and not a promise by Resend): its privacy policy (resend.com/legal/privacy-policy,
      last updated 2026-08-27) describes the processing of its website visitors, says personal data is kept "only for as long as is
      necessary" and may be processed in the United States, names no retention period for customers' e-mail content and points to a
      subprocessors page; its account limits page (resend.com/docs/knowledge-base/account-quotas-and-limits) says e-mail content,
      metadata, delivery status, events and logs are kept 30 days on the Free plan. The Vault stores nothing at Resend beyond that and
      sends nothing but this one message, only when the person asks. See Resend's own terms for the current position.
- [ ] Have a breach procedure: the supervisory authority must be notified within 72 hours.
- [ ] Decide on inactive-account retention (for example, warn after 24 months, then delete).
