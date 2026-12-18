// PKCE helpers (RFC 7636). Work in browsers and in node through globalThis.crypto.

export function base64url(bytes) {
  let binary = "";
  for (const b of bytes) binary += String.fromCharCode(b);
  return btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

export function randomString(byteCount = 32) {
  return base64url(globalThis.crypto.getRandomValues(new Uint8Array(byteCount)));
}

export function newVerifier() {
  return randomString(32); // 43 characters
}

export async function challengeFor(verifier) {
  const digest = await globalThis.crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier));
  return base64url(new Uint8Array(digest));
}
