"""Master key rotation."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from via.crypto import DataKey, MasterKey
from via.db.models import Device, Push
from via.notify.dispatcher import push_target_aad


class WrongMasterKey(RuntimeError):
    pass


async def check(db: AsyncSession, master: MasterKey) -> None:
    """Refuse a key that can't read what is stored, rather than failing on every inbox."""
    unreadable = await db.scalar(
        select(Push.id).where(Push.wrapped_key.is_not(None), Push.key_id != master.key_id).limit(1)
    )
    if unreadable is not None:
        raise WrongMasterKey(
            "Can't start: the master key doesn't match the stored items. Restore the right key "
            "(see VIA_MASTER_KEY, VIA_MASTER_KEY_FILE or master.key in the data directory). If "
            "it is lost, see Troubleshooting in docs/self-hosting.md."
        )


async def rewrap(db: AsyncSession, old: MasterKey, new: MasterKey) -> tuple[int, int]:
    """Re-encrypt everything the master key protects under ``new``. Doesn't commit.

    File contents and metadata are encrypted with per-push data keys, so only those keys (and
    devices' push targets) need rewrapping; blobs on disk are untouched.
    Returns ``(pushes, devices)`` rewrapped.
    """
    pushes = devices = 0
    for push in await db.scalars(select(Push).where(Push.wrapped_key.is_not(None))):
        assert push.wrapped_key is not None
        push.wrapped_key = DataKey.unwrap(old, push.wrapped_key, push.id).wrap(new)
        push.key_id = new.key_id
        pushes += 1
    for device in await db.scalars(select(Device).where(Device.push_target.is_not(None))):
        assert device.push_target is not None
        aad = push_target_aad(device.id)
        device.push_target = new.seal(old.open(device.push_target, aad), aad)
        devices += 1
    return pushes, devices
