const form = document.querySelector("form");
const message = document.querySelector(".error");

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  message.className = "error";
  message.textContent = "";
  const body = Object.fromEntries(new FormData(form));
  try {
    const resp = await fetch(form.dataset.endpoint, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      message.textContent =
        resp.status === 422
          ? "Логин: 3–30 символов (латиница, цифры, _), пароль: от 8 символов"
          : data.detail || "Ошибка";
      return;
    }
    message.className = "error ok";
    message.textContent = "Вы вошли как " + data.username;
  } catch {
    message.textContent = "Сервер недоступен";
  }
});
