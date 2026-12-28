# Lean 证明助手 —— 前后端协议与实现契约

> 本文件是团队内部契约（不是用户文档）。所有子任务必须严格遵守这里的路径、消息格式与命名，集成时以此为准。

## 1. 总体架构

```
┌────────────────────────────── VS Code ──────────────────────────────┐
│  extension.js（极薄 JS 壳：进程管理 / 命令 / 密钥 / 编辑器交互）      │
│        │  spawn(stdout/stdin JSONL)                                 │
│        ├── webview（侧边栏聊天面板：media/chat.js + chat.css）        │
│        ▼                                                            │
│  python/server.py（全部业务逻辑，兼容 Python 3.9+，无第三方依赖）      │
│    ├── deepseek_client.py  DeepSeek（OpenAI 兼容）流式 HTTP 客户端    │
│    ├── prompts.py          每次请求热加载 prompts/*.md               │
│    ├── modes.py            模式定义与教练等级策略文本                  │
│    ├── proof_policy.py     "不直接给证明" 校验 / 重试 / 降级改写       │
│    ├── lean_runner.py      调用本地 Lean（lake env lean）做编译校验    │
│    ├── lean_utils.py       Lean 代码块 / 定理 / sorry 解析            │
│    └── agent.py            单次会话编排：提示词→模型→策略→Lean 迭代    │
└─────────────────────────────────────────────────────────────────────┘
```

- **逻辑必须全部在 Python**；JS 只做 VS Code 集成与 UI，不写业务判断。
- **无第三方 Python 依赖**（只用标准库：urllib / json / subprocess / threading / queue / re / tempfile / os / pathlib / argparse）。
- **不引入 npm 构建**：扩展入口为 CommonJS 的 `extension.js`，Webview 为原生 HTML/CSS/JS。
- 所有代码 UTF-8，注释与界面文案用中文，Lean 代码/标识符用英文。
- 除本协议指定的文件外，不要改动他人负责的文件（各任务有 write scope）。

## 2. 已核实的环境事实（2026-11-24）

| 事实 | 值 |
| --- | --- |
| 工作目录 | `/path/to/lean-proof-assistant`（扩展根目录，也是 Python 的 project root） |
| DeepSeek Key | `project/.env`，内容形如 `Deepseek_api = sk-...`（变量名固定为 `Deepseek_api`，注意 key 值不含引号） |
| API Base | `https://api.deepseek.com`（OpenAI 兼容；`/chat/completions`、`/models` 均已验证可用） |
| 模型 | `deepseek-flash`（默认）、`deepseek-v4-pro`（`/models` 返回的名字，界面上用这两个） |
| 流式 | SSE，`data: {...}` 行，`data: [DONE]` 结束，delta 在 `choices[0].delta.content` |
| Lean | elan 安装于 `~/.elan`，toolchain `leanprover/lean4:v4.30.0`（`~/.elan/toolchains/leanprover--lean4---v4.30.0/bin/lean`），但 **未配置 elan 默认 toolchain**，必须用绝对路径或 `lake env` |
| Mathlib 环境 | `~/mathematics_in_lean`（lakefile.toml + lean-toolchain 4.30.0 + 已构建 Mathlib，7.4G）。在该目录执行 `lake env lean --json /tmp/x.lean` 可正常 `import Mathlib`（首次约 13 s，之后更快） |
| VS Code | 1.147.0，命令行 `code` 在 `/usr/local/bin/code`；已装 leanprover.lean4 扩展 |
| Node/npm | PATH 中没有 node/npm。**但可以用 VS Code 内置 Node**：`ELECTRON_RUN_AS_NODE=1 "/Applications/Visual Studio Code.app/Contents/MacOS/Code" -e "..."` → Node v24.22.1（用于跑 JS 单测） |
| Python | 系统 `/usr/bin/python3` = 3.9.6；`/opt/homebrew/bin/python3.12` = 3.12.16。后端必须兼容 3.9+ |
| 网络 | 可访问 api.deepseek.com / pypi / npm |

## 3. 目录与文件归属

```
project/
├── .env                       # 已有，勿改（测试 key）
├── README.md                  # root：用户文档
├── package.json               # extension-shell：VS Code 扩展清单
├── extension.js               # extension-shell：扩展入口（CommonJS）
├── media/                     # extension-shell：icon.svg / chat.css / chat.js
├── python/                    # python-core：后端
│   ├── server.py              #   JSONL stdio 服务入口（唯一入口）
│   ├── agent.py               #   单次会话编排
│   ├── deepseek_client.py     #   DeepSeek 客户端
│   ├── config.py              #   配置 / .env 读取
│   ├── prompts.py             #   提示词加载与模板变量
│   ├── modes.py               #   模式与教练等级定义
│   ├── proof_policy.py        #   教练策略校验 / 降级
│   ├── lean_runner.py         #   本地 Lean 校验
│   ├── lean_utils.py          #   Lean 代码解析
│   └── tests/                 #   python-core 自己的单测（可 mock API）
├── prompts/                   # prompt-lean：提示词（用户可改，单独文件）
│   ├── system_prompt.md       #   核心系统提示词
│   └── modes/                 #   每个模式一个文件（见 §7）
├── demo/                      # root + prompt-lean
│   ├── demo_headless.py       #   root：不带 VS Code 的一键演示
│   ├── prompt_lab.py          #   prompt-lean：提示词实验/验证脚本
│   ├── tasks.json             #   prompt-lean：demo 任务（root 的 demo 读取）
│   └── output/                #   root：demo 生成物（.md/.lean/summary.json）
├── tests/                     # root：协议 / 集成 / 真实 API 测试
├── scripts/                   # root：package_vsix.py / setup_check.py / smoke_vscode.py
└── docs/
    ├── PROTOCOL.md            # 本文件（root）
    └── PROMPT_DESIGN.md       # prompt-lean：提示词设计说明
```

## 4. Python 后端入口与协议

### 4.1 启动方式

```bash
# 正常服务模式（扩展用）
python3 python/server.py --project-root /path/to/project
# 自检模式：输出一份 JSON 到 stdout 后退出（setup_check 用）
python3 python/server.py --project-root /path/to/project --check
```

- `--project-root` 默认取 `server.py` 的上一级目录（即 project/）。
- `--prompts-dir` 可选，默认 `<project-root>/prompts`。
- stdout **只允许输出 JSONL（每行一个 JSON）**；所有人类可读日志走 stderr（`[python] ...` 前缀）。
- UTF-8；启动后不要打印 banner 到 stdout。
- `--check` 输出：
  ```json
  {"ok": true, "python": "3.9.6", "project_root": "...", "prompts_ok": true,
   "missing_prompts": [], "has_api_key": true, "lean_env": "~/mathematics_in_lean",
   "lean_toolchain": "leanprover/lean4:v4.30.0", "model_default": "deepseek-flash"}
  ```

### 4.2 请求（扩展 → Python，stdin，一行一个 JSON）

统一信封：`{"id": "<字符串，唯一>", "type": "<类型>", "payload": {...}}`，`id` 原样回传。

| type | payload | 说明 |
| --- | --- | --- |
| `ping` | `{}` | 健康检查，回 `result` |
| `models` | `{"api_key"?, "base_url"?}` | 拉取模型列表，回 `result` |
| `chat` | 见 §4.3 | 核心对话，回多个 `event` |
| `check_lean` | `{"code": "...", "lean_env_path"?, "timeout_s"?}` | 只做 Lean 校验，回 `result` |
| `lsp_goals` | 见 §13.2 | 通过本地 Lean LSP（`$/lean/plainGoal`）获取当前目标状态，回 `result` |
| `cancel` | `{"target": "<chat 的 id>"}` | 取消该 chat（取消后发 done + cancelled） |
| `shutdown` | `{}` | 退出进程 |

请求可以被并发处理（扩展同一时刻通常只有一个 chat，但要支持 ping/check_lean 穿插）。未知 type 回 error。

### 4.3 chat 请求载荷

```json
{
  "id": "r-7",
  "type": "chat",
  "payload": {
    "mode": "outline",
    "text": "用户输入的自然语言 / 选中的 Lean 代码 / 报错文本",
    "history": [
      {"role": "user", "content": "上一轮用户输入"},
      {"role": "assistant", "content": "上一轮完整回答"}
    ],
    "context": {
      "file_path": "/abs/path/Foo.lean",
      "file_name": "Foo.lean",
      "language_id": "lean4",
      "file_content": "整个文件内容（没有则为空串）",
      "selection": "当前选中的代码/文本（没有则为空串）",
      "cursor_line": 12,
      "diagnostics": [
        {"line": 3, "column": 2, "severity": "error", "message": "..."}
      ],
      "context_source": "active_editor",
      "goals": {
        "rendered": "```lean\na : ℕ\n⊢ a = a\n```",
        "goals": ["a : ℕ\n⊢ a = a"],
        "line": 6
      }
    },
    "options": {
      "model": "deepseek-flash",
      "api_key": "",
      "base_url": "https://api.deepseek.com",
      "temperature": 0.3,
      "coach_level": 2,
      "auto_lean_check": true,
      "max_lean_rounds": 1,
      "lean_env_path": "",
      "system_prompt_path": "",
      "max_history_turns": 8,
      "max_tokens": 8192
    }
  }
}
```

- 所有字段都可缺省，后端给默认值（mode 默认 `hint`，coach_level 默认 2）。
- `api_key` 为空时依次回退：环境变量 `DEEPSEEK_API_KEY` → `<project-root>/.env` 中匹配 `(?i)(deepseek.*(api|key)|api[_-]?key)` 的键。
- `base_url` 缺省 `https://api.deepseek.com`，自动去掉末尾 `/`。
- `lean_env_path` 为空时自动探测（见 §8）。
- **v0.3 起** `options.coach_level` 等教练字段移除（旧客户端传入会被忽略），模式只有 `fill_mechanical` / `explain_error`，见 §15.5。

### 4.4 响应（Python → 扩展，stdout，一行一个 JSON）

所有响应都带 `id`，且 `type` 为 `"event"`（流式过程）或 `"result"`（一次性结果），或 `"error"`。

**chat 的事件流（顺序）：**
```json
{"id":"r-7","type":"event","event":"start","mode":"outline","model":"deepseek-flash"}
{"id":"r-7","type":"event","event":"delta","text":"增量文本"}
{"id":"r-7","type":"event","event":"status","text":"正在用 Lean 校验生成的代码…"}
{"id":"r-7","type":"event","event":"done","text":"最终展示文本（以最后一轮回答为准）",
 "policy":{"coach_level":2,"violations":[],"demoted":false,"retried":false,"note":""},
 "lean":{"checked":true,"env":"~/mathematics_in_lean","final_ok":false,
         "check_target":"spliced|full-file|import-only","block_index":0,
         "truncated":false,"finish_reason":"stop",
         "rounds":[{"ok":false,"check_target":"spliced","block_index":0,
                    "errors":[{"line":3,"column":2,"severity":"error","message":"..."}],
                    "truncated":false,"finish_reason":"stop","max_tokens":8192}]},
 "usage":{"prompt_tokens":0,"completion_tokens":0,"total_tokens":0},
 "elapsed_ms":1234,"cancelled":false}
{"id":"r-7","type":"event","event":"error","message":"中文错误说明","code":"api_error"}
```

- `delta` 只包含**本次展示给用户的正文**（策略重试/Lean 修复的过程用 `status` 告知，如果修复轮也流式输出，可以继续发 `delta` 并保证最终 `text` 是拼接后的完整文本）。
- `done.text` 是展示给用户的最终文本，**v0.2.1 起以最后一轮（修复/重试后）回答为准**：发生 Lean 修复/截断重试时，前序失败轮次只记录在 `done.lean.rounds[]`，不再拼接进 `done.text`（避免把截断/坏代码块当成可应用结果）。扩展以此为准。
- 取消时：尽快停止，发 `done` 且 `"cancelled": true`，`text` 为已生成部分。
- 错误统一：`{"id","type":"error","message":"...","code":"auth|network|api|prompt|lean|bad_request|internal"}`，不要把异常栈直接抛给用户（栈写 stderr）。
- 任何情况下不要因为单个请求异常而退出进程。

**models 结果：**
```json
{"id":"r-2","type":"result","result":{"models":[{"id":"deepseek-flash","name":"DeepSeek-V4.1-Flash"},
 {"id":"deepseek-v4-pro","name":"DeepSeek-V4-Pro"}],"source":"api"}}
```
API 失败时回 `source:"fallback"` + 内置两个模型，而不是 error（保证 UI 可用）。

**check_lean 结果：**
```json
{"id":"r-3","type":"result","result":{"checked":true,"ok":true,
 "env":"~/mathematics_in_lean","toolchain":"leanprover/lean4:v4.30.0",
 "errors":[],"warnings":[{"line":5,"column":1,"severity":"warning","message":"declaration uses 'sorry'"}],
 "duration_ms":12000,"exit_code":0}}
```

**lsp_goals 结果（§13.2 新增）：**
```json
{"id":"r-9","type":"result","result":{
 "ok": true, "checked": true,
 "goals": ["a : ℕ\n⊢ a = a"],
 "rendered": "```lean\na : ℕ\n⊢ a = a\n```",
 "file_path": "/abs/Foo.lean", "line": 6, "character": 2,
 "env": "~/mathematics_in_lean", "elapsed_ms": 2345, "error": ""
}}
```
`ok=false` 时同样带 `checked` 与中文 `error`（例如"Lean LSP 正在处理，请稍后重试"/"未找到 lake 工程"），扩展据此显示可重试状态。

**ping 结果：**
```json
{"id":"r-1","type":"result","result":{"ok":true,"version":"0.9.0","python":"3.9.6","pid":123}}
```

## 5. DeepSeek 客户端要求（deepseek_client.py）

- 方法：`list_models(api_key, base_url) -> list[{id,name}]`；`stream_chat(api_key, base_url, model, messages, temperature, max_tokens, cancel_event) -> 逐块 yield`（或回调），每次 yield `{"delta": str}`，结束 yield `{"usage": {...}, "finish_reason": "stop|length"}`；`complete_chat` 返回 `{"text","usage","finish_reason"}`。`finish_reason="length"` 表示输出被 `max_tokens` 截断（agent 据此提预算重试）。
- 请求：`POST {base}/chat/completions`，headers `Content-Type: application/json`、`Authorization: Bearer <key>`，body `{"model","messages","stream":true,"temperature","max_tokens","thinking":{"type":"disabled"}}`。
- **思考模式（已实测）**：`deepseek-flash` / `deepseek-v4-pro` 默认会流式输出 `reasoning_content`，且 reasoning token 计入 `max_tokens`；长系统提示词 + 小 `max_tokens` 时正文可能为空。因此客户端默认在请求体带 `{"thinking":{"type":"disabled"}}`（两模型均验证有效）；`reasoning_effort:"low"` 不能关闭思考，不要用。若正文为空而 reasoning 非空，应发中文可读错误或自动以 disabled 重试一次，而不是发空 done。`reasoning_content` 不计入展示文本，只在 usage 里记 `reasoning_tokens`。
- 解析 SSE：只处理 `data:` 行，`[DONE]` 结束；容忍空行/注释（`:` 开头）；JSON 解析失败跳过；`delta.content` 为空忽略；`delta.reasoning_content` 忽略。
- 错误：401/403 → 中文提示“API Key 无效或无权限，请在面板中重新填写”；429 → 提示“请求过于频繁，请稍后重试”；5xx/网络 → 最多重试 2 次（指数退避 1s/2s）；超时（连接 20s，读 300s）抛可读错误。
- 取消：流读取过程中检查 `threading.Event`，取消后立即停止并返回。
- 支持 `api_key` 参数为空时抛明确错误（由 agent 层在更早处处理）。
- 不要在 Python 里读取/打印 key 全文（日志只打印前 6 位 + `...`）。

## 6. 会话编排（agent.py）

一次 chat 的处理顺序：

1. 解析配置（model、key、coach_level…），加载提示词（每次请求重新读盘，保证用户改 prompt 后立即生效）。
2. 构造 messages：
   - `system`：渲染后的 `prompts/system_prompt.md`（见 §7）。
   - `system`：渲染后的模式提示词 `prompts/modes/<mode>.md`，前缀 `当前模式：<label>（<id>）`。
   - `history`：仅保留最后 `max_history_turns*2` 条，role/content 直接使用。
   - `user`：上下文块 + 用户输入，格式固定：
     ```
     【当前文件】Foo.lean（共 293 行；行号前缀 `12| ` 仅用于定位，输出代码时不要带行号）
     ```lean
        1| import MIL.Common
        2| ...
      293| end Mathlib...
     ```
     【选中的代码】
     ```lean
     ...
     ```
     【Lean 诊断】
     - 3:2 error: ...
     【当前目标状态（Lean LSP）】
     ```lean
     ...
     ```
     【用户请求】
     <text>
     ```
     **v0.2.1 起**：`context.file_content` 真正以「逐行行号 + 完整内容」渲染（不再只有文件名/行数），模型才能在没有选中文本时按行号定位、基于整份文件补全；超过 1500 行 / 60000 字符时截断为开头 500 + 末尾 500 行（有选区时保留选区前后各 100 行）并注明省略行数。没有内容的段落省略。
3. 流式生成 + 逐块转发 `delta`。
4. **教练策略**（§7）：校验回答；违反时先自动重试 1 次（用非流式或流式均可，重试过程发 `status`），仍违反则调用 `proof_policy.demote(...)` 改写并附加说明。
5. **Lean 校验闭环**（仅当 `auto_lean_check=true` 且回答里有 Lean 代码块）：
   - **选代码块**：解析全部 ```lean 块并打分：顶格 `import` + 与 `context.file_content` 相似度 ≥0.5 → `full-file`；含与上下文同名声明 → `spliced`（把片段替换进上下文文件对应声明后再校验）；否则 `import-only`（补 `import Mathlib` 单块校验）。每轮只针对**最新一轮回答**选块；最新回答没有代码块时**不回退旧块**，而是发 status + 用更强 prompt 重新请求（"只输出完整 ```lean 代码块，不要解释"）。
   - **截断检测**：`finish_reason=length`、未闭合 ``` 围栏、未闭合 `/- … -/` 注释都记 `truncated=true`；若截断，自动把修复轮 `max_tokens` 提到 `max(16384, 当前*2)`（上限 32768）并重新请求完整代码块。
   - 有 error 且轮数未用完：发 status，把真实报错（spliced 时映射回原文件行号）作为新 user 消息追加，再生成、再校验；spliced 修复要求给「该声明的完整代码块」，full-file 要求完整文件。
   - `done.lean.rounds` 记录每轮结果（`ok/errors/check_target/block_index/truncated/finish_reason/max_tokens`）；`final_ok` 为最后一轮是否通过。
   - **最终展示文本**：一旦发生修复/截断重试，`done.text` 只保留**最后一轮**回答；前序轮次只在 `rounds[]` 里（不再拼接，避免未闭合围栏/坏代码块污染 UI 与“应用修改”）。若最后一轮仍截断/失败，补闭合围栏并加中文提示，不把前序坏块当最终答案。
   - 校验失败/超时不能作废回答：照常发 done，lean 字段里说明。
6. 发送 `done`。

## 7. 模式、教练等级与提示词契约

> **v0.3 起本节作废**：产品改为「Lean 证明助手」，只有两个功能、没有教练等级；以 **§15** 为准。以下内容仅作历史参考。

### 7.1 模式（modes.py 与 prompts/modes/*.md 一一对应）

| mode id | 界面标签 | 用途 | 策略类别 |
| --- | --- | --- | --- |
| `nl2lean` | 自然语言 → Lean | 把自然语言命题转成 Lean 4 定理陈述 + 证明框架 | `no_complete` |
| `outline` | 证明框架 | 设计证明思路、关键引理、Lean 骨架 | `no_complete` |
| `dirty_work` | 补机械步骤 | 只补全机械性小目标（不等式链、`1>0`、`a>0 → a≥0` 等） | `dirty` |
| `hint` | 卡住了求提示 | 分级给提示，默认不给代码/不给证明 | `no_complete` |
| `fix_error` | 修 Lean 报错 | 根据真实报错修复；只允许机械性修复 | `dirty` |
| `explain` | 解释代码/目标 | 讲解 Lean 含义、目标、报错原因 | `no_complete` |

`no_complete`：回答中**不允许**出现任何"完整定理证明"（定理声明后 `by` 体里没有 `sorry`/`admit`，且不是 `example ... := rfl` 这类一行平凡式）。允许出现 `sorry` 占位的骨架、`have ... := by sorry` 子目标。
`dirty`：允许完成**机械性**证明（判据：证明体 ≤ 12 行、只使用安全 tactic 集合、无 `sorry`）；若完整证明超长/使用归纳等复杂结构，视为违规。

安全 tactic 集合（`dirty` 判据用）：`exact apply intro intros simp simpa omega norm_num linarith ring positivity decide rfl assumption constructor refine calc use rw rwa trans norm_cast push_cast field_simp`。出现 `induction`、`cases`、`rcases`、`obtain`、`nlinarith` 等视为非机械。

### 7.2 教练等级（coach_level）

| level | 名称 | 规则 |
| --- | --- | --- |
| 1 | 严格提示 | 任何模式都不允许完整证明；`dirty_work` 也只给提示与骨架 |
| 2 | 标准（默认） | 按模式类别执行：`no_complete` 不允许完整证明；`dirty` 允许机械性完整证明 |
| 3 | 参考答案 | 允许给出完整证明，但必须在回答开头标注 `> 参考答案（建议先自己尝试）`，并在代码后说明思路 |

Python 端 `modes.py` 提供 `coach_policy_text(level, mode)` 生成中文策略说明，用于替换系统提示词里的 `{{coach_policy}}` 占位符；`proof_policy.py` 做实际校验/改写（不能只靠提示词）。

### 7.3 提示词文件

- `prompts/system_prompt.md`：角色、总体原则、输出格式、占位符。
- `prompts/modes/<mode>.md`：该模式的专属指令。
- 支持占位符（由 prompts.py 替换，未知占位符原样保留）：
  `{{coach_level}}`（数字）、`{{coach_policy}}`（§7.2 生成的中文策略段）、`{{mode_label}}`、`{{mode_id}}`、`{{today}}`。
- 每次请求重新读取，文件缺失要在 error 中明确告知路径。
- 自定义系统提示词：chat options 里的 `system_prompt_path` 非空时用它替换 `prompts/system_prompt.md`（模式文件仍从 prompts 目录读）；读不到时回退默认并向 stderr 记 warning。
- 内容用中文，要求模型输出中文解释 + ```lean 代码块；未完成处必须 `sorry` 并加 `-- TODO:` 注释。

### 7.4 策略校验与降级（proof_policy.py）

- `analyze(text) -> {"blocks":[...], "theorems":[{"name","complete","proof_lines","tactics"}], "has_code": bool}`
- `enforce(text, mode, coach_level, main_statement=None) -> (new_text, info)`：
  - 计算违规列表 `violations`（`{"kind":"complete_proof","theorem":"...","detail":"..."}`）。
  - 若违规：优先由 agent 触发一次重试；重试仍违规则 `demote_to_skeleton(text)`：
    - 对违规的 Lean 代码块，把 `theorem ... := by` 后面的证明体替换为：
      ```
      by
        -- TODO（教练模式）：请根据上面的提示自行补全；可在面板把“提示强度”调到 3 查看参考答案
        sorry
      ```
    - 保留 imports、definitions、未违规的代码；在回答末尾追加一句说明。
  - level 3 不降级，只在缺少"参考答案"标注时补上标注。
- 判据实现不要用 LLM，用确定性解析（正则 + 括号/缩进扫描即可，允许启发式，但要处理 `:= by`、终止于下一个顶层声明）。
- 单测至少覆盖：完整证明检测、sorry 检测、`calc` 链、`example`、嵌套 `have`、代码块外文本、level 3 标注。

## 8. Lean 校验（lean_runner.py）

- 探测环境（顺序）：
  1. 请求/设置里的 `lean_env_path`（校验目录内有 `lakefile.toml` 或 `lakefile.lean`）；
  2. 环境变量 `LEAN_COACH_ENV`；
  3. `<project-root>/lean-env`；
  4. `~/mathematics_in_lean`（当前机器有效，含 Mathlib）；
  5. `~/.elan/toolchains/*/bin/lean` 直接调用（只能校验无 Mathlib 的代码）。
- 有 lake 环境时执行：`cwd=<env>`，`[lake, "env", "lean", "--json", <tmp.lean>]`；`lake` 路径解析：`PATH` 里找，找不到用 `~/.elan/bin/lake`；超时默认 180s（`timeout_s` 可覆盖）。临时文件写到系统临时目录，文件名 `LeanCoachCheck.lean`，用后删除。
- 无 lake 环境时：直接 `[lean, "--json", tmp]`，并在结果里 `env:"(core)"`、`toolchain` 尽力从 `lean --version` 解析。
- 解析 `--json` 每行：`severity`（error/warning/info）、`pos.line/column`、`caption`/`data` 作为 message。
- **已实测确认（2026-11-24）**：Lean `--json` 的 `pos.line` 是 **1 基**，`pos.column` 是 **0 基**（例：第 2 行缩进两格写 `rfl` 报错得到 `{"line":2,"column":2}`）。因此输出给 VS Code 的 0 基坐标：`line = pos.line - 1`，`column = pos.column`。测试里固定这组期望值。
- 解析 `caption`/`data` 组成完整中文/英文报错；数组型字段也接受。
- 结果字段见 §4.4 check_lean；`ok = 没有 error`（warning 不算失败，`sorry` 是 warning）。
- 补 import：若代码块里没有任何 `^import ` 行且使用 Mathlib 环境，则在代码最前面加 `import Mathlib\n\n` 再校验。

## 9. 扩展侧契约（extension-shell）

### 9.1 package.json 关键字段

> **v0.3 起命令与设置按 §15.5 调整**（删除 3 个模式命令、coachLevel/autoLeanCheck/maxLeanRounds 设置等）；以下列表含旧内容，仅作历史参考。

- `"name": "lean-proof-coach"`，`"displayName": "Lean 证明助手"`，`"version": "0.9.0"`，`"engines": {"vscode": "^1.85.0"}`，`"main": "./extension.js"`，`"activationEvents": ["onStartupFinished", "onView:leanProofCoach.chat", "onLanguage:lean4"]`（激活时只注册命令/视图、不 spawn 后端；onStartupFinished 便于无 Lean 语言扩展时也能激活做冒烟），`"categories": ["Other"]`。
- contributes：
  - `viewsContainers.activitybar`：`{"id":"leanProofCoach","title":"Lean 证明助手","icon":"media/icon.svg"}`
  - `views`：`{"leanProofCoach":[{"type":"webview","id":"leanProofCoach.chat","name":"证明教练"}]}`
  - commands（id / title，全部中文标题）：
    `leanProofCoach.openChat` 打开聊天面板；`leanProofCoach.explainSelection` 解释选中代码；
    `leanProofCoach.designProof` 设计证明框架；`leanProofCoach.fillDirtyWork` 补充机械步骤；
    `leanProofCoach.hint` 给我提示；`leanProofCoach.fixErrors` 修复 Lean 报错；
    `leanProofCoach.checkFile` 用 Lean 校验当前文件；`leanProofCoach.setApiKey` 设置 API Key；
    `leanProofCoach.selectModel` 选择模型；`leanProofCoach.openSystemPrompt` 打开系统提示词；
    `leanProofCoach.newSession` 新建会话；`leanProofCoach.restartBackend` 重启后端；
    `leanProofCoach.showOutput` 查看后端日志。
  - menus：`editor/context` 放解释选中/设计框架/补机械步骤/修复报错（`when: editorHasSelection || resourceLangId == lean4`）；`commandPalette` 全显示。
  - configuration（`contributes.configuration`，全部 `scope: window`）：
    - `leanProofCoach.model`（string，默认 `deepseek-flash`）
    - `leanProofCoach.baseUrl`（string，默认 `https://api.deepseek.com`）
    - `leanProofCoach.pythonPath`（string，默认 `python3`）
    - `leanProofCoach.leanEnvPath`（string，默认 `""` 自动探测）
    - `leanProofCoach.coachLevel`（number 1/2/3，默认 2）
    - `leanProofCoach.autoLeanCheck`（boolean，默认 true）
    - `leanProofCoach.maxLeanRounds`（number，默认 1）
    - `leanProofCoach.temperature`（number，默认 0.3）
    - `leanProofCoach.maxHistoryTurns`（number，默认 8）
    - `leanProofCoach.systemPromptPath`（string，默认 `""`，空=使用扩展内置 prompts/system_prompt.md）
- **API Key 用 `context.secrets`（SecretStorage）**，key 名 `leanProofCoach.apiKey`；不进设置、不落日志。
- 不写 `.env`。

### 9.2 后端进程管理

- 首次需要时 spawn：`spawn(pythonPath, [serverPath, "--project-root", projectRoot], {cwd: projectRoot, env: {...process.env, PYTHONUNBUFFERED:"1", PYTHONIOENCODING:"utf-8"}})`。
- 用 `readline` 读 stdout 逐行 JSON.parse；行解析失败 → 输出到 OutputChannel，不崩溃。
- stderr → OutputChannel（`Lean 证明助手`）与调试日志。
- 每个请求分配 id（如 `r-1`），维护 `pending: Map<id, {resolve,onEvent,reject}>`；超时（chat 300s，check_lean 240s，因为后端 Lean 默认超时 180s，其余 30s）。
- `cancel` 直接向 stdin 写 `{"id":..., "type":"cancel","payload":{"target":id}}`。
- 进程退出：给所有 pending 报错，标记后端不可用；下次请求自动重启（最多连续重启 3 次）。
- 启动时发 `ping`（15s 超时），成功后在 webview 状态里显示后端版本。
- 扩展 deactivate 时 kill 进程。
- **开发冒烟钩子（仅当环境变量 `LEAN_COACH_SELFTEST` 指向一个可写 JSON 路径时启用）**：激活后自动 spawn 后端 ping、执行 `leanProofCoach.openChat` 打开侧边栏、等待 webview 的 `ready` 消息（20s 超时），把 `{activated, backend:{ok,version}, webviewReady, error}` 写入该路径，然后执行 `workbench.action.quit` 退出。正常用户环境（无该变量）不启用。用于 root 的 `scripts/smoke_vscode.py`。

### 9.3 扩展 ↔ Webview 消息

Webview 资源通过 `webview.asWebviewUri(Uri.joinPath(extensionUri,"media",...))` 加载；CSP：`default-src 'none'; style-src ${webview.cspSource} 'unsafe-inline'; script-src 'nonce-...'; img-src ${webview.cspSource} data:`。

**Webview → 扩展：**
| type | 字段 | 行为 |
| --- | --- | --- |
| `ready` | — | 回 `state`，并按需拉模型列表 |
| `chat` | `text, mode, useContext(bool)` | 组装上下文并发后端 chat；流式回 `stream/start/done/error` |
| `cancel` | `id` | 取消指定 chat |
| `insert` | `code, replaceSelection(bool)` | 插入/替换当前编辑器选区 |
| `copy` | `text` | 写剪贴板 |
| `saveKey` | `key` | 存 SecretStorage，回 `state` |
| `clearKey` | — | 删 SecretStorage，回 `state` |
| `refreshModels` | — | 重新拉模型列表 |
| `setModel` | `model` | 写全局配置 `leanProofCoach.model` |
| `setCoachLevel` | `level` | 写全局配置 |
| `setAutoLeanCheck` | `enabled` | 写全局配置 |
| `newSession` | — | 清历史 |
| `checkFile` | — | 用后端校验当前 lean 文件，结果回 `leanResult`，并写入诊断集合 |
| `openSystemPrompt` | — | 打开 prompts/system_prompt.md（若配置了外部路径则打开该文件） |
| `openSettings` | — | `workbench.action.openSettings`，filter `leanProofCoach` |
| `selectContextFile` | `{uri}` | 选择对话上下文文件（空串=跟随活动编辑器），回 `state`/`files`/`context`/`goals` |
| `refreshFiles` | — | 重新推送 `files` |
| `refreshGoals` | — | 强制刷新目标状态（`goals`） |
| `applyEdit` | `{code, messageId?}` | 把代码块按最小 diff 应用到目标 Lean 文件；先弹确认框，结果回 `editResult` |
| `setAutoGoals` | `{enabled}` | 写全局配置 `leanProofCoach.autoGoals`，并回 `state` |

**扩展 → Webview：**
| type | payload |
| --- | --- |
| `state` | `{model, models:[{id,name}], baseUrl, coachLevel, autoLeanCheck, hasKey, keyPreview, backend:{ok,version}, leanEnv, systemPromptPath, version, modeLabels:{...}}` |
| `start` | `{id, mode}` |
| `stream` | `{id, text}`（增量） |
| `done` | `{id, text, policy, lean, usage, elapsedMs}` |
| `error` | `{id, message}` |
| `status` | `{id, text}` |
| `leanResult` | `{ok, errors, warnings, env, durationMs}` |
| `log` | `{message}` |
| `context` | `{fileName, selectionPreview, hasEditor, selectedFileName, selectedFileUri, contextSource, cursorLine, dirty}`（编辑器/上下文文件变化时推送） |
| `files` | `{selectedUri, files:[{uri,name,path,dirty,active,isLean}]}`（打开 Lean 文件变化时推送） |
| `goals` | `{ok, checked, rendered, goals, filePath, fileName, line, character, env, elapsedMs, error, loading}`（目标状态刷新） |
| `editResult` | `{ok, strategy, filePath, added, removed, message}`（应用修改结果） |

### 9.4 Webview UI 要求（media/chat.js + chat.css）

- 侧边栏聊天界面，全中文；跟随 VS Code 明暗主题（`--vscode-*` 变量）。
- 顶部：标题 + 模型下拉框（支持刷新）、提示强度选择（1 严格 / 2 标准 / 3 参考答案）。
- 设置区（可折叠）：API Key 输入（password，保存/清除、显示"已保存 sk-…39"）、Base URL、自动 Lean 校验开关、打开系统提示词按钮。
- 模式选择：6 个模式按钮/标签（自然语言→Lean、证明框架、补机械步骤、求提示、修报错、解释）。
- 输入区：多行输入、Ctrl/Cmd+Enter 发送、上下文开关（默认开，显示当前文件/选中行数）、发送/停止按钮。
- 消息区：用户/助手气泡；助手消息支持简易 Markdown（标题、列表、粗体、行内代码、```lean 代码块），代码块有"插入"和"复制"按钮；流式追加；错误/状态提示。
- 空状态：欢迎语 + 3 个示例问题（点击填入输入框）。
- 新建会话、滚动到底部、禁用发送当无 key 且无 .env 时提示（后端仍可用 .env，所以不强制阻塞）。
- 无第三方库、无构建步骤；JS 语法必须能被 Node 直接 `--check` 通过。
- **（v0.2）上下文/目标面板**：顶部增加可折叠面板：`上下文文件` 下拉（跟随活动编辑器 + 所有打开的 Lean 文件，标脏点）、刷新文件按钮；`目标状态` 区域显示 Lean LSP rendered goals、文件/行号/环境、加载与错误状态、自动刷新开关、手动刷新按钮。
- **（v0.2）流式不闪**：流式输出期间**禁止**对整条消息做 innerHTML 重建；只向一个稳定的 live 文本节点追加 delta（`textNode.appendData`），done 时再一次性渲染 Markdown；滚动只在用户位于底部时用 requestAnimationFrame 调整。
- **（v0.2）代码块按钮**：依次为「应用修改」「插入」「复制」；应用修改前由扩展弹确认框。

## 10. Demo 任务格式（demo/tasks.json，prompt-lean 产出，root 消费）

```json
{"tasks": [
  {"id": "outline-irrational", "title": "证明框架示例", "mode": "outline",
   "text": "请为命题……设计 Lean 4 证明框架。", "context": "（可选）已有 Lean 代码",
   "check_lean": true, "coach_level": 2}
]}
```
- 至少 3 个任务，覆盖：`nl2lean`、`outline`、`dirty_work`（可再加 `hint`）。
- `check_lean: true` 的任务，root 的 demo 会提取回答里最后一个 ```lean 块，经 `python/server.py` 的 check_lean 校验（Mathlib 环境，可接受 sorry warning）。
- prompt-lean 负责先用 `demo/prompt_lab.py` 真实调用 API 验证这些任务输出符合教练策略、Lean 能编译，再定稿。

## 11. 测试与验收

- `python/server.py --check` 正常。
- `tests/test_protocol.py`（root）：spawn 后端 → ping/models/check_lean（用一段含 sorry 的代码，期望 warning + ok=true）→ 一个极短 chat（真实 API，短 max_tokens）→ 断言 done/policy 字段存在。
- `python/tests/`（python-core）：client（mock HTTP）、policy、prompt 渲染、lean 解析的单测，确保 `python3 -m unittest discover` 可跑。
- `extension.js` 与 `media/chat.js` 用 `ELECTRON_RUN_AS_NODE=1 <Code> --check file.js` 做语法检查；再用 mock `vscode` 模块做 activate 冒烟（root 负责）。
- `scripts/package_vsix.py`：不依赖 npm 打出 `lean-proof-coach-0.1.0.vsix`（标准 vsix zip：`extension.vsixmanifest` + `[Content_Types].xml` + `extension/`），排除 `.env`、`demo/output`、`__pycache__`、`node_modules`、`.vscode`。
- `scripts/smoke_vscode.py`：隔离用户目录启动 VS Code 扩展开发宿主，验证插件激活、后端 ping、Webview 加载、目标状态（LSP goals）请求（允许短暂弹窗，自动关闭）。
- （v0.2）`python/tests/test_lean_lsp.py`：LSP framing / 真实 `$/lean/plainGoal`（无 Lean 环境时 skip）；`tests/test_protocol.py` 增加 lsp_goals 真实用例，断言 `rendered` 含 `⊢`。
- （v0.2）扩展侧 mock 测试：文件列表/selectContextFile、goals 刷新与去抖、自动打开一次、applyEdit 的 full-file/declaration/selection/insert 四种策略与确认框（mock `showInformationMessage` 选择「应用修改」）。

## 12. 协作约束

- 只改自己 write scope 内的文件；需要别人文件时发消息/在汇报里说明，不要动手改。
- 每完成一个阶段，在最终回复里报告：改了哪些文件、怎么验证的、遗留问题。
- 所有新代码加中文注释；不要引入第三方依赖；不要改 `.env`。
- 不要执行破坏性命令（不删用户文件、不全局安装、不动 `~/mathematics_in_lean` 内文件；Lean 校验只用 /tmp 临时文件）。
- API 测试使用 `project/.env` 的 key，控制调用次数（单次测试 ≤ 3 个请求，max_tokens 小），不要刷大量请求。


## 13. 第二轮增量契约（v0.2：Lean LSP infoview / 文件切换 / 自动打开 / 就地修改 / 流式渲染）

> 本节的优先级高于前文的旧描述：凡是本节涉及的字段/消息/行为，以本节为准。版本号升到 `0.2.1`（v0.2 功能 + v0.2.1 修复，见 §14）。

### 13.1 目标

1. **Lean LSP infoview**：Python 后端直连 `lake env lean --server`，用 `$/lean/plainGoal` 拿目标状态，Webview 顶部「目标状态」面板显示，随光标/文件变化自动刷新，并作为 chat 上下文的一部分发给模型。
2. **上下文文件切换窗口**：Webview 顶部/输入区增加「上下文文件」下拉，可在**不选中文本**的情况下把指定打开 Lean 文件的**整份内容**作为对话上下文；也可选「跟随活动编辑器」（默认）。
3. **自动打开到左侧**：打开/切换到 `.lean` 文件时，若插件面板尚未显示，自动聚焦左侧边栏聊天面板（每个窗口只自动一次）；设置 `leanProofCoach.autoOpenWithLeanFile` 可关。
4. **就地修改**：补全/修复证明时，代码块「应用修改」按最小 diff 修改当前已有的 Lean 文件（而不是插入新块），应用前弹确认框展示 `+A/−R` 行。
5. **流式不闪**：见 §13.10。

### 13.2 `lsp_goals` 请求/结果

请求（扩展 → Python，`type: "lsp_goals"`）：
```json
{"id":"r-9","type":"lsp_goals","payload":{
  "file_path": "/abs/Foo.lean",
  "file_uri": "file:///abs/Foo.lean",
  "file_content": "整份文件内容",
  "line": 12,
  "character": 2,
  "lean_env_path": "",
  "timeout_s": 60
}}
```
- `line` / `character` 均为 **0 基**（LSP 坐标）。`lean_env_path` 空则按 §8 自动探测。
- 后端维护**常驻** Lean LSP 子进程（每个 env 一个）：启动命令 `[lake, "env", "lean", "--server"]`，cwd=env，PATH 加 `~/.elan/bin`；初始化后对文件 `didOpen`（首次）或 `didChange`（全文），再发 `$/lean/plainGoal`；返回 `null` 时内部轮询重试，直到 `timeout_s`（默认首次 60s、之后 20s）。
- 结果见 §4.4；`checked` 表示"确实向 Lean LSP 发起了查询"，`ok` 表示拿到结果。没有 Lean 环境时 `ok=false, checked=false, error="未找到 Lean lake 工程..."`。
- LSP 子进程要求：处理 server→client 请求（`client/registerCapability`、`workspace/configuration`、各种 `*/refresh` 一律回空结果），忽略无关 notification；进程退出后下次请求自动重启；`shutdown` 请求时清理；stderr 写日志。
- 线程安全：同一 env 的请求串行化；不同请求可并发但不打乱 LSP 消息。

### 13.3 chat context 新增字段

扩展在 chat 的 `context` 中可附加：
```json
"context_source": "active_editor" | "selected_file",
"goals": {"rendered": "...", "goals": ["..."], "line": 12}
```
后端在 user 消息上下文块中，于【Lean 诊断】之后、`【用户请求】`之前，渲染：
```
【当前目标状态（Lean LSP）】
```lean
<rendered 去掉最外层 ```lean 围栏后的纯文本；直接放 goals[0..] 亦可>
```
```
`agent.py` 需容错：`goals` 缺失/为空/格式不对时忽略。

### 13.4 扩展 → Webview 新消息

| type | payload | 说明 |
| --- | --- | --- |
| `files` | `{selectedUri, files:[{uri,name,path,dirty,active,isLean}]}` | 打开中的 Lean 文件列表；`selectedUri=""` 表示跟随活动编辑器；活动文件变化时推送 |
| `goals` | `{ok, checked, rendered, goals, filePath, fileName, line, character, env, elapsedMs, error, loading}` | 目标状态；`loading=true` 表示已发请求等待中；失败时带可读 `error`，前端显示"重试" |
| `editResult` | `{ok, strategy:"full-file"|"declaration"|"selection"|"insert"|"none", filePath, added, removed, message}` | 应用修改结果 |

`state` 消息追加字段：`autoOpenWithLeanFile`、`autoGoals`、`contextSource`、`selectedFileName`、`selectedFileUri`。
`context` 消息按 §9.3 的 v0.2 定义。

### 13.5 Webview → 扩展 新消息

`selectContextFile {uri}`、`refreshFiles`、`refreshGoals`、`setAutoGoals {enabled}`、`applyEdit {code, messageId?}`（见 §9.3 表）。

### 13.6 目标状态刷新（扩展逻辑）

- 触发（防抖 400–600ms，合并）：活动编辑器切换、选区/光标变化、文档内容变化（仅目标 lean 文档）、`selectContextFile`、`refreshGoals`、后端重启、`leanEnvPath` 设置变化。
- 只有当 Webview 在显示时才请求；请求中避免重复发送（单飞 + 序号丢弃过期结果）。首次启动 LSP 可能十几秒，前端显示"正在启动 Lean LSP（首次加载 Mathlib，可能需要十几秒）"。
- 目标文件/位置：`selectedContextUri` 指向的已打开文档；若该文档就是活动编辑器，用其光标；否则用该文档上次记录的光标（`Map<uri, {line,character}>`，默认 1 行 0 列）。行号为 **0 基**传给后端。
- 自动刷新开关 `leanProofCoach.autoGoals`（默认 true）关闭后只在点击刷新时请求。
- 结果缓存按 `uri + line + character + 文档版本`，避免光标微小变化重复起请求；但文档变化后必须失效。

### 13.7 上下文文件选择（扩展逻辑）

- 文件列表：`vscode.workspace.textDocuments` 中 `languageId === "lean4"` 或扩展名 `.lean` 的文档；每项含 `uri.toString()`、文件名、完整路径、`isDirty`、是否活动；活动文件排最前，然后按名称排序。
- 默认 `selectedUri=""` = 跟随活动编辑器。选择某文件后，聊天上下文改为该文件**整份内容**（`context_source:"selected_file"`），即使它不是活动编辑器；选区只在该文件就是活动编辑器且确有选区时才带上。
- 该文件被关闭或改非 lean 时回退为跟随活动编辑器，并 push 一次 `files`/`state` 提示。
- 聊天上下文构建函数改为 `buildEditorContext(useContext, selectedUri)`；`postContext`/`postState`/`files` 同步更新。

### 13.8 自动打开到左侧

- 新增设置 `leanProofCoach.autoOpenWithLeanFile`（boolean，默认 `true`）。
- 扩展激活后监听 `onDidOpenTextDocument` 与 `onDidChangeActiveTextEditor`；当目标文档是 Lean 文件、设置为 true、且本窗口尚未自动打开过（`_autoOpenedOnce`）时，延迟 ~150ms 调 `controller.openChatPanel()`（内部 `vscode.commands.executeCommand('leanProofCoach.chat.focus')`，失败时尝试 `workbench.view.extension.leanProofCoach`）。
- 面板位置跟随 VS Code 侧边栏设置（默认左侧）；只在首次自动打开，避免每次切文件抢焦点；命令/手动打开不受限制。

### 13.9 应用修改（最小 diff + 确认框）

`applyEdit` 由扩展处理（`extension.js` 内实现纯函数 `computeMinimalEdits(baseText, newText)` 便于 mock 单测）：

1. **目标文档**：`messageId` 对应的聊天上下文文件（若仍打开）→ 当前 `selectedContextUri` 文档 → 活动编辑器；都没有则告警并回 `strategy:"none"`。
2. **策略判定（v0.2.1 收紧）**：
   - `full-file`：**必须**与目标全文行级相似度 ≥ **0.55**（仅含 `import` 不再判整文件；旧行为“有 import 就 full-file”导致助手片段替换整份文件）；用行级 diff 生成最小替换区间；改动 >400 行或片段 >60 个时二次确认。
   - `declaration`：代码中能解析出 `theorem|lemma|example|def|instance|structure|inductive` 声明名，且目标文件存在同名声明：把目标声明（声明起始行到下一个顶层声明/`end`/EOF）替换为代码块（丢弃片段自带的 `import`/前置说明注释；替换范围禁止从第 0 行开始）。
   - `selection`：目标是活动编辑器且选区非空：替换选区。
   - `insert`：其余情况：沿用原来的插入逻辑（带缩进），但仍弹确认框；若片段带 import 但相似度低且无同名声明，确认框/message 会提示原因。
   - **安全阀**：`full-file` 删除原文件 >40% 非空行 → 直接拒绝；任何策略“第 0 行→末行”且代码 <40% 行数 → 拒绝；`declaration` 覆盖 >60% 文件 → 二次强确认；`detectTruncatedCode(code)` 为真（未闭合块注释/字符串/围栏、namespace/end 不匹配）→ modal 默认「取消」，不写编辑，提示让助手重新输出完整文件。
3. **确认框**：`vscode.window.showInformationMessage("将按最小 diff 修改 Foo.lean：+A/−R 行（策略：...），是否应用？", {modal:true}, "应用修改", "取消")`；用户取消则 `editResult.ok=false, message:"已取消"`。
4. **应用**：用 `WorkspaceEdit` 对单个文档做多段替换（不要用"删除全文再插入"）；保持文件 dirty、不自动保存；应用后用 `showInformationMessage` 提示"已应用，可 Ctrl+Z 撤销"。
   - **应用后校验（v0.2.1）**：若 `leanProofCoach.checkAfterApply=true`（默认），用应用后的文档全文调用后端 `check_lean`，结果按既有 `leanResult` 消息给 Webview 并写诊断；有 error 时弹窗询问「是否让教练根据报错继续修复？」，确认后自动发起 `fix_error` chat（上下文=应用后的文件，prompt 含错误行号/消息，并要求输出完整修改后的文件）。
5. `editResult` 回 Webview；Webview 用 toast 显示结果并保留代码块不变（用户可撤销）。
6. 兼容旧 `insert` 消息：代码块「插入」按钮仍走 `insert`（替换选区/光标插入），不弹 diff 确认。

### 13.10 流式渲染不闪（Webview）

- `onStart` 时一次性建消息节点；`onStream` 只把增量 `appendData` 到该消息内**唯一**的 live 文本节点（`white-space: pre-wrap`），不重建 HTML、不逐帧 `renderMessages()`。
- 流式期间不渲染 Markdown（代码块/加粗等在 `onDone` 时一次性渲染）；光标元素常驻末尾。
- `onStatus`/错误文本只更新对应子元素 `textContent`，不整条重绘。
- 滚动（v0.2.1 修复）：只在距离底部 ≤8px 时跟随；用户 wheel/触摸上滚立即 `cancelAnimationFrame` 并停止跟随（scroll 监听只同步状态、不主动回底）；done/onError 渲染前保存 `wasStick`，用户已上滚则不动 `scrollTop`；用 `requestAnimationFrame` 合并、单帧只写一次 `scrollTop`；40–60px 区间不再被吸回。
- `onDone`/`onError` 才做一次完整消息渲染与 `persist()`；Webview 状态恢复逻辑保持。

### 13.11 新增设置

> **v0.3 起**：删除 coachLevel/autoLeanCheck/maxLeanRounds，保留 checkAfterApply/autoGoals/autoOpenWithLeanFile；见 §15.5。

| 设置 | 类型/默认 | 说明 |
| --- | --- | --- |
| `leanProofCoach.autoOpenWithLeanFile` | boolean / `true` | 打开 Lean 文件时自动聚焦左侧聊天面板（每窗口一次） |
| `leanProofCoach.autoGoals` | boolean / `true` | 光标移动时自动刷新目标状态（关闭后只能手动刷新） |
| `leanProofCoach.checkAfterApply` | boolean / `true` | 应用修改后自动用 Lean 校验整份文件；失败可一键让教练修复 |
| `leanProofCoach.maxLeanRounds` | number / `2` | Lean 自动修复轮数（默认从 1 调为 2；修复轮输出预算会自动提高） |

### 13.12 验收

- `python3 python/server.py --check` 仍正常；`python3 -m unittest discover -s python/tests -q` 全绿（新增 test_lean_lsp）。
- `python3 -m unittest tests.test_protocol -q` 全绿；新增 lsp_goals 用例在真实 Lean 环境返回含 `⊢` 的 `rendered`。
- 扩展 mock 测试覆盖 §13.6–13.9 的行为；`node --check` 通过。
- `scripts/smoke_vscode.py` 真实窗口冒烟结果新增 `goals` 字段（`ok=true` 且 rendered 含 `⊢` 视为通过；无 Lean 环境时允许 `ok=false` 但要在结果里说明）。
- 真实 UI：打开 Lean 文件自动显示面板；切换上下文文件可对话；目标状态随光标刷新；流式输出不闪；应用修改弹确认框并按最小 diff 改文件。

## 14. v0.2.1 修复记录（2026-11-25）

> 用户实测 v0.2 后反馈 4 个问题，根因与修复如下；后续仍以此为准。

### 14.1 问题 → 根因 → 修复

| 用户反馈 | 根因 | 修复 |
| --- | --- | --- |
| 流式结束后向上滚动手感迟钝/被拉回 | `media/chat.js` 的 scroll 监听在距底 <60px 时置 `shouldStickBottom=true` 并 `scheduleStickScroll()`，用户上滚一档就被吸回；done 又强制回底 | wheel/touch 意图检测（上滚立即取消待执行 rAF、停止跟随）；贴底阈值降到 8px；scroll 只同步状态不主动回底；done/error 只按 `wasStick` 回底 |
| 应用修改把整份文件替换 | `detectEditStrategy` 只要代码块含顶格 `import` 就判 `full-file`，助手片段带 `import Mathlib` 时对 293 行原文件做“整文件最小 diff”，删除 90% 内容 | `full-file` 必须相似度 ≥0.55；片段带 import 但相似度低 → 走 `declaration`（同名定理）并丢弃片段 import；新增删除比例安全阀（full-file 删 >40% 非空行拒绝；任何策略整文件替换但代码 <40% 行数拒绝；declaration >60% 二次强确认） |
| 未选中文本时助手“看不到文件内容” | `agent.build_user_message()` 只写 `【当前文件】名字（共 N 行）`，没有把 file_content 放进消息 | `【当前文件】` 段落渲染**带行号的完整文件内容**（1500 行/60000 字符上限，超限保留首尾/选区附近并注明省略）；提示词明确“不要因为没选中就说看不到” |
| 机械补全 Lean 未通过但助手不修正 | Lean 校验只取回答最后一个代码块、补 `import Mathlib` 独立校验（脱离原文件必然 unknown identifier），不反映应用后文件；修复轮会重复校验旧块；长文件被 max_tokens 截断后模型只回说明文字，循环仍校验截断旧块 | 校验改用 `context.file_content` 拼装（同名声明拼接/完整文件/兜底）；每轮只用最新回答选块，无代码块时强 prompt 重试；**截断检测**（finish_reason=length、未闭合围栏/块注释）→ 修复轮 max_tokens 提到 max(16384, 当前*2)（上限 32768）；应用修改后自动对整份文件 `check_lean`，失败可一键让教练修复 |

### 14.2 最终回答展示语义（重要）

- 发生 Lean 修复/截断重试时，`done.text` 只保留**最后一轮**回答（前序轮次只进 `done.lean.rounds[]`），避免未闭合代码围栏/坏代码块出现在 UI 并误导「应用修改」。
- 若最后一轮仍截断/失败，会补闭合围栏并加中文提示；`done.lean.truncated`、`truncation.reasons`、`rounds[].finish_reason/max_tokens` 可用于 UI 提示。

### 14.3 实测（v0.2.1，2026-11-25）

- 后端 216 单测、静态 19、协议 9（含真实 Lean/LSP）、扩展 mock 63、Webview DOM 30、真实 API live 2、真实 VS Code 冒烟 —— 全部通过。
- 真实 API 回归（用户文件 `Exercises_before` 285 行，请求补全第 61–79 行，max_tokens=4000）：
  首轮 `finish_reason=length` + 未闭合注释/围栏 → 检测为截断，修复轮预算 16384 → 完整文件校验通过，`done.lean.final_ok=true`、`truncated=true`、`rounds` 两轮（4000→16384）。
- 应用修改回归（用户文件真实片段带 `import Mathlib`）：
  `detectEditStrategy` = `declaration`（similarity 0.096，旧规则会 full-file 删 264 行）；应用后仅 `limit_add` 行变化，文件仍 `lake env lean` **0 error / 0 warning**；
  完整文件模型输出相似度 0.9825 → full-file 最小 diff `+5/−5` 行，应用后 **0 error / 0 warning**；截断块 `detectTruncatedCode=true`（默认取消应用）。
- 最终回答展示：修复轮后 `done.text` 只含最后一轮（10170 字符、1 个完整 ```lean 块、无 `---` 分隔符、无坏块），`detectTruncatedCode=false`，可直接应用。
- 真实 VS Code 冒烟：扩展激活、后端 ping、Webview ready、LSP goals（1 goal、约 5.5s）通过。

## 15. v0.3 助手化改版契约（取代 §7 的模式/教练等级，以及 §13 中与等级相关的行为）

> 版本号升到 **0.3.0**。产品定位从“教练”改为“**Lean 证明助手**”，只保留两个功能。
> 本节优先级高于前文所有关于模式、教练等级、`proof_policy`、`coach_policy` 的描述。

### 15.1 两个功能（仅此两个）

| mode id | 界面标签 | 目标 | 是否要求 Lean 编译 |
| --- | --- | --- | --- |
| `fill_mechanical` | 补充机械步骤 | 对用户文件中的 `sorry`，只补**机械步骤**；机械证明直接给出（不需要提示/留白）；非机械洞保留 `sorry` + TODO | **必须**在 3 次编译尝试内通过（后端强制执行） |
| `explain_error` | 解释 Lean 报错 | 根据 Lean info 报错 + 项目文件内容，解释错误原因（如类型不匹配是缺哪个条件/条件顺序错）、给出修改；仍需证明的条件用 `have ... := by sorry` 写出，证明留空 | **不要求**通过 Lean 编译；不自动跑 Lean 校验 |

- 删除的模式：`nl2lean`、`outline`、`hint`、`explain`。
- 删除的设定：三档提示强度（`coach_level` / `leanProofCoach.coachLevel`）、`proof_policy` 的“完整证明检测/降级/重试”、`autoLeanCheck`/`maxLeanRounds` 设置（行为由功能固定：fill 必须校验 3 轮内；explain 不校验）。
- 其余 v0.2/v0.2.1 能力保留：Lean LSP 目标状态、上下文文件切换、自动打开、按最小 diff 应用修改、应用后校验、流式渲染、模型/Key 自选。

### 15.2 机械步骤判定规则（fill_mechanical，后端强制）

对用户文件中的**每一个 `sorry`**：
1. 助手尝试补全；后端最多进行 **3 次编译尝试**（首轮生成 + 至多 2 轮按 Lean 报错修复）。
2. 若 3 次尝试后仍不能编译通过 → 认为这些洞**不属于机械步骤**：把补全内容**全部回退为原始 `sorry`**，返回原始文件内容并说明“未在 3 次内编译通过，不属于机械步骤”，不得把不通过的代码作为可应用结果。
3. 若编译通过：逐个检查被补全的洞，若某个洞新增/替换的证明超过 **10 行** → 该洞不属于机械步骤，回退该声明为原始 `sorry`（保留其他机械补全）；回退后应有 `sorry`，允许 warning。
4. 其余情况（≤10 行且编译通过）视为机械步骤；是否更严格由模型按命题难度/深度判断（提示词约束），但**不得**用“教练模式”拒绝机械补全。
5. `done.lean.mechanical` 记录：`{attempts, filled:[{name, holes, added_lines}], reverted:[{name, reason}], fallback:bool, note}`；`done.lean.final_ok` 表示最终代码是否编译通过（回退为原文件+全 sorry 时应为 true）。
6. 输出建议给**完整修改后的文件**（保留 import/其他内容）；便于「应用修改」按最小 diff 写回。

### 15.3 解释报错规则（explain_error，提示词约束）

- 输入：Lean info 报错（编辑器诊断 / 真实编译错误）、当前/选定的 Lean 文件内容、目标状态。
- 输出必须包含：错误归类（类型不匹配/未知标识符/未解决目标/tactic 失败/实例合成失败等）、**根因**（具体到哪个假设缺失、类型不对、条件顺序错误、量词作用域错等）、**修改建议**（给出修正后的声明/代码片段）；
- 仍需证明的条件用 `have ... := by sorry` 表示，证明留待用户完成；
- **尽量不直接给出报错处的证明**：不要输出能直接粘贴关闭错误目标的完整 proof；
- **不要求通过 Lean 编译**；后端不自动跑 Lean 校验（`done.lean.checked=false`），也不得因“校验失败”而拒绝回答。

### 15.4 Prompt 文件（独立可改）

- `prompts/system_prompt.md`：助手角色与通用输出规则（不再是教练；无等级概念；有文件上下文时基于全文与行号回答）。
- `prompts/fill_mechanical.md`：**补充机械步骤**专属提示词（机械判据、≤10 行、3 次编译、非机械洞保留 sorry、完整文件输出等）。
- `prompts/explain_error.md`：**解释报错**专属提示词（根因分析、条件缺失/顺序、have+sorry、不给报错处证明、不要求编译）。
- 删除 `prompts/modes/` 与其中旧模式文件；后端 `modes.py` 只保留两个模式，加载上述两个文件。
- 占位符只保留 `{{mode_label}}`、`{{mode_id}}`、`{{today}}`；不再使用 `{{coach_level}}`/`{{coach_policy}}`；未知占位符原样保留。
- `leanProofCoach.systemPromptPath` 仍可覆盖系统提示词；两个功能文件仍从 prompts 目录读。

### 15.5 协议与 UI 变更

- chat 请求：`mode` 只接受 `fill_mechanical` / `explain_error`（未知值回退 `fill_mechanical`）；**移除 options.coach_level**（旧客户端传了也忽略）。
- `done.policy` 不再使用（可省略；扩展/Webview 必须容忍缺失）；`done.lean` 保留 v0.2.1 字段并新增 `mechanical`。
- `fill_mechanical` 的 `auto_lean_check` 强制为 true（后端内部 3 次尝试）；`explain_error` 强制跳过自动校验（即使客户端传 true）。
- UI：只保留两个模式按钮（补充机械步骤/解释报错）；**移除提示强度 1/2/3 选择器**；移除「自动 Lean 校验」与「修复轮数」设置项；其余界面（上下文/目标状态、模型、Key、应用修改等）保留。
- 命令：保留 `openChat`、`fillDirtyWork`（标题改「补充机械步骤」）、`fixErrors`（标题改「解释 Lean 报错」）、`checkFile`、`setApiKey`、`selectModel`、`openSystemPrompt`、`newSession`、`restartBackend`、`showOutput`、`selectContextFile`、`refreshGoals`；删除 `explainSelection`、`designProof`、`hint`。
- 右键菜单只保留「补充机械步骤」「解释 Lean 报错」（可保留「用 Lean 校验当前文件」在命令面板）。
- 设置：删除 `leanProofCoach.coachLevel`、`leanProofCoach.autoLeanCheck`、`leanProofCoach.maxLeanRounds`；保留 model/baseUrl/pythonPath/leanEnvPath/temperature/maxHistoryTurns/systemPromptPath/autoOpenWithLeanFile/autoGoals/checkAfterApply。
- 旧配置/旧 Webview state 中的 `coachLevel`、旧 mode id、`autoLeanCheck` 一律忽略；默认模式 `fill_mechanical`。

### 15.6 验收

- 后端：`python3 python/server.py --check` 正常；`python3 -m unittest discover -s python/tests -q` 全绿（新增/改写 modes、prompt 加载、机械 3 次/10 行/回退、explain 不校验的测试）。
- 真实 API：对用户文件副本（`Exercises_before.lean`，285 行）请求“补全机械步骤”，最终代码通过 Lean 且 `done.lean.mechanical` 记录正确；对故意类型不匹配的代码请求“解释报错”，返回根因/缺失条件/修改与 `have ... := sorry`，不自动校验。
- 扩展/界面：只有两个模式按钮、无提示强度；命令/菜单/设置按 §15.5；`node --check` 通过；mock 测试更新并通过。
- 真实 VS Code 冒烟（goals）通过；重新打包 `lean-proof-coach-0.3.0.vsix` 并隔离试装。

## 16. v0.4 多平台 API 兼容与模型下拉（2026-12-02）

> 版本号升到 **0.4.0**。在 v0.3 的两个功能（fill_mechanical / explain_error）基础上，
> 增加多 LLM 平台支持；功能行为不变，只改“用哪个平台/模型”的配置与客户端协议。

### 16.1 平台注册表（Python 为唯一数据源）

| provider id | UI 标签 | 协议 | 默认 Base URL | 内置模型预设（fallback） | Key 环境变量 |
| --- | --- | --- | --- | --- | --- |
| `deepseek` | DeepSeek | `openai` | `https://api.deepseek.com` | `deepseek-flash`, `deepseek-v4-pro` | `DEEPSEEK_API_KEY` |
| `openai` | OpenAI (GPT) | `openai` | `https://api.openai.com/v1` | `gpt-4o`, `gpt-4o-mini`, `gpt-4.1`, `o4-mini`（仅 fallback；以 /models 刷新为准） | `OPENAI_API_KEY` |
| `anthropic` | Anthropic (Claude) | `anthropic` | `https://api.anthropic.com` | `claude-sonnet-4-5`, `claude-opus-4-1`, `claude-haiku-4-5`（fallback） | `ANTHROPIC_API_KEY` |
| `gemini` | Google Gemini（OpenAI 兼容） | `openai` | `https://generativelanguage.googleapis.com/v1beta/openai` | `gemini-2.5-pro`, `gemini-2.5-flash`（fallback） | `GEMINI_API_KEY` / `GOOGLE_API_KEY` |
| `custom` | 自定义（OpenAI 兼容） | `openai` | 空（必须由用户填写） | 无（必须通过 /models 或手填） | `LEAN_COACH_API_KEY` |

- 默认 provider = `deepseek`。
- 每个平台可覆盖 Base URL；`custom` 未填 Base URL 时请求要回中文错误。
- API Key 优先级：请求里的 `api_key` → 该平台环境变量 → `<project-root>/.env` 中匹配（provider 名/常见别名 + api/key 关键字）→ `LEAN_COACH_API_KEY`。旧 `.env` 的 `Deepseek_api = sk-...` 继续只用于 DeepSeek。
- 日志不打印完整 Key（仅前 6 + 后 4）。

### 16.2 请求/响应增量

**`providers` 请求（新增）**：payload `{}` →
```json
{"id":"r-p","type":"result","result":{"default_provider":"deepseek","providers":[
  {"id":"deepseek","label":"DeepSeek","protocol":"openai","default_base_url":"https://api.deepseek.com",
   "requires_base_url":false,"models":["deepseek-flash","deepseek-v4-pro"]}
]}}
```
（字段可多不可少；模型为 fallback 预设，UI 初始下拉用。）

**`models` 请求（扩展）**：payload `{"provider":"deepseek","api_key":"","base_url":""}` →
```json
{"id":"r-m","type":"result","result":{"provider":"openai","models":[{"id":"gpt-4o","name":"gpt-4o"}],
 "source":"api|fallback","base_url":"https://api.openai.com/v1","warning":""}}
```
- OpenAI 协议：`GET {base}/models`（Bearer）；Anthropic：`GET {base}/v1/models`（`x-api-key` + `anthropic-version: 2023-06-01`）。
- 无 Key / 请求失败 → 返回该平台 fallback 预设，`source:"fallback"`、`warning` 可读中文；**不返回 error**（UI 不被卡住）。

**`chat` 请求**：options 增加 `provider`（缺省 deepseek）、`api_key`、`base_url`；`model` 语义按平台。
- 现有 fill_mechanical/explain_error 行为、Lean 校验、LSP 等不变。
- 客户端按 provider.protocol 选择协议（见 §16.3）。

### 16.3 客户端协议适配

**OpenAI 兼容**（deepseek/openai/gemini/custom）：
- `POST {base}/chat/completions`，`Authorization: Bearer <key>`，body `{model, messages, stream:true, temperature, max_tokens}`；DeepSeek 额外带 `{"thinking":{"type":"disabled"}}`（其他平台不带 thinking 字段）。
- SSE：`data: {...}`，`choices[0].delta.content` 拼接；`finish_reason`（`stop|length|...`）用于截断识别；usage 如返回则累计。
- 对 OpenAI 推理模型（`o*` / `gpt-5*`）优先用 `max_completion_tokens` 并省略 `temperature`；若 400 参数类错误，回退到 `max_tokens` 重试一次（实现可用启发式，失败要可读）。
- 错误 401/403/429/5xx/网络 → 中文提示带平台名。

**Anthropic（Claude）**：
- `POST {base}/v1/messages`，headers：`x-api-key: <key>`、`anthropic-version: 2023-06-01`、`content-type: application/json`。
- body：`{model, max_tokens, system, messages:[{role:user|assistant,content}], stream:true, temperature}`；把 messages 里的所有 `system` 合并为顶层 `system`，其余保留 user/assistant。
- SSE：`message_start`（input_tokens）、`content_block_delta`（`delta.text`）、`message_delta`（`stop_reason`、output_tokens）、`message_stop`；`stop_reason=max_tokens` → finish_reason=length；`end_turn` → stop。
- `GET {base}/v1/models` 失败时用 fallback 预设。

### 16.4 UI 与扩展契约

- **顶部**：平台下拉 `#provider-select`（来自 `providers`）+ 模型下拉 `#model-select`（来自 `models`）+ 刷新按钮。
  - 切换平台：保存 `leanProofCoach.provider`，切到该平台默认/首个模型，刷新模型列表并回 `state`。
  - 切换模型：保存 `leanProofCoach.model`。
- **设置区**：API Key 输入（保存/清除，Key 按平台分别存 SecretStorage，key 名 `leanProofCoach.apiKey.<provider>`；状态只显示当前平台预览）；Base URL 输入（可编辑，显示当前平台默认值/覆盖值，保存后用于当前平台；`custom` 必填）；平台/协议提示。
- `state` 消息新增：`provider`、`providers:[{id,label,protocol,defaultBaseUrl,requiresBaseUrl,models}]`、`baseUrl`、`hasKey`、`keyPreview`（当前平台）。
- Webview → 扩展新增消息：`setProvider {provider}`、`setBaseUrl {baseUrl}`；`saveKey`/`clearKey` 增加 `provider` 字段；`refreshModels` 使用当前 provider/key/base。
- SecretStorage 迁移：旧 `leanProofCoach.apiKey` 在激活时迁移到 `leanProofCoach.apiKey.deepseek`。
- `package.json` 设置：新增 `leanProofCoach.provider`（string，默认 `deepseek`）；`leanProofCoach.baseUrl` 语义改为“覆盖当前平台默认 Base URL（空=平台默认；自定义平台必填）”；`model` 默认 `deepseek-flash`。
- 命令：`setApiKey`（先选平台再输入 Key）、`selectModel`（从当前平台模型下拉/QuickPick）、新增 `selectProvider`（选择 API 平台）。其他命令不变。
- 密钥/平台信息不得进 state 的明文 Key；只回 `hasKey/keyPreview`。

### 16.5 验收

- 后端 209+ 单测全绿，新增：provider registry、Key 解析、OpenAI/Anthropic 流式解析、models fallback、错误映射、Anthropic system 合并、推理模型参数回退。
- 真实 DeepSeek 回归（fill/explain/live 测试）通过；GPT/Claude/Gemini 用本地 mock HTTP 服务验证协议（无真实 key 不要求联网）。
- 扩展/Webview mock：平台切换、模型下拉刷新/fallback、Key 分平台存取、Base URL 保存、旧 Key 迁移、chat payload 带 provider/api_key/base_url。
- 真实 VS Code 冒烟（LSP goals）通过；重新打包 `lean-proof-coach-0.4.0.vsix` 并隔离试装。

## 17. v0.5 UI / 设置调整（2026-12-09）

> 版本号升到 **0.5.0**。两个功能（fill_mechanical / explain_error）与后端行为不变，本节只改 Webview 布局、设置归属与提示词追加能力。

### 17.1 Webview 新布局

从上到下：

1. **Header**：只保留品牌行（图标 + 「Lean 证明助手」+ 版本）；不再放平台/模型选择，也不放设置面板。
2. 「上下文 / 目标状态」可折叠面板（保留 v0.2 行为）。
3. 消息区（流式、机械摘要、Lean 校验、apply 按钮等保留）。
4. **Composer（底部）**，顺序固定：
   - **模式选择**：上下文行右侧的紧凑下拉 `#mode-select`（补充机械步骤 / 解释 Lean 报错），位于输入框**上方**；不再使用两个大按钮；
   - 上下文开关行（`#use-context` 等，保留）；
   - 多行输入框 + 发送/停止/新建会话；
   - **平台 / 模型 / 刷新 / 打开系统提示词 / 设置齿轮**（`#provider-select`、`#model-select`、`#refresh-models`、`#open-system-prompt`、`#open-settings`）——位于输入框**下方**；
   - 平台提示（`#provider-hint`：协议、默认地址、API Key 状态「已配置 / 未配置（在 VS Code 设置/命令中配置）」）；
   - 键盘提示。
5. **移除 Webview 内的 `#settings` 面板**及其所有子元素：API Key 输入/保存/清除、Base URL 输入/保存、后台版本、Lean 环境、打开系统提示词、用 Lean 校验当前文件等都不在 Webview；这些能力改为 VS Code 设置或命令。

### 17.2 设置统合进 VS Code Settings

VS Code 设置页（`Ctrl/Cmd+,` 搜 `leanProofCoach`）包含：

| 设置 | 默认 | 说明 |
| --- | --- | --- |
| `leanProofCoach.provider` | `deepseek` | 平台；描述中说明 API Key 需用命令写入密钥库 |
| `leanProofCoach.model` | `deepseek-flash` | 模型（也可在聊天输入框下方下拉切换） |
| `leanProofCoach.baseUrl` | `""` | 覆盖当前平台默认 Base URL（空=平台默认；custom 必填） |
| `leanProofCoach.temperature` | `0.3` | 采样温度 |
| `leanProofCoach.maxHistoryTurns` | `8` | 历史轮数 |
| `leanProofCoach.systemPromptPath` | `""` | 自定义系统提示词文件（完整替换内置通用提示词） |
| `leanProofCoach.promptAppend.general` | `""` | **在已有通用系统提示词后追加**的自定义规则（多行文本） |
| `leanProofCoach.promptAppend.fillMechanical` | `""` | 在 `fill_mechanical` 模式提示词后追加的自定义规则（多行文本） |
| `leanProofCoach.promptAppend.explainError` | `""` | 在 `explain_error` 模式提示词后追加的自定义规则（多行文本） |
| `leanProofCoach.autoOpenWithLeanFile` | `true` | 打开 Lean 文件自动聚焦面板 |
| `leanProofCoach.autoGoals` | `true` | 自动刷新目标状态 |
| `leanProofCoach.checkAfterApply` | `true` | 应用修改后自动 Lean 校验 |

- 三个 `promptAppend.*` 使用 `editPresentation: "multilineText"`，描述中说明“内置提示词仍生效，这里是追加规则；完整替换通用提示词请用 systemPromptPath”。
- **API Key 不明文放设置**：仍存 VS Code SecretStorage（分平台），通过命令面板：
  - `Lean 证明助手：设置 API Key`（选择平台 → 输入 Key）
  - `Lean 证明助手：清除 API Key`（新增命令）
  - `Lean 证明助手：打开设置`（新增命令，打开 `workbench.action.openSettings`，filter `leanProofCoach`）
  设置描述里要提示这些命令。
- VS Code 设置页中对 `provider`/`model` 的修改与 Webview 下拉双向一致（扩展在设置变化时推送 state）。

### 17.3 提示词追加（后端）

- chat options 新增：
  ```json
  "prompt_append": {
    "general": "……",
    "fill_mechanical": "……",
    "explain_error": "……"
  }
  ```
  缺省/空串忽略；单段建议上限 20000 字符（超出截断并 stderr 警告）。
- 后端加载内置提示词后：
  - `general` 追加到系统提示词末尾（若使用 `system_prompt_path` 完整替换，也追加）；
  - 对应模式的追加文本追加到该模式提示词末尾；
  - 用清晰中文标题分隔，例如：
    ```
    ## 用户附加要求（追加于内置提示词之后，仍然有效）
    <用户文本>
    ```
- 三个追加文本互不影响；不得覆盖/删除内置规则（用户要完整替换通用提示词请用 `systemPromptPath`）。
- `done` 不新增字段；失败按现有 error。

### 17.4 命令 / 扩展

- 命令保留 v0.4 全部（含 selectProvider）；新增 `leanProofCoach.clearApiKey`、`leanProofCoach.openSettings`。
- Webview 不再发 `saveKey/clearKey/setBaseUrl` 等设置类消息（保留兼容处理无妨）；API Key 只由命令写入。
- `state` 保持 v0.4 字段（provider/providers/baseUrl/hasKey/keyPreview 等），供输入框下方平台/模型行与提示使用。
- 模式选择移动到 Composer 上方后仍发 `chat {mode}`；平台/模型行仍在底部发 `setProvider/setModel/refreshModels`。

### 17.5 验收

- 后端测试新增 prompt_append 追加/空值/截断/与 systemPromptPath 组合；全绿。
- 扩展/Webview mock：HTML 无 `#settings`、模式 nav 在 composer 内且位于输入框前、平台/模型行位于输入框后、无 API Key/Base URL Webview 输入；VS Code 设置项（三个 promptAppend + 新命令）存在；命令注册；旧消息兼容。
- 真实 DeepSeek 冒烟：设置页 promptAppend 追加一条规则后，请求内确实追加（mock 后端断言 system/mode 文本）；正常 chat/fill/explain 不受影响。
- 真实 VS Code 冒烟（LSP goals）通过；重新打包 `lean-proof-coach-0.5.0.vsix` 并隔离试装。

### 17.6 v0.5.1 小调整（2026-12-09）

- 模式选择由两个大按钮改为 context-row 右侧的紧凑下拉 `#mode-select`（选项仍为 fill_mechanical / explain_error）；旧模板的 `.mode-btn` 仅保留兼容绑定。
- 输入框下方新增 ✎ `#open-system-prompt` 按钮：发送 `openSystemPrompt`，直接打开系统提示词文件。
- 新增命令 `leanProofCoach.openPromptFiles`：QuickPick 打开通用 / fill_mechanical / explain_error 提示词文件，或跳到 VS Code 设置的 promptAppend。
- VS Code 设置中 `systemPromptPath` 与 `promptAppend.*` 的描述带 `command:` 链接，可直接打开提示词。
- 测试相应更新：扩展 mock 28/28、Webview 72/72（含模式下拉切换后 chat 使用新 mode）。

## 18. v0.6：无感上下文、Codex 订阅额度、UI 精简（2026-12-16）

> 版本号升到 **0.6.0**。两个功能与多平台保持；新增 Codex 订阅 provider；上下文改为自动（选中只发选区，未选中发整份）；删除 Webview 平台提示行与上下文开关。解释报错“无感化”和 UI 改版先出方案/示意图供用户选择，本版不擅自改交互。

### 18.1 上下文：自动、选区优先（删除开关）

- **删除 Webview 的 `#use-context` 开关与 `#context-info` 摘要**（不再有“是否添加上下文”的选择）；`context-row` 只保留右侧紧凑「模式」下拉。
- 上下文总是自动携带（只要存在目标/活动 Lean 文件）：
  - **活动编辑器有非空选区**：只发送选中部分；不发送文件其余内容；
  - **无选区**：发送整份文件内容（与 v0.5 相同）。
- 上下文选择文件（上下文面板下拉）保留；若目标文件不是活动编辑器（无选区可读），发送整份内容。
- `chat.context` 增量字段：
  - `selection_only: true|false`；
  - `selection_start_line` / `selection_end_line`（1 基，选中时）；
  - `full_file_content`：仅当 `selection_only` 时由扩展附带整份文件，**只用于后端本地 Lean 校验/回填，绝不拼进发给模型的 prompt**。
  - 选中时：`file_content: ""`、`selection: <选中文本>`、`selection_only: true`；未选中时：`file_content: <整份>`、`selection: ""`、`selection_only: false`。
- 后端 `build_user_message`：
  - `selection_only` 时只渲染选区段落，例如
    ```
    【选中的代码】（文件 X.lean，第 12–18 行；用户只选中了这部分，未选中内容未发送）
    ```lean
    ...
    ```
    ```
    不渲染 `file_content`/`full_file_content`；`selection_only=false` 时行为与 v0.5 相同。
  - **`full_file_content` 永远不得出现在 prompt**（加测试断言）。
- 后端校验：`prepare_check_code` 与 `fill_mechanical` 的 `original_content` 优先用 `full_file_content`，否则 `file_content`；即选区模式下仍可对整份文件做本地 Lean 校验/回退，但模型只见选区。
- 扩展不再发送 `useContext`；`startChat` 签名/命令调用同步；旧 `useContext` 字段被后端忽略。

### 18.2 Codex 订阅额度（provider `codex`）

- 新增第 6 个平台：`codex`，UI 标签 **Codex（ChatGPT 订阅）**，协议 `codex`，无 Base URL、**无需 API Key**，fallback 模型 `[{"id":"default","name":"默认（Codex 自动选择）"}]`；`providers` 返回该平台（字段 `requires_key:false` 可加）。
- 使用本机 Codex CLI 的 **ChatGPT 登录（订阅额度）**，不消耗 OpenAI API Key：
  - 可执行文件解析优先级：chat options `codex_path` → 设置 `leanProofCoach.codexPath` → 环境变量 `CODEX_CLI_PATH` → macOS 内置路径 `/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex` → PATH 中 `codex`。
  - 调用前先运行 `codex login status`（快速）；未登录（非零/含 not logged in）直接报中文错误：
    > Codex CLI 未登录：请运行命令「Lean 证明助手：登录 Codex（订阅）」或在终端执行 `codex login`（选择 Sign in with ChatGPT，使用订阅额度，无需 API Key）。
  - 执行：`codex exec --json --skip-git-repo-check --ephemeral --color never --sandbox read-only --ignore-user-config -C <project_root> [-m <model>] -`，prompt 从 stdin 传入；**子进程 env 移除 `OPENAI_API_KEY` / `CODEX_API_KEY` / `OPENAI_BASE_URL`**，避免误用 API Key 计费；保留 `CODEX_HOME`。
  - 模型：`model` 为空或 `default` 时不传 `-m`；其他值传 `-m <model>`。
  - prompt：把 messages 中的 system（可能多条）与对话历史拼成清晰文本（带角色标记与“请直接回答、不要修改文件”提示）从 stdin 输入；仍在 prompt 内包含 v0.5 的 promptAppend。
  - 解析 stdout JSONL：`thread.started`/`turn.started` 忽略；`item.updated`/`item.completed` 中 `item.type=="agent_message"` 取 `item.text`（若带 `phase`，只取 `final_answer`；无 phase 则取全部；同一 item 的累计文本转成增量 delta）；`item.type=="message"` 的 `content[].text` 兼容；`turn.completed` → finish_reason=stop（usage 映射 input/output tokens）；`turn.failed`/`error` → 中文错误（含登录提示）；无文本 → 错误。
  - 流式：若 CLI 只有 `item.completed`，允许最终文本一次性 delta（UI 仍正常）；若出现增量事件则逐段流式。取消/超时终止子进程。
  - 缺 CLI → 中文错误（设置 `leanProofCoach.codexPath` 或安装 Codex CLI）。
  - `models` 请求对 codex 直接返回 fallback（不联网）。
- 扩展：
  - 设置 `leanProofCoach.codexPath`（string，默认 ""，自动探测；说明 macOS ChatGPT.app 内置路径）。
  - 命令 `leanProofCoach.codexLogin`（在 VS Code 终端运行 `<codex> login`，用户浏览器完成 ChatGPT 登录）与 `leanProofCoach.codexStatus`（运行 `codex login status` 并显示结果）；注册/命令面板；总命令数 18。
  - chat options 增加 `codex_path`（当前设置值）；provider=codex 时不需要 API Key。
  - 切到 codex 时模型重置为 `default`（或注册表首个模型）；模型下拉显示「默认（Codex 自动选择）」。
- 说明：本机 CLI 版本 `codex-cli 0.162.0-alpha.17.2`（ChatGPT.app 内置），当前 `codex login status` 为未登录；实现用本地假 CLI 测试 + 真实未登录错误路径测试，登录后由用户实测。

### 18.3 Webview 精简

- 删除 `#provider-hint` 整行（协议/默认地址/API Key 状态不再显示）；API Key/平台状态只留在 VS Code 设置/命令与错误消息中。
- 删除 `#use-context` 与 `#context-info`；`.context-row` 保留并只放右侧「模式」下拉（可保留 `context-spacer`）。
- 「上下文 / 目标状态」面板保留：上下文文件下拉 + 目标状态；说明文字改为“选中时只发送选中部分，未选中时发送整份内容”。
- 其它 v0.5.1 UI 保持不变；解释报错/整体 UI 的大改版等用户选完示意图再做。

### 18.4 解释报错“无感化”候选方案（先提案，不实现）

在 `docs/DESIGN_OPTIONS.md` 给出 4 个方案与推荐组合（诊断卡片点击解释 / 保存后自动解释 / 取消模式自动识别意图 / 编辑器内 CodeLens-Lightbulb），附示意图 `docs/ui-mockups/`；本版只收集选择。

### 18.5 验收

- 后端：codex client 单测（假 CLI：成功 JSONL、增量、phase、错误/未登录/缺 CLI/env 清理/model 参数/取消）、上下文 selection_only/full_file_content、promptAppend 回归；全绿。
- 扩展/Webview mock：无 provider-hint/use-context/context-info；选中只发选区、未选中全量；codex 命令/设置/payload；旧 state 迁移；既有功能回归。
- 真实 DeepSeek：live 3/3；选中模式的 explain mock 全链路；真实 Codex 未登录错误信息友好（不阻塞 20s 重试）。
- 真实 VS Code 冒烟；打包 `lean-proof-coach-0.6.0.vsix` 并隔离试装；README + 示意图索引。

## 19. v0.7：UI 方案 A + 诊断卡片解释 + API 配置回到设置（2026-12-16）

> 用户已选：**UI 方案 A（Copilot Chat 极简）** + **解释报错方案 1（诊断卡片点击解释）**；并要求把 API 配置加回 VS Code 设置。版本升 **0.7.0**。后端协议/两功能/Codex 平台不变。

### 19.1 UI A 布局（Webview）

- **Header**（`header.topbar`）：品牌行 + 右侧操作 `#new-session`（＋ 新建会话）与 `#more-menu`（⋯），以及菜单 `#more-menu-panel`（默认隐藏）。
  - 菜单项（`button[data-command]`）：设置 API Key…、清除 API Key、登录 Codex（订阅）…、查看 Codex 登录状态、打开 VS Code 设置、打开系统提示词、选择提示词文件…、选择上下文文件…、用 Lean 校验当前文件、重启后端、查看后端日志；分组用分隔线。
  - 菜单交互：点击 `#more-menu` 切换；点菜单项发送 `{type:'runCommand', command: data-command}` 并关闭；点外部/Escape 关闭。
- **消息区** `#messages` 保持（空状态、流式、Markdown、代码块 apply/insert/copy、机械摘要、Lean 校验结果）。
- **上下文 / 目标状态面板不再占文档流**：成为 Composer 内的弹出面板 `#context-panel`（`hidden` 默认），保留内部全部 id 与功能：`context-hint`、`context-file`、`refresh-files`、`goals-status`、`goals-content`、`goals-meta`、`refresh-goals`、`auto-goals`。由 context / goals 两个 chip 切换显示。
- **Composer（`footer.composer`）**，从上到下：
  1. `#diag-card`（v0.7 新增，默认 `hidden`）：诊断卡片（见 19.2）；
  2. `.composer-context-row`：
     - `#context-chip`：显示上下文文件与模式，例如 `Exercises.lean · 整份文件 · 自动带入` / `Exercises.lean · 已选 12 行 · 自动带入`；点击切换 `#context-panel`；
     - `#selection-chip`：`未选中` / `已选 N 行`；
     - 弹性空白；`#goals-chip`：`⊢ 目标状态` / `⊢ 1 个目标`（或 `⊢ 无目标`）；点击切换 `#context-panel`（可滚动到目标区）；
  3. `#context-panel`（弹出，默认 hidden）；
  4. `.input-row > textarea#input`（placeholder 可改 “问点什么，或粘贴 Lean 报错…”）；
  5. `.composer-bottom`：
     - 左：`#mode-select` 紧凑模式下拉（模式：补充机械步骤 / 解释 Lean 报错）；
     - 中：`#provider-select`、`#model-select`、`#refresh-models`（↻）；
     - 右：`#stop`（hidden）、`#send` 圆形 ↑ 发送按钮；
  6. 可保留极简键盘提示（`Enter 发送 · Shift+Enter 换行` 或 Ctrl/Cmd+Enter）。
- **删除**：Header 中不再有品牌外内容；底部 `#open-system-prompt`、`#open-settings` 不再放 Composer（改由 ⋯ 菜单/设置页）；`#new-session` 从 composer 移到 header；不再有 `.composer-api-row`、`context-row` 旧结构（可保留类名兼容但新布局按上面）。
- 保留全部 v0.6 能力：模式下拉、平台/模型、上下文自动选区/全量、goals、上下文文件切换、流式防闪/滚动、applyEdit、机械摘要、XSS、旧 state 迁移。

### 19.2 诊断卡片（解释报错方案 1）

- 数据：扩展 `postContext` 增加 `diagnostics: [{line,column,severity,message}]`（来自 `buildEditorContext`：有选区时为选区行内诊断，否则整文件诊断；最多 50 条）+ `selectionPreview` 等现有字段。
- 扩展监听 `vscode.languages.onDidChangeDiagnostics` → 300ms 防抖后 `postContext()`（诊断变化即刷新卡片）。
- Webview `state.diagnostics`（来自 context 消息）；`#diag-card` 仅当存在 `severity` 为 `error` 的诊断时显示（warning 不显示）：
  - 标题：`第 {line} 行 · Lean 报错`（或取首行消息摘要）；正文：`message`（截断/最多 2 行）；多错误时附 `等 N 个错误`；
  - 按钮 `#diag-explain`「解释」、`#diag-dismiss`「×」；
  - 点击「解释」→ 发送 `{type:'explainDiagnostic', line, message, column}`；扩展 `explainDiagnostic` 以 `mode:'explain_error'` 自动发起 chat，prompt 为：
    `请解释当前文件第 {line} 行的 Lean 报错：{message}\n\n` + `COMMAND_PROMPTS.explain_error`；
  - 不点击不请求、不消耗 token；不强制切换 `#mode-select`（消息本身按解释报错处理）；
  - 点击解释或 × 后隐藏卡片（本地 dismissed 签名）；诊断签名变化（行/消息）后重新出现；无诊断/无错误时隐藏；
  - 用户处于选区时，诊断已按选区过滤，卡片只显示选区内的错误。
- 扩展消息处理新增：`explainDiagnostic`、`runCommand {command}`（仅允许 `leanProofCoach.*` 白名单，`vscode.commands.executeCommand`；失败提示）；`postContext` 增 diagnostics。
- 可选：`#context-chip` 在选中时显示“已选 N 行”；`#goals-chip` 根据 goals 消息更新 `⊢ N 个目标`。

### 19.3 API 配置回到 VS Code 设置

- 新增设置 **`leanProofCoach.apiKey`**（string，默认 `""`，scope window；markdownDescription 说明：输入**当前平台** API Key 后扩展会立即保存到 VS Code 密钥库（SecretStorage）并清空该设置，不把明文长期留在 `settings.json`；也可用命令「设置 API Key」；Codex 无需 Key；带命令链接）。
- 扩展：
  - `readConfig` 读取 `apiKey`；
  - `consumeApiKeySetting()`：若 `apiKey` 非空：requirements key 的平台 → `secrets.store('leanProofCoach.apiKey.<provider>', key)` + `config.update('apiKey','', Global)` + 刷新 models + postState + 中文提示；Codex/无需 Key 平台 → 清空并提示无需 Key；写 OutputChannel 日志但不打印 Key；
  - 激活（providers 加载后）与 `handleConfigChange` 都调用；清空设置后不应递归循环；
  - 其余设置保留：provider/model/baseUrl/apiKey 共同构成 VS Code 设置里的 API 配置区；state 仍只给 hasKey/keyPreview，绝不含明文 Key。
- 设置总数 16；命令数 18 不变。README 说明该设置行为及安全注意（极短时间明文/可能被 Settings Sync 同步，推荐命令）。
- VS Code 设置页的 API 配置项：`provider`、`model`、`baseUrl`、`apiKey`（描述里带 [设置 API Key] / [清除 API Key] 命令链接）。

### 19.4 验收

- 扩展/Webview mock：新布局（Header + / ⋯ 菜单、chips、隐藏 context popover、composer bottom、圆形发送）；上下文/目标面板仍可切换与操作；诊断卡片显示/隐藏/dismiss/点击 → explainDiagnostic 消息；runCommand 白名单与菜单项；apiKey 设置写穿（存储+清空+state 无明文+Codex 无需 Key）；旧 state/旧消息兼容；流式/滚动/apply/机械摘要回归；Chrome 真实模板渲染 280/360/500px 与 1 张真实 UI 预览截图（docs/ui-mockups/real-v0.7-A.png，可 root 做）。
- 后端无需改动（diagnostic explain 走现有 explain_error 流程）；后端 434 tests、协议 18、DeepSeek live 3 回归全绿。
- 真实 VS Code 冒烟；打包 `lean-proof-coach-0.7.0.vsix` 并隔离试装；README v0.7。

## 20. v0.8：Mathlib 定理名查证接口 + 定理名称查询模式（2026-12-23）

> 版本升 **0.8.0**。解决“因定理名不确定/不存在，3 次编译尝试被浪费”的问题；新增第三个模式 **定理名称查询**（自然语言 → LLM → 候选定理名 + 定理内容）。
> 后端接入 **Loogle（Mathlib 声明查询 API）+ 本地 Lean `#check` 验证**；三个模式都可使用 `mathlib-query` 查证块，先查证再写代码/编译。

### 20.1 查证接口（Python `mathlib_lookup.py`）

- **本地验证**（权威，针对本机 Lean 环境）：批量 `#check @<name>`，生成临时 `.lean`（`import Mathlib` + 每个名字一行 `#check @name`），在 Lean 工程目录运行 `lake env lean --json <file>`；从 `severity=information` 的 `data` 取 `name : type`（去掉前缀 `@`），`error` 行/`Unknown constant` 判为 missing；超时/无 Lean 环境 → `local_verified=false`，不阻断。
- **Loogle 查询**（外部 Mathlib 声明查询接口）：`GET https://loogle.lean-lang.org/json?q=<urlencoded query>`（可用环境变量 `LEAN_COACH_LOOGLE_URL` 覆盖，便于测试/自建镜像）；超时约 12s；解析 `{count, header, hits:[{name,type,module,doc}], error, suggestions}`；网络失败/超时返回 `loogle_ok=false` 与可读错误，不抛异常。
  - 查询语法（写进提示词）：精确名/名字片段（`Even.add`、`Nat.add_comm`）；类型模式（`Even _ → Even _ → Even (_ + _)`、`⊢ ...`）；引号关键词（`"add_comm"`）。
  - 已验证真实返回：`Even.add` → `Even.add`，type `{α : Type u_2} [AddCommSemigroup α] {a b : α} : Even a → Even b → Even (a + b)`，module `Mathlib.Algebra.Group.Even`；`Even _ → Even _ → Even (_ + _)` 命中同一条。
- **合并**：本地 `#check` 成功的名字标 `verified:true`、`source:"local"`、type 用本地结果；Loogle 命中按 name 去重；本地判否（missing）的名单列 `missing`（若 Loogle 有同名但本地无，标 `local_missing:true`）；`related` 为 Loogle 检索到的候选（含未在 names 里的）；结果结构见 20.2。
- **缓存**：同一环境+名字集合的本地验证结果短期缓存；Loogle 结果可短缓存（可选）。
- **server 请求 `mathlib_lookup`**（直接接口，供模式/测试用）：
  - payload：`{"names": ["Even.add",...], "queries": ["Even.add","Even _ → Even _ → Even (_ + _)"]}`（都可缺省；names ≤ 10、queries ≤ 6、每条 ≤ 300 字符）。
  - result：`{"ok": true, "verified": [{"name","type","module","doc","source":"local","verified":true}], "missing": [{"name","reason"}], "related": [{"name","type","module","doc","source":"loogle","verified":false}], "errors": [], "local_verified": true, "loogle_ok": true}`。
  - 不带 `id` 的 `result` 结构按既有 `type:"result"` 返回；出错只放在 `errors`/`ok:false`，不崩溃。

### 20.2 `mathlib-query` 查证块（模型 ↔ 后端工具循环）

- 模型在回答中输出**独立围栏块**（不要与最终代码/结论同轮）：
  ````markdown
  ```mathlib-query
  {"names": ["Even.add"], "queries": ["Even.add", "Even _ → Even _ → Even (_ + _)"]}
  ```
  ````
  - `names`：待本地 `#check` 核实的候选名（可空）；`queries`：Loogle 查询（可空，最多 6 条）。也接受 `mathlib_query` 标记；JSON 非法/字段非法 → 返回格式错误说明，允许模型重试。
- **工具循环**（`agent.py`，适用于 fill_mechanical / explain_error / mathlib_lookup）：
  - 每次生成（首轮、fill 修复轮）最多 **2 轮查证**（最多 3 次模型调用）；检测到查询块 → 不把该块展示给用户（流式过滤掉 query 块，done.text 不含 query 块）→ emit `status`「正在查证 Mathlib 定理名（本地 #check + Loogle）…」→ 调 `mathlib_lookup` → 把助手输出 + 查证结果作为后续消息继续生成。
  - 查证结果消息（user/tool 角色）内容：
    ```
    【Mathlib 查证结果（第 N 轮）】
    一、本地 Lean #check（本机 Mathlib 权威）
    - ✅ `Even.add` : ∀ {α : Type u_1} ...
    - ❌ `Nat.fake` : 本地 Mathlib 未找到该名字
    二、Loogle 检索（外部查询接口；本地 #check 未核实者仅作候选）
    - `Even.add` — 类型：... — 模块：Mathlib.Algebra.Group.Even
    说明：类型以本地 #check 为准；只使用已核实/Loogle 命中且本地未判否的名字；可再发一次 mathlib-query，或直接继续。
    ```
  - 轮数用尽/最终轮仍含 query 块：剥离 query 块后使用剩余文本；若为空 → error（模型只发了查证请求未给最终回答）。
  - 取消/超时/LLM 错误沿用现有语义；usage 跨轮累计；`finish_reason` 取最后一轮。
- **fill_mechanical 的未知定理名修复**：
  - 编译失败后，若 Lean 错误包含 `unknown identifier` / `unknown constant` / `Unknown constant` / `unknown namespace` 等，提取未知名字；调查证接口（本地 + 自动 Loogle 检索：名字片段/末段/引号关键词）生成建议，附加到下一轮修复 prompt 的【定理名查证结果】中，要求模型改用已核实名字；仍遵守 3 次编译尝试上限；不改变机械判定规则。
- **提示词要求**（`prompts/`）：
  - `system_prompt.md`：三个功能；新增「Mathlib 定理名查证（必须）」——对不确定的定理名**必须先查证再写代码/给结论**；说明 `mathlib-query` 块格式、最多 2 轮、只使用核实/命中结果、查证轮不要同时输出最终代码；查不到就保留 `sorry` + TODO 或明确说明。
  - `fill_mechanical.md`：写证明前对不确定的 Mathlib 定理名先发 `mathlib-query` 查证；收到结果后只用真实存在的名字；禁止凭记忆编造；仍满足机械判据。
  - `explain_error.md`：解释/建议中引用不确定的定理名先查证；不要编造引理名，查不到标 `-- TODO: 待查证`。
  - 新增 `prompts/mathlib_lookup.md`：自然语言描述 → 先 `mathlib-query` 查证 → 只根据查证结果回答；输出候选定理名、定理内容（类型陈述，按 `#check`）、模块、匹配理由/用途、是否本地核实；按匹配度排序（建议 3–6 个，最多 8）；无结果时说明并给相近候选/建议换种描述；不得编造。

### 20.3 模式 `mathlib_lookup`（定理名称查询）

- `modes.py` 第三模式：`MATHLIB_LOOKUP = "mathlib_lookup"`，label「定理名称查询」，`MODE_ORDER = [fill_mechanical, explain_error, mathlib_lookup]`；`require_compile=False`、`max_attempts=1`、`max_hole_lines=None`、`prefer_full_file=False`；`normalize_mode` 未知仍回退 fill_mechanical；旧 6 模式仍回退。
- 后端 `run_chat`：`mathlib_lookup` 走查证工具循环后直接 `done`；不跑 Lean 校验，`lean.checked=false`；`done` 带 provider/model；不改变 fill/explain。
- **UI**：
  - `#mode-select` 增加第三项 `mathlib_lookup`「定理名称查询」；extension/chat 的 MODE_LABELS 同步；消息头模式标签显示。
  - 新命令 `leanProofCoach.lookupTheorem`「查询定理名称…」：命令面板/⋯菜单；弹出 InputBox（自然语言描述，如“两个偶数之和是偶数”），确认后 `startChat({text, mode:'mathlib_lookup'})`；取消不发请求；需要当前上下文照常自动附带（可引用当前文件）；总命令数 **19**。
  - 空状态示例可加一条定理查询示例（可选）。
  - 设置仍 16 项（Loogle 地址可用环境变量覆盖，不新增设置；或 root 决定）。
- 验收：后端单测（本地 #check 解析/缓存、Loogle mock/失败降级、合并去重、query 块解析/流式过滤/工具循环多轮、fill 未知名修复、lookup 模式 done、request mathlib_lookup、三模式回归）；提示词文件；扩展/Webview：第三模式、lookupTheorem 命令/InputBox/payload；静态/协议测试；真实 API 验证（自然语言“两个偶数之和是偶数”应返回 `Even.add` 及真实类型/模块；fill 场景验证查证在编译前；DeepSeek live 回归）；真实 VS Code 冒烟；打包 `lean-proof-coach-0.8.0.vsix`；README/PROMPT_DESIGN 更新。

## 21. v0.9：诊断解释一致性 + 选择具体报错 + 英文支持（2026-12-28）

> 版本升 **0.9.0**。修 3 个交互/语言问题 + 一个 GitHub 仓库交付（仓库内容不发到后端）。
> 三个模式仍为 fill_mechanical / explain_error / mathlib_lookup；后端查证/机械/Codex/上下文语义不变。

### 21.1 Bug 修复：诊断解释轮的模式显示与实际 prompt 必须一致

- **现象**：模式下拉为「定理名称查询」时点诊断卡片「解释」，该轮显示/状态仍是查询定理，但实际用的是 explain_error 的提示词。
- **修复**：
  - Webview 点击 `#diag-explain` 时，**先把模式切为 `explain_error`**（`setMode('explain_error')`：同步 `#mode-select`、状态与持久化），再发送 `explainDiagnostic`；这样模式下拉、消息头、实际 prompt 三者一致为「解释 Lean 报错」。
  - 扩展 `explainDiagnostic` 固定以 `mode:'explain_error'` 调 `startChat`；消息头使用后端/扩展 start 事件的 `mode`（explain_error）。
  - 解释结束后模式保持 explain_error（用户可再手动切回查询）。
  - 文案：诊断卡片按钮 title 和 composer 提示去掉“不切换模式/不切模式”说法（改为“解释这条报错”之类）。
  - 测试：从 `mathlib_lookup` / `fill_mechanical` 状态点诊断解释 → `#mode-select.value === 'explain_error'`、state.mode、chat payload mode、assistant 消息模式均为 explain_error；不会出现显示查询/填充而 prompt 解释的错配。

### 21.2 选择具体一条报错解释

- **Webview 诊断卡片**：
  - 新增 `#diag-select`（`<select class="diag-select" aria-label="要解释的报错">`，放在卡片标题/正文与解释按钮之间；仅当 error 数量 > 1 时显示，1 条时隐藏）。
  - 选项：每条 error 一项，文案 `第 {line} 行 · {message 首行截断}`；按诊断顺序；默认选第一条。
  - `state.diagSelectedIndex`（默认 0）；diagnostics 更新时：若之前选中的错误（line+column+message）仍存在则保持，否则回到 0；`renderDiagCard` 用**当前选中错误**填 `#diag-title`/`#diag-message`/`#diag-explain` title。
  - `#diag-count`：多错误时显示 `共 N 个报错`（英文 `N errors`），单错误为空；`#diag-select` 与 count 可同时显示或仅 select（由样式决定，测试按行为）。
  - 切换 `#diag-select`：更新选中错误、卡片内容；**不发送请求、不 dismiss**。
  - 点 `#diag-explain`：按**选中的那一条**发送 `{type:'explainDiagnostic', line, message, column}`；仍先切模式 explain_error（21.1）；dismiss 签名基于全部错误集合（line|col|message 排序/拼接 + 数量）；× 隐藏同一集合；错误集合变化后重新出现（选中尽量保持/重置）。
  - 无 error 隐藏；warning 不显示、不入选项。
- **扩展 `explainDiagnostic`**：
  - 校验 line/message；构造 prompt（按语言）：只解释这一条，明确“不要解释其他报错”：
    - zh：`请只解释当前文件第 {line} 行的这一条 Lean 报错（不要解释其他报错）：{message}\n\n` + explain_error 命令补充；
    - en：`Please explain ONLY this Lean error at line {line} in the current file (do not explain any other errors): {message}\n\n` + English explain command guidance。
  - `startChat({text, mode:'explain_error', diagnostic:{line, column, severity:'error', message}})`；在 `startChat` 构建 context 后，若传了 `diagnostic`，**把 `context.diagnostics` 替换为仅这一条**（其它字段/选区/full_file_content 保留）；模型只能看到这一条诊断，不会把所有报错都解释。
  - 手动模式/右键 explain（不传 diagnostic）保持原行为（上下文全部诊断；prompt 可补充“若有多条且未指定，聚焦与用户问题最相关的一条”）。
  - 测试：多条错误时选第二条 → explainDiagnostic payload 是第二条；扩展 context.diagnostics 仅 1 条且等于选中；prompt 含该行/消息、“只解释这一条”；第一轮/其它错误不出现在 diagnostics；mock 后端确认。

### 21.3 语言选择（简体中文 / English）

- **设置**：新增 `leanProofCoach.language`（enum `["zh-CN","en"]`，default `"zh-CN"`，scope window；说明支持中文/English；设置总数 17；命令 19 不变）。
- **选择入口**：Header ⋯ 菜单顶部/底部新增语言区（`[data-set-language="zh-CN"]` / `[data-set-language="en"]`，文案 中文 / English，active/aria-pressed 跟随 state.language）；点击发 `{type:'setLanguage', language}` → 扩展写配置 `language`、postState 并回读；VS Code 设置改 `language` 也生效（config change → state）。菜单选择后关闭菜单。
- **state**：新增 `language`（"zh-CN"|"en"），`modeLabels` 为当前语言的三模式标签。
  - 中文：补充机械步骤 / 解释 Lean 报错 / 定理名称查询；
  - English：Fill Mechanical Steps / Explain Lean Error / Look Up Theorems。
- **Webview 全英文 UI**：所有可见字符串按 `state.language` 渲染（默认 zh-CN，旧 state 无 language 按 zh-CN）：品牌/Header、模式下拉与消息头、菜单 12 项与 language 区、空状态标题/说明/4 示例、诊断卡片（标题/选择/共 N 个报错/解释/关闭）、chips（未打开/整份/已选 N 行/自动带入/目标状态/未选中/目标 N 个/无目标/错误）、context 面板（说明/文件下拉/目标状态/自动/手动/重试/刷新）、输入框 placeholder、发送/停止/新建/菜单/刷新/提示词/设置 title 与 aria-label、键盘提示、toast（复制/应用/停止等）、消息角色（You/Assistant/System）、命令触发标记、代码块按钮（应用修改/插入/复制）、机械摘要、Lean 校验结果（错误/警告/通过等）、错误提示、上下文/目标消息、状态文案、空文件等。切换语言后立即更新（已渲染的对话正文不改写，消息头/按钮等 UI 文案随语言更新；新消息用新语言）。`document.documentElement.lang` 同步。
  - 实现建议：`I18N` 字典 + `t(key, vars)` + `applyLanguage()`；静态节点用 data-i18n 或显式 id 映射；动态 render 用 t；`window` 暴露纯函数以便测试；不破坏默认中文与 v0.8 行为。
- **扩展本地化**：
  - `readConfig.language`；`normalizeLanguage`；state.language/modeLabels；`setLanguage` 消息处理（配置写入 + postState；不重建 Webview，由 Webview 应用语言）。
  - ⋯ 菜单/QuickPick/InputBox/通知/确认框/错误提示/toast log 按当前语言输出（中文默认保持原文；英文提供自然英文）；`MORE_MENU_GROUPS` 提供对应英文标签，state.menuLabels 传当前语言映射（Webview 据此更新菜单项）。
  - `lookupTheorem` InputBox、setApiKey、clearApiKey、codexLogin/Status、apply 确认、错误提示、openSystemPrompt/openPromptFiles 等可见对话文案英文可达；OutputChannel 日志可保留中文。
  - `openSystemPrompt` / `openPromptFiles`：language=en 时打开/列出 `prompts/en/` 的英文提示词；zh 时 `prompts/`。
  - `startChat` options 增加 `language`；explainDiagnostic 命令提示按语言选择；`COMMAND_PROMPTS` 支持中英。
- **后端**：
  - chat options `language`（"zh-CN"|"en"，默认 zh-CN；别名 en-US/english → en）。
  - `prompts.py`：language=en 时从 `prompts/en/` 加载 system + 模式提示词（缺失回退中文并 warning）；`{{mode_label}}` 用英文标签；`systemPromptPath` 仍替换通用；promptAppend 仍追加；`missing_prompt_files` 按语言检查。
  - `modes.py`：英文标签（Fill Mechanical Steps / Explain Lean Error / Look Up Theorems）与 `mode_label(mode, language)` 兼容默认中文；mode_catalog 可带 label/label_en。
  - 用户可见文本本地化（英文模式）：Mathlib 查证工具结果消息（✅/❌/Loogle 检索/说明/继续指示）、工具循环 status、fill 编译/回退/机械摘要相关 status 与 done.lean 备注（机械 summary 字段/notes）、name repair 段、lookup 模式 done note、错误消息（空输入/缺 Key/缺模型/提示词/LLM 错误包装以外的直接消息）；日志可中文。默认中文输出保持与 v0.8 完全一致（回归）。
  - 英文提示词文件：`prompts/en/{system_prompt,fill_mechanical,explain_error,mathlib_lookup}.md`（由 prompts-v09 写；规则与中文版对齐 + 明确 Reply in English）。
- **提示词**：中文 explain_error/system 增补“只解释用户指定的一条报错；用户/诊断只给一条时不要扩展其他诊断”；英文四文件同样包含；docs/PROMPT_DESIGN.md 更新 v0.9（英文文件、语言设置、单条报错规则）。
- **测试/验收**：
  - 后端：language=en 选择英文提示词/英文工具消息/英文状态；默认中文回归；`prompts/en` 缺失回退；lookup 英文请求；现有 529 全绿。
  - 扩展/Webview：21.1 模式一致；21.2 选择第二条、context 仅一条、prompt/语言；21.3 语言切换（菜单、state、静态/动态英文、modeLabels、菜单标签、英文示例/诊断/目标/机械摘要）；旧 state/旧消息兼容；真实模板 CDP 360/280 英文无溢出；英文截图可选。
  - 真实 DeepSeek 英文查询（如 "Which Mathlib theorem states that the sum of two even numbers is even?"，language=en）→ 返回 Even.add + 英文类型/模块/说明；中文查询回归；DeepSeek live 回归（新增英文 lookup 用例或手动）。
  - 静态/协议测试更新（版本 0.9.0、17 设置、19 命令、prompts/en、language 选项）；README v0.9；真实 VS Code 冒烟；打包 `lean-proof-coach-0.9.0.vsix`。
