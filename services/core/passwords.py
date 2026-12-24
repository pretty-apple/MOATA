import asyncio
import hashlib
import hmac
import secrets

MISSING = f"{'00' * 16}${'00' * 64}"
_slots = asyncio.Semaphore(4)


def _scrypt(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=5)


def hash_now(password: str) -> str:
    salt = secrets.token_bytes(16)
    return f"{salt.hex()}${_scrypt(password, salt).hex()}"


def _matches(password: str, saved: str) -> bool:
    salt, digest = saved.split("$")
    return hmac.compare_digest(_scrypt(password, bytes.fromhex(salt)), bytes.fromhex(digest))


async def hash_password(password: str) -> str:
    async with _slots:
        return await asyncio.to_thread(hash_now, password)


async def check_password(password: str, saved: str | None) -> bool:
    async with _slots:
        return await asyncio.to_thread(_matches, password, saved or MISSING)
