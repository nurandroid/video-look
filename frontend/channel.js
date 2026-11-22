const params = new URLSearchParams(location.search);
const username = params.get("u") || "";
const channelApi = "/api/channels/" + encodeURIComponent(username);
const PAGE_SIZE = 24;

// Вкладки канала. Новая вкладка (плейлисты, задача 9) -- ещё одна запись: id для адреса
// (&tab=...), заголовок и load(target), который рисует содержимое в target.
const TABS = [
  { id: "videos", title: "Видео", load: loadVideos },
  { id: "playlists", title: "Плейлисты", load: loadPlaylists },
];

function loadVideos(target) {
  const grid = el("div", "feed");
  const more = el("button", "more", "Показать ещё");
  more.type = "button";
  more.hidden = true;
  const empty = el("p", "empty", "На канале пока нет видео");
  empty.hidden = true;
  target.replaceChildren(grid, more, empty);
  let offset = 0;
  const page = async () => {
    more.hidden = true;
    const resp = await api(`${channelApi}/videos?limit=${PAGE_SIZE}&offset=${offset}`);
    if (!resp || !resp.ok) return;
    const videos = await resp.json();
    grid.append(...videos.map((video) => videoCard(video)));
    offset += videos.length;
    more.hidden = videos.length < PAGE_SIZE;
    empty.hidden = offset > 0;
  };
  more.addEventListener("click", page);
  page();
}

function playlistCard(playlist) {
  const card = el("a", "card");
  card.href = "/playlist.html?list=" + Number(playlist.id);
  const thumb = el("div", "thumb");
  if (playlist.thumbnail_url) {
    const img = el("img");
    img.src = playlist.thumbnail_url;
    img.alt = "";
    img.loading = "lazy";
    thumb.append(img);
  }
  thumb.append(el("span", "duration", playlist.video_count + " видео"));
  card.append(thumb, el("h3", "title", playlist.title));
  return card;
}

function loadPlaylists(target) {
  const grid = el("div", "feed");
  const more = el("button", "more", "Показать ещё");
  more.type = "button";
  more.hidden = true;
  const empty = el("p", "empty", "Плейлистов пока нет");
  empty.hidden = true;
  target.replaceChildren(grid, more, empty);
  let offset = 0;
  const page = async () => {
    more.hidden = true;
    const resp = await api(`${channelApi}/playlists?limit=${PAGE_SIZE}&offset=${offset}`);
    if (!resp || !resp.ok) return;
    const playlists = await resp.json();
    grid.append(...playlists.map(playlistCard));
    offset += playlists.length;
    more.hidden = playlists.length < PAGE_SIZE;
    empty.hidden = offset > 0;
  };
  more.addEventListener("click", page);
  page();
}

// «видео» не склоняется: 1 видео, 2 видео, 5 видео.
function statsText(channel) {
  return `${subscribersText(channel.subscriber_count)} · ${channel.video_count} видео`;
}

async function renderHead(channel) {
  document.title = channel.username + " — video-look";
  const stats = el("p", "meta", statsText(channel));
  const text = el("div");
  text.append(el("h1", "", channel.username), stats);
  const head = document.getElementById("channel-head");
  head.append(el("span", "avatar avatar-large", channel.username[0]), text);

  const me = await currentUser;
  if (me && me.username === channel.username) {
    const mine = el("a", "btn-subscribe subscribed", "Мои видео");
    mine.href = "/my.html";
    head.append(mine);
    return;
  }
  head.append(
    subscribeButton(channel.username, channel.subscribed, (state) => {
      Object.assign(channel, state);
      stats.textContent = statsText(channel);
    }),
  );
}

function selectTab(tab) {
  params.set("tab", tab.id);
  history.replaceState(null, "", "?" + params);
  for (const button of document.getElementById("tabs").children) {
    const active = button.dataset.tab === tab.id;
    button.classList.toggle("active", active);
    button.setAttribute("aria-selected", String(active));
  }
  tab.load(document.getElementById("tab-content"));
}

function renderTabs() {
  const bar = document.getElementById("tabs");
  for (const tab of TABS) {
    const button = el("button", "tab", tab.title);
    button.type = "button";
    button.dataset.tab = tab.id;
    button.setAttribute("role", "tab");
    button.addEventListener("click", () => selectTab(tab));
    bar.append(button);
  }
  selectTab(TABS.find((tab) => tab.id === params.get("tab")) || TABS[0]);
}

async function init() {
  const resp = /^[A-Za-z0-9_]{1,30}$/.test(username) ? await api(channelApi) : null;
  if (!resp || !resp.ok) {
    document.getElementById("missing").hidden = false;
    return;
  }
  await renderHead(await resp.json());
  document.getElementById("channel").hidden = false;
  renderTabs();
}

init();
