import test from "node:test";
import assert from "node:assert/strict";
import { base64url, challengeFor, newVerifier } from "../../web/pkce.js";

test("verifier is 43 url-safe characters and differs each time", () => {
  const a = newVerifier();
  assert.match(a, /^[A-Za-z0-9_-]{43}$/);
  assert.notEqual(a, newVerifier());
});

test("S256 challenge matches the RFC 7636 example", async () => {
  const challenge = await challengeFor("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk");
  assert.equal(challenge, "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM");
});

test("base64url has no padding or unsafe characters", () => {
  assert.equal(base64url(new Uint8Array([251, 255, 254])), "-__-");
});

import { hoursText } from "../../web/format.js";

test("hours are shown as the API returns them, without dividing", () => {
  assert.equal(hoursText("8.00"), "8.00 h");
  assert.equal(hoursText("12.50"), "12.50 h");
});
