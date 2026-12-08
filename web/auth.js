// Вход сотрудника: JWT в localStorage, заголовок Authorization во всех запросах к API.
const TOKEN_KEY = "bankmate.token";
let currentUser = null;
const ROLE_ORDER = ["analyst", "operator", "supervisor"];

function hasRole(minimum) {
  return currentUser && ROLE_ORDER.indexOf(currentUser.role) >= ROLE_ORDER.indexOf(minimum);
}

class AuthError extends Error {}

// fetch с токеном; 401 — сессия истекла: показываем вход
async function api(url, options = {}) {
  const token = localStorage.getItem(TOKEN_KEY);
  const headers = { ...(options.headers ?? {}) };
  if (token) headers.Authorization = `Bearer ${token}`;
  const res = await fetch(url, { ...options, headers });
  if (res.status === 401) {
    logout("Сессия истекла, войдите заново");
    throw new AuthError("unauthorized");
  }
  return res;
}

function showLogin(message = "") {
  document.body.classList.add("logged-out");
  document.getElementById("login-error").textContent = message;
  document.getElementById("login-username").focus();
}

function logout(message = "") {
  localStorage.removeItem(TOKEN_KEY);
  currentUser = null;
  showLogin(message);
}

function renderUser() {
  document.getElementById("user-name").textContent = currentUser.name || currentUser.username;
  document.getElementById("user-role").textContent = currentUser.role_name;
  document.body.dataset.role = currentUser.role; // CSS прячет загрузку у аналитика
}

document.getElementById("login").onsubmit = async (e) => {
  e.preventDefault();
  const username = document.getElementById("login-username").value.trim();
  const password = document.getElementById("login-password").value;
  const res = await fetch("/auth/login", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ username, password }),
  });
  const data = await res.json();
  if (!res.ok) {
    document.getElementById("login-error").textContent = data.detail ?? "Ошибка входа";
    return;
  }
  localStorage.setItem(TOKEN_KEY, data.access_token);
  document.getElementById("login-password").value = "";
  currentUser = data.user;
  enter();
};

// Выход: сервер отзывает токен (даже скопированный токен перестаёт работать)
document.getElementById("logout").onclick = async () => {
  try {
    await api("/auth/logout", { method: "POST" });
  } catch {
    // сервер недоступен или токен уже истёк — всё равно выходим локально
  }
  logout();
};

function enter() {
  document.body.classList.remove("logged-out");
  renderUser();
  startApp(); // app.js
}

// При загрузке страницы: есть действующий токен — сразу в чат
(async () => {
  if (!localStorage.getItem(TOKEN_KEY)) return showLogin();
  try {
    const res = await api("/auth/me");
    currentUser = await res.json();
    enter();
  } catch (e) {
    if (!(e instanceof AuthError)) showLogin("Сервер недоступен");
  }
})();
