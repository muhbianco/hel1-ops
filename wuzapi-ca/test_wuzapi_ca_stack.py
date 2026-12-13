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
    assert set(paths) == {("PathPrefix", "/chat/send/"), ("Path", "/session/status")}
    for forbidden in ("/admin", "/webhook", "/session/hmac", "/session/logout", "/user"):
        assert forbidden not in r


def test_service_name_does_not_shadow_the_main_wuzapi_alias():
    # `wuzapi` on chatbot-net is the main instance (api-agents, megapromooz, sesi-vagas).
    assert not re.search(r"^  wuzapi:\s*$", STACK, re.M)


def test_log_level_does_not_print_session_tokens():
    level = re.search(r"^\s*LOG_LEVEL:\s*(\S+)", STACK, re.M)
    assert level and level.group(1).strip("\"'") in {"warn", "error"}


def test_image_is_pinned():
    image = re.search(r"^\s*image:\s*(\S+)", STACK, re.M).group(1)
    assert ":" in image and not image.endswith(":latest")
