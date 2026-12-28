# Lean 证明助手（Lean Proof Assistant）

在 VS Code 里直接帮你**补机械步骤、解释 Lean 报错、查询 Mathlib 定理名称**的助手。
支持 OpenAI 兼容 / Anthropic 协议的多平台 API、Codex（ChatGPT 订阅）以及 **简体中文 / English** 界面。

[English README](README.en.md) · [下载安装](#下载与安装) · [快速使用](#快速使用) · [功能说明](#功能说明) · [更新日志](CHANGELOG.md) · [开源许可](#开源许可)

![English UI](docs/ui-mockups/real-v0.9-en.png)

> 预览为真实模板渲染（Chrome，暖色预览主题，非 VS Code 实际主题）；中文界面见 [real-v0.9-zh.png](docs/ui-mockups/real-v0.9-zh.png)。

---

## 下载与安装

**打包版下载（推荐）**：[GitHub Releases · latest](https://github.com/loading-R/lean-proof-assistant/releases/latest) → 下载 **`lean-proof-coach-0.9.0.vsix`**（约 0.32 MB）。

安装方式（二选一）：

1. **命令行**（`code` 需在 PATH 中）：
   ```bash
   code --install-extension lean-proof-coach-0.9.0.vsix
   ```
2. **VS Code 界面**：扩展面板右上角 `…` → **Install from VSIX…** → 选择该 `.vsix` → **Reload Window**。

环境要求：

- VS Code ≥ 1.85（macOS / Windows / Linux）；
- Python ≥ 3.9（插件后端只依赖标准库，无需 pip 安装）；
- 一个 Lean 4 + Mathlib 工程（如 `~/mathematics_in_lean`）；其他 lake 工程可在设置 `leanProofCoach.leanEnvPath` 指定；
- 任一支持的模型平台 API Key，或本机 Codex CLI 的 ChatGPT 登录（见 [Codex 订阅](#codex-订阅不消耗-api-key)）。

从源码打包：`python3 scripts/package_vsix.py`（无需 npm；自动生成 `lean-proof-coach-0.9.0.vsix` 并做隔离试装）。

---

## 快速使用

1. **打开 Lean 工程**：用 VS Code 打开你的 Lean 4 工程（默认自动探测 `~/mathematics_in_lean`）。打开 `.lean` 文件时左侧「Lean 证明助手」面板会自动出现（每窗口一次）。
2. **配置 API**：`Ctrl/Cmd + ,` 搜 `leanProofCoach`，在设置页填写：
   - `provider`（平台）、`model`（模型，或稍后用输入框下方的模型下拉刷新/选择）、`baseUrl`（留空用平台默认）；
   - `apiKey`：粘贴**当前平台**的 Key 并保存——扩展会立即把它存入 VS Code 密钥库并从设置中清空（不长期明文保存）；也可以用命令「设置 API Key」。
   - 不想用 API Key？配置 **Codex（ChatGPT 订阅）**：命令「登录 Codex（订阅）」→ 浏览器登录 ChatGPT → 输入框下方平台选 Codex，见 [Codex 订阅](#codex-订阅不消耗-api-key)。
3. **选模式、提问**：输入框下方模式下拉选 **补充机械步骤 / 解释 Lean 报错 / 定理名称查询**；`Enter` 发送（`Shift+Enter` 换行）。
4. **应用修改**：助手给出的 Lean 代码块可点「Apply edit / 应用修改」按最小 diff 写回，确认 diff 后应用；应用后自动用本地 Lean 校验，失败可让助手继续修。
5. **解释某一条报错**：打开有 Lean error 的文件，输入框上方会出现诊断卡片；多条 error 时用卡片上的下拉选**其中一条**，点「解释 / Explain」——会自动切到「解释 Lean 报错」模式，只把选中的那条诊断发给模型。
6. **切换语言**：右上角 **⋯ → `中文 / English`**（或设置 `leanProofCoach.language`）；界面、菜单、对话框、提示词与回答随之切换。
7. **Mathlib 查证**：对不确定的定理名，助手会先输出 `mathlib-query` 向本地 `#check` + Loogle 查证，再写代码/结论；你也可以直接用「定理名称查询」模式问“两个偶数之和是偶数用哪个定理？”。

更详细的设置、提示词修改与限制见下文。

---

## 功能说明

### 补充机械步骤（`fill_mechanical`）

- 只补**机械步骤**：机械证明直接给出；非机械的洞保留 `sorry` + 中文/英文 `-- TODO:` 并说明原因。
- **机械判据**（提示词 + 后端确定性兜底）：
  1. 最多 **3 次编译尝试**（首轮生成 + 至多 2 轮按真实 Lean 报错修复）；
  2. 单个 `sorry` 洞新增/替换的证明不超过 **10 行**；
  3. 命题难度/深度：难或深的洞宁可不补。
- 单洞 >10 行 → 回退该声明为原 `sorry`；3 次仍不通过 → 整体回退为原始文件并说明“不属于机械步骤”，不会把坏代码交给你应用。
- 想减少“定理名不存在导致浪费编译尝试”：提示词要求不确定的定理名先 `mathlib-query` 查证；编译遇 `unknown identifier/constant/namespace` 时，后端会把查证建议附到下一轮修复 prompt（仍守 3 次编译上限与 10 行判定）。

### 解释 Lean 报错（`explain_error`）

- **诊断卡片**：文件有 Lean **error** 时，输入框上方显示卡片；多条时用下拉选择具体一条；点「解释」才发请求（不点零 token）。
- 只发送选中的那一条诊断，提示词也要求只解释这一条；点解释会自动把模式切到「解释 Lean 报错」（模式下拉、消息头、实际 prompt 三者一致）。手动用右键/模式解释时保留上下文全部诊断（提示词会聚焦最相关一条）。
- 输出：**错误归类 → 根因（缺哪个条件、顺序/方向、类型/量词/作用域）→ 修改建议**；仍需证明的条件用 `have ... := by sorry` 写出；尽量不直接给出报错处的完整证明；**不要求编译通过**，后端不自动跑 Lean 校验。
- 诊断卡片只列 `error`（warning 不弹、不入选项）；× 忽略当前错误集合，错误变化后重新出现。

### 定理名称查询（`mathlib_lookup`）

- 用**自然语言**描述数学事实/需求（如“两个偶数之和是偶数，用哪个 Mathlib 定理？”），或点空状态第 4 个示例、或 ⋯ →「查询定理名称…」。
- 助手可先 `mathlib-query` 查证，再按匹配度返回 3–6 个候选（最多 8），每个候选包含：
  - **定理名**（如 `Even.add`）；
  - **定理内容**：本机 Lean `#check` 的真实类型（保留隐式参数/类型类）；
  - **模块**（如 `Mathlib.Algebra.Group.Even`）；
  - **匹配理由 / 适用场景**；
  - **核实状态**：本地已核实 / Loogle 命中（未本地核实）。
- 只基于查证结果回答；查不到时说明并给相近候选/建议；不编造；不编译、不改文件、不给完整证明。

### Mathlib 定理名查证（先查证，再写代码/编译）

- **接口**（`python/mathlib_lookup.py`）：
  1. **本地 Lean `#check`**（本机 Mathlib 权威）：把候选名批量写进临时文件后在 Lean 工程目录运行 `lake env lean --json`，约数秒/批（带缓存）；类型以本地结果为准。
  2. **Loogle**（公开 Mathlib 声明查询 API）：`GET https://loogle.lean-lang.org/json?q=...`；支持精确名/名字片段/类型模式/引号关键词；返回名称、类型、模块、doc；约 12 秒超时；网络失败/本地无环境时自动降级，不阻塞回答。
- **工具循环**：三个模式都可输出如下查证块（最多 2 轮；不展示给用户、不进最终回答；查询轮不占编译尝试）：
  ````markdown
  ```mathlib-query
  {"names": ["Even.add"], "queries": ["Even.add", "Even _ → Even _ → Even (_ + _)"]}
  ```
  ````
  后端查证后把本地 ✅/❌ 与 Loogle 命中回填，模型再继续；只使用已核实或 Loogle 命中且本地未判否的名字；查不到就 `sorry` + TODO 或明确说明。
- 可用环境变量 `LEAN_COACH_LOOGLE_URL` 指向 Loogle 镜像/自建服务；Loogle 是公开网络服务，查询文本（定理名/类型关键词）会发给它，请勿写入敏感内容。

### 自动上下文与目标状态

- **不再有上下文开关**：自动附带当前 Lean 文件内容。
  - 活动编辑器**有选区**：只发送选中的部分（带文件名/起止行；诊断只取选区行内）；整份文件只留在本地后端用于 Lean 校验/回填，**不进入模型 prompt**。
  - **未选中**：发送整份文件。
- 仍然保留 Lean 诊断与当前目标状态（Lean LSP `$/lean/plainGoal`），用于解释报错。
- 输入框上方 chips：上下文文件、选区、目标状态；点 chip 展开浮动「上下文 / 目标状态」面板（可切换上下文文件、手动/自动刷新目标、重试）。

### Codex 订阅（不消耗 API Key）

- 使用本机 **Codex CLI** 的 ChatGPT 登录（订阅额度），不需要 API Key / Base URL：
  1. 命令面板执行「登录 Codex（订阅）」（集成终端运行 `codex login`），浏览器用 ChatGPT 账号登录；用「查看 Codex 登录状态」确认。
  2. 输入框下方平台选 **Codex（ChatGPT 订阅）**，模型保持默认（由 Codex 自动选择；也可在设置里填其他模型 id）。
- CLI 路径自动探测：设置 `leanProofCoach.codexPath` → `CODEX_CLI_PATH` → ChatGPT.app 内置 CLI → PATH 中的 `codex`。
- 执行时只用只读沙箱，并移除 `OPENAI_API_KEY` / `CODEX_API_KEY` / `OPENAI_BASE_URL`；未登录会快速提示登录（不卡在长重试）。
- 登录后的真实对话需本机完成一次 `codex login`；模型/额度由 ChatGPT 套餐与 Codex CLI 决定。

---

## 与内置 GitHub Copilot 相比（为什么还需要它）

内置 GitHub Copilot 是优秀的**通用编程助手**（agent mode、MCP、自定义 agents、BYOK/多模型等，且仍在快速演进）。本插件不是要替代它，而是把 **Lean 4 + Mathlib 的证明工作流**做成默认能力——下面这些环节 Copilot 也能通过读文件、跑终端、自定义指令做到，但需要你自己搭；本插件把它们做成了开箱即用的闭环：

| 维度 | 内置 GitHub Copilot（通用默认体验） | 本插件（Lean 4 + Mathlib 专用） |
| --- | --- | --- |
| 定理名可靠性 | 依赖模型记忆 + 读源码/终端；Mathlib 名称容易凭记忆猜错（Lean 社区常见反馈），需要自己提示去查 | **先查证再编译**：`mathlib-query` 工具循环（本地 Lean `#check` + Loogle）核实名字/类型/模块；fill 遇到 unknown 名字自动把查证建议附到下一轮修复；有专门的「定理名称查询」模式返回真实类型与核实状态 |
| 机械补全 | 通用 agent 可能直接改写/补完证明；没有硬性的“机械/非机械”政策 | **确定性护栏**：3 次编译尝试、单洞 ≤10 行、超出回退该声明、3 次失败整体回退为原文件；非机械洞保留 `sorry` + TODO，不把坏代码交给你 |
| 解释报错 | 通用聊天，容易把所有错误一起解释或直接给完整修复 | **诊断卡片 + 单选一条报错**：只把所选诊断发给模型；自动切到解释模式（显示/prompt 一致）；固定输出归类→根因→修改，`have ... := by sorry` 留空，尽量不直接给报错处完整证明；不要求编译 |
| Lean 上下文 | 通用编辑器上下文 | 自动带入 **Lean LSP 目标状态**、诊断（选区时只取选区内）；有选区时**只发选中部分**，整份文件只留本地用于 Lean 校验，不进 prompt |
| 应用修改 | 直接编辑/补丁，质量依赖模型 | 最小 diff（整文件/声明/选区/插入）+ 相似度/删除比例/截断安全阀 + 应用后自动 Lean 校验 + 失败继续修复；避免整文件被截断内容静默覆盖 |
| 可审计与可定制 | 闭源；可通过 instructions/skills/MCP 扩展 | **开源**（扩展 + 本地 Python 后端 + 提示词）；中文/英文各 4 份提示词直接可改，另有 `promptAppend` 追加设置；机械判据、10 行阈值、3 次上限在本地确定性实现，可审计/可改 |
| 计费与平台 | Copilot 订阅或 BYOK/本地模型 | 自备 Key（OpenAI 兼容 / Anthropic / 自定义 Base URL）或 **Codex 订阅**；每平台独立 Key 存本地密钥库；不强制 Copilot 订阅 |

**什么时候仍用内置 Copilot**：通用编程、多文件重构、终端/脚手架、PR review、非 Lean 任务，以及需要 MCP/自定义 agent 的复杂工程；本插件专注 Lean 证明，两者可以并存。上面的对比是“默认工作流”的差异，不是否认 Copilot 的可扩展性；如果你已经为 Lean 配好 Copilot 的自定义指令/工具，也可以按自己的偏好在两者间选择。

## 界面与交互

- **Header**：标题 + 版本 + 后端状态点；右侧 **＋ 新建会话**、**⋯ 菜单**（顶部语言区 `中文 / English`，以及查询定理名称、设置/清除 API Key、Codex 登录/状态、VS Code 设置、系统提示词、提示词文件、上下文文件、校验当前文件、重启后端、查看日志）。
- **诊断卡片**：error 时出现；多条可下拉选择；点「解释」才请求并自动切到解释模式。
- **Composer**：上下文/选区/目标 chips；输入框（`Enter` 发送、`Shift+Enter` 换行、IME 不误发）；底部模式下拉、平台、模型、刷新 ↻、圆形 ↑ 发送/停止。
- **语言**：⋯ 菜单顶部 `中文 / English` 或设置 `leanProofCoach.language`；Webview 全部可见 UI、菜单、对话框、提示词、后端主要提示/查证结果均支持英文；英文模式加载 `prompts/en/` 四份英文提示词，并要求模型用英文回答。
  - 说明：VS Code 命令面板标题与设置页描述属于扩展清单（当前为中文）；OutputChannel 日志保持中文；已渲染的历史消息正文不因切换语言改写；英文回答是提示词约束（非硬闸门）。

---

## 配置

全部在 VS Code 设置（`Ctrl/Cmd + ,` 搜 `leanProofCoach`）或 ⋯ 菜单/命令面板完成。**API 配置区**：`provider → model → baseUrl → apiKey`。

### 平台

| 平台（`provider`） | 协议 | 默认 Base URL | Key |
| --- | --- | --- | --- |
| `deepseek`（默认） | OpenAI 兼容 | `https://api.deepseek.com` | 需要 |
| `openai`（GPT） | OpenAI 兼容 | `https://api.openai.com/v1` | 需要 |
| `anthropic`（Claude） | Anthropic Messages | `https://api.anthropic.com` | 需要 |
| `gemini` | OpenAI 兼容 | `https://generativelanguage.googleapis.com/v1beta/openai` | 需要 |
| `custom` | OpenAI 兼容 | 必填 | 可选 |
| `codex` | 本机 Codex CLI（ChatGPT 订阅） | 无 | 不需要 |

- **模型**：输入框下方模型下拉，点 ↻ 通过平台 `/models` 刷新；刷新失败时使用内置预设。也可在设置 `model` 手填平台支持的模型 id（需与平台匹配）；Codex 用 `default` 或自填 Codex 模型 id。
- **API Key**：分平台存 VS Code SecretStorage；`apiKey` 设置是“写入即转移”：保存后立即转入密钥库并清空设置。极短时间可能落在 `settings.json`，若开启 Settings Sync 且介意，请用命令「设置 API Key」。
- **未填 Key 时**后端按平台回退环境变量/`.env`（仓库提供 `.env.example`）：`DEEPSEEK_API_KEY` / `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` / `GEMINI_API_KEY`（或 `GOOGLE_API_KEY`）/ `LEAN_COACH_API_KEY`。
- **Lean 环境**：自动探测 `leanProofCoach.leanEnvPath` → `LEAN_COACH_ENV` → `~/mathematics_in_lean` → elan；其他 lake 工程在设置里指定 `leanProofCoach.leanEnvPath`。
- **Python**：默认 `python3`，可在 `leanProofCoach.pythonPath` 指定。

### 常用设置

| 设置 | 默认 | 说明 |
| --- | --- | --- |
| `leanProofCoach.provider` | `deepseek` | API 平台（见上表） |
| `leanProofCoach.model` | 平台默认 | 模型 id（界面下拉选择，或手填） |
| `leanProofCoach.baseUrl` | `""` | 覆盖当前平台默认 Base URL（空=平台默认；custom 必填） |
| `leanProofCoach.apiKey` | `""` | 当前平台 API Key 输入框（保存即转入密钥库并清空；Codex 无需） |
| `leanProofCoach.language` | `zh-CN` | 界面与回答语言：`zh-CN` / `en` |
| `leanProofCoach.leanEnvPath` | `""` | lake 工程目录（空=自动探测） |
| `leanProofCoach.pythonPath` | `python3` | Python 解释器 |
| `leanProofCoach.temperature` | `0.3` | 采样温度 |
| `leanProofCoach.maxHistoryTurns` | `8` | 附带历史轮数 |
| `leanProofCoach.systemPromptPath` | `""` | 完整替换通用系统提示词文件 |
| `leanProofCoach.promptAppend.general` | `""` | 在通用系统提示词后追加（中英均生效） |
| `leanProofCoach.promptAppend.fillMechanical` | `""` | 在补充机械步骤提示词后追加 |
| `leanProofCoach.promptAppend.explainError` | `""` | 在解释报错提示词后追加 |
| `leanProofCoach.codexPath` | `""` | Codex CLI 路径（空=自动探测） |
| `leanProofCoach.autoOpenWithLeanFile` | `true` | 打开 Lean 文件自动聚焦面板（每窗口一次） |
| `leanProofCoach.autoGoals` | `true` | 光标移动自动刷新目标状态 |
| `leanProofCoach.checkAfterApply` | `true` | 应用修改后自动 Lean 校验整份文件 |

### 提示词

- 中文提示词：`prompts/`（通用 + 三个模式，共 4 份）；英文提示词：`prompts/en/`（4 份）。改完下一条消息生效；`promptAppend` 追加在内置规则之后（不覆盖）。
- 直接打开：⋯ →「打开系统提示词 / 选择提示词文件…」，或命令面板同名命令；英文模式打开 `prompts/en/`。
- 设计说明与调参：[docs/PROMPT_DESIGN.md](docs/PROMPT_DESIGN.md)。

### 命令（19 个，主要入口在 Header ⋯ 菜单）

- 聊天/功能：打开聊天面板、补充机械步骤、解释 Lean 报错、**查询定理名称…**（输入自然语言描述后直接发送）
- 上下文/Lean：选择上下文 Lean 文件、刷新目标状态、用 Lean 校验当前文件
- API/设置：选择 API 平台、设置 API Key、清除 API Key、选择模型、打开设置、打开系统提示词、打开提示词文件（选择）
- Codex：登录 Codex（订阅）、查看 Codex 登录状态
- 会话/维护：新建会话、重启后端、查看后端日志

---

## 安全与隐私

- **API Key**：按平台存 VS Code SecretStorage；不写日志；`apiKey` 设置写入后立即转入密钥库并清空；`.env`、Key、VSIX 与 `demo/output` 不入库。
- **仓库**：<https://github.com/loading-R/lean-proof-assistant>（公开）；`.gitignore` 覆盖 `.env*`、`*.vsix`、`demo/output/` 等；提供 `.env.example` 模板。真实 Key 仅存在本地 `.env`，测试里的 `sk-...` 均为假值。
- **Mathlib 查证**：Loogle 为公开网络服务，查询文本（定理名/类型关键词）会发给它；本地 `#check` 只读工程，临时文件写系统临时目录。
- **应用修改**：只改当前打开的 Lean 文档且需确认；相似度过低/删除过多/疑似截断会拒绝或强确认；应用后自动 Lean 校验。
- **Lean/LSP**：只读工程；不开放网络端口；后端仅通过 stdio 与扩展通信。

## 已知限制

- **机械 10 行判定**是逐洞行级 diff 启发式（相邻多个 sorry 可能合并）；3 次编译尝试是硬上限，复杂洞会保留 `sorry`（设计目标）。
- **解释报错“尽量不给报错处完整证明”**是提示词软约束；请以真实 Lean 编译/本地 `#check` 为准。
- **Mathlib 查证**依赖公开 Loogle（网络/超时/可换镜像）与本机 `#check`（约数秒/批，有缓存）；本机 Mathlib 与 Loogle 版本可能略有差异（类型以本机为准，未核实会标注）；工具循环最多 2 轮、可能多花 1–2 次模型调用；fill 的未知定理名修复只附建议，仍受 3 次编译尝试约束。
- **诊断卡片**只列 error（warning 不列）；多错误时只展示所选一条；通过卡片解释才会过滤为单条诊断，手动右键/模式解释仍使用全部诊断。
- **Codex 订阅**：需要本机 Codex CLI 与一次 ChatGPT 登录；登录后的真实对话未在开发机验证（未登录快失败、JSONL/取消/错误路径已有测试）；输出可能一次性返回；模型/额度由套餐决定。
- **语言**：Webview/菜单/对话框/提示词/后端主要用户消息支持中英；VS Code 命令面板标题与设置页描述、OutputChannel 日志、部分 LLM 包装错误/Lean 原始诊断仍为中文或原文；英文回答为提示词约束（真实英文查询已验证）；历史消息正文不随语言切换重写；英文提示词缺失时回退中文。
- **其他**：机械补全/查证会产生模型 token 费用；首次 Lean LSP 需加载 Mathlib（本机约 5 秒，冷缓存更久）；`.vsix` 未签名，首次安装可能提示未知发布者。

---

## 验证与开发

最近一次 **v0.9.0** 验证（2026-12-28，macOS arm64、VS Code 1.150、Python 3.9.6、Lean 4.30 + Mathlib）：

- 后端 **615** 项单测、静态 **42** 项、协议 **23** 项（5 个真实 API 用例默认 skip）全通过；真实 API live **5/5**（fill / explain / lookup 中文 / lookup 英文 / cancel）。
- 扩展壳 mock **26/26**；Webview 真实模板 Chrome CDP **19/19 × 360/280** 视口，加英文模板/旧模板/稀疏模板/旧 state 用例；中英文 280–500px 无横向溢出。
- 真实 VS Code 冒烟：扩展/后端 `0.9.0`、Webview、6 平台、LSP goals 1 个（约 5.4s）。
- 打包 **36 文件 / 0.32 MB**，隔离试装通过；Release 附件即该 VSIX。
- 真实 API 验证覆盖：中/英文定理查询返回 `Even.add` 及真实类型/模块；fill 先查证后编译通过；explain 不跑 Lean 校验；取消/截断/回退路径。

本地复现：

```bash
python3 scripts/setup_check.py --live          # 环境 + 在线检查
python3 -m unittest discover -s python/tests -q # 后端
python3 -m unittest tests.test_protocol -q      # 协议（含本地 #check）
LEAN_COACH_LIVE=1 python3 -m unittest tests.test_protocol.TestLiveChat -q
python3 -m unittest tests.test_static -q        # 静态契约
python3 demo/demo_headless.py                   # 无 VS Code 演示（两任务）
python3 scripts/package_vsix.py                 # 打包 + 隔离试装
python3 scripts/smoke_vscode.py                 # 真实 VS Code 冒烟（LSP goals）
```

更多文档：

- [CHANGELOG.md](CHANGELOG.md)：版本历史（v0.1 → v0.9）
- [docs/PROMPT_DESIGN.md](docs/PROMPT_DESIGN.md)：提示词设计、`mathlib-query` 工具协议与调参
- [docs/PROTOCOL.md](docs/PROTOCOL.md)：前后端协议（开发者）
- [docs/ui-mockups/](docs/ui-mockups/) 与 [docs/DESIGN_OPTIONS.md](docs/DESIGN_OPTIONS.md)：UI/无感解释方案与示意图（设计归档）
- 源码结构：`extension.js` + `media/`（VS Code 扩展/Webview）、`python/`（后端，仅标准库）、`prompts/`（中英提示词）、`tests/`、`scripts/`、`demo/`、`docs/`。

## 开源许可

本项目采用 **Apache License 2.0**（见 [LICENSE](LICENSE) 与 [NOTICE](NOTICE)）；Copyright 2026 loading-R。

你可以自由使用、修改和分发（包括商业用途），须保留版权与许可声明；完整条款以 [LICENSE](LICENSE) 为准。

## 版本

**v0.9.0**（当前）：诊断解释模式一致性修复、诊断卡片可选择具体某一条报错并用单条诊断、简体中文/English 语言切换、英文四份提示词与后端英文输出、Mathlib 定理查证 + 定理名称查询模式。

完整历史见 [CHANGELOG.md](CHANGELOG.md)。欢迎在 GitHub Issues 反馈问题或提出改进。
