"""The app without Telegram: sign-up, sign-in, recovery, invites, web push, and a Telegram that does not answer."""
import asyncio
import base64

import pytest
from cryptography.hazmat.primitives.asymmetric import ec

import accounts
import bot
import db
import push
import web
from planner import Out
from test_web import FakeBot, client, init_data  # noqa: F401

PASS = "correct horse"


@pytest.fixture(autouse=True)
def fresh_limits():
    accounts._tries.clear()


def bearer(token):
    return {"Authorization": "Bearer " + token}


async def signup(client, login="masha", name="Маша", **extra):  # noqa: F811
    r = await client.post("/auth/signup", json={"name": name, "login": login, "password": PASS, **extra})
    return r.status, await r.json()


async def state(client, token):  # noqa: F811
    r = await client.get("/api/state", headers=bearer(token))
    return await r.json() if r.status == 200 else None


async def test_two_people_without_telegram_share_a_planner(client):  # noqa: F811
    _, masha = await signup(client)
    st = await state(client, masha["token"])
    assert st["me"]["name"] == "Маша" and st["me"]["id"] < 0 and not st["telegram"] and st["login"] == "masha"
    assert (await (await client.get("/auth/invite", params={"code": st["invite_code"]})).json())["from"] == "Маша"
    _, dima = await signup(client, "dima", "Дима", invite=st["invite_code"])
    assert dima["join_error"] == ""
    await client.post("/api/add", json={"text": "Ты обещал вкрутить лампочку"}, headers=bearer(masha["token"]))
    st = await state(client, dima["token"])
    assert st["partner"]["name"] == "Маша" and st["items"][0]["assignee"] == st["me"]["id"] and st["invite_code"] == ""
    _, third = await signup(client, "third", "Третий", invite="nope")
    assert third["join_error"] and (await state(client, third["token"]))["items"] == []


async def test_existing_pair_keeps_everything_when_leaving_telegram(client, couple):  # noqa: F811
    db.add_item(couple, 1, "task", "Старое дело", assignee_id=2)
    tg = {"X-Init-Data": init_data(1, "Маша")}
    r = await client.post("/api/account/login", json={"login": "Masha@Mail.ru", "password": PASS}, headers=tg)
    assert r.status == 200
    token = (await (await client.post("/auth/signin", json={"login": " masha@mail.RU", "password": PASS})).json())["token"]
    st = await state(client, token)
    assert st["me"]["id"] == 1 and st["partner"]["name"] == "Дима" and st["items"][0]["text"] == "Старое дело"
    assert (await client.get("/api/state", headers=tg)).status == 200  # Telegram still works


async def test_telegram_person_joins_an_app_person_by_the_web_link(client):  # noqa: F811
    _, masha = await signup(client)
    code = (await state(client, masha["token"]))["invite_code"]
    tg = {"X-Init-Data": init_data(2, "Дима")}
    assert (await client.post("/api/join", json={"code": code}, headers=tg)).status == 200
    assert (await state(client, masha["token"]))["partner"]["name"] == "Дима"
    assert (await client.post("/api/join", json={"code": code}, headers=tg)).status == 400


@pytest.mark.parametrize("bad", [{"name": " "}, {"login": "a"}, {"login": "a b c"}, {"password": "short"}, {"password": 12345678},
                                 {"name": None}, {"login": ["x"]}])
async def test_bad_sign_up_is_refused(client, bad):  # noqa: F811
    r = await client.post("/auth/signup", json={"name": "Маша", "login": "masha", "password": PASS} | bad)
    assert r.status == 400 and (await r.json())["error"] and db.account("masha") is None


async def test_taken_login_and_wrong_password(client):  # noqa: F811
    await signup(client)
    assert (await signup(client, "MASHA"))[0] == 400
    answers = [await (await client.post("/auth/signin", json={"login": who, "password": "wrong password"})).json()
               for who in ("masha", "nobody")]
    assert answers[0] == answers[1] == {"error": accounts.WRONG}  # does not tell which logins exist
    for body in ([], {"login": 1, "password": 2}, {}):
        assert (await client.post("/auth/signin", json=body)).status == 400


async def test_guessing_is_stopped(client, monkeypatch):  # noqa: F811
    monkeypatch.setattr(accounts, "_N", 2)
    await signup(client)
    for _ in range(accounts.TRIES):
        await client.post("/auth/signin", json={"login": "masha", "password": "wrong password"})
    assert (await client.post("/auth/signin", json={"login": "masha", "password": PASS})).status == 429
    assert (await signup(client, "other"))[0] == 200  # other people are not affected


async def test_recovery_code_works_once_and_signs_the_others_out(client):  # noqa: F811
    _, me = await signup(client)
    body = {"login": "masha", "code": me["recovery"].lower().replace("-", " "), "password": "brand new one"}
    r = await client.post("/auth/reset", json=body)
    fresh = await r.json()
    assert r.status == 200 and fresh["recovery"] != me["recovery"]
    assert await state(client, me["token"]) is None and await state(client, fresh["token"])
    assert (await client.post("/auth/reset", json=body)).status == 400
    assert (await client.post("/auth/signin", json={"login": "masha", "password": PASS})).status == 400
    assert (await client.post("/auth/signin", json={"login": "masha", "password": "brand new one"})).status == 200


async def test_changing_the_password_needs_the_current_one(client):  # noqa: F811
    _, me = await signup(client)
    second = (await (await client.post("/auth/signin", json={"login": "masha", "password": PASS})).json())["token"]
    new = {"login": "masha", "password": "brand new one"}
    assert (await client.post("/api/account/login", json=new, headers=bearer(second))).status == 400
    assert (await client.post("/api/account/login", json=new | {"current": PASS}, headers=bearer(second))).status == 200
    assert await state(client, second) and await state(client, me["token"]) is None
    await signup(client, "dima", "Дима")
    r = await client.post("/api/account/login", json={"login": "dima", "password": PASS, "current": "brand new one"}, headers=bearer(second))
    assert r.status == 400 and db.account("dima")["user_id"] != db.account("masha")["user_id"]


def test_only_hashes_are_stored():
    made, _ = asyncio.run(accounts.sign_up("Маша", "masha", PASS))
    raw = (db.config.data_dir / "family.sqlite3").read_bytes()
    assert PASS.encode() not in raw and made["token"].encode() not in raw
    assert made["recovery"].encode() not in raw and made["recovery"].replace("-", "").encode() not in raw


async def test_deleting_the_account_removes_the_login_and_the_devices(client):  # noqa: F811
    _, me = await signup(client)
    uid = db.account("masha")["user_id"]
    db.web_push_register(uid, "https://fcm.googleapis.com/x", "k", "a")
    assert (await client.post("/api/account/delete", json={"confirm": True}, headers=bearer(me["token"]))).status == 200
    assert db.account("masha") is None and db.web_push_list(uid) == [] and await state(client, me["token"]) is None


# ---------- web push ----------

def b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def browser(endpoint="https://web.push.apple.com/abc"):
    key = ec.generate_private_key(ec.SECP256R1())
    return {"endpoint": endpoint, "p256dh": b64(push._point(key.public_key())), "auth": b64(b"a" * 16)}


def test_encryption_matches_the_example_in_rfc_8291():
    key = ec.derive_private_key(int.from_bytes(push._unb64("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"), "big"), ec.SECP256R1())
    out = push.encrypt(b"When I grow up, I want to be a watermelon",
                       "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4",
                       "BTBZMqHH6r4Tts7J_aSIgg", key, push._unb64("DGv6ra1nlYgDCS1FRnbzlw"))
    assert b64(out) == ("DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6Tlz"
                        "AC8wEqKK6PBru3jl7A_yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN")


@pytest.mark.parametrize("endpoint", ["http://web.push.apple.com/a", "https://127.0.0.1/a", "https://evilpush.apple.com.ru/a",
                                      "https://notpush.apple.com/a", "https://web.push.apple.com:8080/a", "https://u@web.push.apple.com/a",
                                      "https://web.push.apple.com:x/a", "", None])
async def test_the_server_posts_only_to_real_push_services(client, couple, endpoint):  # noqa: F811
    r = await client.post("/api/push/web", json=browser(endpoint), headers={"X-Init-Data": init_data(1, "Маша")})
    assert r.status == 400 and db.web_push_list(1) == []


def test_bad_keys_are_refused():
    good = browser()
    assert push.subscription_ok(*good.values())
    assert not push.subscription_ok(good["endpoint"], "AAAA", good["auth"])
    assert not push.subscription_ok(good["endpoint"], good["p256dh"], "ы")


async def test_a_dead_device_is_forgotten_and_does_not_silence_the_others(client, couple, monkeypatch):  # noqa: F811
    for name in ("dead", "broken", "live"):
        db.web_push_register(1, *browser("https://web.push.apple.com/" + name).values())
    got = []

    async def fake(session, sub, body):
        if sub["endpoint"].endswith("broken"):
            raise OSError
        got.append(body)
        return not sub["endpoint"].endswith("dead")
    monkeypatch.setattr(push, "_send_web", fake)
    await push.notify(1, "🔔 <b>Мусор</b>")
    assert got == ["🔔 Мусор"] * 2
    assert [s["endpoint"].rsplit("/")[-1] for s in db.web_push_list(1)] == ["broken", "live"]


async def test_one_cannot_switch_off_somebody_elses_phone(client, couple):  # noqa: F811
    db.web_push_register(2, *browser().values())
    await client.post("/api/push/web/off", json={"endpoint": browser()["endpoint"]}, headers={"X-Init-Data": init_data(1, "Маша")})
    assert len(db.web_push_list(2)) == 1


# ---------- Telegram is slow or blocked ----------

class DeadBot(FakeBot):
    async def send_message(self, *a, **kw):
        await asyncio.sleep(3600)

    async def get_me(self):
        raise OSError


async def test_the_app_works_while_telegram_does_not(aiohttp_client, couple, monkeypatch):
    monkeypatch.setattr(bot, "_me", {})
    pushed = []

    async def fake(uid, text):
        pushed.append(uid)
    monkeypatch.setattr(push, "notify", fake)
    c = await aiohttp_client(web.build_app(DeadBot()))
    tg = {"X-Init-Data": init_data(1, "Маша")}
    r = await asyncio.wait_for(c.post("/api/add", json={"text": "Ты обещал вкрутить лампочку"}, headers=tg), 5)
    assert r.status == 200 and pushed == [2]
    assert (await signup(c))[0] == 200
    solo = (await (await c.post("/auth/signin", json={"login": "masha", "password": PASS})).json())["token"]
    assert (await state(c, solo))["invite_code"]


async def test_the_bot_never_writes_to_people_from_the_app(monkeypatch):
    fake = FakeBot()
    await bot.send(fake, [Out(-5, "привет"), Out(5, "привет")])
    assert [uid for uid, _ in fake.sent] == [5]


async def test_the_page_does_not_wait_for_telegram(client):  # noqa: F811
    page = await (await client.get("/app")).text()
    assert 'script src="https://telegram.org' not in page.replace("document.write('<script src=\"https://telegram.org", "")
    for path, kind in (("/sw.js", "text/javascript"), ("/account.js", "text/javascript"), ("/icon-512.png", "image/png"),
                       ("/manifest.webmanifest", "application/manifest+json")):
        r = await client.get(path)
        assert r.status == 200 and r.content_type == kind
