const videoId = Number(new URLSearchParams(location.search).get("v"));
const COMMENTS_PAGE = 20;
const likeButton = document.getElementById("like");
const commentList = document.getElementById("comment-list");
const commentsMore = document.getElementById("comments-more");
let commentsOffset = 0;

const MODERATORS = ["moderator", "admin"];

async function loadVideo() {
  if (!Number.isInteger(videoId) || videoId <= 0) return null;
  const resp = await api("/api/videos/" + videoId);
  if (!resp || !resp.ok) return null;
  const video = await resp.json();
  if (video.status === "ready") return video;
  // Скрытое видео сервер отдаёт модератору целиком, а владельцу -- только метаданные.
  const me = await currentUser;
  return video.status === "hidden" && me && MODERATORS.includes(me.role) ? video : null;
}

function render(video) {
  document.title = video.title + " — video-look";
  const player = document.getElementById("player");
  player.src = video.stream_url;
  if (video.thumbnail_url) player.poster = video.thumbnail_url;
  document.getElementById("title").textContent = video.title;
  const owner = el("a", "owner-link");
  owner.href = channelUrl(video.owner_username);
  owner.append(avatar(video.owner_username), el("span", "", video.owner_username));
  document.getElementById("owner").append(owner);
  document.getElementById("date").textContent = new Date(video.created_at).toLocaleDateString("ru", {
    day: "numeric",
    month: "short",
    year: "numeric",
  });
  const text = document.getElementById("text");
  text.textContent = video.description;
  document.getElementById("hidden-banner").hidden = video.status !== "hidden";
  document.getElementById("watch").hidden = false;

  const box = document.getElementById("description");
  const toggle = document.getElementById("toggle");
  toggle.hidden = text.scrollHeight <= text.clientHeight;
  toggle.addEventListener("click", () => {
    const collapsed = box.classList.toggle("collapsed");
    toggle.textContent = collapsed ? "Ещё" : "Свернуть";
  });
}

function showLikes({ count, liked }) {
  likeButton.classList.toggle("liked", liked);
  likeButton.setAttribute("aria-pressed", String(liked));
  document.getElementById("like-count").textContent = count;
  likeButton.hidden = false;
}

async function initLikes() {
  const resp = await api(`/api/videos/${videoId}/likes`);
  if (resp && resp.ok) showLikes(await resp.json());
  likeButton.addEventListener("click", async () => {
    // Аноним получает 401, и api() ведёт его на вход.
    const liked = likeButton.classList.contains("liked");
    const result = await api(`/api/videos/${videoId}/like`, { method: liked ? "DELETE" : "PUT" });
    if (result && result.ok) showLikes(await result.json());
  });
}

async function initChannel(video) {
  const resp = await api("/api/channels/" + encodeURIComponent(video.owner_username));
  if (!resp || !resp.ok) return;
  const channel = await resp.json();
  const count = el("span", "meta", subscribersText(channel.subscriber_count));
  document.querySelector("#owner .owner-link").append(count);
  const me = await currentUser;
  if (me && me.id === video.owner_id) return;
  const button = subscribeButton(channel.username, channel.subscribed, (state) => {
    count.textContent = subscribersText(state.subscriber_count);
  });
  document.getElementById("owner").append(button);
}

// «Сохранить» -- только у готового публичного видео: другое в плейлист не добавить.
function initSave(video) {
  if (video.status !== "ready" || video.visibility !== "public") return;
  const button = document.getElementById("save");
  const panel = document.getElementById("save-panel");
  const items = document.getElementById("save-list");
  const error = document.getElementById("save-error");
  const videoPath = (playlistId) => `/api/playlists/${Number(playlistId)}/videos/${videoId}`;

  const item = (playlist) => {
    const box = el("input");
    box.type = "checkbox";
    box.checked = playlist.contains;
    box.addEventListener("change", async () => {
      const resp = await api(videoPath(playlist.id), { method: box.checked ? "PUT" : "DELETE" });
      if (!resp || !resp.ok) {
        box.checked = !box.checked;
        error.textContent = "Не удалось сохранить";
      }
    });
    const label = el("label");
    label.append(box, el("span", "", playlist.title));
    return label;
  };

  button.hidden = false;
  button.addEventListener("click", async () => {
    if (!panel.hidden) {
      panel.hidden = true;
      return;
    }
    // Аноним получает 401, и api() ведёт его на вход.
    const resp = await api(`/api/playlists/mine?video_id=${videoId}`);
    if (!resp || !resp.ok) return;
    items.replaceChildren(...(await resp.json()).map(item));
    error.textContent = "";
    panel.hidden = false;
  });
  document.getElementById("save-create").addEventListener("submit", async (event) => {
    event.preventDefault();
    const input = document.getElementById("save-title");
    const created = await api("/api/playlists", {
      method: "POST",
      headers: JSON_HEADERS,
      body: JSON.stringify({ title: input.value }),
    });
    if (!created || !created.ok) {
      error.textContent = created && created.status === 422 ? "Название: от 1 до 100 символов" : "Не удалось создать плейлист";
      return;
    }
    const playlist = await created.json();
    const added = await api(videoPath(playlist.id), { method: "PUT" });
    items.prepend(item({ ...playlist, contains: Boolean(added && added.ok) }));
    input.value = "";
    error.textContent = "";
  });
}

const REPORT_ERRORS = {
  404: "Видео больше недоступно",
  422: "Выберите причину; подробности — до 500 символов",
};

async function initReport(video) {
  const me = await currentUser;
  if (video.status !== "ready" || (me && me.id === video.owner_id)) return;
  const button = document.getElementById("report");
  const panel = document.getElementById("report-panel");
  const error = document.getElementById("report-error");
  const url = `/api/videos/${videoId}/reports`;
  button.hidden = false;
  button.addEventListener("click", async () => {
    // Аноним: сервер ответит 401, и api() поведёт на вход.
    if (!me) return api(url, { method: "POST", headers: JSON_HEADERS, body: "{}" });
    panel.hidden = !panel.hidden;
  });
  document.getElementById("report-cancel").addEventListener("click", () => {
    panel.reset();
    error.textContent = "";
    panel.hidden = true;
  });
  panel.addEventListener("submit", async (event) => {
    event.preventDefault();
    const resp = await api(url, {
      method: "POST",
      headers: JSON_HEADERS,
      body: JSON.stringify({
        reason: panel.elements.reason.value,
        details: document.getElementById("report-details").value,
      }),
    });
    if (!resp) return;
    if (!resp.ok) {
      error.textContent = REPORT_ERRORS[resp.status] || "Не удалось отправить жалобу";
      return;
    }
    panel.hidden = true;
    button.hidden = true;
    document.getElementById("report-done").hidden = false;
  });
}

function commentItem(comment) {
  const head = el("p", "comment-head");
  head.append(el("span", "comment-author", comment.username), el("span", "meta", timeAgo(comment.created_at)));
  const body = el("div");
  body.append(head, el("p", "comment-text", comment.text));
  const item = el("div", "comment");
  item.append(avatar(comment.username), body);
  return item;
}

async function loadComments() {
  commentsMore.hidden = true;
  const query = new URLSearchParams({ limit: COMMENTS_PAGE, offset: commentsOffset });
  const resp = await api(`/api/videos/${videoId}/comments?${query}`);
  if (!resp || !resp.ok) return;
  const comments = await resp.json();
  commentList.append(...comments.map(commentItem));
  commentsOffset += comments.length;
  commentsMore.hidden = comments.length < COMMENTS_PAGE;
}

async function initComments() {
  commentsMore.addEventListener("click", loadComments);
  loadComments();
  const me = await currentUser;
  if (!me) {
    document.getElementById("comment-login").hidden = false;
    return;
  }
  const form = document.getElementById("comment-form");
  const input = document.getElementById("comment-text");
  const actions = document.getElementById("comment-actions");
  const error = document.getElementById("comment-error");
  const reset = () => {
    input.value = "";
    actions.hidden = true;
    error.textContent = "";
  };
  form.prepend(avatar(me.username));
  form.hidden = false;
  input.addEventListener("focus", () => (actions.hidden = false));
  document.getElementById("comment-cancel").addEventListener("click", reset);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const resp = await api(`/api/videos/${videoId}/comments`, {
      method: "POST",
      headers: JSON_HEADERS,
      body: JSON.stringify({ text: input.value }),
    });
    if (!resp || !resp.ok) {
      error.textContent = resp && resp.status === 422 ? "Комментарий: от 1 до 2000 символов" : "Не удалось отправить комментарий";
      return;
    }
    commentList.prepend(commentItem(await resp.json()));
    commentsOffset += 1; // новый сверху сдвигает следующую страницу
    reset();
  });
}

async function loadNext() {
  const resp = await api("/api/videos?limit=20");
  if (!resp || !resp.ok) return;
  const videos = (await resp.json()).filter((video) => video.id !== videoId);
  document.getElementById("next").append(...videos.map((video) => videoCard(video, true)));
}

loadVideo().then((video) => {
  if (!video) {
    document.getElementById("unavailable").hidden = false;
    return;
  }
  render(video);
  initLikes();
  initChannel(video);
  initSave(video);
  initReport(video);
  initComments();
  loadNext();
});
