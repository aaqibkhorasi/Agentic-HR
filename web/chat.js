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

function add(who, text) {
  const item = document.createElement("p");
  item.className = `msg ${who}`;
  const label = document.createElement("strong");
  label.textContent = who === "user" ? "You: " : "HR agent: ";
  item.append(label, document.createTextNode(text));
  log.append(item);
  item.scrollIntoView({ block: "end" });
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

// Ask the agent. A reply with a pending_action also gets a Confirm button.
async function ask(config, prompt) {
  const response = await api(config, "/chat", {
    method: "POST",
    headers: { "Content-Type": "application/json", [SESSION_HEADER]: sessionId() },
    body: JSON.stringify({ prompt }),
  });
  const body = await response.json().catch(() => ({}));
  add("agent", body.answer ?? `Sorry, that did not work (${body.error ?? response.status}).`);
  if (body.pending_action) addConfirm(config, body.pending_action);
}

function addConfirm(config, pending) {
  const box = document.createElement("div");
  box.className = "confirm";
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
    send.disabled = true;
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
      send.disabled = false;
    }
  });
  box.append(summary, button, note);
  log.append(box);
  box.scrollIntoView({ block: "end" });
}

const config = await start();
if (config) {
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const prompt = input.value.trim();
    if (!prompt) return;
    add("user", prompt);
    input.value = "";
    send.disabled = true;
    try {
      await ask(config, prompt);
    } catch {
      add("agent", "Sorry, the request failed. Try again.");
    } finally {
      send.disabled = false;
      input.focus();
    }
  });
}
