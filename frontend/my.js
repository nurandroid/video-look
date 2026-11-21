const PAGE_SIZE = 24;
const rows = document.getElementById("rows");
const more = document.getElementById("more");
const JSON_HEADERS = { "Content-Type": "application/json" };
const STATUS_TEXT = {
  uploaded: "Ожидает обработки",
  processing: "Обрабатывается",
  ready: "Готово",
  failed: "Ошибка обработки",
  hidden: "Скрыто модератором",
};
const GRANT_ERRORS = {
  400: "Нельзя выдать доступ себе",
  404: "Пользователь не найден",
  422: "Имя: от 1 до 30 символов",
};
let offset = 0;

// Сессия могла истечь, пока страница открыта: любой 401 ведёт на вход.
async function api(url, options) {
  const resp = await fetch(url, options).catch(() => null);
  if (resp && resp.status === 401) {
    location.href = "/login.html";
    return null;
  }
  return resp;
}

function cell(...children) {
  const td = el("td");
  td.append(...children);
  return td;
}

async function renderAccess(videoId, target) {
  const url = "/api/videos/" + Number(videoId) + "/access";
  const resp = await api(url);
  const granted = resp && resp.ok ? await resp.json() : [];
  const panel = el("div", "access-panel");
  for (const access of granted) {
    const remove = el("button", "", "×");
    remove.type = "button";
    remove.setAttribute("aria-label", "Отозвать доступ");
    remove.addEventListener("click", async () => {
      await api(url + "/" + encodeURIComponent(access.username), { method: "DELETE" });
      renderAccess(videoId, target);
    });
    const chip = el("span", "chip");
    chip.append(access.username, remove);
    panel.append(chip);
  }
  if (granted.length === 0) panel.append(el("span", "meta", "Доступ пока никому не выдан"));

  const form = el("form");
  const input = el("input");
  input.placeholder = "Имя пользователя";
  input.maxLength = 30;
  input.required = true;
  const add = el("button", "", "Добавить");
  add.type = "submit";
  form.append(input, add);
  const error = el("p", "error");
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const result = await api(url, {
      method: "POST",
      headers: JSON_HEADERS,
      body: JSON.stringify({ username: input.value.trim() }),
    });
    if (result && result.ok) {
      renderAccess(videoId, target);
      return;
    }
    error.textContent = (result && GRANT_ERRORS[result.status]) || "Ошибка, попробуйте ещё раз";
  });
  panel.append(form, error);
  target.replaceChildren(panel);
}

function videoRows(video) {
  const thumb = el(video.thumbnail_url ? "img" : "span", "mini");
  if (video.thumbnail_url) {
    thumb.src = video.thumbnail_url;
    thumb.alt = "";
  }
  const name = el(video.status === "ready" ? "a" : "span", "name", video.title);
  if (video.status === "ready") name.href = "/watch.html?v=" + Number(video.id);
  const info = el("div", "video-cell");
  info.append(thumb, name);

  const select = el("select");
  select.append(new Option("Публичное", "public"), new Option("Приватное", "private"));
  select.value = video.visibility;
  const accessButton = el("button", "", "Доступ");
  accessButton.type = "button";
  accessButton.hidden = video.visibility !== "private";

  const panelRow = el("tr", "access-row");
  panelRow.hidden = true;
  const panelCell = el("td");
  panelCell.colSpan = 5;
  panelRow.append(panelCell);

  select.addEventListener("change", async () => {
    const resp = await api("/api/videos/" + Number(video.id), {
      method: "PATCH",
      headers: JSON_HEADERS,
      body: JSON.stringify({ visibility: select.value }),
    });
    if (!resp || !resp.ok) {
      select.value = video.visibility;
      return;
    }
    video.visibility = select.value;
    accessButton.hidden = video.visibility !== "private";
    if (accessButton.hidden) panelRow.hidden = true;
  });
  accessButton.addEventListener("click", () => {
    panelRow.hidden = !panelRow.hidden;
    if (!panelRow.hidden) renderAccess(video.id, panelCell);
  });

  const row = el("tr");
  row.append(
    cell(info),
    cell(STATUS_TEXT[video.status] || video.status),
    cell(new Date(video.created_at).toLocaleDateString("ru")),
    cell(select),
    cell(accessButton),
  );
  return [row, panelRow];
}

async function loadPage() {
  more.hidden = true;
  const resp = await api(`/api/videos/mine?limit=${PAGE_SIZE}&offset=${offset}`);
  if (!resp || !resp.ok) return;
  const videos = await resp.json();
  if (offset === 0 && videos.length === 0) {
    document.getElementById("empty").hidden = false;
    return;
  }
  document.getElementById("table").hidden = false;
  for (const video of videos) rows.append(...videoRows(video));
  offset += videos.length;
  more.hidden = videos.length < PAGE_SIZE;
}

more.addEventListener("click", loadPage);
loadPage();
