#!/usr/bin/env node
// Standalone verification for the FieldLedger vault's Web Crypto (AES-GCM +
// PBKDF2) encryption, run manually with Node's built-in Web Crypto support.
//
// This repo has no JS test infrastructure (pytest only, no package.json) —
// see tests/property/*.py for the Python-side test style. Rather than add a
// JS test framework for a single static HTML/JS page, this script loads the
// real <script> block out of fieldledger.html, runs it in a minimal DOM/
// localStorage stub via Node's `vm` module, and exercises the actual vault
// functions (setVaultPw/addVaultEntry/lockVault/unlockVault/migration).
//
// Usage: node scripts/verify_fieldledger_vault_crypto.mjs

import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import assert from 'node:assert/strict';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const htmlPath = path.join(__dirname, '..', 'src', 'vank', 'static', 'fieldledger.html');
const html = fs.readFileSync(htmlPath, 'utf8');

// Plain string search (not a regexp) for the one known, literal
// `<script>...</script>` block in this specific local file — this is test
// setup reading our own trusted fixture, not HTML sanitization/filtering.
const OPEN_TAG = '<script>';
const CLOSE_TAG = '</script>';
const openIdx = html.indexOf(OPEN_TAG);
const closeIdx = openIdx === -1 ? -1 : html.indexOf(CLOSE_TAG, openIdx + OPEN_TAG.length);
if (openIdx === -1 || closeIdx === -1) {
  throw new Error('Could not find the <script> block in fieldledger.html');
}
const code = html.slice(openIdx + OPEN_TAG.length, closeIdx);

// ── Minimal DOM / localStorage stubs ────────────────────────────────────
function makeElementStub() {
  return {
    value: '',
    innerHTML: '',
    textContent: '',
    style: {},
    classList: { toggle() {}, add() {}, remove() {} },
  };
}

function makeSandbox() {
  const elements = new Map();
  const getElementById = (id) => {
    if (!elements.has(id)) elements.set(id, makeElementStub());
    return elements.get(id);
  };

  const storage = new Map();
  const localStorage = {
    getItem: (k) => (storage.has(k) ? storage.get(k) : null),
    setItem: (k, v) => storage.set(k, String(v)),
    removeItem: (k) => storage.delete(k),
  };

  const alerts = [];
  const sandbox = {
    document: { getElementById, querySelectorAll: () => [] },
    localStorage,
    alert: (msg) => alerts.push(msg),
    console,
    crypto: globalThis.crypto,
    btoa: globalThis.btoa,
    atob: globalThis.atob,
    TextEncoder: globalThis.TextEncoder,
    TextDecoder: globalThis.TextDecoder,
    Date,
    URL: globalThis.URL,
    Blob: globalThis.Blob,
    setTimeout,
  };
  vm.createContext(sandbox);
  vm.runInContext(code, sandbox, { filename: 'fieldledger-inline.js' });
  // `let`/`const` top-level bindings (vaultUnlocked, vaultPw, vaultKey) do
  // not become properties of the vm context's global object the way `var`/
  // function declarations do. Bridge them out with live getters so the test
  // harness can observe their current value after each call.
  vm.runInContext(
    'var __bridge = { get vaultUnlocked(){ return vaultUnlocked; }, get vaultKey(){ return vaultKey; }, get vaultPw(){ return vaultPw; } };',
    sandbox,
    { filename: 'fieldledger-bridge.js' },
  );
  return { sandbox, storage, alerts, getElementById };
}

let failures = 0;
function check(name, fn) {
  return (async () => {
    try {
      await fn();
      console.log(`ok   - ${name}`);
    } catch (err) {
      failures++;
      console.log(`FAIL - ${name}`);
      console.log(`       ${err.message}`);
    }
  })();
}

// ── 1. Set password, add a secret, confirm nothing in clear text ───────────
await check('new vault: secret value is not stored in clear text', async () => {
  const { sandbox, storage, getElementById } = makeSandbox();
  const SECRET = 'sk-super-secret-value-123';
  const PASSWORD = 'correct horse battery staple';

  getElementById('v_pw').value = PASSWORD;
  getElementById('v_hint_in').value = 'test hint';
  await sandbox.setVaultPw();
  assert.equal(sandbox.__bridge.vaultUnlocked, true);

  getElementById('v_key').value = 'OPENAI_API_KEY';
  getElementById('v_kind').value = 'API Key';
  getElementById('v_val').value = SECRET;
  await sandbox.addVaultEntry();

  const rawCheck = storage.get('fl_vault_check');
  const rawEntries = storage.get('fl_vault_entries');
  assert.ok(rawCheck, 'vault_check must be persisted');
  assert.ok(rawEntries, 'vault_entries must be persisted');
  assert.ok(!rawCheck.includes(SECRET) && !rawCheck.includes(PASSWORD));
  assert.ok(!rawEntries.includes(SECRET), 'secret leaked in clear text into localStorage');
  assert.ok(!rawEntries.includes(PASSWORD), 'password leaked in clear text into localStorage');
  // No base64("pw::value") style obfuscation field should remain.
  assert.ok(!JSON.parse(rawEntries)[0].enc, 'legacy base64 "enc" field should not be used for new entries');
});

// ── 2. Round-trip: lock, unlock with correct password, decrypt matches ─────
await check('round-trip: lock -> unlock (correct password) -> decrypt matches original', async () => {
  const { sandbox, storage, getElementById } = makeSandbox();
  const SECRET = 'sk-super-secret-value-123';
  const PASSWORD = 'correct horse battery staple';

  getElementById('v_pw').value = PASSWORD;
  await sandbox.setVaultPw();
  getElementById('v_key').value = 'k';
  getElementById('v_kind').value = 'API Key';
  getElementById('v_val').value = SECRET;
  await sandbox.addVaultEntry();

  sandbox.lockVault();
  assert.equal(sandbox.__bridge.vaultUnlocked, false);
  assert.equal(sandbox.__bridge.vaultKey, null);

  getElementById('v_unlock_pw').value = PASSWORD;
  await sandbox.unlockVault();
  assert.equal(sandbox.__bridge.vaultUnlocked, true);

  const entries = JSON.parse(storage.get('fl_vault_entries'));
  const decrypted = await sandbox.vaultDecryptWithKey(sandbox.__bridge.vaultKey, entries[0]);
  assert.equal(decrypted, SECRET);
});

// ── 3. Wrong password fails cleanly, does not unlock, shows an error ───────
await check('wrong password: fails cleanly via AES-GCM auth tag, no unlock, clear error', async () => {
  const { sandbox, alerts, getElementById } = makeSandbox();
  getElementById('v_pw').value = 'correct horse battery staple';
  await sandbox.setVaultPw();
  sandbox.lockVault();

  getElementById('v_unlock_pw').value = 'totally wrong password';
  await sandbox.unlockVault();

  assert.equal(sandbox.__bridge.vaultUnlocked, false, 'wrong password must not unlock the vault');
  assert.equal(sandbox.__bridge.vaultKey, null);
  assert.ok(alerts.some((a) => /wrong|onjuist/i.test(a)), 'expected a clear wrong-password error');
});

// ── 4. Legacy migration: old base64 vault upgrades in place, no data loss ──
await check('legacy base64 vault migrates to AES-GCM on unlock, old entry value preserved', async () => {
  const { sandbox, storage, getElementById } = makeSandbox();
  const PASSWORD = 'legacy-pw';
  const SECRET = 'legacy-secret-value';

  // Seed localStorage with the OLD format directly (as a real pre-upgrade
  // browser profile would have): plain base64, no vault_check.
  storage.set('fl_vault_hash', JSON.stringify(
    btoa(unescape(encodeURIComponent(PASSWORD + '::fieldledger_v1')))));
  storage.set('fl_vault_entries', JSON.stringify([
    {
      id: 1,
      key: 'LEGACY_KEY',
      kind: 'API Key',
      ts: '2026-01-01T00:00:00.000Z',
      enc: btoa(unescape(encodeURIComponent(PASSWORD + '::' + SECRET))),
    },
  ]));

  getElementById('v_unlock_pw').value = PASSWORD;
  await sandbox.unlockVault();

  assert.equal(sandbox.__bridge.vaultUnlocked, true, 'legacy vault should unlock with its old password');
  assert.ok(storage.get('fl_vault_check'), 'migration should create a new vault_check record');
  assert.equal(storage.get('fl_vault_hash'), undefined, 'old weak vault_hash should be removed after migration');

  const migratedEntries = JSON.parse(storage.get('fl_vault_entries'));
  assert.equal(migratedEntries.length, 1);
  assert.ok(!migratedEntries[0].enc, 'migrated entry should no longer carry the old base64 field');
  assert.ok(migratedEntries[0].iv && migratedEntries[0].ct, 'migrated entry should have AES-GCM iv/ct');
  assert.ok(!JSON.stringify(migratedEntries).includes(SECRET), 'secret must not appear in clear text post-migration');

  const decrypted = await sandbox.vaultDecryptWithKey(sandbox.__bridge.vaultKey, migratedEntries[0]);
  assert.equal(decrypted, SECRET, 'migrated entry must decrypt back to the original secret (no data loss)');
});

console.log('');
if (failures > 0) {
  console.log(`${failures} check(s) FAILED`);
  process.exit(1);
} else {
  console.log('All fieldledger vault crypto checks passed.');
}
