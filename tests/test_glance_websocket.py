"""HA-integration tests for the live-update websocket of the glasses."""

from __future__ import annotations

import aiohttp
import pytest

from custom_components.smart_glasses.const import DOMAIN, WS_AUTH_FAILURES_PER_IP_PER_MIN

WS = "/api/smart_glasses/glance/ws"
SAME_ORIGIN = {"Sec-Fetch-Site": "same-origin"}


async def _pair(glasses, admin) -> tuple[str, str]:
    """Pair a set of glasses. Returns its session id and token."""
    started = await (await glasses.post("/api/smart_glasses/pair/start")).json()
    sid = started["session_id"]
    approve = await admin.post(
        "/api/smart_glasses/pair/approve",
        json={"code": started["code"], "session_id": sid},
    )
    assert approve.status == 200, await approve.text()
    pickup = await glasses.get(f"/api/smart_glasses/pair/{sid}/token")
    return sid, (await pickup.json())["token"]


async def _pin_lamp(hass) -> None:
    """Put light.lamp on a card."""
    cards = [{"id": "c", "title": "C", "items": [{"type": "entity", "entity_id": "light.lamp"}]}]
    await hass.data[DOMAIN]["store"].async_set_cards(cards)


async def _login(ws, token) -> dict:
    """Send the first frame and return the answer."""
    await ws.send_json({"type": "auth", "access_token": token})
    return await ws.receive_json(timeout=5)


@pytest.mark.asyncio
async def test_paired_glasses_get_updates_of_card_entities_only(
    hass_with_smart_glasses, hass_client, hass_client_no_auth
):
    hass = hass_with_smart_glasses
    glasses = await hass_client_no_auth()
    _sid, token = await _pair(glasses, await hass_client())
    await _pin_lamp(hass)

    ws = await glasses.ws_connect(WS, headers=SAME_ORIGIN)
    assert await _login(ws, token) == {"type": "auth_ok"}
    hass.states.async_set("lock.door", "unlocked")
    hass.states.async_set("light.lamp", "on")
    update = await ws.receive_json(timeout=5)
    assert (update["entity_id"], update["new_state"]["state"]) == ("light.lamp", "on")
    await ws.close()


@pytest.mark.asyncio
async def test_revoking_ends_a_live_stream(
    hass_with_smart_glasses, hass_client, hass_client_no_auth
):
    hass = hass_with_smart_glasses
    glasses, admin = await hass_client_no_auth(), await hass_client()
    sid, token = await _pair(glasses, admin)
    await _pin_lamp(hass)

    ws = await glasses.ws_connect(WS)
    assert await _login(ws, token) == {"type": "auth_ok"}
    assert (await admin.delete(f"/api/smart_glasses/pair/{sid}")).status == 200
    hass.states.async_set("light.lamp", "on")
    hass.states.async_set("light.lamp", "off")
    assert await ws.receive_json(timeout=5) == {"type": "auth_invalid"}
    assert (await ws.receive(timeout=5)).type in (
        aiohttp.WSMsgType.CLOSE,
        aiohttp.WSMsgType.CLOSED,
    )


@pytest.mark.asyncio
async def test_cross_site_page_is_rejected_before_the_websocket_opens(
    hass_with_smart_glasses, hass_client_no_auth
):
    glasses = await hass_client_no_auth()
    for headers in ({"Sec-Fetch-Site": "cross-site"}, {"Origin": "https://evil.example"}):
        with pytest.raises(aiohttp.WSServerHandshakeError) as err:
            await glasses.ws_connect(WS, headers=headers)
        assert err.value.status == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("frame", ["not json", "null", "[]", "42", '"x"', "{}", '{"token": 1}'])
async def test_a_bad_first_frame_is_refused_even_with_a_valid_header(
    hass_with_smart_glasses, hass_client, hass_client_no_auth, frame
):
    glasses = await hass_client_no_auth()
    _sid, token = await _pair(glasses, await hass_client())
    ws = await glasses.ws_connect(WS, headers={"Authorization": f"Bearer {token}"})
    await ws.send_str(frame)
    assert await ws.receive_json(timeout=5) == {"type": "auth_invalid"}
    await ws.close()


@pytest.mark.asyncio
async def test_too_many_failed_logins_are_refused_before_the_websocket_opens(
    hass_with_smart_glasses, hass_client_no_auth
):
    glasses = await hass_client_no_auth()
    for _ in range(WS_AUTH_FAILURES_PER_IP_PER_MIN):
        ws = await glasses.ws_connect(WS)
        assert await _login(ws, "x" * 43) == {"type": "auth_invalid"}
        await ws.close()
    with pytest.raises(aiohttp.WSServerHandshakeError) as err:
        await glasses.ws_connect(WS)
    assert err.value.status == 429


@pytest.mark.asyncio
async def test_good_logins_do_not_count(
    hass_with_smart_glasses, hass_client, hass_client_no_auth
):
    glasses = await hass_client_no_auth()
    _sid, token = await _pair(glasses, await hass_client())
    for _ in range(WS_AUTH_FAILURES_PER_IP_PER_MIN + 5):
        ws = await glasses.ws_connect(WS)
        assert await _login(ws, token) == {"type": "auth_ok"}
        await ws.close()
