const form = document.getElementById("upload-form");
const message = document.getElementById("message");
const progress = document.getElementById("progress");
const submit = form.querySelector("button");
const POLL_MS = 3000;

function show(text, ok = false) {
  message.className = ok ? "error ok" : "error";
  message.textContent = text;
}

function errorText(xhr) {
  let detail = null;
  try {
    detail = JSON.parse(xhr.responseText).detail;
  } catch {}
  if (xhr.status === 413) return "Файл слишком большой";
  if (xhr.status === 415) return "Недопустимый тип файла (mp4, mov, webm, mkv)";
  if (xhr.status === 422) return "Название: 1–100 символов, описание: до 5000";
  return typeof detail === "string" ? detail : "Ошибка загрузки";
}

const FINAL_STATUSES = ["ready", "failed", "hidden"];

async function pollStatus(id) {
  try {
    const resp = await fetch("/api/videos/" + id);
    if (resp.status === 401) {
      location.href = "/login.html";
      return;
    }
    if (resp.status === 404) return;
    if (resp.ok) {
      const { status } = await resp.json();
      show("Статус видео: " + status, true);
      if (status === "ready") {
        const link = document.createElement("a");
        link.href = "/watch.html?v=" + Number(id);
        link.textContent = "Смотреть";
        const mine = document.createElement("a");
        mine.href = "/my.html";
        mine.textContent = "Мои видео";
        message.append(" ", link, " ", mine);
      }
      if (FINAL_STATUSES.includes(status)) return;
    }
  } catch {}
  setTimeout(() => pollStatus(id), POLL_MS);
}

async function init() {
  const me = await fetch("/api/auth/me").catch(() => null);
  if (me && me.status === 401) location.href = "/login.html";
}

form.addEventListener("submit", (event) => {
  event.preventDefault();
  show("");
  submit.disabled = true;
  progress.hidden = false;
  progress.value = 0;
  const xhr = new XMLHttpRequest();
  xhr.open("POST", "/api/videos");
  xhr.upload.onprogress = (e) => {
    if (e.lengthComputable) progress.value = (e.loaded / e.total) * 100;
  };
  xhr.onload = () => {
    if (xhr.status === 401) {
      location.href = "/login.html";
    } else if (xhr.status === 201) {
      const video = JSON.parse(xhr.responseText);
      show("Загружено. Статус видео: " + video.status, true);
      pollStatus(video.id);
    } else {
      show(errorText(xhr));
      submit.disabled = false;
    }
  };
  xhr.onerror = () => {
    show("Сервер недоступен");
    submit.disabled = false;
  };
  xhr.send(new FormData(form));
});

init();
