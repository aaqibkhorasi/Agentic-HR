import { api, start } from "./app.js";
import { randomString } from "./pkce.js";

const SESSION_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id";
const log = document.getElementById("log");
const form = document.getElementById("chat-form");
const input = document.getElementById("prompt");
const send = document.getElementById("send");

function sessionId() {
  let id = sessionStorage.getItem("chat_session");
  if (!id) {
    id = `web-${randomString(24)}`; // the runtime needs at least 33 characters
    sessionStorage.setItem("chat_session", id);
  }
  return id;
}

const SLOW_AFTER_S = 30;
const CITE = /\(\u00a7\s*([^)\s][^)]*?)\s*\)/g;
let counter = 0;

const empty = document.getElementById("empty");

function scrollDown(node) {
  node.scrollIntoView({ block: "end", behavior: "smooth" });
}

function bubble(who) {
  empty?.remove();
  const row = document.createElement("div");
  row.className = `msg ${who}`;
  const body = document.createElement("div");
  body.className = "bubble";
  row.append(body);
  log.append(row);
  scrollDown(row);
  return { row, body };
}

function add(who, text) {
  const made = bubble(who);
  made.body.textContent = text;
  return made;
}

// Toggle one source chip and its quote.
function toggleSource(chip, quote, open) {
  const show = open ?? quote.hidden;
  quote.hidden = !show;
  chip.setAttribute("aria-expanded", String(show));
}

// Answer text with "(\u00a7id)" turned into numbered markers for the matching sources.
function answerNodes(text, sources, chips) {
  const byId = new Map(sources.map((s, i) => [String(s.section).trim(), i]));
  const out = [];
  let last = 0;
  for (const match of text.matchAll(CITE)) {
    const index = byId.get(match[1].trim());
    if (index === undefined) continue; // unmatched: leave the text as it is
    if (match.index > last) out.push(document.createTextNode(text.slice(last, match.index)));
    const marker = document.createElement("a");
    marker.className = "cite";
    marker.href = `#${chips[index].chip.id}`;
    marker.textContent = `[${index + 1}]`;
    marker.setAttribute("aria-label", `Source ${index + 1}`);
    marker.addEventListener("click", (event) => {
      event.preventDefault();
      toggleSource(chips[index].chip, chips[index].quote, true);
      chips[index].chip.focus();
    });
    out.push(marker);
    last = match.index + match[0].length;
  }
  if (last < text.length) out.push(document.createTextNode(text.slice(last)));
  return out;
}

function sourcesRow(sources, chips) {
  const wrap = document.createElement("div");
  wrap.className = "sources";
  const label = document.createElement("span");
  label.className = "sources-label";
  label.textContent = "Sources";
  const chipRow = document.createElement("div");
  chipRow.className = "chips";
  const quotes = document.createElement("div");
  quotes.className = "quotes";
  sources.forEach((source, i) => {
    const id = `src-${++counter}`;
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = "chip";
    chip.id = id;
    chip.setAttribute("aria-expanded", "false");
    chip.setAttribute("aria-controls", `${id}-quote`);
    chip.textContent = `[${i + 1}] ${source.title || source.section}`;
    const quote = document.createElement("blockquote");
    quote.id = `${id}-quote`;
    quote.className = "quote";
    quote.hidden = true;
    quote.textContent = source.quote ?? "";
    chip.addEventListener("click", () => toggleSource(chip, quote));
    chips.push({ chip, quote });
    chipRow.append(chip);
    quotes.append(quote);
  });
  wrap.append(label, chipRow, quotes);
  return wrap;
}

function validSources(value) {
  if (!Array.isArray(value)) return [];
  return value.filter((s) => s && typeof s === "object" && s.section != null);
}

// Fill the agent bubble with the answer, markers and the sources row.
function renderAnswer(body, text, sourceList) {
  const sources = validSources(sourceList);
  const chips = [];
  const row = sources.length ? sourcesRow(sources, chips) : null;
  const paragraph = document.createElement("div");
  paragraph.className = "answer";
  paragraph.append(...answerNodes(text, sources, chips));
  body.replaceChildren(paragraph);
  if (row) body.append(row);
}

// The "working" bubble: animated dots, seconds counter, slower message after 30 s.
function working() {
  const made = bubble("agent");
  made.row.classList.add("working");
  made.body.setAttribute("role", "status");
  const text = document.createElement("span");
  const dots = document.createElement("span");
  dots.className = "dots";
  dots.setAttribute("aria-hidden", "true");
  for (let i = 0; i < 3; i += 1) dots.append(document.createElement("span"));
  const secs = document.createElement("span");
  secs.className = "elapsed";
  made.body.append(text, dots, secs);
  const begun = Date.now();
  const tick = () => {
    const s = Math.floor((Date.now() - begun) / 1000);
    text.textContent = s >= SLOW_AFTER_S ? "Still working \u2014 this is taking longer than usual" : "HR agent is working";
    secs.textContent = `${s}s`;
  };
  tick();
  const timer = setInterval(tick, 1000);
  return {
    body: made.body,
    row: made.row,
    stop() {
      clearInterval(timer);
      made.row.classList.remove("working");
      made.body.removeAttribute("role");
    },
  };
}

function busy(on) {
  send.disabled = on;
  input.disabled = on;
  send.classList.toggle("loading", on);
}

// Stored hours are hundredths of an hour; show hours.
function describe(pending) {
  const lines = [pending.tool.replaceAll("_", " ")];
  for (const [key, value] of Object.entries(pending.action ?? {})) {
    const shown = key === "hours" && Number.isInteger(value) ? value / 100 : value;
    lines.push(`${key.replaceAll("_", " ")}: ${shown}`);
  }
  return lines.join("\n");
}

const BAD_GATEWAY_TRIES = 3;
const BAD_GATEWAY_WAIT_MS = 3000;

// Ask the agent. The working bubble is replaced by the answer or by an error, never left behind.
// A reply with a pending_action also gets a Confirm card.
async function ask(config, prompt) {
  const wait = working();
  let body = {};
  let response;
  try {
    for (let attempt = 1; attempt <= BAD_GATEWAY_TRIES; attempt++) {
      response = await api(config, "/chat", {
        method: "POST",
        headers: { "Content-Type": "application/json", [SESSION_HEADER]: sessionId() },
        body: JSON.stringify({ prompt }),
      });
      // A 502 is the runtime refusing the call before the agent ran (seen right after a
      // deploy), so it is safe to send again. 503 and 504 are not: the turn may have run.
      if (response.status !== 502 || attempt === BAD_GATEWAY_TRIES) break;
      await new Promise((resolve) => setTimeout(resolve, BAD_GATEWAY_WAIT_MS));
    }
    body = await response.json().catch(() => ({}));
  } catch {
    wait.stop();
    wait.row.classList.add("error");
    wait.body.textContent = "Sorry, the request failed. Check your connection and try again.";
    return;
  }
  wait.stop();
  if (response.ok && typeof body.answer === "string") {
    renderAnswer(wait.body, body.answer, body.sources);
  } else {
    wait.row.classList.add("error");
    wait.body.textContent = `Sorry, that did not work (${body.error ?? response.status}).`;
  }
  scrollDown(wait.row);
  if (body.pending_action) addConfirm(config, body.pending_action);
}

function addConfirm(config, pending) {
  const box = document.createElement("div");
  box.className = "confirm card";
  const heading = document.createElement("h2");
  heading.textContent = "Please confirm";
  const summary = document.createElement("p");
  summary.className = "confirm-summary";
  summary.textContent = describe(pending);
  const button = document.createElement("button");
  button.type = "button";
  button.textContent = "Confirm";
  const note = document.createElement("p");
  note.className = "confirm-note";
  button.addEventListener("click", async () => {
    button.disabled = true; // one click, one use
    button.classList.add("loading");
    busy(true);
    try {
      const response = await api(
        config,
        `/actions/${encodeURIComponent(pending.action_id)}/confirm`,
        { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" },
      );
      if (response.status === 404) {
        note.textContent = "This action expired or was already used. Ask again to start over.";
      } else if (!response.ok) {
        note.textContent = "That could not be confirmed. Try again.";
        button.disabled = false;
      } else {
        note.textContent = "Confirmed.";
        add("user", "Confirmed.");
        try {
          await ask(config, "Confirmed.");
        } catch {
          note.textContent = "Confirmed, but the reply failed \u2014 ask again.";
        }
      }
    } catch {
      note.textContent = "The request failed. Try again.";
      button.disabled = false;
    } finally {
      button.classList.remove("loading");
      busy(false);
      input.focus();
    }
  });
  box.append(heading, summary, button, note);
  log.append(box);
  scrollDown(box);
}

async function submit(config, prompt) {
  add("user", prompt);
  input.value = "";
  busy(true);
  try {
    await ask(config, prompt);
  } finally {
    busy(false);
    input.focus();
  }
}

const config = await start();
if (config) {
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    const prompt = input.value.trim();
    if (prompt && !input.disabled) submit(config, prompt);
  });
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      form.requestSubmit();
    }
  });
  for (const button of document.querySelectorAll(".example")) {
    button.addEventListener("click", () => submit(config, button.textContent));
  }
}
