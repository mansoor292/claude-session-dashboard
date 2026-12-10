#!/usr/bin/env node
/**
 * wa-bridge — one WhatsApp account, one Claude session.
 *
 * Baileys speaks WhatsApp's multi-device protocol directly; this wraps it in a tiny HTTP
 * API that wa-threads drives, the same shape bc-threads uses for Basecamp: the bridge owns
 * the connection, the CLI owns routing, delivery and transcripts.
 *
 * LISTENS ON A UNIX SOCKET, never a TCP port. Binding 127.0.0.1 is NOT enough here: Caddy
 * runs on this box and publishes every local port to the public internet at
 * https://p<port>.<your-domain> with no auth. Proved on 2026-09-19 — the first cut of
 * this bridge answered /status over that URL from outside. A socket file under ~/.claude,
 * mode 600, has no port for the proxy to find and is reachable only by this user.
 *
 * STORAGE: every chat is written to ~/.claude/wa-store (dir 700, files 600). Until
 * 2026-10-29 only tracked chats were, and that discarded the ~45k-message full history sync
 * WhatsApp sends once at pairing — which cannot be asked for again without relinking.
 * Mansoor asked for every chat to be kept. Tracking still decides what is DELIVERED to a
 * session (wa-threads watch reads tracked chats only); it no longer decides what is kept.
 */
import { createServer } from 'node:http';
import { readFileSync, appendFileSync, mkdirSync, existsSync, unlinkSync, chmodSync,
         readdirSync, rmSync, writeFileSync, renameSync } from 'node:fs';
import { join } from 'node:path';
import { homedir } from 'node:os';
// Baileys 7 exports named members and makeWASocket as the module default; 6.x wrapped all
// of it in a CommonJS default object. Upgraded 2026-10-29 on the 09-21 diagnosis that the
// failed history sync and decrypt errors were 6.17.16 lagging WhatsApp's protocol.
import makeWASocket, { useMultiFileAuthState, DisconnectReason,
         fetchLatestBaileysVersion, jidNormalizedUser, Browsers,
         downloadMediaMessage } from '@whiskeysockets/baileys';
import qrcode from 'qrcode-terminal';
import pino from 'pino';

const HOME = homedir();
const AUTH  = join(HOME, '.claude', 'wa-auth');
const STORE = join(HOME, '.claude', 'wa-store');
const REG   = join(HOME, '.claude', 'wa-threads.json');
const SOCK  = process.env.WA_SOCK || join(HOME, '.claude', 'wa-bridge.sock');
const RING  = 300;                       // untracked chats: memory only, newest N

mkdirSync(STORE, { recursive: true });
const log = pino({ level: process.env.WA_LOG || 'warn' });

let relinking = false;                   // /logout in progress: don't auto-reconnect
let sock = null, qr = null, qrAscii = null, me = null, connected = false, lastErr = null;
const recent = [];                       // {jid,name,ts,fromMe,text} — newest message per chat
const chatList = new Map();              // jid -> {jid,name,ts,unread}  the REAL chat list
const contacts = new Map();              // jid -> best known display name
const seenTypes = process.env.WA_TRACE === '1';   // log every upsert while diagnosing

const tracked = () => {
  try { return JSON.parse(readFileSync(REG, 'utf8')).chats || {}; } catch { return {}; }
};
const safeJid = (j) => String(j || '').replace(/[^A-Za-z0-9._@-]/g, '_');
const textOf = (m) => m.message?.conversation
  || m.message?.extendedTextMessage?.text
  || m.message?.imageMessage?.caption
  || m.message?.videoMessage?.caption
  || (m.message?.audioMessage ? '[voice note]' : '')
  || (m.message?.documentMessage ? `[document: ${m.message.documentMessage.fileName || '?'}]` : '')
  || (m.message?.imageMessage ? '[image]' : '')
  || (m.message?.videoMessage ? '[video]' : '')
  || '';

// Media is downloaded only for TRACKED chats and only as it arrives live: the decryption
// keys are in the message itself, and history-sync copies of old media have usually expired
// on WhatsApp's servers. Files land in wa-store/media/<jid>/<id>.<ext>, owner-only.
const MEDIA_EXT = { imageMessage: 'jpg', videoMessage: 'mp4', audioMessage: 'ogg', documentMessage: '' };
async function saveMedia(m, jid) {
  const kind = Object.keys(MEDIA_EXT).find((k) => m.message?.[k]);
  if (!kind || !tracked()[jid]) return null;
  const doc = m.message.documentMessage;
  const ext = kind === 'documentMessage'
    ? ((doc?.fileName || '').split('.').pop() || 'bin') : MEDIA_EXT[kind];
  const dir = join(STORE, 'media', safeJid(jid));
  mkdirSync(dir, { recursive: true, mode: 0o700 });
  const f = join(dir, safeJid(m.key.id) + '.' + ext.replace(/[^A-Za-z0-9]/g, ''));
  if (existsSync(f)) return f;
  const buf = await downloadMediaMessage(m, 'buffer', {}, { logger: log, reuploadRequest: sock.updateMediaMessage });
  writeFileSync(f, buf); chmodSync(f, 0o600);
  console.log('media saved %s (%d bytes)', f, buf.length);
  return f;
}

function record(m) {
  const jid = jidNormalizedUser(m.key.remoteJid || '');
  // In a group the SENDER is key.participant; remoteJid is the group itself. History-sync
  // messages carry no pushName, so falling back to remoteJid labelled every synced group
  // message with the group's own id and lost who said it.
  const participant = jidNormalizedUser(m.key.participant || m.participant || m.key.participantAlt || '')
    || (jid.endsWith('@g.us') ? '' : jid);
  const row = {
    id: m.key.id, jid, fromMe: !!m.key.fromMe, participant,
    from: m.pushName || (m.key.fromMe ? 'me' : (contacts.get(participant) || participant.split('@')[0] || '?')),
    ts: Number(m.messageTimestamp) || Math.floor(Date.now() / 1000),
    text: textOf(m),
  };
  if (!row.text) {
    if (seenTypes) console.log('dropped (no text) from %s keys=%s', jid,
                               Object.keys(m.message || {}).join(','));
    return;                                                // reactions, receipts, protocol noise
  }
  if (seenTypes) console.log('recorded %s from %s (%d chars)', row.id, row.jid, row.text.length);
  recent.unshift(row); if (recent.length > RING) recent.pop();
  // Every chat is kept — see STORAGE above.
  {
    const f = join(STORE, safeJid(jid) + '.ndjson');
    const isNew = !existsSync(f);
    // History pages overlap live capture and each other (a fetch returns its own anchor),
    // so the same message id can arrive more than once. Store it once.
    const ids = storedIds(jid, f);
    if (ids.has(row.id)) {
      // Rows stored before 2026-10-29 lack the sender. A re-delivered copy that has one is
      // written to a side file (id -> sender) that the export merges; the main store stays
      // append-only so the watcher's last-seen bookkeeping is undisturbed.
      if (participant && !hasSender(jid, f, row.id)) {
        const sf = join(STORE, safeJid(jid) + '.senders.ndjson');
        const isNewS = !existsSync(sf);
        appendFileSync(sf, JSON.stringify({ id: row.id, participant, from: row.from }) + '\n');
        if (isNewS) chmodSync(sf, 0o600);
        senderCache.get(jid).add(row.id);
      }
      return;
    }
    if (participant) { hasSender(jid, f, row.id); senderCache.get(jid).add(row.id); }
    ids.add(row.id);
    appendFileSync(f, JSON.stringify(row) + '\n');
    if (isNew) chmodSync(f, 0o600);      // conversation content: owner-only, not just dir-protected
  }
}

const nameFor = (jid) => contacts.get(jid)
  || chatList.get(jid)?.name
  || String(jid || '').split('@')[0];

function mergeChats(list = [], why = '') {
  for (const c of list) {
    const jid = jidNormalizedUser(c.id || c.jid || '');
    if (!jid) continue;
    const prev = chatList.get(jid) || {};
    chatList.set(jid, {
      jid,
      name: c.name || c.subject || prev.name || contacts.get(jid) || '',
      ts: Number(c.conversationTimestamp || c.t || prev.ts || 0),
      unread: Number(c.unreadCount ?? prev.unread ?? 0),
    });
  }
  if (list.length) console.log('chat list %s: +%d (total %d)', why, list.length, chatList.size);
}

// Two kinds of name, kept apart: `name` is what Mansoor saved in his phone's address book
// (arrives via app-state contactAction), `notify` is the push name a person set for
// themselves. Merging them hid which senders are actual contacts. Both persist to
// wa-store/contacts.json so they survive a restart — the address book only arrives at
// pairing or on an app-state resync.
const CONTACTS = join(STORE, 'contacts.json');
const book = { saved: {}, push: {}, lid: {} };    // jid -> name; lid -> phone jid
try { Object.assign(book, JSON.parse(readFileSync(CONTACTS, 'utf8'))); } catch {}
for (const [j, n] of Object.entries(book.push)) contacts.set(j, n);
for (const [j, n] of Object.entries(book.saved)) contacts.set(j, n);
let bookTimer = null;
const saveBook = () => {
  clearTimeout(bookTimer);
  bookTimer = setTimeout(() => {
    writeFileSync(CONTACTS + '.tmp', JSON.stringify(book));
    chmodSync(CONTACTS + '.tmp', 0o600); renameSync(CONTACTS + '.tmp', CONTACTS);
  }, 2000);
};
function mergeContacts(list = []) {
  let changed = false;
  for (const c of list) {
    const jid = jidNormalizedUser(c.id || c.jid || '');
    if (!jid) continue;
    const lid = c.lid ? jidNormalizedUser(c.lid) : '';
    const pn = c.phoneNumber ? jidNormalizedUser(c.phoneNumber) : '';
    if (lid && pn && book.lid[lid] !== pn) { book.lid[lid] = pn; changed = true; }
    if (c.name && book.saved[jid] !== c.name) {
      book.saved[jid] = c.name; if (lid) book.saved[lid] = c.name; changed = true;
    }
    const push = c.notify || c.verifiedName;
    if (push && book.push[jid] !== push) { book.push[jid] = push; changed = true; }
    const n = book.saved[jid] || push;
    if (n) contacts.set(jid, n);
  }
  if (changed) saveBook();
}


const senderCache = new Map();           // jid -> Set of ids whose sender we already hold
function hasSender(jid, f, id) {
  if (!senderCache.has(jid)) {
    const s = new Set();
    for (const p of [f, join(STORE, safeJid(jid) + '.senders.ndjson')]) {
      if (existsSync(p)) for (const l of readFileSync(p, 'utf8').split('\n')) {
        if (!l) continue;
        try { const r = JSON.parse(l); if (r.participant) s.add(r.id); } catch {}
      }
    }
    senderCache.set(jid, s);
  }
  return senderCache.get(jid).has(id);
}
const idCache = new Map();               // jid -> Set of message ids already in the store
function storedIds(jid, f) {
  if (!idCache.has(jid)) {
    const s = new Set();
    if (existsSync(f)) for (const l of readFileSync(f, 'utf8').split('\n')) {
      if (!l) continue;
      try { s.add(JSON.parse(l).id); } catch {}
    }
    idCache.set(jid, s);
  }
  return idCache.get(jid);
}

// The OLDEST message by timestamp, not the first line: history pages are appended after
// live capture, so file order is not time order, and paging from line 1 re-asked for a
// window we already held.
function oldestKnown(jid) {
  const f = join(STORE, safeJid(jid) + '.ndjson');
  if (!existsSync(f)) return null;
  let best = null;
  for (const l of readFileSync(f, 'utf8').split('\n')) {
    if (!l) continue;
    try { const r = JSON.parse(l); if (!best || r.ts < best.ts) best = r; } catch {}
  }
  return best;
}


async function start() {
  const { state, saveCreds } = await useMultiFileAuthState(AUTH);
  const { version } = await fetchLatestBaileysVersion();
  // browser identity matters twice: for PAIRING BY NUMBER WhatsApp rejects some strings (desktop
  // Chrome was accepted), and for HISTORY — a web-browser identity gets a trimmed pairing sync
  // (243 of 412 DMs arrived as one remnant message on 2026-10-29); the Desktop preset is what
  // Baileys documents for the full backlog — but WhatsApp TERMINATES a Desktop-identity
  // connection ~100ms after the hello (tried 2026-10-29 21:42, no QR ever offered), so the
  // trimmed sync is what a Baileys client can get today. Left on Chrome.
  // Old note on pairing by number: WhatsApp rejects the request from some
  // browser strings, and a desktop Chrome is the combination that is accepted.
  sock = makeWASocket({ version, auth: state, logger: log, printQRInTerminal: false,
                        browser: Browsers.ubuntu('Chrome'),
                        markOnlineOnConnect: false,     // stay invisible; do not steal presence
                        syncFullHistory: true,          // ask for the backlog at pairing
                        // ...and ACCEPT it. Baileys 7 defaults to dropping syncType FULL
                        // (`syncType !== FULL`), so the 10-29 relink asked the phone for its
                        // whole history and then silently threw the full batches away.
                        shouldSyncHistoryMessage: () => true });
  sock.ev.on('creds.update', saveCreds);
  // HARD RULE (Mansoor, 2026-11-10): this box never adds anyone to a WhatsApp group, never
  // creates one. On 2026-11-09 a group create and then one-at-a-time adds were refused with
  // rate-overlimit and WhatsApp removed this linked device both times. Blocked here, in the
  // socket, so no endpoint, script or session can do it. Members are added from his phone.
  sock.groupCreate = async () => { throw new Error('blocked: this bridge never creates groups'); };
  const _gpu = sock.groupParticipantsUpdate;
  sock.groupParticipantsUpdate = async (jid, participants, action) => {
    if (action === 'add') throw new Error('blocked: this bridge never adds people to groups');
    return _gpu(jid, participants, action);
  };
  // The chat LIST is what a person needs to choose what to track, and it only arrives via
  // app-state sync — not from watching live messages. Building `chats` out of the message
  // ring meant it showed only whoever happened to text you since the bridge booted, which is
  // useless for picking a chat. This is metadata (jid, name, last-activity) and stays in
  // memory; message CONTENT is still only ever written for chats explicitly tracked.
  sock.ev.on('messaging-history.set', ({ chats, contacts: cts, messages, isLatest, syncType }) => {
    mergeContacts(cts || []);
    mergeChats(chats || [], isLatest ? 'history(final)' : 'history');
    // An on-demand history request (below) returns its messages HERE, not via messages.upsert.
    // Without this the fetch would appear to succeed and produce nothing.
    let n = 0;
    for (const m of (messages || [])) { try { record(m); n++; } catch {} }
    if (n) console.log('history batch: %d message(s) syncType=%s', n, syncType);
  });
  sock.ev.on('chats.upsert', (c) => mergeChats(c, 'upsert'));
  sock.ev.on('chats.update', (c) => mergeChats(c, 'update'));
  sock.ev.on('contacts.upsert', (c) => mergeContacts(c));
  sock.ev.on('contacts.update', (c) => mergeContacts(c));
  sock.ev.on('lid-mapping.update', ({ lid, pn }) => {
    if (lid && pn) { book.lid[jidNormalizedUser(lid)] = jidNormalizedUser(pn); saveBook(); }
  });
  sock.ev.on('connection.update', (u) => {
    if (u.qr) {
      qr = u.qr;
      // Render once and keep the art, so `wa-threads link` can print it at the prompt where
      // the person actually is. Sending them to journalctl for a code that rotates every
      // ~20s is a bad way to ask someone to scan something.
      qrcode.generate(u.qr, { small: true }, (art) => { qrAscii = art; console.log(art); });
    }
    if (u.connection === 'open') {
      connected = true; qr = null; qrAscii = null; lastErr = null;
      me = jidNormalizedUser(sock.user?.id || '');
      console.log('connected as', me);
    }
    if (u.connection === 'close') {
      connected = false;
      const code = u.lastDisconnect?.error?.output?.statusCode;
      lastErr = String(u.lastDisconnect?.error?.message || code || 'closed').slice(0, 200);
      // loggedOut means the phone unlinked us: reconnecting would spin forever on dead creds.
      if (relinking) return;               // /logout restarts us itself
      if (code === DisconnectReason.loggedOut) { console.error('logged out — re-run `wa-threads link`'); return; }
      setTimeout(start, 3000);
    }
  });
  // 'notify' is someone messaging you; 'append' is your OWN message arriving from another
  // device (your phone). Taking only 'notify' made the bridge look dead when the obvious way
  // to test it — send yourself something — produced nothing at all. 'set' is the history
  // replay on connect and stays excluded: linking should not dump the whole backlog.
  sock.ev.on('messages.upsert', ({ messages, type }) => {
    if (seenTypes) console.log('upsert type=%s count=%d', type, messages.length);
    if (type !== 'notify' && type !== 'append') return;
    for (const m of messages) {
      try { record(m); } catch (e) { console.error('record failed:', e.message); }
      saveMedia(m, jidNormalizedUser(m.key.remoteJid || ''))
        .catch((e) => console.error('media failed:', e.message));
    }
  });
}

const json = (res, code, body) => {
  res.writeHead(code, { 'Content-Type': 'application/json' });
  res.end(JSON.stringify(body));
};

const server = createServer(async (req, res) => {
  const u = new URL(req.url, 'http://127.0.0.1');
  try {
    if (u.pathname === '/status')
      return json(res, 200, { connected, me, qr: qr ? true : false, lastErr, sock: SOCK });
    if (u.pathname === '/qr')  return json(res, 200, { qr, ascii: qrAscii, connected });
    if (u.pathname === '/groups' || (u.pathname === '/chats' && u.searchParams.get('groups') === '1')) {
      // groupFetchAllParticipating is a live query and always works, unlike the 1:1 chat list
      // which WhatsApp only pushes during app-state sync at pairing. 247 groups came back the
      // first time this was tried, so "there is no list" was never the whole truth.
      if (!connected) return json(res, 503, []);
      const g = await sock.groupFetchAllParticipating();
      const out = Object.entries(g || {}).map(([jid, m]) => ({
        jid, name: m.subject || jid, ts: Number(m.creation || 0),
        unread: 0, text: `group · ${(m.participants || []).length} participants`,
      }));
      if (u.pathname === '/groups') return json(res, 200, out.sort((a, b) => a.name.localeCompare(b.name)));
      for (const c of out) if (!chatList.has(c.jid)) chatList.set(c.jid, c);
    }
    if (u.pathname === '/chats') {
      const out = new Map();
      for (const c of chatList.values())
        out.set(c.jid, { jid: c.jid, name: nameFor(c.jid), ts: c.ts, unread: c.unread, text: '' });
      // anything seen live but not yet in the synced list still deserves to be listed
      for (const r of recent) if (!out.has(r.jid))
        out.set(r.jid, { jid: r.jid, name: nameFor(r.jid) || r.from, ts: r.ts, unread: 0, text: r.text });
      for (const r of recent) { const e = out.get(r.jid); if (e && !e.text) e.text = r.text; }
      return json(res, 200, [...out.values()].sort((a, b) => (b.ts || 0) - (a.ts || 0)));
    }
    if (u.pathname === '/history' && req.method === 'POST') {
      // WhatsApp lets a linked device ask the PHONE for older messages in one chat, but only
      // relative to a message it already has: the request pages backwards from an anchor key.
      // With no anchor there is nothing to page from, so a chat we have never seen a message
      // in cannot be back-filled — someone has to post first. The phone must also be online;
      // it is the peer that answers, not WhatsApp's servers.
      let body = ''; for await (const c of req) body += c;
      const { chat, count = 50, anchor } = JSON.parse(body || '{}');
      if (!connected) return json(res, 503, { ok: false, err: 'not connected' });
      if (!chat) return json(res, 400, { ok: false, err: 'chat required' });
      const a = anchor || oldestKnown(chat);
      if (!a) return json(res, 409, { ok: false, err: 'no anchor message for this chat yet — '
        + 'the phone can only page back from a message we already hold. Wait for one post here, '
        + 'then retry.' });
      if (typeof sock.fetchMessageHistory !== 'function')
        return json(res, 501, { ok: false, err: 'this baileys build has no fetchMessageHistory' });
      // oldestMsgTimestampMs — MILLISECONDS. We store unix seconds, and passing those asked
      // the phone for messages older than 1970, which it answered by sending nothing at all.
      const rid = await sock.fetchMessageHistory(Number(count),
        { id: a.id, remoteJid: chat, fromMe: !!a.fromMe }, a.ts * 1000);
      return json(res, 200, { ok: true, requestId: rid, anchor: a.id, note:
        'requested — results arrive asynchronously and only while your phone is online' });
    }
    if (u.pathname === '/pair' && req.method === 'POST') {
      // Pair by phone number instead of QR: WhatsApp shows an 8-character code on this side,
      // the person types it into Linked Devices > Link with phone number. Only valid for a
      // session that is NOT yet registered — with live creds the server refuses, so the auth
      // directory has to be cleared and the bridge restarted first.
      let body = ''; for await (const c of req) body += c;
      const { number } = JSON.parse(body || '{}');
      const digits = String(number || '').replace(/[^0-9]/g, '');
      if (!digits) return json(res, 400, { ok: false, err: 'number required, digits with country code' });
      if (connected) return json(res, 409, { ok: false, err: 'already linked — unlink first' });
      if (!sock || typeof sock.requestPairingCode !== 'function')
        return json(res, 501, { ok: false, err: 'this baileys build cannot pair by number' });
      const code = await sock.requestPairingCode(digits);
      return json(res, 200, { ok: true, code, number: digits });
    }
    if (u.pathname === '/contacts') return json(res, 200, book);
    if (u.pathname === '/resync-contacts' && req.method === 'POST') {
      // App state (the address book among it) is held on WhatsApp's servers and fetched from
      // there — the phone is not asked, so this sends no notification to it.
      if (!connected) return json(res, 503, { ok: false, err: 'not connected' });
      const before = Object.keys(book.saved).length;
      // Forget our version of the collection so the server sends a full snapshot; from the
      // current version it only sends patches since, which is nothing.
      await sock.authState.keys.set({ 'app-state-sync-version': { critical_unblock_low: null } });
      await sock.resyncAppState(['critical_unblock_low'], true);
      await new Promise((r) => setTimeout(r, 2500));
      return json(res, 200, { ok: true, saved: Object.keys(book.saved).length, before });
    }
    if (u.pathname === '/logout' && req.method === 'POST') {
      // Relink from inside the service: unlink this device on the phone, wipe the dead
      // creds, and come back up offering a QR. Doing this from outside (pkill + a stray
      // `node`) once left four bridges fighting over one login.
      relinking = true;
      try { if (sock) await sock.logout(); } catch (e) { console.error('logout:', e.message); }
      try { sock?.end?.(undefined); } catch {}
      for (const f of readdirSync(AUTH)) rmSync(join(AUTH, f), { force: true, recursive: true });
      connected = false; me = null; qr = null; qrAscii = null; idCache.clear();
      relinking = false;
      start().catch((e) => console.error('restart failed:', e.message));
      return json(res, 200, { ok: true, note: 'unlinked; a fresh QR is coming' });
    }
    if (u.pathname === '/group-members') {
      const jid = u.searchParams.get('jid');
      if (!connected) return json(res, 503, { ok: false, err: 'not connected' });
      if (!jid) return json(res, 400, { ok: false, err: 'jid required' });
      const m = await sock.groupMetadata(jid);
      const members = (m.participants || []).map((p) => {
        const pn = p.phoneNumber || book.lid[p.id] || (p.id.endsWith('@s.whatsapp.net') ? p.id : null);
        return { id: p.id, pn, admin: p.admin || null,
                 saved: book.saved[p.id] || (pn && book.saved[pn]) || null,
                 push: book.push[p.id] || (pn && book.push[pn]) || null };
      });
      return json(res, 200, { ok: true, subject: m.subject, owner: m.owner || null, members });
    }
    if (u.pathname === '/send' && req.method === 'POST') {
      let body = ''; for await (const c of req) body += c;
      const { chat, text } = JSON.parse(body || '{}');
      if (!connected) return json(res, 503, { ok: false, err: 'not connected' });
      if (!chat || !text) return json(res, 400, { ok: false, err: 'chat and text required' });
      const sent = await sock.sendMessage(chat, { text });
      return json(res, 200, { ok: true, id: sent?.key?.id || null });
    }
    return json(res, 404, { ok: false, err: 'no such endpoint' });
  } catch (e) { return json(res, 500, { ok: false, err: String(e.message).slice(0, 200) }); }
});

try { if (existsSync(SOCK)) unlinkSync(SOCK); } catch {}
server.listen(SOCK, () => { chmodSync(SOCK, 0o600); console.log('wa-bridge on', SOCK); });
process.on('SIGTERM', () => { try { unlinkSync(SOCK); } catch {} process.exit(0); });

start().catch((e) => { console.error('start failed:', e.message); process.exit(1); });
