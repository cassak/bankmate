// Банковские системы (MCP): журнал вызовов инструментов и карточка подтверждения действия.

const TOOL_LABELS = {
  get_client_profile: "Профиль клиента",
  get_account_transactions: "Операции по счёту",
  get_loan_status: "Статус кредита",
  list_tickets: "Тикеты",
  create_ticket: "Создание тикета",
  block_card: "Блокировка карты",
  connect: "Подключение к банковским системам",
};
const ARG_LABELS = {
  client_id: "Клиент", account_id: "Счёт", card_id: "Карта", subject: "Тема",
  description: "Описание", priority: "Приоритет", reason: "Причина", limit: "Записей",
  date_from: "С", date_to: "По",
};
const STATUS = {
  done: ["✓", "выполнено"], error: ["!", "ошибка"], rejected: ["✕", "отклонено сотрудником"],
};

function toolArgs(args) {
  return Object.entries(args ?? {})
    .filter(([, v]) => v !== null && v !== undefined && v !== "")
    .map(([k, v]) => `${ARG_LABELS[k] ?? k}: ${v}`)
    .join(" · ");
}

// Список вызовов под ответом; результат каждого — в раскрывающемся JSON
function renderToolCalls(el, calls) {
  if (!calls?.length) return;
  let box = el.querySelector(".tools");
  if (!box) {
    box = document.createElement("div");
    box.className = "tools";
    el.querySelector(".body").before(box);
  }
  for (const c of calls) {
    const [icon, text] = STATUS[c.status] ?? ["•", c.status];
    const item = document.createElement("details");
    item.className = `tool tool-${c.status}`;
    const summary = document.createElement("summary");
    summary.innerHTML = `<span class="tool-icon"></span><b></b><span class="tool-args"></span>`;
    summary.querySelector(".tool-icon").textContent = icon;
    summary.querySelector("b").textContent = TOOL_LABELS[c.name] ?? c.name;
    summary.querySelector(".tool-args").textContent = toolArgs(c.args);
    summary.title = `MCP: ${c.name} — ${text}`;
    item.append(summary);
    const detail = c.result ?? c.error;
    if (detail !== undefined) {
      const pre = document.createElement("pre");
      pre.textContent = typeof detail === "string" ? detail : JSON.stringify(detail, null, 2);
      item.append(pre);
    } else {
      item.classList.add("no-detail");
    }
    box.append(item);
  }
}

// Карточка «нужно подтверждение»: onDecision(approved) продолжает граф на сервере
function renderApproval(el, pending, onDecision) {
  const card = document.createElement("div");
  card.className = `approval${pending.destructive ? " destructive" : ""}`;
  card.innerHTML = `
    <div class="approval-title"></div>
    <div class="approval-action"></div>
    <dl></dl>
    <div class="approval-buttons">
      <button class="approve"></button>
      <button class="reject">Отклонить</button>
    </div>`;
  card.querySelector(".approval-title").textContent = pending.destructive
    ? "⚠ Необратимое действие — нужно подтверждение"
    : "Нужно подтверждение действия";
  card.querySelector(".approval-action").textContent =
    `${TOOL_LABELS[pending.tool] ?? pending.tool} (MCP: ${pending.tool})`;
  const dl = card.querySelector("dl");
  for (const [k, v] of Object.entries(pending.args ?? {})) {
    if (v === null || v === undefined || v === "") continue;
    const dt = document.createElement("dt");
    dt.textContent = ARG_LABELS[k] ?? k;
    const dd = document.createElement("dd");
    dd.textContent = v;
    dl.append(dt, dd);
  }
  const approve = card.querySelector(".approve");
  approve.textContent = pending.destructive ? "Подтвердить" : "Выполнить";
  // Подтвердить может только нужная роль (сервер всё равно проверит); отклонить — любой
  if (pending.required_role && !hasRole(pending.required_role)) {
    approve.disabled = true;
    const note = document.createElement("div");
    note.className = "approval-note";
    note.textContent = `Подтвердить может ${pending.required_role_name} или выше. Вы можете отклонить.`;
    card.querySelector(".approval-buttons").before(note);
  }
  const decide = (approved) => {
    card.querySelectorAll("button").forEach((b) => (b.disabled = true));
    card.classList.add(approved ? "approved" : "rejected");
    card.querySelector(".approval-buttons").textContent = approved
      ? "✓ Подтверждено сотрудником"
      : "✕ Отклонено сотрудником";
    onDecision(approved);
  };
  approve.onclick = () => decide(true);
  card.querySelector(".reject").onclick = () => decide(false);
  el.append(card);
  return card;
}
