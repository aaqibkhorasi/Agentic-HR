import { challengeFor, newVerifier, randomString } from "./pkce.js";

const KEYS = {
  access: "access_token",
  verifier: "pkce_verifier",
  state: "oauth_state",
  expires: "token_expires_at",
};

let configPromise;

export function loadConfig() {
  configPromise ??= fetch("config.json", { cache: "no-store" }).then((r) => {
    if (!r.ok) throw new Error("config.json is missing");
    return r.json();
  });
  return configPromise;
}

function clearTokens() {
  for (const key of Object.values(KEYS)) sessionStorage.removeItem(key);
}

export function decodePayload(token) {
  try {
    const part = token.split(".")[1].replace(/-/g, "+").replace(/_/g, "/");
    const json = new TextDecoder().decode(Uint8Array.from(atob(part), (c) => c.charCodeAt(0)));
    return JSON.parse(json);
  } catch {
    return {};
  }
}

async function signIn(config) {
  const verifier = newVerifier();
  const state = randomString(16);
  sessionStorage.setItem(KEYS.verifier, verifier);
  sessionStorage.setItem(KEYS.state, state);
  const query = new URLSearchParams({
    response_type: "code",
    client_id: config.client_id,
    redirect_uri: config.redirect_uri,
    scope: "openid email profile",
    state,
    code_challenge_method: "S256",
    code_challenge: await challengeFor(verifier),
  });
  window.location.assign(`https://${config.cognito_domain}/oauth2/authorize?${query}`);
}

async function exchangeCode(config, params) {
  const verifier = sessionStorage.getItem(KEYS.verifier);
  const state = sessionStorage.getItem(KEYS.state);
  sessionStorage.removeItem(KEYS.verifier);
  sessionStorage.removeItem(KEYS.state);
  if (!verifier || !state || params.get("state") !== state) throw new Error("Sign-in was not valid.");
  const response = await fetch(`https://${config.cognito_domain}/oauth2/token`, {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({
      grant_type: "authorization_code",
      client_id: config.client_id,
      code: params.get("code"),
      redirect_uri: config.redirect_uri,
      code_verifier: verifier,
    }),
  });
  if (!response.ok) throw new Error("Sign-in failed.");
  const tokens = await response.json();
  sessionStorage.setItem(KEYS.access, tokens.access_token);
  sessionStorage.setItem(KEYS.expires, String(Date.now() + (tokens.expires_in ?? 3600) * 1000));
}

// Returns the config once signed in. Redirects to the hosted page otherwise.
export async function start() {
  const config = await loadConfig();
  const params = new URLSearchParams(window.location.search);
  if (params.has("code")) {
    await exchangeCode(config, params);
    window.history.replaceState({}, "", window.location.pathname);
  }
  const expires = Number(sessionStorage.getItem(KEYS.expires) ?? 0);
  if (!sessionStorage.getItem(KEYS.access) || Date.now() >= expires - 30000) {
    clearTokens();
    await signIn(config);
    return null;
  }
  const role = decodePayload(sessionStorage.getItem(KEYS.access)).role;
  const inboxLink = document.getElementById("nav-inbox");
  if (inboxLink) inboxLink.hidden = !(role === "manager" || role === "hr"); // cosmetic only
  const signOut = document.getElementById("sign-out");
  if (signOut) {
    signOut.addEventListener("click", () => {
      clearTokens();
      const query = new URLSearchParams({ client_id: config.client_id, logout_uri: config.logout_uri });
      window.location.assign(`https://${config.cognito_domain}/logout?${query}`);
    });
  }
  return config;
}

// fetch against the API with the access token. A 401 means the token expired: sign in again.
export async function api(config, path, options = {}) {
  const response = await fetch(`${config.api_url}${path}`, {
    ...options,
    headers: {
      ...options.headers,
      Authorization: `Bearer ${sessionStorage.getItem(KEYS.access)}`,
    },
  });
  if (response.status === 401) {
    clearTokens();
    await signIn(config);
  }
  return response;
}
