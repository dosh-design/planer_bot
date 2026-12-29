"""Push notifications: the same messages the bot sends in Telegram, to the site on the home screen (web push, below)
and to the Android and iOS apps.

Android goes through Firebase Cloud Messaging (HTTP v1), iOS straight to Apple (APNs, HTTP/2).
Each side is on only when its keys are in the environment; without them nothing is sent and the apps
do not ask for permission. Keys never touch the code or the logs:
  FCM_SERVICE_ACCOUNT  the Firebase service account JSON (one line)
  APNS_KEY             the .p8 key text; APNS_KEY_ID, APNS_TEAM_ID; APNS_SANDBOX=1 for test builds
"""
import asyncio
import base64
import hashlib
import hmac
import html
import json
import logging
import os
import re
import time
from urllib.parse import urlsplit

import aiohttp

import db
from config import config

log = logging.getLogger(__name__)

BUNDLE_ID = os.environ.get("APP_BUNDLE_ID", "ru.dogovorilis.app")
TITLE = "Договорились"
MAX_BODY = 240


def _fcm_account() -> dict | None:
    raw = os.environ.get("FCM_SERVICE_ACCOUNT", "").strip()
    if not raw:
        return None
    try:
        acc = json.loads(raw)
        return acc if acc.get("private_key") and acc.get("client_email") and acc.get("project_id") else None
    except ValueError:
        log.warning("FCM_SERVICE_ACCOUNT is not valid JSON")
        return None


def _apns() -> dict | None:
    key, kid, team = (os.environ.get(k, "").strip() for k in ("APNS_KEY", "APNS_KEY_ID", "APNS_TEAM_ID"))
    if not (key and kid and team):
        return None
    return {"key": key.replace("\\n", "\n"), "kid": kid, "team": team,
            "host": "api.sandbox.push.apple.com" if os.environ.get("APNS_SANDBOX") == "1" else "api.push.apple.com"}


def enabled() -> dict:
    """Which apps can get pushes now: the app asks for permission only when its side is on."""
    return {"android": _fcm_account() is not None, "ios": _apns() is not None}


def plain(text: str) -> str:
    """The bot's HTML message as a notification line."""
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    text = " ".join(text.split())
    return text if len(text) <= MAX_BODY else text[:MAX_BODY - 1] + "…"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _jwt(header: dict, claims: dict, sign) -> str:
    head = _b64(json.dumps(header, separators=(",", ":")).encode()) + "." + _b64(json.dumps(claims, separators=(",", ":")).encode())
    return head + "." + _b64(sign(head.encode()))


def _es256(header: dict, claims: dict, key) -> str:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec, utils

    def sign(m: bytes) -> bytes:  # ES256 wants r||s, not DER
        r, s = utils.decode_dss_signature(key.sign(m, ec.ECDSA(hashes.SHA256())))
        return r.to_bytes(32, "big") + s.to_bytes(32, "big")
    return _jwt(header, claims, sign)


_cache: dict = {}


async def _fcm_token(session: aiohttp.ClientSession, acc: dict) -> str:
    """An OAuth token for FCM, kept for 50 minutes."""
    if _cache.get("fcm") and _cache["fcm"][1] > time.time():
        return _cache["fcm"][0]
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    key = serialization.load_pem_private_key(acc["private_key"].encode(), password=None)
    now = int(time.time())
    assertion = _jwt({"alg": "RS256", "typ": "JWT"},
                     {"iss": acc["client_email"], "scope": "https://www.googleapis.com/auth/firebase.messaging",
                      "aud": "https://oauth2.googleapis.com/token", "iat": now, "exp": now + 3600},
                     lambda m: key.sign(m, padding.PKCS1v15(), hashes.SHA256()))
    async with session.post("https://oauth2.googleapis.com/token",
                            data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion}) as r:
        data = await r.json()
    _cache["fcm"] = (data["access_token"], time.time() + 50 * 60)
    return data["access_token"]


def _apns_jwt(cfg: dict) -> str:
    """Apple's provider token, renewed every 40 minutes (Apple wants 20–60)."""
    if _cache.get("apns") and _cache["apns"][1] > time.time():
        return _cache["apns"][0]
    from cryptography.hazmat.primitives import serialization
    key = serialization.load_pem_private_key(cfg["key"].encode(), password=None)
    token = _es256({"alg": "ES256", "kid": cfg["kid"]}, {"iss": cfg["team"], "iat": int(time.time())}, key)
    _cache["apns"] = (token, time.time() + 40 * 60)
    return token


async def _send_android(session, acc, token: str, body: str) -> bool:
    """False when the token is dead (the app was removed): it is forgotten."""
    url = f"https://fcm.googleapis.com/v1/projects/{acc['project_id']}/messages:send"
    msg = {"message": {"token": token, "notification": {"title": TITLE, "body": body},
                       "android": {"priority": "HIGH", "notification": {"channel_id": "default"}}}}
    async with session.post(url, json=msg, headers={"Authorization": "Bearer " + await _fcm_token(session, acc)}) as r:
        if r.status == 404 or (r.status == 400 and "UNREGISTERED" in await r.text()):
            return False
        if r.status != 200:
            log.info("fcm send: %s", r.status)
    return True


async def _send_ios(cfg, token: str, body: str) -> bool:
    import httpx
    async with httpx.AsyncClient(http2=True, timeout=10) as client:
        r = await client.post(f"https://{cfg['host']}/3/device/{token}",
                              json={"aps": {"alert": {"title": TITLE, "body": body}, "sound": "default"}},
                              headers={"authorization": "bearer " + _apns_jwt(cfg), "apns-topic": BUNDLE_ID,
                                       "apns-push-type": "alert", "apns-priority": "10"})
    if r.status_code in (400, 410) and any(w in r.text for w in ("BadDeviceToken", "Unregistered", "DeviceTokenNotForTopic")):
        return False
    if r.status_code != 200:
        log.info("apns send: %s", r.status_code)
    return True


# ---------- web push: the site on the home screen (iPhone 16.4+, Android) and desktop browsers ----------
# RFC 8030 (delivery), 8291 (encryption), 8292 (VAPID). No keys to buy or paste: ours is derived from BOT_TOKEN, the
# secret the server already has. A new BOT_TOKEN means a new key, and the app subscribes again when it is next opened.

# The address comes from the browser and the server posts to it, so only the real push services are allowed.
PUSH_HOSTS = ("fcm.googleapis.com", "push.apple.com", "push.services.mozilla.com", "notify.windows.com")
P256 = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _vapid():
    from cryptography.hazmat.primitives.asymmetric import ec
    if "vapid" not in _cache:
        seed = hmac.new(config.bot_token.encode(), b"dogovorilis web push v1", hashlib.sha512).digest()
        _cache["vapid"] = ec.derive_private_key(int.from_bytes(seed, "big") % (P256 - 1) + 1, ec.SECP256R1())
    return _cache["vapid"]


def _point(key) -> bytes:
    from cryptography.hazmat.primitives import serialization
    return key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def web_key() -> str:
    """The server's public key, which a browser needs to subscribe."""
    return _b64(_point(_vapid().public_key())) if config.bot_token else ""


def subscription_ok(endpoint, p256dh, auth) -> bool:
    if not all(isinstance(v, str) for v in (endpoint, p256dh, auth)) or len(endpoint) > 1000:
        return False
    try:
        url = urlsplit(endpoint)
        port, host = url.port, url.hostname or ""
        _receiver(_unb64(p256dh))
        if len(_unb64(auth)) != 16:
            return False
    except ValueError:
        return False
    known = any(host == h or host.endswith("." + h) for h in PUSH_HOSTS)
    if not known:
        log.warning("push service not in the list: %s", host[:100])
    return known and url.scheme == "https" and port in (None, 443) and not url.username


def _receiver(raw: bytes):
    from cryptography.hazmat.primitives.asymmetric import ec
    return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), raw)


def _hkdf(salt: bytes, secret: bytes, info: bytes, size: int) -> bytes:
    prk = hmac.new(salt, secret, hashlib.sha256).digest()
    return hmac.new(prk, info + b"\x01", hashlib.sha256).digest()[:size]


def encrypt(message: bytes, p256dh: str, auth: str, key=None, salt: bytes | None = None) -> bytes:
    """RFC 8291, one aes128gcm record. key and salt are given only by the test with the RFC's own example."""
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    key, salt, theirs = key or ec.generate_private_key(ec.SECP256R1()), salt or os.urandom(16), _unb64(p256dh)
    ours = _point(key.public_key())
    ikm = _hkdf(_unb64(auth), key.exchange(ec.ECDH(), _receiver(theirs)), b"WebPush: info\x00" + theirs + ours, 32)
    cek = _hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
    return salt + (4096).to_bytes(4, "big") + bytes([len(ours)]) + ours + AESGCM(cek).encrypt(nonce, message + b"\x02", None)


def web_message(body: str) -> bytes:
    """Read by sw.js. «web_push: 8030» lets iOS 18.4+ show it by itself, even if it has dropped the service worker."""
    note = {"title": TITLE, "body": body}
    if config.webapp_url:
        note["navigate"] = config.webapp_url + "/app"
    return json.dumps({"web_push": 8030, "notification": note}, ensure_ascii=False).encode()


async def _send_web(session, sub, body: str) -> bool:
    """False when the subscription is dead."""
    url = urlsplit(sub["endpoint"])
    jwt = _es256({"typ": "JWT", "alg": "ES256"}, {"aud": f"{url.scheme}://{url.netloc}", "exp": int(time.time()) + 12 * 3600,
                                                  "sub": config.webapp_url or "https://t.me/" + config.bot_username}, _vapid())
    headers = {"Authorization": f"vapid t={jwt}, k={web_key()}", "Content-Encoding": "aes128gcm",
               "Content-Type": "application/octet-stream", "TTL": "86400", "Urgency": "high"}
    async with session.post(sub["endpoint"], data=encrypt(web_message(body), sub["p256dh"], sub["auth"]), headers=headers,
                            allow_redirects=False) as r:
        if r.status in (404, 410):
            return False
        if r.status >= 300:  # our mistake or their trouble: the subscription itself stays
            log.warning("web push to %s: %s", url.hostname, r.status)
    return True


async def notify(user_id: int, text: str) -> None:
    """Send one bot message to every phone and browser where this person asked for notifications. Never raises."""
    tokens, subs = db.push_tokens(user_id), db.web_push_list(user_id)
    body, acc, cfg = plain(text), _fcm_account(), _apns()
    if not body or not (tokens or subs):
        return

    async def one(send, forget, key) -> None:
        try:
            if not await send:
                forget(key)
        except Exception as e:  # one bad device must not silence the others
            log.warning("push to %s failed: %s", user_id, type(e).__name__)

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
        jobs = [one(_send_web(session, s, body), db.web_push_forget, s["endpoint"]) for s in subs]
        for t in tokens:
            if t["platform"] == "android" and acc:
                jobs.append(one(_send_android(session, acc, t["token"], body), db.push_forget, t["token"]))
            elif t["platform"] == "ios" and cfg:
                jobs.append(one(_send_ios(cfg, t["token"], body), db.push_forget, t["token"]))
        await asyncio.gather(*jobs)
