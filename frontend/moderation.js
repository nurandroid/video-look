const PAGE_SIZE = 20;
const list = document.getElementById("list");
const more = document.getElementById("more");
const REASON_TEXT = {
  spam: "Спам или реклама",
  violence: "Насилие или жестокость",
  sexual: "Откровенный контент",
  copyright: "Нарушение авторских прав",
  other: "Другое",
};
const TABS = {
  queue: { button: "tab-queue", empty: "Открытых жалоб нет", actions: [["hide", "Скрыть"], ["dismiss", "Отклонить жалобы"]] },
  hidden: { button: "tab-hidden", empty: "Скрытых видео нет", actions: [["unhide", "Вернуть"]] },
};
let tab = "queue";
let offset = 0;

function reportItem(report) {
  const head = el("p", "comment-head");
  head.append(
    el("span", "comment-author", report.reporter_username),
    el("span", "", REASON_TEXT[report.reason] || report.reason),
    el("span", "meta", timeAgo(report.created_at)),
  );
  const item = el("li");
  item.append(head);
  if (report.details) item.append(el("p", "comment-text", report.details));
  return item;
}

function moderationCard(video) {
  const link = "/watch.html?v=" + Number(video.id);
  const thumb = el("a", "thumb");
  thumb.href = link;
  if (video.thumbnail_url) {
    const img = el("img");
    img.src = video.thumbnail_url;
    img.alt = "";
    thumb.append(img);
  }
  if (video.duration_s) thumb.append(el("span", "duration", formatDuration(video.duration_s)));

  const title = el("a", "name", video.title);
  title.href = link;
  const heading = el("h3", "title");
  heading.append(title);
  const body = el("div", "mod-body");
  body.append(heading, el("p", "meta", video.owner_username));
  if (video.reports.length) {
    body.append(el("p", "meta", "Жалоб: " + video.reports.length));
    const reports = el("ul", "mod-reports");
    reports.append(...video.reports.map(reportItem));
    body.append(reports);
  }

  const card = el("div", "mod-card");
  const error = el("p", "error");
  const actions = el("div", "mod-actions");
  for (const [action, label] of TABS[tab].actions) {
    const button = el("button", "", label);
    button.type = "button";
    button.addEventListener("click", async () => {
      const resp = await api(`/api/moderation/videos/${Number(video.id)}/${action}`, { method: "POST" });
      if (!resp) return;
      if (!resp.ok) {
        error.textContent = "Не получилось: видео уже изменено, обновите страницу";
        return;
      }
      card.remove();
      offset -= 1; // карточка ушла из списка: следующая страница сдвинулась
      if (!list.children.length && more.hidden) showEmpty();
    });
    actions.append(button);
  }
  body.append(actions, error);
  card.append(thumb, body);
  return card;
}

function showEmpty() {
  document.getElementById("empty-text").textContent = TABS[tab].empty;
  document.getElementById("empty").hidden = false;
}

async function loadPage() {
  more.hidden = true;
  const resp = await api(`/api/moderation/${tab}?limit=${PAGE_SIZE}&offset=${offset}`);
  if (!resp) return;
  if (resp.status === 403) {
    document.getElementById("denied").hidden = false;
    return;
  }
  if (!resp.ok) return;
  document.getElementById("page").hidden = false;
  const videos = await resp.json();
  list.append(...videos.map(moderationCard));
  offset += videos.length;
  more.hidden = videos.length < PAGE_SIZE;
  if (!list.children.length) showEmpty();
}

function switchTab(name) {
  tab = name;
  offset = 0;
  list.replaceChildren();
  document.getElementById("empty").hidden = true;
  for (const [key, { button }] of Object.entries(TABS)) {
    const node = document.getElementById(button);
    node.classList.toggle("active", key === name);
    node.setAttribute("aria-selected", String(key === name));
  }
  loadPage();
}

for (const name of Object.keys(TABS)) {
  document.getElementById(TABS[name].button).addEventListener("click", () => switchTab(name));
}
more.addEventListener("click", loadPage);
loadPage();
