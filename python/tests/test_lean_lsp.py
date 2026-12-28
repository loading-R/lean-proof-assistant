#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""lean_lsp.py 单测：LSP 帧编解码 / URI 归一化 / 结果规范化 / 真实 Lean LSP 集成。

真实 LSP 用例需要本机有 Lean + Mathlib 湖工程（找不到时自动 skip），覆盖：
- 首次 `lsp_goals` 请求 ≤ 60s、常驻后 warm 请求 ≤ 5s（协议 §13.2 验收标准）；
- 内容变化走 didChange（全文 + 版本号）后目标状态会更新；
- `close_all()` 之后再次请求会自动重启 LSP；
- 同一 env 的并发请求串行安全；
- `null` / 无目标位置会轮询到超时并返回中文错误。
"""

import io
import os
import pathlib
import sys
import threading
import time
import unittest

# 目录关系：<project>/python/tests/test_lean_lsp.py
TEST_DIR = os.path.dirname(os.path.abspath(__file__))
PYTHON_DIR = os.path.dirname(TEST_DIR)
PROJECT_ROOT = os.path.dirname(PYTHON_DIR)
if PYTHON_DIR not in sys.path:
    sys.path.insert(0, PYTHON_DIR)

import lean_lsp  # noqa: E402
import lean_runner  # noqa: E402

#: 真实 LSP 集成测试用的临时文件（只写 /tmp，不碰项目文件）
TEMP_FILE = "/tmp/LeanCoachLspTest.lean"
TEMP_FILE_2 = "/tmp/LeanCoachLspTest2.lean"
#: 含 sorry 的证明（sorry 在 0 基第 3 行第 2 列）
PROOF_CODE = (
    "import Mathlib\n\n"
    "example (a b : ℕ) (h : a = b) : b = a := by\n"
    "  sorry\n"
)
#: 交换等式方向后的内容（用于验证 didChange 后目标状态更新）
PROOF_CODE_CHANGED = (
    "import Mathlib\n\n"
    "example (a b : ℕ) (h : b = a) : a = b := by\n"
    "  sorry\n"
)
SORRY_LINE = 3
SORRY_CHAR = 2


def _real_mathlib_env():
    """返回可用的 Mathlib lake 环境字典；没有则返回 None（用例 skip）。"""
    try:
        env = lean_runner.find_env(PROJECT_ROOT)
    except Exception:  # noqa: BLE001 —— 探测失败按"没有环境"处理
        return None
    if not env or env.get("kind") != "lake":
        return None
    if not os.path.isdir(env.get("path") or ""):
        return None
    if not lean_runner.is_mathlib_env(env):
        return None
    return env


REAL_ENV = _real_mathlib_env()


# ---------------------------------------------------------------------------
# 纯函数：LSP 帧编解码
# ---------------------------------------------------------------------------


class TestLspFraming(unittest.TestCase):
    """`Content-Length` 帧的编码 / 解码。"""

    def test_encode_frame_content_length_is_byte_length(self):
        frame = lean_lsp.encode_frame({"text": "中文目标"})
        header, _, body = frame.partition(b"\r\n\r\n")
        self.assertTrue(header.startswith(b"Content-Length: "))
        declared = int(header.split(b":")[1].strip())
        self.assertEqual(declared, len(body))
        # UTF-8 下中文一个字符 3 字节，Content-Length 必须是字节数而不是字符数
        self.assertGreater(declared, len('{"text":"中文目标"}'))

    def test_read_frame_roundtrip_with_unicode(self):
        message = {"jsonrpc": "2.0", "id": 1, "result": {"goals": ["⊢ a = a"]}}
        frame = lean_lsp.encode_frame(message)
        stream = io.BytesIO(frame)
        body = lean_lsp.read_frame_bytes(stream)
        self.assertEqual(lean_lsp.decode_message(body), message)
        # 读完一帧后流已到末尾
        self.assertIsNone(lean_lsp.read_frame_bytes(stream))

    def test_read_multiple_frames_in_sequence(self):
        first = {"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}
        second = {"jsonrpc": "2.0", "method": "$/lean/fileProgress", "params": {}}
        stream = io.BytesIO(lean_lsp.encode_frame(first) + lean_lsp.encode_frame(second))
        self.assertEqual(lean_lsp.decode_message(lean_lsp.read_frame_bytes(stream)), first)
        self.assertEqual(lean_lsp.decode_message(lean_lsp.read_frame_bytes(stream)), second)
        self.assertIsNone(lean_lsp.read_frame_bytes(stream))

    def test_header_is_case_insensitive_and_extra_headers_allowed(self):
        raw = (
            b"content-length: 2\r\n"
            b"Content-Type: application/vscode-jsonrpc; charset=utf-8\r\n"
            b"\r\n"
            b"{}"
        )
        body = lean_lsp.read_frame_bytes(io.BytesIO(raw))
        self.assertEqual(body, b"{}")

    def test_missing_content_length_raises_protocol_error(self):
        with self.assertRaises(lean_lsp.LspProtocolError):
            lean_lsp.read_frame_bytes(io.BytesIO(b"Content-Type: x\r\n\r\n{}"))

    def test_bad_content_length_raises_protocol_error(self):
        with self.assertRaises(lean_lsp.LspProtocolError):
            lean_lsp.read_frame_bytes(io.BytesIO(b"Content-Length: abc\r\n\r\n{}"))

    def test_truncated_body_returns_none(self):
        # 声明 10 字节但只给 2 字节：视作流已结束
        frame = b"Content-Length: 10\r\n\r\n{}"
        self.assertIsNone(lean_lsp.read_frame_bytes(io.BytesIO(frame)))

    def test_decode_message_rejects_bad_json(self):
        with self.assertRaises(lean_lsp.LspProtocolError):
            lean_lsp.decode_message(b"{not json")
        with self.assertRaises(lean_lsp.LspProtocolError):
            lean_lsp.decode_message(b"[1, 2, 3]")


# ---------------------------------------------------------------------------
# 纯函数：URI / 坐标 / 结果规范化
# ---------------------------------------------------------------------------


class TestUriAndPosition(unittest.TestCase):
    """文件路径 ↔ file URI、0 基坐标归一化。"""

    def test_path_to_uri_is_absolute_and_encodes_spaces(self):
        self.assertEqual(lean_lsp.path_to_uri("/tmp/Foo.lean"), "file:///tmp/Foo.lean")
        self.assertEqual(
            lean_lsp.path_to_uri("/tmp/a b/Foo.lean"), "file:///tmp/a%20b/Foo.lean"
        )
        self.assertEqual(lean_lsp.path_to_uri(""), "")

    def test_uri_to_path_roundtrip(self):
        path = "/tmp/a b/Foo.lean"
        self.assertEqual(lean_lsp.uri_to_path(lean_lsp.path_to_uri(path)), path)
        self.assertEqual(lean_lsp.uri_to_path(""), "")

    def test_normalize_uri_prefers_file_uri(self):
        uri = "file:///tmp/FromUri.lean"
        self.assertEqual(lean_lsp.normalize_uri(uri, "/tmp/FromPath.lean"), uri)
        self.assertEqual(
            lean_lsp.normalize_uri("", "/tmp/FromPath.lean"), "file:///tmp/FromPath.lean"
        )
        self.assertEqual(lean_lsp.normalize_uri("", ""), "")

    def test_normalize_position_converts_to_non_negative_int(self):
        self.assertEqual(lean_lsp.normalize_position(3, 2), (3, 2))
        self.assertEqual(lean_lsp.normalize_position("3", "2"), (3, 2))
        self.assertEqual(lean_lsp.normalize_position("-1", "x"), (0, 0))
        self.assertEqual(lean_lsp.normalize_position(None, None), (0, 0))

    def test_is_lake_dir(self):
        self.assertFalse(lean_lsp.is_lake_dir(""))
        self.assertFalse(lean_lsp.is_lake_dir("/tmp/definitely-not-a-lake-dir"))
        self.assertFalse(lean_lsp.is_lake_dir(PROJECT_ROOT))  # 项目根本身不是 lake 工程
        if REAL_ENV:
            self.assertTrue(lean_lsp.is_lake_dir(REAL_ENV["path"]))


class TestNormalizeGoalResult(unittest.TestCase):
    """`$/lean/plainGoal` 结果 → `{goals, rendered}` 的规范化。"""

    def test_keeps_goals_and_rendered(self):
        result = lean_lsp.normalize_goal_result(
            {"goals": ["a : ℕ\n⊢ a = a"], "rendered": "```lean\na : ℕ\n⊢ a = a\n```"}
        )
        self.assertEqual(result["goals"], ["a : ℕ\n⊢ a = a"])
        self.assertEqual(result["rendered"], "```lean\na : ℕ\n⊢ a = a\n```")

    def test_synthesizes_rendered_from_goals(self):
        result = lean_lsp.normalize_goal_result({"goals": ["g1", "g2"]})
        self.assertEqual(result["goals"], ["g1", "g2"])
        self.assertEqual(result["rendered"], "```lean\ng1\n\ng2\n```")

    def test_non_dict_returns_empty(self):
        self.assertEqual(lean_lsp.normalize_goal_result(None),
                         {"goals": [], "rendered": ""})
        self.assertEqual(lean_lsp.normalize_goal_result("bad"),
                         {"goals": [], "rendered": ""})

    def test_non_string_goal_items_converted_and_empty_skipped(self):
        result = lean_lsp.normalize_goal_result({"goals": ["g1", 2, None, "  "]})
        self.assertEqual(result["goals"], ["g1", "2"])


# ---------------------------------------------------------------------------
# 错误路径（不需要真实 Lean，永远不会启动 LSP 进程）
# ---------------------------------------------------------------------------


class TestGetGoalsErrors(unittest.TestCase):
    """参数错误 / 无效环境都要返回中文 error，且不能抛异常、不能崩。"""

    def test_missing_file_location_returns_chinese_error(self):
        result = lean_lsp.get_goals(
            project_root=PROJECT_ROOT, file_path="", file_uri="", file_content="import Mathlib\n"
        )
        self.assertFalse(result["ok"])
        self.assertFalse(result["checked"])
        self.assertIn("file_path", result["error"])
        self.assertIsInstance(result["elapsed_ms"], int)

    def test_missing_file_content_returns_chinese_error(self):
        result = lean_lsp.get_goals(
            project_root=PROJECT_ROOT, file_path="/tmp/Foo.lean", file_content=""
        )
        self.assertFalse(result["ok"])
        self.assertFalse(result["checked"])
        self.assertIn("file_content", result["error"])

    def test_invalid_env_path_returns_chinese_error_without_spawning(self):
        before = lean_lsp.active_client_count()
        started = time.monotonic()
        result = lean_lsp.get_goals(
            project_root=PROJECT_ROOT,
            env_path="/tmp/no-such-lake-env-for-test",
            file_path="/tmp/Foo.lean",
            file_content="import Mathlib\n",
            line=0,
            character=0,
            timeout_s=5,
        )
        elapsed = time.monotonic() - started
        self.assertFalse(result["ok"])
        self.assertFalse(result["checked"])
        self.assertIn("未找到 Lean lake 工程", result["error"])
        # 无效 env 在解析阶段就返回，不应启动 LSP，也不应耗时
        self.assertLess(elapsed, 5.0)
        self.assertEqual(lean_lsp.active_client_count(), before)

    def test_result_fields_always_present(self):
        result = lean_lsp.get_goals(
            project_root=PROJECT_ROOT, env_path="/tmp/no-such-lake-env", file_path="/tmp/Foo.lean",
            file_content="x", line="2", character="-1",
        )
        for key in ("ok", "checked", "goals", "rendered", "file_path", "line",
                    "character", "env", "elapsed_ms", "error"):
            self.assertIn(key, result)
        self.assertEqual((result["line"], result["character"]), (2, 0))
        self.assertIsInstance(result["goals"], list)
        self.assertIsInstance(result["rendered"], str)
        self.assertIsInstance(result["error"], str)

    def test_close_all_is_idempotent(self):
        lean_lsp.close_all()
        lean_lsp.close_all()
        self.assertEqual(lean_lsp.active_client_count(), 0)


# ---------------------------------------------------------------------------
# 真实 Lean LSP 集成（协议 §13.2 验收）
# ---------------------------------------------------------------------------


@unittest.skipUnless(REAL_ENV, "本机没有可用的 Lean Mathlib 环境，跳过真实 LSP 集成测试")
class TestRealLeanLsp(unittest.TestCase):
    """真实 `lake env lean --server` + `$/lean/plainGoal` 集成测试。

    方法名用 test_01/02… 保证执行顺序（warm 与首启、didChange、重启有先后依赖）。
    """

    @classmethod
    def setUpClass(cls):
        # 保证第一个用例是"首次请求"（全新 LSP 进程）
        lean_lsp.close_all()
        cls.file_path = TEMP_FILE
        cls.file_path_2 = TEMP_FILE_2

    @classmethod
    def tearDownClass(cls):
        lean_lsp.close_all()
        for path in (cls.file_path, cls.file_path_2):
            try:
                os.remove(path)
            except OSError:
                pass

    @classmethod
    def _write(cls, path, code):
        """把测试代码写到 /tmp（didOpen 传全文，这里同时落盘便于排查）。"""
        pathlib.Path(path).write_text(code, encoding="utf-8")

    def _request(self, code=PROOF_CODE, line=SORRY_LINE, character=SORRY_CHAR,
                 timeout_s=60, file_path=None, file_uri=""):
        path = file_path or self.file_path
        self._write(path, code)
        return lean_lsp.get_goals(
            project_root=PROJECT_ROOT,
            env_path="",
            file_path="" if file_uri else path,
            file_uri=file_uri,
            file_content=code,
            line=line,
            character=character,
            timeout_s=timeout_s,
        )

    def test_01_first_request_returns_goal(self):
        """首次请求（冷启动 LSP + 加载 Mathlib）应在 60s 内拿到含 ⊢ 的目标。"""
        started = time.monotonic()
        result = self._request()
        wall_s = time.monotonic() - started
        self.assertTrue(result["ok"], "首次 lsp_goals 失败：{0}".format(result))
        self.assertTrue(result["checked"])
        self.assertEqual(result["error"], "")
        self.assertIn("⊢", result["rendered"])
        self.assertIn("⊢ b = a", result["rendered"])
        self.assertTrue(result["goals"])
        self.assertTrue(os.path.isdir(result["env"]), result["env"])
        self.assertEqual(result["file_path"], self.file_path)
        self.assertEqual((result["line"], result["character"]), (SORRY_LINE, SORRY_CHAR))
        # 协议性能要求：首次 ≤ 60s
        self.assertLessEqual(wall_s, 60.0)
        self.assertLessEqual(result["elapsed_ms"], 60000, result)

    def test_02_warm_request_is_fast(self):
        """常驻 LSP 上的第二次请求应 ≤ 5s（本机实测通常 < 100ms）。"""
        started = time.monotonic()
        result = self._request()
        wall_s = time.monotonic() - started
        self.assertTrue(result["ok"], "warm lsp_goals 失败：{0}".format(result))
        self.assertIn("⊢", result["rendered"])
        self.assertLessEqual(wall_s, 5.0)
        self.assertLessEqual(result["elapsed_ms"], 5000, result)

    def test_03_did_change_updates_goal(self):
        """文件内容变化后走 didChange（全文 + 版本号），目标状态应随之更新。"""
        result = self._request(code=PROOF_CODE_CHANGED)
        self.assertTrue(result["ok"], "didChange 后 lsp_goals 失败：{0}".format(result))
        self.assertIn("⊢ a = b", result["rendered"])
        self.assertNotIn("⊢ b = a", result["rendered"])

    def test_04_file_uri_parameter_works(self):
        """同时支持只传 file_uri（扩展用 uri.toString() 传参）。"""
        uri = pathlib.Path(self.file_path).as_uri()
        result = self._request(code=PROOF_CODE_CHANGED, file_uri=uri)
        self.assertTrue(result["ok"], "file_uri 形式失败：{0}".format(result))
        self.assertIn("⊢", result["rendered"])
        self.assertEqual(result["file_path"], "")  # 只传 uri 时 file_path 为空

    def test_05_no_goal_position_times_out_with_chinese_error(self):
        """无目标位置（import 行）返回 null：应轮询到超时后返回中文错误。"""
        result = self._request(line=0, character=0, timeout_s=2)
        self.assertFalse(result["ok"])
        self.assertTrue(result["checked"])
        self.assertIn("请稍后重试", result["error"])
        self.assertNotIn("Traceback", result["error"])
        self.assertLessEqual(result["elapsed_ms"], 15000, result)

    def test_06_concurrent_requests_are_serialized_safely(self):
        """两个线程同时请求：同一 env 串行化，都必须成功、消息不乱。"""
        results = []
        errors = []
        barrier = threading.Barrier(2)

        def worker():
            try:
                barrier.wait(timeout=10)
                results.append(self._request())
            except Exception as exc:  # noqa: BLE001 —— 测试里收集异常用于断言
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=90)
        self.assertFalse(errors, "并发请求抛异常：{0}".format(errors))
        self.assertEqual(len(results), 2)
        for result in results:
            self.assertTrue(result["ok"], "并发 lsp_goals 失败：{0}".format(result))
            self.assertIn("⊢", result["rendered"])

    def test_07_restarts_after_close_all(self):
        """close_all 后再次请求：应自动重启 LSP 并正常返回目标。"""
        lean_lsp.close_all()
        self.assertEqual(lean_lsp.active_client_count(), 0)
        result = self._request()
        self.assertTrue(result["ok"], "重启后 lsp_goals 失败：{0}".format(result))
        self.assertIn("⊢", result["rendered"])
        self.assertLessEqual(result["elapsed_ms"], 60000, result)
        self.assertEqual(lean_lsp.active_client_count(), 1)

    def test_08_did_open_second_file(self):
        """同一 LSP 下打开第二个文件（didOpen）也能拿到目标。"""
        result = self._request(
            code=PROOF_CODE, file_path=self.file_path_2
        )
        self.assertTrue(result["ok"], "didOpen 第二个文件失败：{0}".format(result))
        self.assertIn("⊢", result["rendered"])
        self.assertEqual(result["file_path"], self.file_path_2)


if __name__ == "__main__":
    unittest.main()
