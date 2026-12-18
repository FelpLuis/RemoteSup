// RemoteSup server: REST API for the web panel/admin app + WebSocket relay between agents and admin apps.
const express = require('express');
const http = require('http');
const https = require('https');
const crypto = require('crypto');
const fs = require('fs');
const path = require('path');
const { WebSocketServer } = require('ws');
const { DatabaseSync } = require('node:sqlite');

// settings: server/config.json (see config.example.json), environment variables override it
const CFG_FILE = path.join(__dirname, 'config.json');
const cfg = fs.existsSync(CFG_FILE) ? JSON.parse(fs.readFileSync(CFG_FILE, 'utf8')) : {};
const PORT = process.env.PORT || cfg.port || 48080;
const DATA_FILE = process.env.DATA_FILE || path.join(__dirname, 'data.json');
const TICKETS_DB = process.env.TICKETS_DB || path.join(path.dirname(DATA_FILE), 'chamados.db');
const ENROLL_KEY = process.env.ENROLL_KEY || cfg.enrollKey || 'troque-esta-chave';
const ADMIN_PASSWORD = process.env.ADMIN_PASSWORD || cfg.adminPassword;
// HTTPS turns on by itself when install.sh has created tls/cert.pem + tls/key.pem
const TLS_CERT = path.join(__dirname, 'tls', 'cert.pem'), TLS_KEY = path.join(__dirname, 'tls', 'key.pem');
const TLS_CA = path.join(__dirname, 'tls', 'ca.pem');
const TLS = fs.existsSync(TLS_CERT) && fs.existsSync(TLS_KEY);
const DAY = 864e5;
// app builds published from the panel; clients compare the sha256 with their own exe and replace themselves
const UPD_DIR = process.env.UPD_DIR || path.join(__dirname, 'updates');
const APPS = ['agent', 'admin'];
const sha256 = buf => crypto.createHash('sha256').update(buf).digest('hex');
const updates = {};
fs.mkdirSync(UPD_DIR, { recursive: true });
for (const a of APPS) {
  const f = path.join(UPD_DIR, a + '.exe');
  if (fs.existsSync(f)) updates[a] = { sha256: sha256(fs.readFileSync(f)), size: fs.statSync(f).size, at: fs.statSync(f).mtimeMs };
}

// ---------- persistence ----------
// shortcut: whole DB in one JSON file rewritten on each change; move to SQLite/Postgres past a few hundred machines.
let db = { admins: [], users: [], machines: [], tickets: [], chats: {}, sessions: {}, alerts: [] };
if (fs.existsSync(DATA_FILE)) db = { ...db, ...JSON.parse(fs.readFileSync(DATA_FILE, 'utf8')) };
function save() {
  fs.writeFileSync(DATA_FILE + '.tmp', JSON.stringify({ ...db, tickets: undefined }, null, 1)); // tickets live in SQLite
  fs.renameSync(DATA_FILE + '.tmp', DATA_FILE); // atomic replace so a crash never leaves a half-written DB
}
const id = () => crypto.randomBytes(6).toString('hex');

// tickets: SQLite database (chamados.db) so reports can query history; db.tickets is the in-memory working copy
const sql = new DatabaseSync(TICKETS_DB);
sql.exec(`PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS tickets (id TEXT PRIMARY KEY, number INTEGER, machine_id TEXT, machine_name TEXT, user_id TEXT, user_name TEXT,
  title TEXT, status TEXT, assigned_to TEXT, assigned_name TEXT, created_at TEXT, updated_at TEXT, first_response_at TEXT, closed_at TEXT);
CREATE TABLE IF NOT EXISTS messages (ticket_id TEXT, idx INTEGER, author TEXT, side TEXT, text TEXT, at TEXT, PRIMARY KEY (ticket_id, idx));
CREATE INDEX IF NOT EXISTS tickets_created ON tickets(created_at);`);
const upTicket = sql.prepare(`INSERT OR REPLACE INTO tickets VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)`);
const upMsg = sql.prepare(`INSERT OR IGNORE INTO messages VALUES (?,?,?,?,?,?)`);
function saveTicket(t) {
  const m = db.machines.find(x => x.id === t.machineId);
  const firstReply = t.messages.find(x => x.side === 'admin')?.at || null;
  sql.exec('BEGIN');
  try {
    upTicket.run(t.id, t.number, t.machineId, m?.alias || m?.info?.hostname || null, t.userId || null, db.users.find(u => u.id === t.userId)?.name || null,
      t.title, t.status, t.assignedTo || null, db.admins.find(a => a.id === t.assignedTo)?.name || null, t.createdAt, t.updatedAt, firstReply, t.closedAt || null);
    t.messages.forEach((x, i) => upMsg.run(t.id, i, x.from, x.side, x.text, x.at));
    sql.exec('COMMIT');
  } catch (e) { sql.exec('ROLLBACK'); throw e; }
}
function loadTickets() {
  const msgs = {};
  for (const r of sql.prepare('SELECT * FROM messages ORDER BY ticket_id, idx').all()) (msgs[r.ticket_id] ||= []).push({ from: r.author, text: r.text, side: r.side, at: r.at });
  return sql.prepare('SELECT * FROM tickets ORDER BY number').all().map(r => ({ id: r.id, number: r.number, machineId: r.machine_id, userId: r.user_id,
    title: r.title, status: r.status, assignedTo: r.assigned_to, createdAt: r.created_at, updatedAt: r.updated_at, closedAt: r.closed_at, messages: msgs[r.id] || [] }));
}
const now = () => new Date().toISOString();

function hashPass(p, salt = crypto.randomBytes(16).toString('hex')) {
  return salt + ':' + crypto.scryptSync(p, salt, 32).toString('hex');
}
function checkPass(p, stored) {
  const [salt, h] = stored.split(':');
  return crypto.timingSafeEqual(Buffer.from(h, 'hex'), crypto.scryptSync(p, salt, 32));
}
if (!db.admins.length) {
  const pass = ADMIN_PASSWORD || 'admin';
  db.admins.push({ id: id(), username: 'admin', name: 'Administrador', pass: hashPass(pass) });
  save();
  console.log(`Admin inicial criado: admin / ${ADMIN_PASSWORD ? '(adminPassword)' : 'admin'} — troque a senha.`);
}
if (db.tickets.length && !sql.prepare('SELECT COUNT(*) n FROM tickets').get().n) { // one-time move from data.json
  db.tickets.forEach(saveTicket);
  save();
  console.log(`${db.tickets.length} chamados migrados para ${TICKETS_DB}`);
}
db.tickets = loadTickets();

// ---------- live state ----------
// admin logins persist in the DB so a restart (e.g. Windows service restart) doesn't log everyone out
function sessionAdmin(token) {
  const s = token && db.sessions[token];
  return s && s.exp > Date.now() && db.admins.some(a => a.id === s.adminId) ? s.adminId : null;
}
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
  saveTicket(t);
  pushAgentState(t.machineId);
  notifyAdmins();
}

// ---------- REST ----------
const app = express();
app.use((req, res, next) => express.json({ limit: req.path === '/api/alerts' ? '8mb' : '1mb' })(req, res, next)); // alerts carry an image
app.use(express.static(path.join(__dirname, 'public')));

app.get('/updates/:app', (req, res) => {
  if (!updates[req.params.app]) return res.status(404).end();
  res.sendFile(path.join(UPD_DIR, req.params.app + '.exe'));
});
app.post('/api/login', (req, res) => {
  const a = db.admins.find(x => x.username === req.body.username);
  if (!a || !checkPass(String(req.body.password || ''), a.pass)) return res.status(401).json({ error: 'Usuário ou senha inválidos' });
  const token = crypto.randomBytes(24).toString('hex');
  for (const [t, x] of Object.entries(db.sessions)) if (x.exp < Date.now()) delete db.sessions[t];
  // "manter conectado": 30 days, otherwise 12 hours
  db.sessions[token] = { adminId: a.id, exp: Date.now() + (req.body.remember ? 30 * DAY : DAY / 2) };
  save();
  res.json({ token, admin: { id: a.id, name: a.name, username: a.username } });
});

app.use('/api', (req, res, next) => {
  req.token = (req.headers.authorization || '').replace('Bearer ', '');
  req.adminId = sessionAdmin(req.token);
  if (!req.adminId) return res.status(401).json({ error: 'Não autenticado' });
  next();
});
app.get('/api/me', (req, res) => {
  const { pass, ...a } = db.admins.find(x => x.id === req.adminId);
  res.json(a);
});
app.post('/api/logout', (req, res) => {
  delete db.sessions[req.token];
  save();
  res.json({ ok: true });
});
app.get('/api/updates', (req, res) => res.json(updates));
app.put('/api/updates/:app', express.raw({ type: '*/*', limit: '300mb' }), (req, res) => {
  const app_ = req.params.app, buf = req.body;
  if (!APPS.includes(app_)) return res.status(404).json({ error: 'App desconhecido' });
  if (!Buffer.isBuffer(buf) || buf.subarray(0, 2).toString() !== 'MZ') return res.status(400).json({ error: 'Envie o arquivo .exe' });
  const f = path.join(UPD_DIR, app_ + '.exe');
  fs.writeFileSync(f + '.tmp', buf);
  fs.renameSync(f + '.tmp', f);  // a client downloading meanwhile keeps reading the old file
  updates[app_] = { sha256: sha256(buf), size: buf.length, at: now() };
  const msg = { type: 'update', sha256: updates[app_].sha256 };
  (app_ === 'agent' ? [...agents.values()] : [...adminSockets]).forEach(ws => send(ws, msg));
  res.json(updates[app_]);
});
// ready-made config.json for the Windows apps: server address, enroll key and the pinned certificate
app.get('/api/agent-config', (req, res) => {
  const host = cfg.publicHost || req.hostname;
  res.setHeader('Content-Disposition', 'attachment; filename="config.json"');
  res.json({
    server: `${TLS ? 'https' : 'http'}://${host}:${cfg.publicPort || PORT}`,
    enrollKey: ENROLL_KEY,
    // the root install.sh signs the server cert with (older installs: the server cert itself)
    ...(TLS && { cert: fs.readFileSync(fs.existsSync(TLS_CA) ? TLS_CA : TLS_CERT, 'utf8') }),
  });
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
  for (const [t, x] of Object.entries(db.sessions)) if (x.adminId === req.params.id) delete db.sessions[t];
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
  if ('ou' in req.body) m.ou = String(req.body.ou || '').trim().slice(0, 60); // organizational unit, e.g. "Financeiro"
  save();
  pushAgentState(m.id);
  notifyAdmins();
  res.json({ ok: true });
});
const pendingAgents = new Map(); // agent token -> { key, info, ip, at }: refused for a bad enroll key, still retrying
const livePending = () => [...pendingAgents].filter(([, p]) => Date.now() - Date.parse(p.at) < 60000); // agents retry every 3s
app.get('/api/pending-machines', (req, res) => res.json(livePending().map(([, p]) => ({ key: p.key, info: p.info, ip: p.ip, at: p.at }))));
app.post('/api/pending-machines/:key/approve', (req, res) => {
  const hit = livePending().find(([, p]) => p.key === req.params.key);
  if (!hit) return res.status(404).json({ error: 'Este computador parou de tentar se conectar' });
  pendingAgents.delete(hit[0]);
  db.machines.push({ id: id(), token: hit[0], userId: null, createdAt: now(), info: hit[1].info, ip: hit[1].ip }); // its next retry (3s) logs in with that token
  save();
  notifyAdmins();
  res.json({ ok: true });
});
// alerts: full-screen notices the user must read and acknowledge; the acks are the report
const ALERT_DIR = path.join(path.dirname(DATA_FILE), 'alerts');
const alertMsg = a => ({ type: 'alert', id: a.id, title: a.title, text: a.text, minSeconds: a.minSeconds, by: a.by, at: a.createdAt,
  image: a.image ? fs.readFileSync(path.join(ALERT_DIR, a.id + a.image)).toString('base64') : null });
function pushAlerts(mid) { // on every agent login: what it still has to show (also covers machines that were offline)
  for (const a of db.alerts || []) if (!a.canceled && a.targets.includes(mid) && !a.acks[mid]) send(agents.get(mid), alertMsg(a));
}
const alertSummary = ({ targets, acks, seen, errors, ...a }) => ({ ...a, total: targets.length, acked: Object.keys(acks).length, seen: Object.keys(seen).length });
app.get('/api/alerts', (req, res) => res.json((db.alerts || []).slice().reverse().map(alertSummary)));
app.get('/api/alerts/:id', (req, res) => {
  const a = find('alerts', req, res); if (!a) return;
  const rows = a.targets.map(mid => {
    const m = db.machines.find(x => x.id === mid);
    return { machineId: mid, machine: m ? m.alias || m.info?.hostname || mid : '(removida)', ou: m?.ou || '', user: db.users.find(u => u.id === m?.userId)?.name || '',
      online: agents.has(mid), outdated: !!m && !m.features?.includes('alerts'), error: a.errors?.[mid] || null, seenAt: a.seen[mid] || null, ack: a.acks[mid] || null };
  });
  res.json({ ...alertSummary(a), rows, imageData: a.image ? `data:image/${a.image.slice(1)};base64,` + alertMsg(a).image : null });
});
app.post('/api/alerts', (req, res) => {
  const { title = '', text = '', image, target = 'all' } = req.body;
  if (!String(title).trim()) return res.status(400).json({ error: 'Informe o título' });
  const img = image && /^data:image\/(jpeg|png);base64,(.+)$/.exec(image);
  if (image && !img) return res.status(400).json({ error: 'Imagem deve ser JPG ou PNG' });
  const targets = db.machines.filter(m => target === 'all' || (target.startsWith('ou:') && (m.ou || '') === target.slice(3)) || target === 'm:' + m.id).map(m => m.id);
  if (!targets.length) return res.status(400).json({ error: 'Nenhum computador nesse destino' });
  const a = { id: id(), title: String(title).trim().slice(0, 120), text: String(text).slice(0, 5000), image: img ? (img[1] === 'png' ? '.png' : '.jpg') : null,
    minSeconds: Math.min(Math.max(parseInt(req.body.minSeconds) || 0, 0), 600), createdAt: now(), by: adminName(req.adminId),
    targetLabel: target === 'all' ? 'Todos os computadores' : target.startsWith('ou:') ? `Unidade ${target.slice(3) || 'sem unidade'}` : db.machines.find(m => 'm:' + m.id === target)?.alias || db.machines.find(m => 'm:' + m.id === target)?.info?.hostname,
    targets, acks: {}, seen: {} };
  if (img) { fs.mkdirSync(ALERT_DIR, { recursive: true }); fs.writeFileSync(path.join(ALERT_DIR, a.id + a.image), Buffer.from(img[2], 'base64')); }
  (db.alerts ||= []).push(a);
  save();
  targets.forEach(pushAlerts);
  res.json(alertSummary(a));
});
app.delete('/api/alerts/:id', (req, res) => { // cancel: closes it where still open; the report so far is kept
  const a = find('alerts', req, res); if (!a) return;
  a.canceled = now();
  save();
  a.targets.forEach(mid => send(agents.get(mid), { type: 'alert_cancel', id: a.id }));
  res.json({ ok: true });
});
function alertEvent(m, msg) {
  const a = (db.alerts || []).find(x => x.id === msg.id);
  if (!a || !a.targets.includes(m.id)) return;
  if (msg.type === 'alert_error') (a.errors ||= {})[m.id] = String(msg.error || '').slice(0, 300);
  else a.seen[m.id] ||= now();
  if (msg.type === 'alert_ack' && !a.acks[m.id]) a.acks[m.id] = { at: now(), winUser: String(msg.winUser || '').slice(0, 80), seconds: Number(msg.seconds) || 0 };
  save();
  notifyAdmins();
}
app.delete('/api/machines/:id', (req, res) => {
  db.machines = db.machines.filter(m => m.id !== req.params.id);
  agents.get(req.params.id)?.close();
  save();
  res.json({ ok: true });
});
// Windows local accounts ("Diretório"): the panel asks, the machine's agent (running as SYSTEM) does it and answers
const WIN_OPS = ['list', 'create', 'password', 'enable', 'disable', 'unlock', 'admin', 'delete'];
const pendingWin = new Map(); // reqId -> { res, machineId, adminId, op, args }
app.post('/api/machines/:id/winusers', (req, res) => {
  const m = find('machines', req, res); if (!m) return;
  const agent = agents.get(m.id);
  if (!agent) return res.status(409).json({ error: 'Máquina offline' });
  const { op, ...args } = req.body;
  if (!WIN_OPS.includes(op)) return res.status(400).json({ error: 'Operação inválida' });
  if (!m.features?.includes('winusers')) // older agents ignore the command silently
    return res.status(409).json({ error: 'O agente desta máquina é de uma versão antiga e não sabe gerenciar contas do Windows. Publique o agente novo em Implantação e espere ele se atualizar (a máquina reconecta sozinha).' });
  const reqId = id();
  const p = { res, machineId: m.id, adminId: req.adminId, op, args };
  p.timer = setTimeout(() => { pendingWin.delete(reqId); winAudit(m, p, 'A máquina não respondeu em 30 s'); res.status(504).json({ error: 'A máquina não respondeu a tempo' }); }, 30000);
  pendingWin.set(reqId, p);
  send(agent, { type: 'winusers', reqId, op, args });
});
app.get('/api/audit', (req, res) => res.json((db.audit || []).slice(-300).reverse()));
function winAudit(m, p, error) { // who did what where; never the password
  if (p.op === 'list') return;
  (db.audit ||= []).push({ at: now(), admin: adminName(p.adminId), machineId: m.id, machine: m.alias || m.info?.hostname || m.id, op: p.op,
    account: p.args.name, detail: p.op === 'admin' ? (p.args.on ? 'on' : 'off') : null, ok: !error, error });
  db.audit = db.audit.slice(-2000);
  save();
}
function winResult(m, msg) {
  const p = pendingWin.get(msg.reqId);
  if (!p || p.machineId !== m.id) return; // only the machine that was asked may answer
  clearTimeout(p.timer);
  pendingWin.delete(msg.reqId);
  winAudit(m, p, msg.ok ? null : String(msg.error || 'Falha na máquina'));
  msg.ok ? p.res.json(msg.data) : p.res.status(400).json({ error: String(msg.error || 'Falha na máquina') });
}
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
const STATUSES = ['aberto', 'em_atendimento', 'fechado'];
app.get('/api/tickets', (req, res) => res.json(db.tickets));

// reports: ?from=YYYY-MM-DD&to=YYYY-MM-DD (by ticket creation date, inclusive)
function period(q) {
  const ok = d => /^\d{4}-\d{2}-\d{2}$/.test(d || '');
  const to = ok(q.to) ? q.to : now().slice(0, 10);
  const from = ok(q.from) ? q.from : new Date(Date.parse(to) - 29 * DAY).toISOString().slice(0, 10);
  return [from, to + 'T99']; // 'T99' sorts after any time on the last day
}
const MIN = (a, b) => `(julianday(${b}) - julianday(${a})) * 1440`;
app.get('/api/reports', (req, res) => {
  const p = period(req.query), W = 'WHERE created_at >= ? AND created_at <= ?';
  const q = (s, ...a) => sql.prepare(s).all(...p, ...a);
  res.json({
    from: p[0], to: p[1].slice(0, 10),
    summary: q(`SELECT COUNT(*) total, SUM(status='fechado') closed, SUM(status!='fechado') open, SUM(assigned_to IS NULL AND status!='fechado') unassigned,
      AVG(${MIN('created_at', 'first_response_at')}) firstResponseMin, AVG(${MIN('created_at', 'closed_at')}) resolutionMin FROM tickets ${W}`)[0],
    byStatus: q(`SELECT status, COUNT(*) n FROM tickets ${W} GROUP BY status`),
    byTech: q(`SELECT COALESCE(assigned_name, '(sem responsável)') name, COUNT(*) total, SUM(status='fechado') closed,
      AVG(${MIN('created_at', 'first_response_at')}) firstResponseMin, AVG(${MIN('created_at', 'closed_at')}) resolutionMin FROM tickets ${W} GROUP BY 1 ORDER BY total DESC`),
    byUser: q(`SELECT COALESCE(user_name, '(sem usuário)') name, COUNT(*) total, SUM(status!='fechado') open FROM tickets ${W} GROUP BY 1 ORDER BY total DESC LIMIT 20`),
    byMachine: q(`SELECT COALESCE(machine_name, machine_id) name, COUNT(*) total FROM tickets ${W} GROUP BY 1 ORDER BY total DESC LIMIT 20`),
    byDay: q(`SELECT substr(created_at,1,10) day, COUNT(*) opened, SUM(status='fechado') closed FROM tickets ${W} GROUP BY 1 ORDER BY 1`),
  });
});
const csvCell = v => v == null ? '' : /[";\n]/.test(String(v)) ? `"${String(v).replace(/"/g, '""')}"` : String(v);
app.get('/api/reports/chamados.csv', (req, res) => {
  const rows = sql.prepare(`SELECT number, title, status, user_name, machine_name, assigned_name, created_at, first_response_at, closed_at,
    ROUND(${MIN('created_at', 'closed_at')}) resolution_min, (SELECT COUNT(*) FROM messages WHERE ticket_id = id) messages
    FROM tickets WHERE created_at >= ? AND created_at <= ? ORDER BY number`).all(...period(req.query));
  const head = ['Número', 'Assunto', 'Status', 'Usuário', 'Máquina', 'Responsável', 'Aberto em', 'Primeira resposta', 'Fechado em', 'Tempo de solução (min)', 'Mensagens'];
  res.setHeader('Content-Type', 'text/csv; charset=utf-8');
  res.setHeader('Content-Disposition', 'attachment; filename="chamados.csv"');
  res.send('\ufeff' + [head, ...rows.map(Object.values)].map(r => r.map(csvCell).join(';')).join('\r\n')); // BOM + ';' so Excel pt-BR opens it right
});
app.put('/api/tickets/:id', (req, res) => {
  const t = find('tickets', req, res); if (!t) return;
  if (req.body.status && !STATUSES.includes(req.body.status)) return res.status(400).json({ error: 'Status inválido' });
  if (req.body.status) {
    if (req.body.status === 'fechado' && t.status !== 'fechado') t.closedAt = now();
    if (req.body.status !== 'fechado') t.closedAt = null;
    t.status = req.body.status;
  }
  if ('assignedTo' in req.body) {
    t.assignedTo = req.body.assignedTo || null;
    if (t.assignedTo) [...adminSockets].filter(w => w.adminId === t.assignedTo)
      .forEach(w => send(w, { type: 'dispatch', machineId: t.machineId, ticketId: t.id, by: adminName(req.adminId) }));
  }
  t.updatedAt = now();
  saveTicket(t);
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

// any unexpected failure answers JSON so the panel can show it (express would send an HTML page)
app.use((err, req, res, next) => {
  console.error(req.method, req.path, err);
  res.status(err.status || 500).json({ error: `Erro no servidor: ${err.message}` });
});

// ---------- WebSocket ----------
const server = TLS
  ? https.createServer({ cert: fs.readFileSync(TLS_CERT), key: fs.readFileSync(TLS_KEY) }, app)
  : http.createServer(app);
const wss = new WebSocketServer({ server, path: '/ws', maxPayload: 60 * 1024 * 1024 });

// keepalive: routers/port redirects drop idle TCP; also detects dead peers in ~60s
setInterval(() => wss.clients.forEach(ws => {
  if (ws.alive === false) return ws.terminate();
  ws.alive = false;
  ws.ping();
}), 30000).unref();

wss.on('connection', (ws, req) => {
  ws.alive = true;
  ws.on('pong', () => { ws.alive = true; });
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
    const adminId = sessionAdmin(msg.token);
    if (!adminId) return send(ws, { type: 'error', error: 'Token inválido' }) || ws.close();
    Object.assign(ws, { role: 'admin', adminId });
    adminSockets.add(ws);
    send(ws, { type: 'welcome' });
    if (updates.admin) send(ws, { type: 'update', sha256: updates.admin.sha256 });
    return;
  }
  if (msg.role === 'agent') {
    let m = msg.token && db.machines.find(x => x.token === msg.token);
    if (!m) {
      if (msg.enrollKey !== ENROLL_KEY) {
        // e.g. a machine removed by mistake whose config.json has an old key: an admin can let it back in from the panel
        if (msg.token) pendingAgents.set(msg.token, { key: pendingAgents.get(msg.token)?.key || id(), info: msg.info || {}, ip, at: now() });
        return send(ws, { type: 'error', error: 'Chave de registro inválida — peça ao suporte para aprovar este computador no painel' }) || ws.close();
      }
      m = { id: id(), token: crypto.randomBytes(24).toString('hex'), userId: null, createdAt: now() };
      db.machines.push(m);
    }
    Object.assign(m, { info: msg.info || {}, features: msg.features || [], ip, lastSeen: now() });
    save();
    agents.get(m.id)?.close();
    Object.assign(ws, { role: 'agent', machineId: m.id });
    agents.set(m.id, ws);
    send(ws, { type: 'welcome', machineId: m.id, token: m.token, chat: db.chats[m.id] || [] });
    if (updates.agent) send(ws, { type: 'update', sha256: updates.agent.sha256 });
    pushAgentState(m.id);
    pushAlerts(m.id);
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
    case 'winusers_result':
      winResult(m, msg);
      break;
    case 'alert_seen':
    case 'alert_error':
    case 'alert_ack':
      alertEvent(m, msg);
      break;
    case 'session_stop': // the user ended the remote access from the agent window
      send(remote.get(m.id), { type: 'session_end', machineId: m.id, reason: 'O usuário encerrou o acesso', final: true });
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
      if (remote.has(msg.machineId) && !owns) return send(ws, { type: 'session_end', machineId: msg.machineId, reason: 'Outro administrador já está conectado', final: true });
      remote.set(msg.machineId, ws);
      send(agent, { type: 'session_start', admin: name, acks: !!msg.acks });
      notifyAdmins();
      break;
    case 'session_stop':
      if (owns) { remote.delete(msg.machineId); send(agent, { type: 'session_stop' }); notifyAdmins(); }
      break;
    case 'frame_ack':
      if (owns) send(agent, { type: 'frame_ack' });
      break;
    case 'input':
    case 'file':
      if (owns || msg.type === 'file') send(agent, { ...msg, from: name });
      break;
  }
}

server.listen(PORT, () => console.log(`UpDown Suporte em ${TLS ? 'https' : 'http (sem criptografia!)'}://0.0.0.0:${PORT}  (chave de registro dos agentes: ${ENROLL_KEY === 'troque-esta-chave' ? 'padrão, defina ENROLL_KEY' : 'ENROLL_KEY'})`));
module.exports = server;
