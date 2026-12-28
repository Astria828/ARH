-- ARH business store schema version 1.
-- Old teaching columns (repo_url, pr_url, thread_messages) are not created.

CREATE TABLE settings (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE model_profiles (
  profile_id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  provider TEXT NOT NULL CHECK (provider IN ('openai', 'custom')),
  protocol TEXT NOT NULL CHECK (protocol IN ('openai_chat_completions')),
  base_url TEXT NOT NULL,
  model TEXT NOT NULL,
  api_key_ref TEXT,
  api_key_hint TEXT,
  capabilities TEXT NOT NULL,
  request_options TEXT NOT NULL,
  test_status TEXT NOT NULL CHECK (test_status IN ('untested', 'passed', 'failed')),
  test_detail TEXT,
  enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
  deletion_pending INTEGER NOT NULL DEFAULT 0 CHECK (deletion_pending IN (0, 1)),
  deletion_error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE projects (
  project_id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  root_path TEXT NOT NULL,
  root_path_key TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('active', 'archived')),
  default_model_profile_id TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  archived_at TEXT,
  FOREIGN KEY (default_model_profile_id) REFERENCES model_profiles(profile_id) ON DELETE SET NULL
);

CREATE UNIQUE INDEX idx_projects_root_path_key ON projects(root_path_key);

CREATE TABLE threads (
  thread_id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL,
  title TEXT NOT NULL,
  first_prompt TEXT,
  model_profile_id TEXT,
  latest_run_id TEXT,
  latest_run_status TEXT CHECK (
    latest_run_status IS NULL
    OR latest_run_status IN (
      'queued', 'running', 'cancelling', 'completed', 'failed', 'cancelled', 'interrupted'
    )
  ),
  deletion_pending INTEGER NOT NULL DEFAULT 0 CHECK (deletion_pending IN (0, 1)),
  deletion_error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT,
  FOREIGN KEY (model_profile_id) REFERENCES model_profiles(profile_id) ON DELETE SET NULL
);

CREATE INDEX idx_threads_project_updated ON threads(project_id, updated_at DESC);

CREATE TABLE runs (
  run_id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL,
  thread_id TEXT NOT NULL,
  parent_run_id TEXT,
  client_request_id TEXT NOT NULL,
  status TEXT NOT NULL CHECK (
    status IN ('queued', 'running', 'cancelling', 'completed', 'failed', 'cancelled', 'interrupted')
  ),
  task_kind TEXT NOT NULL CHECK (
    task_kind IN ('qa', 'inspect', 'analysis', 'planning', 'coding', 'review', 'sync')
  ),
  permission_mode TEXT NOT NULL CHECK (permission_mode IN ('read', 'write')),
  prompt TEXT NOT NULL,
  model_profile_id TEXT,
  model_snapshot TEXT NOT NULL,
  queued_reason TEXT,
  error TEXT,
  last_seq INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  started_at TEXT,
  finished_at TEXT,
  updated_at TEXT NOT NULL,
  FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT,
  FOREIGN KEY (thread_id) REFERENCES threads(thread_id) ON DELETE CASCADE,
  FOREIGN KEY (parent_run_id) REFERENCES runs(run_id) ON DELETE SET NULL,
  FOREIGN KEY (model_profile_id) REFERENCES model_profiles(profile_id) ON DELETE SET NULL
);

CREATE UNIQUE INDEX idx_runs_client_request_id ON runs(client_request_id);
CREATE UNIQUE INDEX idx_runs_active_thread
  ON runs(thread_id)
  WHERE status IN ('queued', 'running', 'cancelling');
CREATE INDEX idx_runs_project_created ON runs(project_id, created_at DESC);
CREATE INDEX idx_runs_thread_created ON runs(thread_id, created_at DESC);

CREATE TABLE run_events (
  event_id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL,
  thread_id TEXT NOT NULL,
  run_id TEXT NOT NULL,
  step_id TEXT NOT NULL,
  seq INTEGER NOT NULL,
  kind TEXT NOT NULL,
  status TEXT,
  title TEXT,
  payload TEXT NOT NULL,
  truncated INTEGER NOT NULL DEFAULT 0 CHECK (truncated IN (0, 1)),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT,
  FOREIGN KEY (thread_id) REFERENCES threads(thread_id) ON DELETE CASCADE,
  FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE,
  UNIQUE (run_id, step_id),
  UNIQUE (run_id, seq)
);

CREATE INDEX idx_run_events_thread ON run_events(thread_id);

CREATE TABLE thread_plans (
  plan_id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL,
  thread_id TEXT NOT NULL,
  run_id TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('ready', 'superseded')),
  prompt TEXT NOT NULL,
  plan_text TEXT NOT NULL,
  plan_path TEXT,
  created_at TEXT NOT NULL,
  FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT,
  FOREIGN KEY (thread_id) REFERENCES threads(thread_id) ON DELETE CASCADE,
  FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE
);

CREATE INDEX idx_thread_plans_thread_created ON thread_plans(thread_id, created_at DESC);

CREATE TABLE review_findings (
  finding_id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL,
  thread_id TEXT NOT NULL,
  run_id TEXT NOT NULL,
  file TEXT NOT NULL,
  line INTEGER,
  severity TEXT NOT NULL,
  title TEXT NOT NULL,
  description TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('open', 'resolved', 'dismissed')),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT,
  FOREIGN KEY (thread_id) REFERENCES threads(thread_id) ON DELETE CASCADE,
  FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE
);

CREATE INDEX idx_review_findings_run ON review_findings(run_id);

CREATE TABLE change_sets (
  change_set_id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  project_id TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('pending', 'ready', 'failed', 'empty')),
  baseline_kind TEXT NOT NULL CHECK (baseline_kind IN ('git', 'files')),
  baseline_json TEXT,
  coverage_note TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE,
  FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE RESTRICT
);

CREATE UNIQUE INDEX idx_change_sets_run ON change_sets(run_id);

CREATE TABLE change_set_files (
  id TEXT PRIMARY KEY,
  change_set_id TEXT NOT NULL,
  path TEXT NOT NULL,
  change_type TEXT NOT NULL CHECK (change_type IN ('added', 'modified', 'deleted')),
  additions INTEGER,
  deletions INTEGER,
  content_kind TEXT NOT NULL CHECK (content_kind IN ('text', 'binary', 'truncated', 'skipped')),
  before_path TEXT,
  after_path TEXT,
  skip_reason TEXT,
  FOREIGN KEY (change_set_id) REFERENCES change_sets(change_set_id) ON DELETE CASCADE
);

CREATE INDEX idx_change_set_files_change_set ON change_set_files(change_set_id);

CREATE TABLE project_permissions (
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL,
  path TEXT NOT NULL,
  mode TEXT NOT NULL CHECK (mode IN ('read', 'write')),
  created_at TEXT NOT NULL,
  FOREIGN KEY (project_id) REFERENCES projects(project_id) ON DELETE CASCADE
);

CREATE INDEX idx_project_permissions_project ON project_permissions(project_id);
