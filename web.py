"""Telegram mini-app: the planner page (webapp/index.html) and the JSON API it calls.

Every API call carries Telegram's signed launch data in the X-Init-Data header, or the app's own session (accounts.py);
the user id comes from there, never from the request body. Adding goes through planner.add_text, the same path as the chat.
"""
import asyncio
import base64
import binascii
import logging
import time
from pathlib import Path

import aiohttp
from aiohttp import web
from yarl import URL

import accounts
import bot as chat
import db
import game
import ics
import jokes
import parser
import planner
import push
import webapp_auth
from config import config

STATIC = Path(__file__).parent / "webapp"
BOT = web.AppKey("bot", object)
log = logging.getLogger(__name__)


def _err(text: str, status: int = 400) -> web.Response:
    return web.json_response({"error": text}, status=status)


_jobs: set = set()


async def tell(request: web.Request, outs: list) -> None:
    """Messages to the partner. The app waits two seconds at most: with Telegram slow or blocked the sending goes on
    in the background and the person's own tap is not held up."""
    if outs and request.app.get(BOT):
        job = asyncio.create_task(chat.send(request.app[BOT], outs))
        _jobs.add(job)
        job.add_done_callback(_jobs.discard)
        await asyncio.wait({job}, timeout=2)


@web.middleware
async def auth(request: web.Request, handler):
    if request.path.startswith("/api/"):
        # Telegram: the header carries Telegram.WebApp.initData as is (a query string); verify() decodes it once.
        # The app: «Authorization: Bearer <token>» from the sign-in with a login or through the bot (/auth/*).
        user = webapp_auth.verify(request.headers.get("X-Init-Data", ""), config.bot_token)
        bearer = request.headers.get("Authorization", "")
        sid = db.session_user(bearer[7:].strip()) if not user and bearer.startswith("Bearer ") else None
        if sid and db.user(sid):
            user = {"id": sid}
            request["session"] = bearer[7:].strip()
        if not user:
            return _err("Войдите в планер ещё раз.", 401)
        uid = int(user["id"])
        if not db.user(uid):
            db.save_user(uid, (user.get("first_name") or user.get("username") or "Я").strip())
        if not db.user(uid)["couple_id"]:
            db.couple_code(uid)
        request["uid"] = uid
    try:
        return await handler(request)
    except OverflowError:  # an id longer than SQLite can hold, in the path or the body: there is no such record
        return _err("Запись не найдена", 404)


def _item(row, today, names: dict | None = None) -> dict:
    return {
        "id": row["id"], "kind": row["kind"], "text": row["text"], "status": row["status"],
        "assignee": row["assignee_id"], "assignee_name": planner.name(row["assignee_id"]),
        "author": row["author_id"], "when": planner.when_text(row, today), "day": row["day"], "time": row["time"],
        "end": row["end_time"],
        "hot": planner.is_hot(row, today),
        "chore_done": planner.chore_done(row, today),
        "repeat": row["repeat"], "project_id": row["project_id"],
        "project": (names or {}).get(row["project_id"]) if row["project_id"] else None,
        "weekday": row["weekday"],
        "note": row["note"], "amount": row["amount"], "remind": row["remind_before"], "section_id": row["section_id"],
        "done_at": row["done_at"], "series": row["series_id"],
        "warnings": planner.warnings(row),
    }


async def state(request: web.Request) -> web.Response:
    uid = request["uid"]
    u = db.user(uid)
    p = db.partner(uid)
    today = db.local_now().date()
    db.roll_yearly(today)
    projects = db.projects(u["couple_id"])
    names = {pr["id"]: pr["name"] for pr in projects}
    invite = ""
    if not p and request.app.get(BOT):
        invite = await chat.invite_link(request.app[BOT], uid) or ""
    account = db.account_of(uid)
    return web.json_response({
        "brand": config.brand,
        "today": today.isoformat(),  # the bot's calendar day (TZ from config), not the phone's
        "me": {"id": uid, "name": u["name"], "avatar": u["avatar"]},
        "partner": {"id": p["id"], "name": p["name"], "avatar": p["avatar"]} if p else None,
        "invite": invite,  # through the bot; the app makes its own link from invite_code
        "invite_code": "" if p else db.invite_code(uid) or "",
        "login": account["login"] if account else None,
        "telegram": accounts.is_telegram(uid),
        "vapid": push.web_key(),
        "chat_unread": db.chat_unread(u["couple_id"], uid),
        "push": push.enabled(),
        "items": [_item(r, today, names) for r in db.items(u["couple_id"])],
        # history: «Выполнено» in Дела and «Куплено недавно» in Покупки
        "done": [_item(r, today, names) for r in db.done_items(u["couple_id"], "task", 60)]
                + [_item(r, today, names) for r in db.done_items(u["couple_id"], "buy", 30)],
        "projects": projects,
        "score": game.current(u["couple_id"], today),  # the couple's shared weekly match, same as the bot's /season
    })


async def add(request: web.Request) -> web.Response:
    body = await _body(request)
    if body is None or not isinstance(body.get("text", ""), str):
        return _err("Пустой запрос")
    text = body.get("text", "").strip()
    if not text:
        return _err("Напишите, что не забыть")
    intent = parser.intent(text, db.local_now().date())
    if intent == "chat":
        return _err("Это не похоже на дело. Напишите, что сделать, купить или когда кто занят.")
    if intent == "unclear":
        return _err("Маловато слов. Уточните: «купить молоко» или «вкрутить лампочку до субботы».")
    before = db.last_item_id()
    rows, notes = await planner.add_text_async(request["uid"], text)
    if not rows:
        return _err("Не понял, что записать. Скажите проще: что сделать и когда.")
    await tell(request, notes)
    today = db.local_now().date()
    names = {pr["id"]: pr["name"] for pr in db.projects(rows[0]["couple_id"])}
    # existing: a purchase that was already on the list, so the app says «уже в списке», not «записал»
    out = [_item(r, today, names) | {"existing": r["id"] <= before} for r in rows]
    if note := planner.bad_when_note(text, rows):
        out[0]["warnings"] = [note] + out[0]["warnings"]  # the app shows the first warning as a toast
    return web.json_response({"items": out})


def _id(request: web.Request) -> int:
    try:
        return int(request.match_info["id"])
    except ValueError:
        raise web.HTTPNotFound()


async def done(request: web.Request) -> web.Response:
    d = planner.complete(request["uid"], _id(request))
    if not d.ok:
        return _err("Запись не найдена", 404)
    await tell(request, d.notes)
    # scored and toast come from the server's own count: a second tap or a retried request gets scored=false
    return web.json_response({"ok": True, "scored": d.scored, "toast": d.toast,
                              "score": game.current(db.user(request["uid"])["couple_id"], db.local_now().date())})


async def season(request: web.Request) -> web.Response:
    """«Наш сезон»: the current match, the history and the achievements of the caller's own couple only."""
    uid = request["uid"]
    return web.json_response(game.season(db.user(uid)["couple_id"], db.local_now().date())
                             | {"nudge_mode": planner.nudge_mode(uid), "nudge_modes": jokes.NUDGE_MODE_NAMES})


async def settings(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        body = None
    mode = body.get("nudge_mode") if isinstance(body, dict) else None
    if mode not in jokes.NUDGE_MODES:
        return _err("Такого режима нет")
    db.set_nudge_mode(request["uid"], mode)
    return web.json_response({"nudge_mode": mode})


AVATAR_PREFIX = "data:image/jpeg;base64,"
AVATAR_MAX_BYTES = 40 * 1024  # the app sends a 256 px JPEG, usually 10–25 KB


def _avatar_ok(value) -> bool:
    """Only a real, small JPEG is stored: the app shrinks the photo, anything else is refused, not trusted."""
    if not isinstance(value, str) or not value.startswith(AVATAR_PREFIX):
        return False
    try:
        raw = base64.b64decode(value[len(AVATAR_PREFIX):], validate=True)
    except (binascii.Error, ValueError):
        return False
    return 0 < len(raw) <= AVATAR_MAX_BYTES and raw[:3] == b"\xff\xd8\xff" and raw[-2:] == b"\xff\xd9"


async def avatar(request: web.Request) -> web.Response:
    """Set (a JPEG data: URL) or remove (null) the caller's own photo. Only the caller's own: the id is from the signature."""
    body = await _body(request)
    if body is None or "image" not in body:
        return _err("Пустой запрос")
    image = body["image"]
    if image is not None and not _avatar_ok(image):
        return _err("Не получилось: нужна фотография JPEG до 40 КБ")
    db.set_avatar(request["uid"], image)
    return web.json_response({"avatar": image})


def _msg(r) -> dict:
    return {"id": r["id"], "author": r["author_id"], "text": r["text"], "at": r["created"]}


async def chat_get(request: web.Request) -> web.Response:
    """The couple's chat; ?after=<id> gives only what is newer (the app polls with it). Reading marks it seen."""
    u = db.user(request["uid"])
    try:
        after = max(0, int(request.query.get("after", 0)))
    except ValueError:
        after = 0
    rows = db.messages(u["couple_id"], after)
    if rows:
        db.chat_seen(request["uid"], rows[-1]["id"])
    return web.json_response({"messages": [_msg(r) for r in rows]})


async def chat_post(request: web.Request) -> web.Response:
    body = await _body(request)
    text = body.get("text") if body else None
    if not isinstance(text, str) or not text.strip():
        return _err("Пустое сообщение")
    if len(text) > db.CHAT_MAX:
        return _err(f"Слишком длинно: до {db.CHAT_MAX} знаков")
    uid = request["uid"]
    u = db.user(uid)
    row = db.add_message(u["couple_id"], uid, text.strip())
    db.chat_seen(uid, row["id"])
    p = db.partner(uid)
    if p:  # the partner hears it right away, as a short line
        await tell(request, [planner.Out(p["id"], f"💬 {planner.esc(u['name'])}: {planner.esc(row['text'])}")])
    return web.json_response({"message": _msg(row)})


async def undo(request: web.Request) -> web.Response:
    if not planner.undo_done(request["uid"], _id(request)):
        return _err("Нечего возвращать", 404)
    return web.json_response({"ok": True})


EDIT_KEYS = ("text", "day", "time", "end", "note", "remind", "repeat", "section", "amount")


async def change(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        body = None
    if not isinstance(body, dict):
        return _err("Пустой запрос")
    if "project_id" in body:  # into a project or out of it; may come alone or with other changes
        pid = body["project_id"]
        if pid is not None and not isinstance(pid, int) or not planner.move_to_project(request["uid"], _id(request), pid):
            return _err("Не получилось перенести в проект")
        if not any(k in body for k in EDIT_KEYS):
            return web.json_response({"item": _row_json(request)})
    ok, error = planner.edit(request["uid"], _id(request), {k: body[k] for k in EDIT_KEYS if k in body})
    if not ok:
        return _err(error, 404 if error == "Запись не найдена" else 400)
    return web.json_response({"item": _row_json(request)})


async def move(request: web.Request) -> web.Response:
    body = await _body(request) or {}
    if not planner.move(request["uid"], _id(request), body.get("dir")):
        return _err("Дальше двигать некуда")
    return web.json_response({"ok": True})


def _row_json(request: web.Request) -> dict:
    cid = db.user(request["uid"])["couple_id"]
    row = db.item(_id(request), cid)
    pr = db.project(row["project_id"], cid) if row["project_id"] else None
    return _item(row, db.local_now().date(), {pr["id"]: pr["name"]} if pr else None)


async def remove(request: web.Request) -> web.Response:
    if not planner.remove(request["uid"], _id(request)):
        return _err("Запись не найдена", 404)
    return web.json_response({"ok": True})


async def who(request: web.Request) -> web.Response:
    try:
        value = (await request.json()).get("who")
    except Exception:
        value = None
    if value not in ("me", "partner", "both") or not planner.reassign(request["uid"], _id(request), value):
        return _err("Не получилось переназначить")
    row = db.item(_id(request), db.user(request["uid"])["couple_id"])
    await tell(request, planner.assigned_notes(request["uid"], row))
    return web.json_response({"ok": True})


# ---------- projects ----------

async def _body(request: web.Request) -> dict | None:
    try:
        body = await request.json()
    except Exception:
        return None
    return body if isinstance(body, dict) else None


def _project_json(request: web.Request, pid: int) -> dict | None:
    cid = db.user(request["uid"])["couple_id"]
    pr = next((x for x in db.projects(cid) if x["id"] == pid), None)
    if not pr:
        return None
    today = db.local_now().date()
    return {**pr, "sections": [{"id": r["id"], "name": r["name"]} for r in db.sections(pid, cid)],
            "items": [_item(r, today, {pid: pr["name"]}) for r in db.project_items(pid, cid)]}


async def project_create(request: web.Request) -> web.Response:
    body = await _body(request) or {}
    pid, error = planner.create_project(request["uid"], body.get("name", ""), body.get("about", ""))
    if not pid:
        return _err(error)
    return web.json_response({"project": _project_json(request, pid)})


async def project_get(request: web.Request) -> web.Response:
    data = _project_json(request, _id(request))
    return web.json_response({"project": data}) if data else _err("Проект не найден", 404)


async def project_change(request: web.Request) -> web.Response:
    body = await _body(request)
    if body is None:
        return _err("Пустой запрос")
    ok, error = planner.edit_project(request["uid"], _id(request), {k: body[k] for k in ("name", "about", "start", "end") if k in body})
    if not ok:
        return _err(error, 404 if error == "Проект не найден" else 400)
    return web.json_response({"project": _project_json(request, _id(request))})


async def project_remove(request: web.Request) -> web.Response:
    if not planner.delete_project(request["uid"], _id(request)):
        return _err("Проект не найден", 404)
    return web.json_response({"ok": True})


async def project_add(request: web.Request) -> web.Response:
    body = await _body(request) or {}
    if not isinstance(body.get("text", ""), str):
        return _err("Напишите задачу")
    section = body.get("section")
    if section is not None and (not isinstance(section, int) or isinstance(section, bool)):
        return _err("Этап не найден")
    rows, notes, error = planner.add_to_project(request["uid"], _id(request), body.get("text", ""), body.get("who", "me"),
                                                section)
    if error:
        return _err(error, 404 if error == "Проект не найден" else 400)
    await tell(request, notes)
    return web.json_response({"project": _project_json(request, _id(request))})


async def section_add(request: web.Request) -> web.Response:
    body = await _body(request) or {}
    sid, error = planner.add_section(request["uid"], _id(request), body.get("name", ""))
    if not sid:
        return _err(error, 404 if error == "Проект не найден" else 400)
    return web.json_response({"project": _project_json(request, _id(request))})


def _section_project(request: web.Request) -> int | None:
    sec = db.section(_id(request), db.user(request["uid"])["couple_id"])
    return sec["project_id"] if sec else None


async def section_change(request: web.Request) -> web.Response:
    body = await _body(request) or {}
    pid = _section_project(request)
    ok, error = planner.rename_section(request["uid"], _id(request), body.get("name", ""))
    if not ok:
        return _err(error, 404 if error == "Этап не найден" else 400)
    return web.json_response({"project": _project_json(request, pid)})


async def section_remove(request: web.Request) -> web.Response:
    pid = _section_project(request)
    if not planner.delete_section(request["uid"], _id(request)):
        return _err("Этап не найден", 404)
    return web.json_response({"project": _project_json(request, pid)})


async def _fetch_calendar(url: str) -> str:
    """Download a calendar link; every redirect is checked again, so a link cannot lead into the server's own network."""
    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for _ in range(4):
            safe = ics.link_ok(url)
            if not safe:
                raise ValueError("Такая ссылка не подходит. Нужна ссылка на календарь, начинается с https:// или webcal://")
            async with session.get(safe, allow_redirects=False) as r:
                if r.status in (301, 302, 303, 307, 308) and r.headers.get("Location"):
                    url = str(r.url.join(URL(r.headers["Location"])))
                    continue
                if r.status != 200:
                    raise ValueError("Календарь по ссылке не открылся. Проверьте, что он открыт для общего доступа.")
                data = await r.content.read(ics.MAX_BYTES + 1)
                if len(data) > ics.MAX_BYTES:
                    raise ValueError("Календарь слишком большой: до 3 МБ")
                return data.decode("utf-8", "replace")
    raise ValueError("Слишком много переадресаций по ссылке")


async def import_calendar(request: web.Request) -> web.Response:
    """A calendar from the phone: {"ics": file text} or {"url": iCloud / Google link}. Adds only what is new."""
    body = await _body(request)
    if body is None:
        return _err("Пустой запрос")
    text, url = body.get("ics"), body.get("url")
    if isinstance(url, str) and url.strip():
        try:
            text = await _fetch_calendar(url)
        except ValueError as e:
            return _err(str(e))
        except (aiohttp.ClientError, TimeoutError):
            return _err("Не удалось скачать календарь по ссылке. Попробуйте ещё раз или загрузите файл.")
    if not isinstance(text, str) or "BEGIN:VCALENDAR" not in text[:2000].upper():
        return _err("Это не похоже на календарь. Нужен файл .ics или ссылка на календарь.")
    uid = request["uid"]
    u = db.user(uid)
    today = db.local_now().date()
    events = ics.parse(text, today, config.timezone)
    added = db.import_events(u["couple_id"], uid, events)
    p = db.partner(uid)
    if added and p:
        await tell(request, [planner.Out(p["id"], f"📅 {planner.esc(u['name'])} перенёс(ла) в планер календарь: "
                                                               f"{jokes.plural(len(added), 'план', 'плана', 'планов')}.")])
    return web.json_response({"found": len(events), "added": len(added)})


async def auth_start(request: web.Request) -> web.Response:
    """The phone app's sign-in: a one-time code and the bot link to confirm it."""
    code = db.login_start()
    bot = request.app.get(BOT)
    name = await chat.bot_username(bot) if bot else config.bot_username
    return web.json_response({"code": code, "link": f"https://t.me/{name}?start=login_{code}", "ttl": db.LOGIN_TTL})


def _signed(result: dict | str | None, error: str) -> web.Response:
    if error:
        return _err(error, 429 if error == accounts.SLOW_DOWN else 400)
    return web.json_response({"token": result} if isinstance(result, str) else result)


async def auth_signup(request: web.Request) -> web.Response:
    """{"name", "login", "password", "invite"?}. A dead invite does not stop the sign-up: the person gets their own
    planner and reads why the link did not work."""
    body = await _body(request) or {}
    made, error = await accounts.sign_up(body.get("name"), body.get("login"), body.get("password"))
    if made:
        uid, code = made.pop("uid"), body.get("invite")
        if isinstance(code, str) and code:
            made["join_error"] = await _join(request, uid, code)
    return _signed(made, error)


async def auth_signin(request: web.Request) -> web.Response:
    body = await _body(request) or {}
    return _signed(*await accounts.sign_in(body.get("login"), body.get("password")))


async def auth_reset(request: web.Request) -> web.Response:
    body = await _body(request) or {}
    return _signed(*await accounts.reset(body.get("login"), body.get("code"), body.get("password")))


async def auth_invite(request: web.Request) -> web.Response:
    """Who is inviting: shown to the person who opened the link, before they sign up."""
    return web.json_response({"from": db.invite_from(request.query.get("code", ""))})


JOIN_FAIL = {
    "self": "Вы уже в этой паре.",
    "taken": "Вы уже в паре с другим человеком, поэтому по этой ссылке не переключаю.",
    "full": "В этой паре уже двое.",
    "used": "Эта ссылка уже использована. Попросите новую.",
    "expired": "Ссылка устарела: приглашения живут 48 часов. Попросите новую.",
    "revoked": "Эту ссылку уже заменили новой. Попросите свежую.",
    "unknown": "Ссылка не подошла. Попросите новую.",
}


async def _join(request: web.Request, uid: int, code: str) -> str:
    """"" when the person is in the couple now, else why not."""
    result = db.join(uid, code)
    if result != "ok":
        return JOIN_FAIL[result]
    await tell(request, [planner.Out(db.partner(uid)["id"], f"🎉 {planner.esc(db.user(uid)['name'])} теперь в вашем планере. "
                                                            "Отговорки кончились.")])
    return ""


async def join(request: web.Request) -> web.Response:
    body = await _body(request) or {}
    error = await _join(request, request["uid"], str(body.get("code") or ""))
    return _err(error) if error else web.json_response({"ok": True})


async def account_login(request: web.Request) -> web.Response:
    """Add a login and a password to the caller's own account, or change them: {"login", "password", "current"?}."""
    body = await _body(request) or {}
    session = request.get("session", "")
    return _signed(*await accounts.set_login(request["uid"], body.get("login"), body.get("password"), body.get("current"),
                                             trusted=not session, keep=session))


async def web_push(request: web.Request) -> web.Response:
    """A browser's subscription: {"endpoint", "p256dh", "auth", "hello"?}. hello: send a first notification right
    away, so the person sees that it works."""
    body = await _body(request) or {}
    sub = body.get("endpoint"), body.get("p256dh"), body.get("auth")
    if not push.subscription_ok(*sub):
        return _err("Этот браузер не умеет получать наши уведомления.")
    db.web_push_register(request["uid"], *sub)
    if body.get("hello") is True:
        await push.notify(request["uid"], "Напоминания включены. Теперь забыть не получится.")
        if sub[0] not in [s["endpoint"] for s in db.web_push_list(request["uid"])]:
            return _err("Телефон не принял уведомление. Попробуйте ещё раз.", 502)
    return web.json_response({"ok": True})


async def web_push_off(request: web.Request) -> web.Response:
    endpoint = (await _body(request) or {}).get("endpoint")
    if endpoint in [s["endpoint"] for s in db.web_push_list(request["uid"])]:  # one's own only
        db.web_push_forget(endpoint)
    return web.json_response({"ok": True})


async def auth_poll(request: web.Request) -> web.Response:
    token = db.login_collect(request.query.get("code", ""))
    return web.json_response({"token": token} if token else {"waiting": True})


async def push_register(request: web.Request) -> web.Response:
    """The phone app's push token: {"token": "...", "platform": "android" | "ios"}."""
    body = await _body(request) or {}
    token, platform = body.get("token"), body.get("platform")
    if not isinstance(token, str) or not 20 <= len(token) <= 4096 or platform not in ("android", "ios"):
        return _err("Неверный токен уведомлений")
    db.push_register(request["uid"], token, platform)
    return web.json_response({"ok": True})


async def account_delete(request: web.Request) -> web.Response:
    """«Удалить аккаунт» in the app: the same as /delete in the bot (the stores require it inside the app)."""
    body = await _body(request) or {}
    if body.get("confirm") is not True:
        return _err("Нужно подтверждение")
    db.delete_user(request["uid"])
    return web.json_response({"ok": True})


async def auth_logout(request: web.Request) -> web.Response:
    body = await _body(request) or {}
    if isinstance(body.get("push"), str):  # this phone stops getting the account's notifications
        db.push_forget(body["push"])
    if isinstance(body.get("web_push"), str):
        db.web_push_forget(body["web_push"])
    bearer = request.headers.get("Authorization", "")
    if bearer.startswith("Bearer "):
        db.session_end(bearer[7:].strip())
    return web.json_response({"ok": True})


async def privacy(_):
    return web.FileResponse(STATIC / "privacy.html", headers={"Cache-Control": "no-cache"})


async def page(_):
    return web.FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


FILES = {  # the app on the home screen: path -> (file, type, cache)
    "/account.js": ("account.js", "text/javascript", "no-cache"),
    "/sw.js": ("sw.js", "text/javascript", "no-cache"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json", "no-cache"),
    "/icon-180.png": ("icon-180.png", "image/png", "max-age=86400"),
    "/icon-192.png": ("icon-192.png", "image/png", "max-age=86400"),
    "/icon-512.png": ("icon-512.png", "image/png", "max-age=86400"),
}


async def static_file(request: web.Request) -> web.FileResponse:
    name, kind, cache = FILES[request.path]
    return web.FileResponse(STATIC / name, headers={"Cache-Control": cache, "Content-Type": kind})


async def health(_):
    """503 when the reminder loop has been silent for 10 minutes: the page may open while the bot is stuck."""
    stuck = planner.last_tick is not None and time.monotonic() - planner.last_tick > 600
    return web.Response(text="reminders stopped" if stuck else "ok", status=503 if stuck else 200)


async def _headers(_, response: web.StreamResponse) -> None:
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"


def build_app(bot=None) -> web.Application:
    app = web.Application(middlewares=[auth], client_max_size=ics.MAX_BYTES + 64 * 1024)  # a calendar file is the only big body
    app.on_response_prepare.append(_headers)
    if bot is not None:
        app[BOT] = bot
    app.router.add_get("/", page)
    app.router.add_get("/tg", page)
    app.router.add_get("/app", page)  # the Android / iOS shell opens this
    app.router.add_get("/health", health)
    app.router.add_get("/privacy", privacy)
    for path in FILES:
        app.router.add_get(path, static_file)
    app.router.add_post("/auth/signup", auth_signup)
    app.router.add_post("/auth/signin", auth_signin)
    app.router.add_post("/auth/reset", auth_reset)
    app.router.add_get("/auth/invite", auth_invite)
    for path in FILES:
        app.router.add_get(path, static_file)
    app.router.add_post("/auth/signup", auth_signup)
    app.router.add_post("/auth/signin", auth_signin)
    app.router.add_post("/auth/reset", auth_reset)
    app.router.add_get("/auth/invite", auth_invite)
    app.router.add_post("/auth/start", auth_start)
    app.router.add_get("/auth/poll", auth_poll)
    app.router.add_post("/auth/logout", auth_logout)
    app.router.add_get("/api/state", state)
    app.router.add_post("/api/add", add)
    app.router.add_post("/api/items/{id}/done", done)
    app.router.add_post("/api/items/{id}/who", who)
    app.router.add_post("/api/items/{id}/undo", undo)
    app.router.add_patch("/api/items/{id}", change)
    app.router.add_delete("/api/items/{id}", remove)
    app.router.add_get("/api/season", season)
    app.router.add_post("/api/settings", settings)
    app.router.add_post("/api/avatar", avatar)
    app.router.add_post("/api/import", import_calendar)
    app.router.add_post("/api/push", push_register)
    app.router.add_post("/api/push/web", web_push)
    app.router.add_post("/api/push/web/off", web_push_off)
    app.router.add_post("/api/join", join)
    app.router.add_post("/api/account/login", account_login)
    app.router.add_post("/api/account/delete", account_delete)
    app.router.add_get("/api/chat", chat_get)
    app.router.add_post("/api/chat", chat_post)
    app.router.add_post("/api/projects", project_create)
    app.router.add_get("/api/projects/{id}", project_get)
    app.router.add_patch("/api/projects/{id}", project_change)
    app.router.add_delete("/api/projects/{id}", project_remove)
    app.router.add_post("/api/projects/{id}/items", project_add)
    app.router.add_post("/api/projects/{id}/sections", section_add)
    app.router.add_patch("/api/sections/{id}", section_change)
    app.router.add_delete("/api/sections/{id}", section_remove)
    app.router.add_post("/api/items/{id}/move", move)
    return app
