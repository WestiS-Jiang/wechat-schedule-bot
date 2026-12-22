"""微信自动排班助手 — 一键环境自检、自动装驱动与首次配置脚本（纯标准库，零前置依赖）。

用法：
    python bootstrap.py                  # 交互式安装、按微信版本装驱动、引导填 Key
    python bootstrap.py --launch         # 安装配置完成后自动启动干净的生产版排班启动台
    python bootstrap.py --reconfigure    # 重新交互式配置 DeepSeek Key / 管理员 / Supabase
    python bootstrap.py --non-interactive  # 静默安装依赖与微信驱动（供 AI Agent 调用）
    python bootstrap.py --check-only     # 只读环境体检，输出 JSON 报告，不做任何安装
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import secrets
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent
VENV_DIR = ROOT_DIR / ".venv"
ENV_FILE = ROOT_DIR / ".env"
REQUIREMENTS_FILE = ROOT_DIR / "schedule_bot" / "requirements.txt"
SCHEMA_FILE = ROOT_DIR / "supabase_schema.sql"
READY_SQL_FILE = ROOT_DIR / "supabase_init_ready.sql"


def _venv_python() -> Path:
    if platform.system() == "Windows":
        return VENV_DIR / "Scripts" / "python.exe"
    return VENV_DIR / "bin" / "python"


def _read_env_file(path: Path | None = None) -> dict[str, str]:
    target = path or ENV_FILE
    data: dict[str, str] = {}
    if not target.exists():
        return data
    for raw in target.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        data[k.strip()] = v.strip()
    return data


def _write_env_updates(updates: dict[str, str], path: Path | None = None) -> None:
    target = path or ENV_FILE
    lines = target.read_text(encoding="utf-8").splitlines() if target.exists() else []
    seen: set[str] = set()
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in updates:
                out.append(f"{key}={updates[key]}")
                seen.add(key)
                continue
        out.append(line)
    for k, v in updates.items():
        if k not in seen:
            out.append(f"{k}={v}")
    target.write_text("\n".join(out) + "\n", encoding="utf-8")


def detect_windows_wechat() -> dict[str, Any]:
    """探测 Windows 本机 PC 微信安装路径与精确版本号（只读，不操作微信窗口）。"""
    info: dict[str, Any] = {
        "os": platform.system(),
        "installed": False,
        "running": False,
        "exe_path": "",
        "version": "",
        "major_branch": "none",  # "3.9" | "4.x" | "other" | "none"
        "pending_v4_update": False,
    }
    if platform.system() != "Windows":
        return info

    ps_script = r"""
$res = @{ installed=$false; running=$false; exe_path=""; version=""; pending_v4=$false }
$proc = Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.ProcessName -in @("WeChat","Weixin") } | Select-Object -First 1
if ($proc -and $proc.Path) {
    $res.running = $true
    $res.exe_path = $proc.Path
}
if (-not $res.exe_path) {
    foreach ($reg in @("HKCU:\Software\Tencent\WeChat","HKCU:\Software\Tencent\Weixin")) {
        $item = Get-ItemProperty $reg -ErrorAction SilentlyContinue
        if ($item -and $item.InstallPath) {
            foreach ($exe in @("WeChat.exe","Weixin.exe")) {
                $cand = Join-Path $item.InstallPath $exe
                if (Test-Path $cand) { $res.exe_path = $cand; break }
            }
        }
        if ($res.exe_path) { break }
    }
}
if (-not $res.exe_path) {
    $cands = @(
        "C:\Program Files\Tencent\WeChat\WeChat.exe",
        "C:\Program Files (x86)\Tencent\WeChat\WeChat.exe",
        "C:\Program Files\Tencent\Weixin\Weixin.exe",
        "D:\Program Files\Tencent\WeChat\WeChat.exe",
        "H:\WeChat\WeChat.exe"
    )
    foreach ($c in $cands) { if (Test-Path $c) { $res.exe_path = $c; break } }
}
if ($res.exe_path -and (Test-Path $res.exe_path)) {
    $res.installed = $true
    $res.version = (Get-Item $res.exe_path).VersionInfo.FileVersion
    $dir = Split-Path $res.exe_path -Parent
    $v4tmp = Get-ChildItem $dir -Directory -ErrorAction SilentlyContinue | Where-Object { $_.Name -match "^\[4\." }
    if ($v4tmp) { $res.pending_v4 = $true }
}
$res | ConvertTo-Json -Compress
"""
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_script],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            parsed = json.loads(proc.stdout.strip())
            info["installed"] = bool(parsed.get("installed"))
            info["running"] = bool(parsed.get("running"))
            info["exe_path"] = str(parsed.get("exe_path") or "")
            ver = str(parsed.get("version") or "").strip()
            info["version"] = ver
            info["pending_v4_update"] = bool(parsed.get("pending_v4"))
            if ver.startswith("3.9"):
                info["major_branch"] = "3.9"
            elif ver.startswith("4."):
                info["major_branch"] = "4.x"
            elif ver:
                info["major_branch"] = "other"
    except Exception:  # noqa: BLE001
        pass
    return info


def test_deepseek_key(api_key: str, base_url: str = "https://api.deepseek.com") -> tuple[bool, str]:
    """零 Token 消耗检测 DeepSeek API Key 连通性（调用 /models 接口）。"""
    key = (api_key or "").strip()
    if not key or key == "sk-your-deepseek-api-key":
        return False, "API Key 为空或仍是示例占位符"
    url = base_url.rstrip("/") + "/models"
    req = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            if resp.status == 200:
                return True, "DeepSeek API Key 验证通过！"
            return False, f"HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            return False, "Key 无效或已过期（HTTP 401 Unauthorized）"
        return False, f"HTTP {exc.code}"
    except Exception as exc:  # noqa: BLE001
        return False, f"网络连接失败: {exc}"


def test_supabase_connection(
    url: str,
    api_key: str,
    bot_secret: str,
    workspace_id: str = "default",
) -> tuple[bool, str]:
    base = (url or "").strip().rstrip("/")
    if not (base and api_key and bot_secret):
        return False, "缺少 SUPABASE_URL / SUPABASE_KEY / SUPABASE_BOT_SECRET"
    endpoint = f"{base}/rest/v1/bot_config?workspace_id=eq.{workspace_id}&select=workspace_id"
    req = urllib.request.Request(
        endpoint,
        headers={
            "apikey": api_key.strip(),
            "x-bot-secret": bot_secret.strip(),
            "Accept": "application/json",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            if resp.status == 200:
                return True, f"Supabase 连接正常 (workspace={workspace_id})"
            return False, f"HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="ignore")[:160]
        return False, f"HTTP {exc.code}: {body}"
    except Exception as exc:  # noqa: BLE001
        return False, f"连接异常: {exc}"


def generate_supabase_ready_sql(workspace_id: str, bot_secret: str) -> tuple[str, Path]:
    """生成可直接粘贴到 Supabase SQL Editor 的完整建表 + 密钥哈希注册脚本。"""
    secret_hash = hashlib.sha256(bot_secret.encode("utf-8")).hexdigest()
    base_sql = SCHEMA_FILE.read_text(encoding="utf-8") if SCHEMA_FILE.exists() else ""
    register_sql = (
        "\n-- 注册当前工作区的访问密钥哈希（系统自动生成，安全隔离）\n"
        "INSERT INTO private.workspace_secrets (workspace_id, secret_hash)\n"
        f"VALUES ('{workspace_id}', '{secret_hash}')\n"
        "ON CONFLICT (workspace_id) DO UPDATE SET secret_hash = EXCLUDED.secret_hash;\n"
    )
    full_sql = base_sql + register_sql
    READY_SQL_FILE.write_text(full_sql, encoding="utf-8")
    return full_sql, READY_SQL_FILE


def _pick_base_python() -> str:
    """在 Windows 上优先选择兼容 wxauto 的 Python 3.10~3.12。"""
    if (3, 10) <= sys.version_info[:2] <= (3, 12):
        return sys.executable
    if platform.system() == "Windows":
        for ver in ("3.11", "3.12", "3.10"):
            cand = Path.home() / "AppData" / "Local" / "Programs" / "Python" / f"Python{ver.replace('.', '')}" / "python.exe"
            if cand.exists():
                return str(cand)
    return sys.executable


def _run_pip(py_exe: Path, args: list[str]) -> bool:
    cmd = [str(py_exe), "-m", "pip", *args]
    proc = subprocess.run(cmd, check=False)
    return proc.returncode == 0


def ensure_venv_and_deps(wechat_info: dict[str, Any]) -> dict[str, Any]:
    report: dict[str, Any] = {"venv_ok": False, "core_deps_ok": False, "wechat_driver": "skipped"}
    py_exe = _venv_python()
    if not py_exe.exists():
        base_py = _pick_base_python()
        print(f"[1/3] 正在创建独立虚拟环境 (.venv) 使用 {base_py} ...")
        subprocess.run([base_py, "-m", "venv", str(VENV_DIR)], check=True)
    report["venv_ok"] = py_exe.exists()

    print("[2/3] 正在安装/校对核心依赖（openai / openpyxl / Pillow / schedule / dotenv）...")
    core_pkgs = ["openai>=1.30.0", "openpyxl>=3.1.2", "Pillow>=10.0.0", "schedule>=1.2.2", "python-dotenv>=1.0.0"]
    if platform.system() == "Windows":
        core_pkgs.extend(["pywin32>=306", "uiautomation>=2.0.29"])
    report["core_deps_ok"] = _run_pip(py_exe, ["install", "-q", *core_pkgs])

    # 按本机微信版本自动安装对应的自动化驱动
    if platform.system() != "Windows":
        print("[3/3] 检测到非 Windows 系统（macOS/Linux）：跳过 wxauto，后续请使用企业微信官方通道（--transport wecom）。")
        report["wechat_driver"] = "wecom_recommended_non_windows"
        return report

    branch = wechat_info.get("major_branch", "none")
    if branch == "3.9":
        check = subprocess.run([str(py_exe), "-c", "import wxauto"], capture_output=True, check=False)
        if check.returncode == 0:
            print(f"[3/3] 检测到微信 {wechat_info['version']} (3.9.x)，wxauto 驱动已就绪 ✅")
            report["wechat_driver"] = "wxauto_3.9_installed"
        else:
            print(f"[3/3] 检测到微信 {wechat_info['version']} (3.9.x)，正在自动安装 wxauto 驱动...")
            if shutil.which("git"):
                ok = _run_pip(py_exe, ["install", "-q", "git+https://github.com/cluic/wxauto.git"])
                report["wechat_driver"] = "wxauto_3.9_installed" if ok else "wxauto_install_failed"
            else:
                print("⚠️ 本机未安装 Git，无法直接从 GitHub 拉取 wxauto，请先安装 Git 或手动安装 wxauto。")
                report["wechat_driver"] = "git_missing"
        if wechat_info.get("pending_v4_update"):
            print("⚠️ 重要提示：检测到微信目录存在待升级的 4.x 安装包，使用 wxauto 期间请勿点击升级微信 4.x！")
    elif branch == "4.x":
        print(f"[3/3] 检测到微信 {wechat_info['version']} (4.x)，正在检查/安装 4.x 兼容驱动 (wechatauto-replica)...")
        ok = _run_pip(py_exe, ["install", "-q", "wechatauto-replica"])
        report["wechat_driver"] = "wechatauto_4x_installed" if ok else "wechatauto_4x_failed"
    else:
        print("[3/3] 未检测到本机 PC 微信（或版本未知），跳过 wxauto 安装；你也可以直接使用企业微信官方通道（WECOM_GUIDE.md）。")
        report["wechat_driver"] = "wechat_not_found"

    return report


def interactive_configure_env(*, force: bool = False) -> None:
    env = _read_env_file()
    has_key = bool(env.get("DEEPSEEK_API_KEY") and env.get("DEEPSEEK_API_KEY") != "sk-your-deepseek-api-key")
    has_admin = bool(env.get("ADMIN_WX_NAME"))

    if not force and has_key and has_admin:
        print(f"\n✅ 检测到已完成基础配置（管理员：{env['ADMIN_WX_NAME']}，存储模式：{env.get('STORAGE_BACKEND', 'local')}），跳过重复填写。")
        return

    print("\n================ 首次使用快速配置向导 ================")
    print("（只需填 2 项必填信息，全程 30 秒搞定；已有配置可直接按回车保留）\n")

    updates: dict[str, str] = {}

    # 1. DeepSeek API Key
    cur_key = env.get("DEEPSEEK_API_KEY", "")
    masked = (cur_key[:6] + "..." + cur_key[-4:]) if len(cur_key) > 12 else "未设置"
    while True:
        entered = input(f"1) 请输入 DeepSeek API Key [当前: {masked}]：").strip()
        final_key = entered or cur_key
        if not final_key or final_key == "sk-your-deepseek-api-key":
            print("   ⚠️ DeepSeek API Key 为必填项（可到 https://platform.deepseek.com 获取）。")
            continue
        ok, msg = test_deepseek_key(final_key)
        if ok:
            print(f"   ✅ {msg}")
            updates["DEEPSEEK_API_KEY"] = final_key
            break
        print(f"   ❌ 连通测试失败：{msg}")
        retry = input("   是否重新输入？(Y/n，输入 n 强制保存继续)：").strip().lower()
        if retry == "n":
            updates["DEEPSEEK_API_KEY"] = final_key
            break

    # 2. 管理员微信备注名
    cur_admin = env.get("ADMIN_WX_NAME", "老板")
    admin_in = input(f"2) 请输入管理员在机器人微信里的备注名 [默认: {cur_admin}]：").strip()
    updates["ADMIN_WX_NAME"] = admin_in or cur_admin

    # 3. 可选 Supabase 云端跨电脑漫游
    cur_backend = env.get("STORAGE_BACKEND", "local")
    use_cloud = input(
        f"3) 是否启用 Supabase 云端同步（换电脑零重复配置）？(y/N) [当前: {cur_backend}]："
    ).strip().lower()
    if use_cloud == "y":
        sb_url = input(f"   - SUPABASE_URL [当前: {env.get('SUPABASE_URL', '')}]：").strip() or env.get("SUPABASE_URL", "")
        sb_key = input("   - SUPABASE_KEY (Publishable Key，留空保留现有)：").strip() or env.get("SUPABASE_KEY", "")
        ws_id = input(f"   - 工作区标识 [默认: {env.get('SUPABASE_WORKSPACE_ID', 'default')}]：").strip() or env.get("SUPABASE_WORKSPACE_ID", "default")
        bot_secret = env.get("SUPABASE_BOT_SECRET") or secrets.token_urlsafe(32)

        _, sql_path = generate_supabase_ready_sql(ws_id, bot_secret)
        print(f"\n   📄 已为你生成专属建表与鉴权 SQL：{sql_path}")
        print("   请打开 Supabase 后台 -> SQL Editor，把该文件内容粘贴并点击 Run（如之前已建过表可直接跳过）。")
        input("   执行完成后按回车继续测试云端连通...")
        ok_sb, msg_sb = test_supabase_connection(sb_url, sb_key, bot_secret, ws_id)
        print(f"   {'✅' if ok_sb else '⚠️'} {msg_sb}")
        updates.update(
            {
                "STORAGE_BACKEND": "supabase",
                "SUPABASE_URL": sb_url,
                "SUPABASE_KEY": sb_key,
                "SUPABASE_BOT_SECRET": bot_secret,
                "SUPABASE_WORKSPACE_ID": ws_id,
            }
        )
    elif not env.get("STORAGE_BACKEND"):
        updates["STORAGE_BACKEND"] = "local"

    updates.setdefault("STARTUP_MODE", env.get("STARTUP_MODE", "ondemand"))
    updates.setdefault("ONDEMAND_COUNTDOWN_SECONDS", env.get("ONDEMAND_COUNTDOWN_SECONDS", "60"))
    _write_env_updates(updates)
    print(f"\n💾 配置已保存至 {ENV_FILE}！\n")


def run_health_check() -> dict[str, Any]:
    env = _read_env_file()
    wx_info = detect_windows_wechat()
    py_exe = _venv_python()
    key_ok, key_msg = test_deepseek_key(env.get("DEEPSEEK_API_KEY", "")) if env.get("DEEPSEEK_API_KEY") else (False, "未配置")
    sb_backend = env.get("STORAGE_BACKEND", "local")
    sb_ok, sb_msg = (False, "当前为本地模式")
    if sb_backend == "supabase":
        sb_ok, sb_msg = test_supabase_connection(
            env.get("SUPABASE_URL", ""),
            env.get("SUPABASE_KEY", ""),
            env.get("SUPABASE_BOT_SECRET", ""),
            env.get("SUPABASE_WORKSPACE_ID", "default"),
        )
    return {
        "os": platform.system(),
        "python": sys.version.split()[0],
        "venv_exists": py_exe.exists(),
        "wechat": wx_info,
        "admin_wx_name": env.get("ADMIN_WX_NAME", ""),
        "deepseek_ok": key_ok,
        "deepseek_msg": key_msg,
        "storage_backend": sb_backend,
        "supabase_ok": sb_ok,
        "supabase_msg": sb_msg,
    }


def _is_launcher_running(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=1.5) as resp:
            return resp.status == 200
    except Exception:  # noqa: BLE001
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="微信自动排班助手 一键自检安装与配置工具")
    parser.add_argument("--check-only", action="store_true", help="仅输出 JSON 环境体检报告，不安装不交互")
    parser.add_argument("--non-interactive", action="store_true", help="静默安装环境与微信驱动（供 AI Agent 使用）")
    parser.add_argument("--reconfigure", action="store_true", help="强制重新进入 Key 与云端交互配置")
    parser.add_argument("--launch", action="store_true", help="完成后自动启动纯净生产版排班启动台")
    parser.add_argument("--port", type=int, default=8780, help="排班启动台端口（默认 8780）")
    args = parser.parse_args(argv)

    if args.check_only:
        print(json.dumps(run_health_check(), ensure_ascii=False, indent=2))
        return 0

    print("==========================================")
    print("  🤖 微信自动排班助手 · 一键自检与安装向导")
    print("==========================================")

    wx_info = detect_windows_wechat()
    ensure_venv_and_deps(wx_info)

    if not args.non_interactive:
        interactive_configure_env(force=args.reconfigure)

    if args.launch:
        py_exe = _venv_python()
        url = f"http://127.0.0.1:{args.port}"
        if _is_launcher_running(args.port):
            print(f"✅ 检测到排班启动台已在运行，正在为你打开浏览器：{url}")
            try:
                webbrowser.open(url)
            except Exception:  # noqa: BLE001
                pass
            return 0
        print(f"🚀 正在启动纯净版排班启动台（就绪后将自动弹出浏览器）：{url}")
        return subprocess.call(
            [
                str(py_exe),
                "-m",
                "schedule_bot.launcher",
                "--host",
                "127.0.0.1",
                "--port",
                str(args.port),
                "--open-browser",
            ]
        )

    print("\n✅ 环境准备就绪！下次可直接双击「一键安装与启动.bat」打开排班启动台。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
