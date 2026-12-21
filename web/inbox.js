import { api, start } from "./app.js";
import { hoursText } from "./format.js";

const list = document.getElementById("requests");
const status = document.getElementById("status");

const MESSAGES = {
  APPROVED: "Approved.",
  REJECTED: "Rejected.",
  NOT_FOUND: "That request is no longer waiting on you.",
  NOT_PENDING: "That request was already decided.",
  INVALID_INPUT: "That decision was not accepted.",
};

function say(text) {
  status.textContent = text;
}

function briefing(req) {
  const lines = Array.isArray(req.briefing_lines) ? req.briefing_lines.filter((l) => typeof l === "string") : [];
  if (!lines.length && !req.briefing_protected) return null;
  const box = document.createElement("div");
  box.className = "briefing";
  const heading = document.createElement("h3");
  heading.textContent = "Briefing";
  box.append(heading);
  if (req.briefing_protected) {
    const tag = document.createElement("span");
    tag.className = "briefing-label";
    tag.textContent = "approve per policy";
    box.append(tag);
    return box;
  }
  const ul = document.createElement("ul");
  for (const line of lines) {
    const li = document.createElement("li");
    li.textContent = line;
    ul.append(li);
  }
  box.append(ul);
  return box;
}

function card(config, req) {
  const item = document.createElement("li");
  const title = document.createElement("h2");
  title.textContent = `${req.employee}: ${req.leave_type}`;
  const detail = document.createElement("p");
  detail.textContent = `${req.start} to ${req.end}, ${hoursText(req.hours)}${req.escalated ? " (escalated)" : ""}`;
  const note = document.createElement("p");
  note.textContent = req.note ? `Note: ${req.note}` : "";
  const label = document.createElement("label");
  label.textContent = "Reason (optional) ";
  const reason = document.createElement("input");
  reason.type = "text";
  reason.maxLength = 500;
  label.append(reason);
  const actions = document.createElement("div");
  for (const [decision, text] of [["APPROVE", "Approve"], ["REJECT", "Reject"]]) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = decision === "REJECT" ? "secondary" : "";
    button.textContent = text;
    button.addEventListener("click", () => decide(config, req.request_id, decision, reason.value, actions));
    actions.append(button);
  }
  item.append(title, detail, note);
  const brief = briefing(req);
  if (brief) item.append(brief);
  item.append(label, actions);
  return item;
}

async function decide(config, id, decision, reason, actions) {
  const buttons = actions.querySelectorAll("button");
  const busy = (on) =>
    buttons.forEach((b) => {
      b.disabled = on;
      b.classList.toggle("loading", on);
    });
  busy(true);
  let result;
  try {
    const body = { decision };
    if (reason.trim()) body.reason = reason.trim();
    const response = await api(config, `/inbox/${encodeURIComponent(id)}/decision`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (response.status === 403) {
      list.replaceChildren();
      return say("Only managers and HR can use the inbox.");
    }
    result = await response.json().catch(() => ({}));
  } catch {
    say("The request failed. Try again.");
    busy(false);
    return;
  }
  say(MESSAGES[result.status] ?? result.message ?? "That did not work.");
  await load(config, MESSAGES[result.status] ?? result.message).catch(() => say("Decision sent, but the list could not be reloaded."));
}

// note: the decision text to keep on screen (the reload must not overwrite it).
async function load(config, note) {
  status.classList.add("loading-text");
  let response;
  try {
    response = await api(config, "/inbox");
  } finally {
    status.classList.remove("loading-text");
  }
  if (response.status === 403) {
    list.replaceChildren();
    return say("Only managers and HR can use the inbox.");
  }
  if (!response.ok) return say("Could not load the inbox.");
  const body = await response.json();
  list.replaceChildren(...(body.requests ?? []).map((r) => card(config, r)));
  const empty = !(body.requests ?? []).length;
  const fallback = empty ? "Nothing is waiting for your approval." : "";
  const parts = [note, body.message ?? (note ? "" : fallback)].filter(Boolean);
  if (parts.length) say(parts.join(" "));
}

const config = await start();
if (config) await load(config).catch(() => say("Could not load the inbox."));
