// RemoteSup server: REST API for the web panel/admin app + WebSocket relay between agents and admin apps.
const express = require('express');
const http = require('http');
const crypto = require('crypto');
const fs = require('fs');
const path = require('path');
const { WebSocketServer } = require('ws');

const PORT = process.env.PORT || 8080;
const DATA_FILE = process.env.DATA_FILE || path.join(__dirname, 'data.json');
const ENROLL_KEY = process.env.ENROLL_KEY || 'troque-esta-chave';

// ---------- persistence ----------
// shortcut: whole DB in one JSON file rewritten on each change; move to SQLite/Postgres past a few hundred machines.
let db = { admins: [], users: [], machines: [], tickets: [], chats: {} };
if (fs.existsSync(DATA_FILE)) db = { ...db, ...JSON.parse(fs.readFileSync(DATA_FILE, 'utf8')) };
function save() {
  fs.writeFileSync(DATA_FILE + '.tmp', JSON.stringify(db, null, 1));
  fs.renameSync(DATA_FILE + '.tmp', DATA_FILE); // atomic replace so a crash never leaves a half-written DB
}
const id = () => crypto.randomBytes(6).toString('hex');
const now = () => new Date().toISOString();

function hashPass(p, salt = crypto.randomBytes(16).toString('hex')) {
  return salt + ':' + crypto.scryptSync(p, salt, 32).toString('hex');
}
function checkPass(p, stored) {
  const [salt, h] = stored.split(':');
  return crypto.timingSafeEqual(Buffer.from(h, 'hex'), crypto.scryptSync(p, salt, 32));
}
if (!db.admins.length) {
  const pass = process.env.ADMIN_PASSWORD || 'admin';
  db.admins.push({ id: id(), username: 'admin', name: 'Administrador', pass: hashPass(pass) });
  save();
  console.log(`Admin inicial criado: admin / ${process.env.ADMIN_PASSWORD ? '(ADMIN_PASSWORD)' : 'admin'} — troque a senha.`);
}

// ---------- live state ----------
const sessions = new Map(); // token -> adminId (admin logins, memory only)
const agents = new Map(); // machineId -> ws
const adminSockets = new Set(); // admin app sockets
const remote = new Map(); // machineId -> admin ws currently controlling it

const send = (ws, msg) => ws && ws.readyState === 1 && ws.send(JSON.stringify(msg));
const notifyAdmins = (msg = { type: 'refresh' }) => adminSockets.forEach(ws => send(ws, msg));
const adminName = adminId => db.admins.find(a => a.id === adminId)?.name || 'Suporte';

function publicMachine(m) {
  const { token, ...rest } = m;
  return { ...rest, online: agents.has(m.id), user: db.users.find(u => u.id === m.userId) || null, inSession: remote.has(m.id) };
}
function pushAgentState(machineId) {
  const m = db.machines.find(x => x.id === machineId);
  if (!m) return;
  send(agents.get(machineId), {
    type: 'state',
    user: db.users.find(u => u.id === m.userId) || null,
    tickets: db.tickets.filter(t => t.machineId === machineId),
  });
}
function addChat(machineId, from, text, side) {
  const msg = { from, text, side, at: now() };
  (db.chats[machineId] ||= []).push(msg);
  db.chats[machineId] = db.chats[machineId].slice(-300);
  save();
  send(agents.get(machineId), { type: 'chat', ...msg });
  notifyAdmins({ type: 'chat', machineId, ...msg });
}
function ticketMessage(t, from, text, side) {
  t.messages.push({ from, text, side, at: now() });
  t.updatedAt = now();
  save();
  pushAgentState(t.machineId);
  notifyAdmins();
}

// ---------- REST ----------
const app = express();
app.use(express.json({ limit: '1mb' }));
app.use(express.static(path.join(__dirname, 'public')));

app.post('/api/login', (req, res) => {
  const a = db.admins.find(x => x.username === req.body.username);
  if (!a || !checkPass(String(req.body.password || ''), a.pass)) return res.status(401).json({ error: 'Usuário ou senha inválidos' });
  const token = crypto.randomBytes(24).toString('hex');
  sessions.set(token, a.id);
  res.json({ token, admin: { id: a.id, name: a.name, username: a.username } });
});

app.use('/api', (req, res, next) => {
  const adminId = sessions.get((req.headers.authorization || '').replace('Bearer ', ''));
  if (!adminId || !db.admins.some(a => a.id === adminId)) return res.status(401).json({ error: 'Não autenticado' });
  req.adminId = adminId;
  next();
});
const find = (list, req, res) => {
  const item = db[list].find(x => x.id === req.params.id);
  if (!item) res.status(404).json({ error: 'Não encontrado' });
  return item;
};

// admins
app.get('/api/admins', (req, res) => res.json(db.admins.map(({ pass, ...a }) => ({ ...a, online: [...adminSockets].some(w => w.adminId === a.id) }))));
app.post('/api/admins', (req, res) => {
  const { username, name, password } = req.body;
  if (!username || !password) return res.status(400).json({ error: 'Usuário e senha obrigatórios' });
  if (db.admins.some(a => a.username === username)) return res.status(400).json({ error: 'Usuário já existe' });
  db.admins.push({ id: id(), username, name: name || username, pass: hashPass(password) });
  save();
  res.json({ ok: true });
});
app.put('/api/admins/:id', (req, res) => {
  const a = find('admins', req, res); if (!a) return;
  if (req.body.name) a.name = req.body.name;
  if (req.body.password) a.pass = hashPass(req.body.password);
  save();
  res.json({ ok: true });
});
app.delete('/api/admins/:id', (req, res) => {
  if (req.params.id === req.adminId) return res.status(400).json({ error: 'Não é possível excluir a si mesmo' });
  db.admins = db.admins.filter(a => a.id !== req.params.id);
  for (const [t, aid] of sessions) if (aid === req.params.id) sessions.delete(t);
  save();
  res.json({ ok: true });
});

// end users
app.get('/api/users', (req, res) => res.json(db.users));
app.post('/api/users', (req, res) => {
  if (!req.body.name) return res.status(400).json({ error: 'Nome obrigatório' });
  const { name, email = '', phone = '', department = '' } = req.body;
  db.users.push({ id: id(), name, email, phone, department, createdAt: now() });
  save();
  res.json({ ok: true });
});
app.put('/api/users/:id', (req, res) => {
  const u = find('users', req, res); if (!u) return;
  for (const k of ['name', 'email', 'phone', 'department']) if (k in req.body) u[k] = req.body[k];
  save();
  db.machines.filter(m => m.userId === u.id).forEach(m => pushAgentState(m.id));
  res.json({ ok: true });
});
app.delete('/api/users/:id', (req, res) => {
  db.users = db.users.filter(u => u.id !== req.params.id);
  db.machines.filter(m => m.userId === req.params.id).forEach(m => { m.userId = null; pushAgentState(m.id); });
  save();
  res.json({ ok: true });
});

// machines
app.get('/api/machines', (req, res) => res.json(db.machines.map(publicMachine)));
app.put('/api/machines/:id', (req, res) => {
  const m = find('machines', req, res); if (!m) return;
  if ('userId' in req.body) {
    if (req.body.userId && !db.users.some(u => u.id === req.body.userId)) return res.status(400).json({ error: 'Usuário inexistente' });
    m.userId = req.body.userId || null;
  }
  if ('alias' in req.body) m.alias = req.body.alias;
  save();
  pushAgentState(m.id);
  notifyAdmins();
  res.json({ ok: true });
});
app.delete('/api/machines/:id', (req, res) => {
  db.machines = db.machines.filter(m => m.id !== req.params.id);
  agents.get(req.params.id)?.close();
  save();
  res.json({ ok: true });
});
app.get('/api/machines/:id/chat', (req, res) => res.json(db.chats[req.params.id] || []));
app.post('/api/machines/:id/chat', (req, res) => {
  const m = find('machines', req, res); if (!m) return;
  addChat(m.id, adminName(req.adminId), String(req.body.text || ''), 'admin');
  res.json({ ok: true });
});
// "direcionar": pushes a machine (and optionally a ticket) to a specific admin's desktop app
app.post('/api/machines/:id/dispatch', (req, res) => {
  const m = find('machines', req, res); if (!m) return;
  const targets = [...adminSockets].filter(w => w.adminId === req.body.adminId);
  if (!targets.length) return res.status(400).json({ error: 'Este administrador não está com o app aberto' });
  targets.forEach(w => send(w, { type: 'dispatch', machineId: m.id, ticketId: req.body.ticketId || null, by: adminName(req.adminId) }));
  res.json({ ok: true });
});

// tickets
app.get('/api/tickets', (req, res) => res.json(db.tickets));
app.put('/api/tickets/:id', (req, res) => {
  const t = find('tickets', req, res); if (!t) return;
  if (req.body.status) t.status = req.body.status;
  if ('assignedTo' in req.body) {
    t.assignedTo = req.body.assignedTo || null;
    if (t.assignedTo) [...adminSockets].filter(w => w.adminId === t.assignedTo)
      .forEach(w => send(w, { type: 'dispatch', machineId: t.machineId, ticketId: t.id, by: adminName(req.adminId) }));
  }
  t.updatedAt = now();
  save();
  pushAgentState(t.machineId);
  notifyAdmins();
  res.json({ ok: true });
});
app.post('/api/tickets/:id/reply', (req, res) => {
  const t = find('tickets', req, res); if (!t) return;
  if (!req.body.text) return res.status(400).json({ error: 'Mensagem vazia' });
  if (t.status === 'aberto') t.status = 'em_atendimento';
  ticketMessage(t, adminName(req.adminId), String(req.body.text), 'admin');
  res.json({ ok: true });
});

// ---------- WebSocket ----------
const server = http.createServer(app);
const wss = new WebSocketServer({ server, path: '/ws', maxPayload: 60 * 1024 * 1024 });

wss.on('connection', (ws, req) => {
  const ip = (req.headers['x-forwarded-for'] || req.socket.remoteAddress || '').split(',')[0].trim();
  ws.on('message', raw => {
    let msg;
    try { msg = JSON.parse(raw); } catch { return; }
    try {
      if (!ws.role) return hello(ws, msg, ip);
      ws.role === 'agent' ? fromAgent(ws, msg) : fromAdmin(ws, msg);
    } catch (e) { console.error(e); }
  });
  ws.on('close', () => {
    if (ws.role === 'agent' && agents.get(ws.machineId) === ws) {
      agents.delete(ws.machineId);
      send(remote.get(ws.machineId), { type: 'session_end', machineId: ws.machineId, reason: 'Máquina desconectou' });
      remote.delete(ws.machineId);
      notifyAdmins();
    }
    if (ws.role === 'admin') {
      adminSockets.delete(ws);
      for (const [mid, a] of remote) if (a === ws) { remote.delete(mid); send(agents.get(mid), { type: 'session_stop' }); }
    }
  });
});

function hello(ws, msg, ip) {
  if (msg.type !== 'hello') return ws.close();
  if (msg.role === 'admin') {
    const adminId = sessions.get(msg.token);
    if (!adminId) return send(ws, { type: 'error', error: 'Token inválido' }) || ws.close();
    Object.assign(ws, { role: 'admin', adminId });
    adminSockets.add(ws);
    return send(ws, { type: 'welcome' });
  }
  if (msg.role === 'agent') {
    let m = msg.token && db.machines.find(x => x.token === msg.token);
    if (!m) {
      if (msg.enrollKey !== ENROLL_KEY) return send(ws, { type: 'error', error: 'Chave de registro inválida' }) || ws.close();
      m = { id: id(), token: crypto.randomBytes(24).toString('hex'), userId: null, createdAt: now() };
      db.machines.push(m);
    }
    Object.assign(m, { info: msg.info || {}, ip, lastSeen: now() });
    save();
    agents.get(m.id)?.close();
    Object.assign(ws, { role: 'agent', machineId: m.id });
    agents.set(m.id, ws);
    send(ws, { type: 'welcome', machineId: m.id, token: m.token, chat: db.chats[m.id] || [] });
    pushAgentState(m.id);
    notifyAdmins();
  }
}

function fromAgent(ws, msg) {
  const m = db.machines.find(x => x.id === ws.machineId);
  if (!m) return ws.close();
  const who = db.users.find(u => u.id === m.userId)?.name || m.info?.hostname || 'Usuário';
  switch (msg.type) {
    case 'info':
      Object.assign(m, { info: msg.info, lastSeen: now() });
      save();
      notifyAdmins();
      break;
    case 'chat':
      addChat(m.id, who, String(msg.text || ''), 'user');
      break;
    case 'ticket_new': {
      const t = { id: id(), number: db.tickets.length + 1, machineId: m.id, userId: m.userId, title: String(msg.title || 'Sem título'),
        status: 'aberto', assignedTo: null, createdAt: now(), updatedAt: now(), messages: [] };
      db.tickets.push(t);
      ticketMessage(t, who, String(msg.text || ''), 'user');
      break;
    }
    case 'ticket_msg': {
      const t = db.tickets.find(x => x.id === msg.ticketId && x.machineId === m.id);
      if (t) ticketMessage(t, who, String(msg.text || ''), 'user');
      break;
    }
    case 'frame':
      send(remote.get(m.id), { ...msg, machineId: m.id });
      break;
    case 'session_stop': // the user ended the remote access from the agent window
      send(remote.get(m.id), { type: 'session_end', machineId: m.id, reason: 'O usuário encerrou o acesso' });
      remote.delete(m.id);
      notifyAdmins();
      break;
  }
}

function fromAdmin(ws, msg) {
  const name = adminName(ws.adminId);
  const agent = agents.get(msg.machineId);
  const owns = remote.get(msg.machineId) === ws;
  switch (msg.type) {
    case 'chat':
      addChat(msg.machineId, name, String(msg.text || ''), 'admin');
      break;
    case 'ticket_reply': {
      const t = db.tickets.find(x => x.id === msg.ticketId);
      if (t) { if (t.status === 'aberto') t.status = 'em_atendimento'; ticketMessage(t, name, String(msg.text || ''), 'admin'); }
      break;
    }
    case 'session_start':
      if (!agent) return send(ws, { type: 'session_end', machineId: msg.machineId, reason: 'Máquina offline' });
      if (remote.has(msg.machineId) && !owns) return send(ws, { type: 'session_end', machineId: msg.machineId, reason: 'Outro administrador já está conectado' });
      remote.set(msg.machineId, ws);
      send(agent, { type: 'session_start', admin: name });
      notifyAdmins();
      break;
    case 'session_stop':
      if (owns) { remote.delete(msg.machineId); send(agent, { type: 'session_stop' }); notifyAdmins(); }
      break;
    case 'input':
    case 'file':
      if (owns || msg.type === 'file') send(agent, { ...msg, from: name });
      break;
  }
}

server.listen(PORT, () => console.log(`RemoteSup em http://localhost:${PORT}  (chave de registro dos agentes: ${ENROLL_KEY === 'troque-esta-chave' ? 'padrão, defina ENROLL_KEY' : 'ENROLL_KEY'})`));
module.exports = server;
