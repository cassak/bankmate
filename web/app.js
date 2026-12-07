const $ = (id) => document.getElementById(id);

// ---------- база знаний ----------
async function loadDocs() {
  const docs = await (await fetch("/documents")).json();
  $("docs").innerHTML = "";
  if (!docs.length) $("docs").innerHTML = '<li class="muted">Пока пусто</li>';
  for (const d of docs) {
    const li = document.createElement("li");
    const name = document.createElement("span");
    name.textContent = d.filename;
    name.title = `${d.filename} — ${d.chunks} чанков${d.pages ? ", " + d.pages + " стр." : ""}`;
    const del = document.createElement("button");
    del.textContent = "✕";
    del.title = "Удалить";
    del.onclick = async () => {
      if (!confirm(`Удалить «${d.filename}»?`)) return;
      await fetch(`/documents/${d.id}`, { method: "DELETE" });
      loadDocs();
    };
    li.append(name, del);
    $("docs").append(li);
  }
}

async function upload(files) {
  for (const file of files) {
    $("upload-status").textContent = `Индексирую ${file.name}…`;
    const body = new FormData();
    body.append("file", file);
    const res = await fetch("/documents", { method: "POST", body });
    const data = await res.json();
    $("upload-status").textContent = res.ok
      ? (data.duplicate ? `${file.name}: уже загружен` : `${file.name}: ${data.chunks} чанков`)
      : `${file.name}: ${data.detail}`;
  }
  loadDocs();
}

const drop = $("drop");
$("file").onchange = (e) => upload(e.target.files);
drop.ondragover = (e) => { e.preventDefault(); drop.classList.add("over"); };
drop.ondragleave = () => drop.classList.remove("over");
drop.ondrop = (e) => { e.preventDefault(); drop.classList.remove("over"); upload(e.dataTransfer.files); };

// ---------- чат ------// ---------- сессия ----------
const SESSION_KEY = "bankmate.session";
// ?session=<id> открывает конкретный диалог (удобно для отладки и демо)
let sessionId = new URLSearchParams(location.search).get("session") ?? localStorage.getItem(SESSION_KEY);
const emptyHTML = $("messages").innerHTML;

const ROUTES = {
  rag: { label: "По документам", status: "Ищу в документах…" },
  chat: { label: "Диалог", status: "Думаю…" },
  unsupported: { label: "Язык не поддерживается", status: "…" },
};

// ---------- автопрокрутка ----------
// Любое изменение ленты (токены, статусы, бейдж маршрута, источники, перегенерация)
// прокручивает её вниз — если пользователь сам не ушёл наверх перечитать ответ.
const feed = $("messages");
let stickToBottom = true;

function scrollToBottom() {
  feed.scrollTop = feed.scrollHeight;
}
feed.addEventListener("scroll", () => {
  stickToBottom = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 60;
});
new MutationObserver(() => {
  if (stickToBottom) scrollToBottom();
}).observe(feed, {
  childList: true, subtree: true, characterData: true,
  attributes: true, attributeFilter: ["open"], // раскрытие «Источники»
});
// Высота меняется и без мутаций: перенос строк при ресайзе окна
new ResizeObserver(() => {
  if (stickToBottom) scrollToBottom();
}).observe(feed);

// ---------- чат ----------
function addMessage(role, text = "") {
  $("empty")?.remove();
  const el = document.createElement("div");
  el.className = `msg ${role}`;
  const body = document.createElement("div");
  body.className = "body";
  body.textContent = text;
  el.append(body);
  feed.append(el);
  return el;
}

function setRoute(el, route, query) {
  const info = ROUTES[route] ?? { label: route };
  let badge = el.querySelector(".route");
  if (!badge) {
    badge = document.createElement("div");
    el.prepend(badge);
  }
  badge.className = `route route-${route}`;
  badge.textContent = info.label;
  if (query) badge.title = `Поисковый запрос: ${query}`;
}

function renderSources(el, sources) {
  if (!sources?.length) return;
  const box = document.createElement("details");
  box.className = "sources";
  box.innerHTML = `<summary>Источники (${sources.length})</summary><ol></ol>`;
  for (const s of sources) {
    const li = document.createElement("li");
    li.textContent = `${s.filename}${s.page ? ", стр. " + s.page : ""}`;
    const q = document.createElement("q");
    q.textContent = s.snippet;
    li.append(q);
    box.querySelector("ol").append(li);
  }
  el.append(box);
}

async function loadSession() {
  if (!sessionId) return;
  const res = await fetch(`/sessions/${sessionId}/messages`);
  if (!res.ok) return;
  for (const m of await res.json()) {
    const el = addMessage(m.role, m.content);
    if (m.role === "assistant") {
      if (m.route) setRoute(el, m.route);
      renderSources(el, m.sources);
    }
  }
}

async function newChat() {
  if (sessionId) await fetch(`/sessions/${sessionId}`, { method: "DELETE" });
  sessionId = null;
  localStorage.removeItem(SESSION_KEY);
  $("messages").innerHTML = emptyHTML;
  $("question").focus();
}

async function ask(question) {
  stickToBottom = true; // новый вопрос — всегда возвращаемся к низу ленты
  addMessage("user", question);
  const el = addMessage("assistant");
  const body = el.querySelector(".body");
  body.classList.add("status");
  body.textContent = "Анализирую вопрос…";
  let answer = "", sources = [];

  const res = await fetch("/chat/stream", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ question, session_id: sessionId }),
  });
  if (!res.ok) {
    el.classList.add("error");
    body.textContent = `Ошибка ${res.status}: ${await res.text()}`;
    return;
  }

  const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
  let buf = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += value;
    let i;
    while ((i = buf.indexOf("\n\n")) >= 0) {
      const raw = buf.slice(0, i);
      buf = buf.slice(i + 2);
      const event = raw.match(/^event: (.*)$/m)?.[1];
      const data = JSON.parse(raw.match(/^data: (.*)$/m)?.[1] ?? "null");
      if (event === "session") {
        sessionId = data.session_id;
        localStorage.setItem(SESSION_KEY, sessionId);
      } else if (event === "route") {
        setRoute(el, data.route, data.query);
        body.textContent = ROUTES[data.route]?.status ?? "…";
      } else if (event === "sources") {
        sources = data;
        body.textContent = `Найдено фрагментов: ${data.length}. Формирую ответ…`;
      } else if (event === "token") {
        if (!answer) body.classList.remove("status");
        answer += data;
        body.textContent = answer;
      } else if (event === "reset") {
        answer = "";
        body.classList.add("status");
        body.textContent = "Уточняю формулировку ответа…";
      } else if (event === "error") {
        el.classList.add("error");
        body.classList.remove("status");
        body.textContent = answer + `\n\nОшибка: ${data}`;
      }
    }
  }
  renderSources(el, sources);
}

$("ask").onsubmit = async (e) => {
  e.preventDefault();
  const q = $("question").value.trim();
  if (!q) return;
  $("question").value = "";
  $("send").disabled = true;
  try { await ask(q); } finally { $("send").disabled = false; $("question").focus(); }
};
$("question").onkeydown = (e) => {
  if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); $("ask").requestSubmit(); }
};
$("new-chat").onclick = newChat;

loadDocs();
loadSession();
