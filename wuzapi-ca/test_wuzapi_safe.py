"""The filter is the only thing between the WuzAPI's answers (tokens included) and the chat."""

from __future__ import annotations

import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from wuzapi_safe import summarize  # noqa: E402

TOKEN = "tok3n-d0-n0t-print-a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6"
SECRET_QUERY = "s3cr3t-in-query"


def joined(mode: str, payload: object) -> str:
    return "\n".join(summarize(mode, json.dumps(payload)))


def test_admin_list_never_prints_tokens_or_query():
    payload = {
        "code": 200,
        "success": True,
        "data": [
            {
                "id": "bec45bb93cbd24cbec32941ec3c93a12",
                "name": "poc-nf",
                "token": TOKEN,
                "jid": "558499998888:12@s.whatsapp.net",
                "webhook": f"https://user:{SECRET_QUERY}@poc.example/hook?k={SECRET_QUERY}",
                "connected": True,
                "loggedIn": True,
                "events": "Message",
                "qrcode": "data:image/png;base64,AAAA",
                "s3_secret_key": SECRET_QUERY,
            }
        ],
    }
    out = joined("users", payload)
    assert TOKEN not in out
    assert SECRET_QUERY not in out
    assert "558499998888" not in out
    assert "sessao=poc-nf" in out
    assert "webhook=https://poc.example/hook" in out


def test_create_response_echoes_token_but_filter_drops_it():
    payload = {"code": 201, "success": True, "data": {"id": "x", "name": "poc-nf", "token": TOKEN}}
    out = joined("create", payload)
    assert TOKEN not in out
    assert "'name': 'poc-nf'" in out


def test_connect_response_drops_jid_and_webhook_query():
    payload = {
        "code": 200,
        "success": True,
        "data": {
            "details": "Connected!",
            "events": "Message",
            "jid": "558499998888.0:53@s.whatsapp.net",
            "webhook": f"https://poc.example/hook?request={SECRET_QUERY}",
        },
    }
    out = joined("connect", payload)
    assert SECRET_QUERY not in out
    assert "558499998888" not in out
    assert "Connected!" in out


def test_pairing_code_is_the_one_value_that_gets_out():
    out = joined("pair", {"code": 200, "success": True, "data": {"LinkingCode": "9H3J-H3J8"}})
    assert "LinkingCode=9H3J-H3J8" in out


def test_error_object_is_never_echoed_whole():
    out = joined("pair", {"code": 500, "success": False, "data": {"token": TOKEN}})
    assert TOKEN not in out


def test_non_json_prints_only_its_size():
    out = "\n".join(summarize("status", f"<html>{TOKEN}</html>"))
    assert TOKEN not in out
    assert "nao-JSON" in out


def test_error_message_from_respond_is_shown():
    out = joined("pair", {"code": 400, "success": False, "error": "already paired"})
    assert "erro=already paired" in out


def test_unwrapped_details_answer_is_shown():
    out = joined("hmac", {"Details": "HMAC configuration saved successfully"})
    assert "success=True" in out and "HMAC configuration saved" in out


def test_hmac_status_never_echoes_the_value():
    assert joined("hmac-status", {"hmac_key": "***"}) == "hmac_configurado=True"
    assert joined("hmac-status", {"hmac_key": ""}) == "hmac_configurado=False"
    assert TOKEN not in joined("hmac-status", {"hmac_key": TOKEN})


def test_url_keeps_port_but_not_userinfo_or_query():
    out = joined(
        "webhook",
        {"code": 200, "success": True, "data": {"webhook": f"http://u:{SECRET_QUERY}@relay:8080/hook?k=1"}},
    )
    assert "http://relay:8080/hook" in out and SECRET_QUERY not in out


def test_status_reads_lower_camel_case_keys():
    doc = {
        "code": 200,
        "success": True,
        "data": {"connected": True, "loggedIn": True, "jid": "x", "token": TOKEN},
    }
    out = joined("status", doc)
    assert "Connected=True LoggedIn=True" in out and TOKEN not in out


def test_check_mode_gives_presence_and_jid():
    doc = {
        "code": 200,
        "success": True,
        "data": {"Users": [{"Query": "x", "IsInWhatsapp": True, "JID": "1@lid"}]},
    }
    assert joined("check", doc) == "True 1@lid"
    assert joined("check", {"code": 500, "success": False, "error": "boom"}).startswith("success=False")


def test_lid_mode_gives_lid_or_dash():
    assert joined("lid", {"code": 200, "success": True, "data": {"jid": "a", "lid": "9@lid"}}) == "9@lid"
    assert joined("lid", {"code": 404, "success": False, "error": "LID not found"}).startswith(
        "success=False"
    )
