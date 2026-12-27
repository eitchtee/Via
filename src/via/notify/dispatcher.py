"""Wakes devices up when something arrives in their inbox.

Wake-ups never carry content: at most the push id and kind. The device then fetches over
the authenticated API. Channels:

* the in-process hub (SSE streams and long-polls), always;
* UnifiedPush: POST to the endpoint the device registered;
* FCM: POST to the Via push relay, which holds the Firebase credentials of the official app.
"""

from __future__ import annotations

import asyncio
import logging
import socket
from collections.abc import Coroutine
from ipaddress import IPv6Address, ip_address
from typing import Any
from weakref import WeakValueDictionary

import httpx
from sqlalchemy import update

from via import __version__
from via.crypto import DecryptionError, MasterKey
from via.db.engine import SessionMaker
from via.db.models import (
    PROVIDER_FCM_RELAY,
    PROVIDER_NONE,
    PROVIDER_UNIFIEDPUSH,
    Device,
)
from via.notify.hub import EventHub

log = logging.getLogger(__name__)


_TIMEOUT = 10  # for a whole request: httpx's own timeouts are per read
_MAX_PER_USER = 5  # concurrent UnifiedPush requests to one user's endpoints
_MAX_WAIT = 60  # after this long in that user's queue, a wake-up is dropped
_RETRY_DELAYS = (5, 30)  # when the relay is unavailable


def push_target_aad(device_id: str) -> bytes:
    return b"via/push-target/" + device_id.encode()


def _is_public(address: str) -> bool:
    ip = ip_address(address.partition("%")[0])
    if isinstance(ip, IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


async def _resolve(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


class Dispatcher:
    def __init__(
        self,
        hub: EventHub,
        master: MasterKey,
        sessionmaker: SessionMaker,
        relay_url: str,
        relay_key: str | None = None,
        http: httpx.AsyncClient | None = None,
        *,
        allow_private: bool = False,
    ) -> None:
        self.hub = hub
        self.master = master
        self.sessionmaker = sessionmaker
        self.allow_private = allow_private
        self.relay_url = relay_url.rstrip("/")
        self.relay_headers = {"X-Via-Instance-Key": relay_key} if relay_key else {}
        self.http = http or httpx.AsyncClient(
            timeout=10, headers={"User-Agent": f"via-server/{__version__}"}
        )
        self._tasks: set[asyncio.Task[None]] = set()
        self._user_slots: WeakValueDictionary[str, asyncio.Semaphore] = WeakValueDictionary()

    def notify(self, device: Device, push_id: str, kind: str) -> None:
        self.hub.publish(device.id, {"type": "push", "id": push_id, "kind": kind})
        if (
            device.push_provider not in (PROVIDER_UNIFIEDPUSH, PROVIDER_FCM_RELAY)
            or device.push_target is None
        ):
            return
        try:
            target = self.master.open(device.push_target, push_target_aad(device.id)).decode()
        except DecryptionError:
            log.error("cannot decrypt push target of device %s", device.id)
            return
        payload = {"t": "wake", "id": push_id}
        if device.push_provider == PROVIDER_UNIFIEDPUSH:
            self._spawn(self._wake_endpoint(device, target, payload))
        elif self.relay_url:
            self._spawn(self._wake_relay(device, {"token": target, "id": push_id}))

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _wake_endpoint(self, device: Device, url: str, payload: dict[str, str]) -> None:
        # One user's slow endpoints must not use up the connections everyone shares.
        slots = self._user_slots.get(device.user_id)
        if slots is None:
            slots = self._user_slots[device.user_id] = asyncio.Semaphore(_MAX_PER_USER)
        try:
            async with asyncio.timeout(_MAX_WAIT), slots:
                response = await self._post_endpoint(device, url, payload)
        except TimeoutError:
            log.warning("unifiedpush wake-up for device %s dropped: too many queued", device.id)
            return
        if response is not None and response.status_code in (404, 410):
            await self._clear(device, PROVIDER_UNIFIEDPUSH)

    async def _post_endpoint(
        self, device: Device, url: str, payload: dict[str, str]
    ) -> httpx.Response | None:
        """POST to a URL a user chose, but not into this server's own network."""
        if self.allow_private:
            return await self._post(device, PROVIDER_UNIFIEDPUSH, url, payload)
        try:
            target = httpx.URL(url)
            port = target.port or (443 if target.scheme == "https" else 80)
            addresses = await _resolve(target.host, port)
        except (httpx.InvalidURL, OSError, UnicodeError) as e:
            log.warning("cannot resolve the unifiedpush endpoint of device %s: %r", device.id, e)
            return None
        public = [a for a in addresses if _is_public(a)]
        if not public:
            log.warning(
                "unifiedpush endpoint of device %s is on a private network; set "
                "VIA_UNIFIEDPUSH_ALLOW_PRIVATE=true to allow that",
                device.id,
            )
            return None
        # Connect to the address that was checked: the name could resolve differently next time.
        headers = {"Host": target.netloc.decode("ascii")}
        for address in public[:2]:
            response = await self._post(
                device,
                PROVIDER_UNIFIEDPUSH,
                target.copy_with(host=address),
                payload,
                headers,
                {"sni_hostname": target.raw_host.decode("ascii")},
            )
            if response is not None:
                return response
        return None

    async def _wake_relay(self, device: Device, payload: dict[str, str]) -> None:
        url = f"{self.relay_url}/v1/wake"
        for delay in (*_RETRY_DELAYS, None):
            response = await self._post(
                device, PROVIDER_FCM_RELAY, url, payload, self.relay_headers
            )
            if response is not None:
                # Only 410 means the token is gone. A 404 comes from a proxy or a wrong URL.
                if response.status_code == 410:
                    await self._clear(device, PROVIDER_FCM_RELAY)
                if response.status_code not in (429, 502, 503, 504):
                    return
                retry_after = response.headers.get("retry-after", "")
                if delay is not None and retry_after.isdigit():
                    delay = max(delay, int(retry_after[:9]))
            if delay is None or delay > _MAX_WAIT:
                return
            await asyncio.sleep(delay)

    async def _post(
        self,
        device: Device,
        provider: str,
        url: str | httpx.URL,
        payload: dict[str, str],
        headers: dict[str, str] | None = None,
        extensions: dict[str, str] | None = None,
    ) -> httpx.Response | None:
        """POST a wake-up. An endpoint's response body isn't read: it could be endless."""
        try:
            async with (
                asyncio.timeout(_TIMEOUT),
                self.http.stream(
                    "POST", url, json=payload, headers=headers, extensions=extensions
                ) as response,
            ):
                if provider == PROVIDER_FCM_RELAY:
                    await response.aread()  # so the connection can be reused
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError) as e:
            log.warning("%s wake-up for device %s failed: %r", provider, device.id, e)
            return None
        if response.is_error:
            log.warning(
                "%s wake-up for device %s returned %s", provider, device.id, response.status_code
            )
        return response

    async def _clear(self, device: Device, provider: str) -> None:
        """Stop using a target that no longer exists, unless it was replaced meanwhile."""
        log.info("%s target of device %s is gone; clearing it", provider, device.id)
        async with self.sessionmaker() as db:
            await db.execute(
                update(Device)
                .where(Device.id == device.id, Device.push_target == device.push_target)
                .values(push_provider=PROVIDER_NONE, push_target=None)
            )
            await db.commit()

    async def drain(self) -> None:
        """Wait for in-flight wake-ups (used by tests and at shutdown)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def aclose(self) -> None:
        try:
            await asyncio.wait_for(self.drain(), 5)
        except TimeoutError:
            for task in self._tasks:
                task.cancel()
        await self.http.aclose()
