const videoId = Number(new URLSearchParams(location.search).get("v"));

async function loadVideo() {
  if (!Number.isInteger(videoId) || videoId <= 0) return null;
  const resp = await fetch("/api/videos/" + videoId).catch(() => null);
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

async function loadNext() {
  const resp = await fetch("/api/videos?limit=20").catch(() => null);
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
  loadNext();
});
