#!/usr/bin/env python3
"""CTAmap 新站一键本地打开脚本（Windows 双击 open-site.cmd 调用）。

行为约定
--------
* 只访问 / 绑定本机回环 127.0.0.1，默认端口 8912；不访问外网、不走系统代理。
* 先检查前置条件：dist/index.html 与 runtime/paths.json（或环境变量配置）。
  缺失时给出中文操作提示并退出；不下载依赖、不创建或修改数据库。
* 探测 127.0.0.1:8912：只有健康检查确认是本项目（service + 站点根目录 +
  回环绑定）才复用；被其他程序占用时只提示，绝不终止占用进程。
* 若未运行，则用当前 Python 执行 ``server/serve.py --port 8912`` 后台启动，
  等待首页 /、/api/years、/atlas/ 都成功后打开默认浏览器。
* ``--check`` 只检查不启动、不打开浏览器；``--no-browser`` 正常启动/复用但
  不打开浏览器。
"""

from __future__ import annotations

import argparse
import errno
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SERVER_SCRIPT = PROJECT_ROOT / "server" / "serve.py"
DIST_INDEX = PROJECT_ROOT / "dist" / "index.html"
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "runtime" / "paths.json"
EXAMPLE_CONFIG_PATH = PROJECT_ROOT / "runtime" / "paths.example.json"
LOG_DIR = PROJECT_ROOT / "logs"

SERVICE_ID = "ctamap-local-preview"
LOOPBACK_HOST = "127.0.0.1"
DEFAULT_PORT = 8912

CONFIG_ENV = "CTAMAP_PATHS_FILE"
REQUIRED_CONFIG_KEYS = (
    "CTAMAP_CATALOG",
    "CTAMAP_R1_GPKG_DIR",
    "CTAMAP_R2_GPKG_DIR",
    "CTAMAP_GRADED_DIR",
)

PROBE_TIMEOUT = 1.5
REQUEST_TIMEOUT = 4.0
START_TIMEOUT = 30.0
MAX_BODY_BYTES = 4 * 1024 * 1024

# 显式禁用代理，保证只直连本机回环，不向外网发起任何请求。
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


@dataclass
class HttpResult:
    status: int | None
    content_type: str
    body: bytes
    error: Exception | None = None


def http_get(port: int, path: str, timeout: float = REQUEST_TIMEOUT) -> HttpResult:
    url = f"http://{LOOPBACK_HOST}:{port}{path}"
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "*/*",
            "Connection": "close",
            "User-Agent": "ctamap-open-site/1.0",
        },
    )
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            body = response.read(MAX_BODY_BYTES)
            return HttpResult(
                status=response.status,
                content_type=response.headers.get("Content-Type", ""),
                body=body,
            )
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read(MAX_BODY_BYTES)
        except OSError:
            body = b""
        headers = exc.headers
        return HttpResult(
            status=exc.code,
            content_type=headers.get("Content-Type", "") if headers else "",
            body=body,
        )
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
        return HttpResult(status=None, content_type="", body=b"", error=exc)


def _is_connection_refused(exc: Exception | None) -> bool:
    if exc is None:
        return False
    reason = getattr(exc, "reason", exc)
    if isinstance(reason, ConnectionRefusedError):
        return True
    if isinstance(reason, OSError):
        if getattr(reason, "winerror", None) == 10061:
            return True
        if getattr(reason, "errno", None) in (errno.ECONNREFUSED, 10061):
            return True
    return False


def _same_project(site_root: object) -> bool:
    if not isinstance(site_root, str) or not site_root.strip():
        return False
    try:
        candidate = Path(site_root).expanduser().resolve()
    except OSError:
        return False

    def norm(path: Path) -> str:
        return os.path.normcase(os.path.normpath(str(path)))

    return norm(candidate) == norm(PROJECT_ROOT)


def _port_is_bindable(port: int) -> bool:
    """端口能否在回环上绑定；用于区分“空闲但连接超时”和真正的占用。"""
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind((LOOPBACK_HOST, port))
        return True
    except OSError:
        return False
    finally:
        probe.close()


def probe_project(port: int) -> tuple[str, object]:
    """返回 (free | ours | foreign, 说明或健康检查负载)。"""
    result = http_get(port, "/__ctamap/health", timeout=PROBE_TIMEOUT)
    if result.status is None:
        if _is_connection_refused(result.error):
            return "free", None
        if _port_is_bindable(port):
            return "free", None
        return "foreign", f"端口无响应，且无法在 {LOOPBACK_HOST} 上绑定（{result.error}）"
    if result.status != 200:
        return "foreign", f"/__ctamap/health 返回 HTTP {result.status}"
    try:
        payload = json.loads(result.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return "foreign", "健康检查返回的不是有效 JSON"
    if not isinstance(payload, dict) or payload.get("service") != SERVICE_ID:
        return "foreign", "运行在该端口的不是 CTAmap 本地预览服务"
    if not _same_project(payload.get("siteRoot")):
        return "foreign", "运行在该端口的是另一个 CTAmap 站点（站点目录与本项目不同）"
    bind = str(payload.get("bind", ""))
    if not bind.startswith(LOOPBACK_HOST + ":") or payload.get("port") != port:
        return "foreign", f"服务绑定信息不是本机回环 {LOOPBACK_HOST}:{port}（实际：{bind or '未知'}）"
    return "ours", payload


def config_path() -> Path:
    override = os.environ.get(CONFIG_ENV)
    if override and override.strip():
        path = Path(override.strip()).expanduser()
        if not path.is_absolute():
            path = PROJECT_ROOT / path
        return path.resolve()
    return DEFAULT_CONFIG_PATH


def check_config() -> list[str]:
    keys_needing_file = [
        key for key in REQUIRED_CONFIG_KEYS if not os.environ.get(key, "").strip()
    ]
    if not keys_needing_file:
        return []

    path = config_path()
    keys_text = "、".join(keys_needing_file)
    hint = (
        f"请将 {EXAMPLE_CONFIG_PATH} 复制为 {path} 并填写本机数据路径，"
        f"或设置环境变量 {keys_text}（也可用 {CONFIG_ENV} 指定配置文件）。"
    )
    if not path.is_file():
        return [f"缺少本机路径配置：未找到 {path}。{hint}"]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        return [f"无法读取路径配置 {path}：{exc}。{hint}"]
    except json.JSONDecodeError as exc:
        return [f"路径配置 {path} 不是有效 JSON：{exc}。{hint}"]
    if not isinstance(data, dict):
        return [f"路径配置 {path} 顶层必须是 JSON 对象。{hint}"]

    missing = [
        key
        for key in keys_needing_file
        if not isinstance(data.get(key), str) or not data.get(key, "").strip()
    ]
    if missing:
        return [f"路径配置 {path} 缺少或为空：{'、'.join(missing)}。{hint}"]
    return []


def check_dist() -> list[str]:
    if not DIST_INDEX.is_file():
        return [
            "尚未生成新站构建产物 dist/index.html。请先在项目根目录执行 "
            "npm run build（需要本机已安装构建依赖；本脚本不会自动下载依赖），"
            "生成 dist 后再重新运行本脚本。"
        ]
    return []


def prerequisites() -> list[str]:
    issues: list[str] = []
    if not SERVER_SCRIPT.is_file():
        issues.append(f"未找到本地服务脚本：{SERVER_SCRIPT}")
    issues.extend(check_dist())
    issues.extend(check_config())
    return issues


def _looks_html(result: HttpResult) -> bool:
    if result.status != 200:
        return False
    head = result.body[:512].lower()
    return (
        "text/html" in result.content_type.lower()
        or b"<html" in head
        or b"<!doctype html" in head
    )


def _error_detail(body: bytes) -> str:
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return ""
    if isinstance(payload, dict):
        message = payload.get("error") or payload.get("detail")
        if isinstance(message, str):
            return message.strip()[:160]
    return ""


def endpoints_ready(port: int, timeout: float = REQUEST_TIMEOUT) -> tuple[bool, str]:
    home = http_get(port, "/", timeout=timeout)
    if not _looks_html(home):
        return False, f"首页 / 未就绪（HTTP {home.status if home.status is not None else home.error}）"

    years = http_get(port, "/api/years", timeout=timeout)
    if years.status != 200:
        reason = _error_detail(years.body)
        suffix = f"：{reason}" if reason else ""
        return (
            False,
            f"数据接口 /api/years 未就绪（HTTP {years.status if years.status is not None else years.error}{suffix}）。"
            "请检查 runtime/paths.json（或环境变量）中的数据路径配置与服务模块状态。",
        )
    try:
        payload = json.loads(years.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False, "数据接口 /api/years 返回的不是有效 JSON"
    if not isinstance(payload, dict) or not isinstance(payload.get("years"), list) or not payload["years"]:
        return False, "数据接口 /api/years 返回内容不符合预期（缺少非空 years 列表）"

    atlas = http_get(port, "/atlas/", timeout=timeout)
    if not _looks_html(atlas):
        return False, f"图集页 /atlas/ 未就绪（HTTP {atlas.status if atlas.status is not None else atlas.error}）"
    return True, ""


def wait_ready(port: int, deadline: float, proc: subprocess.Popen | None) -> tuple[bool, str]:
    last_detail = "等待本地服务响应…"
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            return False, f"本地服务进程已提前退出（退出码 {proc.returncode}）"
        state, info = probe_project(port)
        if state == "ours":
            remaining = max(1.0, min(REQUEST_TIMEOUT, deadline - time.monotonic()))
            ok, detail = endpoints_ready(port, timeout=remaining)
            if ok:
                return True, ""
            last_detail = detail
        elif state == "foreign":
            return (
                False,
                f"端口 {LOOPBACK_HOST}:{port} 被其他程序占用：{info}；"
                "未终止该进程，请先自行处理。",
            )
        else:
            last_detail = "等待本地服务启动…"
        time.sleep(0.35)
    return False, f"等待超时：{last_detail}"


def launch_server(port: int) -> tuple[subprocess.Popen | None, Path | None, str]:
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return None, None, f"无法创建日志目录 {LOG_DIR}：{exc}"
    log_path = LOG_DIR / f"open-site-{port}.log"

    env = os.environ.copy()
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        env.pop(name, None)
    env["NO_PROXY"] = "127.0.0.1,localhost"
    env["no_proxy"] = "127.0.0.1,localhost"
    env["PYTHONIOENCODING"] = "utf-8"

    cmd = [sys.executable, "server/serve.py", "--port", str(port)]
    kwargs: dict[str, object] = {
        "cwd": str(PROJECT_ROOT),
        "stdin": subprocess.DEVNULL,
        "stderr": subprocess.STDOUT,
        "env": env,
    }
    if os.name == "nt":
        kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
        )
    else:
        kwargs["start_new_session"] = True

    try:
        with open(log_path, "ab") as log_file:
            kwargs["stdout"] = log_file
            proc = subprocess.Popen(cmd, **kwargs)
    except OSError as exc:
        return None, log_path, f"无法启动本地服务（{sys.executable} server/serve.py --port {port}）：{exc}"
    return proc, log_path, ""


def stop_own_process(proc: subprocess.Popen | None) -> None:
    """仅用于停止本脚本刚刚拉起的子进程，不触碰任何已有占用进程。"""
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        try:
            proc.kill()
        except OSError:
            pass


def _log_tail(path: Path, limit: int = 1500) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return text[-limit:].strip()


def _find_python_hint() -> str:
    return "请先安装 Python 3 并加入 PATH（或使用 py -3）。"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="CTAmap 新站一键本地打开（仅 127.0.0.1，不访问外网）"
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"本地预览端口（默认 {DEFAULT_PORT}）",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="只检查配置、dist、端口与页面是否就绪，不启动服务、不打开浏览器",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="正常启动或复用本地服务，但不打开浏览器",
    )
    args = parser.parse_args(argv)
    port = args.port
    if not 1 <= port <= 65535:
        print("[CTAmap] --port 必须在 1..65535 之间。")
        return 1
    if not sys.executable:
        print(f"[CTAmap] 未找到 Python 3 解释器。{_find_python_hint()}")
        return 1

    issues = prerequisites()
    if issues:
        print("[CTAmap] 无法打开本地站点，请先处理以下问题：")
        for index, issue in enumerate(issues, 1):
            print(f"  {index}. {issue}")
        if not args.check:
            print("本脚本不会自动下载依赖，也不会自动创建或修改数据库。")
        return 1

    state, info = probe_project(port)
    if state == "foreign":
        print(
            f"[CTAmap] 端口 {LOOPBACK_HOST}:{port} 已被其他程序占用：{info}。"
            "为避免影响他人，本脚本不会终止该进程；请先确认并自行处理。"
        )
        return 2

    if args.check:
        if state == "free":
            print(
                f"[CTAmap] 检查通过：配置与 dist 已就绪；本地服务未运行，"
                f"端口 {LOOPBACK_HOST}:{port} 空闲（--check 不启动服务、不打开浏览器）。"
            )
            return 0
        ok, detail = endpoints_ready(port, timeout=REQUEST_TIMEOUT)
        if ok:
            print(
                f"[CTAmap] 本项目本地服务运行中：http://{LOOPBACK_HOST}:{port}/ ，"
                "首页、/api/years、/atlas/ 检查通过（--check 不打开浏览器）。"
            )
            return 0
        print(f"[CTAmap] 本项目本地服务正在运行，但页面检查未通过：{detail}")
        return 3

    proc: subprocess.Popen | None = None
    log_path: Path | None = None
    if state == "free":
        print(f"[CTAmap] 本地服务未运行，正在启动：python server/serve.py --port {port}")
        proc, log_path, error = launch_server(port)
        if error:
            print(f"[CTAmap] {error}")
            return 3
    else:
        print(f"[CTAmap] 检测到本项目本地服务已在 http://{LOOPBACK_HOST}:{port}/ 运行，复用现有进程。")

    ok, detail = wait_ready(port, time.monotonic() + START_TIMEOUT, proc)
    if not ok:
        print(f"[CTAmap] 启动或就绪检查失败：{detail}")
        if proc is not None:
            stop_own_process(proc)
            print("[CTAmap] 已停止本次脚本刚启动的服务进程（未影响其他进程）。")
        if log_path is not None:
            tail = _log_tail(log_path)
            if tail:
                print(f"[CTAmap] 最近日志（{log_path}）：\n{tail}")
        return 3

    url = f"http://{LOOPBACK_HOST}:{port}/"
    print(f"[CTAmap] 本地站点已就绪：{url}")
    if args.no_browser:
        print("[CTAmap] 已按 --no-browser 跳过打开浏览器。")
    else:
        opened = False
        try:
            opened = bool(webbrowser.open(url, new=2))
        except Exception:
            opened = False
        if opened:
            print("[CTAmap] 已在默认浏览器中打开。")
        else:
            print(f"[CTAmap] 未能自动打开浏览器，请手动在浏览器访问 {url}")

    if proc is not None:
        print(f"[CTAmap] 本地服务已在后台运行，关闭本窗口不影响服务。日志：{log_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
