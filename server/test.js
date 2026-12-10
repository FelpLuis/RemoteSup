// End-to-end check: login, enroll agent, link user, ticket, chat, remote session relay, dispatch.
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const WebSocket = require('ws');

process.env.PORT = 18089;
process.env.DATA_FILE = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'rs-')), 'data.json');
process.env.ENROLL_KEY = 'k';
const server = require('./server');
const base = 'http://localhost:18089';

function client(hello) {
  const ws = new WebSocket(base.replace('http', 'ws') + '/ws');
  const inbox = [];
  const waiters = [];
  ws.on('message', d => {
    const m = JSON.parse(d);
    const w = waiters.find(w => w.pred(m));
    if (w) { waiters.splice(waiters.indexOf(w), 1); w.res(m); } else inbox.push(m);
  });
  ws.next = pred => {
    const i = inbox.findIndex(pred);
    if (i >= 0) return Promise.resolve(inbox.splice(i, 1)[0]);
    return new Promise(res => waiters.push({ pred, res }));
  };
  ws.json = m => ws.send(JSON.stringify(m));
  ws.on('open', () => ws.json(hello));
  return ws;
}

test('fluxo completo', async () => {
  const login = await (await fetch(base + '/api/login', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ username: 'admin', password: 'admin' }) })).json();
  assert.ok(login.token);
  const api = async (p, method = 'GET', body) => {
    const r = await fetch(base + '/api' + p, { method, headers: { 'Content-Type': 'application/json', Authorization: 'Bearer ' + login.token }, body: body && JSON.stringify(body) });
    return r.json();
  };
  assert.strictEqual((await fetch(base + '/api/machines')).status, 401);
  assert.strictEqual((await fetch(base + '/api/agent-config')).status, 401);
  const ac = await api('/agent-config');
  assert.strictEqual(ac.enrollKey, 'k');
  assert.match(ac.server, /^http:\/\/.+:18089$/);  // no tls/ in tests, so no cert either
  assert.ok(!ac.cert);

  const bad = client({ type: 'hello', role: 'agent', enrollKey: 'errada' });
  assert.match((await bad.next(m => m.type === 'error')).error, /inválida/);

  const agent = client({ type: 'hello', role: 'agent', enrollKey: 'k', info: { hostname: 'PC-01' } });
  const welcome = await agent.next(m => m.type === 'welcome');
  const mid = welcome.machineId;

  await api('/users', 'POST', { name: 'Maria' });
  const [maria] = await api('/users');
  await api('/machines/' + mid, 'PUT', { userId: maria.id });
  assert.strictEqual((await agent.next(m => m.type === 'state' && m.user)).user.name, 'Maria');
  const machines = await api('/machines');
  assert.strictEqual(machines[0].online, true);
  assert.strictEqual(machines[0].token, undefined, 'token do agente não pode vazar');

  const admin = client({ type: 'hello', role: 'admin', token: login.token });
  await admin.next(m => m.type === 'welcome');

  // ticket from agent, reply from panel
  agent.json({ type: 'ticket_new', title: 'Impressora', text: 'não imprime' });
  await admin.next(m => m.type === 'refresh');
  const [t] = await api('/tickets');
  assert.strictEqual(t.userId, maria.id);
  await api(`/tickets/${t.id}/reply`, 'POST', { text: 'vou verificar' });
  const st = await agent.next(m => m.type === 'state' && m.tickets[0]?.messages.length === 2);
  assert.strictEqual(st.tickets[0].status, 'em_atendimento');

  // chat both ways
  agent.json({ type: 'chat', text: 'oi' });
  assert.strictEqual((await admin.next(m => m.type === 'chat')).text, 'oi');
  admin.json({ type: 'chat', machineId: mid, text: 'olá' });
  assert.strictEqual((await agent.next(m => m.type === 'chat' && m.side === 'admin')).text, 'olá');

  // input is refused without a session
  admin.json({ type: 'input', machineId: mid, kind: 'move', x: 0.5, y: 0.5 });
  admin.json({ type: 'session_start', machineId: mid });
  assert.strictEqual((await agent.next(m => m.type === 'session_start' || m.type === 'input')).type, 'session_start');
  agent.json({ type: 'frame', data: 'AAA' });
  assert.strictEqual((await admin.next(m => m.type === 'frame')).machineId, mid);
  admin.json({ type: 'input', machineId: mid, kind: 'keydown', key: 'a' });
  assert.strictEqual((await agent.next(m => m.type === 'input')).key, 'a');

  // user ends the session from the agent
  agent.json({ type: 'session_stop' });
  assert.match((await admin.next(m => m.type === 'session_end')).reason, /usuário/);

  // dispatch to an admin with the app open
  await api(`/machines/${mid}/dispatch`, 'POST', { adminId: login.admin.id });
  assert.strictEqual((await admin.next(m => m.type === 'dispatch')).machineId, mid);

  // agent reconnects with its token -> same machine
  agent.close();
  const again = client({ type: 'hello', role: 'agent', token: welcome.token });
  assert.strictEqual((await again.next(m => m.type === 'welcome')).machineId, mid);

  // "manter conectado" token outlives a normal one; logout revokes it
  const kept = await (await fetch(base + '/api/login', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ username: 'admin', password: 'admin', remember: true }) })).json();
  const auth = t => ({ headers: { Authorization: 'Bearer ' + t } });
  const db = JSON.parse(fs.readFileSync(process.env.DATA_FILE, 'utf8'));
  assert.ok(db.sessions[kept.token].exp - db.sessions[login.token].exp > 20 * 864e5);
  assert.strictEqual((await (await fetch(base + '/api/me', auth(kept.token))).json()).username, 'admin');
  await fetch(base + '/api/logout', { method: 'POST', ...auth(kept.token) });
  assert.strictEqual((await fetch(base + '/api/me', auth(kept.token))).status, 401);

  [bad, again, admin].forEach(w => w.close());
  server.close();
});
