import { api, start } from "./app.js";
import { hoursText } from "./format.js";

const status = document.getElementById("status");
const LEAVE_TYPES = ["VACATION", "SICK", "PERSONAL"];
const NOT_HR = "This page is for HR.";
const POLL_MS = 5000;
const POLL_LIMIT_MS = 5 * 60 * 1000;

function say(text) {
  status.textContent = text;
}

function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = String(text);
  if (className) node.className = className;
  return node;
}

function table(headers, rows) {
  const t = el("table");
  const head = el("tr");
  for (const h of headers) head.append(el("th", h));
  t.append(head);
  for (const row of rows) {
    const tr = el("tr");
    for (const cell of row) {
      const td = el("td");
      if (cell instanceof Node) td.append(cell);
      else td.textContent = cell ?? "";
      tr.append(td);
    }
    t.append(tr);
  }
  return t;
}

function pretty(value) {
  return el("pre", JSON.stringify(value ?? null, null, 2));
}

async function readJson(response) {
  return response.json().catch(() => ({}));
}

// Returns the parsed body, or null after showing why not (403 shows the HR notice).
async function get(config, path, failure) {
  let response;
  try {
    response = await api(config, path);
  } catch {
    say(failure);
    return null;
  }
  const body = await readJson(response);
  if (response.status === 403) {
    for (const panel of document.querySelectorAll(".panel")) panel.replaceChildren();
    say(NOT_HR);
    return null;
  }
  if (!response.ok) {
    say(body.message ?? failure);
    return null;
  }
  return body;
}

// A request keeps its idempotency key until it succeeds or its values change, so a retry after
// a lost reply is the same request to the server instead of a second one.
function retryKey() {
  let sent = null;
  return {
    forValues(values) {
      const signature = JSON.stringify(values);
      if (!sent || sent.signature !== signature) sent = { signature, key: crypto.randomUUID() };
      return sent.key;
    },
    done() {
      sent = null;
    },
  };
}

// Employees ---------------------------------------------------------------------------------

function adjustForm(config, employee, reload) {
  const form = el("form", null, "adjust");
  const type = el("select");
  type.setAttribute("aria-label", "Leave type");
  for (const t of LEAVE_TYPES) type.append(Object.assign(el("option", t), { value: t }));
  const hours = el("input");
  hours.type = "text";
  hours.inputMode = "decimal";
  hours.placeholder = "hours, e.g. -8 or 4.5";
  hours.size = 12;
  hours.setAttribute("aria-label", "Hours (negative removes)");
  const reason = el("input");
  reason.type = "text";
  reason.maxLength = 300;
  reason.placeholder = "reason (10-300 characters)";
  reason.setAttribute("aria-label", "Reason");
  const counter = el("span", "0/300", "counter");
  const submit = el("button", "Adjust");
  submit.type = "submit";
  const note = el("span");
  const retry = retryKey();
  reason.addEventListener("input", () => {
    counter.textContent = `${reason.value.trim().length}/300`;
  });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const text = reason.value.trim();
    if (text.length < 10 || text.length > 300) {
      note.textContent = "The reason must be 10 to 300 characters.";
      return;
    }
    submit.disabled = true;
    submit.classList.add("loading");
    note.textContent = "";
    try {
      const values = { leave_type: type.value, hours: hours.value.trim(), reason: text };
      const response = await api(config, `/admin/balances/${encodeURIComponent(employee.employee_id)}/adjust`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ...values, idempotency_key: retry.forValues(values) }),
      });
      const body = await readJson(response);
      // A 403 is "not HR" only when the server says so; SELF_ADJUST is shown next to the form.
      if (response.status === 403 && body.status !== "SELF_ADJUST") return say(NOT_HR);
      if (!response.ok) {
        note.textContent = body.message ?? "That adjustment was not accepted.";
        return;
      }
      retry.done();
      say(`Adjusted ${employee.name || employee.employee_id}: ${type.value} now ${hoursText(body.available_hours)}.`);
      await reload();
    } catch {
      note.textContent = "The request failed. Try again.";
    } finally {
      submit.disabled = false;
      submit.classList.remove("loading");
    }
  });
  form.append(type, hours, reason, counter, submit, note);
  return form;
}

// What stays the same when the list reloads after an adjustment: the search and open rows.
const employeeView = { query: "", open: new Set() };

function balanceOf(emp, leaveType) {
  return (emp.balances ?? []).find((b) => b.leave_type === leaveType);
}

function matches(emp, query) {
  if (!query) return true;
  const haystack = `${emp.name ?? ""} ${emp.employee_id ?? ""} ${emp.department ?? ""}`;
  return haystack.toLowerCase().includes(query);
}

function detailRow(config, emp, reload, columns) {
  const tr = el("tr", null, "detail");
  const td = el("td");
  td.colSpan = columns;
  const rows = (emp.balances ?? []).map((b) => [
    b.leave_type,
    hoursText(b.available_hours),
    hoursText(b.pending_hours),
    hoursText(b.used_hours),
  ]);
  td.append(
    el("p", `Manager: ${emp.manager_id ?? "none"}`),
    table(["Leave type", "Available", "Pending", "Used"], rows),
    adjustForm(config, emp, reload),
  );
  tr.append(td);
  return tr;
}

function employeeRows(config, employees, reload) {
  const columns = 4 + LEAVE_TYPES.length;
  const rows = [];
  for (const emp of employees) {
    const open = employeeView.open.has(emp.employee_id);
    const tr = el("tr", null, open ? "employee open" : "employee");
    const toggle = el("button", emp.name || emp.employee_id, "link");
    toggle.type = "button";
    toggle.setAttribute("aria-expanded", String(open));
    const name = el("td");
    name.append(toggle);
    tr.append(name, el("td", emp.employee_id), el("td", emp.department ?? ""), el("td", emp.role ?? ""));
    for (const t of LEAVE_TYPES) {
      const b = balanceOf(emp, t);
      tr.append(el("td", b ? hoursText(b.available_hours) : "-", "num"));
    }
    tr.addEventListener("click", () => {
      if (employeeView.open.has(emp.employee_id)) employeeView.open.delete(emp.employee_id);
      else employeeView.open.add(emp.employee_id);
      const nowOpen = employeeView.open.has(emp.employee_id);
      tr.className = nowOpen ? "employee open" : "employee";
      toggle.setAttribute("aria-expanded", String(nowOpen));
      const next = tr.nextElementSibling;
      if (nowOpen) tr.after(detailRow(config, emp, reload, columns));
      else if (next && next.classList.contains("detail")) next.remove();
    });
    rows.push(tr);
    if (open) rows.push(detailRow(config, emp, reload, columns));
  }
  return rows;
}

async function loadEmployees(config) {
  const panel = document.getElementById("tab-employees");
  const body = await get(config, "/admin/employees", "Could not load employees.");
  if (!body) return;
  const reload = () => loadEmployees(config);
  const employees = body.employees ?? [];
  if (!employees.length) return panel.replaceChildren(el("p", "No employees."));

  const search = el("input", null, "search");
  search.type = "search";
  search.value = employeeView.query;
  search.placeholder = "Search name, id or department";
  search.setAttribute("aria-label", "Search employees");
  const count = el("p", null, "count");
  count.setAttribute("aria-live", "polite");
  const grid = el("table", null, "employees");
  const head = el("tr");
  const leaveHeads = LEAVE_TYPES.map((x) => `${x[0]}${x.slice(1).toLowerCase()} (h)`);
  for (const h of ["Name", "Id", "Department", "Role", ...leaveHeads]) head.append(el("th", h));
  const thead = el("thead");
  thead.append(head);
  const tbody = el("tbody");
  grid.append(thead, tbody);

  const draw = () => {
    employeeView.query = search.value.trim().toLowerCase();
    const shown = employees.filter((emp) => matches(emp, employeeView.query));
    tbody.replaceChildren(...employeeRows(config, shown, reload));
    count.textContent = shown.length ? `${shown.length} of ${employees.length} employees` : "No employees match.";
  };
  search.addEventListener("input", draw);
  draw();
  panel.replaceChildren(search, count, grid);
}

// Tickets -----------------------------------------------------------------------------------

async function loadTickets(config) {
  const panel = document.getElementById("tab-tickets");
  const body = await get(config, "/admin/tickets", "Could not load tickets.");
  if (!body) return;
  const tickets = body.tickets ?? [];
  if (!tickets.length) return panel.replaceChildren(el("p", "No open tickets."));
  panel.replaceChildren(
    table(
      ["Ticket", "Employee", "Topic", "Created", "Status"],
      tickets.map((t) => [t.ticket_id, t.employee_id, t.topic, t.created_at, t.status]),
    ),
  );
}

// Traces ------------------------------------------------------------------------------------

function today() {
  return new Date().toISOString().slice(0, 10);
}

function callCard(call) {
  const box = el("div", null, "call");
  box.append(el("h3", `${call.tool}: ${call.status ?? "no status"}`), el("p", call.created_at));
  box.append(el("h4", "Inputs"), pretty(call.inputs), el("h4", "Result"), pretty(call.result));
  if (Array.isArray(call.sections)) {
    box.append(el("h4", "Cited sections"), pretty(call.sections));
  }
  return box;
}

async function showTrace(config, sessionId, date, out) {
  const body = await get(config, `/admin/sessions/${encodeURIComponent(sessionId)}?date=${encodeURIComponent(date)}`, "Could not load the trace.");
  if (!body) return;
  out.replaceChildren(
    el("h2", `Session ${body.session_id}`),
    el("p", `${body.actor_id} (${body.role}), ${body.date}`),
    el("p", body.note ?? ""),
    ...(body.calls ?? []).map(callCard),
  );
}

async function loadSessions(config, date, list, trace) {
  trace.replaceChildren();
  const body = await get(config, `/admin/sessions?date=${encodeURIComponent(date)}`, "Could not load sessions.");
  if (!body) return;
  const sessions = body.sessions ?? [];
  if (!sessions.length) return list.replaceChildren(el("p", `No sessions on ${body.date ?? date}.`));
  list.replaceChildren(
    table(
      ["Session", "Actor", "Role", "First", "Last", "Calls"],
      sessions.map((s) => {
        const open = el("button", s.session_id);
        open.type = "button";
        open.addEventListener("click", () => showTrace(config, s.session_id, body.date ?? date, trace));
        return [open, s.actor_id, s.role, s.first_at, s.last_at, s.tool_count];
      }),
    ),
  );
}

function setupTraces(config) {
  const panel = document.getElementById("tab-traces");
  const label = el("label", "Date ");
  const date = el("input");
  date.type = "date";
  date.value = today();
  label.append(date);
  const list = el("div");
  const trace = el("div");
  date.addEventListener("change", () => date.value && loadSessions(config, date.value, list, trace));
  panel.append(label, list, trace);
  return () => loadSessions(config, date.value || today(), list, trace);
}

// Policy ------------------------------------------------------------------------------------

function shown(value) {
  return typeof value === "object" && value !== null ? JSON.stringify(value) : value;
}

function renderPolicy(out, body) {
  const nodes = [];
  const run = body.latest_execution ?? body.execution ?? null;
  if (run && typeof run === "object") {
    nodes.push(el("h3", "Latest re-index"));
    nodes.push(table(["Field", "Value"], Object.entries(run).map(([k, v]) => [k, shown(v)])));
  } else {
    nodes.push(el("p", "No re-index has run yet."));
  }
  const docs = Array.isArray(body.documents) ? body.documents : [];
  nodes.push(el("h3", "Indexed documents"));
  if (docs.length) {
    const keys = [...new Set(docs.flatMap((d) => Object.keys(d)))];
    nodes.push(table(keys, docs.map((d) => keys.map((k) => shown(d[k])))));
  } else {
    nodes.push(el("p", "No documents."));
  }
  out.replaceChildren(...nodes);
  return run && typeof run === "object" ? String(run.status ?? "") : "";
}

function setupPolicy(config) {
  const panel = document.getElementById("tab-policy");
  const label = el("label", "Handbook (Markdown) ");
  const file = el("input");
  file.type = "file";
  file.accept = ".md,text/markdown,text/plain";
  label.append(file);
  const text = el("textarea");
  text.id = "policy-text";
  text.setAttribute("aria-label", "Handbook Markdown");
  const upload = el("button", "Upload and re-index");
  upload.type = "button";
  const out = el("div");
  panel.append(label, text, upload, out);
  const retry = retryKey();
  let timer = null;
  let generation = 0;

  let watching = null; // the run the last upload started

  async function refresh() {
    const query = watching ? `?execution=${encodeURIComponent(watching)}` : "";
    const body = await get(config, `/admin/policy${query}`, "Could not load the policy status.");
    return body ? renderPolicy(out, body) : null;
  }

  function poll() {
    clearTimeout(timer);
    const mine = ++generation;
    const deadline = Date.now() + POLL_LIMIT_MS;
    const tick = async () => {
      if (mine !== generation) return;
      const state = await refresh();
      if (mine !== generation) return;
      if (state === "RUNNING" || state === "") {
        if (Date.now() < deadline) timer = setTimeout(tick, POLL_MS);
        else say("Still running after 5 minutes. Reload this tab later to check.");
      } else {
        say(`Re-index ${state}.`);
      }
    };
    timer = setTimeout(tick, POLL_MS);
  }

  file.addEventListener("change", async () => {
    const chosen = file.files[0];
    if (chosen) text.value = await chosen.text();
  });

  upload.addEventListener("click", async () => {
    if (!text.value.trim()) return say("Add the handbook text first.");
    upload.disabled = true;
    upload.classList.add("loading");
    try {
      const response = await api(config, "/admin/policy", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ markdown: text.value, idempotency_key: retry.forValues(text.value) }),
      });
      const body = await readJson(response);
      if (response.status === 403) return say(NOT_HR);
      if (!response.ok) return say(body.message ?? "The upload was not accepted.");
      retry.done();
      watching = body.execution_name ?? null;
      const extra = Object.entries(body).filter(([k]) => k !== "message").map(([k, v]) => `${k}: ${shown(v)}`);
      say(["Uploaded. Re-indexing started.", body.message, ...extra].filter(Boolean).join(" "));
      await refresh();
      poll();
    } catch {
      say("The upload failed. Try again.");
    } finally {
      upload.disabled = false;
      upload.classList.remove("loading");
    }
  });
  return refresh;
}

// Tabs --------------------------------------------------------------------------------------

const config = await start();
if (config) {
  const loaders = {
    employees: () => loadEmployees(config),
    tickets: () => loadTickets(config),
    traces: setupTraces(config),
    policy: setupPolicy(config),
  };
  const buttons = document.querySelectorAll("#tabs button");
  async function show(name) {
    say("");
    for (const b of buttons) b.setAttribute("aria-pressed", String(b.dataset.tab === name));
    for (const panel of document.querySelectorAll(".panel")) panel.hidden = panel.id !== `tab-${name}`;
    await loaders[name]().catch(() => say("Could not load this tab."));
  }
  for (const b of buttons) b.addEventListener("click", () => show(b.dataset.tab));
  await show("employees");
}
