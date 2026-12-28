# Changelog

本项目从 v0.1 迭代到 v0.9；README 只保留当前功能，完整历史记录在这里。更早的逐项验证日志可在 git 提交历史中查看。

| 版本 | 主要变化 |
| --- | --- |
| **v0.9** | 修复诊断解释轮模式显示与 prompt 不一致（点解释自动切到 Explain Lean Error）；诊断卡片支持选择具体某一条 error，只把所选诊断发给模型（手动解释仍保留全量诊断）；新增简体中文 / English 语言选择（设置 + ⋯ 菜单），Webview/扩展可见文案、提示词（`prompts/en/`）、后端状态/查证消息与回答支持英文；英文真实定理查询验证通过；仓库补充 Apache-2.0 `LICENSE`/`NOTICE`、英文 README 与 Copilot 对比 |
| **v0.8** | 接入 Mathlib 定理名查证接口（Loogle API + 本地 Lean `#check` 核验）与 `mathlib-query` 工具循环（最多 2 轮，先查证再写代码/编译）；fill 遇到未知定理名时附查证建议修复（3 次编译上限不变）；新增第三模式「定理名称查询」（`mathlib_lookup`）与命令「查询定理名称…」 |
| **v0.7** | UI 方案 A（Copilot Chat 极简）：Header ＋/⋯ 菜单、上下文/目标收为 chips + 浮动面板、底部模式/平台/模型/↑、Enter 发送；诊断卡片（仅 error，点击才解释）；API 配置回到 VS Code 设置（`apiKey` 写入后转入密钥库并清空设置） |
| **v0.6** | 上下文改为自动（选中只发选区、未选中发整份；整份文件仅本地校验不回传模型）；新增 Codex（ChatGPT 订阅）平台：本机 CLI、无需 API Key、只读执行、快速登录预检；删除平台提示行与上下文开关 |
| **v0.5.1** | 大模式按钮改为紧凑「模式」下拉；新增直接打开系统提示词/提示词文件的入口 |
| **v0.5** | 移除 Webview 设置面板，设置统合到 VS Code Settings；新增三段 `promptAppend`（在已有提示词后追加）；新增清除 API Key、打开设置命令 |
| **v0.4** | 多平台：OpenAI 兼容（DeepSeek / OpenAI / Gemini / 自定义）与 Anthropic Messages 双协议；每平台独立 Key（SecretStorage）、Base URL、模型列表刷新与预设回退；平台/模型下拉 |
| **v0.3** | 助手化改版：只保留「补充机械步骤」「解释 Lean 报错」；机械 3 次编译/单洞 10 行判定与回退；解释报错不要求编译、保留 `have+sorry`；独立提示词文件 |
| **v0.2.1** | 修复滚动回弹、带 import 片段误整文件替换、上下文未发送文件内容、Lean 校验不反映应用后结果；截断检测与应用后校验/自动修复 |
| **v0.2** | Lean LSP infoview 目标状态、上下文文件切换、打开 Lean 文件自动打开面板、最小 diff 就地修改、流式防闪 |
| **v0.1** | 初版：Lean 校验闭环、侧边栏聊天、流式输出、提示词独立文件、VSIX 打包 |

## 说明

- 每个版本的安装包与发布说明见 [GitHub Releases](https://github.com/loading-R/lean-proof-assistant/releases)。
- 协议与设计细节：[docs/PROTOCOL.md](docs/PROTOCOL.md)、[docs/PROMPT_DESIGN.md](docs/PROMPT_DESIGN.md)、[docs/DESIGN_OPTIONS.md](docs/DESIGN_OPTIONS.md)（设计归档）。
