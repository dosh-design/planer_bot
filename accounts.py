"""The planner's own accounts: a login and a password, no Telegram needed.

A person from Telegram keeps their Telegram id and may add a login to it (same couple, same tasks). A person who signs
up in the app gets a random NEGATIVE id, so it can never be somebody's Telegram id; is_telegram() tells them apart.
A forgotten password is replaced with the one-time recovery code shown at sign-up. Only scrypt hashes are stored.
"""
import asyncio
import hashlib
import hmac
import secrets
import time

import db

PASSWORD_MIN, PASSWORD_MAX = 8, 200
LOGIN_MIN, LOGIN_MAX = 3, 64
CODE_ABC = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # nothing that looks alike on paper
_N, _R, _P = 2 ** 14, 8, 5  # OWASP's scrypt setting for 16 MB of memory
_slots = asyncio.Semaphore(2)  # a pile of sign-ins must not eat the server's memory

BAD_LOGIN = f"Логин: от {LOGIN_MIN} до {LOGIN_MAX} знаков без пробелов. Подойдёт и почта."
BAD_PASSWORD = f"Пароль: не короче {PASSWORD_MIN} знаков."
WRONG = "Логин или пароль не подошли."
WRONG_CODE = "Логин или запасной код не подошли."
SLOW_DOWN = "Слишком много попыток. Подождите 15 минут и попробуйте снова."
TAKEN = "Такой логин уже занят. Если он ваш, просто войдите."


def is_telegram(uid: int) -> bool:
    return uid > 0


def clean_login(value) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip().casefold()
    ok = LOGIN_MIN <= len(value) <= LOGIN_MAX and value.isprintable() and not any(ch.isspace() for ch in value)
    return value if ok else None


def password_ok(value) -> bool:
    return isinstance(value, str) and PASSWORD_MIN <= len(value) <= PASSWORD_MAX


def _scrypt(secret: str, salt: bytes) -> bytes:
    return hashlib.scrypt(secret.encode("utf-8", "surrogatepass"), salt=salt, n=_N, r=_R, p=_P, dklen=32)


def _hash(secret: str) -> str:
    salt = secrets.token_bytes(16)
    return salt.hex() + ":" + _scrypt(secret, salt).hex()


def _matches(secret: str, stored: str) -> bool:
    salt, digest = stored.split(":")
    return hmac.compare_digest(_scrypt(secret, bytes.fromhex(salt)).hex(), digest)


async def _slow(fn, *args):
    async with _slots:
        return await asyncio.to_thread(fn, *args)


_NOBODY = "00" * 16 + ":" + "00" * 32  # an unknown login costs the same time as a wrong password


# ---------- guessing and flooding ----------
# In memory: one process, and a restart only gives a guesser a few more tries.

WINDOW, TRIES, SIGNUPS = 15 * 60, 10, 60
_tries: dict[str, list[float]] = {}


def _allowed(key: str, limit: int) -> bool:
    """Counts this try. False when the key has used up its tries for the window."""
    now = time.monotonic()
    if len(_tries) > 5000:
        for k in [k for k, v in _tries.items() if now - v[-1] > WINDOW]:
            del _tries[k]
    recent = [t for t in _tries.get(key, []) if now - t < WINDOW]
    if len(recent) >= limit:
        return False
    _tries[key] = recent + [now]
    return True


# ---------- the four things a person can do ----------

def _new_code() -> str:
    raw = "".join(secrets.choice(CODE_ABC) for _ in range(16))
    return "-".join(raw[i:i + 4] for i in range(0, 16, 4))


def _bare(code) -> str:
    return "".join(ch for ch in code.upper() if ch.isalnum())[:64] if isinstance(code, str) else ""


async def sign_up(name, login, password) -> tuple[dict | None, str]:
    """A new person: ({"uid", "token", "recovery"}, "") or (None, what to fix)."""
    name = " ".join(name.split())[:40] if isinstance(name, str) else ""
    login = clean_login(login)
    if not name:
        return None, "Как вас зовут? Имя увидит партнёр."
    if not login:
        return None, BAD_LOGIN
    if not password_ok(password):
        return None, BAD_PASSWORD
    if db.account(login):
        return None, TAKEN
    if not _allowed("sign-up", SIGNUPS):
        return None, SLOW_DOWN
    code = _new_code()
    hashes = await _slow(_hash, password), await _slow(_hash, _bare(code))
    uid = db.create_account_user(name, login, *hashes)
    if not uid:
        return None, TAKEN
    db.couple_code(uid)
    return {"uid": uid, "token": db.session_start(uid), "recovery": code}, ""


async def sign_in(login, password) -> tuple[str | None, str]:
    login = clean_login(login)
    if not login or not isinstance(password, str) or len(password) > PASSWORD_MAX:
        return None, WRONG
    if not _allowed("in:" + login, TRIES):
        return None, SLOW_DOWN
    acc = db.account(login)
    if not await _slow(_matches, password, acc["password"] if acc else _NOBODY) or not acc:
        return None, WRONG
    _tries.pop("in:" + login, None)
    return db.session_start(acc["user_id"]), ""


async def reset(login, code, password) -> tuple[dict | None, str]:
    """A forgotten password: the recovery code buys a new one, and a new code. All old sessions end."""
    login, code = clean_login(login), _bare(code)
    if not password_ok(password):
        return None, BAD_PASSWORD
    if not login or not code:
        return None, WRONG_CODE
    if not _allowed("reset:" + login, TRIES):
        return None, SLOW_DOWN
    acc = db.account(login)
    if not await _slow(_matches, code, acc["recovery"] if acc else _NOBODY) or not acc:
        return None, WRONG_CODE
    fresh = _new_code()
    hashes = await _slow(_hash, password), await _slow(_hash, _bare(fresh))
    # the old code is spent by whoever came first
    if not db.replace_account(acc["user_id"], login, *hashes, old_recovery=acc["recovery"]):
        return None, WRONG_CODE
    return {"token": db.session_start(acc["user_id"]), "recovery": fresh}, ""


async def set_login(uid: int, login, password, current, trusted: bool, keep: str = "") -> tuple[dict | None, str]:
    """A signed-in person adds a login and a password to their account, or changes them. trusted: Telegram has just
    vouched for them; otherwise a change needs the current password. The other devices are signed out on a change."""
    login = clean_login(login)
    if not login:
        return None, BAD_LOGIN
    if not password_ok(password):
        return None, BAD_PASSWORD
    old, other = db.account_of(uid), db.account(login)
    if other and other["user_id"] != uid:
        return None, TAKEN
    if old and not trusted:
        if not _allowed(f"set:{uid}", TRIES):
            return None, SLOW_DOWN
        if not isinstance(current, str) or len(current) > PASSWORD_MAX or not await _slow(_matches, current, old["password"]):
            return None, "Текущий пароль не подошёл."
    code = _new_code()
    hashes = await _slow(_hash, password), await _slow(_hash, _bare(code))
    if not db.replace_account(uid, login, *hashes, keep=keep):
        return None, TAKEN
    return {"login": login, "recovery": code}, ""
