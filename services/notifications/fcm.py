import json
import time

import httpx
import jwt
from cryptography.hazmat.primitives.serialization import load_pem_private_key

LOGIN_URL = "https://oauth2.googleapis.com/token"
SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
TIMEOUT_SECONDS = 5
REFUSED = (401, 429, 503)
transport: httpx.AsyncBaseTransport | None = None


class Fcm:
    def __init__(self, account: dict):
        self.email = account["client_email"]
        self.key = load_pem_private_key(account["private_key"].encode(), password=None)
        self.url = f"https://fcm.googleapis.com/v1/projects/{account['project_id']}/messages:send"
        self.client = httpx.AsyncClient(timeout=TIMEOUT_SECONDS, transport=transport)
        self.token, self.renew_at = "", 0.0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        await self.client.aclose()

    async def log_in(self) -> None:
        if time.monotonic() < self.renew_at:
            return
        now = int(time.time())
        assertion = jwt.encode({"iss": self.email, "scope": SCOPE, "aud": LOGIN_URL, "iat": now, "exp": now + 3600}, self.key, algorithm="RS256")
        res = await self.client.post(LOGIN_URL, data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion})
        res.raise_for_status()
        body = res.json()
        self.token, self.renew_at = body["access_token"], time.monotonic() + body["expires_in"] - 300

    async def send(self, message: dict) -> str:
        used = self.token
        res = await self.client.post(self.url, json={"message": message}, headers={"Authorization": f"Bearer {used}"})
        if res.is_success:
            return "SENT"
        if res.status_code == 401 and self.token == used:
            self.renew_at = 0.0
        try:
            codes = {detail.get("errorCode") for detail in res.json()["error"]["details"]}
        except (json.JSONDecodeError, KeyError, TypeError, AttributeError):
            codes = set()
        if res.status_code == 404 and "UNREGISTERED" in codes:
            return "GONE"
        print(f"푸시를 보내지 못함: {res.status_code} {', '.join(sorted(filter(None, codes)))}", flush=True)
        return "REFUSED" if res.status_code in REFUSED else "FAILED"
