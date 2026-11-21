const PAGE_SIZE = 20;
const query = (new URLSearchParams(location.search).get("search_query") || "").trim();
const results = document.getElementById("results");
const more = document.getElementById("more");
let offset = 0;

async function loadPage() {
  more.hidden = true;
  const params = new URLSearchParams({ q: query, limit: PAGE_SIZE, offset });
  const resp = await fetch(`/api/videos?${params}`).catch(() => null);
  if (!resp || !resp.ok) return;
  const videos = await resp.json();
  if (offset === 0 && videos.length === 0) {
    document.getElementById("empty").hidden = false;
    return;
  }
  results.append(...videos.map((video) => videoCard(video, true)));
  offset += videos.length;
  more.hidden = videos.length < PAGE_SIZE;
}

if (query) document.title = query + " — video-look";
more.addEventListener("click", loadPage);
loadPage();
