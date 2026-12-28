#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Lean 证明助手 —— Python 后端 JSONL stdio 服务入口（唯一入口，v0.9）。

对应 PROTOCOL.md §4 / §16 / §17.3 / §18 / §20：
- 启动：`python3 python/server.py [--project-root DIR] [--prompts-dir DIR]`；
- 自检：`python3 python/server.py --check` 输出一行 JSON 后退出；
- stdout 只输出 JSONL（每行一个 JSON，人类可读日志一律走 stderr，前缀 `[python] `）；
- 支持请求类型：ping / providers / models / chat / check_lean / lsp_goals /
  mathlib_lookup / cancel / shutdown；
- v0.5：chat 的 `options.prompt_append`（general / fill_mechanical /
  explain_error）由 agent → prompts 追加到系统/模式提示词末尾（协议 §17.3）；
- v0.6：providers 增加第 6 个平台 `codex`（Codex 订阅，无需 API Key）；`models`
  对 codex 直接返回 fallback `default`；chat 选区上下文 / full_file_content 分离由
  agent 处理（协议 §18.1/§18.2）；
- v0.8（协议 §20.1）：新增 `mathlib_lookup` 请求（payload: names / queries），
  直接调用 `mathlib_lookup.lookup`；参数/环境/网络错误都放进 result 的
  `errors` / `ok:false`，不崩；`--check` 顺带报告 `mathlib_search` 信息；
- v0.9（协议 §21.3）：chat 的 `options.language` 透传给 agent（zh-CN 默认 / en）；
  `--check` 报告 `supported_languages` 与按语言的提示词检查（中英各自缺失列表；
  全局 `prompts_ok` 仍按默认 zh-CN 判定，英文缺失会回退中文并 warning）；
  `mathlib_lookup` 请求可带 `language`（错误/missing 说明按语言）；版本 0.9.0；
- 每个请求（除 ping/shutdown/cancel）在独立 daemon 线程中处理，互不阻塞
  （lsp_goals 可能较慢：首次要启动 Lean LSP 并等 Mathlib 加载，故走 worker 线程）；
- shutdown / stdin EOF 时关闭常驻 Lean LSP 子进程（lean_lsp.close_all）；
- 任何单请求异常都转成 error 响应，绝不导致进程退出。

只依赖标准库，兼容 Python 3.9+。
"""

import argparse
import json
import os
import platform
import sys
import threading
import time
import traceback

# --- 保证同目录模块可以被 import（用 `python3 python/server.py` 直接运行） ---
_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

import agent  # noqa: E402  （路径设置后再导入项目内模块）
import config  # noqa: E402
import i18n  # noqa: E402
import lean_lsp  # noqa: E402
import lean_runner  # noqa: E402
import llm_client  # noqa: E402
import mathlib_lookup  # noqa: E402
import prompts  # noqa: E402
import providers  # noqa: E402

VERSION = "0.9.0"


def log(message):
    """把人类可读日志写到 stderr（协议要求，前缀 `[python] `）。"""
    try:
        sys.stderr.write("[python] " + str(message) + "\n")
        sys.stderr.flush()
    except (OSError, ValueError):
        pass


class BackendServer:
    """JSONL stdio 服务：读 stdin 请求，向 stdout 写响应。"""

    def __init__(self, project_root, prompts_dir=""):
        self.project_root = os.path.abspath(project_root)
        self.prompts_dir = os.path.abspath(
            prompts_dir or os.path.join(self.project_root, "prompts")
        )
        self._write_lock = threading.Lock()
        self._cancel_lock = threading.Lock()
        self._cancel_events = {}
        self._workers_lock = threading.Lock()
        self._workers = []
        self._stop = threading.Event()

    # ------------------------------------------------------------------
    # 输出
    # ------------------------------------------------------------------
    def send(self, message):
        """输出一条 JSON 响应（加锁，保证一行一个 JSON）。"""
        line = json.dumps(message, ensure_ascii=False)
        with self._write_lock:
            try:
                sys.stdout.write(line + "\n")
                sys.stdout.flush()
            except (BrokenPipeError, ValueError, OSError):
                # stdout 被关掉（扩展退出）：安静停止服务
                self._stop.set()

    def send_result(self, request_id, result):
        """发送一次性结果响应。"""
        self.send({"id": request_id, "type": "result", "result": result})

    def send_error(self, request_id, message, code="internal"):
        """发送错误响应（非 chat 类请求）。"""
        self.send({"id": request_id, "type": "error", "message": message, "code": code})

    def send_event(self, request_id, event):
        """发送 chat 事件响应。"""
        message = {"id": request_id, "type": "event"}
        message.update(event)
        self.send(message)

    # ------------------------------------------------------------------
    # 取消登记
    # ------------------------------------------------------------------
    def register_cancel(self, request_id):
        """为 chat 请求登记取消事件。"""
        event = threading.Event()
        with self._cancel_lock:
            self._cancel_events[str(request_id)] = event
        return event

    def unregister_cancel(self, request_id):
        """chat 结束时移除取消登记。"""
        with self._cancel_lock:
            self._cancel_events.pop(str(request_id), None)

    def cancel_target(self, target):
        """置位目标 chat 的取消事件；返回是否找到目标。"""
        key = str(target)
        with self._cancel_lock:
            event = self._cancel_events.get(key)
        if event is None:
            return False
        event.set()
        return True

    # ------------------------------------------------------------------
    # 请求分发
    # ------------------------------------------------------------------
    def dispatch(self, request, raw_line=""):
        """分发一条已解析的请求。"""
        if not isinstance(request, dict):
            self.send_error("", "请求格式错误：应为 JSON 对象", "bad_request")
            return
        request_id = request.get("id")
        request_type = request.get("type")
        payload = request.get("payload")
        if not isinstance(payload, dict):
            payload = {}
        if not isinstance(request_type, str) or not request_type:
            self.send_error(request_id, "请求缺少 type 字段", "bad_request")
            return

        # 快速请求同步处理，保证 ping / cancel / shutdown 永远及时
        if request_type == "ping":
            self._handle_ping(request_id)
            return
        if request_type == "cancel":
            self._handle_cancel(request_id, payload)
            return
        if request_type == "shutdown":
            self._handle_shutdown(request_id)
            return

        thread = threading.Thread(
            target=self._run_in_thread,
            args=(request_id, request_type, payload),
            name="req-{id}".format(id=request_id),
            daemon=True,
        )
        with self._workers_lock:
            self._workers = [item for item in self._workers if item.is_alive()]
            self._workers.append(thread)
        thread.start()

    def _run_in_thread(self, request_id, request_type, payload):
        """在线程中执行一个请求；任何异常都转成 error 响应。"""
        try:
            if request_type == "chat":
                self._handle_chat(request_id, payload)
            elif request_type == "providers":
                self._handle_providers(request_id)
            elif request_type == "models":
                self._handle_models(request_id, payload)
            elif request_type == "check_lean":
                self._handle_check_lean(request_id, payload)
            elif request_type == "lsp_goals":
                self._handle_lsp_goals(request_id, payload)
            elif request_type == "mathlib_lookup":
                self._handle_mathlib_lookup(request_id, payload)
            else:
                self.send_error(
                    request_id,
                    "未知的请求类型：{type}".format(type=request_type),
                    "bad_request",
                )
        except Exception:  # noqa: BLE001 —— 兜底，绝不让单请求异常杀死进程
            log("处理请求 {id}（{type}）时发生未捕获异常：\n{tb}".format(
                id=request_id, type=request_type, tb=traceback.format_exc()))
            if request_type == "chat":
                language = i18n.DEFAULT_LANGUAGE
                if isinstance(payload, dict) and isinstance(payload.get("options"), dict):
                    language = i18n.normalize_language(
                        payload["options"].get("language"))
                self.send_event(
                    request_id,
                    {
                        "event": "error",
                        "message": i18n.tr(
                            language,
                            "后端处理对话时发生内部错误，请把后端日志反馈给开发者。",
                            "An internal error occurred while handling the chat. "
                            "Please share the backend log with the developer.",
                        ),
                        "code": "internal",
                    },
                )
            else:
                self.send_error(
                    request_id, "后端处理请求时发生内部错误，请把后端日志反馈给开发者。", "internal"
                )

    # ------------------------------------------------------------------
    # 各请求处理
    # ------------------------------------------------------------------
    def _handle_ping(self, request_id):
        """健康检查。"""
        self.send_result(
            request_id,
            {
                "ok": True,
                "version": VERSION,
                "python": platform.python_version(),
                "pid": os.getpid(),
            },
        )

    def _handle_cancel(self, request_id, payload):
        """取消指定 chat。"""
        target = payload.get("target")
        if target is None:
            self.send_error(request_id, "cancel 请求缺少 target 字段", "bad_request")
            return
        found = self.cancel_target(target)
        self.send_result(request_id, {"ok": True, "cancelled": found, "target": target})

    def _handle_shutdown(self, request_id):
        """退出进程：先回结果，再停止服务循环。"""
        log("收到 shutdown，正在退出…")
        self.send_result(request_id, {"ok": True})
        with self._cancel_lock:
            events = list(self._cancel_events.values())
        for event in events:
            event.set()
        # 给已在运行的 worker 一点时间把响应写完（最多约 1 秒）
        with self._workers_lock:
            workers = list(self._workers)
        deadline = time.monotonic() + 1.0
        for worker in workers:
            if worker is threading.current_thread():
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            worker.join(timeout=remaining)
        # 关闭常驻 Lean LSP 子进程（协议 §13.2）：会唤醒正在等 plainGoal 的 worker
        lean_lsp.close_all()
        # 再给 worker 一点收尾时间，然后补一次清理（防止等待中的 lsp_goals 重连出新进程）
        deadline = time.monotonic() + 2.0
        for worker in workers:
            if worker is threading.current_thread():
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            worker.join(timeout=remaining)
        lean_lsp.close_all()
        self._stop.set()

    def _handle_chat(self, request_id, payload):
        """核心对话：事件流由 agent 负责编排。"""
        cancel_event = self.register_cancel(request_id)

        def emit(event):
            self.send_event(request_id, event)

        try:
            agent.run_chat(
                payload,
                emit,
                cancel_event,
                project_root=self.project_root,
                prompts_dir=self.prompts_dir,
            )
        finally:
            self.unregister_cancel(request_id)

    def _handle_providers(self, request_id):
        """平台注册表（协议 §16.2）：Python 是唯一数据源，UI 不硬编码平台。"""
        self.send_result(
            request_id,
            {
                "default_provider": providers.DEFAULT_PROVIDER,
                "providers": providers.list_providers(),
            },
        )

    def _handle_models(self, request_id, payload):
        """拉取模型列表（协议 §16.2）；失败/无 Key 回退该平台内置预设，不返回 error。"""
        provider_id = providers.normalize_provider(payload.get("provider"))
        request_key = str(payload.get("api_key") or "")
        request_base = str(payload.get("base_url") or "")
        api_key = config.resolve_api_key(self.project_root, request_key, provider_id)
        try:
            base_url = config.resolve_base_url(
                self.project_root, request_base, provider_id
            )
        except config.ConfigError as exc:
            # custom 没填 Base URL：回 fallback（空列表 + warning），UI 据此提示
            log("models 配置不完整：{msg}".format(msg=exc.message))
            self.send_result(
                request_id,
                llm_client.models_fallback_result(provider_id, "", exc.message),
            )
            return
        result = llm_client.list_models(provider_id, api_key, base_url)
        if result.get("source") != "api":
            log("models 使用内置列表（{provider}）：{warning}".format(
                provider=provider_id, warning=result.get("warning") or ""))
        self.send_result(request_id, result)

    def _handle_check_lean(self, request_id, payload):
        """只做 Lean 校验，返回协议 §4.4 的 check_lean 结果。"""
        code = payload.get("code")
        if not isinstance(code, str) or not code.strip():
            self.send_error(request_id, "check_lean 请求缺少 code 字段", "bad_request")
            return
        env = lean_runner.find_env(
            self.project_root, str(payload.get("lean_env_path") or "")
        )
        result = lean_runner.check_code(
            code,
            project_root=self.project_root,
            env=env,
            timeout_s=payload.get("timeout_s"),
        )
        self.send_result(request_id, result)

    def _handle_lsp_goals(self, request_id, payload):
        """Lean LSP 目标状态（协议 §13.2）：返回协议 §4.4 的 lsp_goals 结果。

        `lean_lsp.get_goals` 内部处理启动/初始化/轮询/重启，任何失败都体现为
        `{ok:false, checked:..., error:<中文>}`，不会抛异常；这里仍兜底转 error。
        """
        file_content = payload.get("file_content")
        result = lean_lsp.get_goals(
            project_root=self.project_root,
            env_path=str(payload.get("lean_env_path") or ""),
            file_path=str(payload.get("file_path") or ""),
            file_uri=str(payload.get("file_uri") or ""),
            file_content=file_content if isinstance(file_content, str) else "",
            line=payload.get("line", 0),
            character=payload.get("character", 0),
            timeout_s=payload.get("timeout_s"),
        )
        self.send_result(request_id, result)

    def _handle_mathlib_lookup(self, request_id, payload):
        """v0.8（协议 §20.1）：Mathlib 定理名查证（本地 #check + Loogle）。

        参数类型 / 数量 / 长度校验由 `mathlib_lookup.lookup` 完成：非法 payload →
        `result: {ok:false, errors:[...]}`（不是 error 响应，进程不受影响）；
        本地环境 / 网络 / 超时失败只降级为 `local_verified:false` / `loogle_ok:false`
        并写入 `errors`。这里再兜底捕获任何未预期异常，包装成 result。
        """
        names = payload.get("names")
        queries = payload.get("queries")
        language = i18n.normalize_language(payload.get("language"))
        try:
            lookup_kwargs = {
                "names": names,
                "queries": queries,
                "project_root": self.project_root,
                "lean_env_path": str(payload.get("lean_env_path") or ""),
                "timeout": payload.get("timeout_s", payload.get("timeout")),
                "loogle_timeout": payload.get(
                    "loogle_timeout_s", payload.get("loogle_timeout")
                ),
            }
            if language == i18n.ENGLISH_LANGUAGE:
                lookup_kwargs["language"] = language
            result = mathlib_lookup.lookup(**lookup_kwargs)
        except Exception as exc:  # noqa: BLE001 —— 查证失败不能让服务崩
            log("mathlib_lookup 处理异常：{err}".format(err=exc))
            result = {
                "ok": False,
                "verified": [],
                "missing": [],
                "related": [],
                "errors": [i18n.tr(
                    language,
                    "mathlib_lookup 处理失败：{err}".format(err=exc),
                    "mathlib_lookup failed: {err}".format(err=exc),
                )],
                "local_verified": False,
                "loogle_ok": False,
            }
        self.send_result(request_id, result)

    # ------------------------------------------------------------------
    # 主循环
    # ------------------------------------------------------------------
    def _drain_workers(self, timeout_s=300.0):
        """stdin 关闭时等待在跑的请求处理完（例如单次管道调用 `printf ... | server.py`）。"""
        with self._workers_lock:
            workers = list(self._workers)
        deadline = time.monotonic() + timeout_s
        for worker in workers:
            if worker is threading.current_thread():
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            worker.join(timeout=remaining)
        if workers:
            log("stdin 已关闭，已等待 {n} 个请求处理完成".format(n=len(workers)))

    def serve(self):
        """逐行读 stdin，直到 EOF 或 shutdown。"""
        eof = False
        while not self._stop.is_set():
            try:
                line = sys.stdin.readline()
            except (KeyboardInterrupt, OSError):
                break
            if line == "":
                eof = True
                break
            line = line.strip()
            if not line:
                continue
            try:
                request = json.loads(line)
            except ValueError:
                log("收到无法解析的 JSON 行，已忽略：{line}".format(line=line[:200]))
                self.send_error(
                    "", "请求不是合法的 JSON：{line}".format(line=line[:200]), "bad_request"
                )
                continue
            self.dispatch(request, line)
        if eof and not self._stop.is_set():
            # 单次管道调用（stdin 只写一个请求就关闭）时，把结果写完再退出
            self._drain_workers()
        # 无论正常退出还是 shutdown，都清理常驻 Lean LSP 子进程
        try:
            lean_lsp.close_all()
        except Exception as exc:  # noqa: BLE001 —— 退出阶段不能因清理失败中断
            log("关闭 Lean LSP 时异常：{err}".format(err=exc))
        log("服务循环退出")
        return 0


# ---------------------------------------------------------------------------
# --check 自检
# ---------------------------------------------------------------------------


def build_check(project_root, prompts_dir=""):
    """构造 --check 输出（协议 §4.1）。"""
    project_root = os.path.abspath(project_root)
    prompts_dir_abs = os.path.abspath(
        prompts_dir or os.path.join(project_root, "prompts")
    )
    missing = prompts.missing_prompt_files(project_root, prompts_dir_abs)
    en_missing = prompts.missing_prompt_files(
        project_root, prompts_dir_abs, language=i18n.ENGLISH_LANGUAGE)
    has_api_key = bool(config.resolve_api_key(project_root))
    env = lean_runner.find_env(project_root)
    lean_env = env.get("path") or ""
    lean_toolchain = env.get("toolchain") or ""
    ok = bool(not missing and has_api_key and env.get("kind") is not None)
    return {
        "ok": ok,
        "python": platform.python_version(),
        "project_root": project_root,
        "prompts_ok": not missing,
        "missing_prompts": missing,
        # v0.9（协议 §21.3）：语言支持与按语言的提示词检查（可选增量；
        # 全局 prompts_ok 仍按默认 zh-CN 判定：英文缺失会回退中文并 warning）
        "supported_languages": list(i18n.SUPPORTED_LANGUAGES),
        "default_language": i18n.DEFAULT_LANGUAGE,
        "prompts_by_language": {
            i18n.DEFAULT_LANGUAGE: {
                "ok": not missing,
                "missing": missing,
            },
            i18n.ENGLISH_LANGUAGE: {
                "ok": not en_missing,
                "missing": en_missing,
                "fallback_ok": not missing,
            },
        },
        "has_api_key": has_api_key,
        "lean_env": lean_env,
        "lean_toolchain": lean_toolchain,
        "model_default": config.DEFAULT_MODEL,
        "provider_default": providers.DEFAULT_PROVIDER,
        "provider_count": len(providers.list_providers()),
        # v0.8（协议 §20.1）：Mathlib 查证通道摘要（可选信息；不参与 ok 判定）
        "mathlib_search": {
            "loogle_url": mathlib_lookup.resolve_loogle_url(),
            "loogle_url_env": mathlib_lookup.LOOGLE_URL_ENV,
            "local_check": bool(env.get("kind") == "lake" and env.get("is_mathlib")),
            "max_names": mathlib_lookup.MAX_NAMES,
            "max_queries": mathlib_lookup.MAX_QUERIES,
            "max_query_chars": mathlib_lookup.MAX_QUERY_CHARS,
        },
    }


def main(argv=None):
    """命令行入口。"""
    parser = argparse.ArgumentParser(
        description="Lean 证明助手 Python 后端（JSONL stdio 服务）"
    )
    parser.add_argument(
        "--project-root",
        default=os.path.dirname(_THIS_DIR),
        help="项目根目录（默认 server.py 的上一级目录）",
    )
    parser.add_argument(
        "--prompts-dir",
        default="",
        help="提示词目录（默认 <project-root>/prompts）",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="自检：输出一行 JSON 后退出",
    )
    args = parser.parse_args(argv)

    project_root = os.path.abspath(
        os.path.expanduser(args.project_root or os.path.dirname(_THIS_DIR))
    )
    prompts_dir = (
        os.path.abspath(os.path.expanduser(args.prompts_dir))
        if args.prompts_dir
        else os.path.join(project_root, "prompts")
    )

    if args.check:
        print(json.dumps(build_check(project_root, prompts_dir), ensure_ascii=False))
        return 0

    server = BackendServer(project_root, prompts_dir)
    log(
        "后端启动：version={version} python={python} project_root={root} prompts_dir={prompts} pid={pid}".format(
            version=VERSION,
            python=platform.python_version(),
            root=project_root,
            prompts=prompts_dir,
            pid=os.getpid(),
        )
    )
    return server.serve()


if __name__ == "__main__":
    sys.exit(main())
