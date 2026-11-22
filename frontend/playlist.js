const playlistId = Number(new URLSearchParams(location.search).get("list"));
const playlistApi = "/api/playlists/" + playlistId;
const PAGE_SIZE = 24;
const list = document.getElementById("videos");
const more = document.getElementById("more");
let offset = 0;
let isOwner = false;
let playlist = null; // загруженный плейлист: счётчик и название меняются на месте

// «видео» не склоняется: 1 видео, 2 видео, 5 видео.
function showMeta() {
  document.title = playlist.title + " — video-look";
  document.getElementById("title").textContent = playlist.title;
  document.getElementById("count").textContent = playlist.video_count + " видео";
}

// Обложка -- превью первого видео списка: сервер уже отдал только видимые (PUBLIC_READY).
function showCover() {
  const cover = document.getElementById("cover");
  const first = list.querySelector("img");
  cover.replaceChildren();
  if (first) {
    const img = el("img");
    img.src = first.src;
    img.alt = "";
    cover.append(img);
  }
}

function videoRow(video) {
  const row = el("div", "playlist-row");
  row.append(videoCard(video, true));
  if (isOwner) {
    const remove = el("button", "", "Убрать из плейлиста");
    remove.type = "button";
    remove.addEventListener("click", async () => {
      const resp = await api(`${playlistApi}/videos/${Number(video.id)}`, { method: "DELETE" });
      if (!resp || !resp.ok) return;
      row.remove();
      offset -= 1; // строка ушла из списка: следующая страница сдвинулась
      document.getElementById("empty").hidden = list.children.length > 0 || !more.hidden;
      playlist.video_count -= 1;
      showMeta();
      showCover();
    });
    row.append(remove);
  }
  return row;
}

async function loadPage() {
  more.hidden = true;
  const resp = await api(`${playlistApi}/videos?limit=${PAGE_SIZE}&offset=${offset}`);
  if (!resp || !resp.ok) return;
  const videos = await resp.json();
  list.append(...videos.map(videoRow));
  offset += videos.length;
  more.hidden = videos.length < PAGE_SIZE;
  document.getElementById("empty").hidden = list.children.length > 0;
}

function initOwnerActions() {
  const form = document.getElementById("rename-form");
  const input = document.getElementById("rename-input");
  const error = document.getElementById("rename-error");
  document.getElementById("actions").hidden = false;
  document.getElementById("rename").addEventListener("click", () => {
    input.value = document.getElementById("title").textContent;
    error.textContent = "";
    form.hidden = false;
    input.focus();
  });
  document.getElementById("rename-cancel").addEventListener("click", () => (form.hidden = true));
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const resp = await api(playlistApi, {
      method: "PATCH",
      headers: JSON_HEADERS,
      body: JSON.stringify({ title: input.value }),
    });
    if (!resp || !resp.ok) {
      error.textContent = resp && resp.status === 422 ? "Название: от 1 до 100 символов" : "Не удалось сохранить";
      return;
    }
    playlist = await resp.json();
    showMeta();
    form.hidden = true;
  });
  document.getElementById("delete").addEventListener("click", async () => {
    if (!confirm("Удалить плейлист? Видео при этом не удаляются.")) return;
    const resp = await api(playlistApi, { method: "DELETE" });
    if (resp && resp.ok) location.href = channelUrl(playlist.owner_username) + "&tab=playlists";
  });
}

async function init() {
  const resp = Number.isInteger(playlistId) && playlistId > 0 ? await api(playlistApi) : null;
  if (!resp || !resp.ok) {
    document.getElementById("missing").hidden = false;
    return;
  }
  playlist = await resp.json();
  showMeta();
  const owner = document.getElementById("owner");
  owner.textContent = playlist.owner_username;
  owner.href = channelUrl(playlist.owner_username);
  const me = await currentUser;
  isOwner = Boolean(me && me.username === playlist.owner_username);
  if (isOwner) initOwnerActions();
  document.getElementById("playlist").hidden = false;
  more.addEventListener("click", loadPage);
  await loadPage();
  showCover();
}

init();
