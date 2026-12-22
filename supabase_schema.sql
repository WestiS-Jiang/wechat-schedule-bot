-- 微信自动排班机器人 Supabase 云端漫游建表脚本（已通过 RLS 安全加固）
-- 说明：所有业务表均启用 RLS，仅当请求头 x-bot-secret 匹配对应 workspace_id 的 SHA-256 哈希时才允许读写。

CREATE SCHEMA IF NOT EXISTS private;
REVOKE ALL ON SCHEMA private FROM PUBLIC;
GRANT USAGE ON SCHEMA private TO anon, authenticated;

CREATE TABLE IF NOT EXISTS private.workspace_secrets (
    workspace_id text PRIMARY KEY,
    secret_hash text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
REVOKE ALL ON TABLE private.workspace_secrets FROM PUBLIC, anon, authenticated;

CREATE OR REPLACE FUNCTION private.is_valid_workspace_request(target_workspace text)
RETURNS boolean
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = private, pg_catalog
AS $$
    SELECT EXISTS (
        SELECT 1
        FROM private.workspace_secrets ws
        WHERE ws.workspace_id = target_workspace
          AND ws.secret_hash = encode(
              sha256(
                  convert_to(
                      coalesce(
                          (current_setting('request.headers', true)::jsonb ->> 'x-bot-secret'),
                          ''
                      ),
                      'UTF8'
                  )
              ),
              'hex'
          )
    );
$$;
REVOKE ALL ON FUNCTION private.is_valid_workspace_request(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION private.is_valid_workspace_request(text) TO anon, authenticated;

CREATE TABLE IF NOT EXISTS public.bot_config (
    workspace_id text PRIMARY KEY,
    roster jsonb NOT NULL DEFAULT '{"stores": {}, "employees": []}'::jsonb,
    settings jsonb NOT NULL DEFAULT '{"onboarded": false}'::jsonb,
    active_week text NOT NULL DEFAULT '',
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS public.weekly_availability (
    workspace_id text NOT NULL,
    week_id text NOT NULL,
    employees jsonb NOT NULL DEFAULT '{}'::jsonb,
    private_reminded jsonb NOT NULL DEFAULT '{}'::jsonb,
    group_reminded_at timestamptz,
    processed_offline_hashes jsonb NOT NULL DEFAULT '{}'::jsonb,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, week_id)
);

CREATE TABLE IF NOT EXISTS public.schedules (
    workspace_id text NOT NULL,
    week_id text NOT NULL,
    version integer NOT NULL CHECK (version > 0),
    status text NOT NULL DEFAULT 'draft',
    payload jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, week_id, version)
);

CREATE TABLE IF NOT EXISTS public.rate_state (
    workspace_id text PRIMARY KEY,
    timestamps jsonb NOT NULL DEFAULT '[]'::jsonb,
    updated_at timestamptz NOT NULL DEFAULT now()
);

GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE
    public.bot_config,
    public.weekly_availability,
    public.schedules,
    public.rate_state
TO anon, authenticated;

ALTER TABLE public.bot_config ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.weekly_availability ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.schedules ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.rate_state ENABLE ROW LEVEL SECURITY;
