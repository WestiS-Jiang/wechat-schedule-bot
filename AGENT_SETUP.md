# AI Agent Automated Setup Runbook (`AGENT_SETUP.md`)

> **Target Audience**: Coding & Operations AI Agents (Cursor, Codex, Claude Code, Antigravity, OpenCode, etc.) asked by a user to install, configure, and verify this repository on their machine.
> Follow this runbook **step-by-step and deterministically**. Do not improvise workarounds that violate the Hard Safety Rules below.

---

## 0. Hard Safety Rules (MUST OBEY)

1. **NEVER fabricate secrets or user identities**: Do NOT invent `DEEPSEEK_API_KEY`, `SUPABASE_URL`, `SUPABASE_KEY`, `SUPABASE_BOT_SECRET`, or `ADMIN_WX_NAME`. Always ask the user for required credentials (except `SUPABASE_BOT_SECRET`, which may be cryptographically generated with `secrets.token_urlsafe(32)` when provisioning Supabase).
2. **NEVER send real WeChat messages during setup**: Do NOT start the live WeChat bot (`python -m schedule_bot.main` without `--check-wx`, or clicking "启动按需排班 / 启动全天候待机" in the web UI) until the user has explicitly confirmed `ADMIN_WX_NAME` and instructed you to start.
3. **NEVER leak secrets**: Do NOT echo `DEEPSEEK_API_KEY` or `SUPABASE_BOT_SECRET` in terminal logs, chat summaries, or git commits. Ensure `.env` and `supabase_init_ready.sql` remain untracked (`.gitignore` already excludes them).
4. **NEVER pre-populate demo stores or employees**: Keep `schedule_bot/data/roster.json` empty (`{"stores": {}, "employees": []}`) for a fresh installation. The owner configures real stores and staff via WeChat chat on first launch.

---

## 1. Step 1 — Read-Only Environment Inspection

Run the zero-dependency inspector first (uses only Python stdlib, modifies nothing):

```bash
python bootstrap.py --check-only
```

> On Windows PowerShell where `python` may point to Python 3.13+, `bootstrap.py` itself still runs on any Python 3.10+ and will automatically locate Python 3.10–3.12 when creating `.venv`.

Inspect the JSON output:
- `os`: `"Windows"` | `"Darwin"` | `"Linux"`
- `wechat.installed`, `wechat.running`, `wechat.version`, `wechat.major_branch` (`"3.9"` | `"4.x"` | `"other"` | `"none"`)
- `wechat.pending_v4_update`: `true` means a pending 4.x upgrade folder exists in the WeChat install directory
- `deepseek_ok`, `admin_wx_name`, `storage_backend`, `supabase_ok`

---

## 2. Step 2 — Install Virtual Environment & Matching Driver

Run non-interactive environment provisioning:

```bash
python bootstrap.py --non-interactive
```

What this automatically handles:
1. Creates `.venv` using a compatible Python `3.10–3.12` interpreter if available.
2. Installs core dependencies (`openai`, `openpyxl`, `Pillow`, `schedule`, `python-dotenv`, plus `pywin32` & `uiautomation` on Windows).
3. Branches automatically by OS & PC WeChat version:
   - **Windows + WeChat `3.9.x` (recommended)**: Installs `wxauto` from `git+https://github.com/cluic/wxauto.git` (requires `git` in `PATH`; if `git` is missing, inform the user to install Git for Windows or install `wxauto` manually).
     - If `wechat.pending_v4_update` is `true`, **explicitly warn the user NOT to click upgrade to WeChat 4.x** while using `wxauto`.
   - **Windows + WeChat `4.x`**: Attempts to install `wechatauto-replica`. Warn the user that PC WeChat 4.x UI automation is less stable than 3.9.x; offer the option to stay on 4.x, downgrade to 3.9.x, or use official WeCom (`WECOM_GUIDE.md`).
   - **macOS (`Darwin`) / Linux**: Skips `wxauto` (Windows UIAutomation only). Clearly inform the user that personal Mac WeChat automation is not yet supported, while the core scheduler, Excel/PNG exporter (with built-in macOS `PingFang.ttc` font support), Supabase sync, and official **WeCom channel** (`--transport wecom`, see `WECOM_GUIDE.md`) work natively on macOS/Linux.

---

## 3. Step 3 — Configure `.env` With User-Provided Values

Check `deepseek_ok` and `admin_wx_name` from Step 1. If either is missing or invalid, ask the user in a single concise message for:

1. **`DEEPSEEK_API_KEY`** (required — obtainable at `https://platform.deepseek.com`)
2. **`ADMIN_WX_NAME`** (required — the exact remark name / nickname of the manager inside the bot's WeChat account)
3. **Cloud roaming via Supabase?** (optional — default `local` if the user only uses one computer)

Write the validated values to `.env` in the repository root (create from `.env.example` if absent). Keep defaults:

```dotenv
DEEPSEEK_API_KEY=<user_provided_key>
DEEPSEEK_BASE_URL=https://api.deepseek.com
DEEPSEEK_MODEL=deepseek-chat
ADMIN_WX_NAME=<user_provided_admin_name>
STARTUP_MODE=ondemand
ONDEMAND_COUNTDOWN_SECONDS=60
STORAGE_BACKEND=local
```

---

## 4. Step 4 — Optional: Provision Supabase Cloud Roaming

Only execute this step if the user opted in to Supabase cross-computer sync (`STORAGE_BACKEND=supabase`).

### Path A — Agent has a connected Supabase MCP / CLI
1. Create or select the user's Supabase project and collect `SUPABASE_URL` and Publishable/Anon `SUPABASE_KEY`.
2. Generate a strong random `SUPABASE_BOT_SECRET` (e.g. `secrets.token_urlsafe(32)`) and compute its SHA-256 hex digest.
3. Apply `supabase_schema.sql` as a migration, then register `(workspace_id, secret_hash)` in `private.workspace_secrets`:
   ```sql
   INSERT INTO private.workspace_secrets (workspace_id, secret_hash)
   VALUES ('default', '<sha256_hex>')
   ON CONFLICT (workspace_id) DO UPDATE SET secret_hash = EXCLUDED.secret_hash;
   ```
4. Save `STORAGE_BACKEND=supabase`, `SUPABASE_URL`, `SUPABASE_KEY`, `SUPABASE_BOT_SECRET`, and `SUPABASE_WORKSPACE_ID=default` into `.env`.

### Path B — No Supabase MCP (User uses Supabase Web Dashboard)
1. Ask the user for `SUPABASE_URL` and `SUPABASE_KEY` (Publishable Key).
2. Generate a random `SUPABASE_BOT_SECRET` and create `supabase_init_ready.sql` using Python:
   ```bash
   python -c "import secrets, bootstrap; s=secrets.token_urlsafe(32); _, p=bootstrap.generate_supabase_ready_sql('default', s); print('SQL:', p)"
   ```
   (Save the generated `s` directly into `.env` without printing the secret to chat.)
3. Instruct the user to paste `supabase_init_ready.sql` into **Supabase Dashboard → SQL Editor → Run**, then wait for confirmation before verifying.

---

## 5. Step 5 — Verification Checklist (Zero Risk, Read-Only)

Run the health check again:

```bash
python bootstrap.py --check-only
```

Verify every required field:
- `venv_exists`: `true`
- `deepseek_ok`: `true`
- `admin_wx_name`: non-empty and matches user confirmation
- If `storage_backend == "supabase"`: `supabase_ok` must be `true`

Optional Windows read-only WeChat binding check (only if PC WeChat is currently logged in; **sends ZERO messages**):

```powershell
.\.venv\Scripts\python.exe -m schedule_bot.main --check-wx
```

Confirm it prints the logged-in WeChat account nickname and exits with code `0`.

---

## 6. Step 6 — Hand Over to User via Clean Production Launcher

Start the standalone production launcher (NOT any dev/eval workbench) or tell the user to double-click `一键安装与启动.bat`:

```powershell
# Windows
.\.venv\Scripts\python.exe -m schedule_bot.launcher --host 127.0.0.1 --port 8780
```

```bash
# macOS / Linux
./.venv/bin/python -m schedule_bot.launcher --host 127.0.0.1 --port 8780
```

Report concisely to the user:
1. Detected OS, Python version, WeChat version & installed driver.
2. Verification status of DeepSeek API and storage backend (`local` or `supabase`).
3. The launcher URL (`http://127.0.0.1:8780`) and instructions to choose either **按需排班模式 (60s 倒计时)** or **全天候待机模式** once they are ready.
4. Remind them that first launch will send a 3-step chat onboarding guide to `ADMIN_WX_NAME` in WeChat.
