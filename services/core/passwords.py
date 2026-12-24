"""비밀번호 저장과 확인 (표준 라이브러리 scrypt)."""
import asyncio
import hashlib
import hmac
import secrets

MISSING = f"{'00' * 16}${'00' * 64}"  # 계정이 없을 때 대신 비교할 값. 응답 시간으로 가입 여부를 알 수 없게 한다
_slots = asyncio.Semaphore(4)  # 한 번에 약 16MB를 쓴다. 로그인이 몰려도 파드 메모리를 넘지 않게 한다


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
