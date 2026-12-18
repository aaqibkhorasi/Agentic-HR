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
      const response = await api(config, "/chat", {
        method: "POST",
        headers: { "Content-Type": "application/json", [SESSION_HEADER]: sessionId() },
        body: JSON.stringify({ prompt }),
      });
      const body = await response.json().catch(() => ({}));
      add("agent", body.answer ?? `Sorry, that did not work (${body.error ?? response.status}).`);
    } catch {
      add("agent", "Sorry, the request failed. Try again.");
    } finally {
      send.disabled = false;
      input.focus();
    }
  });
}
