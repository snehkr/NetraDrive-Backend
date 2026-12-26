"""Serialize metadata changes per owner in the single API process."""
import asyncio
from weakref import WeakValueDictionary

from fastapi import Depends

from app.auth.auth import get_current_user
from app.models.user import UserInDB

_locks = WeakValueDictionary()


def owner_lock(owner_id) -> asyncio.Lock:
    # No await between lookup and registration. Active contexts hold a strong reference.
    return _locks.setdefault(str(owner_id), asyncio.Lock())


async def locked_user(current_user: UserInDB = Depends(get_current_user)):
    async with owner_lock(current_user.id):
        yield current_user
