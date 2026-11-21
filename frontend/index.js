const PAGE_SIZE = 24;
const feed = document.getElementById("feed");
const more = document.getElementById("more");
let offset = 0;

async function loadPage() {
  more.hidden = true;
  const resp = await fetch(`/api/videos?limit=${PAGE_SIZE}&offset=${offset}`).catch(() => null);
  if (!resp || !resp.ok) return;
  const videos = await resp.json();
  if (offset === 0 && videos.length === 0) {
    document.getElementById("empty").hidden = false;
    return;
  }
  feed.append(...videos.map((video) => videoCard(video)));
  offset += videos.length;
  more.hidden = videos.length < PAGE_SIZE;
}

more.addEventListener("click", loadPage);
loadPage();
