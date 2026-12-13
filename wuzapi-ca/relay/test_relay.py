"""The relay is what keeps the owner's personal chats on hel1. Each test is one way to leak."""

from __future__ import annotations

import http.client
import json
import logging
import pathlib
import sys
import threading
from http.server import ThreadingHTTPServer

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import relay  # noqa: E402

IN_KEY = b"i" * 40
OUT_KEY = "o" * 40
TESTER = "5511988887777"  # allowlisted, written with the 9th digit
SECRET_TEXT = "texto-pessoal-que-nao-pode-sair"


def event(info: dict, text: str = SECRET_TEXT) -> dict:
    return {"type": "Message", "event": {"Info": info, "Message": {"conversation": text}}}


def incoming(sender: str, **extra: object) -> dict:
    return event({"ID": "3EB0AA", "Chat": sender, "Sender": sender, "IsFromMe": False, **extra})


ALLOWED = relay.parse_allowlist(f"{TESTER}, 21 97777-6666")


# ---------- phones ----------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("5511988887777", {"5511988887777", "551188887777"}),
        ("551188887777", {"551188887777", "5511988887777"}),
        ("(11) 98888-7777", {"5511988887777", "551188887777"}),
        ("551133334444", {"551133334444"}),  # landline: no 9th digit to add
        ("123", set()),
        ("14155550100", set()),  # not BR
        ("5511888887777", set()),  # 9-digit local that is not a mobile
        ("5501988887777", set()),  # DDD with 0
        ("55999998888", {"5555999998888", "555599998888"}),  # DDD 55 (RS), local
    ],
)
def test_br_variants(raw, expected):
    assert relay.br_variants(raw) == expected


# ---------- decision ----------


def test_allowlisted_sender_without_9th_digit_is_forwarded():
    d = relay.decide(incoming("551188887777@s.whatsapp.net"), ALLOWED)
    assert d.forward and d.peer == "551188887777"


def test_unknown_sender_is_dropped():
    d = relay.decide(incoming("5584911112222@s.whatsapp.net"), ALLOWED)
    assert not d.forward and d.reason == "fora-da-lista"


def test_group_message_from_allowlisted_sender_is_dropped():
    payload = event(
        {"Chat": "1203630@g.us", "Sender": "551188887777@s.whatsapp.net", "IsGroup": True, "ID": "x"}
    )
    assert not relay.decide(payload, ALLOWED).forward


@pytest.mark.parametrize("chat", ["status@broadcast", "123@newsletter", "999@g.us"])
def test_broadcast_and_newsletter_are_dropped_even_without_is_group(chat):
    assert not relay.decide(event({"Chat": chat, "Sender": TESTER + "@s.whatsapp.net"}), ALLOWED).forward


def test_lid_sender_uses_sender_alt():
    payload = incoming("987654321@lid", SenderAlt="551188887777@s.whatsapp.net")
    assert relay.decide(payload, ALLOWED).forward


def test_lid_without_phone_is_dropped():
    d = relay.decide(incoming("987654321@lid"), ALLOWED)
    assert not d.forward and d.reason == "sem-telefone"


def test_owner_reply_in_allowlisted_chat_is_forwarded_so_the_poc_can_go_quiet():
    payload = event(
        {
            "ID": "3EB0BB",
            "Chat": "987654321@lid",
            "RecipientAlt": "551188887777@s.whatsapp.net",
            "Sender": "558481653816@s.whatsapp.net",
            "IsFromMe": True,
        }
    )
    assert relay.decide(payload, ALLOWED).forward


def test_owner_message_to_anyone_else_is_dropped():
    payload = event(
        {
            "Chat": "5584911112222@s.whatsapp.net",
            "Sender": "551188887777@s.whatsapp.net",  # sender is never the peer of an own message
            "IsFromMe": True,
        }
    )
    assert not relay.decide(payload, ALLOWED).forward


def test_non_message_events_are_dropped():
    assert not relay.decide({"type": "ReadReceipt", "event": {}}, ALLOWED).forward


def test_empty_allowlist_forwards_nothing():
    assert not relay.decide(incoming(TESTER + "@s.whatsapp.net"), frozenset()).forward


# ---------- handle ----------


def settings(forward=None, allowed=ALLOWED) -> relay.Settings:
    return relay.Settings(IN_KEY, allowed, forward)


def test_forward_success_answers_200_and_logs_no_text(caplog):
    sent = []

    def fake(body, content_type):
        sent.append(body)
        return 200

    caplog.set_level(logging.INFO, logger="relay")
    body = json.dumps(incoming(TESTER + "@s.whatsapp.net")).encode()
    assert relay.handle(settings(fake), json.loads(body), body, "application/json") == 200
    assert sent == [body]  # raw body, unchanged
    assert SECRET_TEXT not in caplog.text
    assert TESTER not in caplog.text and "7777" in caplog.text


def test_dropped_message_never_reaches_the_forwarder():
    def boom(body, content_type):
        raise AssertionError("must not forward")

    payload = incoming("5584911112222@s.whatsapp.net")
    assert relay.handle(settings(boom), payload, b"{}", "application/json") == 204


def test_no_target_configured_forwards_nothing():
    assert relay.handle(settings(None), incoming(TESTER + "@s.whatsapp.net"), b"{}", "x") == 204


@pytest.mark.parametrize(("poc_status", "expected"), [(503, 502), (401, 200), (204, 200)])
def test_poc_status_mapping(poc_status, expected):
    payload = incoming(TESTER + "@s.whatsapp.net")
    assert relay.handle(settings(lambda b, c: poc_status), payload, b"{}", "x") == expected


def test_network_failure_makes_wuzapi_retry():
    def down(body, content_type):
        raise TimeoutError("timed out")

    assert relay.handle(settings(down), incoming(TESTER + "@s.whatsapp.net"), b"{}", "x") == 502


# ---------- settings ----------


def test_http_target_is_refused():
    with pytest.raises(SystemExit):
        relay.load_settings(
            {
                "RELAY_IN_HMAC_KEY": "i" * 40,
                "RELAY_OUT_HMAC_KEY": OUT_KEY,
                "RELAY_TARGET_URL": "http://x/hook",
            }
        )


def test_short_keys_are_refused():
    with pytest.raises(SystemExit):
        relay.load_settings({"RELAY_IN_HMAC_KEY": "short", "RELAY_OUT_HMAC_KEY": OUT_KEY})


def test_settings_count_numbers_not_variants():
    s = relay.load_settings(
        {
            "RELAY_IN_HMAC_KEY": "i" * 40,
            "RELAY_OUT_HMAC_KEY": OUT_KEY,
            "RELAY_ALLOWED_PHONES": "5511988887777",
        }
    )
    assert s.allowed_count == 1 and s.forward is None


def test_forwarder_signs_with_the_outbound_key():
    body = b'{"a":1}'
    assert relay.sign(OUT_KEY.encode(), body) != relay.sign(IN_KEY, body)


# ---------- HTTP surface ----------


@pytest.fixture
def server():
    calls = []

    def fake(body, content_type):
        calls.append(body)
        return 200

    srv = ThreadingHTTPServer(("127.0.0.1", 0), relay.make_handler(settings(fake)))
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv.server_address[1], calls
    srv.shutdown()


def post(port: int, body: bytes, signature: str | None, path: str = "/hook") -> int:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    headers = {"Content-Type": "application/json"}
    if signature is not None:
        headers["x-hmac-signature"] = signature
    conn.request("POST", path, body=body, headers=headers)
    status = conn.getresponse().status
    conn.close()
    return status


def test_http_valid_signature_forwards(server):
    port, calls = server
    body = json.dumps(incoming(TESTER + "@s.whatsapp.net")).encode()
    assert post(port, body, relay.sign(IN_KEY, body)) == 200
    assert calls == [body]


def test_http_bad_signature_is_refused(server):
    port, calls = server
    body = json.dumps(incoming(TESTER + "@s.whatsapp.net")).encode()
    assert post(port, body, "00" * 32) == 401
    assert post(port, body, None) == 401
    assert calls == []


def test_http_other_paths_are_404(server):
    port, _ = server
    assert post(port, b"{}", relay.sign(IN_KEY, b"{}"), path="/admin") == 404


def test_http_oversized_body_is_refused(server, monkeypatch):
    port, calls = server
    monkeypatch.setattr(relay, "MAX_BODY_BYTES", 10)
    body = b"x" * 11
    assert post(port, body, relay.sign(IN_KEY, body)) == 413
    assert calls == []


# ---------- LID (WhatsApp sends most 1:1 chats with the LID only) ----------

TESTER_LID = "123456789012345"
LIDS = relay.parse_lid_map(f"{TESTER_LID}=551188887777, 999999999999=5584911112222, x=1", ALLOWED)


def test_lid_map_only_keeps_allowlisted_phones():
    assert LIDS == {TESTER_LID: "551188887777"}


def test_lid_only_incoming_from_tester_is_forwarded_and_sender_alt_filled():
    d = relay.decide(incoming(f"{TESTER_LID}:3@lid"), ALLOWED, LIDS)
    assert d.forward and d.peer == "551188887777"
    assert d.fill == ("SenderAlt", "551188887777@s.whatsapp.net")


def test_owner_reply_in_lid_chat_without_recipient_alt_is_forwarded():
    payload = event(
        {
            "ID": "3EB0CC",
            "Chat": f"{TESTER_LID}@lid",
            "Sender": "777@lid",
            "IsFromMe": True,
            "RecipientAlt": "",
        }
    )
    d = relay.decide(payload, ALLOWED, LIDS)
    assert d.forward and d.fill == ("RecipientAlt", "551188887777@s.whatsapp.net")


def test_lid_outside_the_map_is_dropped_with_its_shape_but_no_number():
    payload = event({"ID": "3EB0DD", "Chat": "555@lid", "Sender": "777@lid", "IsFromMe": True})
    d = relay.decide(payload, ALLOWED, LIDS)
    assert not d.forward and d.reason == "sem-telefone"
    assert d.detail == "fromme=True chat=@lid"


def test_phone_in_alt_wins_and_nothing_is_filled():
    payload = incoming(f"{TESTER_LID}@lid", SenderAlt="551188887777@s.whatsapp.net")
    d = relay.decide(payload, ALLOWED, LIDS)
    assert d.forward and d.fill is None


def test_lid_of_number_off_the_list_opens_nothing():
    lids = relay.parse_lid_map("999999999999=5584911112222", ALLOWED)
    assert not relay.decide(incoming("999999999999@lid"), ALLOWED, lids).forward


def test_filled_body_keeps_everything_else_and_is_what_gets_signed(caplog):
    sent = []
    caplog.set_level(logging.INFO, logger="relay")
    payload = incoming(f"{TESTER_LID}@lid", SenderAlt="")
    payload["userID"] = "abc"
    body = json.dumps(payload).encode()
    s = relay.Settings(IN_KEY, ALLOWED, lambda b, c: sent.append(b) or 200, 1, LIDS)
    assert relay.handle(s, json.loads(body), body, "application/json") == 200
    got = json.loads(sent[0])
    assert got["event"]["Info"]["SenderAlt"] == "551188887777@s.whatsapp.net"
    got["event"]["Info"]["SenderAlt"] = ""
    assert got == payload
    assert "preenchido=SenderAlt" in caplog.text and SECRET_TEXT not in caplog.text


def test_settings_load_lids_for_allowlisted_numbers_only():
    s = relay.load_settings(
        {
            "RELAY_IN_HMAC_KEY": "i" * 40,
            "RELAY_OUT_HMAC_KEY": OUT_KEY,
            "RELAY_ALLOWED_PHONES": "5511988887777",
            "RELAY_ALLOWED_LIDS": f"{TESTER_LID}=551188887777,999999999999=5584911112222",
        }
    )
    assert s.lids == {TESTER_LID: "551188887777"}
