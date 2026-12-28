#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""mathlib_lookup.py 单测（v0.8，PROTOCOL.md §20.1）。

覆盖：
- 名字校验 / 参数校验（类型、数量、长度）；
- 本地 #check：临时文件构造、JSONL 解析（information / error / 纯文本兜底）、
  mock subprocess 的 verify_names（成功 / 无环境 / 无 Mathlib / 超时 / 非法名）、
  进程内 LRU 缓存；可选真实 Lean（本机有 mathematics_in_lean 时跑一次）；
- Loogle：本地 http.server mock（成功 / Loogle error / 超时 / 非 JSON / HTTP 500 /
  网络失败）、LEAN_COACH_LOOGLE_URL 覆盖、User-Agent、URL 编码；
- lookup 合并：verified / missing / related 去重与顺序、local_missing、
  本地不可用降级、Loogle 失败降级、自动精确名查询、非法参数 ok:false；
- suggest_for_names / suggest_queries_for_names：查询生成、去重、≤8、失败降级。
"""

import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from urllib.parse import parse_qs, urlparse

_HERE = os.path.dirname(os.path.abspath(__file__))
_PYTHON_DIR = os.path.dirname(_HERE)
_PROJECT_ROOT = os.path.dirname(_PYTHON_DIR)
sys.path.insert(0, _PYTHON_DIR)

import mathlib_lookup  # noqa: E402

REAL_MATHLIB_ENV = os.path.join(os.path.expanduser("~"), "mathematics_in_lean")
HAS_REAL_LEAN = os.path.isdir(REAL_MATHLIB_ENV) and os.path.isfile(
    os.path.join(os.path.expanduser("~"), ".elan", "bin", "lake"))

FAKE_LAKE_ENV = {
    "kind": "lake",
    "path": "/fake/mathematics_in_lean",
    "lake": "/fake/.elan/bin/lake",
    "lean": "",
    "toolchain": "leanprover/lean4:v4.30.0",
    "source": "default",
    "is_mathlib": True,
}

EVEN_ADD_TYPE = (
    "∀ {α : Type u_1} [inst : AddCommSemigroup α] {a b : α}, "
    "Even a → Even b → Even (a + b)"
)
NAT_ADD_COMM_TYPE = "∀ (n m : ℕ), n + m = m + n"


def _jsonl(*items):
    return "\n".join(json.dumps(item, ensure_ascii=False) for item in items) + "\n"


def _info(data, line):
    return {"caption": "", "data": data, "pos": {"column": 0, "line": line},
            "severity": "information"}


def _error(data, line):
    return {"caption": "", "data": data, "pos": {"column": 8, "line": line},
            "severity": "error", "kind": "lean.unknownIdentifier._namedError"}


def _run_ok(stdout, exit_code=0, stderr=""):
    return {"ok_run": True, "stdout": stdout, "stderr": stderr,
            "exit_code": exit_code, "error": ""}


# ---------------------------------------------------------------------------
# 本地 Loogle mock HTTP server
# ---------------------------------------------------------------------------


class _MockLoogle:
    """线程内本地 HTTP server：按 respond(query) 返回 (status, body_bytes, content_type)。"""

    def __init__(self, respond):
        self.respond = respond
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                parsed = urlparse(self.path)
                params = parse_qs(parsed.query)
                query = params.get("q", [""])[0]
                outer.requests.append({
                    "path": parsed.path,
                    "query": query,
                    "raw_path": self.path,
                    "user_agent": self.headers.get("User-Agent", ""),
                })
                result = outer.respond(query)
                if isinstance(result, tuple) and len(result) == 3:
                    status, body, content_type = result
                else:
                    status, body, content_type = 200, result, "application/json"
                if isinstance(body, str):
                    body = body.encode("utf-8")
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def log_message(self, *args):  # noqa: D401 —— 静音测试日志
                return

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def url(self):
        host, port = self.httpd.server_address[:2]
        return "http://{host}:{port}/json".format(host=host, port=port)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)


def _free_port():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


# ---------------------------------------------------------------------------
# 名字 / 参数校验
# ---------------------------------------------------------------------------


class TestNamesAndValidation(unittest.TestCase):
    def test_normalize_name_valid(self):
        for raw, expected in (
            ("Even.add", "Even.add"),
            ("  Even.add  ", "Even.add"),
            ("@Even.add", "Even.add"),
            (" @Nat.add_comm ", "Nat.add_comm"),
            ("Foo.bar'", "Foo.bar'"),
            ("_private.name", "_private.name"),
            ("a1.b2", "a1.b2"),
        ):
            self.assertEqual(mathlib_lookup.normalize_name(raw), expected, raw)

    def test_normalize_name_invalid(self):
        for raw in ("", "   ", "@", "1abc", "a b", "a-b", "a)b", "a.b c",
                    "x" * 301, None, 123, ["Even.add"]):
            self.assertIsNone(mathlib_lookup.normalize_name(raw), repr(raw))

    def test_validate_lookup_args(self):
        ok = mathlib_lookup._validate_lookup_args(
            ["Even.add", " Nat.add_comm "], ["Even.add", "Even _ → Even _"])
        self.assertEqual(ok["errors"], [])
        self.assertEqual(ok["names"], ["Even.add", "Nat.add_comm"])
        self.assertEqual(ok["queries"], ["Even.add", "Even _ → Even _"])

        for names, queries in (
            ("Even.add", None),
            (None, "Even.add"),
            ({"a": 1}, None),
            ([1], None),
            ([""], None),
            (["x" * 301], None),
            (["A"] * 11, None),
            (None, ["q"] * 7),
            (None, [""]),
            (None, [1]),
            (None, ["q" * 301]),
        ):
            bad = mathlib_lookup._validate_lookup_args(names, queries)
            self.assertTrue(bad["errors"], (names, queries))

    def test_lookup_invalid_args_returns_ok_false_without_running(self):
        with mock.patch.object(mathlib_lookup, "verify_names") as verify_mock, \
                mock.patch.object(mathlib_lookup, "loogle_search") as loogle_mock:
            for names, queries in (
                ("Even.add", None),
                (["A"] * 11, None),
                (None, ["q"] * 7),
                (None, ["q" * 301]),
                ([1], None),
            ):
                result = mathlib_lookup.lookup(names=names, queries=queries)
                self.assertFalse(result["ok"], (names, queries))
                self.assertTrue(result["errors"])
                for key in ("verified", "missing", "related", "local_verified", "loogle_ok"):
                    self.assertIn(key, result)
                self.assertEqual(result["verified"], [])
                self.assertEqual(result["missing"], [])
                self.assertEqual(result["related"], [])
            self.assertFalse(verify_mock.called)
            self.assertFalse(loogle_mock.called)

    def test_lookup_empty_request_is_ok_true(self):
        result = mathlib_lookup.lookup()
        self.assertTrue(result["ok"])
        self.assertEqual(result["verified"], [])
        self.assertEqual(result["missing"], [])
        self.assertEqual(result["related"], [])
        self.assertEqual(result["errors"], [])
        self.assertFalse(result["local_verified"])
        self.assertTrue(result["loogle_ok"])


# ---------------------------------------------------------------------------
# 本地 #check：构造 / 解析 / verify_names（mock subprocess）
# ---------------------------------------------------------------------------


class TestCheckSourceAndParse(unittest.TestCase):
    def test_build_check_source(self):
        source = mathlib_lookup._build_check_source(["Even.add", "Nat.add_comm"])
        self.assertEqual(
            source,
            "import Mathlib\n#check @Even.add\n#check @Nat.add_comm\n",
        )

    def test_parse_realistic_jsonl(self):
        stdout = _jsonl(
            _info("@Even.add : " + EVEN_ADD_TYPE, 2),
            _info("Nat.add_comm : " + NAT_ADD_COMM_TYPE, 3),
            _error("Unknown constant `Even.fake`", 4),
            _error("Unknown identifier `NoSuchXYZ`", 5),
        )
        parsed = mathlib_lookup._parse_check_output(
            stdout, "", ["Even.add", "Nat.add_comm", "Even.fake", "NoSuchXYZ"])
        self.assertTrue(parsed["local_verified"])
        self.assertEqual(parsed["errors"], [])
        by_name = {item["name"]: item for item in parsed["results"]}
        self.assertTrue(by_name["Even.add"]["found"])
        self.assertEqual(by_name["Even.add"]["type"], EVEN_ADD_TYPE)
        self.assertNotIn("@", by_name["Even.add"]["type"])
        self.assertTrue(by_name["Nat.add_comm"]["found"])
        self.assertEqual(by_name["Nat.add_comm"]["type"], NAT_ADD_COMM_TYPE)
        self.assertFalse(by_name["Even.fake"]["found"])
        self.assertIn("Unknown constant `Even.fake`", by_name["Even.fake"]["error"])
        self.assertFalse(by_name["NoSuchXYZ"]["found"])
        self.assertIn("NoSuchXYZ", by_name["NoSuchXYZ"]["error"])
        self.assertEqual([item["name"] for item in parsed["results"]],
                         ["Even.add", "Nat.add_comm", "Even.fake", "NoSuchXYZ"])

    def test_parse_maps_error_by_line_when_name_not_in_message(self):
        # 报错文本里的名字不是输入名（如别名展开），按 #check 行号回退映射
        stdout = _jsonl(
            _info("Foo.alias : True", 2),
            _error("Unknown identifier `internal_helper`", 3),
        )
        parsed = mathlib_lookup._parse_check_output(
            stdout, "", ["Foo.alias", "Bar.target"])
        by_name = {item["name"]: item for item in parsed["results"]}
        self.assertTrue(by_name["Foo.alias"]["found"])
        self.assertFalse(by_name["Bar.target"]["found"])
        self.assertIn("internal_helper", by_name["Bar.target"]["error"])
        self.assertEqual(parsed["errors"], [])
        self.assertTrue(parsed["local_verified"])

    def test_parse_plain_text_fallback(self):
        stdout = (
            "Even.add : " + EVEN_ADD_TYPE + "\n"
            "Unknown constant `Even.fake`\n"
        )
        stderr = "Unknown identifier 'NoSuchXYZ'\n"
        parsed = mathlib_lookup._parse_check_output(
            stdout, stderr, ["Even.add", "Even.fake", "NoSuchXYZ"])
        by_name = {item["name"]: item for item in parsed["results"]}
        self.assertTrue(by_name["Even.add"]["found"])
        self.assertEqual(by_name["Even.add"]["type"], EVEN_ADD_TYPE)
        self.assertFalse(by_name["Even.fake"]["found"])
        self.assertIn("Unknown constant", by_name["Even.fake"]["error"])
        self.assertFalse(by_name["NoSuchXYZ"]["found"])
        self.assertIn("NoSuchXYZ", by_name["NoSuchXYZ"]["error"])
        self.assertTrue(parsed["local_verified"])

    def test_parse_import_failure_is_not_local_verified(self):
        stdout = _jsonl(_error("unknown module prefix 'Mathlib'", 1))
        parsed = mathlib_lookup._parse_check_output(stdout, "", ["Even.add"])
        self.assertFalse(parsed["local_verified"])
        self.assertTrue(parsed["errors"])
        self.assertIn("Mathlib", " ".join(parsed["errors"]))
        self.assertFalse(parsed["results"][0]["found"])

    def test_parse_garbage_is_not_local_verified(self):
        parsed = mathlib_lookup._parse_check_output("not lean output at all\n", "", ["Even.add"])
        self.assertFalse(parsed["local_verified"])
        self.assertTrue(parsed["errors"])
        self.assertFalse(parsed["results"][0]["found"])


class TestVerifyNamesMocked(unittest.TestCase):
    def setUp(self):
        mathlib_lookup.clear_verify_cache()
        self.stdout = _jsonl(
            _info("@Even.add : " + EVEN_ADD_TYPE, 2),
            _info("Nat.add_comm : " + NAT_ADD_COMM_TYPE, 3),
            _error("Unknown constant `Even.fake`", 4),
        )
        self.run_result = _run_ok(self.stdout, exit_code=1)

    def tearDown(self):
        mathlib_lookup.clear_verify_cache()

    def _verify(self, names, run_result=None, env=FAKE_LAKE_ENV, **kwargs):
        run = mock.Mock(return_value=run_result if run_result is not None else self.run_result)
        with mock.patch.object(mathlib_lookup.lean_runner, "find_env",
                               return_value=env) as env_mock, \
                mock.patch.object(mathlib_lookup, "_run_lean_check", run):
            result = mathlib_lookup.verify_names(
                names, "/tmp/project", lean_env_path=kwargs.pop("lean_env_path", ""),
                timeout=kwargs.pop("timeout", 60))
        return result, run, env_mock

    def test_success_and_cache(self):
        names = ["Even.add", "Nat.add_comm", "Even.fake"]
        result, run, env_mock = self._verify(names)
        self.assertTrue(result["local_verified"])
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["results"][0]["type"], EVEN_ADD_TYPE)
        self.assertTrue(result["results"][0]["found"])
        self.assertTrue(result["results"][1]["found"])
        self.assertFalse(result["results"][2]["found"])
        self.assertIn("Unknown constant `Even.fake`", result["results"][2]["error"])
        self.assertEqual(run.call_count, 1)
        call_args, call_kwargs = run.call_args
        self.assertEqual(call_args[0], FAKE_LAKE_ENV)
        self.assertEqual(call_args[1], mathlib_lookup._build_check_source(names))
        self.assertEqual(call_args[2], 60.0)

        # 第二次相同环境+名字：命中缓存，不再跑 Lean
        again, run2, _ = self._verify(names)
        self.assertEqual(run2.call_count, 0)
        self.assertEqual(again, result)
        # 缓存返回副本：修改第一次结果不影响缓存
        result["results"][0]["type"] = "changed"
        third, _, _ = self._verify(names)
        self.assertEqual(third["results"][0]["type"], EVEN_ADD_TYPE)

        # 名字不同 → 不命中缓存
        _, run3, _ = self._verify(["Even.add"])
        self.assertEqual(run3.call_count, 1)

    def test_cache_key_includes_env(self):
        self._verify(["Even.add"])
        other_env = dict(FAKE_LAKE_ENV, path="/other/mathlib", toolchain="v4.31.0")
        _, run2, _ = self._verify(["Even.add"], env=other_env)
        self.assertEqual(run2.call_count, 1)

    def test_no_env_degrades(self):
        result, run, _ = self._verify(
            ["Even.add"], env={"kind": None, "path": "", "lake": None, "lean": None,
                               "toolchain": "", "is_mathlib": False})
        self.assertFalse(result["local_verified"])
        self.assertFalse(run.called)
        self.assertTrue(result["errors"])
        self.assertIn("Lean", result["errors"][0])
        self.assertFalse(result["results"][0]["found"])
        self.assertTrue(result["results"][0]["error"])

    def test_core_env_without_mathlib_degrades(self):
        result, run, _ = self._verify(
            ["Even.add"], env={"kind": "core", "path": "(core)", "lake": None,
                               "lean": "/fake/lean", "toolchain": "v4.30.0",
                               "is_mathlib": False})
        self.assertFalse(result["local_verified"])
        self.assertFalse(run.called)
        self.assertTrue(result["errors"])
        self.assertIn("Mathlib", " ".join(result["errors"]))

    def test_timeout_degrades_without_raising(self):
        timeout_result = {"ok_run": False, "stdout": "", "stderr": "", "exit_code": -9,
                          "error": "本地 Lean #check 超时（超过 60 秒），已终止"}
        result, run, _ = self._verify(["Even.add"], run_result=timeout_result)
        self.assertFalse(result["local_verified"])
        self.assertTrue(result["errors"])
        self.assertIn("超时", result["errors"][0])
        self.assertTrue(result["results"][0]["error"])

    def test_invalid_names_are_filtered_and_reported(self):
        result, run, _ = self._verify(["Even.add", "bad name", "@Nat.add_comm"])
        self.assertTrue(result["local_verified"])
        self.assertEqual([item["name"] for item in result["results"]],
                         ["Even.add", "bad name", "Nat.add_comm"])
        self.assertTrue(result["results"][0]["found"])
        self.assertFalse(result["results"][1]["found"])
        self.assertIn("非法定理名", result["results"][1]["error"])
        self.assertTrue(result["results"][2]["found"])
        self.assertTrue(any("非法定理名" in err for err in result["errors"]))
        # 只把合法名字交给 Lean（@ 前缀去掉）
        source = run.call_args[0][1]
        self.assertIn("#check @Even.add", source)
        self.assertIn("#check @Nat.add_comm", source)
        self.assertNotIn("bad name", source)

    def test_more_than_ten_names_truncated_with_error(self):
        names = ["T{0}".format(i) for i in range(12)]
        result, run, _ = self._verify(names)
        self.assertEqual(len(result["results"]), 10)
        self.assertTrue(any("最多 10 个" in err for err in result["errors"]))
        source = run.call_args[0][1]
        self.assertEqual(source.count("#check @"), 10)
        self.assertNotIn("T10", source)

    def test_non_list_names(self):
        result = mathlib_lookup.verify_names({"a": 1}, "/tmp/project")
        self.assertFalse(result["local_verified"])
        self.assertEqual(result["results"], [])
        self.assertTrue(result["errors"])
        self.assertIn("字符串数组", result["errors"][0])

    def test_subprocess_timeout_path_is_caught(self):
        """_run_lean_check 真跑到超时（mock Popen.communicate 抛 TimeoutExpired）。"""
        with mock.patch.object(mathlib_lookup.lean_runner, "find_env",
                               return_value=FAKE_LAKE_ENV), \
                mock.patch.object(mathlib_lookup.lean_runner, "_build_command",
                                  return_value=(["/fake/lean", "--json", "x"], "/fake")), \
                mock.patch.object(mathlib_lookup.lean_runner, "_subprocess_env",
                                  return_value=dict(os.environ)), \
                mock.patch.object(mathlib_lookup.subprocess, "Popen") as popen_mock:
            process = popen_mock.return_value
            process.pid = 123456
            process.communicate.side_effect = [
                mathlib_lookup.subprocess.TimeoutExpired(cmd="lean", timeout=1),
                (b"", b""),
            ]
            process.poll.return_value = 0
            process.returncode = 0
            with mock.patch.object(mathlib_lookup, "_kill_process_group") as kill_mock:
                run = mathlib_lookup._run_lean_check(FAKE_LAKE_ENV, "import Mathlib\n", 1)
            self.assertTrue(kill_mock.called)
        self.assertFalse(run["ok_run"])
        self.assertIn("超时", run["error"])
        self.assertEqual(run["exit_code"], -9)


@unittest.skipUnless(HAS_REAL_LEAN, "本机没有 mathematics_in_lean / lake，跳过真实 #check")
class TestVerifyNamesRealLean(unittest.TestCase):
    """真实本地 Lean：一次批量 #check 验证 Even.add / Nat.add_comm / 不存在名。"""

    def setUp(self):
        mathlib_lookup.clear_verify_cache()

    def tearDown(self):
        mathlib_lookup.clear_verify_cache()

    def test_real_check_even_add_and_missing(self):
        result = mathlib_lookup.verify_names(
            ["Even.add", "Nat.add_comm", "NoSuchTheoremXYZ"],
            _PROJECT_ROOT,
            timeout=120,
        )
        self.assertTrue(result["local_verified"], result["errors"])
        by_name = {item["name"]: item for item in result["results"]}
        self.assertTrue(by_name["Even.add"]["found"])
        self.assertIn("Even a → Even b → Even (a + b)", by_name["Even.add"]["type"])
        self.assertIn("AddCommSemigroup", by_name["Even.add"]["type"])
        self.assertTrue(by_name["Nat.add_comm"]["found"])
        self.assertIn("n + m = m + n", by_name["Nat.add_comm"]["type"])
        self.assertFalse(by_name["NoSuchTheoremXYZ"]["found"])
        self.assertTrue(by_name["NoSuchTheoremXYZ"]["error"])


# ---------------------------------------------------------------------------
# Loogle（本地 mock HTTP）
# ---------------------------------------------------------------------------


def _even_hit():
    return {
        "name": "Even.add",
        "type": " {α : Type u_2} [AddCommSemigroup α] {a b : α} : Even a → Even b → Even (a + b)",
        "module": "Mathlib.Algebra.Group.Even",
        "doc": "`Even.add` ...",
    }


class TestLoogleSearch(unittest.TestCase):
    def test_success_urlencode_and_user_agent(self):
        seen = {}

        def respond(query):
            seen["query"] = query
            return 200, json.dumps({
                "count": 1,
                "header": "1 declaration matches",
                "hits": [_even_hit()],
            }), "application/json"

        with _MockLoogle(respond) as server:
            result = mathlib_lookup.loogle_search(
                "Even _ → Even _ → Even (_ + _)", timeout=5, base_url=server.url)
        self.assertTrue(result["ok"])
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["header"], "1 declaration matches")
        self.assertEqual(result["error"], "")
        self.assertEqual(result["suggestions"], [])
        self.assertEqual(len(result["hits"]), 1)
        hit = result["hits"][0]
        self.assertEqual(hit["name"], "Even.add")
        self.assertIn("Even a → Even b → Even (a + b)", hit["type"])
        self.assertEqual(hit["module"], "Mathlib.Algebra.Group.Even")
        self.assertIn("Even.add", hit["doc"])
        # URL 编码正确：服务端收到原始 unicode 查询
        self.assertEqual(seen["query"], "Even _ → Even _ → Even (_ + _)")
        self.assertEqual(len(server.requests), 1)
        self.assertIn("LeanProofCoach", server.requests[0]["user_agent"])
        self.assertIn("q=Even+_+%E2%86%92", server.requests[0]["raw_path"])

    def test_env_override(self):
        with _MockLoogle(lambda q: json.dumps({"count": 0, "hits": []})) as server:
            with mock.patch.dict(os.environ, {mathlib_lookup.LOOGLE_URL_ENV: server.url}):
                result = mathlib_lookup.loogle_search("Even.add", timeout=5)
        self.assertTrue(result["ok"])
        self.assertEqual(len(server.requests), 1)
        self.assertEqual(server.requests[0]["query"], "Even.add")

    def test_loogle_error_payload_is_ok_with_error_field(self):
        payload = {"error": "unknown identifier 'NoSuchTheoremXYZ'",
                   "suggestions": ['"NoSuchTheoremXYZ"']}
        with _MockLoogle(lambda q: json.dumps(payload)) as server:
            result = mathlib_lookup.loogle_search(
                "NoSuchTheoremXYZ", timeout=5, base_url=server.url)
        self.assertTrue(result["ok"])
        self.assertEqual(result["hits"], [])
        self.assertEqual(result["count"], 0)
        self.assertIn("unknown identifier", result["error"])
        self.assertEqual(result["suggestions"], ['"NoSuchTheoremXYZ"'])

    def test_non_json_response(self):
        with _MockLoogle(lambda q: (200, "<html>not json</html>", "text/html")) as server:
            result = mathlib_lookup.loogle_search("Even.add", timeout=5, base_url=server.url)
        self.assertFalse(result["ok"])
        self.assertEqual(result["hits"], [])
        self.assertEqual(result["count"], 0)
        self.assertEqual(result["kind"], "json")
        self.assertIn("JSON", result["error"])

    def test_http_error(self):
        with _MockLoogle(lambda q: (500, "oops", "text/plain")) as server:
            result = mathlib_lookup.loogle_search("Even.add", timeout=5, base_url=server.url)
        self.assertFalse(result["ok"])
        self.assertEqual(result["kind"], "http")
        self.assertIn("500", result["error"])

    def test_timeout(self):
        def slow(query):
            time.sleep(1.0)
            return json.dumps({"count": 0, "hits": []})

        with _MockLoogle(slow) as server:
            started = time.monotonic()
            result = mathlib_lookup.loogle_search("Even.add", timeout=0.25,
                                                  base_url=server.url)
            elapsed = time.monotonic() - started
        self.assertFalse(result["ok"])
        self.assertEqual(result["kind"], "timeout")
        self.assertIn("超时", result["error"])
        self.assertEqual(result["hits"], [])
        self.assertLess(elapsed, 1.0)

    def test_network_failure(self):
        port = _free_port()
        result = mathlib_lookup.loogle_search(
            "Even.add", timeout=2,
            base_url="http://127.0.0.1:{port}/json".format(port=port))
        self.assertFalse(result["ok"])
        self.assertIn(result["kind"], ("network", "http"))
        self.assertTrue(result["error"])
        self.assertEqual(result["hits"], [])

    def test_empty_or_too_long_query(self):
        result = mathlib_lookup.loogle_search("   ")
        self.assertFalse(result["ok"])
        self.assertEqual(result["kind"], "invalid")
        self.assertEqual(result["hits"], [])
        long_result = mathlib_lookup.loogle_search("x" * 301)
        self.assertFalse(long_result["ok"])
        self.assertEqual(long_result["kind"], "invalid")
        self.assertIn("300", long_result["error"])


# ---------------------------------------------------------------------------
# lookup 合并
# ---------------------------------------------------------------------------


def _local_result(names, found_map, missing_errors=None, local_verified=True):
    """构造 verify_names 的返回值。"""
    results = []
    for name in names:
        if name in found_map:
            results.append({"name": name, "found": True,
                            "type": found_map[name], "error": ""})
        else:
            results.append({
                "name": name, "found": False, "type": "",
                "error": (missing_errors or {}).get(name, "Unknown constant `{0}`".format(name)),
            })
    return {"local_verified": local_verified, "results": results, "errors": []}


class TestLookupMerge(unittest.TestCase):
    def test_verified_missing_related_merge_and_order(self):
        names = ["Even.add", "Nat.fake"]
        local = _local_result(names, {"Even.add": EVEN_ADD_TYPE})
        calls = []

        def fake_loogle(query, timeout=12, base_url=None):
            calls.append(query)
            if query == "Even _ → Even _ → Even (_ + _)":
                return {"ok": True, "query": query, "count": 2, "header": "",
                        "hits": [
                            {"name": "Even.add", "type": "loogle type", "module": "Mathlib.Algebra.Group.Even", "doc": "Even.add doc"},
                            {"name": "Even.add_neg", "type": "Even a → Even b", "module": "M.Even", "doc": ""},
                        ],
                        "error": "", "suggestions": [], "kind": ""}
            if query == "Even.add":
                return {"ok": True, "query": query, "count": 2, "header": "",
                        "hits": [
                            {"name": "Even.add", "type": "loogle type", "module": "Mathlib.Algebra.Group.Even", "doc": "Even.add doc"},
                            {"name": "Even.other", "type": "T", "module": "M.Other", "doc": ""},
                        ],
                        "error": "", "suggestions": [], "kind": ""}
            if query == "Nat.fake":
                return {"ok": True, "query": query, "count": 0, "header": "",
                        "hits": [],
                        "error": "unknown identifier 'Nat.fake'",
                        "suggestions": ['"Nat.fake"'], "kind": ""}
            return {"ok": True, "query": query, "count": 0, "header": "", "hits": [],
                    "error": "", "suggestions": [], "kind": ""}

        with mock.patch.object(mathlib_lookup, "verify_names", return_value=local) as verify_mock, \
                mock.patch.object(mathlib_lookup, "loogle_search", side_effect=fake_loogle):
            result = mathlib_lookup.lookup(
                names=names,
                queries=["Even _ → Even _ → Even (_ + _)"],
                project_root="/tmp/project",
                lean_env_path="/tmp/lean",
            )

        self.assertTrue(result["ok"])
        self.assertTrue(result["local_verified"])
        self.assertTrue(result["loogle_ok"])
        # verified：按输入顺序；type 用本地；module/doc 从 Loogle 同名补
        self.assertEqual([item["name"] for item in result["verified"]], ["Even.add"])
        verified = result["verified"][0]
        self.assertEqual(verified["type"], EVEN_ADD_TYPE)
        self.assertEqual(verified["module"], "Mathlib.Algebra.Group.Even")
        self.assertEqual(verified["doc"], "Even.add doc")
        self.assertEqual(verified["source"], "local")
        self.assertTrue(verified["verified"])
        # missing：本地判否
        self.assertEqual([item["name"] for item in result["missing"]], ["Nat.fake"])
        self.assertIn("本地 Mathlib 未找到该名字", result["missing"][0]["reason"])
        self.assertIn("Unknown constant `Nat.fake`", result["missing"][0]["reason"])
        # related：按 Loogle 命中顺序去重；排除 verified；包含 local_missing 标记
        related_names = [item["name"] for item in result["related"]]
        self.assertEqual(related_names, ["Even.add_neg", "Even.other"])
        self.assertNotIn("Even.add", related_names)
        for item in result["related"]:
            self.assertEqual(item["source"], "loogle")
            self.assertFalse(item["verified"])
        # Loogle-level error / suggestions 汇总进 errors / suggestions
        self.assertTrue(any("Nat.fake" in err and "Loogle" in err for err in result["errors"]))
        self.assertEqual(result["suggestions"], ['"Nat.fake"'])
        # 显式 query 先调；自动精确名查询对 names 去重（Even.add 不在显式 query 里）
        self.assertEqual(calls[0], "Even _ → Even _ → Even (_ + _)")
        self.assertEqual(calls[1:], ["Even.add", "Nat.fake"])
        # verify_names 收到 names；project_root / lean_env_path 透传
        self.assertEqual(verify_mock.call_args[0][0], names)
        self.assertEqual(verify_mock.call_args[0][1], "/tmp/project")
        self.assertEqual(verify_mock.call_args[1].get("lean_env_path"), "/tmp/lean")

    def test_local_missing_but_loogle_hit_gets_local_missing_flag(self):
        names = ["Nat.fake_add_comm"]
        local = _local_result(names, {})
        calls = []

        def fake_loogle(query, timeout=12, base_url=None):
            calls.append(query)
            return {"ok": True, "query": query, "count": 1, "header": "",
                    "hits": [{"name": "Nat.fake_add_comm", "type": "T", "module": "M", "doc": ""}],
                    "error": "", "suggestions": [], "kind": ""}

        with mock.patch.object(mathlib_lookup, "verify_names", return_value=local), \
                mock.patch.object(mathlib_lookup, "loogle_search", side_effect=fake_loogle):
            result = mathlib_lookup.lookup(names=names)
        self.assertEqual([m["name"] for m in result["missing"]], ["Nat.fake_add_comm"])
        self.assertEqual([r["name"] for r in result["related"]], ["Nat.fake_add_comm"])
        self.assertTrue(result["related"][0]["local_missing"])
        self.assertTrue(result["related"][0]["verified"] is False)
        self.assertEqual(result["verified"], [])
        self.assertEqual(calls, ["Nat.fake_add_comm"])

    def test_local_unavailable_marks_unverified_not_missing(self):
        names = ["Even.add", "NothingHere"]

        def fake_loogle(query, timeout=12, base_url=None):
            hits = []
            if query == "Even.add":
                hits = [{"name": "Even.add", "type": "loogle type",
                         "module": "Mathlib.Algebra.Group.Even", "doc": ""}]
            return {"ok": True, "query": query, "count": len(hits), "header": "",
                    "hits": hits, "error": "", "suggestions": [], "kind": ""}

        local = {
            "local_verified": False,
            "results": [
                {"name": "Even.add", "found": False, "type": "",
                 "error": "未找到可用的 Lean 环境，无法本地 #check 验证"},
                {"name": "NothingHere", "found": False, "type": "",
                 "error": "未找到可用的 Lean 环境，无法本地 #check 验证"},
            ],
            "errors": ["未找到可用的 Lean 环境，无法本地 #check 验证"],
        }
        with mock.patch.object(mathlib_lookup, "verify_names", return_value=local), \
                mock.patch.object(mathlib_lookup, "loogle_search", side_effect=fake_loogle):
            result = mathlib_lookup.lookup(names=names)
        self.assertTrue(result["ok"])
        self.assertFalse(result["local_verified"])
        self.assertTrue(result["loogle_ok"])
        self.assertEqual(result["verified"], [])
        self.assertEqual(result["missing"], [])
        self.assertEqual(result["unverified"], ["Even.add", "NothingHere"])
        self.assertEqual([r["name"] for r in result["related"]], ["Even.add"])
        self.assertNotIn("local_missing", result["related"][0])
        self.assertTrue(any("Lean" in err for err in result["errors"]))

    def test_queries_only_does_not_verify_locally(self):
        def fake_loogle(query, timeout=12, base_url=None):
            hits = [{"name": "Even.add", "type": "T", "module": "M", "doc": ""}] if "Even" in query else []
            return {"ok": True, "query": query, "count": len(hits), "header": "",
                    "hits": hits, "error": "", "suggestions": [], "kind": ""}

        with mock.patch.object(mathlib_lookup, "verify_names") as verify_mock, \
                mock.patch.object(mathlib_lookup, "loogle_search", side_effect=fake_loogle) as search_mock:
            result = mathlib_lookup.lookup(queries=["Even.add", "Even.add"])
        self.assertFalse(verify_mock.called)
        self.assertEqual(search_mock.call_count, 1)  # 重复 query 去重
        self.assertFalse(result["local_verified"])
        self.assertTrue(result["ok"])
        self.assertEqual([r["name"] for r in result["related"]], ["Even.add"])
        self.assertEqual(result["verified"], [])
        self.assertEqual(result["missing"], [])

    def test_loogle_failure_degrades_and_timeout_skips_rest(self):
        names = ["Alpha", "Beta", "Gamma"]

        def fake_loogle(query, timeout=12, base_url=None):
            return {"ok": False, "query": query, "count": 0, "header": "", "hits": [],
                    "error": "Loogle 查询超时（超过 12 秒）", "suggestions": [],
                    "kind": "timeout"}

        local = _local_result(names, {"Alpha": "T"})
        with mock.patch.object(mathlib_lookup, "verify_names", return_value=local), \
                mock.patch.object(mathlib_lookup, "loogle_search", side_effect=fake_loogle) as search_mock:
            result = mathlib_lookup.lookup(names=names)
        self.assertTrue(result["ok"])  # 通道失败只降级
        self.assertFalse(result["loogle_ok"])
        self.assertTrue(result["local_verified"])
        self.assertEqual([v["name"] for v in result["verified"]], ["Alpha"])
        self.assertEqual([m["name"] for m in result["missing"]], ["Beta", "Gamma"])
        self.assertEqual(result["related"], [])
        self.assertTrue(result["errors"])
        self.assertTrue(any("跳过" in err for err in result["errors"]))
        self.assertEqual(search_mock.call_count, 1)  # 超时后不再继续其余查询

    def test_loogle_network_failure_all_ok_false_but_ok_true(self):
        local = _local_result(["Even.add"], {"Even.add": EVEN_ADD_TYPE})

        def fake_loogle(query, timeout=12, base_url=None):
            return {"ok": False, "query": query, "count": 0, "header": "", "hits": [],
                    "error": "Loogle 网络请求失败：connection refused", "suggestions": [],
                    "kind": "network"}

        with mock.patch.object(mathlib_lookup, "verify_names", return_value=local), \
                mock.patch.object(mathlib_lookup, "loogle_search", side_effect=fake_loogle):
            result = mathlib_lookup.lookup(names=["Even.add"])
        self.assertTrue(result["ok"])
        self.assertFalse(result["loogle_ok"])
        self.assertEqual(result["verified"][0]["module"], "")
        self.assertTrue(result["errors"])

    def test_invalid_name_goes_to_missing(self):
        local = _local_result(["Even.add"], {"Even.add": EVEN_ADD_TYPE})

        def fake_loogle(query, timeout=12, base_url=None):
            return {"ok": True, "query": query, "count": 0, "header": "", "hits": [],
                    "error": "", "suggestions": [], "kind": ""}

        with mock.patch.object(mathlib_lookup, "verify_names", return_value=local), \
                mock.patch.object(mathlib_lookup, "loogle_search", side_effect=fake_loogle):
            result = mathlib_lookup.lookup(names=["Even.add", "bad name"])
        self.assertTrue(result["ok"])
        self.assertEqual([v["name"] for v in result["verified"]], ["Even.add"])
        self.assertEqual([m["name"] for m in result["missing"]], ["bad name"])
        self.assertIn("非法定理名", result["missing"][0]["reason"])
        self.assertTrue(any("非法定理名" in err for err in result["errors"]))

    def test_input_dedup_and_verified_order(self):
        local = _local_result(["Nat.add_comm", "Even.add"],
                              {"Nat.add_comm": NAT_ADD_COMM_TYPE, "Even.add": EVEN_ADD_TYPE})

        def fake_loogle(query, timeout=12, base_url=None):
            return {"ok": True, "query": query, "count": 0, "header": "", "hits": [],
                    "error": "", "suggestions": [], "kind": ""}

        with mock.patch.object(mathlib_lookup, "verify_names", return_value=local) as verify_mock, \
                mock.patch.object(mathlib_lookup, "loogle_search", side_effect=fake_loogle):
            result = mathlib_lookup.lookup(names=["Nat.add_comm", "Even.add", "Nat.add_comm"])
        self.assertEqual(verify_mock.call_args[0][0], ["Nat.add_comm", "Even.add"])
        self.assertEqual([v["name"] for v in result["verified"]],
                         ["Nat.add_comm", "Even.add"])


# ---------------------------------------------------------------------------
# 自动建议
# ---------------------------------------------------------------------------


class TestSuggest(unittest.TestCase):
    def test_suggest_queries_for_single_name(self):
        queries = mathlib_lookup.suggest_queries_for_names(["Nat.fake_add_comm"])
        self.assertEqual(
            queries,
            ["Nat.fake_add_comm", "fake_add_comm", '"add_comm"', '"fake_add_comm"'],
        )
        self.assertEqual(
            mathlib_lookup.suggest_queries_for_names(["Nat.add_comm"]),
            ["Nat.add_comm", "add_comm", '"add_comm"'],
        )
        self.assertEqual(mathlib_lookup.suggest_queries_for_names(["foo"]), ["foo", '"foo"'])
        # 短名字不做引号关键词检索（`"h"` 在 Loogle 会命中十几万条）
        self.assertEqual(mathlib_lookup.suggest_queries_for_names(["h"]), ["h"])
        self.assertEqual(mathlib_lookup.suggest_queries_for_names(["h2"]), ["h2"])
        self.assertEqual(mathlib_lookup.suggest_queries_for_names(["A.h"]), ["A.h", "h"])
        # 带 @ 前缀先规范化
        self.assertEqual(
            mathlib_lookup.suggest_queries_for_names(["@Nat.fake_add_comm"])[0],
            "Nat.fake_add_comm",
        )

    def test_suggest_queries_interleaved_and_deduped(self):
        queries = mathlib_lookup.suggest_queries_for_names(
            ["A.foo_bar_baz", "B.foo_bar_baz"])
        self.assertEqual(len(queries), len(set(queries)))
        self.assertEqual(queries[:2], ["A.foo_bar_baz", "B.foo_bar_baz"])
        self.assertIn("foo_bar_baz", queries)
        self.assertIn('"bar_baz"', queries)
        self.assertIn('"foo_bar_baz"', queries)

    def test_suggest_queries_empty_and_non_list(self):
        self.assertEqual(mathlib_lookup.suggest_queries_for_names([]), [])
        self.assertEqual(mathlib_lookup.suggest_queries_for_names(None), [])
        self.assertEqual(mathlib_lookup.suggest_queries_for_names(123), [])
        self.assertEqual(mathlib_lookup.suggest_queries_for_names(["", "  "]), [])

    def test_suggest_for_names_merges_dedupes_and_caps(self):
        calls = []

        def fake_loogle(query, timeout=12, base_url=None):
            calls.append(query)
            hits = []
            if query == "Nat.fake_add_comm":
                hits = [{"name": "Nat.fake_add_comm", "type": "T0", "module": "M0", "doc": ""}]
            if query == "fake_add_comm":
                hits = [{"name": "Even.add_comm", "type": "T1", "module": "M1", "doc": ""},
                        {"name": "Nat.add_comm", "type": "T2", "module": "M2", "doc": ""}]
            if query == '"add_comm"':
                hits = [{"name": "Nat.add_comm", "type": "T2", "module": "M2", "doc": ""},
                        {"name": "Int.add_comm", "type": "T3", "module": "M3", "doc": ""},
                        {"name": "Rat.add_comm", "type": "T4", "module": "M4", "doc": ""}]
            return {"ok": True, "query": query, "count": len(hits), "header": "",
                    "hits": hits, "error": "", "suggestions": [], "kind": ""}

        with mock.patch.object(mathlib_lookup, "loogle_search", side_effect=fake_loogle):
            result = mathlib_lookup.suggest_for_names(["Nat.fake_add_comm"])
        self.assertTrue(result["loogle_ok"])
        self.assertEqual(result["errors"], [])
        self.assertEqual(
            result["queries"],
            ["Nat.fake_add_comm", "fake_add_comm", '"add_comm"', '"fake_add_comm"'],
        )
        names = [item["name"] for item in result["related"]]
        self.assertEqual(names[:5], ["Nat.fake_add_comm", "Even.add_comm", "Nat.add_comm",
                                    "Int.add_comm", "Rat.add_comm"])
        self.assertEqual(len(names), len(set(names)))
        self.assertTrue(result["related"][0]["local_missing"])  # 与 missing 同名
        self.assertFalse(result["related"][1].get("local_missing", False))
        for item in result["related"]:
            self.assertEqual(item["source"], "loogle")
            self.assertFalse(item["verified"])

    def test_suggest_for_names_caps_at_eight(self):
        def fake_loogle(query, timeout=12, base_url=None):
            hits = [{"name": "Hit{0}".format(i), "type": "T", "module": "M", "doc": ""}
                    for i in range(20)]
            return {"ok": True, "query": query, "count": 20, "header": "",
                    "hits": hits, "error": "", "suggestions": [], "kind": ""}

        with mock.patch.object(mathlib_lookup, "loogle_search", side_effect=fake_loogle) as sm:
            result = mathlib_lookup.suggest_for_names(["Nat.fake_add_comm"])
        self.assertEqual(len(result["related"]), 8)
        self.assertEqual(sm.call_count, 1)  # 达到 8 条后提前停止

    def test_suggest_for_names_failure_degrades(self):
        def fake_loogle(query, timeout=12, base_url=None):
            return {"ok": False, "query": query, "count": 0, "header": "", "hits": [],
                    "error": "Loogle 查询超时（超过 12 秒）", "suggestions": [],
                    "kind": "timeout"}

        with mock.patch.object(mathlib_lookup, "loogle_search", side_effect=fake_loogle) as sm:
            result = mathlib_lookup.suggest_for_names(["Nat.fake_add_comm"])
        self.assertFalse(result["loogle_ok"])
        self.assertEqual(result["related"], [])
        self.assertTrue(result["errors"])
        self.assertEqual(sm.call_count, 1)  # 超时后跳过其余查询

    def test_suggest_for_names_empty(self):
        result = mathlib_lookup.suggest_for_names([])
        self.assertEqual(result["related"], [])
        self.assertEqual(result["queries"], [])
        self.assertTrue(result["loogle_ok"])


if __name__ == "__main__":
    unittest.main()
