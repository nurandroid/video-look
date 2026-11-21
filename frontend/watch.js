const videoId = Number(new URLSearchParams(location.search).get("v"));
const COMMENTS_PAGE = 20;
const likeButton = document.getElementById("like");
const commentList = document.getElementById("comment-list");
const commentsMore = document.getElementById("comments-more");
let commentsOffset = 0;

async function loadVideo() {
  if (!Number.isInteger(videoId) || videoId <= 0) return null;
  const resp = await api("/api/videos/" + videoId);
  if (!resp || !resp.ok) return null;
  const video = await resp.json();
  return video.status === "ready" ? video : null;
}

function render(video) {
  document.title = video.title + " — video-look";
  const player = document.getElementById("player");
  player.src = video.stream_url;
  if (video.thumbnail_url) player.poster = video.thumbnail_url;
  document.getElementById("title").textContent = video.title;
  document.getElementById("owner").append(avatar(video.owner_username), el("span", "", video.owner_username));
  document.getElementById("date").textContent = new Date(video.created_at).toLocaleDateString("ru", {
    day: "numeric",
    month: "short",
    year: "numeric",
  });
  const text = document.getElementById("text");
  text.textContent = video.description;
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
  initComments();
  loadNext();
});
