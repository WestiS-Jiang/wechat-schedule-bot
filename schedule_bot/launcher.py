"""纯净生产版排班启动台 Web 服务（仅面向日常使用，不含开发期评测与仿真模块）。

启动方式：
    python -m schedule_bot.launcher
    python -m schedule_bot.launcher --host 127.0.0.1 --port 8780
"""

from __future__ import annotations

import argparse
import hashlib
import json
import secrets
import threading
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import cloud_store, config, storage
from .llm_service import DeepSeekService
from .main import ScheduleBot, configure_logging
from .safety_guard import GuardedWeChatClient, MessageDebouncer, RateGovernor
from .wx_client import WxAutoClient

WEB_DIR = Path(__file__).resolve().parent / "web"
ROOT_DIR = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT_DIR / ".env"
SCHEMA_FILE = ROOT_DIR / "supabase_schema.sql"


def _read_env_dict(path: Path = ENV_FILE) -> dict[str, str]:
    result: dict[str, str] = {}
    if not path.exists():
        return result
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        result[k.strip()] = v.strip()
    return result


def _save_env_updates(updates: dict[str, str], path: Path = ENV_FILE) -> None:
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    seen: set[str] = set()
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k = stripped.split("=", 1)[0].strip()
            if k in updates:
                out.append(f"{k}={updates[k]}")
                seen.add(k)
                continue
        out.append(line)
    for k, v in updates.items():
        if k not in seen:
            out.append(f"{k}={v}")
    path.write_text("\n".join(out) + "\n", encoding="utf-8")


def _apply_runtime_config_from_env(env: dict[str, str]) -> None:
    """热更新内存中的 config 常量，保存配置后无需重启启动台进程即可生效。"""
    if "DEEPSEEK_API_KEY" in env:
        config.DEEPSEEK_API_KEY = env["DEEPSEEK_API_KEY"]
    if "ADMIN_WX_NAME" in env:
        config.ADMIN_WX_NAME = env["ADMIN_WX_NAME"]
    if "STORAGE_BACKEND" in env:
        config.STORAGE_BACKEND = env["STORAGE_BACKEND"].strip().lower() or "local"
    if "SUPABASE_URL" in env:
        config.SUPABASE_URL = env["SUPABASE_URL"].strip().rstrip("/")
    if "SUPABASE_KEY" in env:
        config.SUPABASE_KEY = env["SUPABASE_KEY"].strip()
    if "SUPABASE_BOT_SECRET" in env:
        config.SUPABASE_BOT_SECRET = env["SUPABASE_BOT_SECRET"].strip()
    if "SUPABASE_WORKSPACE_ID" in env:
        config.SUPABASE_WORKSPACE_ID = env["SUPABASE_WORKSPACE_ID"].strip() or "default"


def _probe_deepseek(api_key: str) -> tuple[bool, str]:
    key = (api_key or "").strip()
    if not key or key == "sk-your-deepseek-api-key":
        return False, "请填入有效的 DeepSeek API Key"
    req = urllib.request.Request(
        f"{config.DEEPSEEK_BASE_URL.rstrip('/')}/models",
        headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return (resp.status == 200), ("DeepSeek 连通测试通过！" if resp.status == 200 else f"HTTP {resp.status}")
    except urllib.error.HTTPError as exc:
        return False, "API Key 无效或已过期 (401)" if exc.code == 401 else f"HTTP {exc.code}"
    except Exception as exc:  # noqa: BLE001
        return False, f"网络异常: {exc}"


class ProductionBotController:
    """生产版真机数字员工控制器（支持按需 60s 倒计时 / 全天候待机 / 云端同步 / 在线改配置）。"""

    def __init__(self, env_path: Path = ENV_FILE) -> None:
        self._lock = threading.Lock()
        self.env_path = env_path
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._skip_event = threading.Event()
        self.state: str = "idle"  # idle | starting | countdown | running | error
        self.mode: str = config.STARTUP_MODE
        self.countdown_remaining: int = 0
        self.wx_nickname: str = ""
        self.last_error: str = ""
        self.last_sync_info: dict[str, Any] = {}

    def get_config_view(self) -> dict[str, Any]:
        env = _read_env_dict(self.env_path)
        key = env.get("DEEPSEEK_API_KEY", config.DEEPSEEK_API_KEY)
        key_set = bool(key and key != "sk-your-deepseek-api-key")
        masked = f"{key[:6]}...{key[-4:]}" if key_set and len(key) > 12 else ("已设置" if key_set else "")
        return {
            "deepseek_configured": key_set,
            "deepseek_masked": masked,
            "admin_wx_name": env.get("ADMIN_WX_NAME", config.ADMIN_WX_NAME),
            "storage_backend": env.get("STORAGE_BACKEND", config.STORAGE_BACKEND),
            "supabase_url": env.get("SUPABASE_URL", config.SUPABASE_URL),
            "supabase_key_set": bool(env.get("SUPABASE_KEY", config.SUPABASE_KEY)),
            "supabase_secret_set": bool(env.get("SUPABASE_BOT_SECRET", config.SUPABASE_BOT_SECRET)),
            "supabase_workspace": env.get("SUPABASE_WORKSPACE_ID", config.SUPABASE_WORKSPACE_ID),
        }

    def save_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        updates: dict[str, str] = {}
        raw_key = str(payload.get("deepseek_api_key") or "").strip()
        if raw_key:
            updates["DEEPSEEK_API_KEY"] = raw_key
        raw_admin = str(payload.get("admin_wx_name") or "").strip()
        if raw_admin:
            updates["ADMIN_WX_NAME"] = raw_admin

        backend = str(payload.get("storage_backend") or "local").strip().lower()
        updates["STORAGE_BACKEND"] = backend if backend in {"local", "supabase"} else "local"

        if updates["STORAGE_BACKEND"] == "supabase":
            for field_name, env_key in (
                ("supabase_url", "SUPABASE_URL"),
                ("supabase_key", "SUPABASE_KEY"),
                ("supabase_bot_secret", "SUPABASE_BOT_SECRET"),
                ("supabase_workspace", "SUPABASE_WORKSPACE_ID"),
            ):
                val = str(payload.get(field_name) or "").strip()
                if val:
                    updates[env_key] = val

        _save_env_updates(updates, path=self.env_path)
        _apply_runtime_config_from_env(_read_env_dict(self.env_path))
        return self.get_config_view()

    def generate_supabase_secret_and_sql(self, workspace_id: str = "default") -> dict[str, str]:
        ws = (workspace_id or "default").strip() or "default"
        secret = secrets.token_urlsafe(32)
        h = hashlib.sha256(secret.encode("utf-8")).hexdigest()
        base_sql = SCHEMA_FILE.read_text(encoding="utf-8") if SCHEMA_FILE.exists() else ""
        full_sql = (
            base_sql
            + "\n-- 注册当前工作区密钥哈希\n"
            + "INSERT INTO private.workspace_secrets (workspace_id, secret_hash)\n"
            + f"VALUES ('{ws}', '{h}')\n"
            + "ON CONFLICT (workspace_id) DO UPDATE SET secret_hash = EXCLUDED.secret_hash;\n"
        )
        return {"bot_secret": secret, "secret_hash": h, "sql": full_sql}

    def sync_cloud_now(self) -> dict[str, Any]:
        store = cloud_store.SupabaseCloudStore(
            url=config.SUPABASE_URL,
            api_key=config.SUPABASE_KEY,
            bot_secret=config.SUPABASE_BOT_SECRET,
            workspace_id=config.SUPABASE_WORKSPACE_ID,
        )
        if not store.is_configured:
            return {"synced": False, "configured": False, "error": "未配置完整 Supabase 凭据"}
        storage.set_cloud_store(store)
        res = store.pull_all_to_local(config.DATA_DIR)
        with self._lock:
            self.last_sync_info = res
        return {"configured": True, **res}

    def get_status(self) -> dict[str, Any]:
        roster = storage.load_roster(config.ROSTER_FILE)
        avail = storage.load_availability(week_id=None, path=config.AVAILABILITY_FILE)
        stores_list = list(roster.get("stores", {}).keys())
        active_emps = [e.get("display_name") or e.get("wx_name") for e in storage.get_active_employees(roster)]

        log_tail: list[str] = []
        if config.LOG_FILE.exists():
            try:
                log_tail = config.LOG_FILE.read_text(encoding="utf-8", errors="ignore").splitlines()[-30:]
            except Exception:  # noqa: BLE001
                pass

        cfg_view = self.get_config_view()
        with self._lock:
            return {
                "state": self.state,
                "mode": self.mode,
                "countdown_remaining": self.countdown_remaining,
                "wx_nickname": self.wx_nickname,
                "last_error": self.last_error,
                "config": cfg_view,
                "week_id": avail.get("week") or config.get_current_week_id(),
                "group_reminded_at": avail.get("group_reminded_at") or "",
                "stores": stores_list,
                "active_employees": active_emps,
                "log_tail": log_tail,
            }

    def start(self, *, mode: str = "ondemand", countdown: int = 60, force_onboard: bool = False) -> tuple[bool, str]:
        cfg_view = self.get_config_view()
        if not cfg_view["deepseek_configured"]:
            return False, "请先点击右上角「⚙️ 系统配置」填写 DeepSeek API Key。"

        with self._lock:
            if self.state in {"starting", "countdown", "running"}:
                return False, "数字员工正在运行中，请先停止后再切换模式。"
            self.state = "starting"
            self.mode = mode
            self.countdown_remaining = int(countdown) if mode == "ondemand" else 0
            self.last_error = ""
            self._stop_event = threading.Event()
            self._skip_event = threading.Event()

        def _worker() -> None:
            configure_logging()
            try:
                active_cloud = None
                if config.STORAGE_BACKEND == "supabase":
                    candidate = cloud_store.SupabaseCloudStore(
                        url=config.SUPABASE_URL,
                        api_key=config.SUPABASE_KEY,
                        bot_secret=config.SUPABASE_BOT_SECRET,
                        workspace_id=config.SUPABASE_WORKSPACE_ID,
                    )
                    if candidate.is_configured:
                        storage.set_cloud_store(candidate)
                        pull_res = candidate.pull_all_to_local(config.DATA_DIR)
                        with self._lock:
                            self.last_sync_info = pull_res
                        if pull_res.get("synced"):
                            active_cloud = candidate

                raw_wx = WxAutoClient()
                wx = raw_wx.connect()
                with self._lock:
                    self.wx_nickname = str(getattr(wx, "nickname", "") or "")

                client = GuardedWeChatClient(
                    raw_wx,
                    rate_governor=RateGovernor(
                        min_interval_seconds=config.SEND_INTERVAL_MIN_SECONDS,
                        max_interval_seconds=config.SEND_INTERVAL_MAX_SECONDS,
                        on_save=(active_cloud.push_rate_state if active_cloud else None),
                    ),
                    admin_wx_name=config.ADMIN_WX_NAME,
                )
                debouncer = MessageDebouncer(
                    min_seconds=config.DEBOUNCE_MIN_SECONDS,
                    max_seconds=config.DEBOUNCE_MAX_SECONDS,
                    max_wait_seconds=config.DEBOUNCE_MAX_WAIT_SECONDS,
                )
                bot = ScheduleBot(
                    wx_client=client,
                    llm_service=DeepSeekService(api_key=config.DEEPSEEK_API_KEY),
                    admin_wx_name=config.ADMIN_WX_NAME,
                    debouncer=debouncer,
                )

                def _on_tick(sec: int) -> None:
                    with self._lock:
                        self.countdown_remaining = sec
                        self.state = "countdown" if sec > 0 else "running"

                with self._lock:
                    self.state = "countdown" if mode == "ondemand" else "running"

                bot.run_forever(
                    mode=mode,
                    countdown_seconds=countdown,
                    force_onboard=force_onboard,
                    stop_event=self._stop_event,
                    skip_event=self._skip_event,
                    on_tick=_on_tick,
                )
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    self.last_error = str(exc)
                    self.state = "error"
                return
            finally:
                with self._lock:
                    if self.state != "error":
                        self.state = "idle"
                    self.countdown_remaining = 0

        self._thread = threading.Thread(target=_worker, name="prod-schedule-bot", daemon=True)
        self._thread.start()
        return True, "ok"

    def skip_countdown(self) -> None:
        self._skip_event.set()

    def stop(self) -> None:
        self._stop_event.set()


def create_launcher_server(
    host: str = "127.0.0.1",
    port: int = 8780,
    env_path: Path = ENV_FILE,
) -> ThreadingHTTPServer:
    controller = ProductionBotController(env_path=env_path)

    class LauncherHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:  # noqa: N802
            path = urllib.parse.urlparse(self.path).path
            if path in ("/", "/index.html"):
                body = (WEB_DIR / "launcher.html").read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/api/status":
                self._send_json(controller.get_status())
                return
            self.send_error(HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:  # noqa: N802
            path = urllib.parse.urlparse(self.path).path
            try:
                body = self._read_json()
            except Exception:  # noqa: BLE001
                self._send_json({"ok": False, "error": "无效 JSON"}, status=HTTPStatus.BAD_REQUEST)
                return

            if path == "/api/start":
                ok, msg = controller.start(
                    mode=str(body.get("mode", "ondemand")),
                    countdown=int(body.get("countdown", config.ONDEMAND_COUNTDOWN_SECONDS)),
                    force_onboard=bool(body.get("force_onboard", False)),
                )
                self._send_json({"ok": ok, "message": msg, "status": controller.get_status()},
                                status=HTTPStatus.OK if ok else HTTPStatus.CONFLICT)
                return
            if path == "/api/skip_countdown":
                controller.skip_countdown()
                self._send_json({"ok": True})
                return
            if path == "/api/stop":
                controller.stop()
                self._send_json({"ok": True})
                return
            if path == "/api/sync_cloud":
                res = controller.sync_cloud_now()
                self._send_json({"ok": bool(res.get("synced")), "sync": res, "status": controller.get_status()})
                return
            if path == "/api/config/save":
                cfg = controller.save_config(body)
                self._send_json({"ok": True, "config": cfg, "status": controller.get_status()})
                return
            if path == "/api/config/test_deepseek":
                key = str(body.get("deepseek_api_key") or "").strip() or config.DEEPSEEK_API_KEY
                ok, msg = _probe_deepseek(key)
                self._send_json({"ok": ok, "message": msg})
                return
            if path == "/api/config/test_supabase":
                store = cloud_store.SupabaseCloudStore(
                    url=str(body.get("supabase_url") or config.SUPABASE_URL),
                    api_key=str(body.get("supabase_key") or config.SUPABASE_KEY),
                    bot_secret=str(body.get("supabase_bot_secret") or config.SUPABASE_BOT_SECRET),
                    workspace_id=str(body.get("supabase_workspace") or config.SUPABASE_WORKSPACE_ID),
                )
                ok, msg = store.ping()
                self._send_json({"ok": ok, "message": msg})
                return
            if path == "/api/config/gen_supabase_sql":
                ws = str(body.get("supabase_workspace") or "default")
                self._send_json({"ok": True, **controller.generate_supabase_secret_and_sql(ws)})
                return

            self.send_error(HTTPStatus.NOT_FOUND)

    return ThreadingHTTPServer((host, port), LauncherHandler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="启动纯净生产版微信排班启动台")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8780)
    parser.add_argument("--open-browser", action="store_true", help="监听就绪后自动弹出系统默认浏览器")
    args = parser.parse_args(argv)

    server = create_launcher_server(host=args.host, port=args.port)
    url = f"http://{args.host}:{args.port}"
    print(f"微信自动排班启动台已启动: {url}")
    if args.open_browser:
        # 此时端口已完成 bind & listen，延迟 0.2s 弹出浏览器可避免首帧 ERR_CONNECTION_REFUSED
        timer = threading.Timer(0.2, lambda: webbrowser.open(url))
        timer.daemon = True
        timer.start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n启动台已关闭。")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
