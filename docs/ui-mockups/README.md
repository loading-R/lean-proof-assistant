# Lean 证明助手 v0.6 · UI 示意图索引

本目录是 **v0.6 设计提案** 的示意图与源文件；未改动任何扩展代码（`extension.js` / `media/` / `python/` / `prompts/` / `README.md` / `package.json` 均保持原样）。
先读选择指南：[`../DESIGN_OPTIONS.md`](../DESIGN_OPTIONS.md)。

- 8 张图均为 **1400×900 PNG**：左侧 1120×900 是 VS Code 风格示意（活动栏 44 + 侧栏 400 + 编辑器 676），右侧 280 是深色设计标注栏；
- 图上的金色圆点编号 = 右侧标注栏的编号；
- 所有文件、报错、对话均为演示用虚构数据，不含真实用户信息；图中版本写作「v0.6 预览」。

---

## 图片索引

### 一、整体 UI 方案（A–D，选主骨架）

| 图 | 方案 | 这张图想让你判断什么 | 实现成本 |
| --- | --- | --- | --- |
| [`A-copilot-minimal.png`](A-copilot-minimal.png) | **A｜Copilot Chat 极简** | 侧栏完全以对话为主：没有上下文面板、没有模式大按钮；底部是自动上下文 chip + 输入框 + 发送；模式 / 模型是小下拉，平台 / 设置进 `⋯`；报错解释是一张对话内卡片。 | 中 |
| [`B-cursor-inline.png`](B-cursor-inline.png) | **B｜Cursor 编辑器内联** | 错误行有红波浪线 + 灯泡 + 行内 CodeLens「解释错误 · 修复建议」；点击后侧栏只显示解释卡片；聊天退到「对话 1 条」折叠区与轻量追问框；展示「无需切模式」流程。 | 中（完整行内 Peek 为高，见 E4） |
| [`C-task-flow.png`](C-task-flow.png) | **C｜Claude Code / Codex 任务流** | 单列任务流：读取文件 → 诊断摘要（折叠）→ 补全第 16 行 diff + 校验通过 → 解释第 12 行；顶部轻状态显示当前文件 / 自动上下文；底部 composer。适合一次做多步。 | 中–高 |
| [`D-current-slim.png`](D-current-slim.png) | **D｜当前布局精简版** | 保留 v0.5.1 的 Header / 上下文与目标面板 / 消息 / composer + 模式下拉 + 平台模型；删掉协议提示行与上下文开关，改为自动（选区 12 行）；作为低风险基线。 | 低 |

### 二、解释报错「无感化」方案（E1–E4，选交互）

| 图 | 方案 | 这张图想让你判断什么 | 实现成本 |
| --- | --- | --- | --- |
| [`E1-diagnostic-card.png`](E1-diagnostic-card.png) | **1｜诊断卡片点击解释（推荐）** | 错误出现后，输入区上方浮现小卡片「第 12 行 · 类型不匹配 · 解释」；**点击才请求**；解释内联卡片含「应用建议 / 继续问」；不切模式。 | 低–中 |
| [`E2-auto-explain.png`](E2-auto-explain.png) | **2｜保存后自动解释（静默可关）** | 保存 / 校验出错后自动解释；折叠卡片 + 编辑器角落 toast；用户正在输入时不被抢焦点；顶部有「自动解释」开关，卡片旁有「设置」入口；同时展示 token / 噪音风险。 | 中 |
| [`E3-auto-intent.png`](E3-auto-intent.png) | **3｜取消模式，自动识别意图** | 只有一个输入框；输入框上方 chip 显示「识别为：解释报错」；点开可改走「补充机械步骤」或恢复「自动识别」；前面的「补全」请求也带自动识别标签；展示误判风险与纠正方式。 | 中 |
| [`E4-editor-inline.png`](E4-editor-inline.png) | **4｜编辑器内 Lightbulb / CodeLens** | 错误行旁灯泡 + 行内「解释此错误」；解释、diff、`应用修改` 在行内 Peek 就地展开；侧栏只留空态与最近解释历史；不打开侧栏也能完成一次解释与修复。 | 高（低配版：点击进侧栏，中） |

> 推荐组合与选择表见 [`../DESIGN_OPTIONS.md`](../DESIGN_OPTIONS.md) 第 3–5 节；最稳首选 **A + 1**，最低风险先落地 **D + 1**，体验上限最高 **B + 4**，任务流 **C + 2**。

---

## 每张图的设计意图

### A｜Copilot Chat 极简

- **统一的场景**：`Exercises.lean` 第 12 行 `exact hx` 类型不匹配；第 16 行有 `sorry`；编辑器底部打开「问题」面板。
- **侧栏**：Header 只留品牌、标题、版本与 `+ / 历史 / ⋯`；对话里用户问「第 12 行为什么报错」，助手用一张解释卡片回答（根因 / 建议 / diff / `应用修改`）；下面有一次追问；再往下是「继续问」建议 chip。
- **Composer**：`整份 Exercises.lean`（自动上下文）+ `未选中` 状态；底部一枚轻量模式下拉（`解释报错`）、模型下拉、`⋯`、发送；无上下文开关、无协议提示行。
- **标注点**：① 打开即对话；② 自动上下文 chip；③ 报错解释 = 对话内卡片；④ 模式 / 模型 / 设置收进轻控件。
- **取舍提示**：能力入口变深；适合愿意用轻量下拉替代大按钮的用户。

### B｜Cursor 编辑器内联

- **侧栏**：顶部轻状态 `Exercises.lean · 第 12 行` + 「无需切模式」；只显示一张解释卡片（根因 / 缺什么 / 建议 / diff / `应用修改`）；底部是「对话 1 条 · 已收起」与轻量追问框。
- **编辑器**：第 12 行红波浪线 + 金色灯泡；行上方 CodeLens「解释错误 · 修复建议」；点击后侧栏出卡片。
- **标注点**：① 行内入口；② 点击才解释；③ 卡片即操作；④ 聊天退居次位。
- **注意**：图中「由编辑器触发」「来自 CodeLens」是示意；低配实现可只做「CodeLens → 侧栏卡片」，无需行内 Peek。

### C｜Claude Code / Codex 任务流

- **侧栏**：顶部状态条（文件、自动上下文、Lean 已就绪）；任务流 4 步：读取与诊断 → 诊断摘要（折叠卡）→ 补全第 16 行（diff `sorry` → `ring` + 绿色「Lean 校验通过」）→ 解释第 12 行（根因 / 建议 / diff / `应用修改`）；任务完成提示；底部 composer 继续任务。
- **编辑器**：第 16 行已变为 `ring`，问题面板只剩第 12 行 1 条 error（示范「补全被校验通过」）。
- **标注点**：① 顶部轻量状态；② 单列任务流；③ 诊断摘要折叠卡；④ 结果可执行。
- **取舍**：步骤化让多步任务可回看，但简单问答偏重；需要任务步骤模型与折叠状态。

### D｜当前布局精简版

- **侧栏**：保留 Header（品牌 + 标题 + 版本）与「上下文 / 目标状态」面板；后端状态收进面板右上角「Lean 已就绪」；面板里显示 `Exercises.lean`、`已选 12 行`、目标 `⊢ x ≥ 0`，并明确写出自动规则；消息区仍是助手气泡 + 代码块「应用修改 / 插入 / 复制」+ 一条系统提示；composer 保留轻量模式下拉、新建 / 发送、平台 / 模型 / 刷新 / ✎ / ⚙，删掉提示行与上下文开关。
- **编辑器**：选中第 10–21 行（12 行）高亮；右上角显示「已选 12 行 · 第 10–21 行」；第 12 行红波浪线。
- **标注点**：① Header + 上下文 / 目标状态保留；② 删掉上下文开关；③ 消息区沿用现有结构；④ Composer 只留必要控件。
- **取舍**：最低风险；模式仍在，解释报错仍是一条普通消息，建议搭配 1 / 3 / 4。

### E1｜诊断卡片点击解释（推荐）

- **输入区上方**：`第 12 行 · 类型不匹配` 诊断卡片（红左边框 + 错误图标 + 摘要 + 金色 `解释` 按钮 + `×`）；卡片带柔和红圈，强调「是一个轻入口，不是错误弹窗」。
- **对话**：用户「解释第 12 行这个报错」；助手给出解释卡片：根因 / 缺什么 / 建议 / diff / `应用建议` / `继续问`；附「查看原始 Lean 诊断」折叠行与继续问 chip。
- **不切模式**：composer 只有上下文 chip、模型、`⋯`、发送；下方提示「点诊断卡片才会请求解释 · 不切模式」。
- **标注点**：① 错误出现 → 浮现诊断卡片；② 点击才请求；③ 解释内联展示；④ 不用切模式。
- **图示说明**：图面是「点击后」的状态；诊断卡片会保留，可再次解释或关闭。多错误时的合并/轮播在文档中说明。

### E2｜保存后自动解释（静默可关）

- **侧栏**：顶部状态条右侧是「自动解释」开关（开）；前面是一轮「补全第 16 行」对话（已应用并保存）；用户说「先保存一下，第 12 行我晚点再改」后，保存触发了自动解释：`保存后自动解释 · 刚刚 · 0.9s` + `设置` 入口 + 折叠卡片（`第 12 行 · 类型不匹配`、`已折叠`、摘要、`应用建议`、`展开`）。
- **输入区**：草稿「那第 12 行先放着，我继续写第 5 题」正在输入（聚焦态 + 光标），说明自动解释没有抢焦点或打断输入。
- **编辑器**：右上角轻量 toast「已自动解释 1 处错误 · 查看」；文件已保存；第 16 行为 `ring`（已应用）；问题面板只剩第 12 行。
- **标注点**：① 保存 / 校验出错后自动请求；② 不打断输入；③ 可关、可降级；④ 成本与噪音。
- **风险提示**：token 消耗、连续保存 / 多错误噪音；必须去重、可关、可降级为「仅提示」。

### E3｜取消模式，自动识别意图

- **侧栏**：前面的请求「把第 16 行的 `sorry` 补成机械步骤」下方有「自动识别为：补充机械步骤」标签，助手给出 `sorry` → `ring` 的 diff 与校验通过；composer 里正在输入第 12 行的 `type mismatch` 报错，输入框上方 chip 显示「识别为：解释报错」并展开纠正菜单（解释报错 / 补充机械步骤 / 自动识别），菜单里写明识别依据。
- **编辑器**：第 12 行报错、第 16 行仍是 `sorry`（前面是建议尚未应用）；问题面板 1 error + 1 warning。
- **标注点**：① 不选模式；② 规则 + 关键词识别；③ 可手动纠正；④ 误判风险。
- **风险提示**：含糊请求可能识别错；需保守规则 + 显式纠正 + 发送后重试 + 记住本次选择。

### E4｜编辑器内 Lightbulb / CodeLens

- **编辑器**：滚动到第 7–30 行，第 12 行红波浪线 + 金色灯泡；上方 CodeLens「解释此错误 · 修复建议」；行内 Peek 展开：根因 / 建议 / diff / `应用修改` / `在侧栏继续问` / 应用后自动校验；问题面板折叠为底栏（「问题 2」）。
- **侧栏**：安静态「解释就在错误行旁边」+ 快捷键提示（`⌘.` 快速修复、`F8` 下一个问题）+ 「最近解释」两行历史（第 12 行已解释、第 16 行已补全）；底部极简 composer，需要深入讨论时再回来。
- **标注点**：① 原生入口；② 就地展开；③ 应用与校验；④ 侧栏退为可选。
- **注意**：Peek 为示意；真实 VS Code 中受主题 / 版本 / API 限制。低成本替代是「灯泡 / CodeLens → 侧栏解释卡片」（成本中）。

---

## 设计系统与约定

- **配色**：沿用旧版截图的浅米色 / 金色主题并略提对比度。侧栏 `#ede7d8`、编辑器 `#fbf8f2`、主色金 `#b07d2b`、错误红 `#b3473a`、校验绿 `#4b7a4e`；右侧标注栏深暖灰 `#2e2a24`，强调金 `#d8ae66`。
- **尺寸**：画布 1400×900；应用 1120×900（活动栏 44 / 侧栏 400 / 编辑器 676）；标注栏 280。VS Code 顶栏 36、状态栏 24。
- **字体**：中文 `PingFang SC` / 系统字体；代码 `SF Mono` / `Menlo` / `Monaco`；都是本机自带，不引入外部字体与图片。
- **统一场景**：`Exercises.lean`（虚构）——第 12 行 `exact hx` 类型不匹配（`x > 0` vs `x ≥ 0`，建议 `exact le_of_lt hx` / `linarith`）；第 16 行 `sorry`（可补 `ring`）；第 7–30 行其余练习。
- **标注**：金色圆点 ①–④ 对应右侧「关键设计」；每个方案名在右上角标注栏顶部；图中不出现真实品牌 logo、真实用户信息或私有路径。
- **静态示意**：不含动画 / 悬停 / 点击脚本；下拉展开、toast、Peek、光标均为静态状态示意。

---

## 文件清单

```text
docs/ui-mockups/
├── README.md                     本文件
├── A-copilot-minimal.png         UI 方案 A｜Copilot Chat 极简
├── B-cursor-inline.png           UI 方案 B｜Cursor 编辑器内联
├── C-task-flow.png               UI 方案 C｜Claude Code / Codex 任务流
├── D-current-slim.png            UI 方案 D｜当前布局精简版
├── E1-diagnostic-card.png        解释方案 1｜诊断卡片点击解释（推荐）
├── E2-auto-explain.png           解释方案 2｜保存后自动解释（静默可关）
├── E3-auto-intent.png            解释方案 3｜取消模式，自动识别意图
├── E4-editor-inline.png          解释方案 4｜编辑器内 Lightbulb / CodeLens
└── src/
    ├── shared.css                公共样式（布局 / 组件 / 标注栏 / 方案专用补丁）
    ├── A-copilot-minimal.html    每张图一个独立 HTML，直接引用 shared.css
    ├── B-cursor-inline.html
    ├── C-task-flow.html
    ├── D-current-slim.html
    ├── E1-diagnostic-card.html
    ├── E2-auto-explain.html
    ├── E3-auto-intent.html
    ├── E4-editor-inline.html
    └── render.sh                 一键用 Chrome headless 重新出图
```

---

## 重新生成 / 修改

环境：macOS + 本机 Google Chrome（无需 node / playwright；本机实测 Chrome 159）。

```bash
# 重新生成全部 8 张 PNG（输出到 docs/ui-mockups/）
bash docs/ui-mockups/src/render.sh

# 只重画某几张
bash docs/ui-mockups/src/render.sh A-copilot-minimal E1-diagnostic-card

# 指定 Chrome 路径
CHROME="/path/to/Google Chrome" bash docs/ui-mockups/src/render.sh
```

`render.sh` 做的事等价于：

```bash
"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
  --headless=new --disable-gpu --hide-scrollbars \
  --force-device-scale-factor=1 --window-size=1400,900 \
  --user-data-dir="$(mktemp -d)" \
  --screenshot="docs/ui-mockups/A-copilot-minimal.png" \
  "file://$PWD/docs/ui-mockups/src/A-copilot-minimal.html"
```

**修改建议**：

- 改颜色 / 字号 / 间距：优先改 `src/shared.css`（公共 token 在文件顶部的 `:root`）；
- 改文案 / 侧栏内容 / 标注：改对应 HTML（每个文件都是完整独立的，不依赖构建步骤）；编号 pin 是 `.pin` 的 `left/top` 绝对定位，改完文案后可能需要微调；
- 新增方案：复制一份最接近的 HTML，改 `title`、侧栏与 `notes` 内容，再在 `render.sh` 的 `ALL` 数组里加名字；
- 截图注意：所有页面固定 1400×900、`overflow: hidden`；如果内容变长，先检查是否被裁切（尤其是侧栏底部与标注栏底部），必要时压缩文案或调整布局。

**Chrome 截图踩坑记录**：

- 本机 Chrome headless 可正常出图；建议每次都带 `--user-data-dir` 指向临时目录，避免与已打开的 Chrome 或上次会话冲突；
- 若 `--screenshot` 没生成文件，先检查是否漏了 `--user-data-dir`（或旧 profile 被占用），并确认输出路径是绝对路径；
- 系统偶发 `CVDisplayLinkCreateWithCGDisplay failed` / `task_policy_set` 日志为 macOS 环境噪音，不影响出图；以文件是否生成与尺寸 1400×900 为准；
- 中文字体用系统 `PingFang SC` 即可；`render.sh` 指定 `--force-device-scale-factor=1` 保证精确 1400×900。

---

## v0.7 真实实现预览（2026-12-16）

- [real-v0.7-A.png](real-v0.7-A.png)：按 UI 方案 A + 解释报错方案 1 实现后的真实 Webview 预览（用真实 `extension.js` `<body>` 模板 + `media/chat.css` + `media/chat.js`，Chrome headless 渲染，暖色预览主题注入；非 VS Code 实际主题）。
- 图中的诊断卡片、chips、Header ＋/⋯、底部模式/平台/模型/↑ 均为 v0.7 实现；未选方案 B/C/D 与 E2/E3/E4 未实现。
