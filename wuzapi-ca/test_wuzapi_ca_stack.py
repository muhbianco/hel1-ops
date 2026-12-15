"""What the POC's WuzAPI may expose. The YAML is read as text (no PyYAML in CI).

The instance pairs the owner's personal number and its token lives on a third-party server, so
the route is the security boundary: one source IP, send + status only, closed unless asked.
"""

from __future__ import annotations

import pathlib
import re

STACK = (pathlib.Path(__file__).resolve().parent / "docker-stack.yml").read_text(encoding="utf-8")


def labels() -> list[str]:
    return [m.group(1) for m in re.finditer(r'^\s*-\s*"?(traefik\.[^"\n]+)"?\s*$', STACK, re.M)]


def rule() -> str:
    found = [lbl for lbl in labels() if lbl.startswith("traefik.http.routers.") and ".rule=" in lbl]
    assert len(found) == 1, "one router only"
    return found[0].split(".rule=", 1)[1]


def test_route_is_closed_by_default():
    assert "traefik.enable=${WUZAPI_CA_EXPOSE:-false}" in labels()


def test_route_needs_source_ip_and_path_allowlist():
    r = rule()
    assert re.search(r"ClientIP\(`[0-9.]+/32`\)", r), "one /32 source"
    assert " && ClientIP(" in r and ") && (" in r, "IP and paths are ANDed with the host"
    paths = re.findall(r"(PathPrefix|Path)\(`([^`]+)`\)", r)
    assert set(paths) == {
        ("PathPrefix", "/chat/send/"),
        ("Path", "/session/status"),
        ("Path", "/chat/downloadaudio"),  # decrypts only with a mediaKey the relay let through
        ("Path", "/chat/presence"),  # "typing..." while the agent works
    }
    for forbidden in ("/admin", "/webhook", "/session/hmac", "/session/logout", "/user"):
        assert forbidden not in r


def test_service_name_does_not_shadow_the_main_wuzapi_alias():
    # `wuzapi` on chatbot-net is the main instance (api-agents, megapromooz, sesi-vagas).
    assert not re.search(r"^  wuzapi:\s*$", STACK, re.M)


def service_block(name: str) -> str:
    match = re.search(rf"^  {re.escape(name)}:\n(.*?)(?=^  \S|^\S)", STACK, re.M | re.S)
    assert match, name
    return match.group(1)


def test_wuzapi_does_not_download_media():
    assert 'command: ["-skipmedia"]' in service_block("wuzapi-ca")


def test_relay_is_private_and_has_no_route():
    relay = service_block("wuzapi-ca-relay")
    assert "traefik." not in relay
    assert "chatbot-net" not in relay
    assert "ports:" not in relay


def test_relay_fails_closed_by_default():
    relay = service_block("wuzapi-ca-relay")
    assert "RELAY_TARGET_URL: ${WUZAPI_CA_TARGET_URL:-}" in relay
    assert "RELAY_ALLOWED_PHONES: ${WUZAPI_CA_ALLOWED_PHONES:-}" in relay


def test_webhook_can_only_point_at_the_relay():
    script = (pathlib.Path(__file__).resolve().parent / "wuzapi-ca.sh").read_text(encoding="utf-8")
    assert "RELAY_URL=http://wuzapi-ca-relay:8080/hook" in script
    body = script.split("cmd_webhook() {", 1)[1].split("\n}\n", 1)[0]
    assert "${1" not in body and "$1" not in body, "no URL argument: the relay cannot be bypassed"


def test_images_are_pinned():
    images = re.findall(r"^\s*image:\s*(\S+)", STACK, re.M)
    assert len(images) == 2
    for image in images:
        assert ":" in image and not image.endswith(":latest")


def test_script_finds_the_wuzapi_container_by_exact_service_name():
    # `docker ps --filter name=` is a substring regex: it also matched the relay container.
    script = (pathlib.Path(__file__).resolve().parent / "wuzapi-ca.sh").read_text(encoding="utf-8")
    assert "label=com.docker.swarm.service.name=${SERVICE}" in script
    assert '--filter "name=' not in script


def test_webhook_uses_the_field_the_handler_reads():
    # spec.yml says `webhook`; SetWebhook decodes `webhookurl` and silently stores "" otherwise.
    script = (pathlib.Path(__file__).resolve().parent / "wuzapi-ca.sh").read_text(encoding="utf-8")
    assert '\\"webhookurl\\"' in script


def test_relay_lid_map_is_empty_by_default():
    assert "RELAY_ALLOWED_LIDS: ${WUZAPI_CA_ALLOWED_LIDS:-}" in STACK
