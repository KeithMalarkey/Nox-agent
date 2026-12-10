PRAGMA journal_mode = WAL;
PRAGMA synchronous = FULL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS schema_version (
  version    INTEGER PRIMARY KEY,
  applied_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
  id           TEXT PRIMARY KEY,
  tier         TEXT NOT NULL DEFAULT 'normal',
  quota_tokens INTEGER NOT NULL DEFAULT 500000,
  created_at   INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
  id            TEXT PRIMARY KEY,
  user_id       TEXT NOT NULL,
  workspace     TEXT NOT NULL,
  tier          TEXT NOT NULL DEFAULT 'normal',
  status        TEXT NOT NULL,
  budget_total  INTEGER NOT NULL,
  budget_used   INTEGER NOT NULL DEFAULT 0,
  archived      INTEGER NOT NULL DEFAULT 0,
  archive_path  TEXT,
  created_at    INTEGER NOT NULL,
  updated_at    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id, status);

CREATE TABLE IF NOT EXISTS task_graphs (
  id         TEXT PRIMARY KEY,
  session_id TEXT NOT NULL,
  root_id    TEXT NOT NULL,
  created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_graphs_session ON task_graphs(session_id);

CREATE TABLE IF NOT EXISTS tasks (
  id            TEXT PRIMARY KEY,
  session_id    TEXT NOT NULL,
  graph_id      TEXT NOT NULL,
  parent_id     TEXT,
  title         TEXT NOT NULL,
  goal          TEXT,
  kind          TEXT NOT NULL,
  status        TEXT NOT NULL,
  priority      INTEGER NOT NULL DEFAULT 0,
  depth         INTEGER NOT NULL DEFAULT 0,
  image         TEXT,
  spec_json     TEXT,
  attempts_json TEXT,
  budget_used   INTEGER NOT NULL DEFAULT 0,
  container_id  TEXT,
  created_at    INTEGER NOT NULL,
  updated_at    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_session_status ON tasks(session_id, status);
CREATE INDEX IF NOT EXISTS idx_tasks_graph ON tasks(graph_id);

CREATE TABLE IF NOT EXISTS task_edges (
  graph_id TEXT NOT NULL,
  node_id  TEXT NOT NULL,
  dep_id   TEXT NOT NULL,
  PRIMARY KEY (graph_id, node_id, dep_id)
);

CREATE TABLE IF NOT EXISTS agents (
  id         TEXT PRIMARY KEY,
  session_id TEXT NOT NULL,
  task_id    TEXT,
  role       TEXT NOT NULL,
  model      TEXT,
  status     TEXT NOT NULL,
  created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agents_session ON agents(session_id);

CREATE TABLE IF NOT EXISTS events (
  seq            INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id       TEXT UNIQUE NOT NULL,
  session_id     TEXT NOT NULL,
  task_id        TEXT,
  agent_id       TEXT,
  type           TEXT NOT NULL,
  ts             INTEGER NOT NULL,
  correlation_id TEXT,
  payload_json   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_session_seq ON events(session_id, seq);
CREATE INDEX IF NOT EXISTS idx_events_task_seq    ON events(task_id, seq);

CREATE TABLE IF NOT EXISTS messages (
  id           TEXT PRIMARY KEY,
  session_id   TEXT NOT NULL,
  task_id      TEXT,
  agent_id     TEXT NOT NULL,
  turn         INTEGER,
  role         TEXT NOT NULL,
  content_json TEXT NOT NULL,
  created_at   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_agent ON messages(agent_id, id);

CREATE TABLE IF NOT EXISTS artifacts (
  id         TEXT PRIMARY KEY,
  session_id TEXT NOT NULL,
  task_id    TEXT NOT NULL,
  path       TEXT NOT NULL,
  sha256     TEXT NOT NULL,
  size       INTEGER,
  kind       TEXT,
  created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_artifacts_task ON artifacts(task_id);

CREATE TABLE IF NOT EXISTS permissions (
  id           TEXT PRIMARY KEY,
  session_id   TEXT NOT NULL,
  task_id      TEXT,
  kind         TEXT NOT NULL,
  request_json TEXT NOT NULL,
  response     TEXT,
  status       TEXT NOT NULL,
  expires_at   INTEGER,
  created_at   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_permissions_session ON permissions(session_id, status);

CREATE TABLE IF NOT EXISTS budget_accounts (
  scope           TEXT PRIMARY KEY,
  limit_tokens    INTEGER NOT NULL,
  used_tokens     INTEGER NOT NULL DEFAULT 0,
  reserved_tokens INTEGER NOT NULL DEFAULT 0,
  updated_at      INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS budget_reservations (
  id            TEXT PRIMARY KEY,
  session_id    TEXT NOT NULL,
  task_id       TEXT,
  agent_id      TEXT,
  amount        INTEGER NOT NULL,
  scopes_json   TEXT NOT NULL,
  status        TEXT NOT NULL,
  actual_tokens INTEGER,
  expires_at    INTEGER NOT NULL,
  created_at    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_budget_res_session ON budget_reservations(session_id, status);
CREATE INDEX IF NOT EXISTS idx_budget_res_expiry ON budget_reservations(status, expires_at);

CREATE TABLE IF NOT EXISTS checkpoints (
  id           TEXT PRIMARY KEY,
  session_id   TEXT NOT NULL,
  task_id      TEXT NOT NULL,
  agent_id     TEXT,
  role         TEXT,
  turn         INTEGER,
  payload_json TEXT NOT NULL,
  created_at   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_checkpoints_task ON checkpoints(task_id, role, created_at);

CREATE TABLE IF NOT EXISTS actions (
  id           TEXT PRIMARY KEY,
  session_id   TEXT NOT NULL,
  task_id      TEXT,
  agent_id     TEXT,
  tool         TEXT NOT NULL,
  args_json    TEXT NOT NULL,
  status       TEXT NOT NULL,
  result_json  TEXT,
  created_at   INTEGER NOT NULL,
  updated_at   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_actions_task ON actions(task_id, status);

CREATE TABLE IF NOT EXISTS alerts (
  id         TEXT PRIMARY KEY,
  session_id TEXT NOT NULL,
  task_id    TEXT,
  agent_id   TEXT,
  hook       TEXT NOT NULL,
  level      TEXT NOT NULL,
  payload    TEXT NOT NULL,
  created_at INTEGER NOT NULL
);

INSERT OR IGNORE INTO schema_version(version, applied_at) VALUES (1, 0);
