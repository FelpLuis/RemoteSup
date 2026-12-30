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
process.env.UPD_DIR = path.join(path.dirname(process.env.DATA_FILE), 'updates');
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

  let agent = client({ type: 'hello', role: 'agent', enrollKey: 'k', info: { hostname: 'PC-01' } });
  const welcome = await agent.next(m => m.type === 'welcome');

  // publishing a build from the panel reaches connected agents at once and is served for download
  const put = (app, body) => fetch(base + '/api/updates/' + app, { method: 'PUT', headers: { Authorization: 'Bearer ' + login.token, 'Content-Type': 'application/octet-stream' }, body });
  assert.strictEqual((await put('agent', 'not an exe')).status, 400);
  assert.strictEqual((await put('outro', 'MZ')).status, 404);
  assert.strictEqual((await fetch(base + '/api/updates/agent', { method: 'PUT', body: 'MZ' })).status, 401);
  const pub = await (await put('agent', 'MZ build 2')).json();
  assert.strictEqual((await agent.next(m => m.type === 'update')).sha256, pub.sha256);
  assert.strictEqual(await (await fetch(base + '/updates/agent')).text(), 'MZ build 2');
  assert.strictEqual((await fetch(base + '/updates/admin')).status, 404);
  assert.strictEqual((await api('/updates')).agent.sha256, pub.sha256);
  const mid = welcome.machineId;

  await api('/users', 'POST', { name: 'Maria' });
  const [maria] = await api('/users');
  await api('/machines/' + mid, 'PUT', { userId: maria.id });
  assert.strictEqual((await agent.next(m => m.type === 'state' && m.user)).user.name, 'Maria');
  const machines = await api('/machines');
  assert.strictEqual(machines[0].online, true);
  assert.strictEqual(machines[0].token, undefined, 'token do agente não pode vazar');

  // video alert: upload, delivery only to agents that can play it, download only for who received it
  const auth = t => ({ headers: { Authorization: 'Bearer ' + t } });
  const putVideo = (body, t = login.token) => fetch(base + '/api/alert-videos', { method: 'PUT', ...auth(t), body });
  assert.strictEqual((await putVideo('not a video')).status, 400);
  assert.strictEqual((await putVideo('0000ftypisom', 'x')).status, 401);
  const { video } = await (await putVideo('0000ftypisom')).json();
  assert.match((await api('/alerts', 'POST', { title: 'v', video: '../../data' })).error, /não encontrado/);
  const { id: aid } = await api('/alerts', 'POST', { title: 'Vídeo', video, target: 'm:' + mid });
  assert.strictEqual((await api('/alerts/' + aid)).rows[0].outdated, true); // this agent did not announce "videos"
  const agent2 = client({ type: 'hello', role: 'agent', token: welcome.token, info: { hostname: 'PC-01' }, features: ['alerts', 'videos'] });
  assert.strictEqual((await agent2.next(m => m.type === 'alert')).video, video); // updated: receives it at login
  const other = client({ type: 'hello', role: 'agent', enrollKey: 'k', info: { hostname: 'PC-02' } });
  const otherToken = (await other.next(m => m.type === 'welcome')).token;
  const getVideo = t => fetch(base + '/alert-video/' + video, auth(t));
  assert.strictEqual(await (await getVideo(welcome.token)).text(), '0000ftypisom');
  assert.strictEqual((await getVideo(login.token)).status, 200);
  assert.strictEqual((await getVideo(otherToken)).status, 404);
  assert.strictEqual((await getVideo('')).status, 404);
  other.close();
  agent = agent2;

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

  // tickets go to the SQLite database and feed the reports
  await api(`/tickets/${t.id}`, 'PUT', { status: 'fechado', assignedTo: login.admin.id });
  const rep = await api('/reports');
  assert.deepStrictEqual([rep.summary.total, rep.summary.closed, rep.byTech[0].name, rep.byUser[0].name], [1, 1, 'Administrador', maria.name]);
  assert.ok(rep.summary.firstResponseMin >= 0 && rep.summary.resolutionMin >= 0);
  assert.strictEqual((await api('/reports?from=2000-01-01&to=2000-01-31')).summary.total, 0);
  const csv = await (await fetch(base + '/api/reports/chamados.csv', { headers: { Authorization: 'Bearer ' + login.token } })).text();
  assert.match(csv.split('\r\n')[1], /^1;Impressora;fechado;/);
  const { DatabaseSync } = require('node:sqlite');
  const rows = new DatabaseSync(path.join(path.dirname(process.env.DATA_FILE), 'chamados.db')).prepare('SELECT COUNT(*) n FROM messages').get();
  assert.strictEqual(rows.n, 2);
  assert.ok(!('tickets' in JSON.parse(fs.readFileSync(process.env.DATA_FILE, 'utf8'))));
  await api(`/tickets/${t.id}`, 'PUT', { status: 'em_atendimento' });
  assert.strictEqual((await api('/tickets'))[0].closedAt, null);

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
  assert.ok((await again.next(m => m.type === 'update')).sha256);  // machines offline at publish time get it on connect

  // "manter conectado" token outlives a normal one; logout revokes it
  const kept = await (await fetch(base + '/api/login', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ username: 'admin', password: 'admin', remember: true }) })).json();
  const bearer = t => ({ headers: { Authorization: 'Bearer ' + t } });
  const db = JSON.parse(fs.readFileSync(process.env.DATA_FILE, 'utf8'));
  assert.ok(db.sessions[kept.token].exp - db.sessions[login.token].exp > 20 * 864e5);
  assert.strictEqual((await (await fetch(base + '/api/me', bearer(kept.token))).json()).username, 'admin');
  await fetch(base + '/api/logout', { method: 'POST', ...bearer(kept.token) });
  assert.strictEqual((await fetch(base + '/api/me', bearer(kept.token))).status, 401);

  [bad, again, admin].forEach(w => w.close());
  server.close();
});
