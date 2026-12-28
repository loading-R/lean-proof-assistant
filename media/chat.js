/* ============================================================================
   Lean 证明助手 —— 侧边栏聊天面板逻辑（无构建、无第三方依赖）

   v0.3（docs/PROTOCOL.md §15）：产品定位为「Lean 证明助手」，只保留两个功能：
   - 模式只剩 fill_mechanical（补充机械步骤）/ explain_error（解释 Lean 报错），
     默认 fill_mechanical。旧持久化 state 的 mode 会被迁移：
     旧 fix_error → explain_error，其余旧模式 → fill_mechanical（见 normalizeMode）。
   - 删除提示强度（1/2/3）相关状态 / UI 引用 / 写配置消息，删除「自动 Lean 校验」
     开关相关状态与 handler（v0.2.1 的旧字段名不再出现在本文件）。
     对应 DOM 由扩展 HTML 模板移除，本文件对元素缺失一律容错（getElementById 可为 null）。
   - done.policy 不再渲染（后端不再发送，旧消息里残留的 policy 也忽略）；
     done.lean.mechanical 存在时，在助手消息里显示一行机械步骤摘要
     （已补 X 处；Y 处不属于机械步骤已保留 sorry；是否回退原文件）。
   - 措辞由「教练」改为「助手」。

   v0.4（docs/PROTOCOL.md §16）：多平台 API 与模型下拉。
   - 平台下拉 #provider-select（state.providers，id→label）+ 模型下拉
     #model-select（state.models）+ 刷新按钮；切平台发 setProvider{provider}，
     切模型发 setModel{model}，刷新发 refreshModels；切平台后模型下拉先进入
     loading，不自行改 model（等扩展 state）。
   - state 新增 provider/providers/baseUrl：无 provider 时默认 deepseek，
     providers 缺失时只显示默认 DeepSeek 并容错；旧提示等级 / 自动校验字段忽略。
   - HTML 模板由扩展维护；本文件对缺失元素一律容错，必要时补一份（ensureProviderUi）。

   v0.5（docs/PROTOCOL.md §17）：布局调整 + 设置统合进 VS Code Settings。
   - Webview 内不再有 #settings 设置面板：删除 API Key 输入/保存/清除、Base URL
     输入/保存、后端版本、Lean 环境、打开系统提示词、用 Lean 校验当前文件等
     元素引用与 handler/state（settingsOpen / baseUrlDraft 等）；不再发送
     saveKey/clearKey/setBaseUrl/openSystemPrompt/checkFile（旧消息类型在扩展侧
     兼容，Webview 侧一律忽略）。旧持久化 state 里的 settingsOpen 等字段忽略。
   - 平台/模型/刷新/齿轮（#provider-select、#model-select、#refresh-models、
     #open-settings）由扩展移到 Composer 输入框下方（.composer-api-row）；
     #modes 移到输入框上方（仍在 footer.composer 内，逻辑不变）；v0.5.1 起模式
     改为 context-row 右侧的紧凑下拉 #mode-select，旧 .mode-btn 仅兼容绑定。
   - 保留 v0.3/v0.4 全部功能：两模式、上下文/目标状态、文件列表、流式防闪、
     滚动意图、applyEdit/editResult、mechanical 摘要、平台/模型、state 恢复。
   - 旧模板（v0.4 带 #settings/.control-row 的 HTML）仍可初始化（元素全部容错），
     但设置类交互一律不再发生。

   v0.6（docs/PROTOCOL.md §18）：无感上下文 + UI 精简。
   - 删除平台提示行（协议 / 默认地址 / API Key 状态不再显示）：state 仍接收
     hasKey/keyPreview/baseUrl/leanEnv 等字段，但 Webview 不再渲染；API Key 与
     平台状态只留在 VS Code 设置/命令与错误消息中。
   - 删除上下文开关与上下文摘要：state 不再保存/恢复/发送开关字段，chat 消息也
     不再携带；旧持久化 state 里残留的旧开关字段与 settingsOpen 一律忽略、不报错。
   - 上下文改为自动（由扩展决定）：活动编辑器有选区时只发送选中部分，未选中时
     发送整份内容；Webview 不再参与选区/全量判断，也不重复发送上下文内容。
   - 「上下文 / 目标状态」面板保留（上下文文件下拉 + 目标状态）；面板说明改为
     “发送时自动：选中时只发送选中部分，未选中时发送整份内容”；context 消息仍
     更新 state（selectedFileUri 等），但不再有摘要 UI。
   - 保留 v0.5.1 全部：两模式、模式下拉 #mode-select、底部平台/模型/刷新/打开
     提示词/设置、上下文文件面板、goals、流式防闪/滚动意图、applyEdit/editResult、
     mechanical 摘要、XSS、state 恢复、旧 mode 迁移与 provider 迁移。

   v0.7（docs/PROTOCOL.md §19）：UI 方案 A（Copilot Chat 极简）+ 诊断卡片（E1）。
   - Header：品牌行 + 右侧 #new-session（＋，发 newSession）+ #more-menu（⋯）+
     #more-menu-panel（默认 hidden；11 个 button[data-command]（v0.8 起 12 个），点击发
     {type:'runCommand', command} 并关闭；外部点击 / Escape / 再点 ⋯ 关闭，
     aria-expanded 同步）。#new-session 不再固定在 composer（按 id 绑定，新旧位置都兼容）。
   - Composer：首行 #diag-card（默认 hidden，见下）→ .composer-context-row
     （#context-chip / #selection-chip / spacer / #goals-chip）→ #context-panel
     （浮动 popover，默认 hidden，由 context-chip / goals-chip 切换）→ #input →
     .composer-bottom（#mode-select、#provider-select、#model-select、#refresh-models、
     #stop、#send 圆形 ↑）→ 键盘提示。底部不再有 #open-system-prompt / #open-settings
     （改由 ⋯ 菜单 / VS Code 设置）；旧模板若存在仍兼容绑定。
   - 诊断卡片（解释报错方案 1）：state.diagnostics 来自 context 消息的 diagnostics
     （[{line,column,severity,message}]，1 基）；仅 severity=error（大小写不敏感）时显示，
     取第一条错误：标题「第 N 行 · Lean 报错」、正文 message（CSS 最多 2 行）、
     多错误时 #diag-count 显示「等 N 个错误」。点 #diag-explain 发
     {type:'explainDiagnostic', line, message, column} 并本地 dismissed 隐藏卡片；
     点 #diag-dismiss 同样隐藏；诊断签名（行 / 消息 / 错误数）变化后清除 dismissed
     重新出现；无错误/仅 warning 时隐藏且不请求（v0.9 起解释前会先切到 explain_error 模式）。
   - chips：#context-chip 显示「文件 · 整份文件/已选 N 行 · 自动带入」（未打开文件时
     「未打开文件」，选中上下文文件时文件名后带「（已指定）」）；#selection-chip 显示
     「未选中 / 已选 N 行」（选中时加 selected 高亮 class）；#goals-chip 依据 goals 消息
     显示「⊢ 目标状态 / ⊢ N 个目标 / ⊢ 无目标 / ⊢ 目标状态（错误）」；context-chip /
     goals-chip 点击切换 #context-panel（goals-chip 打开后滚动到目标区）。
   - #context-panel 不再占文档流：新模板已有则不注入；旧模板/稀疏模板缺失时在
     composer 内兜底注入面板与 chips（保持旧模板兼容），内部 id（context-hint /
     context-file / refresh-files / goals-status / goals-content / goals-meta /
     refresh-goals / auto-goals）与全部功能保留。
   - 保留 v0.6 全部能力：自动上下文（payload 仍只有 {type:'chat', text, mode}）、模式下拉、
     平台/模型/刷新、goals、流式防闪/滚动意图、applyEdit/editResult、mechanical 摘要、
     Lean 结果、XSS、state 恢复（旧上下文开关/settingsOpen/旧 mode 迁移）。

   v0.8（docs/PROTOCOL.md §20.3）：第三模式「定理名称查询」（mathlib_lookup）。
   - MODE_LABELS 增加 mathlib_lookup: '定理名称查询'；normalizeMode 接受 mathlib_lookup，
     旧 6 模式与未知值仍回退 fill_mechanical（fix_error → explain_error）。
   - #mode-select 第三项 value="mathlib_lookup"；消息头 / 流式消息头 / 持久化 state 恢复
     均按 MODE_LABELS 显示模式标签；`done` 的 lean.checked=false（lookup 不跑 Lean 校验）
     时正常显示回答，不渲染机械摘要或 Lean 校验框。
   - 空状态新增定理查询示例（data-example + data-mode="mathlib_lookup"）：点击时若
     data-mode 为合法模式则 setMode(dataMode) 同步下拉，再填入输入框；旧示例无 data-mode
     行为不变。
   - ⋯ 菜单兜底项同步新增「查询定理名称…」；旧模板的 #mode-select 若缺第三项会自动补齐。

   v0.9（docs/PROTOCOL.md §21）：诊断解释一致 + 具体报错选择 + 全英文 UI。
   - 诊断解释（§21.1）：点 #diag-explain 时先 setMode('explain_error')（同步 #mode-select、
     state.mode 与 persist），再发 explainDiagnostic；模式下拉 / 消息头 / 实际 prompt
     三者一致；文案统一为“解释这条报错”。
   - 具体报错（§21.2）：#diag-select 列出全部 error（仅 error 数量 > 1 时显示）；选项
     「第 N 行 · message 首行截断」；state.diagSelectedIndex（默认 0）决定 #diag-title /
     #diag-message / #diag-explain 的当前错误；切换只更新卡片，不发送、不 dismiss；
     发送的 explainDiagnostic 为选中那条；dismiss 签名基于全部 error 集合，集合变化
     后卡片重新出现；warning 不显示、不入选项。
   - 语言（§21.3）：state.language（zh-CN 默认 / en）+ 本地 I18N 字典 + t(key, vars) +
     applyLanguage()；⋯ 菜单语言区 [data-set-language] 发 setLanguage 并关闭菜单；
     菜单 12 项优先 state.menuLabels，模式标签优先 state.modeLabels，否则本地双语；
     静态节点、chips、诊断卡片、goals/context、消息头/按钮/机械摘要/Lean 校验、
     toast、空状态与示例全部随语言切换；已渲染正文不改写，新消息用新语言；
     document.documentElement.lang 同步；旧 state 无 language 按 zh-CN。
   - 保留 v0.8 全部：UI A、runCommand 菜单、chips / 浮动 context 面板、goals、
     自动上下文、流式防闪 / 滚动、apply/mechanical、lookup、XSS、旧模板 / 旧 state。

   v0.2 / v0.2.1 保留（§13 / §14）：
   - 用 JS 动态注入「上下文 / 目标状态」面板（不改扩展 HTML 模板）；
   - 处理扩展 → Webview 消息：files / goals / editResult
     （state / start / stream / status / done / error / leanResult / log / context 保留）；
   - 发出 Webview → 扩展消息：selectContextFile / refreshFiles / refreshGoals /
     setAutoGoals / applyEdit（ready / chat / cancel / insert / copy / … 保留）；
   - 代码块按钮「应用修改 / 插入 / 复制」，「应用修改」发 applyEdit {code, messageId}；
   - 流式渲染不闪（§13.10）：start 只建一次节点，stream 只往唯一 live 文本节点
     appendData，不重建 innerHTML、不逐帧 renderMessages；status 只更新子元素；
     done / error 才做一次完整 Markdown 渲染并 persist；
   - 滚动修复（§13.10 / §14.1）：用户意图优先，wheel / touch 上滚立即停止跟随并取消
     尚未执行的回底 rAF；贴底阈值 AT_BOTTOM_PX = 8px；scroll 监听只同步状态；
     done / error 前保存 wasStick，只有本来就在底部才回底。

   本文件末尾导出纯函数（escapeHtml / renderMarkdown / formatSeconds / shortPath /
   MODE_LABELS / DEFAULT_MODE / normalizeMode / mechanicalText / stripLeanFence /
   basename；平台：DEFAULT_PROVIDER / FALLBACK_PROVIDERS / normalizeProviderId /
   normalizeModelList / normalizeProviders / findProvider），方便用 Node 做单测；
   浏览器环境才初始化 DOM。
   ========================================================================== */

(function () {
  'use strict';

  // =========================================================================
  // 纯函数：安全转义 + 简易 Markdown
  // =========================================================================

  const HTML_ESCAPES = {
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
    "'": '&#39;',
  };

  /** HTML 转义（所有模型输出/用户输入进入 DOM 前必须经过这里）。 */
  function escapeHtml(text) {
    return String(text === null || text === undefined ? '' : text).replace(/[&<>"']/g, (ch) => HTML_ESCAPES[ch]);
  }

   /** 代码块内容缓存：按钮通过 data-code-id 取回原文（避免把大段代码塞进 DOM 属性）。 */
  let codeIdCounter = 0;
  const codeStore = new Map();

  function renderCodeBlock(code, lang) {
    const id = `code-${++codeIdCounter}`;
    codeStore.set(id, code);
    // 防御：Map 无限增长的话只保留最近 300 块
    if (codeStore.size > 300) {
      const firstKey = codeStore.keys().next().value;
      codeStore.delete(firstKey);
    }
    const label = escapeHtml(lang || 'lean');
    // v0.2：按钮顺序「应用修改 / 插入 / 复制」；应用修改是主按钮，由扩展弹确认框。
    return (
      `<div class="code-block">` +
      `<div class="code-head"><span class="code-lang">${label}</span>` +
      `<span class="code-actions">` +
      `<button type="button" class="code-btn code-btn-primary" data-action="apply" data-code-id="${id}" title="${escapeHtml(t('code.applyTitle'))}">${escapeHtml(t('code.apply'))}</button>` +
      `<button type="button" class="code-btn" data-action="insert" data-code-id="${id}" title="${escapeHtml(t('code.insertTitle'))}">${escapeHtml(t('code.insert'))}</button>` +
      `<button type="button" class="code-btn" data-action="copy" data-code-id="${id}" title="${escapeHtml(t('code.copyTitle'))}">${escapeHtml(t('code.copy'))}</button>` +
      `</span></div>` +
      `<pre class="code-pre"><code>${escapeHtml(code)}</code></pre>` +
      `</div>`
    );
  }

  /**
   * 行内元素渲染。
   * @param {string} escapedText 已转义的文本
   */
  function renderInline(escapedText) {
    const parts = String(escapedText).split(/(`[^`]*`)/g);
    return parts
      .map((part) => {
        if (part.length >= 2 && part.charAt(0) === '`' && part.charAt(part.length - 1) === '`') {
          return `<code class="inline-code">${part.slice(1, -1)}</code>`;
        }
        return part
          .replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>')
          .replace(/(^|[^*])\*([^*\n]+)\*/g, '$1<em>$2</em>')
          .replace(
            /\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/g,
            '<a href="$2" target="_blank" rel="noreferrer noopener">$1</a>'
          );
      })
      .join('');
  }

  /**
   * 简易安全 Markdown → HTML 字符串。
   * 支持：标题、无序/有序列表、粗体、斜体、行内代码、``` 代码块、引用、段落。
   * 不支持原始 HTML：所有文本先转义。
   */
  function renderMarkdown(source) {
    const text = String(source === null || source === undefined ? '' : source).replace(/\r\n/g, '\n');
    const lines = text.split('\n');
    const html = [];
    let index = 0;
    let listType = null; // 'ul' | 'ol' | null
    let paragraph = [];

    const flushParagraph = () => {
      if (!paragraph.length) return;
      const pieces = paragraph.map((line) => renderInline(escapeHtml(line)));
      html.push(`<p>${pieces.join('<br>')}</p>`);
      paragraph = [];
    };
    const closeList = () => {
      if (!listType) return;
      html.push(`</${listType}>`);
      listType = null;
    };

    while (index < lines.length) {
      const line = lines[index];
      const fence = line.match(/^\s*```\s*([\w+-]*)\s*$/);
      if (fence) {
        flushParagraph();
        closeList();
        const lang = (fence[1] || '').toLowerCase();
        const codeLines = [];
        index += 1;
        while (index < lines.length && !/^\s*```\s*$/.test(lines[index])) {
          codeLines.push(lines[index]);
          index += 1;
        }
        if (index < lines.length) index += 1; // 跳过结束围栏
        html.push(renderCodeBlock(codeLines.join('\n'), lang));
        continue;
      }
      if (!line.trim()) {
        flushParagraph();
        closeList();
        index += 1;
        continue;
      }
      const heading = line.match(/^(#{1,6})\s+(.*)$/);
      if (heading) {
        flushParagraph();
        closeList();
        const level = Math.min(6, heading[1].length);
        html.push(`<h${level} class="md-h">${renderInline(escapeHtml(heading[2].trim()))}</h${level}>`);
        index += 1;
        continue;
      }
      const unordered = line.match(/^\s*[-*+]\s+(.*)$/);
      const ordered = line.match(/^\s*\d+[.)]\s+(.*)$/);
      if (unordered || ordered) {
        flushParagraph();
        const wanted = unordered ? 'ul' : 'ol';
        if (listType !== wanted) {
          closeList();
          html.push(`<${wanted} class="md-list">`);
          listType = wanted;
        }
        const itemText = (unordered || ordered)[1];
        html.push(`<li>${renderInline(escapeHtml(itemText))}</li>`);
        index += 1;
        continue;
      }
      const quote = line.match(/^\s*>\s?(.*)$/);
      if (quote) {
        flushParagraph();
        closeList();
        html.push(`<blockquote class="md-quote">${renderInline(escapeHtml(quote[1]))}</blockquote>`);
        index += 1;
        continue;
      }
      closeList();
      paragraph.push(line);
      index += 1;
    }
    flushParagraph();
    closeList();
    return html.join('');
  }

  /** 去掉 Lean LSP rendered 最外层的 ```lean … ``` 围栏，得到纯文本目标。 */
  function stripLeanFence(text) {
    const source = String(text === null || text === undefined ? '' : text);
    const matched = source.match(/^\s*```(?:lean|lean4)?\s*\r?\n([\s\S]*?)\r?\n?\s*```\s*$/);
    if (!matched) return source.trim();
    return matched[1].replace(/\s+$/, '');
  }

  /** 取路径最后一段（用于显示 Lean 环境目录名）；兼容 Windows 分隔符。 */
  function basename(fullPath) {
    const text = String(fullPath === null || fullPath === undefined ? '' : fullPath);
    const parts = text.split(/[\\/]/).filter(Boolean);
    return parts.length ? parts[parts.length - 1] : text;
  }

  // =========================================================================
  // 常量 / 状态
  // =========================================================================

  // ---- v0.9（§21.3）：语言与 i18n ----

  /** 默认语言：旧 state 无 language 时按 zh-CN。 */
  const DEFAULT_LANGUAGE = 'zh-CN';
  const SUPPORTED_LANGUAGES = ['zh-CN', 'en'];

  /**
   * 语言归一化：'en' / 'en-US' / 'english' 等 → 'en'；其余（含旧 state 缺失值）→ 'zh-CN'。
   * 与扩展 normalizeLanguage 的语义保持一致。
   */
  function normalizeLanguage(value) {
    const raw = typeof value === 'string' ? value.trim().toLowerCase() : '';
    if (raw === 'en' || raw === 'en-us' || raw === 'en-gb' || raw === 'english') return 'en';
    return 'zh-CN';
  }

  /**
   * v0.9：全部可见 UI 文案（zh-CN / en）。已渲染的消息正文不翻译（属于对话内容），
   * 但消息头、代码块按钮、机械摘要、Lean 校验框等 UI 都由这里渲染。
   * 占位符用 {name}，由 t(key, vars) 替换。
   */
  const I18N = {
    'zh-CN': {
      'app.title': 'Lean 证明助手',
      'brand.title': 'Lean 证明助手',
      'brand.versionTitle': '扩展版本',
      'header.newSession': '新建会话',
      'header.more': '更多操作',
      'menu.setApiKey': '设置 API Key…',
      'menu.clearApiKey': '清除 API Key',
      'menu.codexLogin': '登录 Codex（订阅）…',
      'menu.codexStatus': '查看 Codex 登录状态',
      'menu.openSettings': '打开 VS Code 设置',
      'menu.openSystemPrompt': '打开系统提示词',
      'menu.openPromptFiles': '选择提示词文件…',
      'menu.selectContextFile': '选择上下文文件…',
      'menu.lookupTheorem': '查询定理名称…',
      'menu.checkFile': '用 Lean 校验当前文件',
      'menu.restartBackend': '重启后端',
      'menu.showOutput': '查看后端日志',
      'empty.title': '你好，我是 Lean 证明助手',
      'empty.text': '直接提问，或粘贴 Lean 报错；解释与补全会结合当前 Lean 文件（以及目标状态）；也可以描述一个数学事实，查询 Mathlib 定理名称。',
      'empty.note': '上下文自动附带：选中时只发送选中部分，未选中时发送整份内容（含 Lean 诊断与目标状态）。API Key、平台与提示词可在 VS Code 设置或右上角 ⋯ 菜单中配置；Codex（ChatGPT 订阅）无需 Key，登录请用菜单「登录 Codex（订阅）」。',
      'empty.example1': '补全第 61–79 行的机械步骤',
      'empty.example1Prompt': '请补全当前 Lean 文件第 61–79 行里的机械步骤；非机械的洞保留 sorry 并说明原因。',
      'empty.example2': '解释「x > 0 却用 exact hx 证 x ≥ 0」的报错',
      'empty.example2Prompt': '我的证明里 x > 0，却用 exact hx 去证 x ≥ 0 报错了，请解释原因并给出修改建议。',
      'empty.example3': '解释当前文件的类型不匹配报错',
      'empty.example3Prompt': '当前文件里有类型不匹配的 Lean 报错，请指出是缺了哪个条件、还是条件顺序错了，并给出修改。',
      'empty.example4': '查询「两个偶数之和是偶数」的定理名称',
      'empty.example4Prompt': '两个偶数之和是偶数，应该用哪个 Mathlib 定理？',
      'diag.titleLine': '第 {line} 行 · Lean 报错',
      'diag.title': 'Lean 报错',
      'diag.optionLine': '第 {line} 行',
      'diag.optionNoLine': '（未知行）',
      'diag.explain': '解释',
      'diag.explainTitleLine': '解释第 {line} 行的这条 Lean 报错',
      'diag.explainTitle': '解释这条 Lean 报错',
      'diag.dismissTitle': '暂不解释（诊断变化后会再次出现）',
      'diag.dismissAria': '关闭诊断卡片',
      'diag.selectAria': '选择要解释的报错',
      'diag.count': '共 {n} 个报错',
      'composer.diagHint': '点诊断卡片才会请求解释 · 自动切到解释报错模式',
      'composer.keyboardHint': 'Enter 发送 · Shift+Enter 换行',
      'composer.send': '发送',
      'composer.sendEnter': '发送（Enter）',
      'composer.generating': '正在生成…',
      'composer.generatingAria': '正在生成',
      'composer.generatingShort': '生成中…',
      'composer.stop': '停止',
      'composer.stoppingStatus': '正在停止…',
      'composer.placeholder': '问点什么，或粘贴 Lean 报错…',
      'composer.inputAria': '输入框',
      'composer.modeTitle': '选择功能模式',
      'composer.modeLabel': '模式',
      'composer.modeAria': '功能模式',
      'chips.contextFallback': '上下文',
      'chips.selectionFallback': '未选中',
      'chips.goalsFallback': '⊢ 目标状态',
      'chips.notSelected': '未选中',
      'chips.selectedN': '已选 {n} 行',
      'chips.selected': '已选',
      'chips.noFile': '未打开文件',
      'chips.wholeFile': '整份文件',
      'chips.auto': '自动带入',
      'chips.chosen': '（已指定）',
      'chips.goalsIdle': '⊢ 目标状态',
      'chips.goalsN': '⊢ {n} 个目标',
      'chips.goalsEmpty': '⊢ 无目标',
      'chips.goalsError': '⊢ 目标状态（错误）',
      'chips.selectionTitleNone': '当前未选中：发送时自动带入整份文件',
      'chips.selectionTitleN': '当前选区：已选 {n} 行（发送时只带入选中部分）',
      'chips.selectionTitleSome': '当前有选区（发送时只带入选中部分）',
      'chips.contextTitle': '上下文：{text}（点击展开上下文 / 目标面板）',
      'chips.goalsTitleIdle': 'Lean LSP 目标状态（点击展开目标面板）',
      'chips.goalsTitleError': '获取目标状态失败（点击展开目标面板查看详情/重试）',
      'chips.goalsTitleLoading': '正在获取目标状态…（点击展开目标面板）',
      'chips.goalsTitleN': 'Lean 目标：{n} 个（点击展开目标面板）',
      'chips.goalsTitleEmpty': '当前没有目标（点击展开目标面板）',
      'context.panelAria': '上下文与目标状态',
      'context.hint': '选中时只发送选中部分，未选中时发送整份内容（自动附带）',
      'context.followActive': '跟随活动编辑器',
      'context.activeSuffix': '（活动）',
      'context.fileTitle': '聊天上下文文件：跟随活动编辑器，或指定某个打开的 Lean 文件；选中时只发送选中部分，未选中时发送整份内容（自动附带）',
      'context.fileAria': '上下文文件',
      'context.refreshFiles': '刷新 Lean 文件列表',
      'goals.title': '目标状态',
      'goals.notQueried': '未查询',
      'goals.lspTitle': 'Lean LSP 目标状态',
      'goals.refreshTitle': '手动刷新目标状态',
      'goals.autoTitle': '光标移动时自动刷新目标状态（关闭后只能手动刷新）',
      'goals.autoAria': '自动刷新目标状态',
      'goals.autoLabel': '自动',
      'goals.initialHint': '把光标移到 Lean 文件的目标处，稍候会显示当前目标。',
      'goals.loadingHint': '正在启动 Lean LSP（首次加载 Mathlib，可能需要十几秒）…',
      'goals.noFileHint': '未打开 Lean 文件：打开 .lean 文件后会自动显示当前目标。',
      'goals.errorFallback': '暂未获取到目标状态（Lean LSP 可能仍在处理，可点击重试）',
      'goals.retry': '重试',
      'goals.noGoalsHint': '当前没有目标（光标可能在证明之外）',
      'goals.statusLoading': '正在获取目标状态…',
      'goals.statusNoFile': '未打开 Lean 文件',
      'goals.statusN': '已获取 {n} 个目标',
      'goals.statusNoGoals': '当前没有目标',
      'goals.statusError': '获取目标失败',
      'goals.elapsed': '耗时 {time}',
      'models.loading': '正在加载模型…',
      'models.notInListSuffix': '（不在列表中）',
      'models.chooseTitle': '选择模型',
      'models.chooseAria': '模型',
      'models.refresh': '刷新模型列表',
      'provider.chooseTitle': '选择 API 平台（当前：{label}）',
      'provider.chooseTitlePlain': '选择 API 平台',
      'provider.aria': 'API 平台',
      'provider.unknownSuffix': '（未知平台）',
      'backend.connectedVersion': '后端已连接 · v{version}',
      'backend.connected': '后端已连接',
      'backend.disconnected': '后端未连接（打开面板或首次对话时自动启动）',
      'backend.title': '后端状态：{text}',
      'role.user': '我',
      'role.assistant': '助手',
      'role.system': '系统',
      'msg.commandTriggered': '命令触发',
      'msg.elapsed': '用时 {time}',
      'msg.cancelled': '已停止生成（保留已生成内容）',
      'msg.thinking': '助手正在思考…',
      'msg.unknownError': '未知错误',
      'code.apply': '应用修改',
      'code.applyTitle': '按最小 diff 修改已有 Lean 文件（应用前会弹确认框，可用 Ctrl+Z 撤销）',
      'code.insert': '插入',
      'code.insertTitle': '插入到当前编辑器（有选区时替换选区）',
      'code.copy': '复制',
      'code.copyTitle': '复制代码',
      'mechanical.prefix': '机械步骤：',
      'mechanical.sep': '；',
      'mechanical.filled': '已补 {n} 处',
      'mechanical.reverted': '{n} 处不属于机械步骤已保留 sorry',
      'mechanical.fallback': '已回退原文件',
      'mechanical.none': '未补全任何 sorry',
      'mechanical.attempts': '共 {n} 次编译尝试',
      'lean.passed': '✓ Lean 校验通过',
      'lean.failed': '✗ Lean 校验未通过',
      'lean.notChecked': 'Lean 未校验',
      'lean.errors': '{n} 条错误',
      'lean.warnings': '{n} 条警告',
      'edit.applied': '已应用修改',
      'edit.notApplied': '未应用修改',
      'edit.undoHint': '（可用 Ctrl+Z 撤销）',
      'toast.stopping': '正在停止生成…',
      'toast.newSession': '已新建会话',
      'toast.providerSwitching': '已切换到 {label}，正在加载模型…',
      'toast.modelSwitched': '已切换模型：{model}',
      'toast.refreshingModels': '正在刷新模型列表…',
      'toast.refreshingFiles': '正在刷新 Lean 文件列表…',
      'toast.refreshingGoals': '正在刷新目标状态…',
      'toast.retryingGoals': '正在重试获取目标状态…',
      'toast.copyRequested': '已请求复制到剪贴板',
      'toast.applyingEdit': '正在计算最小修改，稍后会弹出确认框…',
    },
    en: {
      'app.title': 'Lean Proof Assistant',
      'brand.title': 'Lean Proof Assistant',
      'brand.versionTitle': 'Extension version',
      'header.newSession': 'New session',
      'header.more': 'More actions',
      'menu.setApiKey': 'Set API Key…',
      'menu.clearApiKey': 'Clear API Key',
      'menu.codexLogin': 'Sign in to Codex (Subscription)…',
      'menu.codexStatus': 'Check Codex Sign-in Status',
      'menu.openSettings': 'Open VS Code Settings',
      'menu.openSystemPrompt': 'Open System Prompt',
      'menu.openPromptFiles': 'Open Prompt Files…',
      'menu.selectContextFile': 'Select Context File…',
      'menu.lookupTheorem': 'Look Up Theorem Names…',
      'menu.checkFile': 'Check Current File with Lean',
      'menu.restartBackend': 'Restart Backend',
      'menu.showOutput': 'View Backend Log',
      'empty.title': "Hi, I'm Lean Proof Assistant",
      'empty.text': 'Ask a question or paste a Lean error; explanations and completions use the current Lean file (and goal state). You can also describe a mathematical fact to look up Mathlib theorem names.',
      'empty.note': 'Context is attached automatically: only the selection is sent when text is selected, otherwise the whole file is sent (including Lean diagnostics and goal state). Configure API keys, providers, and prompts in VS Code Settings or from the ⋯ menu. Codex (ChatGPT subscription) needs no API key—sign in via “Sign in to Codex (Subscription)” in the menu.',
      'empty.example1': 'Fill the mechanical steps on lines 61–79',
      'empty.example1Prompt': 'Please fill in the mechanical steps in lines 61–79 of the current Lean file; keep non-mechanical holes as sorry and explain why.',
      'empty.example2': 'Explain the error for “x > 0 but exact hx proves x ≥ 0”',
      'empty.example2Prompt': 'In my proof, x > 0 but proving x ≥ 0 with exact hx fails. Please explain why and suggest a fix.',
      'empty.example3': 'Explain the type mismatch error in the current file',
      'empty.example3Prompt': 'The current Lean file has a type mismatch error. Please point out which condition is missing or in the wrong order, and suggest a fix.',
      'empty.example4': 'Look up the theorem for “the sum of two even numbers is even”',
      'empty.example4Prompt': 'Which Mathlib theorem states that the sum of two even numbers is even?',
      'diag.titleLine': 'Line {line} · Lean error',
      'diag.title': 'Lean error',
      'diag.optionLine': 'Line {line}',
      'diag.optionNoLine': '(unknown line)',
      'diag.explain': 'Explain',
      'diag.explainTitleLine': 'Explain this Lean error on line {line}',
      'diag.explainTitle': 'Explain this Lean error',
      'diag.dismissTitle': 'Dismiss for now (reappears when diagnostics change)',
      'diag.dismissAria': 'Dismiss diagnostic card',
      'diag.selectAria': 'Select an error to explain',
      'diag.count': '{n} errors',
      'composer.diagHint': 'Explanations are requested only when you click the diagnostic card · switches to Explain mode',
      'composer.keyboardHint': 'Enter to send · Shift+Enter for a new line',
      'composer.send': 'Send',
      'composer.sendEnter': 'Send (Enter)',
      'composer.generating': 'Generating…',
      'composer.generatingAria': 'Generating',
      'composer.generatingShort': 'Generating…',
      'composer.stop': 'Stop',
      'composer.stoppingStatus': 'Stopping…',
      'composer.placeholder': 'Ask something, or paste a Lean error…',
      'composer.inputAria': 'Message input',
      'composer.modeTitle': 'Choose a mode',
      'composer.modeLabel': 'Mode',
      'composer.modeAria': 'Mode',
      'chips.contextFallback': 'Context',
      'chips.selectionFallback': 'Not selected',
      'chips.goalsFallback': '⊢ Goals',
      'chips.notSelected': 'Not selected',
      'chips.selectedN': '{n} lines selected',
      'chips.selected': 'Selected',
      'chips.noFile': 'No file open',
      'chips.wholeFile': 'Whole file',
      'chips.auto': 'Auto',
      'chips.chosen': ' (chosen)',
      'chips.goalsIdle': '⊢ Goals',
      'chips.goalsN': '⊢ {n} goals',
      'chips.goalsEmpty': '⊢ No goals',
      'chips.goalsError': '⊢ Goals (error)',
      'chips.selectionTitleNone': 'Nothing selected: the whole file will be attached automatically',
      'chips.selectionTitleN': 'Current selection: {n} lines (only the selection is sent)',
      'chips.selectionTitleSome': 'Text selected (only the selection is sent)',
      'chips.contextTitle': 'Context: {text} (click to open Context / Goals)',
      'chips.goalsTitleIdle': 'Lean LSP goal state (click to open Goals)',
      'chips.goalsTitleError': 'Failed to get goals (click to open Goals for details / retry)',
      'chips.goalsTitleLoading': 'Loading goals… (click to open Goals)',
      'chips.goalsTitleN': 'Lean goals: {n} (click to open Goals)',
      'chips.goalsTitleEmpty': 'No goals right now (click to open Goals)',
      'context.panelAria': 'Context & goals',
      'context.hint': 'Only the selection is sent when text is selected; otherwise the whole file is sent (automatic)',
      'context.followActive': 'Follow active editor',
      'context.activeSuffix': ' (active)',
      'context.fileTitle': 'Chat context file: follow the active editor or choose an open Lean file; only the selection is sent when text is selected, otherwise the whole file is sent (automatic)',
      'context.fileAria': 'Context file',
      'context.refreshFiles': 'Refresh Lean file list',
      'goals.title': 'Goals',
      'goals.notQueried': 'Not checked',
      'goals.lspTitle': 'Lean LSP goal state',
      'goals.refreshTitle': 'Refresh goals manually',
      'goals.autoTitle': 'Automatically refresh goals when the cursor moves (turn off to refresh manually only)',
      'goals.autoAria': 'Auto-refresh goals',
      'goals.autoLabel': 'Auto',
      'goals.initialHint': 'Move the cursor to a goal in a Lean file; the current goal will appear shortly.',
      'goals.loadingHint': 'Starting Lean LSP (loading Mathlib for the first time may take ten-plus seconds)…',
      'goals.noFileHint': 'No Lean file open: open a .lean file to show the current goal automatically.',
      'goals.errorFallback': 'Goal state is not available yet (Lean LSP may still be processing; click Retry)',
      'goals.retry': 'Retry',
      'goals.noGoalsHint': 'No goals right now (the cursor may be outside a proof)',
      'goals.statusLoading': 'Loading goals…',
      'goals.statusNoFile': 'No Lean file open',
      'goals.statusN': '{n} goals loaded',
      'goals.statusNoGoals': 'No goals right now',
      'goals.statusError': 'Failed to get goals',
      'goals.elapsed': 'Elapsed {time}',
      'models.loading': 'Loading models…',
      'models.notInListSuffix': ' (not in list)',
      'models.chooseTitle': 'Choose a model',
      'models.chooseAria': 'Model',
      'models.refresh': 'Refresh model list',
      'provider.chooseTitle': 'Choose API provider (current: {label})',
      'provider.chooseTitlePlain': 'Choose API provider',
      'provider.aria': 'API provider',
      'provider.unknownSuffix': ' (unknown provider)',
      'backend.connectedVersion': 'Backend connected · v{version}',
      'backend.connected': 'Backend connected',
      'backend.disconnected': 'Backend not connected (starts automatically when the panel opens or on first chat)',
      'backend.title': 'Backend status: {text}',
      'role.user': 'You',
      'role.assistant': 'Assistant',
      'role.system': 'System',
      'msg.commandTriggered': 'Command',
      'msg.elapsed': 'Elapsed {time}',
      'msg.cancelled': 'Generation stopped (partial output kept)',
      'msg.thinking': 'Assistant is thinking…',
      'msg.unknownError': 'Unknown error',
      'code.apply': 'Apply edit',
      'code.applyTitle': 'Apply a minimal diff to the current Lean file (asks for confirmation; Ctrl+Z to undo)',
      'code.insert': 'Insert',
      'code.insertTitle': 'Insert into the current editor (replaces the selection if any)',
      'code.copy': 'Copy',
      'code.copyTitle': 'Copy code',
      'mechanical.prefix': 'Mechanical steps: ',
      'mechanical.sep': '; ',
      'mechanical.filled': 'filled {n}',
      'mechanical.reverted': '{n} non-mechanical kept as sorry',
      'mechanical.fallback': 'reverted to the original file',
      'mechanical.none': 'nothing filled',
      'mechanical.attempts': '{n} compile attempt(s)',
      'lean.passed': '✓ Lean check passed',
      'lean.failed': '✗ Lean check failed',
      'lean.notChecked': 'Lean not checked',
      'lean.errors': '{n} error(s)',
      'lean.warnings': '{n} warning(s)',
      'edit.applied': 'Edit applied',
      'edit.notApplied': 'Edit not applied',
      'edit.undoHint': ' (Ctrl+Z to undo)',
      'toast.stopping': 'Stopping generation…',
      'toast.newSession': 'New session started',
      'toast.providerSwitching': 'Switched to {label}, loading models…',
      'toast.modelSwitched': 'Model switched: {model}',
      'toast.refreshingModels': 'Refreshing model list…',
      'toast.refreshingFiles': 'Refreshing Lean file list…',
      'toast.refreshingGoals': 'Refreshing goals…',
      'toast.retryingGoals': 'Retrying goals…',
      'toast.copyRequested': 'Copy to clipboard requested',
      'toast.applyingEdit': 'Computing the minimal edit; a confirmation dialog will appear…',
    },
  };

  /**
   * 取当前语言（或指定语言）的翻译。
   * @param {string} key I18N 键
   * @param {object} [vars] 占位符变量（{line}/{n}/{text}/...）
   * @param {string} [lang] 指定语言（缺省用 state.language；用于纯函数单测）
   */
  function t(key, vars, lang) {
    const language = normalizeLanguage(lang === undefined ? state.language : lang);
    const table = I18N[language] || I18N[DEFAULT_LANGUAGE];
    let text = Object.prototype.hasOwnProperty.call(table, key) ? table[key] : key;
    if (vars && typeof vars === 'object') {
      text = String(text).replace(/\{(\w+)\}/g, (match, name) =>
        Object.prototype.hasOwnProperty.call(vars, name) ? String(vars[name]) : match
      );
    }
    return text;
  }

  /**
   * v0.3：两个功能（PROTOCOL §15.1）；v0.8（§20.3）新增第三模式 mathlib_lookup。
   * 旧模式 id（nl2lean / outline / dirty_work / hint / fix_error / explain）不再作为可选模式，
   * 仅在 normalizeMode 里识别旧持久化值做迁移。
   */
  const MODE_IDS = ['fill_mechanical', 'explain_error', 'mathlib_lookup'];

  const MODE_LABELS_BY_LANG = {
    'zh-CN': {
      fill_mechanical: '补充机械步骤',
      explain_error: '解释 Lean 报错',
      mathlib_lookup: '定理名称查询',
    },
    en: {
      fill_mechanical: 'Fill Mechanical Steps',
      explain_error: 'Explain Lean Error',
      mathlib_lookup: 'Look Up Theorems',
    },
  };

  /** 中文模式标签（v0.8 兼容导出；当前语言的标签用 modeLabel / modeLabelFor）。 */
  const MODE_LABELS = MODE_LABELS_BY_LANG['zh-CN'];

  /** 默认功能：补充机械步骤。 */
  const DEFAULT_MODE = 'fill_mechanical';

  /** 指定语言的本地模式标签（不读取 state；纯函数）。 */
  function modeLabelFor(mode, lang) {
    const table = MODE_LABELS_BY_LANG[normalizeLanguage(lang)] || MODE_LABELS_BY_LANG[DEFAULT_LANGUAGE];
    return table[mode] || '';
  }

  /**
   * 当前语言的模式标签：state.modeLabels 优先（仅当其语言与当前语言一致），
   * 否则回退本地 MODE_LABELS_BY_LANG。
   */
  function modeLabel(mode) {
    const host = state.modeLabels;
    if (
      host &&
      typeof host === 'object' &&
      state.modeLabelsLang === state.language &&
      typeof host[mode] === 'string' &&
      host[mode].trim()
    ) {
      return host[mode];
    }
    return modeLabelFor(mode, state.language);
  }

  /**
   * 旧持久化 state 的 mode 迁移到 v0.3 的两个功能（PROTOCOL §15.5）：
   * 旧 fix_error（修 Lean 报错）→ explain_error；其余旧模式 / 缺失 / 非法值 → fill_mechanical。
   * v0.8（§20.3）：mathlib_lookup 原样接受（第三模式）。
   */
  function normalizeMode(value) {
    const mode = typeof value === 'string' ? value.trim() : '';
    if (mode === 'mathlib_lookup') return 'mathlib_lookup';
    if (mode === 'explain_error' || mode === 'fix_error') return 'explain_error';
    return DEFAULT_MODE;
  }

  // =========================================================================
  // v0.4：平台（provider）与模型（PROTOCOL §16）
  // =========================================================================

  /** 默认平台：旧 state 没有 provider 时使用（§16.4）。 */
  const DEFAULT_PROVIDER = 'deepseek';

  /**
   * 平台注册表兜底：state.providers 缺失 / 为空时只显示默认 DeepSeek，
   * 保证旧扩展（v0.3）或网页刚加载、state 尚未到达时界面也能用。
   * 字段与 §16.4 的 state.providers 一致（camelCase）。
   */
  const FALLBACK_PROVIDERS = [
    {
      id: 'deepseek',
      label: 'DeepSeek',
      protocol: 'openai',
      defaultBaseUrl: 'https://api.deepseek.com',
      requiresBaseUrl: false,
      models: [
        { id: 'deepseek-flash', name: 'deepseek-flash' },
        { id: 'deepseek-v4-pro', name: 'deepseek-v4-pro' },
      ],
    },
  ];

  /** 平台 id 归一化：非空字符串原样保留，缺失/非法回退 deepseek。 */
  function normalizeProviderId(value) {
    if (typeof value === 'string' && value.trim()) return value.trim();
    return DEFAULT_PROVIDER;
  }

  /** 模型列表归一化：接受 ["id"] 或 [{id,name}]，去空、去重。 */
  function normalizeModelList(value) {
    const list = Array.isArray(value) ? value : [];
    const models = [];
    const seen = new Set();
    for (const item of list) {
      let id = '';
      let name = '';
      if (typeof item === 'string') {
        id = item.trim();
        name = id;
      } else if (item && typeof item === 'object') {
        id = typeof item.id === 'string' ? item.id.trim() : '';
        name = typeof item.name === 'string' ? item.name.trim() : '';
        if (!id && name) id = name;
      }
      if (!id || seen.has(id)) continue;
      seen.add(id);
      models.push({ id, name: name || id });
    }
    return models;
  }

  /** 单个平台条目归一化（兼容后端下发的 snake_case 字段）。 */
  function normalizeProviderEntry(raw) {
    if (!raw || typeof raw !== 'object') return null;
    const id = typeof raw.id === 'string' ? raw.id.trim() : '';
    if (!id) return null;
    let defaultBaseUrl = '';
    if (typeof raw.defaultBaseUrl === 'string') defaultBaseUrl = raw.defaultBaseUrl;
    else if (typeof raw.default_base_url === 'string') defaultBaseUrl = raw.default_base_url;
    let requiresBaseUrl = false;
    if (typeof raw.requiresBaseUrl === 'boolean') requiresBaseUrl = raw.requiresBaseUrl;
    else if (typeof raw.requires_base_url === 'boolean') requiresBaseUrl = raw.requires_base_url;
    const protocol =
      typeof raw.protocol === 'string' && raw.protocol.trim() ? raw.protocol.trim() : 'openai';
    return {
      id,
      label: typeof raw.label === 'string' && raw.label.trim() ? raw.label.trim() : id,
      protocol,
      defaultBaseUrl: String(defaultBaseUrl || '').trim(),
      requiresBaseUrl,
      models: normalizeModelList(raw.models),
    };
  }

  /** 平台注册表归一化；缺失/为空时回退默认 DeepSeek（下拉永远有默认项）。 */
  function normalizeProviders(value) {
    const list = Array.isArray(value) ? value : [];
    const providers = [];
    const seen = new Set();
    for (const raw of list) {
      const entry = normalizeProviderEntry(raw);
      if (entry && !seen.has(entry.id)) {
        seen.add(entry.id);
        providers.push(entry);
      }
    }
    if (providers.length) return providers;
    // 深拷贝兜底，避免调用方改到常量
    return FALLBACK_PROVIDERS.map((provider) => ({
      ...provider,
      models: provider.models.map((model) => ({ ...model })),
    }));
  }

  /** 按 id 找平台；找不到时给一个可用的占位对象（保留 id，界面不崩）。 */
  function findProvider(providers, id) {
    const list = Array.isArray(providers) && providers.length ? providers : FALLBACK_PROVIDERS;
    const wanted = id || DEFAULT_PROVIDER;
    for (const provider of list) {
      if (provider && provider.id === wanted) return provider;
    }
    if (wanted === DEFAULT_PROVIDER) return FALLBACK_PROVIDERS[0];
    return {
      id: wanted,
      label: wanted,
      protocol: 'openai',
      defaultBaseUrl: '',
      requiresBaseUrl: false,
      models: [],
    };
  }

  // =========================================================================
  // v0.7：诊断卡片 / chips 的纯函数（PROTOCOL §19.1 / §19.2）
  // =========================================================================

  /**
   * 归一化 context 消息里的 diagnostics（§19.2）：
   * [{line, column, severity, message}]，line/column 1 基；severity 统一小写。
   * 非数组 / 非法条目一律忽略，不抛异常。
   */
  function normalizeDiagnostics(value) {
    const list = Array.isArray(value) ? value : [];
    const out = [];
    for (const raw of list) {
      if (!raw || typeof raw !== 'object') continue;
      const lineNum = Number(raw.line);
      const colNum = Number(raw.column);
      out.push({
        line: Number.isFinite(lineNum) && lineNum > 0 ? Math.round(lineNum) : 0,
        column: Number.isFinite(colNum) && colNum > 0 ? Math.round(colNum) : 0,
        severity: typeof raw.severity === 'string' ? raw.severity.trim().toLowerCase() : '',
        message: raw.message === null || raw.message === undefined ? '' : String(raw.message),
      });
    }
    return out;
  }

  /** 仅返回 severity=error（大小写不敏感）的诊断；warning/info/hint 一律不显示（§19.2）。 */
  function errorDiagnostics(value) {
    return normalizeDiagnostics(value).filter((item) => item.severity === 'error');
  }

  /**
   * v0.9（§21.2）：单条错误的稳定标识（line + column + message），用于诊断更新时保持选中。
   */
  function diagErrorKey(item) {
    if (!item || typeof item !== 'object') return '';
    return `${item.line}|${item.column}|${item.message}`;
  }

  /** 两条错误是否为同一条（line+column+message）。 */
  function sameDiagError(a, b) {
    if (!a || !b) return false;
    return a.line === b.line && a.column === b.column && a.message === b.message;
  }

  /**
   * 诊断卡片的 dismissed 签名（§21.2）：基于全部 error 集合（每条 line|column|message 排序后
   * 拼接 + 数量）。集合中任一条变化或数量变化都算“新诊断”，此前 dismissed 的卡片会重新出现。
   * 为兼容旧调用，也接受单条 error 对象（会自动包成数组）。
   */
  function diagSignature(errorsOrItem, count) {
    const list = Array.isArray(errorsOrItem) ? errorsOrItem : errorsOrItem ? [errorsOrItem] : [];
    const valid = list.filter((item) => item && typeof item === 'object');
    if (!valid.length) return '';
    const parts = valid.map(diagErrorKey).sort();
    const total = Number(count);
    const size = Number.isFinite(total) && total > 0 ? total : valid.length;
    return `${size}|${parts.join('\n')}`;
  }

  /**
   * v0.9（§21.2）：诊断更新后计算选中下标：若旧选中的错误（line+column+message）仍存在则
   * 保持（即使顺序/下标变化），否则回到 0；无 error 时为 0。
   */
  function nextDiagSelectedIndex(prevErrors, prevIndex, nextErrors) {
    const prevList = Array.isArray(prevErrors) ? prevErrors : [];
    const nextList = Array.isArray(nextErrors) ? nextErrors : [];
    if (!nextList.length) return 0;
    const idx = Number(prevIndex);
    const prevSelected = Number.isInteger(idx) && idx >= 0 && idx < prevList.length ? prevList[idx] : null;
    if (prevSelected) {
      const found = nextList.findIndex((item) => sameDiagError(item, prevSelected));
      if (found >= 0) return found;
    }
    return 0;
  }

  /** 诊断选项里 message 的首行（去掉首尾空白，空消息返回空串）。 */
  function firstLineText(message) {
    return String(message === null || message === undefined ? '' : message)
      .split(/\r?\n/)[0]
      .trim();
  }

  /** 截断文本为最多 max 个字符（超出时末尾加 …）。 */
  function truncateText(text, max) {
    const source = String(text === null || text === undefined ? '' : text);
    const limit = Number.isFinite(Number(max)) && Number(max) > 0 ? Math.floor(Number(max)) : 40;
    if (source.length <= limit) return source;
    return `${source.slice(0, Math.max(1, limit - 1))}…`;
  }

  /** #diag-select 选项文案：`第 N 行 · message 首行截断` / `Line N · …`。 */
  function diagOptionLabel(item, lang, maxChars) {
    const error = item && typeof item === 'object' ? item : {};
    const line = Number(error.line);
    const loc = Number.isFinite(line) && line > 0 ? t('diag.optionLine', { line }, lang) : t('diag.optionNoLine', null, lang);
    const summary = truncateText(firstLineText(error.message), maxChars === undefined ? 40 : maxChars);
    return summary ? `${loc} · ${summary}` : loc;
  }

  /** 诊断卡片标题：`第 N 行 · Lean 报错` / `Line N · Lean error`（无行号时退回 `Lean 报错`）。 */
  function diagTitleText(item, lang) {
    const error = item && typeof item === 'object' ? item : {};
    const line = Number(error.line);
    return Number.isFinite(line) && line > 0 ? t('diag.titleLine', { line }, lang) : t('diag.title', null, lang);
  }

  /**
   * 选区信息推断（§19.1）：
   * - 优先用显式 hasSelection=false（未选中）；
   * - selectionPreview 兼容「已选中 12 行」「已选 12 行」「第 12–18 行」「第 12 行」；
   * - 空/无法识别 → 未选中；显式 hasSelection=true / selectionLines / 起止行作为补充。
   * 返回 {selected:boolean, lines:number}。
   */
  function parseSelectionInfo(preview, extra) {
    const text = String(preview === null || preview === undefined ? '' : preview).trim();
    const opts = extra && typeof extra === 'object' ? extra : {};
    if (opts.hasSelection === false) return { selected: false, lines: 0 };
    const range = text.match(/第\s*(\d+)\s*(?:[-–—~至到]\s*(\d+))?\s*行/);
    if (range) {
      const start = Number(range[1]);
      const end = range[2] ? Number(range[2]) : start;
      const lines = Number.isFinite(start) && Number.isFinite(end) && end >= start ? end - start + 1 : 0;
      return { selected: true, lines };
    }
    const counted = text.match(/(\d+)\s*行/);
    if (counted) {
      const lines = Number(counted[1]);
      return { selected: true, lines: Number.isFinite(lines) && lines > 0 ? lines : 0 };
    }
    // v0.9：英文 selectionPreview（扩展 language=en 时下发 `Selected 12 lines` / `Lines 12–18`）。
    const enSelected = text.match(/Selected\s+(\d+)\s+lines?/i);
    if (enSelected) {
      const lines = Number(enSelected[1]);
      return { selected: true, lines: Number.isFinite(lines) && lines > 0 ? lines : 0 };
    }
    const enCounted = text.match(/(\d+)\s+lines?\s+selected/i);
    if (enCounted) {
      const lines = Number(enCounted[1]);
      return { selected: true, lines: Number.isFinite(lines) && lines > 0 ? lines : 0 };
    }
    const enRange = text.match(/Lines?\s*(\d+)\s*(?:[-–—~]\s*(\d+))?/i);
    if (enRange) {
      const start = Number(enRange[1]);
      const end = enRange[2] ? Number(enRange[2]) : start;
      const lines = Number.isFinite(start) && Number.isFinite(end) && end >= start ? end - start + 1 : 0;
      return { selected: true, lines };
    }
    if (opts.hasSelection === true) {
      const lines = Number(opts.selectionLines);
      if (Number.isFinite(lines) && lines > 0) return { selected: true, lines };
      const startLine = Number(opts.selectionStartLine);
      const endLine = Number(opts.selectionEndLine);
      if (Number.isFinite(startLine) && startLine > 0 && Number.isFinite(endLine) && endLine >= startLine) {
        return { selected: true, lines: endLine - startLine + 1 };
      }
      return { selected: true, lines: 0 };
    }
    const startLine = Number(opts.selectionStartLine);
    const endLine = Number(opts.selectionEndLine);
    if (Number.isFinite(startLine) && startLine > 0 && Number.isFinite(endLine) && endLine >= startLine) {
      return { selected: true, lines: endLine - startLine + 1 };
    }
    if (text) return { selected: true, lines: 0 };
    return { selected: false, lines: 0 };
  }

  /** selection-chip 文案：未选中 / 已选 N 行（行数未知时回退「已选」）；lang 缺省用当前语言。 */
  function selectionChipText(info, lang) {
    const data = info && typeof info === 'object' ? info : { selected: false, lines: 0 };
    if (!data.selected) return t('chips.notSelected', null, lang);
    return data.lines > 0 ? t('chips.selectedN', { n: data.lines }, lang) : t('chips.selected', null, lang);
  }

  /**
   * context-chip 文案：`Exercises.lean · 整份文件 · 自动带入` /
   * `Exercises.lean · 已选 12 行 · 自动带入` / 未打开文件时 `未打开文件`；
   * 选中上下文文件（contextSource=selected_file）时显示所选文件名并加「（已指定）」。
   */
  function contextChipText(info, lang) {
    const data = info && typeof info === 'object' ? info : {};
    const selection =
      data.selection && typeof data.selection === 'object'
        ? data.selection
        : parseSelectionInfo(data.selectionPreview, data);
    const selectedName =
      data.contextSource === 'selected_file' ? data.selectedFileName || data.fileName || '' : '';
    // active_editor：刚切换文件/下拉时 context 消息可能还没到，优先用 files/下拉给出的活动文件名；
    // context 消息到达后 selectedFileName 会被重置为 ''，再以 context.fileName 为准。
    const activeName =
      data.contextSource === 'selected_file' ? '' : data.selectedFileName || data.fileName || '';
    const name = selectedName || activeName;
    if (!name) return t('chips.noFile', null, lang);
    const display = selectedName ? `${selectedName}${t('chips.chosen', null, lang)}` : name;
    const modePart = selection.selected
      ? selection.lines > 0
        ? t('chips.selectedN', { n: selection.lines }, lang)
        : t('chips.selected', null, lang)
      : t('chips.wholeFile', null, lang);
    return `${display} · ${modePart} · ${t('chips.auto', null, lang)}`;
  }

  /**
   * goals-chip 文案（§19.1）：
   * 未查询/loading → `⊢ 目标状态`；ok 且 N>0 → `⊢ N 个目标`；ok 且 0 → `⊢ 无目标`；
   * 失败 → `⊢ 目标状态（错误）`；未打开 Lean 文件（无目标文档）→ `⊢ 目标状态`。
   * 返回 {text, state}，state ∈ idle | loading | ok | error。
   */
  function goalsChipText(message, loading, lang) {
    const idle = t('chips.goalsIdle', null, lang);
    if (loading) return { text: idle, state: 'loading' };
    if (!message || typeof message !== 'object') return { text: idle, state: 'idle' };
    if (message.loading === true) return { text: idle, state: 'loading' };
    if (hasNoTargetDocument(message)) return { text: idle, state: 'idle' };
    if (message.ok) {
      const count = goalsCount(message);
      if (count > 0) return { text: t('chips.goalsN', { n: count }, lang), state: 'ok' };
      return { text: t('chips.goalsEmpty', null, lang), state: 'ok' };
    }
    return { text: t('chips.goalsError', null, lang), state: 'error' };
  }

  /**
   * v0.2：上下文/目标状态面板的静态骨架；v0.7 §19.1 改为 composer 内的浮动 popover
   * （默认 hidden，由 context-chip / goals-chip 切换），仅在模板缺失时兜底注入。
   * v0.6 §18.1/§18.3：上下文改为自动携带（选中只发选区、未选中发整份），面板只保留
   * 上下文文件下拉 + 目标状态，并在顶部明确说明自动携带规则（文案与模板保持一致）。
   */
  const CONTEXT_AUTO_HINT = '选中时只发送选中部分，未选中时发送整份内容（自动附带）';

  const CONTEXT_PANEL_HTML =
    '<div id="context-panel" class="context-panel" role="region" aria-label="上下文与目标状态" hidden>' +
    '<div class="context-panel-body">' +
    `<div id="context-hint" class="context-hint">${CONTEXT_AUTO_HINT}</div>` +
    '<div class="context-file-row">' +
    '<label class="sr-only" for="context-file">上下文文件</label>' +
    '<select id="context-file" class="select" title="聊天上下文文件：跟随活动编辑器，或指定某个打开的 Lean 文件；' +
    CONTEXT_AUTO_HINT +
    '">' +
    '<option value="">跟随活动编辑器</option>' +
    '</select>' +
    '<button id="refresh-files" class="icon-btn" type="button" title="刷新 Lean 文件列表" aria-label="刷新 Lean 文件列表">↻</button>' +
    '</div>' +
    '<div class="goals-head">' +
    '<span class="goals-title">目标状态</span>' +
    '<span id="goals-status" class="goals-status idle" title="Lean LSP 目标状态">未查询</span>' +
    '</div>' +
    '<div id="goals-content" class="goals-content"><div class="goals-hint">把光标移到 Lean 文件的目标处，稍候会显示当前目标。</div></div>' +
    '<div id="goals-meta" class="goals-meta"></div>' +
    '<div class="goals-foot">' +
    '<button id="refresh-goals" class="icon-btn" type="button" title="手动刷新目标状态" aria-label="手动刷新目标状态">↻</button>' +
    '<label class="switch small goals-auto" title="光标移动时自动刷新目标状态（关闭后只能手动刷新）">' +
    '<input type="checkbox" id="auto-goals" checked aria-label="自动刷新目标状态">' +
    '<span class="switch-track"></span><span class="switch-label">自动</span>' +
    '</label>' +
    '</div>' +
    '</div></div>';

  /**
   * v0.7：诊断卡片内层结构（模板缺失时兜底注入；id 与 ext-v07 的 buildHtml 一致）。
   * v0.9（§21.2）：在 .diag-main 与 #diag-count 之间加入 #diag-select（多错误显示、单错误隐藏；
   * 选项由 renderDiagCard 填充）；#diag-count 多错误写「共 N 个报错」/「N errors」，单错误清空。
   * 文案由 applyLanguage 按当前语言同步，这里的初始中文仅在旧模板兜底注入时短暂使用。
   */
  const DIAG_CARD_INNER_HTML =
    '<span class="diag-icon" aria-hidden="true">!</span>' +
    '<div class="diag-main">' +
    '<div id="diag-title" class="diag-title"></div>' +
    '<div id="diag-message" class="diag-message"></div>' +
    '</div>' +
    '<select id="diag-select" class="diag-select" aria-label="选择要解释的报错" hidden></select>' +
    '<span id="diag-count" class="diag-count"></span>' +
    '<button id="diag-explain" class="btn btn-primary btn-small diag-explain" type="button" title="解释这条 Lean 报错">解释</button>' +
    '<button id="diag-dismiss" class="icon-btn diag-dismiss" type="button" title="暂不解释（诊断变化后会再次出现）" aria-label="关闭诊断卡片">×</button>';

  /** v0.7：旧模板/缺元素时兜底注入的 chips（文字放 .chip-text，与正式模板结构一致）。 */
  const CHIP_HTML = {
    'context-chip':
      '<button id="context-chip" class="chip chip-context" type="button" aria-expanded="false" aria-controls="context-panel" title="上下文文件与携带方式（点击展开上下文 / 目标面板）">' +
      '<span class="chip-text">上下文</span></button>',
    'selection-chip':
      '<span id="selection-chip" class="chip chip-selection" title="当前选区">' +
      '<span class="chip-text">未选中</span></span>',
    'goals-chip':
      '<button id="goals-chip" class="chip chip-goals" type="button" aria-expanded="false" aria-controls="context-panel" title="Lean LSP 目标状态（点击展开目标面板）">' +
      '<span class="chip-text">⊢ 目标状态</span></button>',
  };

  /**
   * v0.7：⋯ 菜单兜底项（模板只有 #more-menu 而缺 #more-menu-panel 时补齐）；v0.8 增加查询定理名称。
   * v0.9：第二项为本地中文兜底标签；运行时优先 state.menuLabels，其次本地 I18N（菜单键=command id）。
   */
  const MORE_MENU_ITEMS = [
    ['leanProofCoach.setApiKey', '设置 API Key…'],
    ['leanProofCoach.clearApiKey', '清除 API Key'],
    ['leanProofCoach.codexLogin', '登录 Codex（订阅）…'],
    ['leanProofCoach.codexStatus', '查看 Codex 登录状态'],
    null,
    ['leanProofCoach.openSettings', '打开 VS Code 设置'],
    ['leanProofCoach.openSystemPrompt', '打开系统提示词'],
    ['leanProofCoach.openPromptFiles', '选择提示词文件…'],
    ['leanProofCoach.selectContextFile', '选择上下文文件…'],
    null,
    ['leanProofCoach.lookupTheorem', '查询定理名称…'],
    ['leanProofCoach.checkFile', '用 Lean 校验当前文件'],
    ['leanProofCoach.restartBackend', '重启后端'],
    ['leanProofCoach.showOutput', '查看后端日志'],
  ];

  /** 本地菜单文案（command id → I18N key）：state.menuLabels 缺失/语言不匹配时的兜底。 */
  const MENU_COMMAND_KEYS = {
    'leanProofCoach.setApiKey': 'menu.setApiKey',
    'leanProofCoach.clearApiKey': 'menu.clearApiKey',
    'leanProofCoach.codexLogin': 'menu.codexLogin',
    'leanProofCoach.codexStatus': 'menu.codexStatus',
    'leanProofCoach.openSettings': 'menu.openSettings',
    'leanProofCoach.openSystemPrompt': 'menu.openSystemPrompt',
    'leanProofCoach.openPromptFiles': 'menu.openPromptFiles',
    'leanProofCoach.selectContextFile': 'menu.selectContextFile',
    'leanProofCoach.lookupTheorem': 'menu.lookupTheorem',
    'leanProofCoach.checkFile': 'menu.checkFile',
    'leanProofCoach.restartBackend': 'menu.restartBackend',
    'leanProofCoach.showOutput': 'menu.showOutput',
  };

  /** 当前语言的菜单标签：state.menuLabels 优先（语言一致时），否则本地 I18N，最后回退 fallback。 */
  function menuLabelFor(command, fallback) {
    const cmd = String(command || '');
    const short = cmd.replace(/^leanProofCoach\./, '');
    const host = state.menuLabels;
    if (
      host &&
      typeof host === 'object' &&
      state.menuLabelsLang === state.language
    ) {
      for (const key of [cmd, short]) {
        if (typeof host[key] === 'string' && host[key].trim()) return host[key];
      }
    }
    for (const key of [cmd, `leanProofCoach.${short}`, short]) {
      if (MENU_COMMAND_KEYS[key]) return t(MENU_COMMAND_KEYS[key]);
    }
    return fallback || '';
  }

  /**
   * v0.9：⋯ 菜单顶部语言区（模板旧或缺面板时兜底注入）。
   * 结构与 ext-v09 buildHtml 一致：.more-menu-lang + 两个 button.more-menu-lang-btn[data-set-language] + 分隔线。
   */
  function languageSectionHtml() {
    const lang = normalizeLanguage(state.language);
    const zhActive = lang === 'zh-CN';
    // 语言按钮文案固定为「中文」「English」，不随语言翻译。
    return (
      '<div class="more-menu-lang" role="group" aria-label="Language / 语言">' +
      '<span class="more-menu-lang-label">Language / 语言</span>' +
      `<button type="button" class="more-menu-lang-btn${zhActive ? ' active' : ''}" data-set-language="zh-CN" aria-pressed="${zhActive ? 'true' : 'false'}">中文</button>` +
      `<button type="button" class="more-menu-lang-btn${zhActive ? '' : ' active'}" data-set-language="en" aria-pressed="${zhActive ? 'false' : 'true'}">English</button>` +
      '</div>' +
      '<div class="more-menu-sep" role="separator"></div>'
    );
  }

  function moreMenuFallbackHtml() {
    return (
      languageSectionHtml() +
      MORE_MENU_ITEMS.map((item) => {
        if (!item) return '<div class="more-menu-sep" role="separator"></div>';
        const label = menuLabelFor(item[0], item[1]) || item[1];
        return (
          `<button type="button" class="more-menu-item" role="menuitem" data-command="${escapeHtml(item[0])}">` +
          `${escapeHtml(label)}</button>`
        );
      }).join('')
    );
  }

  const vscodeApi = typeof acquireVsCodeApi === 'function' ? acquireVsCodeApi() : null;

  const el = {};
  const state = {
    /** @type {Array<object>} 消息列表 */
    messages: [],
    draft: '',
    mode: DEFAULT_MODE,
    busy: false, // 正在流式生成
    waiting: false, // 已发送、等待后端 start
    activeId: null, // 当前生成中的请求 id
    pendingRequest: false, // 本次请求是面板内发送（用于区分命令触发）
    config: null,
    // ---- v0.4 平台 / 模型（PROTOCOL §16.4）----
    provider: DEFAULT_PROVIDER, // 当前平台 id（旧 state 无 provider 时默认 deepseek）
    providers: [], // 平台注册表（state.providers，缺失时回退 DeepSeek）
    models: [], // 当前平台模型列表（state.models）
    modelsLoading: false, // 切换平台后等待扩展回 state 的 loading 态
    // v0.6：context 消息仍更新这些字段（无 UI 摘要；选区/全量由扩展决定）
    context: { fileName: '', selectionPreview: '', hasEditor: false },
    // ---- v0.2 ----
    autoGoals: true, // 自动刷新目标状态（由扩展 state 消息校准）
    autoOpenWithLeanFile: true,
    contextSource: 'active_editor', // 'active_editor' | 'selected_file'
    selectedFileName: '',
    selectedFileUri: '',
    files: [], // 打开中的 Lean 文件列表（files 消息）
    goals: null, // 最近一次 goals 消息
    goalsLoading: false,
    // ---- v0.7：诊断卡片 / chips / 浮动上下文面板 ----
    diagnostics: [], // context 消息的 diagnostics（§19.2；仅 severity=error 显示）
    // ---- v0.9：诊断选择 / 语言 / 菜单标签（§21.2 / §21.3）----
    diagSelectedIndex: 0, // 当前选中的 error 下标（errorDiagnostics 顺序；默认 0）
    dismissedDiagSignature: '', // 本地 dismissed 签名（不持久化；诊断变化后清除）
    contextPanelOpen: false, // #context-panel 弹出面板默认隐藏（§19.1）
    contextPanelSource: '', // 'context' | 'goals' | ''（哪枚 chip 打开）
    uiA: false, // 是否 UI A 模板（决定 #send 圆形 ↑ 与 Enter 发送行为）
    // ---- v0.9：语言（PROTOCOL §21.3）----
    language: DEFAULT_LANGUAGE, // 'zh-CN'（默认）| 'en'；来自 state / webview 持久化
    modeLabels: null, // state.modeLabels（当前语言的三模式标签；优先于本地 I18N）
    modeLabelsLang: '', // state.modeLabels 对应的语言（语言切换后旧标签自动失效）
    menuLabels: null, // state.menuLabels（command id → 当前语言标签）
    menuLabelsLang: '', // state.menuLabels 对应的语言
    // ---- v0.4 / v0.9 渲染辅助（applyLanguage 重新渲染用）----
    backend: null, // 最近一次 state.backend
    model: '', // 最近一次 state.model
  };

  let toastTimer = null;
  let persistTimer = null;
  /** 流式消息的 live DOM：id -> {article, head, roleNode, modeNode, commandNode, body, liveText, textNode, cursor, status, statusText} */
  const liveViews = new Map();
  /** 待执行的滚动帧 id（requestAnimationFrame 或 setTimeout 兜底）；同一时刻只允许一个。 */
  let scrollFrame = null;
  /** 是否自动跟随到底部：只有用户本来就在底部时才跟随（用户上滚即置 false）。 */
  let shouldStickBottom = true;
  /** 用户是否主动向上翻过（滚轮 / 触摸）；回到底部附近时清除，仅用于意图判定。 */
  let userScrolledUp = false;
  /**
   * v0.9 稳定性：最近一次由程序写入的 scrollTop（自动跟随）。
   * scroll 事件异步派发，期间流式内容可能已增长；scroll 监听据此忽略程序写入触发的事件，
   * 避免把“自动回底后内容又长高”误判为用户上滚（否则流式中途会停止跟随）。
   */
  let programmaticScrollTop = null;

  /**
   * 贴底判定阈值（px）：距底部 <= 它才算“在底部”，才恢复自动跟随。
   * v0.2.1 由 60px 收紧到 8px：旧实现里用户刚上滚一档（仍 < 60px）就被
   * scroll 监听里的 scheduleStickScroll() 拉回底部，表现为“翻不上去 / 很迟钝”。
   */
  const AT_BOTTOM_PX = 8;

  // =========================================================================
  // DOM 工具
  // =========================================================================

  function idToKey(id) {
    return id.replace(/-([a-z])/g, (m, ch) => ch.toUpperCase());
  }

  /** 用一段 HTML 造一个元素（不插入文档）。 */
  function nodeFromHtml(html) {
    if (typeof document === 'undefined' || typeof document.createElement !== 'function') return null;
    const holder = document.createElement('div');
    holder.innerHTML = html;
    return holder.firstElementChild;
  }

  /** 是否 UI A 模板（v0.7 §19.1）：决定 #send 是否保留圆形 ↑ 图标与 Enter 发送行为。 */
  function detectUiA() {
    if (typeof document === 'undefined' || !document.querySelector) return false;
    return !!(
      document.querySelector('.composer-bottom') ||
      document.getElementById('more-menu') ||
      document.getElementById('context-chip') ||
      document.getElementById('diag-card')
    );
  }

  /**
   * v0.7：诊断卡片缺失时的兜底（旧模板/稀疏模板）。
   * - 没有 #diag-card：在 composer 首部注入一张默认 hidden 的卡片；
   * - 有 #diag-card 但内部没有约定的标题/按钮：补一份标准内层结构；
   * - 部分缺失：逐个补齐（保留模板已有节点）。
   */
  function ensureDiagUi() {
    if (typeof document === 'undefined' || !document.getElementById) return;
    if (typeof document.createElement !== 'function') return;
    let card = document.getElementById('diag-card');
    if (!card) {
      const composer = document.querySelector('.composer');
      if (!composer) return;
      card = document.createElement('div');
      card.setAttribute('id', 'diag-card');
      card.setAttribute('class', 'diag-card');
      card.setAttribute('role', 'status');
      card.hidden = true;
      card.innerHTML = DIAG_CARD_INNER_HTML;
      const anchor = composer.querySelector('.composer-context-row, .context-row, .input-row, #input');
      composer.insertBefore(card, anchor && anchor.parentNode === composer ? anchor : composer.firstChild || null);
      return;
    }
    const hasInner = !!(
      card.querySelector &&
      (card.querySelector('#diag-title') ||
        card.querySelector('#diag-message') ||
        card.querySelector('#diag-select') ||
        card.querySelector('#diag-explain') ||
        card.querySelector('#diag-dismiss'))
    );
    if (!hasInner) {
      card.innerHTML = DIAG_CARD_INNER_HTML;
      return;
    }
    const appendMissing = (id, tag, className, text) => {
      if (document.getElementById(id)) return;
      const node = document.createElement(tag);
      node.setAttribute('id', id);
      if (className) node.setAttribute('class', className);
      if (text) node.textContent = text;
      card.appendChild(node);
    };
    appendMissing('diag-title', 'div', 'diag-title');
    appendMissing('diag-message', 'div', 'diag-message');
    appendMissing('diag-count', 'span', 'diag-count');
    appendMissing('diag-explain', 'button', 'btn btn-primary btn-small diag-explain', '解释');
    appendMissing('diag-dismiss', 'button', 'icon-btn diag-dismiss', '×');
    // v0.9（§21.2）：旧模板缺 #diag-select 时兜底注入（放在 #diag-count / 按钮之前，即 .diag-main 之后）。
    if (!document.getElementById('diag-select')) {
      const select = document.createElement('select');
      select.setAttribute('id', 'diag-select');
      select.setAttribute('class', 'diag-select');
      select.setAttribute('aria-label', '选择要解释的报错');
      select.hidden = true;
      const anchor =
        card.querySelector('#diag-count') ||
        card.querySelector('#diag-explain') ||
        card.querySelector('#diag-dismiss');
      if (anchor && anchor.parentNode === card) card.insertBefore(select, anchor);
      else card.appendChild(select);
    }
  }

  /**
   * v0.7：chips 兜底（旧模板 / 稀疏模板缺失 .composer-context-row 时）。
   * 新模板已有完整 chips → 这里什么都不做；旧模板则在 composer 内补一行 chips，
   * 让 context / goals 浮动面板仍可切换。
   */
  function ensureChipsUi() {
    if (typeof document === 'undefined' || !document.getElementById) return;
    if (typeof document.createElement !== 'function') return;
    let row = document.querySelector('.composer-context-row');
    if (!row) {
      const composer = document.querySelector('.composer');
      if (!composer) return;
      row = document.createElement('div');
      row.setAttribute('class', 'composer-context-row');
      const spacer = document.createElement('span');
      spacer.setAttribute('class', 'spacer');
      for (const item of ['context-chip', 'selection-chip', spacer, 'goals-chip']) {
        if (typeof item !== 'string') {
          row.appendChild(item);
          continue;
        }
        const existing = document.getElementById(item);
        if (existing) {
          row.appendChild(existing);
          continue;
        }
        const node = nodeFromHtml(CHIP_HTML[item]);
        if (node) row.appendChild(node);
      }
      const anchor = composer.querySelector('.context-row, .input-row, .composer-bottom, #input');
      composer.insertBefore(row, anchor && anchor.parentNode === composer ? anchor : composer.firstChild || null);
      return;
    }
    // 模板已有行但缺某枚 chip：补齐（正常新模板不会走到这里）
    if (!document.getElementById('context-chip')) {
      const node = nodeFromHtml(CHIP_HTML['context-chip']);
      if (node) row.insertBefore(node, row.firstChild || null);
    }
    if (!document.getElementById('selection-chip')) {
      const node = nodeFromHtml(CHIP_HTML['selection-chip']);
      const contextChip = document.getElementById('context-chip');
      if (node) row.insertBefore(node, contextChip ? contextChip.nextSibling : row.firstChild || null);
    }
    if (!document.getElementById('goals-chip')) {
      const node = nodeFromHtml(CHIP_HTML['goals-chip']);
      if (node) row.appendChild(node);
    }
  }

  /**
   * v0.7：上下文 / 目标状态面板兜底注入。
   * - 新模板（v0.7 UI A）已有 #context-panel → 不注入（其内部 id 由模板提供）；
   * - 旧模板 / 稀疏模板缺失 → 在 composer 内（.input-row / #input 之前）注入浮动面板；
   * 面板默认 hidden，由 context-chip / goals-chip 切换。
   */
  function ensureContextPanelUi() {
    if (typeof document === 'undefined' || !document.getElementById) return;
    if (document.getElementById('context-panel')) return;
    if (typeof document.createElement !== 'function') return;
    const panel = nodeFromHtml(CONTEXT_PANEL_HTML);
    if (!panel) return;
    const composer = document.querySelector('.composer');
    if (composer) {
      const anchor = composer.querySelector('.input-row, .context-row, #input');
      composer.insertBefore(panel, anchor && anchor.parentNode === composer ? anchor : null);
      return;
    }
    const app = document.getElementById('app');
    if (app) app.appendChild(panel);
  }

  /** v0.7：⋯ 菜单面板兜底（只有 #more-menu 而缺 #more-menu-panel 时补齐命令项；v0.8 起 12 个）。 */
  function ensureMoreMenuUi() {
    if (typeof document === 'undefined' || !document.getElementById) return;
    const button = document.getElementById('more-menu');
    if (!button || document.getElementById('more-menu-panel')) return;
    if (typeof document.createElement !== 'function') return;
    let host = button.closest ? button.closest('.more-menu-wrap') : null;
    if (!host) {
      // 没有 .more-menu-wrap 时补一个包裹层，保证下拉面板能相对 ⋯ 按钮定位。
      const parent = button.parentNode;
      if (!parent) return;
      host = document.createElement('div');
      host.setAttribute('class', 'more-menu-wrap');
      parent.insertBefore(host, button);
      host.appendChild(button);
    }
    const panel = document.createElement('div');
    panel.setAttribute('id', 'more-menu-panel');
    panel.setAttribute('class', 'more-menu-panel');
    panel.setAttribute('role', 'menu');
    panel.hidden = true;
    panel.innerHTML = moreMenuFallbackHtml();
    host.appendChild(panel);
  }

  /**
   * v0.9（§21.3）：旧模板兼容 —— 若 #more-menu-panel 已存在但没有语言区，注入标准语言区
   * （.more-menu-lang + 两个 [data-set-language] 按钮 + 分隔线）。新模板已有则什么都不做。
   */
  function ensureLanguageUi() {
    if (typeof document === 'undefined' || !document.getElementById) return;
    if (typeof document.createElement !== 'function') return;
    const panel = document.getElementById('more-menu-panel');
    if (!panel || (panel.querySelector && panel.querySelector('[data-set-language]'))) return;
    const holder = document.createElement('div');
    holder.innerHTML = languageSectionHtml();
    const first = panel.firstChild || null;
    while (holder.firstChild) panel.insertBefore(holder.firstChild, first);
  }

  /**
   * v0.7：平台/模型/刷新行的缺失兜底（新模板已在 .composer-bottom 提供，正常不触发）。
   * - 新模板：.composer-bottom；旧模板：.composer-api-row；都没有时在 composer 内补一行
   *   .composer-bottom（放在 .composer-hint 之前）。
   * - 不再补 #open-system-prompt / #open-settings（v0.7 改由 ⋯ 菜单与 VS Code 设置；
   *   旧模板若自带仍由 bindEvents 兼容绑定）。
   */
  function ensureProviderUi() {
    if (typeof document === 'undefined' || !document.getElementById) return;
    if (typeof document.createElement !== 'function') return;
    const composer = document.querySelector('.composer');
    if (!composer) return;
    const existingProvider = document.getElementById('provider-select') || document.querySelector('.select-provider');
    const existingModel = document.getElementById('model-select');
    const existingRefresh = document.getElementById('refresh-models');
    if (existingProvider && existingModel && existingRefresh) return;
    let host = composer.querySelector('.composer-bottom') || composer.querySelector('.composer-api-row');
    if (!host) {
      host = document.createElement('div');
      host.setAttribute('class', 'composer-bottom');
      const hint = composer.querySelector('.composer-hint');
      composer.insertBefore(host, hint && hint.parentNode === composer ? hint : null);
    }
    const make = (tag, id, className, title) => {
      const node = document.createElement(tag);
      node.setAttribute('id', id);
      if (className) node.setAttribute('class', className);
      if (title) node.setAttribute('title', title);
      return node;
    };
    if (!existingProvider) {
      const providerSelect = make(
        'select',
        'provider-select',
        'select select-provider',
        '选择 API 平台（DeepSeek / OpenAI / Anthropic / Gemini / Codex / 自定义）'
      );
      providerSelect.setAttribute('aria-label', 'API 平台');
      const before = document.getElementById('model-select');
      host.insertBefore(providerSelect, before && before.parentNode === host ? before : host.firstChild || null);
    }
    if (!existingModel) {
      const modelSelect = make('select', 'model-select', 'select select-model', '选择模型');
      modelSelect.setAttribute('aria-label', '模型');
      const before = host.querySelector('.spacer, #stop, #send');
      host.insertBefore(modelSelect, before && before.parentNode === host ? before : null);
    }
    if (!existingRefresh) {
      const refreshModels = make('button', 'refresh-models', 'icon-btn', '刷新模型列表');
      refreshModels.setAttribute('type', 'button');
      refreshModels.setAttribute('aria-label', '刷新模型列表');
      refreshModels.textContent = '↻';
      const before = host.querySelector('.spacer, #stop, #send');
      host.insertBefore(refreshModels, before && before.parentNode === host ? before : null);
    }
  }

  /**
   * v0.8（§20.3）：模式下拉兜底补齐。
   * 新模板（v0.8）已含三个 option；旧模板（v0.3–v0.7）只有两个 option 时，按 MODE_LABELS
   * 的顺序补上缺失的模式（mathlib_lookup），保证 state 恢复 / data-mode 示例点击后
   * `#mode-select` 能同步显示当前模式。
   */
  function ensureModeOptions() {
    if (typeof document === 'undefined' || !document.getElementById) return;
    if (typeof document.createElement !== 'function') return;
    const select = document.getElementById('mode-select');
    if (!select) return;
    const present = new Set();
    const options = select.options
      ? Array.from(select.options)
      : select.querySelectorAll
        ? select.querySelectorAll('option')
        : [];
    for (const option of options) {
      present.add(option.getAttribute('value') || option.value || '');
    }
    for (const mode of MODE_IDS) {
      if (present.has(mode)) continue;
      const option = document.createElement('option');
      option.setAttribute('value', mode);
      option.textContent = modeLabelFor(mode, state.language);
      select.appendChild(option);
    }
  }

  /**
   * 缓存常用元素。v0.5：Webview 内设置面板已删除；
   * v0.6：平台提示行、上下文开关与上下文摘要元素已删除；
   * v0.7：新增 #diag-*、#context-chip / #selection-chip / #goals-chip、#more-menu /
   * #more-menu-panel；#context-panel 改为浮动面板（id 不变）。
   * 缺失元素一律为 null，所有使用点都容错。
   */
  function cacheElements() {
    const ids = [
      'app',
      // ---- v0.7：Header 操作 / 菜单 ----
      'new-session',
      'more-menu',
      'more-menu-panel',
      // ---- v0.4：平台 / 模型（v0.7 在 .composer-bottom）----
      'provider-select',
      'model-select',
      'refresh-models',
      // 旧模板底部按钮（v0.7 改由 ⋯ 菜单；存在时仅兼容绑定）
      'open-settings',
      'open-system-prompt',
      'version-badge',
      'backend-line',
      'backend-dot',
      'backend-text',
      'modes',
      'mode-select',
      'messages',
      'empty-state',
      'input',
      'send',
      'stop',
      'toast',
      // ---- v0.7：诊断卡片 ----
      'diag-card',
      'diag-title',
      'diag-message',
      'diag-select',
      'diag-count',
      'diag-explain',
      'diag-dismiss',
      // ---- v0.7：chips ----
      'context-chip',
      'selection-chip',
      'goals-chip',
      // ---- v0.2：上下文 / 目标状态浮动面板 ----
      'context-panel',
      'context-file',
      'refresh-files',
      'goals-status',
      'goals-content',
      'goals-meta',
      'refresh-goals',
      'auto-goals',
      'context-hint',
    ];
    for (const id of ids) el[idToKey(id)] = document.getElementById(id);
    if (!el.openSettings) {
      const settingsButton = document.querySelector('.composer-api-row #open-settings');
      if (settingsButton) el.openSettings = settingsButton;
    }
    el.composer = document.querySelector('.composer');
    el.moreMenuWrap = document.querySelector('.more-menu-wrap');
    el.moreMenuItems = el.moreMenuPanel ? el.moreMenuPanel.querySelectorAll('button[data-command]') : [];
  }

  function findMessage(id) {
    for (let i = state.messages.length - 1; i >= 0; i -= 1) {
      if (state.messages[i] && state.messages[i].id === id) return state.messages[i];
    }
    return null;
  }

  /** 按 data-msg-id 找消息 DOM 节点（避免用带引号的复杂选择器）。 */
  function findMessageNode(id) {
    if (!el.messages || !id) return null;
    const nodes = el.messages.querySelectorAll('.msg');
    for (const node of nodes) {
      if (node.getAttribute && node.getAttribute('data-msg-id') === id) return node;
    }
    return null;
  }

  function formatSeconds(ms) {
    const seconds = (Number(ms) || 0) / 1000;
    if (seconds < 1) return `${Math.round(seconds * 1000)}ms`;
    if (seconds < 60) return `${seconds.toFixed(1)}s`;
    return `${Math.floor(seconds / 60)}m${Math.round(seconds % 60)}s`;
  }

  function shortPath(fullPath) {
    const text = String(fullPath || '');
    if (text.length <= 34) return text;
    const parts = text.split('/').filter(Boolean);
    if (parts.length <= 2) return text;
    return `…/${parts.slice(-2).join('/')}`;
  }

  function formatLoc(item) {
    if (!item) return '?:?';
    const line = Number(item.line);
    const column = Number(item.column);
    // 后端 check_lean / lean.rounds 的错误坐标是 0 基（PROTOCOL §8），展示时 +1
    const showLine = Number.isFinite(line) ? line + 1 : '?';
    const showColumn = Number.isFinite(column) ? column + 1 : '?';
    return `${showLine}:${showColumn}`;
  }

  // =========================================================================
  // 持久化（webview 被销毁重建后由 VS Code 自动恢复）
  // =========================================================================

  function persist() {
    if (!vscodeApi || typeof vscodeApi.setState !== 'function') return;
    try {
      vscodeApi.setState({
        messages: state.messages.slice(-100).map((msg) => ({
          id: msg.id,
          role: msg.role,
          text: msg.text,
          mode: msg.mode,
          done: msg.done,
          error: msg.error,
          status: msg.status,
          cancelled: msg.cancelled,
          lean: msg.lean,
          leanResult: msg.leanResult,
          elapsedMs: msg.elapsedMs,
          command: msg.command,
        })),
        draft: state.draft,
        mode: state.mode,
        // v0.9（§21.3）：持久化语言，webview 重建时先按它渲染（host state 到达后再校准）。
        language: state.language,
        // v0.6：上下文开关已删除，不再持久化旧开关字段；
        // v0.5：设置面板已删除，不再持久化 settingsOpen（旧 state 里的该字段忽略）。
        contextPanelOpen: state.contextPanelOpen,
        // v0.7：浮动面板的开关状态带版本标记；旧 state 里的 contextPanelOpen
        // 是 v0.6 文档流 <details> 的展开态（默认 true），不迁移到 popover，避免升级后
        // 一打开就弹出面板（restoreState 只认带标记的新值）。
        contextPanelVersion: 2,
      });
    } catch (err) {
      /* 忽略持久化失败 */
    }
  }

  function persistSoon() {
    if (persistTimer) clearTimeout(persistTimer);
    persistTimer = setTimeout(() => {
      persistTimer = null;
      persist();
    }, 400);
  }

  function restoreState() {
    if (!vscodeApi || typeof vscodeApi.getState !== 'function') return;
    let saved = null;
    try {
      saved = vscodeApi.getState();
    } catch (err) {
      saved = null;
    }
    if (!saved || typeof saved !== 'object') return;
    if (Array.isArray(saved.messages)) {
      state.messages = saved.messages
        .filter((msg) => msg && typeof msg === 'object' && msg.role && typeof msg.id === 'string')
        .slice(-100)
        .map((msg) => ({
          ...msg,
          streaming: false,
          done: true,
          status: '',
        }));
    }
    if (typeof saved.draft === 'string') state.draft = saved.draft;
    // v0.3：旧持久化 state 的 mode 迁移（fix_error → explain_error，其余旧模式 → fill_mechanical）；
    // 旧 state 里残留的提示强度 / 自动校验字段一律忽略。
    // v0.4：旧 state 没有 provider 字段 → 保持 DEFAULT_PROVIDER（deepseek），
    // 旧 state 残留的提示等级 / 自动校验字段同样忽略（平台/模型以扩展 state 消息为准）。
    if (typeof saved.mode === 'string') state.mode = normalizeMode(saved.mode);
    // v0.9（§21.3）：旧 saved state 无 language → 保持默认 zh-CN；有 language（'en'）则恢复。
    if (typeof saved.language === 'string') state.language = normalizeLanguage(saved.language);
    // v0.6：旧 state 里的上下文开关字段一律忽略（不恢复、不迁移、不持久化、不报错；
    // 上下文是否携带以及选区/全量由扩展在发送时决定）。
    // v0.5：旧 state 的 settingsOpen（以及更早的提示强度 / 自动校验字段）一律忽略，
    // 不恢复、不持久化、不报错。
    // v0.7：上下文/目标面板改为浮动 popover，默认 hidden；只恢复 v0.7 持久化的开关状态，
    // 旧 state 的 contextPanelOpen（v0.6 的 details 展开态）忽略。
    if (saved.contextPanelVersion === 2 && typeof saved.contextPanelOpen === 'boolean') {
      state.contextPanelOpen = saved.contextPanelOpen === true;
    }
  }

  // =========================================================================
  // 渲染（非流式消息：一次性完整渲染）
  // =========================================================================

  /**
   * v0.3：机械步骤摘要文本（PROTOCOL §15.2 的 done.lean.mechanical）。
   * 字段：{attempts, filled:[{name, holes, added_lines}], reverted:[{name, reason}],
   *        fallback:bool, note}。
   * 返回 '' 表示没有该字段 / 不是对象 —— 界面不显示徽章。
   */
  function mechanicalText(mechanical, lang) {
    if (!mechanical || typeof mechanical !== 'object') return '';
    // 空对象（例如其他模式的占位 payload）不显示徽章
    if (!Object.keys(mechanical).length) return '';
    const filled = Array.isArray(mechanical.filled) ? mechanical.filled : [];
    const reverted = Array.isArray(mechanical.reverted) ? mechanical.reverted : [];
    let filledHoles = 0;
    for (const item of filled) {
      const holes = Number(item && item.holes);
      filledHoles += Number.isFinite(holes) && holes > 0 ? holes : 1;
    }
    const parts = [];
    if (filledHoles > 0) parts.push(t('mechanical.filled', { n: filledHoles }, lang));
    if (reverted.length > 0) parts.push(t('mechanical.reverted', { n: reverted.length }, lang));
    if (mechanical.fallback === true) parts.push(t('mechanical.fallback', null, lang));
    if (!parts.length) parts.push(t('mechanical.none', null, lang));
    return `${t('mechanical.prefix', null, lang)}${parts.join(t('mechanical.sep', null, lang))}`;
  }

  /**
   * v0.3：机械步骤摘要徽章（一行；attempts / note 只放进 title，不占版面）。
   * 无 mechanical 字段时返回 ''，界面不显示。
   */
  function mechanicalHtml(mechanical) {
    const text = mechanicalText(mechanical);
    if (!text) return '';
    const titleParts = [];
    const attempts = Number(mechanical.attempts);
    if (Number.isFinite(attempts) && attempts > 0) titleParts.push(t('mechanical.attempts', { n: attempts }));
    const note = typeof mechanical.note === 'string' ? mechanical.note.trim() : '';
    if (note) titleParts.push(note);
    const titleAttr = titleParts.length ? ` title="${escapeHtml(titleParts.join(t('mechanical.sep')))}"` : '';
    return (
      `<div class="mechanical-note"${titleAttr}>` +
      `<span class="mechanical-icon" aria-hidden="true">⚙</span>` +
      `<span class="mechanical-text">${escapeHtml(text)}</span>` +
      `</div>`
    );
  }

  function errorsFromLean(lean) {
    if (!lean || lean.checked !== true) return [];
    const rounds = Array.isArray(lean.rounds) ? lean.rounds : [];
    const errors = [];
    for (const round of rounds) {
      if (!round || !Array.isArray(round.errors)) continue;
      for (const item of round.errors) {
        if (item && (!item.severity || item.severity === 'error')) errors.push(item);
      }
    }
    return errors;
  }

  /** kind: 'error' | 'warning' —— 摘要与 kind 都按当前语言渲染。 */
  function leanDetailsHtml(items, kind) {
    if (!Array.isArray(items) || !items.length) return '';
    const rows = items
      .slice(0, 15)
      .map(
        (item) =>
          `<li><span class="err-loc">${escapeHtml(formatLoc(item))}</span> ${escapeHtml(item.message || '')}</li>`
      )
      .join('');
    const label = kind === 'warning' ? t('lean.warnings', { n: items.length }) : t('lean.errors', { n: items.length });
    return `<details class="lean-details"><summary>${escapeHtml(label)}</summary><ul class="err-list">${rows}</ul></details>`;
  }

  function leanHtml(lean) {
    if (!lean || lean.checked !== true) return '';
    const ok = lean.final_ok === true;
    const errors = errorsFromLean(lean);
    const badge = ok
      ? `<span class="lean-badge ok">${escapeHtml(t('lean.passed'))}</span>`
      : `<span class="lean-badge fail">${escapeHtml(t('lean.failed'))}</span>`;
    const env = lean.env ? `<span class="lean-env" title="${escapeHtml(lean.env)}">${escapeHtml(shortPath(lean.env))}</span>` : '';
    return `<div class="lean-box">${badge}${env}${ok ? '' : leanDetailsHtml(errors, 'error')}</div>`;
  }

  function leanResultHtml(result) {
    if (!result || typeof result !== 'object') return '';
    const ok = result.ok === true;
    const errors = Array.isArray(result.errors) ? result.errors : [];
    const warnings = Array.isArray(result.warnings) ? result.warnings : [];
    const badge = ok
      ? `<span class="lean-badge ok">${escapeHtml(t('lean.passed'))}</span>`
      : `<span class="lean-badge fail">${escapeHtml(t('lean.failed'))}</span>`;
    const meta = [];
    if (result.durationMs) meta.push(`<span class="lean-env">${formatSeconds(result.durationMs)}</span>`);
    if (result.env)
      meta.push(`<span class="lean-env" title="${escapeHtml(result.env)}">${escapeHtml(shortPath(result.env))}</span>`);
    const summary = `${badge}${meta.join('')}`;
    return (
      `<div class="lean-box">${summary}</div>` +
      (ok ? '' : leanDetailsHtml(errors, 'error')) +
      leanDetailsHtml(warnings, 'warning')
    );
  }

  function messageHtml(msg) {
    const roleLabel =
      msg.role === 'user'
        ? t('role.user')
        : msg.role === 'system'
          ? t('role.system')
          : t('role.assistant');
    const modeText = msg.mode && MODE_IDS.includes(msg.mode) ? modeLabel(msg.mode) : '';
    const head =
      `<div class="msg-head"><span class="msg-role">${escapeHtml(roleLabel)}</span>` +
      (modeText ? `<span class="msg-mode">${escapeHtml(modeText)}</span>` : '') +
      (msg.command ? `<span class="msg-mode">${escapeHtml(t('msg.commandTriggered'))}</span>` : '') +
      `</div>`;

    let body = '';
    if (msg.role === 'system' && msg.leanResult) {
      body = `<div class="msg-body">${leanResultHtml(msg.leanResult)}</div>`;
    } else {
      body = `<div class="msg-body">${renderMarkdown(msg.text || '')}${
        msg.streaming ? '<span class="stream-cursor" aria-hidden="true"></span>' : ''
      }</div>`;
      if (msg.error) {
        body += `<div class="msg-error-box"><span class="err-icon" aria-hidden="true">✗</span><div>${escapeHtml(
          msg.error
        )}</div></div>`;
      }
      if (msg.status) {
        const spinner = msg.done ? '' : '<span class="spinner" aria-hidden="true"></span>';
        body += `<div class="msg-status${msg.done ? ' muted' : ''}">${spinner}${escapeHtml(msg.status)}</div>`;
      }
      if (msg.cancelled) body += `<div class="msg-cancelled">${escapeHtml(t('msg.cancelled'))}</div>`;
      // v0.3：不再渲染 done.policy（后端不再发送，旧消息残留的 policy 也忽略）；
      // 机械步骤摘要只在 done.lean.mechanical 存在时显示一行。
      body += mechanicalHtml(msg.lean && typeof msg.lean === 'object' ? msg.lean.mechanical : null);
      body += leanHtml(msg.lean);
      if (msg.done && msg.elapsedMs > 0) {
        body += `<div class="msg-meta">${escapeHtml(t('msg.elapsed', { time: formatSeconds(msg.elapsedMs) }))}</div>`;
      }
    }
    const errorClass = msg.error ? ' msg-error' : '';
    const streamingClass = msg.streaming ? ' msg-streaming' : '';
    return `<article class="msg msg-${msg.role}${errorClass}${streamingClass}" data-msg-id="${escapeHtml(
      msg.id
    )}">${head}${body}</article>`;
  }

  function buildMessageNode(msg) {
    const holder = document.createElement('div');
    holder.innerHTML = messageHtml(msg);
    const node = holder.firstElementChild;
    if (node) return node;
    // 兜底：极端的意外输入也要有可见内容
    const fallback = document.createElement('article');
    fallback.className = `msg msg-${msg && msg.role ? msg.role : 'assistant'}`;
    fallback.textContent = String((msg && msg.text) || '');
    return fallback;
  }

  function thinkingNode() {
    const node = document.createElement('div');
    node.className = 'thinking';
    node.innerHTML =
      '<span class="spinner" aria-hidden="true"></span><span>' +
      escapeHtml(t('msg.thinking')) +
      '</span>' +
      '<span class="thinking-dots" aria-hidden="true"><i></i><i></i><i></i></span>';
    return node;
  }

  /**
   * 整表重绘（只在初始化 / 恢复 / 新建会话 / 新增系统消息等低频路径调用）。
   * 流式消息的节点会被复用而不是重建，避免正在输出的内容闪烁。
   * v0.2.1：渲染前保存用户当时的跟随状态，只有本来就在底部才回底；
   * 用户已上滚时一律不动 scrollTop。
   */
  function renderMessages() {
    if (!el.messages) return;
    const wasStick = shouldStickBottom;
    const liveArticles = new Map();
    for (const [id, view] of liveViews) liveArticles.set(id, view.article);
    const oldNodes = el.messages.querySelectorAll('.msg, .thinking');
    oldNodes.forEach((node) => node.remove());
    for (const msg of state.messages) {
      const liveArticle = msg.streaming ? liveArticles.get(msg.id) : null;
      el.messages.appendChild(liveArticle || buildMessageNode(msg));
    }
    if (state.waiting) el.messages.appendChild(thinkingNode());
    if (el.emptyState) el.emptyState.hidden = state.messages.length > 0 || state.waiting;
    if (wasStick) scrollToBottom();
  }

  /** 距消息区底部的像素数（负值表示内容还没占满一屏）。 */
  function distanceToBottom() {
    if (!el.messages) return 0;
    return el.messages.scrollHeight - el.messages.scrollTop - el.messages.clientHeight;
  }

  /** 是否位于底部附近（容差 AT_BOTTOM_PX）。 */
  function isAtBottom() {
    return distanceToBottom() <= AT_BOTTOM_PX;
  }

  /** 程序写入 scrollTop 并记录位置（供 scroll 监听区分自动跟随与用户滚动）。 */
  function writeMessagesScrollTop(value) {
    if (!el.messages) return;
    el.messages.scrollTop = value;
    programmaticScrollTop = el.messages.scrollTop;
  }

  function scrollToBottom() {
    if (!el.messages) return;
    writeMessagesScrollTop(el.messages.scrollHeight);
    shouldStickBottom = true;
    userScrolledUp = false;
  }

  /** 取消尚未执行的滚动帧（用户上滚 / done 收尾时调用，保证没有“回底”残留）。 */
  function cancelScheduledStickScroll() {
    if (scrollFrame === null) return;
    if (typeof cancelAnimationFrame === 'function') cancelAnimationFrame(scrollFrame);
    else if (typeof clearTimeout === 'function') clearTimeout(scrollFrame);
    scrollFrame = null;
  }

  /** 用户主动向上翻（滚轮向上 / 触摸下拉）：立即停止跟随并取消待执行的回底帧。 */
  function stopFollowingByUserIntent() {
    userScrolledUp = true;
    shouldStickBottom = false;
    cancelScheduledStickScroll();
  }

  /** 用户回到底部附近（向下滚 / 触摸上推）：恢复跟随；这里不写 scrollTop。 */
  function resumeFollowing() {
    userScrolledUp = false;
    shouldStickBottom = true;
  }

  /** 用 requestAnimationFrame 合并滚动，每次只写一次 scrollTop；用户上滚后不再跟随。 */
  function scheduleStickScroll() {
    // 双保险：用户明确上滚过（userScrolledUp）时绝不自动回底。
    if (!el.messages || !shouldStickBottom || userScrolledUp) return;
    if (scrollFrame !== null) return;
    const run = () => {
      scrollFrame = null;
      // 帧执行前用户可能已经上滚：再确认一次，绝不把用户拽回底部。
      if (!el.messages || !shouldStickBottom) return;
      writeMessagesScrollTop(el.messages.scrollHeight);
    };
    if (typeof requestAnimationFrame === 'function') scrollFrame = requestAnimationFrame(run);
    else scrollFrame = setTimeout(run, 16);
  }

  // =========================================================================
  // 流式消息（v0.2 §13.10：节点只建一次，delta 只 appendData）
  // =========================================================================

  /** 建流式消息节点并登记到 liveViews（不插入 DOM，由 ensureLiveView 插入）。 */
  function createLiveView(msg) {
    if (typeof document === 'undefined') return null;
    const article = document.createElement('article');
    article.className = 'msg msg-assistant msg-streaming';
    article.setAttribute('data-msg-id', msg.id);

    const head = document.createElement('div');
    head.className = 'msg-head';
    const role = document.createElement('span');
    role.className = 'msg-role';
    role.textContent = t('role.assistant');
    head.appendChild(role);
    let modeNode = null;
    if (msg.mode && MODE_IDS.includes(msg.mode)) {
      modeNode = document.createElement('span');
      modeNode.className = 'msg-mode';
      modeNode.textContent = modeLabel(msg.mode);
      head.appendChild(modeNode);
    }
    let commandNode = null;
    if (msg.command) {
      commandNode = document.createElement('span');
      commandNode.className = 'msg-mode';
      commandNode.textContent = t('msg.commandTriggered');
      head.appendChild(commandNode);
    }

    const body = document.createElement('div');
    body.className = 'msg-body';
    const liveText = document.createElement('div');
    liveText.className = 'live-text';
    const textNode = document.createTextNode(msg.text || '');
    liveText.appendChild(textNode);
    const cursor = document.createElement('span');
    cursor.className = 'stream-cursor';
    cursor.setAttribute('aria-hidden', 'true');
    body.appendChild(liveText);
    body.appendChild(cursor);

    const status = document.createElement('div');
    status.className = 'msg-status';
    status.hidden = true;
    const spinner = document.createElement('span');
    spinner.className = 'spinner';
    spinner.setAttribute('aria-hidden', 'true');
    const statusText = document.createElement('span');
    statusText.className = 'msg-status-text';
    status.appendChild(spinner);
    status.appendChild(statusText);

    article.appendChild(head);
    article.appendChild(body);
    article.appendChild(status);

    const view = {
      article,
      head,
      roleNode: role,
      modeNode,
      commandNode,
      body,
      liveText,
      textNode,
      cursor,
      status,
      statusText,
    };
    liveViews.set(msg.id, view);
    return view;
  }

  /** 确保某条流式消息有 live 节点（start 丢失时 stream 也能兜底建节点）。 */
  function ensureLiveView(msg) {
    const existing = liveViews.get(msg.id);
    if (existing && existing.article) return existing;
    const view = createLiveView(msg);
    if (!view || !el.messages) return view;
    const duplicate = findMessageNode(msg.id);
    if (duplicate) duplicate.remove();
    el.messages.appendChild(view.article);
    return view;
  }

  /** 把增量追加到唯一 live 文本节点（不解析 Markdown、不重建 DOM）。 */
  function appendLiveText(view, delta) {
    if (!view || !delta) return;
    const node = view.textNode;
    if (node && typeof node.appendData === 'function') {
      node.appendData(delta);
    } else if (view.liveText) {
      view.liveText.textContent = String(view.liveText.textContent || '') + delta;
    }
  }

  function removeThinking() {
    if (!el.messages) return;
    const thinking = el.messages.querySelector('.thinking');
    if (thinking && thinking.remove) thinking.remove();
  }

  /** done / error：用一次完整渲染替换流式节点（唯一一次 Markdown 解析）。 */
  function finishLiveMessage(msg) {
    // v0.2.1：渲染前保存用户当时的跟随状态；用户已上滚就不回底，避免 done 抢滚动。
    const wasStick = shouldStickBottom;
    const view = liveViews.get(msg.id);
    if (view) liveViews.delete(msg.id);
    if (!el.messages) return;
    removeThinking();
    const fresh = buildMessageNode(msg);
    if (view && view.article && view.article.parentNode) {
      view.article.replaceWith(fresh);
    } else {
      const old = findMessageNode(msg.id);
      if (old) old.replaceWith(fresh);
      else el.messages.appendChild(fresh);
    }
    if (el.emptyState) el.emptyState.hidden = state.messages.length > 0;
    if (wasStick) scrollToBottom();
  }

  /** 清掉不再流式的 live 视图引用（done / error 收尾时调用，避免残留）。 */
  function pruneLiveViews() {
    for (const id of Array.from(liveViews.keys())) {
      const msg = findMessage(id);
      if (!msg || !msg.streaming) liveViews.delete(id);
    }
  }

  // =========================================================================
  // 顶栏 / 设置 / 上下文
  // =========================================================================

  function applyBackendStatus(backend) {
    const info = backend && typeof backend === 'object' ? backend : { ok: false };
    state.backend = info;
    const ok = !!info.ok;
    const text = ok
      ? info.version
        ? t('backend.connectedVersion', { version: info.version })
        : t('backend.connected')
      : t('backend.disconnected');
    if (el.backendDot) el.backendDot.className = `dot ${ok ? 'dot-ok' : 'dot-off'}`;
    if (el.backendText) el.backendText.textContent = text;
    // v0.7：Header 里的 #backend-line 是紧凑状态点（#backend-text 仅屏幕阅读器可见），
    // 把完整状态写进 title 作为悬停提示。
    if (el.backendLine && typeof el.backendLine.setAttribute === 'function') {
      el.backendLine.setAttribute('title', t('backend.title', { text }));
    }
    // v0.5：Webview 设置面板已删除，不再有「后端版本」元素；版本仍在状态条文字里显示。
  }

  /**
   * 切换功能（v0.3 只有两个 mode-btn，data-mode=fill_mechanical / explain_error）。
   * DOM 里没有模式按钮（或按钮被扩展模板改名）时只更新状态，不报错。
   */
  function setMode(mode) {
    if (!MODE_IDS.includes(mode)) return;
    state.mode = mode;
    // v0.5.1：上下文行右侧的紧凑「模式」下拉；旧模板的 .mode-btn 仍兼容。
    if (el.modeSelect) el.modeSelect.value = mode;
    document.querySelectorAll('.mode-btn').forEach((btn) => {
      const active = btn.getAttribute('data-mode') === mode;
      btn.classList.toggle('active', active);
      btn.setAttribute('aria-selected', active ? 'true' : 'false');
    });
    // v0.9（§21.1）：同步持久化模式（诊断解释前先 setMode，webview 重建/宿主读取时也一致）。
    persist();
  }

  // =========================================================================
  // v0.4：平台 / 模型渲染（state.providers / state.models，PROTOCOL §16.4）
  // =========================================================================

  /** 当前平台对象（找不到时返回带 id 的占位对象，界面不崩）。 */
  function activeProvider() {
    return findProvider(state.providers, state.provider);
  }

  /** 当前平台显示名（如 DeepSeek）。 */
  function providerName() {
    const provider = activeProvider();
    return provider && (provider.label || provider.id) ? String(provider.label || provider.id) : '';
  }

  /** 平台下拉：id→label；当前平台不在注册表时补占位项（不丢当前选择）。 */
  function renderProviderOptions(providers, currentId) {
    if (!el.providerSelect) return;
    const list = Array.isArray(providers) && providers.length ? providers : FALLBACK_PROVIDERS;
    const value = currentId || DEFAULT_PROVIDER;
    const options = list.map(
      (provider) =>
        `<option value="${escapeHtml(provider.id)}">${escapeHtml(provider.label || provider.id)}</option>`
    );
    if (!list.some((provider) => provider.id === value)) {
      options.push(
        `<option value="${escapeHtml(value)}">${escapeHtml(value)}${escapeHtml(t('provider.unknownSuffix'))}</option>`
      );
    }
    el.providerSelect.innerHTML = options.join('');
    el.providerSelect.value = value;
    el.providerSelect.disabled = false;
    const current = findProvider(list, value);
    if (current) {
      el.providerSelect.setAttribute(
        'title',
        t('provider.chooseTitle', { label: current.label || current.id })
      );
    }
  }

  /** 模型下拉：来自 state.models；保留「当前 model 不在列表」的占位项。 */
  function renderModelOptions(models, currentModel) {
    if (!el.modelSelect) return;
    const list = normalizeModelList(models);
    const current = typeof currentModel === 'string' ? currentModel.trim() : '';
    const options = list.map(
      (model) => `<option value="${escapeHtml(model.id)}">${escapeHtml(model.name || model.id)}</option>`
    );
    if (current && !list.some((model) => model.id === current)) {
      options.push(
        `<option value="${escapeHtml(current)}">${escapeHtml(current)}${escapeHtml(t('models.notInListSuffix'))}</option>`
      );
    }
    el.modelSelect.innerHTML = options.join('');
    if (current) el.modelSelect.value = current;
    el.modelSelect.disabled = false;
    if (el.refreshModels) el.refreshModels.disabled = false;
    state.modelsLoading = false;
  }

  /** 切换平台后、扩展 state 回来前：模型下拉进入 loading，不自行改 model（§16.4）。 */
  function showModelLoading() {
    state.modelsLoading = true;
    if (el.modelSelect) {
      el.modelSelect.innerHTML = `<option value="">${escapeHtml(t('models.loading'))}</option>`;
      el.modelSelect.disabled = true;
    }
    if (el.refreshModels) el.refreshModels.disabled = true;
  }

  /** 有效模型列表：优先 state.models，其次注册表里的 fallback 预设。 */
  function resolveModels(config, providers, providerId) {
    const fromState = normalizeModelList(config && config.models);
    if (fromState.length) return fromState;
    const provider = findProvider(providers, providerId);
    return provider && Array.isArray(provider.models) ? normalizeModelList(provider.models) : [];
  }

  function applyConfig(config) {
    if (!config || typeof config !== 'object') return;
    state.config = config;

    if (el.versionBadge) el.versionBadge.textContent = config.version ? `v${config.version}` : '';

    // ---- v0.9（§21.3）：语言 / 模式标签 / 菜单标签 ----
    // 仅当 state 带 language 时更新（旧扩展 state 无 language → 保持恢复值/默认 zh-CN）。
    const hasLanguage = typeof config.language === 'string' && config.language.trim();
    if (hasLanguage) {
      state.language = normalizeLanguage(config.language);
    }
    // state.modeLabels / menuLabels 属于扩展当前语言；若 state 未带 language，按 zh-CN 标记，
    // 这样旧扩展在 en（持久化恢复）下仍回退本地英文标签，不会把中文标签塞进英文 UI。
    const labelLang = hasLanguage ? state.language : 'zh-CN';
    if (config.modeLabels && typeof config.modeLabels === 'object') {
      const labels = {};
      for (const key of MODE_IDS) {
        if (typeof config.modeLabels[key] === 'string' && config.modeLabels[key].trim()) {
          labels[key] = config.modeLabels[key];
        }
      }
      state.modeLabels = Object.keys(labels).length ? labels : null;
      state.modeLabelsLang = state.modeLabels ? labelLang : '';
    } else {
      state.modeLabels = null;
      state.modeLabelsLang = '';
    }
    if (config.menuLabels && typeof config.menuLabels === 'object') {
      state.menuLabels = config.menuLabels;
      state.menuLabelsLang = labelLang;
    } else {
      state.menuLabels = null;
      state.menuLabelsLang = '';
    }

    // ---- v0.4：平台 / 模型（PROTOCOL §16.4）----
    // 旧 state 没有 provider → 默认 deepseek；providers 缺失 → 只用内置 DeepSeek 兜底。
    state.providers = normalizeProviders(config.providers);
    state.provider = normalizeProviderId(config.provider);
    state.model = typeof config.model === 'string' ? config.model : '';
    renderProviderOptions(state.providers, state.provider);
    state.models = resolveModels(config, state.providers, state.provider);
    renderModelOptions(state.models, state.model);

    // v0.3：提示强度与自动 Lean 校验设置已删除（旧 state 字段忽略）；
    // v0.5：API Key / Base URL 输入、Lean 环境等设置面板元素已从 Webview 删除，
    // 这些字段（hasKey/keyPreview/baseUrl/leanEnv）不再在 Webview 渲染。
    // v0.6：平台提示行已删除，hasKey/keyPreview/baseUrl 仅保留在 state 中（供兼容），
    // API Key 与平台状态只留在 VS Code 设置/命令与错误消息中。

    // ---- v0.2：目标状态自动刷新 / 上下文来源 ----
    if (typeof config.autoGoals === 'boolean') {
      state.autoGoals = config.autoGoals;
      if (el.autoGoals) el.autoGoals.checked = config.autoGoals;
    }
    if (typeof config.autoOpenWithLeanFile === 'boolean') state.autoOpenWithLeanFile = config.autoOpenWithLeanFile;
    if (typeof config.contextSource === 'string') state.contextSource = config.contextSource;
    if (typeof config.selectedFileName === 'string') state.selectedFileName = config.selectedFileName;
    if (typeof config.selectedFileUri === 'string') {
      state.selectedFileUri = config.selectedFileUri;
      ensureSelectedFileOption();
    }

    applyBackendStatus(config.backend);
    // v0.9：语言/标签变化后统一刷新静态文案与动态区域（同时重绘消息头/按钮/机械摘要等 UI，
    // 不改写消息正文）；chips / 面板 / 诊断卡片 / 菜单 / 空状态 / 占位符都在 applyLanguage 内。
    applyLanguage();
  }

  /** 权限保底：state 先于 files 到达时，先把已选文件塞进下拉，避免显示成“跟随”。 */
  function ensureSelectedFileOption() {
    if (!el.contextFile) return;
    const uri = state.selectedFileUri || '';
    const options = el.contextFile.querySelectorAll('option');
    let found = false;
    for (const option of options) {
      if ((option.getAttribute('value') || '') === uri) {
        found = true;
        break;
      }
    }
    if (!found) {
      const option = document.createElement('option');
      option.setAttribute('value', uri);
      option.textContent = state.selectedFileName || shortPath(uri);
      el.contextFile.appendChild(option);
    }
    el.contextFile.value = uri;
  }

  // =========================================================================
  // v0.2：上下文文件列表（files 消息）
  // =========================================================================

  function renderFileOptions(message) {
    if (!el.contextFile) return;
    const files = Array.isArray(message.files) ? message.files : [];
    const hasSelectedUri = typeof message.selectedUri === 'string';
    const desired = hasSelectedUri ? message.selectedUri : state.selectedFileUri || el.contextFile.value || '';

    const options = [`<option value="">${escapeHtml(t('context.followActive'))}</option>`];
    const seen = new Set(['']);
    for (const file of files) {
      if (!file || typeof file.uri !== 'string' || !file.uri || seen.has(file.uri)) continue;
      seen.add(file.uri);
      const name = file.name || basename(file.path || file.uri);
      const label = `${file.dirty ? '● ' : ''}${name}${file.active ? t('context.activeSuffix') : ''}`;
      options.push(
        `<option value="${escapeHtml(file.uri)}" title="${escapeHtml(file.path || file.uri)}">${escapeHtml(label)}</option>`
      );
    }
    // state 里已选择的文件不在列表（例如刚打开尚未刷新）：补一个占位项，避免显示错乱
    if (desired && !seen.has(desired)) {
      seen.add(desired);
      options.push(
        `<option value="${escapeHtml(desired)}">${escapeHtml(state.selectedFileName || shortPath(desired))}</option>`
      );
    }
    el.contextFile.innerHTML = options.join('');
    el.contextFile.value = seen.has(desired) ? desired : '';
  }

  function onFiles(message) {
    state.files = Array.isArray(message.files) ? message.files.slice() : [];
    if (typeof message.selectedUri === 'string') state.selectedFileUri = message.selectedUri;
    if (state.selectedFileUri) {
      state.contextSource = 'selected_file';
      const selectedFile = state.files.find((file) => file && file.uri === state.selectedFileUri);
      if (selectedFile && selectedFile.name) state.selectedFileName = selectedFile.name;
    } else {
      state.contextSource = 'active_editor';
      const activeFile = state.files.find((file) => file && file.active);
      state.selectedFileName = activeFile && activeFile.name ? activeFile.name : '';
    }
    renderFileOptions(message);
    // v0.7：文件列表/活动文件变化后刷新 context-chip。
    renderContextChips();
  }

  // =========================================================================
  // v0.2：目标状态（goals 消息）
  // =========================================================================

  /** 从 goals 消息里取出可展示的目标纯文本：优先 rendered（去围栏），否则拼接 goals 数组。 */
  function goalsText(message) {
    if (!message || typeof message !== 'object') return '';
    const rendered = typeof message.rendered === 'string' ? stripLeanFence(message.rendered) : '';
    if (rendered) return rendered;
    const goals = Array.isArray(message.goals) ? message.goals : [];
    return goals
      .filter((goal) => typeof goal === 'string' && goal.trim())
      .map((goal) => goal.replace(/\s+$/, ''))
      .join('\n\n');
  }

  function goalsCount(message) {
    if (!message || typeof message !== 'object') return 0;
    const goals = Array.isArray(message.goals) ? message.goals : [];
    const list = goals.filter((goal) => typeof goal === 'string' && goal.trim());
    if (list.length) return list.length;
    return goalsText(message).trim() ? 1 : 0;
  }

  function setGoalsStatus(text, kind) {
    if (!el.goalsStatus) return;
    el.goalsStatus.textContent = text;
    el.goalsStatus.className = `goals-status${kind ? ` ${kind}` : ''}`;
    el.goalsStatus.title = text;
  }

  /** 扩展没有找到可查询目标的 Lean 文档（既没查询、也没带错误）时，不要显示成“失败”。 */
  function hasNoTargetDocument(message) {
    return (
      !message.loading &&
      !message.ok &&
      message.checked !== true &&
      !message.filePath &&
      !String(message.error || '').trim()
    );
  }

  function renderGoalsContent(message) {
    if (!el.goalsContent) return;
    if (message.loading) {
      el.goalsContent.innerHTML =
        '<div class="goals-hint"><span class="spinner" aria-hidden="true"></span><span>' +
        escapeHtml(t('goals.loadingHint')) +
        '</span></div>';
      return;
    }
    if (hasNoTargetDocument(message)) {
      el.goalsContent.innerHTML = `<div class="goals-hint">${escapeHtml(t('goals.noFileHint'))}</div>`;
      return;
    }
    if (!message.ok) {
      const error = String(message.error || '').trim() || t('goals.errorFallback');
      el.goalsContent.innerHTML =
        `<div class="goals-error"><span class="goals-error-text" title="${escapeHtml(error)}">${escapeHtml(error)}</span>` +
        `<button type="button" class="btn btn-ghost goals-retry" data-action="retry-goals">${escapeHtml(
          t('goals.retry')
        )}</button></div>`;
      return;
    }
    const text = goalsText(message);
    if (!text.trim()) {
      el.goalsContent.innerHTML = `<div class="goals-hint">${escapeHtml(t('goals.noGoalsHint'))}</div>`;
      return;
    }
    // 目标区用 <pre> + escapeHtml，不渲染带按钮的 Markdown（避免误触插入/应用修改）
    el.goalsContent.innerHTML = `<pre class="goals-pre">${escapeHtml(text)}</pre>`;
  }

  function renderGoalsMeta(message) {
    if (!el.goalsMeta) return;
    if (message.loading || !message.ok) {
      el.goalsMeta.textContent = '';
      return;
    }
    const pieces = [];
    const fileName = message.fileName || (message.filePath ? basename(message.filePath) : '');
    const line = Number(message.line);
    if (fileName) pieces.push(Number.isFinite(line) ? `${fileName}:${line + 1}` : fileName);
    if (message.env) pieces.push(basename(message.env));
    const elapsed = Number(message.elapsedMs);
    if (Number.isFinite(elapsed) && elapsed > 0) pieces.push(t('goals.elapsed', { time: formatSeconds(elapsed) }));
    el.goalsMeta.textContent = pieces.join(' · ');
    if (message.filePath || message.env) el.goalsMeta.title = [message.filePath, message.env].filter(Boolean).join(' · ');
    else el.goalsMeta.title = '';
  }

  /**
   * 按 state.goals / state.goalsLoading 渲染目标区（状态、内容、meta）。
   * v0.9：抽成独立函数，语言切换时 applyLanguage 重新渲染全部 goals UI。
   */
  function renderGoalsView() {
    const message = state.goals;
    const loading = state.goalsLoading === true || !!(message && message.loading === true);
    if (!message && !loading) {
      setGoalsStatus(t('goals.notQueried'), 'idle');
      if (el.goalsContent) {
        el.goalsContent.innerHTML = `<div class="goals-hint">${escapeHtml(t('goals.initialHint'))}</div>`;
      }
      if (el.goalsMeta) {
        el.goalsMeta.textContent = '';
        el.goalsMeta.title = '';
      }
      return;
    }
    if (loading) {
      setGoalsStatus(t('goals.statusLoading'), 'loading');
      renderGoalsContent({ loading: true });
      renderGoalsMeta({ loading: true });
      return;
    }
    renderGoalsContent(message);
    renderGoalsMeta(message);
    if (hasNoTargetDocument(message)) {
      setGoalsStatus(t('goals.statusNoFile'), 'idle');
      return;
    }
    if (message.ok) {
      const count = goalsCount(message);
      setGoalsStatus(count > 0 ? t('goals.statusN', { n: count }) : t('goals.statusNoGoals'), 'ok');
    } else {
      setGoalsStatus(t('goals.statusError'), 'error');
    }
  }

  function onGoals(message) {
    state.goalsLoading = message.loading === true;
    state.goals = message;
    renderGoalsView();
    renderContextChips();
  }

  // =========================================================================
  // 输入区 / 发送 / 停止
  // =========================================================================

  function autosizeInput() {
    if (!el.input) return;
    el.input.style.height = 'auto';
    const maxHeight = Math.round(window.innerHeight * 0.4);
    el.input.style.height = `${Math.min(maxHeight, Math.max(52, el.input.scrollHeight + 2))}px`;
  }

  function updateComposerState() {
    if (!el.send) return;
    const hasText = !!(el.input && el.input.value.trim());
    const generating = state.busy || state.waiting;
    el.send.disabled = generating || !hasText;
    if (state.uiA) {
      // v0.7 UI A：圆形 ↑ 发送按钮，不覆盖图标内容；只更新禁用态 / 提示与 aria-label。
      el.send.setAttribute('title', generating ? t('composer.generating') : t('composer.sendEnter'));
      el.send.setAttribute('aria-label', generating ? t('composer.generatingAria') : t('composer.send'));
      el.send.classList.toggle('generating', generating);
    } else {
      // 旧模板：按钮文字仍是「发送 / 生成中…」。
      el.send.textContent = generating ? t('composer.generatingShort') : t('composer.send');
    }
    if (el.stop) el.stop.hidden = !(state.busy && state.activeId);
  }

  /**
   * v0.5：Composer 移入模式行 / 平台模型行 / 提示后高度变化较大，
   * toast 固定在底部，按实际 composer 高度把它抬到输入区上方
   * （拿不到布局高度时用 CSS 默认值，不影响功能）。
   */
  function positionToast() {
    if (!el.toast || typeof document === 'undefined') return;
    const composer = document.querySelector('.composer');
    const height = composer && typeof composer.offsetHeight === 'number' ? composer.offsetHeight : 0;
    if (height > 0 && el.toast.style) el.toast.style.bottom = `${height + 12}px`;
  }

  function showToast(message, duration) {
    if (!el.toast || !message) return;
    positionToast();
    el.toast.textContent = String(message);
    el.toast.hidden = false;
    // 先移除再加，保证重复 toast 也有动画
    el.toast.classList.remove('show');
    if (typeof requestAnimationFrame === 'function') {
      requestAnimationFrame(() => el.toast.classList.add('show'));
    } else {
      el.toast.classList.add('show');
    }
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      el.toast.classList.remove('show');
      setTimeout(() => {
        el.toast.hidden = true;
      }, 180);
    }, Number(duration) > 0 ? Number(duration) : 3200);
  }

  function sendMessage() {
    if (!el.input || !vscodeApi) return;
    const text = el.input.value.trim();
    if (!text || state.busy || state.waiting) return;
    const mode = state.mode;
    const id = `u-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`;
    state.messages.push({ id, role: 'user', text, mode, done: true });
    if (state.messages.length > 140) state.messages = state.messages.slice(-140);
    el.input.value = '';
    state.draft = '';
    autosizeInput();
    state.waiting = true;
    state.pendingRequest = true;
    updateComposerState();
    renderMessages();
    persist();
    // v0.6 §18.1：不再发送上下文开关；选区/全量由扩展在发送时自动决定。
    vscodeApi.postMessage({ type: 'chat', text, mode });
  }

  function stopGeneration() {
    if (!vscodeApi || !state.activeId) return;
    const msg = findMessage(state.activeId);
    if (msg) {
      msg.cancelled = true;
      msg.status = t('composer.stoppingStatus');
      // 只更新状态子元素，不重建流式节点
      const view = liveViews.get(msg.id);
      if (view && view.statusText) {
        view.statusText.textContent = msg.status;
        view.status.hidden = false;
      }
      persistSoon();
    }
    vscodeApi.postMessage({ type: 'cancel', id: state.activeId });
    showToast(t('toast.stopping'));
  }

  function newSession() {
    state.messages = [];
    state.waiting = false;
    state.busy = false;
    state.activeId = null;
    liveViews.clear();
    // v0.7：新建会话时收起 ⋯ 菜单与上下文 popover，回到干净的空状态。
    closeMoreMenu();
    if (state.contextPanelOpen) {
      state.contextPanelOpen = false;
      state.contextPanelSource = '';
      renderContextPanel();
      renderContextChips();
    }
    // v0.2.1：新会话回到初始状态，同时清掉可能残留的滚动帧。
    cancelScheduledStickScroll();
    shouldStickBottom = true;
    userScrolledUp = false;
    if (el.input) el.input.value = '';
    state.draft = '';
    autosizeInput();
    renderMessages();
    updateComposerState();
    persist();
    if (vscodeApi) vscodeApi.postMessage({ type: 'newSession' });
    showToast(t('toast.newSession'));
  }

  // =========================================================================
  // 收到扩展的消息
  // =========================================================================

  function onStart(message) {
    state.waiting = false;
    let msg = findMessage(message.id);
    const isCommand = !state.pendingRequest;
    state.pendingRequest = false;
    if (!msg) {
      msg = {
        id: message.id,
        role: 'assistant',
        text: '',
        mode: message.mode || '',
        streaming: true,
        done: false,
        command: isCommand,
      };
      state.messages.push(msg);
      if (state.messages.length > 140) state.messages = state.messages.slice(-140);
    }
    msg.streaming = true;
    msg.done = false;
    msg.error = '';
    msg.status = '';
    if (message.mode) msg.mode = message.mode;
    state.busy = true;
    state.activeId = message.id;
    // 只建一次节点；之后 stream 只往里 appendData
    removeThinking();
    ensureLiveView(msg);
    if (el.emptyState) el.emptyState.hidden = true;
    updateComposerState();
    scheduleStickScroll();
    persist();
  }

  function onStream(message) {
    const msg = findMessage(message.id);
    if (!msg) return;
    if (state.waiting) {
      state.waiting = false;
      removeThinking();
    }
    const delta = String(message.text === null || message.text === undefined ? '' : message.text);
    msg.streaming = true;
    msg.done = false;
    msg.text = (msg.text || '') + delta;
    const transition = !state.busy || state.activeId !== message.id;
    state.busy = true;
    state.activeId = message.id;
    const view = ensureLiveView(msg);
    appendLiveText(view, delta);
    if (el.emptyState) el.emptyState.hidden = true;
    if (transition) updateComposerState();
    scheduleStickScroll();
    persistSoon();
  }

  function onStatus(message) {
    const msg = findMessage(message.id);
    if (!msg || msg.done) return;
    msg.status = String(message.text || '');
    const view = liveViews.get(message.id);
    if (view && view.statusText) {
      view.statusText.textContent = msg.status;
      view.status.hidden = !msg.status;
    } else {
      // 没有 live 节点（例如 Webview 重建后收到状态）：只更新状态子元素
      const node = findMessageNode(message.id);
      if (node) {
        const statusText = node.querySelector('.msg-status-text');
        if (statusText) statusText.textContent = msg.status;
      }
    }
    scheduleStickScroll();
  }

  function onDone(message) {
    state.waiting = false;
    state.busy = false;
    state.activeId = null;
    state.pendingRequest = false;
    let msg = findMessage(message.id);
    if (!msg) {
      // 兜底：找到最后一条仍在流式输出的助手消息
      for (let i = state.messages.length - 1; i >= 0; i -= 1) {
        if (state.messages[i].role === 'assistant' && state.messages[i].streaming) {
          msg = state.messages[i];
          break;
        }
      }
    }
    if (!msg && message.text !== undefined) {
      msg = { id: message.id, role: 'assistant', text: '', mode: '', done: true };
      state.messages.push(msg);
    }
    if (msg) {
      // done.text 是权威文本：覆盖流式内容；这里做唯一一次完整 Markdown 渲染
      if (typeof message.text === 'string') msg.text = message.text;
      msg.streaming = false;
      msg.done = true;
      msg.status = '';
      // v0.3：done.policy 不再使用（后端不再发送；旧字段忽略不渲染）。
      msg.lean = message.lean || null;
      msg.elapsedMs = typeof message.elapsedMs === 'number' ? message.elapsedMs : 0;
      finishLiveMessage(msg);
    } else {
      removeThinking();
      renderMessages();
    }
    // v0.2.1：流式结束，清掉待执行/残留的滚动帧与 live 引用，done 之后不再有 rAF 循环。
    cancelScheduledStickScroll();
    pruneLiveViews();
    updateComposerState();
    persist();
  }

  function onError(message) {
    state.waiting = false;
    state.busy = false;
    state.activeId = null;
    state.pendingRequest = false;
    let msg = findMessage(message.id);
    if (!msg) {
      for (let i = state.messages.length - 1; i >= 0; i -= 1) {
        if (state.messages[i].role === 'assistant' && state.messages[i].streaming) {
          msg = state.messages[i];
          break;
        }
      }
    }
    if (!msg) {
      msg = { id: message.id || `err-${Date.now()}`, role: 'assistant', text: '', mode: '', done: true };
      state.messages.push(msg);
    }
    msg.streaming = false;
    msg.done = true;
    msg.status = '';
    msg.error = String(message.message || t('msg.unknownError'));
    finishLiveMessage(msg);
    // v0.2.1：报错收尾同样清掉残留滚动帧，绝不在用户上滚时把视图拽回底部。
    cancelScheduledStickScroll();
    pruneLiveViews();
    updateComposerState();
    persist();
  }

  function onLeanResult(result) {
    state.messages.push({
      id: `lean-${Date.now()}-${Math.random().toString(36).slice(2, 5)}`,
      role: 'system',
      text: '',
      done: true,
      leanResult: result,
    });
    if (state.messages.length > 140) state.messages = state.messages.slice(-140);
    renderMessages();
    persist();
  }

  function onContextMessage(message) {
    state.context = {
      fileName: message.fileName || '',
      selectionPreview: message.selectionPreview || '',
      hasEditor: !!message.hasEditor,
    };
    // v0.7（§19.2）：扩展额外下发 hasSelection / selectionLines（未选中为 0）；
    // 旧扩展没有时由 selectionPreview 推断（parseSelectionInfo）。
    if (typeof message.hasSelection === 'boolean') state.context.hasSelection = message.hasSelection;
    if (message.selectionLines !== undefined && Number.isFinite(Number(message.selectionLines))) {
      state.context.selectionLines = Number(message.selectionLines);
    }
    if (message.selectionStartLine !== undefined && Number.isFinite(Number(message.selectionStartLine))) {
      state.context.selectionStartLine = Number(message.selectionStartLine);
    }
    if (message.selectionEndLine !== undefined && Number.isFinite(Number(message.selectionEndLine))) {
      state.context.selectionEndLine = Number(message.selectionEndLine);
    }
    // v0.2：context 消息可能带上下文文件信息（§9.3）
    if (typeof message.contextSource === 'string') state.contextSource = message.contextSource;
    if (typeof message.selectedFileName === 'string') state.selectedFileName = message.selectedFileName;
    if (typeof message.selectedFileUri === 'string') state.selectedFileUri = message.selectedFileUri;
    // v0.6：context 消息仍更新 state（无摘要 UI；选区/全量由扩展决定）。
    // v0.7：保存诊断（仅 severity=error 的卡片显示）并刷新 chips。
    // v0.9（§21.2）：诊断更新时保持选中（旧选中的 line+column+message 仍存在则跟随，否则回 0）。
    const prevErrors = errorDiagnostics(state.diagnostics);
    const prevIndex = state.diagSelectedIndex;
    state.diagnostics = normalizeDiagnostics(message.diagnostics);
    const nextErrors = errorDiagnostics(state.diagnostics);
    state.diagSelectedIndex = nextDiagSelectedIndex(prevErrors, prevIndex, nextErrors);
    renderContextChips();
    renderDiagCard();
  }

  function onEditResult(message) {
    const ok = message.ok === true;
    let text = message.message
      ? String(message.message)
      : ok
        ? t('edit.applied')
        : t('edit.notApplied');
    // 扩展的 message 里通常已经带“可 Ctrl+Z 撤销”，不要重复提示
    if (ok && !/Ctrl\+Z|撤销|undo/i.test(text)) text += t('edit.undoHint');
    showToast(text, ok ? 4200 : 3200);
  }

  function handleHostMessage(event) {
    const message = event && event.data;
    if (!message || typeof message !== 'object' || !message.type) return;
    switch (message.type) {
      case 'state':
        applyConfig(message);
        break;
      case 'start':
        onStart(message);
        break;
      case 'stream':
        onStream(message);
        break;
      case 'status':
        onStatus(message);
        break;
      case 'done':
        onDone(message);
        break;
      case 'error':
        onError(message);
        break;
      case 'leanResult':
        onLeanResult(message);
        break;
      case 'log':
        showToast(message.message);
        break;
      case 'context':
        onContextMessage(message);
        break;
      // ---- v0.2 ----
      case 'files':
        onFiles(message);
        break;
      case 'goals':
        onGoals(message);
        break;
      case 'editResult':
        onEditResult(message);
        break;
      default:
        break;
    }
  }

  // =========================================================================
  // v0.7：chips / 浮动上下文面板 / ⋯ 菜单 / 诊断卡片（PROTOCOL §19.1 / §19.2）
  // =========================================================================

  /** chip 的文字节点：新模板放在 .chip-text（.chip-label / [data-chip-text] 兼容）；否则写整个 chip。 */
  function chipTextNode(node) {
    if (!node || typeof node.querySelector !== 'function') return null;
    return node.querySelector('.chip-text, .chip-label, [data-chip-text]');
  }

  function setChipText(node, text) {
    if (!node) return;
    const label = chipTextNode(node);
    if (label) label.textContent = text;
    else node.textContent = text;
  }

  /** 当前选区信息（state.context.selectionPreview + 可选的 hasSelection/selectionLines）。 */
  function resolveSelectionInfo() {
    const ctx = state.context || {};
    return parseSelectionInfo(ctx.selectionPreview, {
      hasSelection: ctx.hasSelection,
      selectionLines: ctx.selectionLines,
      selectionStartLine: ctx.selectionStartLine,
      selectionEndLine: ctx.selectionEndLine,
    });
  }

  function goalsChipTitle(chip) {
    if (!chip) return t('chips.goalsTitleIdle');
    if (chip.state === 'error') return t('chips.goalsTitleError');
    if (chip.state === 'loading') return t('chips.goalsTitleLoading');
    if (chip.state === 'ok') {
      const count = goalsCount(state.goals);
      return count > 0 ? t('chips.goalsTitleN', { n: count }) : t('chips.goalsTitleEmpty');
    }
    return t('chips.goalsTitleIdle');
  }

  /** 渲染三枚 chip 的文案 / 高亮 / aria-expanded（context、selection、goals）。 */
  function renderContextChips() {
    const info = resolveSelectionInfo();
    if (el.selectionChip) {
      setChipText(el.selectionChip, selectionChipText(info));
      el.selectionChip.classList.toggle('selected', !!info.selected);
      el.selectionChip.classList.toggle('has-selection', !!info.selected);
      el.selectionChip.setAttribute(
        'title',
        !info.selected
          ? t('chips.selectionTitleNone')
          : info.lines > 0
            ? t('chips.selectionTitleN', { n: info.lines })
            : t('chips.selectionTitleSome')
      );
    }
    if (el.contextChip) {
      const text = contextChipText({
        fileName: state.context ? state.context.fileName : '',
        selectedFileName: state.selectedFileName,
        contextSource: state.contextSource,
        hasEditor: state.context ? state.context.hasEditor : false,
        selectionPreview: state.context ? state.context.selectionPreview : '',
        selection: info,
      });
      setChipText(el.contextChip, text);
      el.contextChip.setAttribute('title', t('chips.contextTitle', { text }));
      el.contextChip.setAttribute('aria-expanded', state.contextPanelOpen ? 'true' : 'false');
      el.contextChip.classList.toggle(
        'active',
        !!state.contextPanelOpen && state.contextPanelSource === 'context'
      );
      el.contextChip.classList.toggle('has-selection', !!info.selected);
    }
    if (el.goalsChip) {
      const chip = goalsChipText(state.goals, state.goalsLoading);
      setChipText(el.goalsChip, chip.text);
      el.goalsChip.setAttribute('title', goalsChipTitle(chip));
      el.goalsChip.setAttribute('aria-expanded', state.contextPanelOpen ? 'true' : 'false');
      el.goalsChip.classList.toggle(
        'active',
        !!state.contextPanelOpen && state.contextPanelSource === 'goals'
      );
      el.goalsChip.classList.toggle('loading', chip.state === 'loading');
      el.goalsChip.classList.toggle('ok', chip.state === 'ok' && goalsCount(state.goals) > 0);
      el.goalsChip.classList.toggle('empty', chip.state === 'ok' && goalsCount(state.goals) === 0);
      el.goalsChip.classList.toggle('error', chip.state === 'error');
    }
  }

  /** 按 state.contextPanelOpen 设置浮动面板的 hidden（默认隐藏）。 */
  function renderContextPanel() {
    if (!el.contextPanel) return;
    el.contextPanel.hidden = !state.contextPanelOpen;
    el.contextPanel.classList.toggle('open', !!state.contextPanelOpen);
  }

  /** 打开/关闭 #context-panel；打开 goals 来源时滚动到目标区。 */
  function setContextPanelOpen(open, source) {
    const next = !!open;
    const src = source === 'goals' ? 'goals' : 'context';
    if (next && isMoreMenuOpen()) closeMoreMenu();
    state.contextPanelOpen = next;
    state.contextPanelSource = next ? src : '';
    renderContextPanel();
    renderContextChips();
    persistSoon();
    if (!next) return;
    if (src === 'goals') {
      scrollGoalsIntoView();
    } else if (el.contextPanel && typeof el.contextPanel.scrollTop === 'number') {
      el.contextPanel.scrollTop = 0;
    }
  }

  /**
   * chip 点击切换：同一枚 chip 再点关闭；另一枚 chip 点击保持打开并切换来源
   * （goals-chip 打开 / 切换后滚动到目标区）。
   */
  function toggleContextPanel(source) {
    const src = source === 'goals' ? 'goals' : 'context';
    if (state.contextPanelOpen && state.contextPanelSource === src) {
      setContextPanelOpen(false);
      return;
    }
    setContextPanelOpen(true, src);
  }

  /** 把浮动面板滚动到目标区（#goals-status 所在的 .goals-head；找不到时退回 goals-content）。 */
  function scrollGoalsIntoView() {
    if (!el.contextPanel) return;
    try {
      const anchor =
        (el.goalsStatus &&
          el.goalsStatus.closest &&
          el.goalsStatus.closest('.goals-head, .goals-section, .goals-block')) ||
        el.goalsStatus ||
        el.goalsContent;
      if (anchor && typeof anchor.scrollIntoView === 'function') {
        anchor.scrollIntoView({ block: 'nearest' });
      } else if (el.goalsContent && typeof el.goalsContent.offsetTop === 'number') {
        el.contextPanel.scrollTop = Math.max(0, el.goalsContent.offsetTop - 8);
      }
    } catch (err) {
      /* 忽略：滚动失败不影响功能 */
    }
  }

  // ---- ⋯ 菜单（Header 右侧）----

  function isMoreMenuOpen() {
    return !!(el.moreMenuPanel && !el.moreMenuPanel.hidden);
  }

  function setMoreMenuOpen(open) {
    if (!el.moreMenuPanel) return;
    const next = !!open;
    el.moreMenuPanel.hidden = !next;
    el.moreMenuPanel.classList.toggle('open', next);
    if (el.moreMenu) {
      el.moreMenu.setAttribute('aria-expanded', next ? 'true' : 'false');
      el.moreMenu.classList.toggle('active', next);
    }
    // 同时只保留一个浮层：打开菜单时收起上下文面板。
    if (next && state.contextPanelOpen) {
      state.contextPanelOpen = false;
      state.contextPanelSource = '';
      renderContextPanel();
      renderContextChips();
      persistSoon();
    }
  }

  function closeMoreMenu() {
    setMoreMenuOpen(false);
  }

  function toggleMoreMenu() {
    setMoreMenuOpen(!isMoreMenuOpen());
  }

  // ---- 诊断卡片（E1：解释报错方案 1）----

  function currentErrorDiagnostics() {
    return errorDiagnostics(state.diagnostics);
  }

  /** v0.9：把 state.diagSelectedIndex 夹到 [0, errors.length-1]；无 error 时为 0。 */
  function clampDiagSelectedIndex(errors) {
    const list = Array.isArray(errors) ? errors : [];
    let index = Number(state.diagSelectedIndex);
    if (!Number.isInteger(index) || index < 0 || index >= list.length) index = 0;
    state.diagSelectedIndex = index;
    return index;
  }

  /** v0.9：当前选中错误（越界时回退第一条）。 */
  function selectedErrorDiagnostic(errors) {
    const list = Array.isArray(errors) ? errors : [];
    if (!list.length) return null;
    const index = clampDiagSelectedIndex(list);
    return list[index] || list[0];
  }

  /** v0.9：#diag-explain 的 title / aria-label —— 明确“解释这条报错”。 */
  function diagExplainTitleText(error) {
    const line = error ? Number(error.line) : 0;
    return Number.isFinite(line) && line > 0
      ? t('diag.explainTitleLine', { line })
      : t('diag.explainTitle');
  }

  /**
   * v0.9（§21.2）：填充 #diag-select 选项并同步显示/隐藏。
   * 选项顺序 = errorDiagnostics 顺序；文案「第 N 行 · message 首行截断」/「Line N · …」；
   * 仅 error 数量 > 1 时显示，1 条时隐藏（选项仍保留该条，便于测试与无障碍一致）。
   */
  function renderDiagSelect(errors, selectedIndex) {
    if (!el.diagSelect) return;
    const count = errors.length;
    el.diagSelect.innerHTML = '';
    errors.forEach((item, index) => {
      const option = document.createElement('option');
      option.value = String(index);
      option.textContent = diagOptionLabel(item);
      option.title = item.message || '';
      el.diagSelect.appendChild(option);
    });
    el.diagSelect.value = String(selectedIndex);
    el.diagSelect.hidden = count <= 1;
    el.diagSelect.setAttribute('aria-label', t('diag.selectAria'));
    el.diagSelect.setAttribute('title', t('diag.selectAria'));
  }

  /**
   * 渲染 #diag-card（v0.9 §21.2）：仅 severity=error 显示（warning 不显示、不入选项）；
   * 用 state.diagSelectedIndex 选中的错误填 #diag-title / #diag-message / #diag-explain；
   * 多错误时 #diag-select 显示全部选项且 #diag-count 显示「共 N 个报错」/「N errors」，
   * 单错误时 select 隐藏、count 为空；dismissed 签名（全部 error 集合）一致时保持隐藏；
   * 无错误时隐藏并清空 dismissed（之后同样的错误再次出现仍会提示）。
   */
  function renderDiagCard() {
    if (!el.diagCard) return;
    const errors = currentErrorDiagnostics();
    const count = errors.length;
    if (!count) {
      state.dismissedDiagSignature = '';
      state.diagSelectedIndex = 0;
      el.diagCard.hidden = true;
      if (el.diagTitle) el.diagTitle.textContent = '';
      if (el.diagMessage) el.diagMessage.textContent = '';
      if (el.diagCount) el.diagCount.textContent = '';
      if (el.diagSelect) {
        el.diagSelect.innerHTML = '';
        el.diagSelect.hidden = true;
        el.diagSelect.setAttribute('aria-label', t('diag.selectAria'));
      }
      return;
    }
    clampDiagSelectedIndex(errors);
    const signature = diagSignature(errors, count);
    if (state.dismissedDiagSignature === signature) {
      el.diagCard.hidden = true;
      return;
    }
    state.dismissedDiagSignature = '';
    const selected = errors[state.diagSelectedIndex] || errors[0];
    const titleText = diagTitleText(selected);
    if (el.diagTitle) {
      el.diagTitle.textContent = titleText;
      el.diagTitle.setAttribute('title', titleText);
    }
    if (el.diagMessage) {
      el.diagMessage.textContent = selected.message;
      el.diagMessage.setAttribute('title', selected.message);
    }
    if (el.diagCount) el.diagCount.textContent = count > 1 ? t('diag.count', { n: count }) : '';
    renderDiagSelect(errors, state.diagSelectedIndex);
    if (el.diagExplain) {
      const explainTitle = diagExplainTitleText(selected);
      el.diagExplain.textContent = t('diag.explain');
      el.diagExplain.setAttribute('title', explainTitle);
      el.diagExplain.setAttribute('aria-label', explainTitle);
    }
    if (el.diagDismiss) {
      el.diagDismiss.setAttribute('title', t('diag.dismissTitle'));
      el.diagDismiss.setAttribute('aria-label', t('diag.dismissAria'));
    }
    el.diagCard.setAttribute('data-signature', signature);
    el.diagCard.hidden = false;
  }

  /** × 关闭：记录当前全部 error 集合的签名并隐藏；诊断集合变化后卡片会重新出现。 */
  function dismissCurrentDiagnostic() {
    const errors = currentErrorDiagnostics();
    if (!errors.length) return;
    state.dismissedDiagSignature = diagSignature(errors, errors.length);
    if (el.diagCard) el.diagCard.hidden = true;
  }

  /**
   * 解释（v0.9 §21.1 / §21.2）：
   * 1) 先 setMode('explain_error')：同步 #mode-select、state.mode 并立即 persist；
   * 2) 记录全部 error 集合的 dismissed 签名并隐藏卡片；
   * 3) 发送选中那条错误的 {type:'explainDiagnostic', line, message, column}（1 基，message 原样）。
   * 不发送 chat；点击前不发起任何请求。
   */
  function explainCurrentDiagnostic() {
    const errors = currentErrorDiagnostics();
    if (!errors.length) return;
    const selected = selectedErrorDiagnostic(errors);
    if (!selected) return;
    // §21.1：先切模式（同步下拉 / state / persist），再发 explainDiagnostic。
    setMode('explain_error');
    state.dismissedDiagSignature = diagSignature(errors, errors.length);
    if (el.diagCard) el.diagCard.hidden = true;
    if (vscodeApi) {
      vscodeApi.postMessage({
        type: 'explainDiagnostic',
        line: selected.line,
        message: selected.message,
        column: selected.column,
      });
    }
  }

  // =========================================================================
  // v0.9：语言应用（applyLanguage）/ 菜单标签 / 语言切换（PROTOCOL §21.3）
  // =========================================================================

  function setNodeText(node, text) {
    if (node) node.textContent = text === null || text === undefined ? '' : String(text);
  }

  function setNodeAttr(node, name, value) {
    if (node && typeof node.setAttribute === 'function') node.setAttribute(name, value);
  }

  /** 空状态标题 / 说明 / 4 个示例（文案 + data-example 提示词）按当前语言更新。 */
  function applyEmptyStateLanguage() {
    const root = (el && el.emptyState) || (typeof document !== 'undefined' ? document.getElementById('empty-state') : null);
    if (!root) return;
    setNodeText(root.querySelector('.empty-title'), t('empty.title'));
    setNodeText(root.querySelector('.empty-text'), t('empty.text'));
    setNodeText(root.querySelector('.empty-note'), t('empty.note'));
    const examples = root.querySelectorAll('.example');
    Array.from(examples).forEach((btn, index) => {
      if (index >= 4) return;
      const n = index + 1;
      btn.textContent = t(`empty.example${n}`);
      btn.setAttribute('data-example', t(`empty.example${n}Prompt`));
    });
  }

  /** 诊断卡片静态按钮 / aria（标题、正文、count、select 由 renderDiagCard 负责）。 */
  function applyDiagStaticLanguage() {
    if (el.diagExplain) {
      if (!el.diagCard || el.diagCard.hidden) el.diagExplain.textContent = t('diag.explain');
      if (el.diagCard && el.diagCard.hidden) el.diagExplain.setAttribute('title', t('diag.explainTitle'));
    }
    if (el.diagDismiss) {
      el.diagDismiss.setAttribute('title', t('diag.dismissTitle'));
      el.diagDismiss.setAttribute('aria-label', t('diag.dismissAria'));
    }
    setNodeAttr(el.diagSelect, 'aria-label', t('diag.selectAria'));
  }

  /** context / goals 面板静态节点：说明、下拉、目标状态、自动/刷新/重试等。 */
  function applyContextPanelLanguage() {
    setNodeAttr(el.contextPanel, 'aria-label', t('context.panelAria'));
    setNodeText(el.contextHint, t('context.hint'));
    setNodeAttr(el.contextFile, 'title', t('context.fileTitle'));
    setNodeAttr(el.contextFile, 'aria-label', t('context.fileAria'));
    setNodeAttr(el.refreshFiles, 'title', t('context.refreshFiles'));
    setNodeAttr(el.refreshFiles, 'aria-label', t('context.refreshFiles'));
    if (typeof document !== 'undefined' && document.querySelector) {
      setNodeText(document.querySelector('.goals-title'), t('goals.title'));
      setNodeAttr(document.querySelector('.goals-auto'), 'title', t('goals.autoTitle'));
      setNodeText(document.querySelector('.goals-auto .switch-label'), t('goals.autoLabel'));
      // 兜底面板里的 sr-only label（无视觉文本，但屏幕阅读器可读）也按语言本地化。
      setNodeText(
        document.querySelector('.context-file-row label.sr-only, label[for="context-file"]'),
        t('context.fileAria')
      );
    }
    setNodeAttr(el.refreshGoals, 'title', t('goals.refreshTitle'));
    setNodeAttr(el.refreshGoals, 'aria-label', t('goals.refreshTitle'));
    setNodeAttr(el.autoGoals, 'aria-label', t('goals.autoAria'));
    if (el.contextFile) renderFileOptions({ files: state.files, selectedUri: state.selectedFileUri });
    renderGoalsView();
  }

  /** 模式下拉 / 旧 .mode-btn / provider/model/refresh / 输入框 / 发送停止 / 键盘提示。 */
  function applyComposerLanguage() {
    setNodeAttr(el.input, 'placeholder', t('composer.placeholder'));
    setNodeAttr(el.input, 'aria-label', t('composer.inputAria'));
    if (typeof document !== 'undefined' && document.querySelector) {
      setNodeAttr(document.querySelector('.mode-compact'), 'title', t('composer.modeTitle'));
      setNodeText(document.querySelector('.mode-compact-label'), t('composer.modeLabel'));
    }
    setNodeAttr(el.modeSelect, 'aria-label', t('composer.modeAria'));
    if (el.modeSelect) {
      const options = el.modeSelect.options ? Array.from(el.modeSelect.options) : [];
      for (const option of options) {
        const value = option.value || (option.getAttribute ? option.getAttribute('value') : '');
        if (MODE_IDS.includes(value)) option.textContent = modeLabel(value);
      }
      el.modeSelect.value = state.mode;
    }
    if (typeof document !== 'undefined' && document.querySelectorAll) {
      document.querySelectorAll('.mode-btn').forEach((btn) => {
        const mode = btn.getAttribute('data-mode') || '';
        if (MODE_IDS.includes(mode)) btn.textContent = modeLabel(mode);
      });
    }
    // 平台 / 模型 / 刷新模型
    setNodeAttr(el.providerSelect, 'aria-label', t('provider.aria'));
    if (el.providerSelect) renderProviderOptions(state.providers, state.provider);
    setNodeAttr(el.modelSelect, 'title', t('models.chooseTitle'));
    setNodeAttr(el.modelSelect, 'aria-label', t('models.chooseAria'));
    setNodeAttr(el.refreshModels, 'title', t('models.refresh'));
    setNodeAttr(el.refreshModels, 'aria-label', t('models.refresh'));
    if (el.modelSelect) {
      if (state.modelsLoading) {
        el.modelSelect.innerHTML = `<option value="">${escapeHtml(t('models.loading'))}</option>`;
      } else {
        renderModelOptions(state.models, state.model || '');
      }
    }
    setNodeText(el.stop, t('composer.stop'));
    // 键盘提示：左诊断提示 / 右 Enter 提示（旧模板只有一段时只更新键盘提示）。
    if (typeof document !== 'undefined' && document.querySelector) {
      const hint = document.querySelector('.composer-hint');
      if (hint) {
        const spans = Array.from(hint.querySelectorAll('span:not(.spacer)'));
        if (spans.length >= 2) {
          spans[0].textContent = t('composer.diagHint');
          spans[spans.length - 1].textContent = t('composer.keyboardHint');
        } else if (spans.length === 1) {
          spans[0].textContent = t('composer.keyboardHint');
        }
      }
    }
    updateComposerState();
  }

  /** 菜单 12 项文案：优先 state.menuLabels（当前语言），否则本地 I18N 兜底。 */
  function applyMenuLabels() {
    if (!el.moreMenuPanel || typeof el.moreMenuPanel.querySelectorAll !== 'function') return;
    const buttons = el.moreMenuPanel.querySelectorAll('button[data-command]');
    Array.from(buttons).forEach((btn) => {
      const command = btn.getAttribute('data-command') || '';
      const label = menuLabelFor(command, btn.textContent || '');
      if (label) btn.textContent = label;
    });
  }

  /** 语言区 active / aria-pressed 跟随 state.language（`.more-menu-lang-btn` / 任意 [data-set-language]）。 */
  function applyLanguageButtons() {
    if (typeof document === 'undefined' || !document.querySelectorAll) return;
    const buttons = document.querySelectorAll('[data-set-language]');
    Array.from(buttons).forEach((btn) => {
      const raw = normalizeLanguage(btn.getAttribute('data-set-language'));
      const active = raw === state.language;
      btn.classList.toggle('active', active);
      btn.setAttribute('aria-pressed', active ? 'true' : 'false');
    });
  }

  /** 流式节点的消息头（角色 / 模式 / 命令触发）随语言更新（live 文本节点不动）。 */
  function applyLiveViewsLanguage() {
    for (const [id, view] of liveViews) {
      if (!view || !view.article) continue;
      const msg = findMessage(id);
      setNodeText(view.roleNode, t('role.assistant'));
      const mode = msg && msg.mode;
      if (mode && MODE_IDS.includes(mode)) {
        if (!view.modeNode) {
          view.modeNode = document.createElement('span');
          view.modeNode.className = 'msg-mode';
          if (view.roleNode && view.roleNode.nextSibling) view.head.insertBefore(view.modeNode, view.roleNode.nextSibling);
          else view.head.appendChild(view.modeNode);
        }
        view.modeNode.textContent = modeLabel(mode);
      } else if (view.modeNode) {
        view.modeNode.remove();
        view.modeNode = null;
      }
      if (msg && msg.command) {
        if (!view.commandNode) {
          view.commandNode = document.createElement('span');
          view.commandNode.className = 'msg-mode';
          view.head.appendChild(view.commandNode);
        }
        view.commandNode.textContent = t('msg.commandTriggered');
      } else if (view.commandNode) {
        view.commandNode.remove();
        view.commandNode = null;
      }
    }
  }

  /**
   * v0.9（§21.3）：把当前语言应用到全部 UI。
   * 顺序：html lang / title → 静态节点（品牌、Header、空状态、context 面板、输入区、提示、菜单、
   * 语言区、诊断按钮）→ 动态区域（chips / 诊断卡片 / goals / provider-model / 消息头与按钮 /
   * 流式消息头）→ composer 状态。已渲染消息正文（text）不改写，仅重绘 UI 外壳。
   */
  function applyLanguage() {
    if (typeof document === 'undefined') return;
    const language = normalizeLanguage(state.language);
    state.language = language;
    document.documentElement.lang = language;
    document.title = t('app.title');
    // ---- 品牌 / Header ----
    if (document.querySelector) setNodeText(document.querySelector('.brand-title'), t('brand.title'));
    setNodeAttr(el.versionBadge, 'title', t('brand.versionTitle'));
    setNodeAttr(el.newSession, 'title', t('header.newSession'));
    setNodeAttr(el.newSession, 'aria-label', t('header.newSession'));
    setNodeAttr(el.moreMenu, 'title', t('header.more'));
    setNodeAttr(el.moreMenu, 'aria-label', t('header.more'));
    setNodeAttr(el.moreMenuPanel, 'aria-label', t('header.more'));
    // 旧模板（≤v0.6）残留的底部设置 / 提示词按钮若存在，文案也随语言更新（新模板走 ⋯ 菜单）。
    if (el.openSettings) setNodeText(el.openSettings, t('menu.openSettings'));
    if (el.openSystemPrompt) setNodeText(el.openSystemPrompt, t('menu.openSystemPrompt'));
    // ---- 静态区域 ----
    applyEmptyStateLanguage();
    applyMenuLabels();
    applyLanguageButtons();
    applyDiagStaticLanguage();
    applyContextPanelLanguage();
    // ---- 后端状态（无 state 时显示默认未连接）----
    applyBackendStatus(state.backend || { ok: false });
    // ---- 动态区域 ----
    renderContextChips();
    renderDiagCard();
    applyComposerLanguage();
    applyLiveViewsLanguage();
    renderMessages();
  }

  /**
   * v0.9：语言菜单点击 / 外部调用。
   * - 立即切换 state.language（乐观更新，马上重绘全部 UI 并持久化）；
   * - 关闭 ⋯ 菜单；
   * - 发送 {type:'setLanguage', language}（不发 chat；扩展写配置并回 state 校准/下发 labels）。
   */
  function chooseLanguage(rawLanguage, options) {
    const allowed = rawLanguage === 'en' || rawLanguage === 'zh-CN' || rawLanguage === 'zh';
    if (!allowed) return;
    const next = rawLanguage === 'en' ? 'en' : 'zh-CN';
    const opts = options && typeof options === 'object' ? options : {};
    closeMoreMenu();
    const changed = state.language !== next;
    state.language = next;
    if (changed) {
      // 旧语言的 host labels 立即失效 → 回退本地 I18N；扩展随后 postState 会带新语言 labels。
      applyLanguage();
      persist();
    } else {
      applyLanguageButtons();
    }
    if (!opts.silentPost && vscodeApi) {
      vscodeApi.postMessage({ type: 'setLanguage', language: next });
    }
  }

  // =========================================================================
  // 事件绑定
  // =========================================================================

  function bindEvents() {
    // 输入框
    if (el.input) {
      el.input.addEventListener('input', () => {
        state.draft = el.input.value;
        autosizeInput();
        updateComposerState();
        persistSoon();
      });
      el.input.addEventListener('keydown', (event) => {
        if (!event) return;
        if (event.key === 'Enter') {
          // 输入法组合中（中文候选）不发送
          const composing = event.isComposing === true || event.keyCode === 229;
          if (!composing) {
            const ctrl = event.ctrlKey || event.metaKey;
            // UI A：Enter 发送、Shift+Enter 换行；旧模板：仍保留 Ctrl/Cmd+Enter 发送。
            if (ctrl || (!event.shiftKey && state.uiA)) {
              event.preventDefault();
              sendMessage();
              return;
            }
          }
        }
        if (event.key === 'Escape' && state.busy) {
          stopGeneration();
        }
      });
    }

    // 发送 / 停止 / 新建会话
    if (el.send) el.send.addEventListener('click', sendMessage);
    if (el.stop) el.stop.addEventListener('click', stopGeneration);
    if (el.newSession) el.newSession.addEventListener('click', newSession);

    // ---- v0.7：Header ⋯ 菜单（开合 / 菜单项 runCommand / 外部点击 / Escape）----
    if (el.moreMenu) {
      el.moreMenu.addEventListener('click', () => {
        toggleMoreMenu();
      });
    }
    if (el.moreMenuPanel) {
      el.moreMenuPanel.addEventListener('click', (event) => {
        const target = event && event.target;
        if (!target || !target.closest) return;
        // v0.9（§21.3）：语言区按钮 —— 发 setLanguage、关闭菜单（不发 runCommand / chat）。
        const langButton = target.closest('button[data-set-language]');
        if (langButton && el.moreMenuPanel.contains(langButton)) {
          chooseLanguage(langButton.getAttribute('data-set-language') || '');
          return;
        }
        const button = target.closest('button[data-command]');
        if (!button || !el.moreMenuPanel.contains(button)) return;
        const command = button.getAttribute('data-command') || '';
        closeMoreMenu();
        if (command && vscodeApi) vscodeApi.postMessage({ type: 'runCommand', command });
      });
    }

    // ---- v0.7：chips 切换上下文 / 目标浮动面板 ----
    if (el.contextChip) el.contextChip.addEventListener('click', () => toggleContextPanel('context'));
    if (el.goalsChip) el.goalsChip.addEventListener('click', () => toggleContextPanel('goals'));

    // ---- v0.9：诊断卡片（选择报错 / 解释 / 关闭；解释前先切 explain_error 模式）----
    if (el.diagSelect) {
      el.diagSelect.addEventListener('change', () => {
        const errors = currentErrorDiagnostics();
        if (!errors.length) return;
        const next = Number(el.diagSelect.value);
        state.diagSelectedIndex =
          Number.isFinite(next) && next >= 0 && next < errors.length ? Math.floor(next) : 0;
        // 只更新选中错误与卡片内容：不发请求、不 dismiss（§21.2）。
        renderDiagCard();
      });
    }
    if (el.diagExplain) el.diagExplain.addEventListener('click', explainCurrentDiagnostic);
    if (el.diagDismiss) el.diagDismiss.addEventListener('click', dismissCurrentDiagnostic);

    // v0.5.1：紧凑模式下拉（上下文行右侧）
    if (el.modeSelect) {
      el.modeSelect.addEventListener('change', () => setMode(el.modeSelect.value));
    }
    // 兼容旧模板：两个大模式按钮（若存在）
    document.querySelectorAll('.mode-btn').forEach((btn) => {
      btn.addEventListener('click', () => setMode(btn.getAttribute('data-mode')));
    });

    // ---- v0.4：平台下拉（切平台不自行改 model，等扩展 state，§16.4）----
    if (el.providerSelect) {
      el.providerSelect.addEventListener('change', () => {
        if (!vscodeApi) return;
        const providerId = normalizeProviderId(el.providerSelect.value);
        state.provider = providerId;
        // 模型列表由扩展按新平台重新拉取；这里只进入 loading，不自行改 model
        showModelLoading();
        vscodeApi.postMessage({ type: 'setProvider', provider: providerId });
        const label = providerName() || providerId;
        showToast(t('toast.providerSwitching', { label }));
      });
    }

    // 模型
    if (el.modelSelect) {
      el.modelSelect.addEventListener('change', () => {
        if (!vscodeApi) return;
        const model = el.modelSelect.value;
        if (!model) return;
        vscodeApi.postMessage({ type: 'setModel', model });
        showToast(t('toast.modelSwitched', { model }));
      });
    }
    if (el.refreshModels) {
      el.refreshModels.addEventListener('click', () => {
        if (!vscodeApi) return;
        showToast(t('toast.refreshingModels'));
        // 刷新用当前 provider / key / base（由扩展读取）
        vscodeApi.postMessage({ type: 'refreshModels' });
      });
    }

    // ---- v0.5：设置面板已从 Webview 移除；v0.7 起 API 配置/提示词/校验改由 ⋯ 菜单与
    // VS Code 设置触发（runCommand）。旧模板若仍带底部按钮，这里仅兼容绑定。----
    // Webview 不再发送 saveKey / clearKey / setBaseUrl / checkFile；
    // openSystemPrompt / openSettings 仅旧模板按钮兼容（新模板走 runCommand）。
    if (el.openSettings) {
      el.openSettings.addEventListener('click', () => {
        if (vscodeApi) vscodeApi.postMessage({ type: 'openSettings' });
      });
    }
    if (el.openSystemPrompt) {
      el.openSystemPrompt.addEventListener('click', () => {
        if (vscodeApi) vscodeApi.postMessage({ type: 'openSystemPrompt' });
      });
    }

    // ---- v0.2：上下文文件 / 目标状态（v0.7 面板改为浮动 popover，由 chips 切换）----
    if (el.contextFile) {
      el.contextFile.addEventListener('change', () => {
        const uri = el.contextFile.value || '';
        state.selectedFileUri = uri;
        state.contextSource = uri ? 'selected_file' : 'active_editor';
        if (!uri) {
          const activeFile = state.files.find((file) => file && file.active);
          state.selectedFileName = activeFile && activeFile.name ? activeFile.name : '';
        } else {
          const selectedFile = state.files.find((file) => file && file.uri === uri);
          if (selectedFile && selectedFile.name) state.selectedFileName = selectedFile.name;
        }
        renderContextChips();
        persistSoon();
        if (vscodeApi) vscodeApi.postMessage({ type: 'selectContextFile', uri });
      });
    }
    if (el.refreshFiles) {
      el.refreshFiles.addEventListener('click', () => {
        if (!vscodeApi) return;
        showToast(t('toast.refreshingFiles'));
        vscodeApi.postMessage({ type: 'refreshFiles' });
      });
    }
    if (el.refreshGoals) {
      // loading 时不禁用刷新：用户随时可以再点一次
      el.refreshGoals.addEventListener('click', () => {
        if (!vscodeApi) return;
        showToast(t('toast.refreshingGoals'));
        vscodeApi.postMessage({ type: 'refreshGoals' });
      });
    }
    if (el.autoGoals) {
      el.autoGoals.checked = state.autoGoals !== false;
      el.autoGoals.addEventListener('change', () => {
        state.autoGoals = el.autoGoals.checked;
        persistSoon();
        if (vscodeApi) vscodeApi.postMessage({ type: 'setAutoGoals', enabled: state.autoGoals });
      });
    }
    if (el.goalsContent) {
      // 目标加载失败时的「重试」按钮（动态生成，用事件委托）
      el.goalsContent.addEventListener('click', (event) => {
        const target = event.target;
        const button = target && target.closest ? target.closest('button[data-action="retry-goals"]') : null;
        if (!button || !vscodeApi) return;
        showToast(t('toast.retryingGoals'));
        vscodeApi.postMessage({ type: 'refreshGoals' });
      });
    }

    // 示例问题（v0.8：带 data-mode 的示例先切到合法模式并同步下拉，再填入输入框；旧示例行为不变）
    document.querySelectorAll('.example').forEach((btn) => {
      btn.addEventListener('click', () => {
        if (!el.input) return;
        const dataMode = btn.getAttribute('data-mode') || '';
        if (dataMode && MODE_IDS.includes(dataMode)) setMode(dataMode);
        el.input.value = btn.getAttribute('data-example') || '';
        state.draft = el.input.value;
        autosizeInput();
        updateComposerState();
        el.input.focus();
        persistSoon();
      });
    });

    // 消息区：代码块按钮（应用修改 / 插入 / 复制）
    if (el.messages) {
      el.messages.addEventListener('click', (event) => {
        const target = event.target;
        const button = target && target.closest ? target.closest('button[data-action]') : null;
        if (!button) return;
        const codeId = button.getAttribute('data-code-id');
        const code = codeStore.get(codeId);
        if (typeof code !== 'string' || !vscodeApi) return;
        const action = button.getAttribute('data-action');
        if (action === 'copy') {
          vscodeApi.postMessage({ type: 'copy', text: code });
          showToast(t('toast.copyRequested'));
        } else if (action === 'insert') {
          vscodeApi.postMessage({ type: 'insert', code, replaceSelection: false });
        } else if (action === 'apply') {
          const messageNode = button.closest ? button.closest('[data-msg-id]') : null;
          const messageId = messageNode ? messageNode.getAttribute('data-msg-id') || '' : '';
          vscodeApi.postMessage({ type: 'applyEdit', code, messageId });
          showToast(t('toast.applyingEdit'));
        }
      });
      // ---- v0.2.1 滚动修复：用户意图优先 ----
      // scroll 监听只同步“是否在底部”这一个状态，绝不主动 schedule 回底或写 scrollTop
      // （旧实现距底 <60px 就在 scroll 里 scheduleStickScroll()，是“翻不上去/很迟钝”的主因）。
      el.messages.addEventListener(
        'scroll',
        () => {
          if (!el.messages) return;
          // v0.9：程序写入 scrollTop 触发的 scroll 事件 —— 忽略；若内容在事件派发前已增长
          // （距底 > 阈值），保持“跟随”状态不变，由下一次 delta 的 rAF 继续回底；绝不覆盖
          // 用户已明确上滚的意图（userScrolledUp）。
          if (
            programmaticScrollTop !== null &&
            Math.abs(el.messages.scrollTop - programmaticScrollTop) <= 1
          ) {
            programmaticScrollTop = null;
            if (!userScrolledUp && distanceToBottom() <= AT_BOTTOM_PX) shouldStickBottom = true;
            return;
          }
          programmaticScrollTop = null;
          if (distanceToBottom() > AT_BOTTOM_PX) {
            shouldStickBottom = false;
          } else {
            // 回到底部附近：恢复跟随（仅状态更新，滚动由下一次 delta 的 rAF 完成）
            shouldStickBottom = true;
            userScrolledUp = false;
          }
        },
        { passive: true }
      );

      // 滚轮：向上滚立即停止跟随并取消尚未执行的回底帧；在底部附近向下滚恢复跟随。
      el.messages.addEventListener(
        'wheel',
        (event) => {
          const deltaY = Number(event && event.deltaY) || 0;
          if (deltaY < 0) {
            stopFollowingByUserIntent();
          } else if (deltaY > 0 && isAtBottom()) {
            resumeFollowing();
          }
        },
        { passive: true }
      );

      // 触摸屏同理：手指下拉 = 内容上翻（停止跟随）；手指上推 = 向下翻（贴底时恢复）。
      let lastTouchY = null;
      el.messages.addEventListener(
        'touchstart',
        (event) => {
          const touch = event && event.touches && event.touches[0];
          lastTouchY = touch && typeof touch.clientY === 'number' ? touch.clientY : null;
        },
        { passive: true }
      );
      el.messages.addEventListener(
        'touchmove',
        (event) => {
          const touch = event && event.touches && event.touches[0];
          if (!touch || typeof touch.clientY !== 'number' || lastTouchY === null) return;
          const deltaY = lastTouchY - touch.clientY; // > 0 表示手指上推（向下翻）
          lastTouchY = touch.clientY;
          if (deltaY < 0) stopFollowingByUserIntent();
          else if (deltaY > 0 && isAtBottom()) resumeFollowing();
        },
        { passive: true }
      );
      el.messages.addEventListener(
        'touchend',
        () => {
          lastTouchY = null;
        },
        { passive: true }
      );
    }

    // 扩展 → webview 消息
    window.addEventListener('message', handleHostMessage);

    // ---- v0.7：⋯ 菜单的外部点击 / Escape 关闭；Escape 也关闭上下文 popover ----
    if (typeof document !== 'undefined' && typeof document.addEventListener === 'function') {
      document.addEventListener('click', (event) => {
        if (!isMoreMenuOpen()) return;
        const target = event && event.target;
        if (el.moreMenu && target && el.moreMenu.contains && el.moreMenu.contains(target)) return;
        if (el.moreMenuWrap && target && el.moreMenuWrap.contains && el.moreMenuWrap.contains(target)) return;
        if (el.moreMenuPanel && target && el.moreMenuPanel.contains && el.moreMenuPanel.contains(target)) return;
        closeMoreMenu();
      });
      document.addEventListener('keydown', (event) => {
        if (!event || event.key !== 'Escape') return;
        if (isMoreMenuOpen()) {
          closeMoreMenu();
          return;
        }
        if (state.contextPanelOpen) setContextPanelOpen(false);
      });
    }

    // 窗口尺寸变化时重新计算输入框高度
    window.addEventListener('resize', autosizeInput);

  }

  // =========================================================================
  // 启动
  // =========================================================================

  function init() {
    // v0.7：先按模板判断是否 UI A（决定 #send 圆形图标与 Enter 发送），
    // 再补齐缺失的 UI 元素（旧模板/稀疏模板兜底），最后缓存元素。
    state.uiA = detectUiA();
    ensureDiagUi();
    ensureChipsUi();
    ensureContextPanelUi();
    ensureMoreMenuUi();
    ensureLanguageUi();
    ensureProviderUi();
    ensureModeOptions();
    cacheElements();
    // v0.9（§21.3）：初始语言提示 —— 扩展 buildHtml 按当前配置语言写 <html lang>（旧模板为 zh-CN）。
    // 优先级：webview 持久化 state.language（restoreState） > 模板 <html lang> > 默认 zh-CN；
    // 宿主 state 到达后以 state.language 为准。这样 language=en 首次打开（无持久化）也不会闪中文。
    if (typeof document !== 'undefined' && document.documentElement) {
      const docLang = document.documentElement.lang;
      if (docLang === 'en' || docLang === 'zh-CN') state.language = normalizeLanguage(docLang);
    }
    restoreState();

    // v0.7：浮动面板 / ⋯ 菜单 / chips / 诊断卡片初始态（面板默认 hidden）
    renderContextPanel();
    setMoreMenuOpen(false);

    // v0.4：初始 state 未到时显示默认 DeepSeek + 平台预设模型（PROTOCOL §16.4）
    state.provider = normalizeProviderId(state.provider);
    state.providers = normalizeProviders(state.providers);
    state.model = typeof state.model === 'string' ? state.model : '';
    renderProviderOptions(state.providers, state.provider);
    const initialProvider = findProvider(state.providers, state.provider);
    state.models = normalizeModelList(initialProvider && initialProvider.models);
    renderModelOptions(state.models, '');

    // 恢复消息 / 草稿 / 模式（v0.5：设置面板已删除，没有需要恢复的设置开关）
    if (el.input) {
      el.input.value = state.draft;
      autosizeInput();
    }
    // v0.3：只有一个「模式」状态（两个 mode-btn）；没有这些 DOM 元素时 setMode 只更新状态，不报错。
    setMode(state.mode);
    // v0.9（§21.3）：按恢复/默认语言应用全部静态与动态 UI（含品牌、菜单、空状态、chips、
    // 诊断卡片、goals/context、输入区、消息头/按钮、流式消息头等）。
    applyLanguage();
    bindEvents();
    if (vscodeApi) vscodeApi.postMessage({ type: 'ready' });
  }

  // Node 单测环境：只导出纯函数；浏览器环境才初始化 DOM
  if (typeof module !== 'undefined' && module.exports) {
    module.exports = {
      escapeHtml,
      renderMarkdown,
      formatSeconds,
      shortPath,
      MODE_LABELS,
      DEFAULT_MODE,
      normalizeMode,
      mechanicalText,
      stripLeanFence,
      basename,
      // ---- v0.4 平台 / 模型 ----
      DEFAULT_PROVIDER,
      FALLBACK_PROVIDERS,
      normalizeProviderId,
      normalizeModelList,
      normalizeProviders,
      findProvider,
      // ---- v0.7 诊断卡片 / chips ----
      normalizeDiagnostics,
      errorDiagnostics,
      diagSignature,
      parseSelectionInfo,
      selectionChipText,
      contextChipText,
      goalsChipText,
      // ---- v0.9 语言 / 诊断选择 ----
      DEFAULT_LANGUAGE,
      SUPPORTED_LANGUAGES,
      normalizeLanguage,
      I18N,
      t,
      MODE_IDS,
      MODE_LABELS_BY_LANG,
      modeLabelFor,
      diagErrorKey,
      sameDiagError,
      nextDiagSelectedIndex,
      firstLineText,
      truncateText,
      diagOptionLabel,
      diagTitleText,
      MENU_COMMAND_KEYS,
    };
  }
  // 浏览器环境：暴露只读测试/调试入口（不改变任何行为）。
  if (typeof window !== 'undefined') {
    window.__leanCoach = {
      state,
      t,
      I18N,
      MODE_IDS,
      MODE_LABELS,
      MODE_LABELS_BY_LANG,
      modeLabelFor,
      normalizeLanguage,
      errorDiagnostics,
      normalizeDiagnostics,
      diagSignature,
      diagErrorKey,
      diagOptionLabel,
      diagTitleText,
      nextDiagSelectedIndex,
      selectionChipText,
      contextChipText,
      goalsChipText,
      mechanicalText,
      applyLanguage,
      chooseLanguage,
    };
  }
  if (typeof document !== 'undefined') {
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', init);
    } else {
      init();
    }
  }
})();
