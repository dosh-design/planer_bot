// The app outside Telegram: its own sign-in, invites by link, the home screen and notifications.
// Loaded before the main script of index.html and uses its helpers ($, esc, icon, api, store, toast, S...) when called.

const params = new URLSearchParams(location.search);
let inviteCode = params.get("invite") || "";
const installed = () => matchMedia("(display-mode: standalone)").matches || navigator.standalone === true;
const isApple = /iPhone|iPad|iPod/.test(navigator.userAgent) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
const isPhone = isApple || /Android/.test(navigator.userAgent);
const inBrowser = () => !initData && !DEMO && !NATIVE;  // the site itself, not Telegram, a preview or the store app
const canPush = () => inBrowser() && "serviceWorker" in navigator && "PushManager" in window && "Notification" in window && !!(S && S.vapid);

if ("serviceWorker" in navigator && location.pathname !== "/tg" && !params.has("demo") && !window.Capacitor)
  navigator.serviceWorker.register("/sw.js").catch(() => {});

// ---------- sign-in ----------
const FORMS = {
  signin: {title: "Вход", text: "", button: "Войти"},
  signup: {title: "Новый планер", text: "Телефон и почта не нужны.", button: "Создать"},
  reset: {title: "Новый пароль", text: "Понадобится запасной код, который планер показал при регистрации.", button: "Сменить пароль"},
};
const field = (label, name, attrs) => `<label>${label}<input name="${name}" required ${attrs}></label>`;
const LOGIN_FIELD = value => field("Логин", "login", `autocomplete="username" autocapitalize="none" spellcheck="false" minlength="3" maxlength="64" value="${esc(value)}"`);
const NEW_PASSWORD = field("Пароль, от 8 знаков", "password", `type="password" autocomplete="new-password" minlength="8" maxlength="200"`);

async function showLogin(mode = inviteCode ? "signup" : "signin", login = ""){
  clearInterval(loginTimer);
  $("hello").textContent = "Договорились"; $("date").textContent = "Меньше суеты. Больше времени вместе.";
  $("pair").innerHTML = ""; $("invite").innerHTML = ""; if ($("headline")) $("headline").innerHTML = "";
  $("tabs").hidden = true; $("composer").hidden = true;
  const f = FORMS[mode], other = (to, text) => `<button class="opt cancel" type="button" data-form="${to}">${text}</button>`;
  $("list").innerHTML = `<div class="state" id="account"><h3>${f.title}</h3><p id="account-text">${f.text}</p>
    <form class="edit" id="account-form" style="text-align:left;border:0">
      ${mode === "signup" ? field("Как вас зовут", "name", `autocomplete="given-name" maxlength="40"`) : ""}
      ${LOGIN_FIELD(login)}
      ${mode === "reset" ? field("Запасной код", "code", `autocomplete="off" autocapitalize="characters" placeholder="XXXX-XXXX-XXXX-XXXX"`) : ""}
      ${mode === "signin" ? field("Пароль", "password", `type="password" autocomplete="current-password" maxlength="200"`) : NEW_PASSWORD}
      <div class="err" role="alert"></div><button class="btn" type="submit">${f.button}</button>
    </form>
    ${mode === "signin" ? other("signup", "Создать планер") + other("reset", "Забыли пароль?") : other("signin", "У меня есть логин")}
    ${mode === "signup" ? "" : `<button class="opt cancel" type="button" data-login="1">Войти через Telegram-бота</button>`}
    ${mode === "signup" ? `<p>Уже ведёте планер в Telegram? Откройте его там, нажмите на своё фото и выберите «Логин и пароль»: все дела останутся на месте. <a href="/privacy" style="color:inherit">Политика конфиденциальности</a></p>` : ""}
  </div>`;
  $("account").querySelectorAll("[data-form]").forEach(b => b.onclick = () => showLogin(b.dataset.form, $("account-form").login.value));
  submitForm($("account-form"), async data => {
    if (mode === "signup" && inviteCode) data.invite = inviteCode;
    const r = await post("/auth/" + mode, data);
    store.set("token", r.token);
    if (mode === "signup") dropInvite();
    if (r.recovery) return showRecovery(r.recovery, r.join_error);
    load(true);
  });
  if (mode === "signup" && inviteCode) {
    const r = await fetch("/auth/invite?code=" + encodeURIComponent(inviteCode)).then(x => x.json()).catch(() => null);
    if (r && $("account-text")) $("account-text").textContent = r.from ? `${r.from} зовёт вас в общий планер.`
      : "Приглашение уже не работает. Можно завести свой планер, а потом открыть новую ссылку.";
  }
}
async function post(path, data){
  let r;
  try { r = await fetch(path, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(data)}); }
  catch(e){ throw new ApiError("Нет связи с сервером. Проверьте интернет.", 0); }
  const body = await r.json().catch(() => ({}));
  if (!r.ok) throw new ApiError(body.error || "Сервер ответил ошибкой. Попробуйте ещё раз.", r.status);
  return body;
}
// One tap, one request; what went wrong is written above the button.
function submitForm(form, run){
  form.onsubmit = async e => {
    e.preventDefault();
    const btn = form.querySelector("[type=submit]"), err = form.querySelector(".err");
    if (btn.disabled) return;
    btn.disabled = true; err.textContent = "";
    try { await run(Object.fromEntries(new FormData(form))); }
    catch(e){ err.textContent = e.message; }
    finally { btn.disabled = false; }
  };
}
const recoveryHtml = code => `<p>Сохраните его в заметках или менеджере паролей. Если забудете пароль, войти поможет только он, и второй раз мы его не покажем.</p>
  <p style="font:600 20px/1.5 ui-monospace,Menlo,monospace;color:var(--text);user-select:all;-webkit-user-select:all" id="recovery">${esc(code)}</p>
  <button class="btn ghost" type="button" data-copy="recovery">Скопировать</button>`;
function showRecovery(code, joinError){
  $("list").innerHTML = `<div class="state"><h3>Ваш запасной код</h3>${recoveryHtml(code)} <button class="btn" type="button" id="saved">Сохранил, дальше</button></div>`;
  $("saved").onclick = async () => { await load(true); if (joinError) toast(joinError, "bad", 8000); };
}
async function copy(text, done){
  try { await navigator.clipboard.writeText(text); toast(done, "good"); }
  catch(e){ toast("Не скопировалось. Выделите и скопируйте вручную.", "bad"); }
}

// ---------- a login for the account one already has ----------
function loginSheet(){
  const change = !!S.login;
  $("sheet-body").innerHTML = `<div class="sheet-head"><span class="tile">${icon("i-lock")}</span><div><b>Логин и пароль</b><small>${change
      ? "Остальные устройства выйдут из планера" : "Для входа без Telegram. Дела, пара и чат останутся на месте"}</small></div></div>
    <form class="edit" id="login-form">${LOGIN_FIELD(S.login || "")}
      ${change && !initData ? field("Текущий пароль", "current", `type="password" autocomplete="current-password" maxlength="200"`) : ""}
      ${NEW_PASSWORD}<div class="err" role="alert"></div><button class="btn" type="submit">Сохранить</button></form>
    <button class="opt cancel" data-close="1">Отмена</button>`;
  openSheetEl(); closeOnTap();
  submitForm($("login-form"), async data => {
    const r = await api("/api/account/login", {method: "POST", body: JSON.stringify(data)});
    S.login = r.login; render();
    $("sheet-body").innerHTML = `<div class="state" style="margin:0;border:0;box-shadow:none;background:none"><h3>Готово. Ваш запасной код</h3>${recoveryHtml(r.recovery)}
      ${initData ? `<p style="margin-top:16px">Теперь откройте планер в браузере телефона и войдите с логином <b>${esc(r.login)}</b>.</p><button class="btn" type="button" data-app="browser">Открыть в браузере</button>` : ""}</div>
      <button class="opt cancel" data-close="1">Закрыть</button>`;
  });
}
function closeOnTap(){
  $("sheet").onclick = e => {
    const b = e.target.closest("button");
    if (e.target === $("sheet") || (b && b.dataset.close)) return closeSheet();
    if (b && b.dataset.app) return appOption(b.dataset.app);
  };
}

// ---------- invites ----------
async function shareInvite(){
  if (tg && initData && S && S.invite)
    return tg.openTelegramLink("https://t.me/share/url?url=" + encodeURIComponent(S.invite) + "&text=" + encodeURIComponent("Давай вести наш семейный планер"));
  if (!S || !S.invite_code) return toast("Ссылка пока не готова, обновите планер.", "bad");
  const url = location.origin + "/app?invite=" + S.invite_code;
  if (!navigator.share) return copy(url, "Ссылка скопирована. Отправьте её партнёру.");
  try { await navigator.share({text: "Давай вести наш семейный планер", url}); } catch(e){}  // closed without sending
}
function dropInvite(){ inviteCode = ""; history.replaceState(null, "", location.pathname); }
// An invite opened by somebody who is already signed in: joining is asked, never assumed.
async function offerInvite(){
  const code = inviteCode; dropInvite();
  const r = await fetch("/auth/invite?code=" + encodeURIComponent(code)).then(x => x.json()).catch(() => null);
  if (!r) return;
  if (!r.from) return toast("Приглашение уже не работает. Попросите новую ссылку.", "bad", 7000);
  if (S.partner || S.invite_code === code) return S.partner && toast(`Вы уже в паре: ${S.partner.name}.`, "bad", 7000);
  $("sheet-body").innerHTML = `<div class="sheet-head"><span class="tile">${icon("i-users")}</span><div><b>${esc(r.from)} зовёт вас в общий планер</b><small>Ваши дела, проекты и покупки станут общими</small></div></div>
    <button class="opt" id="join">${icon("i-check")}<span>Вести планер вместе</span></button><button class="opt cancel" data-close="1">Не сейчас</button>`;
  openSheetEl(); closeOnTap();
  $("join").onclick = async () => {
    try { await api("/api/join", {method: "POST", body: JSON.stringify({code})}); }
    catch(e){ return toast(e.message, "bad", 7000); }
    closeSheet(); await load(); toast("Готово, теперь планер общий.", "good");
  };
}

// ---------- the home screen ----------
let installPrompt = null;
addEventListener("beforeinstallprompt", e => { e.preventDefault(); installPrompt = e; if (S) header(); });
addEventListener("appinstalled", () => { installPrompt = null; if (S) header(); });
const canInstall = () => inBrowser() && !installed() && (isPhone || !!installPrompt);
async function install(){
  if (installPrompt) { const p = installPrompt; installPrompt = null; await p.prompt(); return header(); }
  $("sheet-body").innerHTML = `<div class="sheet-head"><span class="tile">${icon("i-home")}</span><div><b>Планер на экран телефона</b><small>Откроется как обычное приложение${isApple ? ". На iPhone напоминания работают только так" : ""}</small></div></div>
    <ol style="font:var(--t-body);padding-left:20px;margin:12px 0">${isApple
      ? "<li>Откройте эту страницу в Safari и нажмите «Поделиться».</li><li>Выберите «На экран „Домой“» и «Добавить».</li>"
      : "<li>Откройте меню браузера: три точки.</li><li>Выберите «Добавить на главный экран» или «Установить приложение».</li>"}
      <li>Откройте планер с экрана${isApple ? ` и войдите ещё раз${S.login ? `, логин <b>${esc(S.login)}</b>` : ""}` : ""}.</li></ol>
    ${isApple && !S.login ? `<button class="opt" data-app="login">${icon("i-lock")}<span>Сначала задать логин и пароль</span></button>` : ""}
    <button class="opt cancel" data-close="1">Понятно</button>`;
  openSheetEl(); closeOnTap();
}

// ---------- notifications ----------
const keyBytes = s => Uint8Array.from(atob(s.replace(/-/g, "+").replace(/_/g, "/")), c => c.charCodeAt(0));
const b64 = buf => btoa(String.fromCharCode(...new Uint8Array(buf))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
async function currentSub(){
  if (!("serviceWorker" in navigator) || !("PushManager" in window)) return null;
  const reg = await navigator.serviceWorker.getRegistration("/app").catch(() => null);
  return reg ? reg.pushManager.getSubscription().catch(() => null) : null;
}
const pushEndpoint = async () => { const s = await currentSub(); return s ? s.endpoint : null; };
async function subscribe(hello){
  const reg = await navigator.serviceWorker.ready;
  let sub = await reg.pushManager.getSubscription();
  // subscribed with another server key: that subscription can never be delivered to
  if (sub && sub.options.applicationServerKey && b64(sub.options.applicationServerKey) !== S.vapid) { await sub.unsubscribe(); sub = null; }
  sub = sub || await reg.pushManager.subscribe({userVisibleOnly: true, applicationServerKey: keyBytes(S.vapid)});
  await api("/api/push/web", {method: "POST", body: JSON.stringify({endpoint: sub.endpoint, p256dh: b64(sub.getKey("p256dh")), auth: b64(sub.getKey("auth")), hello})});
}
const pushOn = () => canPush() && Notification.permission === "granted" && store.get("wpush") === "1";
async function enablePush(){
  let answer = Notification.permission;
  if (answer !== "granted") answer = await Notification.requestPermission();  // must be the first thing after the tap
  if (answer !== "granted") { header(); return toast("Телефон не разрешил уведомления. Включить можно в настройках телефона, в разделе уведомлений.", "bad", 8000); }
  try { await subscribe(true); }
  catch(e){ return toast("Напоминания не включились: " + (e instanceof ApiError ? e.message : "браузер не смог подписаться. Попробуйте ещё раз."), "bad", 8000); }
  store.set("wpush", "1"); header(); toast("Сейчас придёт первое уведомление.", "good", 6000);
}
async function disablePush(){
  try { await api("/api/push/web/off", {method: "POST", body: JSON.stringify({endpoint: await pushEndpoint()})}); }
  catch(e){ return toast("Не выключилось: " + e.message, "bad"); }
  store.set("wpush", ""); header(); toast("На этом телефоне напоминаний больше не будет.");
}

// ---------- what the main screen and the profile show ----------
// One step at a time, and «Позже» hides a step for two weeks.
const later = step => +store.get("later:" + step) > Date.now();
function nextStep(){
  if (!S || DEMO) return "";
  if (initData) return S.telegram && !S.login && !later("login") ? "login" : "";
  if (!isApple && canPush() && !canInstall() && Notification.permission !== "denied" && !pushOn() && !later("push")) return "push";
  if (canInstall() && !later("install")) return "install";
  return canPush() && Notification.permission !== "denied" && !pushOn() && !later("push") ? "push" : "";
}
const STEPS = {
  login: ["Планер без Telegram", "Задайте логин и пароль, и планер откроется прямо с экрана телефона. Все дела останутся на месте.", "Задать"],
  install: ["Планер на экран телефона", "Откроется как обычное приложение и сможет присылать напоминания.", "Поставить"],
  push: ["Включите напоминания", "Иначе планер промолчит, когда придёт время.", "Включить"],
};
function appCard(){
  const step = nextStep(); if (!step) return "";
  const [title, text, button] = STEPS[step];
  return `<div class="invite" id="next-step"><p><b>${title}</b>${text}</p><div style="display:grid;gap:4px"><button class="btn" data-app="${step}">${button}</button><button class="btn ghost" data-later="${step}">Позже</button></div></div>`;
}
function appOptions(){
  if (DEMO || NATIVE && !S) return "";
  const opt = (name, ic, text) => `<button class="opt" data-app="${name}">${icon(ic)}<span>${text}</span></button>`;
  return (canPush() ? Notification.permission === "denied"
      ? `<div class="opt">${icon("i-clock")}<span>Напоминания запрещены в настройках телефона</span></div>`
      : pushOn() ? opt("push-off", "i-clock", "Выключить напоминания на этом телефоне") : opt("push", "i-clock", "Включить напоминания") : "")
    + (canInstall() ? opt("install", "i-home", "Поставить на экран телефона") : "")
    + opt("login", "i-lock", S.login ? `Логин и пароль: ${esc(S.login)}` : "Логин и пароль");
}
function appOption(name){
  if (name === "login") return loginSheet();
  if (name === "install") { closeSheet(); return install(); }
  if (name === "push") { const p = enablePush(); closeSheet(); return p; }
  if (name === "push-off") { closeSheet(); return disablePush(); }
  if (name === "browser") return tg.openLink(location.origin + "/app");
}
function appClick(e){
  const c = e.target.closest("[data-copy]"), l = e.target.closest("[data-later]"), a = e.target.closest("#next-step [data-app]");
  if (c) copy($(c.dataset.copy).textContent, "Скопировал.");
  else if (l) { store.set("later:" + l.dataset.later, String(Date.now() + 14 * 864e5)); header(); }
  else if (a) appOption(a.dataset.app);
  return !!(c || l || a);
}
// After the first load: the phone's push address may have changed since last time, so it is sent again.
function appReady(){
  if (!initData && !S.telegram && $("voice-hint")) $("voice-hint").textContent = "Можно голосом: нажмите микрофон на клавиатуре телефона.";
  if (pushOn()) subscribe(false).then(() => {}, () => {});
  if (inviteCode && !DEMO) offerInvite();
}
