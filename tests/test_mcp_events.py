"""MCP Events: webhook subscriptions of the standard Events extension (``vault/events.py``, docs/mcp-extensions.md).

Driven as a modern client does it, against the twin receiver (``twins/webhook_receiver.py``).
"""

import base64
import io
import json
import socket
import threading
import time
import zipfile
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx
import pytest
from sqlalchemy import delete, select, text, update

from tests.test_mcp_apps_capability import settings  # noqa: F401 - fixtures
from tests.test_mcp_modern import ok as result
from tests.test_mcp_oauth import app, make_client, universe  # noqa: F401 - fixtures
from twins.webhook_receiver import CALLBACK
from vault import deck_versions, event_delivery, events, file_fetch, locks, pinned, privacy, retention, webhook_sender
from vault.auth import Profile, find_or_create
from vault.models import Card, Deck, DeckVersion, Entry, EventSubscription, Identity, Import, LegalityChange, OAuthGrant, RateHit, User, utcnow

CSV = (Path(__file__).parent / "fixtures" / "collection.csv").read_bytes()
SECRET = "whsec_" + base64.b64encode(b"k" * 32).decode()
OTHER_SECRET = "whsec_" + base64.b64encode(b"o" * 32).decode()


def params(name="deck.changed", secret=SECRET, url=CALLBACK, **extra):
    return {"name": name, "arguments": {}, "delivery": {"mode": "webhook", "url": url, "secret": secret}, "cursor": None, **extra}


@pytest.fixture
def host(make_client):
    """A connected app that may read and write, as ChatGPT asks."""
    client = make_client()
    client.connect(write=True, scope="read write")
    return client


@pytest.fixture
def receiver(universe):
    universe.webhooks.secrets.append(SECRET)
    return universe.webhooks


def save_deck(client, name="Deck", text="1 Lightning Bolt\n"):
    out = client.tool("save_deck", name=name, text=text)["result"]
    assert not out["isError"], out
    return out["structuredContent"]


def import_csv(client, **extra):
    out = client.tool("import_collection_csv", csv=CSV.decode(), confirm=True, **extra)["result"]
    assert not out["isError"], out


def dispatch(app):
    """Send what is pending for the one person these tests have, outside any request."""
    with app.state.db.sessions() as db:
        return event_delivery.dispatch(db, app.state.webhooks, app.state.settings.session_secret, db.scalar(select(User.id)))


def test_only_the_standard_extension_is_declared_and_only_from_the_revision_that_has_it(host):
    caps = result(host.modern("server/discover"))["capabilities"]
    assert caps["extensions"]["io.modelcontextprotocol/events"] == {} and "events" not in caps
    assert "io.modelcontextprotocol/events" not in host.initialize({})["capabilities"]["extensions"]
    assert host.mcp("events/list").json()["error"]["code"] == -32601
    listed = result(host.modern("events/list"))["events"]
    assert [e["name"] for e in listed] == ["collection.changed", "deck.changed", "legality.changed"]
    assert all(e["delivery"] == ["webhook"] and e["inputSchema"]["type"] == "object" for e in listed)


def test_the_standard_errors_for_headers_delivery_modes_and_unknown_subscriptions(host, receiver):
    missing = host.modern("events/subscribe", params(), drop=("mcp-name",))
    assert missing.status_code == 400 and missing.json()["error"]["code"] == -32020
    for method in ("events/poll", "events/stream"):
        assert host.modern(method, {"name": "deck.changed"}).json()["error"]["code"] == -32026
    pushed = {**params(), "delivery": {"mode": "push", "url": CALLBACK}}
    assert host.modern("events/subscribe", pushed).json()["error"]["data"] == {"feature": "deliveryMode", "value": "push"}
    assert host.modern("events/unsubscribe", params()).json()["error"]["code"] == -32023


def test_max_age_bounds_the_replay_and_says_so(host, receiver, app):
    save_deck(host, "Old")
    with app.state.db.sessions() as db:
        db.execute(update(DeckVersion).values(created_at=utcnow() - timedelta(days=7)))
        db.commit()
    save_deck(host, "New", "1 Shock\n")
    made = result(host.modern("events/subscribe", params(cursor="0", maxAgeMs=300_000)))
    assert made["truncated"] is True and len(receiver.events) == 1


def test_subscribing_verifies_the_callback_then_a_change_is_delivered_once_and_signed(host, receiver):
    made = result(host.modern("events/subscribe", params()))
    assert made["id"].startswith("sub_") and made["refreshBefore"].endswith("Z") and receiver.verifications == 1
    assert receiver.events == []
    deck = save_deck(host)
    (event,) = receiver.events
    assert event["name"] == "deck.changed" and event["subscription"] == made["id"]
    assert event["data"] == {"deck_id": deck["id"], "version_id": int(event["cursor"]), "change": "saved"}
    refreshed = result(host.modern("events/subscribe", params(cursor=made["cursor"])))
    assert refreshed["id"] == made["id"] and refreshed["cursor"] == event["cursor"]
    assert receiver.verifications == 1 and len(receiver.events) == 1  # not asked again, not sent again


def test_a_failed_delivery_is_sent_again_and_after_unsubscribe_nothing_is(host, receiver, universe, app):
    result(host.modern("events/subscribe", params()))
    receiver.fail_next("/mcp-events/*", status=500)
    save_deck(host, "First")
    assert receiver.events == []
    save_deck(host, "Second", "1 Shock\n")
    assert len(receiver.events) == 1  # the second only: too soon to try the first again
    wait_over(app)
    result(host.modern("events/subscribe", params()))
    assert [e["data"]["change"] for e in receiver.events] == ["saved", "saved"]
    result(host.modern("events/unsubscribe", {**params(), "delivery": {"url": CALLBACK}}))
    save_deck(host, "Third", "1 Opt\n")
    assert len(receiver.events) == 2


def test_a_collection_import_is_an_event_without_the_file_name(host, receiver, app):
    result(host.modern("events/subscribe", params("collection.changed")))
    import_csv(host, filename="private.csv")
    (event,) = receiver.events
    assert event["name"] == "collection.changed" and set(event["data"]) == {"change_id", "kind", "copies"}
    assert "private" not in json.dumps(event)


def test_a_legality_change_reaches_only_an_owner_of_the_card(host, receiver, app):
    import_csv(host)
    result(host.modern("events/subscribe", params("legality.changed")))
    with app.state.db.sessions() as db:
        entry = db.scalar(select(Entry).limit(1))
        db.merge(Card(scryfall_id=entry.scryfall_id or "owned", oracle_id="mine", name="Owned Card", set_code="x",
                      collector_number="1", updated_at=utcnow()))
        db.execute(update(Entry).where(Entry.id == entry.id).values(scryfall_id=entry.scryfall_id or "owned"))
        for oracle in ("mine", "not-mine"):
            db.add(LegalityChange(oracle_id=oracle, format="commander", old="legal", new="banned", observed_on=date(2026, 12, 1)))
        db.commit()
    result(host.modern("events/subscribe", params("legality.changed")))  # a refresh sends what the daily job found
    (event,) = receiver.events
    assert event["data"]["name"] == "Owned Card" and event["data"]["new"] == "banned"
    (block,) = event["data"]["provenance"]
    assert block["kind"] == "computed" and block["inputs"][0]["source"] == "Scryfall" and "Fan Content" in block["notice"]


@pytest.mark.parametrize("change, code", [
    ({"name": "nothing.happens"}, -32023),
    ({"arguments": {"deck_id": "one"}}, -32602),
    ({"arguments": []}, -32602),
    ({"arguments": False}, -32602),
    ({"delivery": {}}, -32602),
    ({"name": "legality.changed", "arguments": {"format": "x" * 41}}, -32602),
    ({"arguments": {"deck_id": None}}, -32602),
    ({"arguments": {"deck_id": 10**12}}, -32602),  # past the column: it would break the query at delivery
    ({"delivery": {"url": CALLBACK + "?" + "a" * 2048, "secret": SECRET}}, -32602),
    ({"cursor": "abc"}, -32602),
    ({"delivery": {"url": "https://[abc", "secret": SECRET}}, -32602),
    ({"delivery": {"url": "http://receiver.example.com/x", "secret": SECRET}}, -32602),
    ({"delivery": {"url": "https://127.0.0.1/x", "secret": SECRET}}, -32602),
    ({"delivery": {"url": CALLBACK, "secret": "hunter2"}}, -32602),
    ({"delivery": {"url": CALLBACK, "secret": OTHER_SECRET}}, -32027),  # the endpoint does not echo the challenge
])
def test_what_is_refused(host, receiver, app, change, code):
    assert host.modern("events/subscribe", {**params(), **change}).json()["error"]["code"] == code
    with app.state.db.sessions() as db:
        assert db.scalar(select(EventSubscription.id)) is None


def test_ttl_is_bounded_and_never_infinite(host, receiver):
    for asked, low, high in ((None, 23, 25), (1, 0, 0.2), (10**15, 23, 25)):
        made = result(host.modern("events/subscribe", params(ttlMs=asked)))
        hours = (__import__("datetime").datetime.fromisoformat(made["refreshBefore"].replace("Z", "+00:00")) - utcnow()) / timedelta(hours=1)
        assert low <= hours <= high, asked


def test_a_private_address_is_never_contacted():
    sender = webhook_sender.Sender(resolver=lambda host: ["10.0.0.5"])
    with pytest.raises(file_fetch.Refused):
        sender.post(CALLBACK, "sub_x", [b"k" * 32], "msg_1", b"{}")


def test_the_signature_is_standard_webhooks():
    """The published example of the Standard Webhooks specification."""
    key = base64.b64decode("MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw")
    assert webhook_sender.sign(key, "msg_p5jXN8AQM9LWM0D4loKWxJek", "1614265330", b'{"test": 2432232314}') == \
        "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE="


def test_nobody_else_can_end_or_read_a_subscription(host, receiver, app, make_client):
    result(host.modern("events/subscribe", params()))
    deck = save_deck(host, "Mine")
    other = make_client()
    other.connect(write=True, scope="read write", email="other@example.com")
    theirs = other.modern("events/unsubscribe", {**params(), "delivery": {"url": CALLBACK}})  # same key but for the person
    assert theirs.json()["error"]["code"] == -32023
    with app.state.db.sessions() as db:
        assert len(list(db.scalars(select(EventSubscription)))) == 1
    receiver.events.clear()
    watching = {**params(), "arguments": {"deck_id": deck["id"]}}
    result(other.modern("events/subscribe", watching))  # someone else's deck id: accepted, and it never fires
    assert not host.tool("update_deck", deck_id=deck["id"], name="Mine", text="1 Shock\n")["result"]["isError"]
    assert len(receiver.events) == 1  # only the owner's subscription heard it


def test_the_export_lists_subscriptions_without_secrets_and_erasure_removes_them(host, receiver, app):
    result(host.modern("events/subscribe", params()))
    with app.state.db.sessions() as db:
        user = db.scalar(select(User))
        archive = zipfile.ZipFile(io.BytesIO(privacy.export_archive(db, user)))
        text = archive.read("event_subscriptions.json").decode()
        assert CALLBACK in text and SECRET not in text and "secret" not in text
        assert privacy.purge_user(db, user.id)["event_subscriptions"] == 1


def wait_over(app):
    """As if the time before the next try had passed."""
    with app.state.db.sessions() as db:
        for row in db.scalars(select(EventSubscription)):
            row.failed = {position: [tries, 0, before] for position, (tries, _, before) in row.failed.items()}
        db.commit()


def test_an_event_given_up_on_takes_spaced_tries_and_the_next_refresh_says_so(host, receiver, app):
    result(host.modern("events/subscribe", params()))
    receiver.fail_next("/mcp-events/*", status=500, times=event_delivery.GIVE_UP_AFTER)
    save_deck(host, "Lost")
    for n in range(2, event_delivery.GIVE_UP_AFTER + 1):
        with app.state.db.sessions() as db:
            row = db.scalar(select(EventSubscription))
            ((tries, due, _),) = row.failed.values()
            assert tries == n - 1 and due > time.time()
        wait_over(app)
        assert dispatch(app) == 0
    made = result(host.modern("events/subscribe", params()))
    assert made["truncated"] is True and receiver.events == []
    assert result(host.modern("events/subscribe", params()))["truncated"] is False


def test_the_limit_holds_when_others_subscribe_while_the_endpoint_is_verified(host, receiver, app, monkeypatch):
    monkeypatch.setattr(events, "MAX_SUBSCRIPTIONS", 1)
    real = events._verify

    def verify_while_another_lands(sender, url, ident, key, user_id):
        real(sender, url, ident, key, user_id)
        with app.state.db.sessions() as db:
            user_id = db.scalar(select(User.id))
            db.add(EventSubscription(id="sub_other", user_id=user_id, name="deck.changed", arguments={}, url=url + "/x",
                                     secret=b"x", credential_kind="grant", credential_id=1, cursor=0,
                                     expires_at=utcnow() + timedelta(hours=1)))
            db.commit()

    monkeypatch.setattr(events, "_verify", verify_while_another_lands)
    assert host.modern("events/subscribe", params()).json()["error"]["code"] == -32025


def test_a_change_still_being_written_is_waited_for_not_skipped(host, receiver, app):
    """Ids are given out before they are committed: a later one must not move the cursor past an earlier one in flight."""
    deck = save_deck(host, "One")
    other = save_deck(host, "Two", "1 Shock\n")
    result(host.modern("events/subscribe", params()))
    writer = app.state.db.sessions()
    writer.add(DeckVersion(deck_id=deck["id"], text="1 Opt\n", fingerprint="f1", source="edited", created_at=utcnow()))
    writer.flush()  # holds the lower id, uncommitted
    with app.state.db.sessions() as db:
        db.add(DeckVersion(deck_id=other["id"], text="1 Duress\n", fingerprint="f2", source="edited", created_at=utcnow()))
        db.commit()

    sending = threading.Thread(target=dispatch, args=(app,))
    sending.start()
    sending.join(0.5)
    assert sending.is_alive() and receiver.events == []
    writer.commit()
    writer.close()
    sending.join(10)
    assert [e["data"]["deck_id"] for e in receiver.events] == [deck["id"], other["id"]]


def test_a_receiver_that_drips_is_cut_off_at_the_deadline():
    class Slow(httpx.BaseTransport):
        def handle_request(self, request):
            time.sleep(3)
            return httpx.Response(200)

    started = time.monotonic()
    with pytest.raises(httpx.TimeoutException):
        webhook_sender.Sender(transport=Slow()).post(CALLBACK, "sub_x", [b"k" * 32], "msg_1", b"{}", timeout=0.2)
    assert time.monotonic() - started < 2


def test_an_address_that_does_not_connect_is_not_the_only_one_tried(monkeypatch):
    tried = []

    def send(self, request):
        tried.append(request.url.host)
        if len(tried) == 1:
            raise httpx.ConnectError("no route")
        return httpx.Response(200, content=b"{}")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    sender = webhook_sender.Sender(resolver=lambda host: ["2606:4700::1", "93.184.216.34"])
    assert sender.post(CALLBACK, "sub_x", [b"k" * 32], "msg_1", b"{}")[0] == 200
    assert tried == ["93.184.216.34", "2606:4700::1"]


def test_a_deck_still_being_created_is_waited_for_too(host, receiver, app):
    deck = save_deck(host, "One")
    result(host.modern("events/subscribe", params()))
    with app.state.db.sessions() as db:
        user_id = db.scalar(select(User.id))
    writer = app.state.db.sessions()
    new = Deck(user_id=user_id, name="New", text="1 Opt\n")
    writer.add(new)
    writer.flush()
    writer.add(DeckVersion(deck_id=new.id, text="1 Opt\n", fingerprint="f1", source="saved", created_at=utcnow()))
    writer.flush()
    with app.state.db.sessions() as db:
        db.add(DeckVersion(deck_id=deck["id"], text="1 Duress\n", fingerprint="f2", source="edited", created_at=utcnow()))
        db.commit()

    sending = threading.Thread(target=dispatch, args=(app,))
    sending.start()
    sending.join(0.5)
    assert sending.is_alive() and receiver.events == []
    new_id = new.id
    writer.commit()
    writer.close()
    sending.join(10)
    assert [e["data"]["deck_id"] for e in receiver.events] == [new_id, deck["id"]]


def test_a_refresh_does_not_start_the_tries_again(host, receiver, app):
    result(host.modern("events/subscribe", params()))
    receiver.fail_next("/mcp-events/*", status=500, times=2)
    save_deck(host, "Stuck")
    result(host.modern("events/subscribe", params()))
    with app.state.db.sessions() as db:
        row = db.scalar(select(EventSubscription))
        assert [tries for tries, *_ in row.failed.values()] == [1]


def test_a_ban_from_before_the_card_was_owned_is_not_news(host, receiver, app):
    result(host.modern("events/subscribe", params("legality.changed")))
    with app.state.db.sessions() as db:
        db.add(LegalityChange(oracle_id="later", format="commander", old="legal", new="banned", observed_on=date(2026, 12, 1)))
        db.commit()
    result(host.modern("events/subscribe", params("legality.changed")))  # checked while not owned: passed over
    import_csv(host)
    with app.state.db.sessions() as db:
        entry = db.scalar(select(Entry).limit(1))
        db.merge(Card(scryfall_id="later-print", oracle_id="later", name="Bought Later", set_code="x", collector_number="1",
                      updated_at=utcnow()))
        db.execute(update(Entry).where(Entry.id == entry.id).values(scryfall_id="later-print"))
        db.commit()
    result(host.modern("events/subscribe", params("legality.changed")))
    assert receiver.events == []


def test_expired_subscriptions_are_deleted_by_the_daily_job(host, receiver, app):
    result(host.modern("events/subscribe", params()))
    with app.state.db.sessions() as db:
        db.execute(update(EventSubscription).values(expires_at=utcnow() - timedelta(seconds=1)))
        db.commit()
        assert retention.apply(db)["event_subscriptions_deleted"] == 1


def test_a_receiver_that_drips_its_headers_gives_its_slot_back():
    server = socket.create_server(("127.0.0.1", 0))
    done = threading.Event()

    def drip():
        conn, _ = server.accept()
        try:
            conn.recv(65536)
            conn.sendall(b"HTTP/1.1 200 OK\r\nX-A: ")
            while not done.wait(0.1):
                conn.sendall(b"a")
        except OSError:
            pass
        finally:
            conn.close()

    threading.Thread(target=drip, daemon=True).start()

    class Local(httpx.HTTPTransport):
        def handle_request(self, request):
            request.url = request.url.copy_with(scheme="http", host="127.0.0.1", port=server.getsockname()[1])
            return super().handle_request(request)

    sender = webhook_sender.Sender(transport=Local())
    with pytest.raises(httpx.TimeoutException):
        sender.post(CALLBACK, "sub_x", [b"k" * 32], "msg_1", b"{}", timeout=0.5)
    time.sleep(0.2)
    free = sender._slots._value  # while the server is still dripping
    done.set()
    server.close()
    assert free == webhook_sender.MAX_CONCURRENT_SENDS


def test_unsubscribing_while_a_batch_goes_out_stops_the_rest(host, receiver, app, monkeypatch):
    result(host.modern("events/subscribe", params()))
    with app.state.db.sessions() as db:
        user_id = db.scalar(select(User.id))
        deck = Deck(user_id=user_id, name="Two changes", text="1 Opt\n")
        db.add(deck)
        db.flush()
        for n, text in enumerate(("1 Opt\n", "1 Shock\n")):
            db.add(DeckVersion(deck_id=deck.id, text=text, fingerprint=f"f{n}", source="edited", created_at=utcnow()))
        db.commit()
    real = app.state.webhooks.post

    def post_then_unsubscribe(*args, **kwargs):
        answer = real(*args, **kwargs)
        with app.state.db.sessions() as db:
            db.execute(delete(EventSubscription))
            db.commit()
        return answer

    monkeypatch.setattr(app.state.webhooks, "post", post_then_unsubscribe)
    dispatch(app)
    assert len(receiver.events) == 1


@pytest.mark.parametrize("status", [410, 413])
def test_an_event_the_receiver_refuses_for_good_is_reported_as_missing(host, receiver, status):
    result(host.modern("events/subscribe", params()))
    receiver.fail_next("/mcp-events/*", status=status)
    save_deck(host, "Refused")
    assert result(host.modern("events/subscribe", params()))["truncated"] is True and receiver.events == []


def test_a_long_import_does_not_hold_a_save_for_every_subscription(host, receiver, app):
    for arguments in ({}, {"format": "commander"}, {"format": "modern"}):
        result(host.modern("events/subscribe", {**params("legality.changed" if arguments else "deck.changed"), "arguments": arguments}))
    result(host.modern("events/subscribe", params("collection.changed")))
    deck = save_deck(host, "One")
    with app.state.db.sessions() as db:
        user_id = db.scalar(select(User.id))
    writer = app.state.db.sessions()
    writer.add(Import(user_id=user_id, filename="x.csv", source="x", rows=0, copies=0))
    writer.flush()
    started = time.monotonic()
    dispatch(app)
    assert time.monotonic() - started < 4  # one short wait, not one for each subscription
    writer.rollback()
    writer.close()
    assert deck["id"]


@pytest.mark.parametrize("how", ["oauth revoke", "sign_out tool", "account deletion", "read scope lost"])
def test_losing_access_ends_the_subscription_with_a_terminated_notice(host, receiver, app, how):
    result(host.modern("events/subscribe", params()))
    if how == "oauth revoke":
        res = host.api.post("/oauth/revoke", data={"token": host.tokens["refresh_token"], "client_id": host.client_id})
        assert res.status_code == 200
    elif how == "sign_out tool":
        assert host.tool("sign_out", confirm=True)["result"]["structuredContent"]["signed_out"] is True
    elif how == "account deletion":
        with app.state.db.sessions() as db:
            user_id = db.scalar(select(User.id))
            targets = event_delivery.ending(db, app.state.settings.session_secret, user_id)
        event_delivery.notify_ended(app.state.webhooks, targets, user_id)
    else:
        with app.state.db.sessions() as db:
            db.execute(update(OAuthGrant).values(access_scopes="write"))
            db.commit()
        dispatch(app)
    (notice,) = receiver.terminated
    assert notice["error"]["code"] == -32024
    with app.state.db.sessions() as db:
        assert how == "account deletion" or db.scalar(select(EventSubscription.id)) is None


def test_a_cursor_whose_row_is_gone_says_events_were_skipped(host, receiver, app):
    deck = save_deck(host)
    made = result(host.modern("events/subscribe", params()))
    result(host.modern("events/unsubscribe", params()))
    with app.state.db.sessions() as db:
        db.execute(delete(DeckVersion).where(DeckVersion.deck_id == deck["id"]))
        db.commit()
    save_deck(host, "Later", "1 Shock\n")
    assert result(host.modern("events/subscribe", params(cursor=made["cursor"])))["truncated"] is True


def test_a_stalled_lookup_keeps_counting_against_its_account():
    """The caller gives up at the deadline; the worker still holds a slot, so the account still has it."""
    release = threading.Event()
    sender = webhook_sender.Sender(resolver=lambda host: release.wait(10) and [])
    post = lambda owner: sender.post("https://slow.example.com/h", "sub_x", [b"k" * 32], "msg_1", b"{}", 0.1, owner=owner)
    for _ in range(2):
        with pytest.raises(httpx.ReadTimeout):
            post(1)
    with pytest.raises(webhook_sender.NotSent):
        post(1)
    with pytest.raises(httpx.ReadTimeout):
        post(2)  # someone else still has slots
    release.set()


def test_one_account_cannot_use_up_a_shared_callback_host(host, receiver, make_client):
    for n in range(events.VERIFICATIONS_PER_HOST + 1):
        host.modern("events/subscribe", params(secret=OTHER_SECRET, url=f"{CALLBACK}?n={n}"))
    other = make_client()
    other.connect(write=True, scope="read write", email="other@example.com")
    result(other.modern("events/subscribe", params()))


def test_sign_out_everywhere_tells_the_endpoint(host, receiver, app):
    result(host.modern("events/subscribe", params()))
    res = host.browser.post("/api/auth/sign-out-others", headers={"Origin": app.state.settings.base_url})
    assert res.status_code == 200, res.text
    assert len(receiver.terminated) == 1


def test_account_deletion_tells_the_endpoint_only_after_the_erasure(host, receiver, app, monkeypatch):
    """Nothing may commit between the session check and the erasure (#347), so no notice goes out before it."""
    result(host.modern("events/subscribe", params()))
    real, seen = app.state.webhooks.post, []

    def post(*args, **kwargs):
        with app.state.db.sessions() as db:
            seen.append(db.scalar(select(User.id)))
        return real(*args, **kwargs)

    monkeypatch.setattr(app.state.webhooks, "post", post)
    res = host.browser.request("DELETE", "/api/v1/me", json={"confirm": "DELETE"}, headers={"Origin": app.state.settings.base_url})
    assert res.status_code == 200, res.text
    assert seen == [None] and len(receiver.terminated) == 1


def test_a_failing_event_is_retried_on_its_own_and_the_cursor_stays_before_it(host, receiver, app):
    made = result(host.modern("events/subscribe", params()))
    receiver.fail_next("/mcp-events/*", status=500)
    first, second = save_deck(host, "First"), save_deck(host, "Second", "1 Shock\n")
    (event,) = receiver.events
    assert event["data"]["deck_id"] == second["id"]  # not held back by the one before it
    assert int(made["cursor"]) <= int(event["cursor"]) < event["data"]["version_id"]
    wait_over(app)
    refreshed = result(host.modern("events/subscribe", params()))
    assert [e["data"]["deck_id"] for e in receiver.events] == [second["id"], first["id"]]
    assert refreshed["cursor"] == str(event["data"]["version_id"]) and refreshed["truncated"] is False


def test_an_endpoint_that_is_down_is_not_tried_for_every_change(host, receiver, app):
    result(host.modern("events/subscribe", params()))
    receiver.fail_next("/mcp-events/*", status=500, times=50)
    for n in range(event_delivery.STOP_AFTER + 3):
        save_deck(host, f"Deck {n}", f"{n + 1} Shock\n")
    with app.state.db.sessions() as db:
        assert len(db.scalar(select(EventSubscription)).failed) == event_delivery.STOP_AFTER


def test_an_event_deleted_before_it_was_sent_is_reported(host, receiver, app):
    result(host.modern("events/subscribe", params()))
    receiver.fail_next("/mcp-events/*", status=500, times=event_delivery.STOP_AFTER)
    decks = [save_deck(host, f"Deck {n}", f"{n + 1} Shock\n") for n in range(event_delivery.STOP_AFTER + 1)]
    assert host.tool("delete_deck", deck_id=decks[-1]["id"], confirm=True)["result"]["isError"] is False
    assert result(host.modern("events/subscribe", params()))["truncated"] is True


def test_a_failed_legality_change_is_kept_though_the_cursor_moves_to_the_end(host, receiver, app):
    import_csv(host)
    result(host.modern("events/subscribe", params("legality.changed")))
    with app.state.db.sessions() as db:
        db.scalar(select(Entry).limit(1)).scryfall_id = "owned"
        db.merge(Card(scryfall_id="owned", oracle_id="mine", name="C", set_code="x", collector_number="1", updated_at=utcnow()))
        db.add(LegalityChange(oracle_id="mine", format="commander", old="legal", new="banned", observed_on=date(2026, 12, 1)))
        db.commit()
    receiver.fail_next("/mcp-events/*", status=500)
    result(host.modern("events/subscribe", params("legality.changed")))
    wait_over(app)
    result(host.modern("events/subscribe", params("legality.changed")))
    assert len(receiver.events) == 1


def test_truncated_is_said_for_a_lost_event_only(host, receiver, app, make_client):
    kept = save_deck(host, "Kept")
    mine = {**params(), "arguments": {"deck_id": kept["id"]}}
    result(host.modern("events/subscribe", mine))
    result(host.modern("events/subscribe", params()))
    other = make_client()
    other.connect(write=True, scope="read write", email="other@example.com")
    save_deck(other, "Theirs")  # row ids are shared: the next one is not the last one plus 1
    receiver.fail_next("/mcp-events/*", status=500)
    lost = save_deck(host, "Lost", "1 Shock\n")
    cursor = result(host.modern("events/subscribe", params()))["cursor"]
    result(host.modern("events/unsubscribe", params()))
    receiver.fail_next("/mcp-events/*", status=500)
    assert result(host.modern("events/subscribe", params(cursor=cursor)))["truncated"] is False
    assert host.tool("delete_deck", deck_id=lost["id"], confirm=True)["result"]["isError"] is False
    assert result(host.modern("events/subscribe", params()))["truncated"] is True
    assert result(host.modern("events/subscribe", mine))["truncated"] is False


@pytest.mark.parametrize("attempts", [5, 1])
def test_a_failure_that_comes_after_another_request_delivered_is_ignored(host, receiver, app, monkeypatch, attempts):
    monkeypatch.setattr(event_delivery, "GIVE_UP_AFTER", attempts)  # 1: the late failure is also the last one allowed
    result(host.modern("events/subscribe", params()))
    real, calls = app.state.webhooks.post, []

    def post(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            dispatch(app)
            raise httpx.ReadTimeout("late")
        return real(*args, **kwargs)
    monkeypatch.setattr(app.state.webhooks, "post", post)
    save_deck(host)
    with app.state.db.sessions() as db:
        row = db.scalar(select(EventSubscription))
        assert len(receiver.events) == 1 and row.failed == {} and not row.skipped


def test_subscribing_while_the_account_is_deleted_is_refused_cleanly(host, app, monkeypatch):
    def verify(*_):
        with app.state.db.sessions() as db:
            privacy.purge_user(db, db.scalar(select(User.id)))
    monkeypatch.setattr(events, "_verify", verify)
    assert host.modern("events/subscribe", params()).json()["error"]["code"] == events.FORBIDDEN


def test_the_endpoint_is_told_when_an_empty_account_is_removed_by_a_link(host, receiver, app):
    result(host.modern("events/subscribe", params()))
    with app.state.db.sessions() as db:
        old = db.scalar(select(Identity))
        new = User(email="new@example.com")
        db.add(new)
        db.commit()
        request = SimpleNamespace(state=SimpleNamespace(), app=app)
        with mock.patch("vault.auth.require_live_session"):
            find_or_create(db, Profile(old.provider, old.subject, None, None), new, request)
        assert db.scalar(select(EventSubscription.id)) is None
    assert len(receiver.terminated) == 1


def test_a_worker_that_cannot_start_leaves_nothing_counted(monkeypatch):
    slots, done = threading.Semaphore(1), []
    monkeypatch.setattr(threading.Thread, "start", mock.Mock(side_effect=RuntimeError("can't start new thread")))
    with pytest.raises(RuntimeError):
        pinned.bounded(lambda: None, 1, slots, "x", done=lambda: done.append(1))
    assert done == [1] and slots.acquire(blocking=False)


def test_the_notice_after_deletion_waits_for_a_slot_and_is_signed_with_the_old_key_too(host, receiver, app):
    result(host.modern("events/subscribe", params()))
    result(host.modern("events/subscribe", params(secret=OTHER_SECRET)))  # the receiver still checks with the first
    with app.state.db.sessions() as db:
        user_id = db.scalar(select(User.id))
        targets = event_delivery.ending(db, app.state.settings.session_secret, user_id)
        assert not any("example.com" in key or key.startswith("events") for key in db.scalars(select(RateHit.key)))
    real, tries = app.state.webhooks.post, []

    def post(*args, **kwargs):
        tries.append(1)
        if len(tries) == 1:
            raise webhook_sender.NotSent()
        return real(*args, **kwargs)
    with mock.patch.object(app.state.webhooks, "post", post):
        event_delivery.notify_ended(app.state.webhooks, targets, user_id)
    assert len(receiver.terminated) == 1


def test_an_endpoint_that_does_not_answer_leaves_time_for_the_others(host, receiver, app, monkeypatch):
    dead = CALLBACK + "?dead"
    result(host.modern("events/subscribe", params(url=dead)))  # created first, so served first
    result(host.modern("events/subscribe", params()))
    real, tried = app.state.webhooks.post, []

    def post(url, *args, **kwargs):
        if url == dead:
            tried.append(1)
            raise httpx.ReadTimeout("too slow")
        return real(url, *args, **kwargs)
    monkeypatch.setattr(app.state.webhooks, "post", post)
    save_deck(host, "One")
    wait_over(app)
    save_deck(host, "Two", "1 Shock\n")  # the dead one has a retry and a new event waiting
    assert len(receiver.events) == 2 and len(tried) == 2


def test_an_account_can_be_deleted_while_a_deck_with_old_versions_is_saved(host, receiver, app):
    save_deck(host)
    result(host.modern("events/subscribe", params()))
    with app.state.db.sessions() as db:
        deck = db.scalar(select(Deck))
        user_id = deck.user_id
        db.add_all(DeckVersion(deck_id=deck.id, text="x", fingerprint=str(n), source="edited", created_at=utcnow())
                   for n in range(deck_versions.KEEP))
        db.commit()
    failed = []

    def purge():
        try:
            with app.state.db.sessions() as db:
                locks.lock_account(db, user_id)
                privacy.purge_user(db, user_id)
        except Exception as exc:  # noqa: BLE001
            failed.append(exc)
    with app.state.db.sessions() as db:
        deck = db.scalar(select(Deck))
        deck.text = "1 Shock\n"
        db.flush()
        other = threading.Thread(target=purge)
        other.start()
        time.sleep(1)  # it reaches the deck and waits
        deck_versions.record(db, deck, "edited")
        db.commit()
    other.join(10)
    with app.state.db.sessions() as db:
        assert failed == [] and db.get(User, user_id) is None


def test_a_subscription_renewed_while_its_end_is_announced_is_kept(host, receiver, app, monkeypatch):
    result(host.modern("events/subscribe", params()))
    with app.state.db.sessions() as db:
        db.execute(update(EventSubscription).values(credential_id=999_999))  # the old connection is gone
        db.commit()
    real = app.state.webhooks.post

    def post(*args, **kwargs):
        monkeypatch.setattr(app.state.webhooks, "post", real)
        result(host.modern("events/subscribe", params()))  # connected again meanwhile
        return real(*args, **kwargs)
    monkeypatch.setattr(app.state.webhooks, "post", post)
    dispatch(app)
    with app.state.db.sessions() as db:
        assert db.scalar(select(EventSubscription.id)) is not None


def test_a_subscription_that_lapses_during_its_refresh_says_events_may_be_missing(host, receiver, app, monkeypatch):
    result(host.modern("events/subscribe", params()))
    real = locks.lock_account

    def lapse(db, user_id):
        db.execute(update(EventSubscription).values(expires_at=utcnow() - timedelta(seconds=1)))
        db.commit()
        return real(db, user_id)
    monkeypatch.setattr(events.locks, "lock_account", lapse)
    assert result(host.modern("events/subscribe", params()))["truncated"] is True


def test_the_daily_job_does_not_wait_for_a_subscription_in_use(host, receiver, app):
    result(host.modern("events/subscribe", params()))
    with app.state.db.sessions() as holder, app.state.db.sessions() as job:
        holder.execute(update(EventSubscription).values(expires_at=utcnow() - timedelta(seconds=1)))
        holder.commit()
        holder.scalar(select(EventSubscription.id).with_for_update())
        job.execute(text("SET LOCAL lock_timeout = '1s'"))
        assert retention.prune_event_subscriptions(job) == 0
        holder.rollback()
        assert retention.prune_event_subscriptions(job) == 1
