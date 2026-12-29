"""Sign-in confirmation, private chats only, backups, alerts and the health check."""
import datetime as dt
import logging
import sqlite3
import time
from types import SimpleNamespace

import pytest

import bot
import db
import planner
import web
from test_bot import FakeBot, message
from test_web import client, init_data  # noqa: F401


def callback(uid, data):
    said = []

    async def answer(text=None, **kw):
        said.append(text)

    async def edit_text(text, **kw):
        said.append(text)

    return SimpleNamespace(from_user=SimpleNamespace(id=uid, first_name="Маша", username=None), data=data, answer=answer,
                           message=SimpleNamespace(edit_text=edit_text), said=said)


async def _open_login_link(uid, code):
    m = message(uid, "Маша", "/start login_" + code)
    await bot.start(m, SimpleNamespace(args="login_" + code), FakeBot())
    return m


async def test_opening_a_login_link_does_not_sign_in_by_itself(couple):
    """Somebody else's link, opened by mistake, must not hand them the account."""
    code = db.login_start()
    m = await _open_login_link(1, code)
    assert db.login_collect(code) is None
    text, buttons = m.answers[0]
    assert "Это вы" in text
    assert [b.callback_data for row in buttons.inline_keyboard for b in row] == [f"login:yes:{code}", f"login:no:{code}"]
    assert all(len(b.callback_data.encode()) <= 64 for row in buttons.inline_keyboard for b in row)  # Telegram's limit


async def test_login_yes_signs_in_and_no_burns_the_code(couple):
    code = db.login_start()
    cb = callback(1, "login:yes:" + code)
    await bot.cb_login(cb)
    assert "Вход выполнен" in cb.said[-1] and db.session_user(db.login_collect(code)) == 1

    code = db.login_start()
    await bot.cb_login(callback(1, "login:no:" + code))
    cb = callback(1, "login:yes:" + code)  # the same message pressed again
    await bot.cb_login(cb)
    assert "устарела" in cb.said[-1] and db.login_collect(code) is None


def test_app_session_ends_after_90_days_without_a_visit(couple, monkeypatch):
    code = db.login_start()
    db.login_confirm(code, 1)
    token = db.login_collect(code)
    now = db.local_now()
    monkeypatch.setattr(db, "local_now", lambda: now + dt.timedelta(days=89))
    assert db.session_user(token) == 1
    monkeypatch.setattr(db, "local_now", lambda: now + dt.timedelta(days=178))
    assert db.session_user(token) == 1  # the visit on day 89 started the count again
    monkeypatch.setattr(db, "local_now", lambda: now + dt.timedelta(days=178 + 91))
    assert db.session_user(token) is None


@pytest.mark.parametrize("kind,ok", [("private", True), ("group", False), ("supergroup", False)])
async def test_bot_listens_only_in_private_chats(kind, ok):
    passed, _ = await bot.router.message.check_root_filters(SimpleNamespace(chat=SimpleNamespace(type=kind)))
    assert bool(passed) is ok


def _clean_backups():
    for f in (db.config.data_dir / "backups").glob("*"):
        f.unlink()


def test_daily_backup_is_a_working_copy_and_old_ones_go(couple, monkeypatch):
    _clean_backups()
    now = db.local_now()
    first = db.backup()
    assert first and db.backup() is None  # once a day
    with sqlite3.connect(first) as c:
        assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert c.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 2
    monkeypatch.setattr(db, "local_now", lambda: now + dt.timedelta(days=db.BACKUP_DAYS + 1))
    second = db.backup()
    assert [f for f in second.parent.iterdir()] == [second]  # the privacy page promises old copies are gone


def test_start_backup_is_taken_before_migrations_and_only_if_there_is_a_base(couple):
    _clean_backups()
    assert db.backup("start").name.startswith("start-")
    (db.config.data_dir / "family.sqlite3").unlink()
    assert db.backup("start") is None


def test_failed_digest_does_not_lose_the_exact_time_reminders(couple, monkeypatch):
    def boom(today):
        raise RuntimeError("digest")

    monkeypatch.setattr(planner, "due", lambda now: [planner.Out(1, "пора")])
    monkeypatch.setattr(planner, "morning", boom)
    now = db.local_now().replace(hour=12)
    assert [o.text for o in planner.tick(now)] == ["пора"]


async def test_owner_hears_about_an_error_once_and_without_user_text():
    import asyncio
    b = FakeBot()
    h = bot.Alerts(b, {7})
    log = logging.getLogger("test-alerts")
    log.addHandler(h)
    for _ in range(3):
        try:
            raise ValueError("секретное дело")
        except ValueError:
            log.exception("broke on %s", "секретное дело")
    log.warning("not an error")
    await asyncio.sleep(0.01)
    log.removeHandler(h)
    assert len(b.sent) == 1 and b.sent[0][0] == 7
    assert "ValueError" in b.sent[0][1] and "секрет" not in b.sent[0][1]


async def test_health_tells_when_reminders_stopped(client, monkeypatch):  # noqa: F811
    assert (await client.get("/health")).status == 200
    monkeypatch.setattr(planner, "last_tick", time.monotonic() - 3600)
    assert (await client.get("/health")).status == 503
    r = await client.get("/tg")
    assert r.headers["X-Content-Type-Options"] == "nosniff" and r.headers["Referrer-Policy"] == "same-origin"


async def test_absurd_id_is_not_found_rather_than_a_crash(aiohttp_client, couple):
    c = await aiohttp_client(web.build_app())
    h = {"X-Init-Data": init_data(1, "Маша")}
    assert (await c.post(f"/api/items/{10 ** 20}/done", headers=h)).status == 404
    assert (await c.get(f"/api/chat?after={10 ** 20}", headers=h)).status == 404
