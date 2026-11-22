// Шапка всех страниц и общие помощники карточек видео.
// Данные с сервера выводятся только через textContent: innerHTML здесь не используется.

const SVG_NS = "http://www.w3.org/2000/svg";

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function icon(viewBox, paths) {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("viewBox", viewBox);
  svg.setAttribute("aria-hidden", "true");
  for (const [d, fill] of paths) {
    const path = document.createElementNS(SVG_NS, "path");
    path.setAttribute("d", d);
    path.setAttribute("fill", fill);
    svg.append(path);
  }
  return svg;
}

function avatar(name, tag = "span") {
  return el(tag, "avatar", (name || "?")[0]);
}

function formatDuration(seconds) {
  const s = Math.round(seconds);
  const pad = (n) => String(n).padStart(2, "0");
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  return h ? `${h}:${pad(m)}:${pad(s % 60)}` : `${m}:${pad(s % 60)}`;
}

const UNITS = [
  ["year", 31536000],
  ["month", 2592000],
  ["week", 604800],
  ["day", 86400],
  ["hour", 3600],
  ["minute", 60],
];
const relative = new Intl.RelativeTimeFormat("ru");

function timeAgo(iso) {
  const seconds = (new Date(iso) - Date.now()) / 1000;
  for (const [unit, size] of UNITS) {
    if (Math.abs(seconds) >= size) return relative.format(Math.round(seconds / size), unit);
  }
  return "только что";
}

function videoCard(video, compact = false) {
  const card = el("a", compact ? "card compact" : "card");
  card.href = "/watch.html?v=" + Number(video.id);
  const thumb = el("div", "thumb");
  if (video.thumbnail_url) {
    const img = el("img");
    img.src = video.thumbnail_url;
    img.alt = "";
    img.loading = "lazy";
    thumb.append(img);
  }
  if (video.duration_s) thumb.append(el("span", "duration", formatDuration(video.duration_s)));
  const text = el("div");
  text.append(
    el("h3", "title", video.title),
    el("p", "meta", video.owner_username),
    el("p", "meta", timeAgo(video.created_at)),
  );
  const info = el("div", "card-info");
  if (!compact) info.append(avatar(video.owner_username));
  info.append(text);
  card.append(thumb, info);
  return card;
}

// Русские формы числа: 1 подписчик, 2 подписчика, 5 подписчиков, 11 подписчиков.
function plural(n, one, few, many) {
  const mod10 = n % 10;
  const mod100 = n % 100;
  if (mod10 === 1 && mod100 !== 11) return one;
  if (mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14)) return few;
  return many;
}

function subscribersText(count) {
  return count + " " + plural(count, "подписчик", "подписчика", "подписчиков");
}

function channelUrl(username) {
  return "/channel.html?u=" + encodeURIComponent(username);
}

const JSON_HEADERS = { "Content-Type": "application/json" };

// Сессия могла истечь, пока страница открыта: любой 401 ведёт на вход.
async function api(url, options) {
  const resp = await fetch(url, options).catch(() => null);
  if (resp && resp.status === 401) {
    location.href = "/login.html";
    return null;
  }
  return resp;
}

// Одна кнопка подписки на канал и страницу просмотра. onChange получает ответ сервера
// ({subscriber_count, subscribed}). Аноним получает 401, и api() ведёт его на вход.
function subscribeButton(username, subscribed, onChange) {
  const button = el("button", "btn-subscribe");
  button.type = "button";
  const show = (on) => {
    button.classList.toggle("subscribed", on);
    button.textContent = on ? "Вы подписаны" : "Подписаться";
  };
  show(subscribed);
  button.addEventListener("click", async () => {
    const on = button.classList.contains("subscribed");
    const url = "/api/channels/" + encodeURIComponent(username) + "/subscription";
    const resp = await api(url, { method: on ? "DELETE" : "PUT" });
    if (!resp || !resp.ok) return;
    const state = await resp.json();
    show(state.subscribed);
    onChange(state);
  });
  return button;
}

// Один запрос на страницу: шапка и страница просмотра берут пользователя отсюда.
const currentUser = fetch("/api/auth/me")
  .then((resp) => (resp.ok ? resp.json() : null))
  .catch(() => null);

function searchForm() {
  const form = el("form", "search");
  form.setAttribute("role", "search");
  const input = el("input");
  input.placeholder = "Введите запрос";
  input.maxLength = 100;
  input.setAttribute("aria-label", "Поиск");
  input.value = new URLSearchParams(location.search).get("search_query") || "";
  const button = el("button");
  button.type = "submit";
  button.setAttribute("aria-label", "Найти");
  button.append(icon("0 0 24 24", [["M10 3a7 7 0 1 0 4.2 12.6l5.1 5.1 1.4-1.4-5.1-5.1A7 7 0 0 0 10 3Zm0 2a5 5 0 1 1 0 10 5 5 0 0 1 0-10Z", "currentColor"]]));
  form.append(input, button);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    const query = input.value.trim();
    location.href = query ? "/results.html?" + new URLSearchParams({ search_query: query }) : "/";
  });
  return form;
}

async function initHeader() {
  const bar = document.querySelector(".topbar");
  const logo = el("a", "logo");
  logo.href = "/";
  logo.append(
    icon("0 0 30 21", [
      ["M3 0h24a3 3 0 0 1 3 3v15a3 3 0 0 1-3 3H3a3 3 0 0 1-3-3V3a3 3 0 0 1 3-3Z", "#ff0000"],
      ["M12 6v9l8-4.5Z", "#fff"],
    ]),
    el("span", "", "video-look"),
  );
  const right = el("div", "topbar-right");
  bar.replaceChildren(logo, searchForm(), right);

  const me = await currentUser;
  if (!me) {
    const signIn = el("a", "btn-signin");
    signIn.href = "/login.html";
    signIn.append(
      icon("0 0 24 24", [["M12 3a4.5 4.5 0 1 1 0 9 4.5 4.5 0 0 1 0-9Zm0 11c4.4 0 8 2 8 4.5V21H4v-2.5C4 16 7.6 14 12 14Z", "currentColor"]]),
      "Войти",
    );
    right.append(signIn);
    return;
  }
  const create = el("a", "btn-create");
  create.href = "/upload.html";
  create.append(
    icon("0 0 24 24", [["M3 6h12a1 1 0 0 1 1 1v3.5l5-3.5v10l-5-3.5V17a1 1 0 0 1-1 1H3a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1Zm5 2.5v2.5H5.5v2H8v2.5h2V13h2.5v-2H10V8.5Z", "currentColor"]]),
    "Создать",
  );
  const button = avatar(me.username, "button");
  button.type = "button";
  button.setAttribute("aria-label", "Меню аккаунта");
  const menu = el("div", "menu");
  menu.hidden = true;
  const logout = el("button", "", "Выйти");
  logout.type = "button";
  logout.addEventListener("click", async () => {
    await fetch("/api/auth/logout", { method: "POST" }).catch(() => null);
    location.href = "/";
  });
  const mine = el("a", "", "Мои видео");
  mine.href = "/my.html";
  const subscriptions = el("a", "", "Подписки");
  subscriptions.href = "/subscriptions.html";
  menu.append(el("p", "", me.username), subscriptions, mine);
  if (me.role === "moderator" || me.role === "admin") {
    const moderation = el("a", "", "Модерация");
    moderation.href = "/moderation.html";
    menu.append(moderation);
  }
  menu.append(logout);
  button.addEventListener("click", (event) => {
    event.stopPropagation();
    menu.hidden = !menu.hidden;
  });
  document.addEventListener("click", () => (menu.hidden = true));
  right.append(create, button, menu);
}

initHeader();
