const $ = (id) => document.getElementById(id);

// ---------- база знаний ----------
async function loadDocs() {
  const docs = await (await api("/documents")).json();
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
      await api(`/documents/${d.id}`, { method: "DELETE" });
      loadDocs();
    };
    li.append(name, del);
    $("docs").append(li);
  }
}

// ---------- таблицы для аналитики ----------
async function loadDatasets() {
  const tables = await (await api("/datasets")).json();
  $("datasets").innerHTML = "";
  if (!tables.length) $("datasets").innerHTML = '<li class="muted">Нет данных — make load-bank</li>';
  for (const t of tables) {
    const li = document.createElement("li");
    const name = document.createElement("span");
    name.textContent = t.table;
    name.title = `${t.comment ?? ""}\n≈${t.rows.toLocaleString("ru-RU")} строк, ${t.columns} колонок`;
    li.append(name);
    if (t.deletable) {
      const del = document.createElement("button");
      del.textContent = "✕";
      del.title = "Удалить таблицу";
      del.onclick = async () => {
        if (!confirm(`Удалить таблицу «${t.table}»?`)) return;
        await api(`/datasets/${encodeURIComponent(t.table)}`, { method: "DELETE" });
        loadDatasets();
      };
      li.append(del);
    } else {
      const rows = document.createElement("small");
      rows.className = "rows";
      rows.textContent = t.rows >= 1000 ? `${Math.round(t.rows / 1000)}K` : t.rows;
      li.append(rows);
    }
    $("datasets").append(li);
  }
}

const isTable = (name) => /\.(csv|xlsx)$/i.test(name);

// Загрузка идёт через очередь: сервер отвечает 202 + job_id, статус опрашиваем
async function waitForJob(job, onStatus) {
  const STATUS = { queued: "в очереди", processing: "обрабатывается" };
  while (job.status === "queued" || job.status === "processing") {
    onStatus(STATUS[job.status] + (job.attempts > 1 ? ` (попытка ${job.attempts})` : ""));
    await new Promise((r) => setTimeout(r, 1000));
    const res = await api(`/jobs/${job.job_id}`);
    if (!res.ok) return { ...job, status: "failed", error: `статус недоступен (${res.status})` };
    job = await res.json();
  }
  return job;
}

function uploadSummary(name, job) {
  if (job.status === "failed") return `${name}: ошибка — ${job.error}`;
  const r = job.result;
  if (job.kind === "dataset")
    return `${name} → ${r.table}: ${r.rows.toLocaleString("ru-RU")} строк. Спросите о ней в чате!`;
  return r.duplicate ? `${name}: уже загружен` : `${name}: ${r.chunks} чанков`;
}

async function upload(files) {
  const status = $("upload-status");
  for (const file of files) {
    const table = isTable(file.name);
    status.textContent = `Отправляю ${file.name}…`;
    const body = new FormData();
    body.append("file", file);
    const res = await api(table ? "/datasets" : "/documents", { method: "POST", body });
    const data = await res.json();
    if (!res.ok) {
      status.textContent = `${file.name}: ${data.detail}`;
      continue;
    }
    const job = await waitForJob(data, (s) => (status.textContent = `${file.name}: ${s}…`));
    status.textContent = uploadSummary(file.name, job);
    loadDocs();
    loadDatasets();
  }
}

const drop = $("drop");
$("file").onchange = (e) => upload(e.target.files);
drop.ondragover = (e) => { e.preventDefault(); drop.classList.add("over"); };
drop.ondragleave = () => drop.classList.remove("over");
drop.ondrop = (e) => { e.preventDefault(); drop.classList.remove("over"); upload(e.dataTransfer.files); };

// ---------- сессия ----------
// Диалог хранится отдельно для каждого пользователя: чужой диалог сервер всё равно не отдаст
const sessionKey = () => `bankmate.session.${currentUser?.username}`;
let sessionId = null;
const emptyHTML = $("messages").innerHTML;

const ROUTES = {
  rag: { label: "По документам", status: "Ищу в документах…" },
  sql: { label: "Аналитика", status: "Составляю запрос к данным…" },
  tools: { label: "Банковские системы", status: "Обращаюсь к банковским системам…" },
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
  const res = await api(`/sessions/${sessionId}/messages`);
  if (!res.ok) { // диалог истёк или чужой — начинаем новый
    sessionId = null;
    localStorage.removeItem(sessionKey());
    return;
  }
  for (const m of await res.json()) {
    const el = addMessage(m.role, m.content);
    if (m.role === "assistant") {
      if (m.route) setRoute(el, m.route);
      renderToolCalls(el, m.tools);
      renderSources(el, m.sources);
      renderSqlResult(el, m.sql);
    }
  }
  // Действие, которое ждёт подтверждения (страницу перезагрузили до решения)
  const pending = await (await api(`/sessions/${sessionId}/pending`)).json();
  if (pending) {
    addMessage("user", pending.question);
    const el = addMessage("assistant");
    setRoute(el, pending.route);
    el.querySelector(".body").textContent = "Жду подтверждения действия.";
    renderApproval(el, pending, (approved) => resume(approved));
  }
}

async function newChat() {
  if (sessionId) await api(`/sessions/${sessionId}`, { method: "DELETE" });
  sessionId = null;
  localStorage.removeItem(sessionKey());
  $("messages").innerHTML = emptyHTML;
  $("question").focus();
}

async function ask(question) {
  stickToBottom = true; // новый вопрос — всегда возвращаемся к низу ленты
  addMessage("user", question);
  await streamAnswer("/chat/stream", { question, session_id: sessionId }, "Анализирую вопрос…");
}

// Решение по карточке подтверждения: граф продолжается на сервере, ответ — новым сообщением
async function resume(approved) {
  stickToBottom = true;
  $("send").disabled = true;
  try {
    await streamAnswer(
      "/chat/resume/stream",
      { session_id: sessionId, approved },
      approved ? "Выполняю действие…" : "Действие отменено, формулирую ответ…",
    );
  } finally {
    $("send").disabled = false;
  }
}

async function streamAnswer(url, payload, initialStatus) {
  const el = addMessage("assistant");
  const body = el.querySelector(".body");
  body.classList.add("status");
  body.textContent = initialStatus;
  let answer = "", sources = [], sqlResult = null;

  const res = await api(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    el.classList.add("error");
    body.classList.remove("status");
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
        localStorage.setItem(sessionKey(), sessionId);
      } else if (event === "route") {
        setRoute(el, data.route, data.query);
        body.textContent = ROUTES[data.route]?.status ?? "…";
      } else if (event === "sql_query") {
        body.textContent = data.attempt > 1
          ? `Исправляю запрос (попытка ${data.attempt})…`
          : "Выполняю запрос к данным…";
      } else if (event === "sql_error") {
        body.textContent = `Ошибка запроса: ${data.error}`;
      } else if (event === "sql") {
        sqlResult = data;
        body.textContent = `Получено строк: ${data.row_count}. Формулирую вывод…`;
      } else if (event === "tool") {
        renderToolCalls(el, [data]);
        body.textContent = "Формулирую ответ…";
      } else if (event === "approval") {
        body.classList.remove("status");
        body.textContent = "Для этого нужно ваше подтверждение:";
        renderApproval(el, data, (approved) => resume(approved));
      } else if (event === "sources") {
        sources = data;
        body.textContent = `Найдено фрагментов: ${data.length}. Формирую ответ…`;
      } else if (event === "token") {
        if (!answer) body.classList.remove("status");
        answer += data;
        body.textContent = answer;
      } else if (event === "guardrail") {
        const note = document.createElement("div");
        note.className = "guardrail-note";
        note.textContent = `⚠ Исключено фрагментов с подозрительными инструкциями: ${data.blocked}`;
        el.append(note);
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
  renderSqlResult(el, sqlResult);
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

// Вызывается из auth.js после входа
function startApp() {
  // ?session=<id> открывает конкретный диалог (удобно для отладки и демо)
  sessionId = new URLSearchParams(location.search).get("session") ?? localStorage.getItem(sessionKey());
  $("messages").innerHTML = emptyHTML;
  loadDocs();
  loadDatasets();
  loadSession();
}
