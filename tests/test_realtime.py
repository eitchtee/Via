import asyncio
import json

import httpx
import pytest
from httpx import AsyncClient

from via.db.models import Device as DeviceRow
from via.notify.hub import EventHub, sse_events

from .conftest import Api, auth, expect


async def test_long_poll_wakes_up_on_push(api: Api, client: AsyncClient) -> None:
    session = await api.user()
    phone = await api.device(session, "phone")
    laptop = await api.device(session, "laptop")

    async def send_later() -> None:
        await asyncio.sleep(0.2)
        await api.send(phone.headers, kind="note", body="wake up")

    loop = asyncio.get_running_loop()
    started = loop.time()
    poll, _ = await asyncio.gather(
        client.get("/v1/inbox?wait=10", headers=laptop.headers), send_later()
    )
    assert loop.time() - started < 5
    assert [i["body"] for i in expect(poll, 200)["items"]] == ["wake up"]


async def test_long_poll_times_out_empty(api: Api, client: AsyncClient) -> None:
    session = await api.user()
    laptop = await api.device(session, "laptop")
    r = await client.get("/v1/inbox?wait=1", headers=laptop.headers)
    assert expect(r, 200) == {"items": [], "cursor": None}


async def test_sse_stream() -> None:
    hub = EventHub()
    stream = sse_events(hub, "dev1", heartbeat=0.05)
    assert "event: ready" in await anext(stream)
    assert await anext(stream) == ": ping\n\n"
    hub.publish("dev1", {"type": "push", "id": "p1", "kind": "note"})
    hub.publish("dev2", {"type": "push", "id": "other", "kind": "note"})
    event = await anext(stream)
    assert event.startswith("event: push\n")
    assert json.loads(event.split("data: ")[1]) == {"type": "push", "id": "p1", "kind": "note"}
    hub.close()
    assert [e async for e in stream] == []
    assert not hub.is_connected("dev1")


async def test_sse_endpoint_requires_device_token(api: Api, client: AsyncClient) -> None:
    session = await api.user()
    expect(await client.get("/v1/inbox/events", headers=auth(session)), 403)


async def test_push_providers(api: Api, client: AsyncClient) -> None:
    requests: list[httpx.Request] = []
    gone = {"https://up.example/gone"}

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(410 if str(request.url) in gone else 200)

    dispatcher = api.ctx.dispatcher
    dispatcher.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    dispatcher.relay_url = "https://relay.example"
    dispatcher.relay_headers = {"X-Via-Instance-Key": "instance-key"}

    session = await api.user()
    phone = await api.device(session, "phone")
    up = await api.device(session, "up")
    fcm = await api.device(session, "fcm")
    stale = await api.device(session, "stale")
    for device, body in [
        (up, {"provider": "unifiedpush", "endpoint": "https://up.example/abc"}),
        (fcm, {"provider": "fcm_relay", "token": "fcm-token-1"}),
        (stale, {"provider": "unifiedpush", "endpoint": "https://up.example/gone"}),
    ]:
        expect(await client.put("/v1/devices/me/push", json=body, headers=device.headers), 200)

    push = await api.send(phone.headers, kind="note", body="secret content")
    await dispatcher.drain()

    by_url = {str(r.url): json.loads(r.content) for r in requests}
    wake = {"t": "wake", "id": push["id"]}
    assert by_url == {
        "https://up.example/abc": wake,
        "https://relay.example/v1/wake": {"token": "fcm-token-1", "id": push["id"]},
        "https://up.example/gone": wake,
    }
    assert all(b"secret" not in r.content for r in requests)
    relay_request = next(r for r in requests if r.url.host == "relay.example")
    assert relay_request.headers["x-via-instance-key"] == "instance-key"
    assert all("x-via-instance-key" not in r.headers for r in requests if r is not relay_request)

    # A 410 from the endpoint clears that device's registration.
    async with api.ctx.sessionmaker() as db:
        row = await db.get(DeviceRow, stale.id)
        assert row is not None and row.push_provider == "none" and row.push_target is None


async def _provider(api: Api, device_id: str) -> str:
    async with api.ctx.sessionmaker() as db:
        row = await db.get(DeviceRow, device_id)
        assert row is not None
        return row.push_provider


async def test_relay_errors(api: Api, client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("via.notify.dispatcher._RETRY_DELAYS", (0, 0))
    replies: list[int] = []
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(replies.pop(0))

    dispatcher = api.ctx.dispatcher
    dispatcher.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    dispatcher.relay_url = "https://relay.example"
    session = await api.user()
    phone = await api.device(session, "phone")
    laptop = await api.device(session, "laptop")
    register = {"provider": "fcm_relay", "token": "fcm-token-1"}
    expect(await client.put("/v1/devices/me/push", json=register, headers=phone.headers), 200)

    # (relay replies, requests made, registration afterwards)
    for statuses, expected_calls, provider in [
        ([404], 1, "fcm_relay"),  # a proxy without its backend, or a wrong URL
        ([503, 502, 200], 3, "fcm_relay"),
        ([503, 503, 503], 3, "fcm_relay"),
        ([410], 1, "none"),
    ]:
        replies[:], calls = statuses, 0
        await api.send(laptop.headers, kind="note", body="hi")
        await dispatcher.drain()
        assert calls == expected_calls, statuses
        assert await _provider(api, phone.id) == provider, statuses


async def test_late_gone_reply_keeps_a_newer_registration(api: Api, client: AsyncClient) -> None:
    asked, answer = asyncio.Event(), asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        asked.set()
        await answer.wait()
        return httpx.Response(410)

    dispatcher = api.ctx.dispatcher
    dispatcher.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    session = await api.user()
    phone = await api.device(session, "phone")
    laptop = await api.device(session, "laptop")

    async def register(path: str) -> None:
        body = {"provider": "unifiedpush", "endpoint": f"https://up.example/{path}"}
        expect(await client.put("/v1/devices/me/push", json=body, headers=phone.headers), 200)

    await register("old")
    await api.send(laptop.headers, kind="note", body="hi")
    await asked.wait()
    await register("new")
    answer.set()
    await dispatcher.drain()
    assert await _provider(api, phone.id) == "unifiedpush"


@pytest.mark.parametrize(
    ("addresses", "connects_to"),
    [
        (["10.0.0.5"], None),
        (["127.0.0.1", "::1", "::ffff:192.168.1.1", "169.254.169.254"], None),
        (["10.0.0.5", "93.184.216.34"], "93.184.216.34"),
    ],
)
async def test_endpoints_on_private_networks_are_refused(
    api: Api,
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    addresses: list[str],
    connects_to: str | None,
) -> None:
    async def resolve(host: str, port: int) -> list[str]:
        assert (host, port) == ("up.example", 8443)
        return addresses

    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200)

    monkeypatch.setattr("via.notify.dispatcher._resolve", resolve)
    dispatcher = api.ctx.dispatcher
    dispatcher.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    dispatcher.allow_private = False
    session = await api.user()
    phone = await api.device(session, "phone")
    laptop = await api.device(session, "laptop")
    body = {"provider": "unifiedpush", "endpoint": "https://up.example:8443/x"}
    expect(await client.put("/v1/devices/me/push", json=body, headers=phone.headers), 200)
    await api.send(laptop.headers, kind="note", body="hi")
    await dispatcher.drain()
    assert [r.url.host for r in requests] == ([connects_to] if connects_to else [])
    for request in requests:
        assert request.headers["host"] == "up.example:8443"
        assert request.extensions["sni_hostname"] == "up.example"


async def test_slow_endpoints_only_hold_up_their_owner(api: Api, client: AsyncClient) -> None:
    release = asyncio.Event()
    bob_woken = asyncio.Event()
    woken: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        woken.append(request.url.host)
        if request.url.host == "ok.example":
            bob_woken.set()
        if request.url.host == "slow.example":
            await release.wait()
        return httpx.Response(200)

    dispatcher = api.ctx.dispatcher
    dispatcher.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    senders = {}
    for user, host in [("mallory", "slow.example"), ("bob", "ok.example")]:
        session = await api.user(user)
        phone = await api.device(session, "phone")
        senders[user] = await api.device(session, "laptop")
        body = {"provider": "unifiedpush", "endpoint": f"https://{host}/x"}
        expect(await client.put("/v1/devices/me/push", json=body, headers=phone.headers), 200)
    for _ in range(8):
        await api.send(senders["mallory"].headers, kind="note", body="x")
    await api.send(senders["bob"].headers, kind="note", body="x")
    await asyncio.wait_for(bob_woken.wait(), 5)
    assert woken.count("slow.example") == 5
    release.set()
    await dispatcher.drain()
    assert woken.count("slow.example") == 8
