-- 基线（2026-12-05 收拢，#171）：原来启动时各存储自己跑的建表语句，原样搬到这里。
-- 都带 IF NOT EXISTS：在已经建好的库上跑一遍什么也不改，只记下版本；新库从这里建全。
-- 以后改表加 0002、0003……，不改这个文件（跑过的改了内容起不来，见 app/migrations/__init__.py）。

-- ---- 运行记录（原 app/api/run_store.py）----
CREATE TABLE IF NOT EXISTS runs (
    id text PRIMARY KEY, seq bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    thread_id text NOT NULL, kind text NOT NULL, turn_id text, status text NOT NULL,
    created_at timestamptz NOT NULL, started_at timestamptz, ended_at timestamptz,
    error_type text, error text, traceback text, version text);
CREATE INDEX IF NOT EXISTS runs_thread_idx ON runs (thread_id, seq);
CREATE INDEX IF NOT EXISTS runs_status_idx ON runs (status, seq);
CREATE INDEX IF NOT EXISTS runs_turn_idx ON runs (turn_id, seq);  -- 算额度时查一轮最后一次执行的状态（见 app.quota）

CREATE TABLE IF NOT EXISTS pending_messages (
    thread_id text NOT NULL, mode text NOT NULL, text text NOT NULL, created_at timestamptz NOT NULL, updated_at timestamptz NOT NULL,
    thinking boolean, PRIMARY KEY (thread_id, mode));
ALTER TABLE pending_messages ADD COLUMN IF NOT EXISTS thinking boolean;  -- 2026-11-05 加的
-- 2026-11-10 到 11-11 这张表还有一列 work（排着的那句是不是 Work）：模式改成按对话定以后不用了，建好的表里那一列留着不管

CREATE TABLE IF NOT EXISTS thread_owners (thread_id text PRIMARY KEY, owner text NOT NULL, created_at timestamptz NOT NULL);
CREATE INDEX IF NOT EXISTS thread_owners_owner_idx ON thread_owners (owner);
ALTER TABLE thread_owners ADD COLUMN IF NOT EXISTS pinned_at timestamptz;  -- 2026-11-07 加的置顶
ALTER TABLE thread_owners ADD COLUMN IF NOT EXISTS unread integer NOT NULL DEFAULT 0;  -- 2026-11-13 加的未读
ALTER TABLE thread_owners ADD COLUMN IF NOT EXISTS notice jsonb;
ALTER TABLE thread_owners ADD COLUMN IF NOT EXISTS summary jsonb;  -- 2026-11-13 加的列表里算好的那几项；老对话是空的，第一次取列表时算
ALTER TABLE thread_owners ADD COLUMN IF NOT EXISTS summary_rev integer NOT NULL DEFAULT 0;

-- ---- 成本账（原 app/costs.py）----
CREATE TABLE IF NOT EXISTS model_costs (
    seq BIGSERIAL PRIMARY KEY,
    started_at TIMESTAMPTZ NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    purpose TEXT NOT NULL,
    thread_id TEXT,
    turn_id TEXT,
    owner TEXT,
    status TEXT NOT NULL,
    input_tokens INTEGER,
    cached_tokens INTEGER,
    output_tokens INTEGER,
    yuan DOUBLE PRECISION,
    billed DOUBLE PRECISION,
    rate JSONB,
    version TEXT
);
CREATE INDEX IF NOT EXISTS model_costs_started ON model_costs (started_at);
CREATE INDEX IF NOT EXISTS model_costs_turn ON model_costs (thread_id, turn_id);
ALTER TABLE model_costs ADD COLUMN IF NOT EXISTS owner TEXT;  -- 2026-11-06 加的（额度按人算）
CREATE INDEX IF NOT EXISTS model_costs_owner ON model_costs (owner, started_at);
-- 2026-11-09 加的：算给用户的（免费额度按正常价）。之前的行是空的，额度按 yuan 算（免费额度的那些就是 0）
ALTER TABLE model_costs ADD COLUMN IF NOT EXISTS billed DOUBLE PRECISION;

-- ---- 额度重置（原 app/quota.py）----
CREATE TABLE IF NOT EXISTS quota_resets (owner text NOT NULL, at timestamptz NOT NULL, by text NOT NULL);
CREATE INDEX IF NOT EXISTS quota_resets_owner ON quota_resets (owner, at);

-- ---- 免费额度用完的模型（原 app/free_used_up.py）----
CREATE TABLE IF NOT EXISTS free_used_up (model text NOT NULL, until date NOT NULL, at timestamptz NOT NULL, PRIMARY KEY (model, until));

-- ---- 文件（原 app/files/store.py）----
CREATE TABLE IF NOT EXISTS files (
    id text PRIMARY KEY, seq bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    owner text NOT NULL, workspace_id text, origin text NOT NULL, kind text NOT NULL,
    name text NOT NULL, type text NOT NULL, size bigint NOT NULL, storage text NOT NULL,
    status text NOT NULL, error text NOT NULL DEFAULT '', meta jsonb NOT NULL DEFAULT '{}',
    version integer NOT NULL DEFAULT 1, prev_id text, created_at timestamptz NOT NULL);
CREATE INDEX IF NOT EXISTS files_workspace_idx ON files (workspace_id);
CREATE INDEX IF NOT EXISTS files_owner_idx ON files (owner, created_at);
CREATE INDEX IF NOT EXISTS files_status_idx ON files (status);
CREATE TABLE IF NOT EXISTS file_parts (
    file_id text NOT NULL, n integer NOT NULL, title text NOT NULL, text text NOT NULL, PRIMARY KEY (file_id, n));
-- 2026-11-08 模型写的文件（Artifact）加的两列
ALTER TABLE files ADD COLUMN IF NOT EXISTS series_id text;
ALTER TABLE files ADD COLUMN IF NOT EXISTS turn_id text;

-- ---- 资料库的块（原 app/knowledge/store.py；向量维数是那里的 DIMS）----
-- dev 的两个库 11-09 已经建好扩展；灵稿连库的账号不是超级用户，扩展已有时这句不报错
CREATE EXTENSION IF NOT EXISTS vector;
CREATE TABLE IF NOT EXISTS kb_chunks (
    file_id text NOT NULL REFERENCES files (id) ON DELETE CASCADE, owner text NOT NULL, part integer NOT NULL, idx integer NOT NULL,
    name text NOT NULL, title text NOT NULL, content text NOT NULL, emb vector(1024) NOT NULL, tsv tsvector NOT NULL, model text NOT NULL,
    PRIMARY KEY (file_id, part, idx));
CREATE INDEX IF NOT EXISTS kb_chunks_owner_idx ON kb_chunks (owner);
CREATE INDEX IF NOT EXISTS kb_chunks_tsv_idx ON kb_chunks USING gin (tsv);

-- ---- 资料库（原 app/knowledge/libraries.py）----
CREATE TABLE IF NOT EXISTS kb_libraries (
    id text PRIMARY KEY, owner text NOT NULL, name text NOT NULL, description text NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL DEFAULT now());
CREATE UNIQUE INDEX IF NOT EXISTS kb_libraries_owner_name ON kb_libraries (owner, lower(name));
-- 11-10 以前每人一个库（workspace_id = 'kb:<账号>'），搬进“我的资料”；已经有叫这个名字的就搬进那个。
-- 原来每次起服务都搬一遍，现在跟着基线跑这最后一次
INSERT INTO kb_libraries (id, owner, name)
SELECT 'lib-' || substr(md5(random()::text || clock_timestamp()::text || owner), 1, 16), owner, '我的资料'
FROM (SELECT DISTINCT owner FROM files WHERE workspace_id = 'kb:' || owner) legacy
ON CONFLICT DO NOTHING;
UPDATE files f SET workspace_id = 'kb:' || l.id
FROM kb_libraries l
WHERE f.workspace_id = 'kb:' || f.owner AND l.owner = f.owner AND lower(l.name) = lower('我的资料');

-- ---- 定时任务（原 app/scheduled/store.py）----
CREATE TABLE IF NOT EXISTS scheduled_tasks (
    id text PRIMARY KEY, owner text NOT NULL, tier text NOT NULL, title text NOT NULL, prompt text NOT NULL,
    created_at timestamptz NOT NULL, updated_at timestamptz NOT NULL,
    cron text, once_at timestamptz, status text NOT NULL, paused_by text NOT NULL DEFAULT '',
    thread_id text, work boolean NOT NULL DEFAULT false, option text,
    next_at timestamptz, last_at timestamptz, last_status text NOT NULL DEFAULT '', failures integer NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS scheduled_tasks_owner_idx ON scheduled_tasks (owner, created_at);
CREATE INDEX IF NOT EXISTS scheduled_tasks_due_idx ON scheduled_tasks (next_at) WHERE status = 'active';
