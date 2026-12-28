'use strict';
/**
 * Lean 证明助手 —— VS Code 扩展入口（CommonJS，无构建、无第三方依赖）。
 *
 * 设计原则（见 docs/PROTOCOL.md §9）：
 *  - JS 只做 VS Code 集成与界面：进程管理、命令、密钥、编辑器交互、webview 消息桥接；
 *    所有业务逻辑（提示词、模型调用、机械步骤判定、Lean 校验）都在 Python 后端。
 *  - 后端按需懒启动：激活扩展只注册命令与视图，不 spawn 进程；
 *    用户打开聊天面板 / 首次请求时才启动，并 ping 显示版本。
 *  - 后端 stdout 是 JSONL 协议；扩展为每个请求生成 `r-N` id，维护 pending Map。
 *  - 聊天历史保存在扩展内存（webview 被销毁重建后仍可用于后续请求）；
 *    webview 自己用 setState/getState 恢复消息列表与草稿。
 *
 * 依赖：仅 vscode、child_process、readline、path、fs、os、crypto。
 */

const vscode = require('vscode');
const cp = require('child_process');
const readline = require('readline');
const path = require('path');
const fs = require('fs');
const os = require('os');
const crypto = require('crypto');
const url = require('url');

// ---------------------------------------------------------------------------
// 常量
// ---------------------------------------------------------------------------

const OUTPUT_NAME = 'Lean 证明助手';
/** 兜底版本号：正常从 package.json 读取；packageJSON 缺失时用它（v0.9.0）。 */
const EXTENSION_VERSION = '0.9.0';
/** v0.9（§21.3）界面语言：简体中文（默认）/ English。 */
const SUPPORTED_LANGUAGES = ['zh-CN', 'en'];
const DEFAULT_LANGUAGE = 'zh-CN';

/**
 * 归一化语言（§21.3）：zh-CN / en；其它值（含缺失/空串）回退 zh-CN。
 * 宽容接受 zh / zh-Hans / en-US / english 等写法（设置里手写或旧值），返回值始终是枚举内的值。
 */
function normalizeLanguage(raw) {
  const value = String(raw === undefined || raw === null ? '' : raw)
    .trim()
    .toLowerCase();
  if (value === 'en' || value === 'en-us' || value === 'en-gb' || value === 'english') return 'en';
  if (
    value === 'zh-cn' ||
    value === 'zh' ||
    value === 'zh-hans' ||
    value === 'chinese' ||
    value === '中文' ||
    value === '简体中文'
  ) {
    return 'zh-CN';
  }
  return DEFAULT_LANGUAGE;
}

/** 按语言挑文案：en 用英文，其余（含未知 → zh-CN）用中文（默认中文原文保持 v0.8 不变）。 */
function tr(language, zh, en) {
  return normalizeLanguage(language) === 'en' ? en : zh;
}

const DEFAULT_PROVIDER = 'deepseek';
/** v0.3 及更早版本的“单一 Key”：激活时迁移到 leanProofCoach.apiKey.deepseek（§16.4）。 */
const LEGACY_SECRET_KEY = 'leanProofCoach.apiKey';
/** v0.4 分平台 Key 的 SecretStorage 前缀：leanProofCoach.apiKey.<provider>（§16.4）。 */
const SECRET_KEY_PREFIX = 'leanProofCoach.apiKey.';
const VIEW_ID = 'leanProofCoach.chat';
const VIEW_CONTAINER_ID = 'leanProofCoach';

/**
 * v0.7（§19.1）Header ⋯ 菜单：分组按钮（`button[data-command]`，组间用分隔线）。
 * 菜单按钮的命令必须与 WEBVIEW_COMMAND_ALLOWLIST 一致（同一份来源，避免菜单与白名单漂移）。
 * 顺序：API 配置 → 设置/提示词/上下文 → 定理查询 / 校验与后端维护。
 * v0.8（§20.3）：新增「查询定理名称…」（leanProofCoach.lookupTheorem），放在第三组首位；
 * 既有菜单项的相对顺序与语义保持不变。
 * v0.9（§21.3）：每个菜单项带中英标签（label 中文默认 / label_en 英文）；
 * postState.menuLabels 按当前语言下发 12 项标签，Webview 据此更新菜单文案。
 */
const MORE_MENU_GROUPS = [
  [
    { command: 'leanProofCoach.setApiKey', label: '设置 API Key…', label_en: 'Set API Key…' },
    { command: 'leanProofCoach.clearApiKey', label: '清除 API Key', label_en: 'Clear API Key' },
    {
      command: 'leanProofCoach.codexLogin',
      label: '登录 Codex（订阅）…',
      label_en: 'Sign in to Codex (Subscription)…',
    },
    {
      command: 'leanProofCoach.codexStatus',
      label: '查看 Codex 登录状态',
      label_en: 'Check Codex Sign-in Status',
    },
  ],
  [
    {
      command: 'leanProofCoach.openSettings',
      label: '打开 VS Code 设置',
      label_en: 'Open VS Code Settings',
    },
    {
      command: 'leanProofCoach.openSystemPrompt',
      label: '打开系统提示词',
      label_en: 'Open System Prompt',
    },
    {
      command: 'leanProofCoach.openPromptFiles',
      label: '选择提示词文件…',
      label_en: 'Open Prompt Files…',
    },
    {
      command: 'leanProofCoach.selectContextFile',
      label: '选择上下文文件…',
      label_en: 'Select Context File…',
    },
  ],
  [
    {
      command: 'leanProofCoach.lookupTheorem',
      label: '查询定理名称…',
      label_en: 'Look Up Theorem Names…',
    },
    {
      command: 'leanProofCoach.checkFile',
      label: '用 Lean 校验当前文件',
      label_en: 'Check Current File with Lean',
    },
    { command: 'leanProofCoach.restartBackend', label: '重启后端', label_en: 'Restart Backend' },
    { command: 'leanProofCoach.showOutput', label: '查看后端日志', label_en: 'View Backend Log' },
  ],
];
/** ⋯ 菜单里全部命令 id（12 个）。 */
const MORE_MENU_COMMANDS = MORE_MENU_GROUPS.reduce(
  (all, group) => all.concat(group.map((item) => item.command)),
  []
);
/**
 * v0.7（§19.1/§19.2）：Webview `runCommand` 白名单。
 * 只允许 `leanProofCoach.` 前缀且在白名单内的命令（菜单 12 个 + 2 个安全命令：打开面板 / 刷新目标状态）；
 * 绝不执行任意命令，也不允许会直接消耗 token 或修改文件的命令（fillDirtyWork / fixErrors / applyEdit 等）。
 */
const WEBVIEW_COMMAND_ALLOWLIST = MORE_MENU_COMMANDS.concat([
  'leanProofCoach.openChat',
  'leanProofCoach.refreshGoals',
]);

/** 菜单项当前语言文案：en 用 label_en（缺省回退 label），zh 用 label。 */
function moreMenuLabel(item, language) {
  if (!item) return '';
  return normalizeLanguage(language) === 'en'
    ? item.label_en || item.label || ''
    : item.label || item.label_en || '';
}

/** 12 个菜单 command → 当前语言标签（键顺序与 MORE_MENU_GROUPS 一致；供 state.menuLabels 下发）。 */
function moreMenuLabels(language) {
  const lang = normalizeLanguage(language);
  const labels = {};
  for (const group of MORE_MENU_GROUPS) {
    for (const item of group) labels[item.command] = moreMenuLabel(item, lang);
  }
  return labels;
}

/**
 * v0.3 两种功能模式（§15.1）+ v0.8 第三模式「定理名称查询」（§20.3）：
 * id 与后端 modes.py 一致，label 用于界面与消息；顺序即 `#mode-select` 的选项顺序。
 */
const MODE_IDS = ['fill_mechanical', 'explain_error', 'mathlib_lookup'];
/** v0.9（§21.3）：三模式标签按语言区分（zh-CN 默认保持 v0.8 原文）。 */
const MODE_LABELS_I18N = {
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
/** 中文模式标签（v0.8 兼容导出；当前语言标签请用 modeLabelsFor(language) / state.modeLabels）。 */
const MODE_LABELS = MODE_LABELS_I18N['zh-CN'];
const DEFAULT_MODE = 'fill_mechanical';

/** 当前语言的三模式标签（副本，避免调用方改到常量）。 */
function modeLabelsFor(language) {
  return Object.assign({}, MODE_LABELS_I18N[normalizeLanguage(language)]);
}

/**
 * 旧版（≤0.2.1）mode id → v0.3 mode id（§15.5：旧 mode 一律忽略并按此回退）。
 * 旧的“修报错”对应新的“解释 Lean 报错”，其余旧模式统一回退到“补充机械步骤”。
 */
const LEGACY_MODE_MAP = {
  nl2lean: 'fill_mechanical',
  outline: 'fill_mechanical',
  dirty_work: 'fill_mechanical',
  hint: 'fill_mechanical',
  fix_error: 'explain_error',
  explain: 'fill_mechanical',
};

/** 归一化 mode：新 id 原样返回；旧 id 按映射表；未知/缺失值回退默认模式（§15.5）。 */
function normalizeMode(rawMode) {
  const mode = String(rawMode === undefined || rawMode === null ? '' : rawMode).trim();
  if (MODE_IDS.includes(mode)) return mode;
  if (Object.prototype.hasOwnProperty.call(LEGACY_MODE_MAP, mode)) return LEGACY_MODE_MAP[mode];
  return DEFAULT_MODE;
}

// ---------------------------------------------------------------------------
// v0.4（§16）多平台辅助函数（纯函数，便于 mock 单测）
// ---------------------------------------------------------------------------

/** 平台注册表列表（传入非法值时退回内置 fallback，绝不返回空数组）。 */
function providerList(providers) {
  if (Array.isArray(providers) && providers.length) return providers;
  return PROVIDER_FALLBACKS;
}

/** 归一化 provider id：trim + 小写；不在注册表内时回退默认平台。 */
function normalizeProviderId(raw, providers) {
  const list = providerList(providers);
  const id = String(raw === undefined || raw === null ? '' : raw).trim().toLowerCase();
  if (id && list.some((item) => item && item.id === id)) return id;
  if (list.some((item) => item && item.id === DEFAULT_PROVIDER)) return DEFAULT_PROVIDER;
  return (list[0] && list[0].id) || DEFAULT_PROVIDER;
}

/** 当前平台的 SecretStorage key 名（§16.4：leanProofCoach.apiKey.<provider>）。 */
function secretKeyFor(provider) {
  const raw = String(provider === undefined || provider === null ? '' : provider)
    .trim()
    .toLowerCase();
  const safe = /^[a-z0-9_-]+$/.test(raw) ? raw : DEFAULT_PROVIDER;
  return `${SECRET_KEY_PREFIX}${safe}`;
}

/** 在注册表里找平台定义；找不到时退回默认平台（绝不返回 undefined）。 */
function findProvider(providerId, providers) {
  const list = providerList(providers);
  const id = String(providerId === undefined || providerId === null ? '' : providerId)
    .trim()
    .toLowerCase();
  return (
    list.find((item) => item && item.id === id) ||
    list.find((item) => item && item.id === DEFAULT_PROVIDER) ||
    list[0] ||
    PROVIDER_FALLBACKS[0]
  );
}

/** 归一化模型列表：接受字符串或 {id,name}，去重并补显示名。 */
function toModelOptions(models) {
  const list = Array.isArray(models) ? models : [];
  const out = [];
  const seen = new Set();
  for (const item of list) {
    let id = '';
    let name = '';
    if (typeof item === 'string') {
      id = item.trim();
    } else if (item && typeof item === 'object') {
      id = String(item.id || '').trim();
      name = String(item.name || '').trim();
    }
    if (!id || seen.has(id)) continue;
    seen.add(id);
    out.push({ id, name: name || MODEL_NAME_OVERRIDES[id] || id });
  }
  return out;
}

/** 某平台的 fallback/预设模型（[{id,name}]）。 */
function modelsForProvider(providerId, providers) {
  return toModelOptions(findProvider(providerId, providers).models);
}

/** 某平台的默认/首个模型 id（无预设时为空串，例如自定义平台）。 */
function defaultModelForProvider(providerId, providers) {
  const models = modelsForProvider(providerId, providers);
  return models.length ? models[0].id : '';
}

/** 平台默认 Base URL（custom 为空串）。 */
function providerDefaultBaseUrl(providerId, providers) {
  return sanitizeBaseUrl(findProvider(providerId, providers).defaultBaseUrl);
}

/** 平台界面标签。 */
function providerLabel(providerId, providers) {
  const label = findProvider(providerId, providers).label;
  return String(label || providerId || DEFAULT_PROVIDER);
}

/**
 * v0.9（§21.3）扩展对话框/通知里的平台显示名：en 时把内置中文平台名换成自然英文
 * （注册表 label 仍原样用于 state / Webview；DeepSeek / OpenAI / Anthropic 本身即英文）。
 */
const PROVIDER_LABEL_EN = {
  gemini: 'Google Gemini (OpenAI-compatible)',
  custom: 'Custom (OpenAI-compatible)',
  codex: 'Codex (ChatGPT Subscription)',
};
function providerDisplayLabel(providerId, providers, language) {
  const label = providerLabel(providerId, providers);
  if (normalizeLanguage(language) !== 'en') return label;
  const id = normalizeProviderId(providerId, providers);
  return PROVIDER_LABEL_EN[id] || label;
}

/**
 * v0.6（§18.2）：该平台是否需要 API Key。
 * Codex（ChatGPT 订阅）使用本机 Codex CLI 的 ChatGPT 登录额度，不需要 API Key；
 * 其余平台默认需要（可用空 Key 回退环境变量 / .env，但 UI/命令仍按“需要 Key”处理）。
 */
function providerRequiresKey(providerId, providers) {
  const entry = findProvider(providerId, providers);
  if (entry && typeof entry.requiresKey === 'boolean') return entry.requiresKey;
  return !!(entry && entry.id !== 'codex');
}

/** 归一化 Base URL：去空白与末尾多余的 /（空串表示“用平台默认”）。 */
function sanitizeBaseUrl(raw) {
  return String(raw === undefined || raw === null ? '' : raw)
    .trim()
    .replace(/\/+$/, '');
}

/**
 * 平台定义归一化：同时接受后端 snake_case（§16.2）与内置 camelCase fallback，
 * 统一成 state/内部使用的
 * `{id,label,protocol,defaultBaseUrl,requiresBaseUrl,requiresKey,models:[{id,name}]}`。
 * v0.6（§18.2）：支持第 6 个平台 codex（protocol="codex"，requires_key=false）。
 */
function normalizeProviderEntry(raw) {
  if (!raw || typeof raw !== 'object') return null;
  const id = String(raw.id || '').trim().toLowerCase();
  if (!id) return null;
  const requiresRaw = raw.requires_base_url !== undefined ? raw.requires_base_url : raw.requiresBaseUrl;
  const requiresKeyRaw = raw.requires_key !== undefined ? raw.requires_key : raw.requiresKey;
  const protocolRaw = String(raw.protocol || (id === 'codex' ? 'codex' : 'openai')).trim().toLowerCase();
  let protocol = 'openai';
  if (protocolRaw === 'anthropic') protocol = 'anthropic';
  else if (protocolRaw === 'codex') protocol = 'codex';
  return {
    id,
    label: String(raw.label || id),
    protocol,
    defaultBaseUrl: sanitizeBaseUrl(
      raw.default_base_url !== undefined ? raw.default_base_url : raw.defaultBaseUrl
    ),
    requiresBaseUrl: requiresRaw === true,
    // 缺省：codex 不需要 Key，其余平台需要；后端显式返回 requires_key 时以它为准
    requiresKey: requiresKeyRaw === undefined ? id !== 'codex' : requiresKeyRaw !== false,
    models: toModelOptions(raw.models),
  };
}

/** 平台注册表整体归一化（非法条目丢弃；空列表由调用方回退内置 fallback）。 */
function normalizeProviderList(providers) {
  const list = Array.isArray(providers) ? providers : [];
  return list.map((item) => normalizeProviderEntry(item)).filter((item) => item && item.id);
}

/** 后端 providers 结果（snake_case，§16.2）→ 扩展内部/state 结构（兼容 camelCase）。 */
function mapProviderFromBackend(raw) {
  return normalizeProviderEntry(raw);
}

/**
 * v0.4（§16.1）：平台注册表的内置兜底。
 * 正常情况以后端 `providers` 请求结果为准（Python 是唯一数据源）；后端未连上/旧后端时用这份。
 * 字段名与后端一致（snake_case），经 mapProviderFromBackend 归一化后进入 controller.providers / state。
 */
const PROVIDER_FALLBACKS = [
  {
    id: 'deepseek',
    label: 'DeepSeek',
    protocol: 'openai',
    defaultBaseUrl: 'https://api.deepseek.com',
    requiresBaseUrl: false,
    requiresKey: true,
    models: ['deepseek-flash', 'deepseek-v4-pro'],
  },
  {
    id: 'openai',
    label: 'OpenAI (GPT)',
    protocol: 'openai',
    defaultBaseUrl: 'https://api.openai.com/v1',
    requiresBaseUrl: false,
    requiresKey: true,
    models: ['gpt-4o', 'gpt-4o-mini', 'gpt-4.1', 'o4-mini'],
  },
  {
    id: 'anthropic',
    label: 'Anthropic (Claude)',
    protocol: 'anthropic',
    defaultBaseUrl: 'https://api.anthropic.com',
    requiresBaseUrl: false,
    requiresKey: true,
    models: ['claude-sonnet-4-5', 'claude-opus-4-1', 'claude-haiku-4-5'],
  },
  {
    id: 'gemini',
    label: 'Google Gemini（OpenAI 兼容）',
    protocol: 'openai',
    defaultBaseUrl: 'https://generativelanguage.googleapis.com/v1beta/openai',
    requiresBaseUrl: false,
    requiresKey: true,
    models: ['gemini-2.5-pro', 'gemini-2.5-flash'],
  },
  {
    id: 'custom',
    label: '自定义（OpenAI 兼容）',
    protocol: 'openai',
    defaultBaseUrl: '',
    requiresBaseUrl: true,
    requiresKey: true,
    models: [],
  },
  {
    // v0.6（§18.2）：第 6 个平台，使用本机 Codex CLI 的 ChatGPT 登录（订阅额度），无需 API Key
    id: 'codex',
    label: 'Codex（ChatGPT 订阅）',
    protocol: 'codex',
    defaultBaseUrl: '',
    requiresBaseUrl: false,
    requiresKey: false,
    models: [{ id: 'default', name: '默认（Codex 自动选择）' }],
  },
];

/** 模型 id → 界面显示名（仅用于美化，未知 id 原样显示）。 */
const MODEL_NAME_OVERRIDES = {
  'deepseek-flash': 'DeepSeek-V4.1-Flash',
  'deepseek-v4-pro': 'DeepSeek-V4-Pro',
  default: '默认（Codex 自动选择）',
};

/** 后端不可用时界面仍要能选模型，所以内置当前平台（默认 DeepSeek）的 fallback 预设。 */
const DEFAULT_MODELS = toModelOptions(PROVIDER_FALLBACKS[0].models);

const REQUEST_TIMEOUT_MS = 30000; // 普通请求（ping 除外，另有 15s；check_lean 另算）
const CHAT_TIMEOUT_MS = 300000; // chat：5 分钟
const PING_TIMEOUT_MS = 15000; // 启动后 ping
const LEAN_CHECK_TIMEOUT_MS = 240000; // Lean 校验：后端默认 180s 超时，扩展侧留余量
const MAX_RESTART_FAILURES = 3; // 连续启动失败 3 次后停止自动重启
const MAX_HISTORY_MESSAGES = 200; // 扩展内存里最多保留的消息条数
const MAX_DIAGNOSTICS_IN_CONTEXT = 50; // 发给后端的诊断条数上限

// ---- v0.6（§18.2）Codex 订阅额度：ChatGPT.app 内置 CLI / 登录状态检查 ----
const CODEX_BUILTIN_PATH =
  '/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex';
const CODEX_LOGIN_STATUS_TIMEOUT_MS = 10000; // `codex login status` 快速检查超时（10s）
const CODEX_COMMON_PATHS = [
  '/opt/homebrew/bin/codex',
  '/usr/local/bin/codex',
  path.join(os.homedir(), '.local', 'bin', 'codex'),
  path.join(os.homedir(), '.npm-global', 'bin', 'codex'),
  path.join(os.homedir(), '.bun', 'bin', 'codex'),
];

// ---- v0.2（§13）常量 ----
const AUTO_OPEN_DELAY_MS = 150; // 打开 Lean 文件后自动聚焦聊天面板的延迟
const GOALS_DEBOUNCE_MS = 450; // 目标状态刷新防抖（§13.6：400–600ms）
const GOALS_REQUEST_TIMEOUT_MS = 120000; // lsp_goals 扩展侧超时（首次加载 Mathlib 可能十几秒到一分钟）
const MAX_MESSAGE_CONTEXTS = 20; // 聊天上下文快照保留条数（供 applyEdit 按 messageId 找回目标文件）
const MAX_DIFF_LINES = 1500; // 行级 diff 规模上限，超过退化为“公共前后缀 + 单段替换”
const MAX_DIFF_CHANGED_LINES = 400; // 单次 applyEdit 新增/删除行数上限，超过要二次确认
const MAX_DIFF_HUNKS = 60; // 单次 applyEdit 替换片段上限，超过要二次确认

// ---- v0.2.1 修复常量（用户实测反馈：应用修改误整文件替换 / 应用后未校验） ----
const FULL_FILE_MIN_SIMILARITY = 0.55; // full-file 策略最低行级相似度：不能仅凭“带顶格 import”就当完整文件（根因修复）
const FULL_FILE_MAX_DELETE_RATIO = 0.4; // full-file 最多删除/替换原文件 40% 的非空行，超过直接拒绝应用
const DECLARATION_STRONG_CONFIRM_RATIO = 0.6; // declaration 替换范围覆盖原文件 60% 行以上时二次强确认
const WHOLE_FILE_SMALL_CODE_RATIO = 0.4; // 替换范围覆盖整个文件、但代码行数不足原文件 40% 时直接拒绝
const FIX_AFTER_APPLY_MAX_ERRORS = 20; // 应用后校验失败 → 自动修复 prompt 里最多列出的错误条数

const SELFTEST_GOALS_FILE = '/tmp/lean-coach-selftest-goals.lean'; // selftest 用的临时 Lean 文件
const SELFTEST_GOALS_CONTENT =
  'import Mathlib\n\nexample (a b : ℕ) (h : a = b) : b = a := by\n  sorry\n';
const SELFTEST_GOALS_LINE = 3; // `sorry` 所在行（0 基）
const SELFTEST_GOALS_CHARACTER = 2; // `sorry` 缩进两格（0 基列）

/** applyEdit 策略的中文标签（§13.9；默认语言，保持 v0.8 兼容）。 */
const STRATEGY_LABELS = {
  'full-file': '整文件最小 diff',
  declaration: '替换同名声明',
  selection: '替换选区',
  insert: '插入代码',
  none: '无',
};

/** applyEdit 策略的英文标签（v0.9，§21.3）。 */
const STRATEGY_LABELS_EN = {
  'full-file': 'Full-file minimal diff',
  declaration: 'Replace same-name declaration',
  selection: 'Replace selection',
  insert: 'Insert code',
  none: 'None',
};

/** 当前语言的 applyEdit 策略标签。 */
function strategyLabelsFor(language) {
  return normalizeLanguage(language) === 'en' ? STRATEGY_LABELS_EN : STRATEGY_LABELS;
}

/**
 * 右键菜单 / 命令面板触发时自动发送给模型的提问文本（上下文由 context 字段带上）。
 * v0.9（§21.3）：COMMAND_PROMPTS 保持中文默认（v0.8 原文，兼容旧测试/调用）；
 * 英文在 COMMAND_PROMPTS_EN；按语言取用请调用 commandPrompt(mode, language)。
 */
const COMMAND_PROMPTS = {
  fill_mechanical:
    '请补全当前 Lean 文件中的机械性 sorry：能直接编译通过、且单个洞的证明不超过 10 行的机械步骤直接补上；' +
    '非机械的洞保留 sorry 并用中文 TODO 说明原因。输出完整的修改后文件（保留 import 与其他内容）。',
  explain_error:
    '请根据当前 Lean 报错解释根因（是缺了哪个假设、类型不匹配，还是条件顺序/量词作用域错等），给出修改建议；' +
    '仍需证明的条件用 have ... := by sorry 表示并留空证明，不要直接给出报错处的完整证明。',
  mathlib_lookup:
    '请根据我的自然语言描述查询最匹配的 Mathlib 定理名称，并给出候选定理名、定理内容（类型陈述）、模块、匹配理由以及是否本地核实；' +
    '回答前先用 mathlib-query 查证，不要编造定理名。',
};

/** v0.9（§21.3）：英文命令提示词（与中文版规则对齐）。 */
const COMMAND_PROMPTS_EN = {
  fill_mechanical:
    'Please fill in the mechanical `sorry`s in the current Lean file: fill in any hole that is a mechanical step which compiles directly and whose proof takes no more than 10 lines; ' +
    'keep non-mechanical holes as `sorry` with a TODO comment explaining why. Output the complete modified file (preserving imports and all other content).',
  explain_error:
    'Explain the root cause of the current Lean error(s) (e.g. a missing hypothesis, a type mismatch, or wrong condition order / quantifier scope) and suggest how to fix them; ' +
    'for conditions that still need proof, use `have ... := by sorry` and leave the proof blank; do not provide a complete proof for the error site.',
  mathlib_lookup:
    'Based on my natural-language description, look up the best-matching Mathlib theorem names. For each candidate, report the name, its type, module, why it matches, and whether it is locally verified; ' +
    'use the mathlib-query block to verify names before answering and do not make up theorem names.',
};

/** 按语言取命令提示词（未知 mode 返回空串；调用方自行决定回退）。 */
function commandPrompt(mode, language) {
  const key = String(mode === undefined || mode === null ? '' : mode);
  const map = normalizeLanguage(language) === 'en' ? COMMAND_PROMPTS_EN : COMMAND_PROMPTS;
  return map[key] || '';
}

// ---------------------------------------------------------------------------
// 全局状态（deactivate 用）
// ---------------------------------------------------------------------------

/** @type {vscode.OutputChannel|null} */
let outputChannel = null;
/** @type {LeanCoachController|null} */
let activeController = null;
/** @type {Array<{dispose?: Function}>} v0.7（§19.2）：激活期间注册的扩展级事件订阅（deactivate 兜底释放） */
let activeEventDisposables = [];

/** 释放激活期间注册的扩展级事件订阅（幂等；真实 VS Code 也会随 context.subscriptions 释放）。 */
function disposeActiveEventDisposables() {
  const list = activeEventDisposables;
  activeEventDisposables = [];
  for (const disposable of list) {
    try {
      if (disposable && typeof disposable.dispose === 'function') disposable.dispose();
    } catch (err) {
      /* 忽略：释放失败不阻塞停用 */
    }
  }
}

/** 写 OutputChannel（同时带时间戳；没有 channel 时退化为 console）。 */
function logLine(message) {
  const stamp = new Date().toLocaleTimeString('zh-CN', { hour12: false });
  const line = `[${stamp}] ${message}`;
  if (outputChannel) {
    outputChannel.appendLine(line);
  } else if (typeof console !== 'undefined') {
    console.log(line);
  }
}

// ---------------------------------------------------------------------------
// 小工具
// ---------------------------------------------------------------------------

function clampNumber(value, min, max, fallback) {
  const num = Number(value);
  if (!Number.isFinite(num)) return fallback;
  return Math.min(max, Math.max(min, num));
}

/** 读取扩展配置（每次请求都重新读，保证改设置后立即生效）。 */
function readConfig() {
  const cfg = vscode.workspace.getConfiguration('leanProofCoach');
  const get = (key, fallback) => {
    try {
      const value = cfg.get(key, fallback);
      return value === undefined || value === null ? fallback : value;
    } catch (err) {
      return fallback;
    }
  };
  return {
    // v0.4（§16.4）：当前 API 平台 + 当前平台模型
    provider: normalizeProviderId(get('provider', DEFAULT_PROVIDER)),
    // 空串 = 尚未选/自定义平台未设：startChat 会提示先刷新模型
    model: String(get('model', 'deepseek-flash') || '').trim(),
    // v0.4（§16.4）：baseUrl 语义改为“覆盖当前平台默认 Base URL”；空串 = 用平台默认（custom 必填）
    baseUrl: sanitizeBaseUrl(get('baseUrl', '')),
    // v0.7（§19.3）：设置里临时输入的“当前平台” API Key。仅用于 consumeApiKeySetting 写穿到密钥库；
    // 绝不进入 state / 日志 / 提示文案；消费后立即从设置清空。
    apiKey: String(get('apiKey', '') || ''),
    // v0.9（§21.3）：界面语言 zh-CN / en（未知值回退 zh-CN）；chat options.language 与 UI 文案都取这里。
    language: normalizeLanguage(get('language', DEFAULT_LANGUAGE)),
    // v0.6（§18.2）：Codex CLI 路径（留空自动探测）。chat options 的 codex_path 取这里的设置值；
    // 登录/状态命令也按它解析（设置 > CODEX_CLI_PATH > ChatGPT.app 内置 > PATH/常见位置）。
    codexPath: String(get('codexPath', '') || '').trim(),
    pythonPath: String(get('pythonPath', 'python3') || 'python3').trim() || 'python3',
    leanEnvPath: String(get('leanEnvPath', '') || '').trim(),
    // v0.2.1：应用修改后自动校验应用后的整份文件（用户实测反馈 #2）
    checkAfterApply: get('checkAfterApply', true) !== false,
    autoGoals: get('autoGoals', true) !== false,
    autoOpenWithLeanFile: get('autoOpenWithLeanFile', true) !== false,
    temperature: clampNumber(get('temperature', 0.3), 0, 2, 0.3),
    maxHistoryTurns: Math.round(clampNumber(get('maxHistoryTurns', 8), 1, 100, 8)),
    systemPromptPath: String(get('systemPromptPath', '') || '').trim(),
    // v0.5（§17.2 / §17.3）：三段提示词追加。追加于内置提示词之后、不覆盖内置规则；
    // 空串原样传给后端（后端忽略）。完整替换通用系统提示词仍用 systemPromptPath。
    promptAppend: {
      general: String(get('promptAppend.general', '') || ''),
      fillMechanical: String(get('promptAppend.fillMechanical', '') || ''),
      explainError: String(get('promptAppend.explainError', '') || ''),
    },
  };
}

// ---------------------------------------------------------------------------
// v0.6（§18.2）Codex CLI：路径解析 / 登录状态检查（纯辅助，便于 mock 单测）
// ---------------------------------------------------------------------------

/** 展开路径开头的 ~（设置里可能写成 ~/bin/codex）。 */
function expandHomePath(input) {
  const raw = String(input === undefined || input === null ? '' : input).trim();
  if (!raw) return '';
  if (raw === '~') return os.homedir();
  if (raw.startsWith('~/') || raw.startsWith('~\\')) return path.join(os.homedir(), raw.slice(2));
  return raw;
}

/** 判断路径是否为可执行文件（存在、是普通文件；POSIX 下额外检查 X_OK）。 */
function isExecutableFile(filePath) {
  const target = String(filePath || '');
  if (!target) return false;
  try {
    const stat = fs.statSync(target);
    if (!stat.isFile()) return false;
    if (typeof fs.accessSync === 'function' && fs.constants && typeof fs.constants.X_OK === 'number') {
      fs.accessSync(target, fs.constants.X_OK);
    }
    return true;
  } catch (err) {
    return false;
  }
}

/**
 * 解析本机 Codex CLI 可执行文件路径（§18.2）：
 *   设置 leanProofCoach.codexPath → 环境变量 CODEX_CLI_PATH → ChatGPT.app 内置路径 → PATH → 常见安装位置。
 * 显式设置了 codexPath 但该路径不可执行时不再静默回退（返回 invalid，便于给出准确中文报错）。
 * @param {string} [configuredPath] 设置 leanProofCoach.codexPath 的值
 * @param {{env?: object, builtinPath?: string, commonPaths?: string[], pathEnv?: string}} [options] 测试注入用
 * @returns {{path: string, source: string, invalid: string, tried: string[]}}
 */
function resolveCodexCliPath(configuredPath, options) {
  const opts = options || {};
  const env = opts.env || process.env;
  const builtinPath = opts.builtinPath !== undefined ? String(opts.builtinPath || '') : CODEX_BUILTIN_PATH;
  const commonPaths = Array.isArray(opts.commonPaths) ? opts.commonPaths : CODEX_COMMON_PATHS;
  const pathEnv = opts.pathEnv !== undefined ? String(opts.pathEnv || '') : String(env.PATH || '');
  const tried = [];
  const probe = (candidate, source) => {
    const expanded = expandHomePath(candidate);
    if (!expanded) return null;
    tried.push(`${source}: ${expanded}`);
    return isExecutableFile(expanded) ? { path: expanded, source, invalid: '', tried } : null;
  };
  const rawConfigured = String(configuredPath === undefined || configuredPath === null ? '' : configuredPath).trim();
  if (rawConfigured) {
    const hit = probe(rawConfigured, 'setting');
    if (hit) return hit;
    return { path: '', source: 'setting', invalid: expandHomePath(rawConfigured), tried };
  }
  const envRaw = String(env.CODEX_CLI_PATH || '').trim();
  if (envRaw) {
    const hit = probe(envRaw, 'env');
    if (hit) return hit;
  }
  if (builtinPath) {
    const hit = probe(builtinPath, 'builtin');
    if (hit) return hit;
  }
  const names = process.platform === 'win32' ? ['codex.cmd', 'codex.exe', 'codex'] : ['codex'];
  const dirs = pathEnv
    .split(path.delimiter)
    .map((item) => String(item || '').trim())
    .filter(Boolean);
  for (const dir of dirs) {
    for (const name of names) {
      const hit = probe(path.join(dir, name), 'path');
      if (hit) return hit;
    }
  }
  for (const item of commonPaths) {
    const hit = probe(item, 'common');
    if (hit) return hit;
  }
  return { path: '', source: '', invalid: '', tried };
}

/**
 * 运行 `codex login status`（超时 10 秒，§18.2），返回 stdout/stderr 与退出码；绝不抛出异常。
 * @param {string} codexPath Codex CLI 可执行文件路径
 * @param {number} [timeoutMs] 超时（默认 CODEX_LOGIN_STATUS_TIMEOUT_MS=10000）
 */
function runCodexLoginStatus(codexPath, timeoutMs) {
  const timeout =
    typeof timeoutMs === 'number' && timeoutMs > 0 ? timeoutMs : CODEX_LOGIN_STATUS_TIMEOUT_MS;
  return new Promise((resolve) => {
    try {
      cp.execFile(
        String(codexPath || ''),
        ['login', 'status'],
        { timeout, windowsHide: true, maxBuffer: 1024 * 1024 },
        (err, stdout, stderr) => {
          const stdoutText = String(stdout || '').trim();
          const stderrText = String(stderr || '').trim();
          const signal = err && err.signal ? String(err.signal) : '';
          const killed = !!(err && (err.killed === true || signal === 'SIGTERM' || signal === 'SIGKILL'));
          resolve({
            ok: !err,
            code: err ? (typeof err.code === 'number' ? err.code : 1) : 0,
            timedOut: killed,
            error: err ? String(err.message || err) : '',
            stdout: stdoutText,
            stderr: stderrText,
            text: [stdoutText, stderrText].filter(Boolean).join('\n'),
          });
        }
      );
    } catch (err) {
      resolve({
        ok: false,
        code: 1,
        timedOut: false,
        error: String((err && err.message) || err),
        stdout: '',
        stderr: '',
        text: '',
      });
    }
  });
}

/**
 * 解读 `codex login status` 结果（§18.2）：非零退出或输出含 not logged in 视为未登录。
 * @returns {{loggedIn: boolean, status: 'logged_in'|'not_logged_in'|'timeout'|'missing', text: string}}
 */
function interpretCodexLoginStatus(result) {
  const raw = result || {};
  const text = String(
    raw.text !== undefined ? raw.text : [raw.stdout, raw.stderr].filter(Boolean).join('\n')
  ).trim();
  const lower = text.toLowerCase();
  if (/ENOENT|no such file|command not found/i.test(String(raw.error || ''))) {
    return { loggedIn: false, status: 'missing', text };
  }
  if (raw.timedOut === true) return { loggedIn: false, status: 'timeout', text };
  if (
    /not\s+logged\s+in|not\s+authenticated|login\s+required|please\s+(?:log|sign)\s*in|未登录|尚未登录/.test(
      lower
    )
  ) {
    return { loggedIn: false, status: 'not_logged_in', text };
  }
  if (raw.ok === true) return { loggedIn: true, status: 'logged_in', text };
  return { loggedIn: false, status: 'not_logged_in', text };
}

/** 找不到 Codex CLI 时的错误（提示设置 leanProofCoach.codexPath）；v0.9 按语言输出（默认中文）。 */
function buildCodexCliMissingMessage(resolved, action, language) {
  const lang = normalizeLanguage(language);
  const src = resolved || {};
  if (lang === 'en') {
    const detail = src.invalid
      ? `The leanProofCoach.codexPath setting points to "${src.invalid}", which does not exist or is not executable`
      : 'Codex CLI was not found (searched the CODEX_CLI_PATH environment variable, the built-in ChatGPT.app path, PATH and common install locations)';
    return `${detail}. Set the Codex CLI executable path in the VS Code setting leanProofCoach.codexPath (or install Codex CLI / the ChatGPT desktop app), then retry${action ? ` "${action}"` : ''}.`;
  }
  const detail = src.invalid
    ? `设置 leanProofCoach.codexPath 指向的「${src.invalid}」不存在或不可执行`
    : '未找到 Codex CLI（已自动探测环境变量 CODEX_CLI_PATH、ChatGPT.app 内置路径、PATH 与常见安装位置）';
  return `${detail}。请在 VS Code 设置 leanProofCoach.codexPath 中填写 Codex CLI 的可执行文件路径（或安装 Codex CLI / ChatGPT 桌面应用），然后重试${action ? `「${action}」` : ''}。`;
}

/** 把 API Key 变成 `sk-…后4位` 的预览（绝不回传完整 Key；v0.9 按语言返回短 Key 占位文案）。 */
function makeKeyPreview(key, language) {
  const text = String(key || '');
  if (!text) return '';
  if (text.length <= 8) return tr(language, '已保存', 'Saved');
  return `${text.slice(0, 3)}…${text.slice(-4)}`;
}

/** VS Code 的 DiagnosticSeverity 数字 → 协议里的字符串。 */
function severityName(severity) {
  try {
    if (severity === vscode.DiagnosticSeverity.Error) return 'error';
    if (severity === vscode.DiagnosticSeverity.Warning) return 'warning';
    if (severity === vscode.DiagnosticSeverity.Information) return 'info';
    if (severity === vscode.DiagnosticSeverity.Hint) return 'info';
  } catch (err) {
    /* 忽略：mock/旧版可能没有枚举 */
  }
  return 'info';
}

/** 把任意异常转成给用户看的短句（v0.9：按语言；默认中文保持原文）。 */
function formatBackendError(err, language) {
  const raw = err && err.message ? String(err.message) : String(err || tr(language, '未知错误', 'Unknown error'));
  if (/ENOENT/i.test(raw)) {
    return tr(
      language,
      `${raw}（找不到 Python 解释器，请检查设置 leanProofCoach.pythonPath）`,
      `${raw} (Python interpreter not found; check the leanProofCoach.pythonPath setting)`
    );
  }
  if (/超时|timeout/i.test(raw)) return raw;
  return raw;
}

function truncateText(text, max) {
  const str = String(text || '');
  if (str.length <= max) return str;
  return `${str.slice(0, max)}…（共 ${str.length} 字符）`;
}

/** 绑定一个事件订阅（mock 环境或旧版 VS Code 缺少 API 时安全降级）。 */
function subscribe(emitter, listener) {
  if (typeof emitter === 'function') {
    try {
      const disposable = emitter(listener);
      if (disposable && typeof disposable.dispose === 'function') return disposable;
    } catch (err) {
      /* 忽略：某些 API 只存在于真实 VS Code */
    }
  }
  return { dispose() {} };
}

/** 防抖。 */
function debounce(fn, wait) {
  let timer = null;
  return function debounced(...args) {
    if (timer) clearTimeout(timer);
    timer = setTimeout(() => {
      timer = null;
      try {
        fn.apply(null, args);
      } catch (err) {
        logLine(`[内部] 防抖回调异常：${err && err.message ? err.message : err}`);
      }
    }, wait);
    if (timer.unref) timer.unref();
  };
}

// ---------------------------------------------------------------------------
// 编辑器 / 上下文文件工具（v0.2，§13.7）
// ---------------------------------------------------------------------------

/** 判断文档是否为 Lean 文档（languageId 为 lean4 或扩展名 .lean）。 */
function isLeanDocument(doc) {
  if (!doc) return false;
  try {
    if (doc.languageId === 'lean4') return true;
    return /\.lean$/i.test(docFileName(doc));
  } catch (err) {
    return false;
  }
}

/** 文档的文件名/完整路径（优先 fileName，其次 uri.fsPath）。 */
function docFileName(doc) {
  if (!doc) return '';
  try {
    if (doc.fileName) return String(doc.fileName);
    if (doc.uri && doc.uri.fsPath) return String(doc.uri.fsPath);
  } catch (err) {
    /* 忽略 */
  }
  return '';
}

/** 文档（或 uri）的字符串 uri，用作 Map 键与消息字段。 */
function uriString(docOrUri) {
  if (!docOrUri) return '';
  const uri = docOrUri.uri ? docOrUri.uri : docOrUri;
  try {
    if (typeof uri.toString === 'function') return uri.toString();
  } catch (err) {
    /* 忽略 */
  }
  return '';
}

/** 按 uri 字符串在当前打开的文本文档里查找（找不到返回 null）。 */
function findOpenDocByUri(uri) {
  const wanted = String(uri || '');
  if (!wanted) return null;
  const docs = (vscode.workspace && vscode.workspace.textDocuments) || [];
  for (const doc of docs) {
    if (doc && uriString(doc) === wanted) return doc;
  }
  return null;
}

/** 当前打开的所有 Lean 文本文档：活动文件排最前，其余按文件名排序。 */
function leanDocumentsFromWorkspace() {
  const editor = vscode.window ? vscode.window.activeTextEditor : null;
  const activeDoc = editor && editor.document ? editor.document : null;
  const docs = ((vscode.workspace && vscode.workspace.textDocuments) || []).filter((doc) => isLeanDocument(doc));
  return docs.slice().sort((a, b) => {
    const aActive = !!activeDoc && a === activeDoc;
    const bActive = !!activeDoc && b === activeDoc;
    if (aActive !== bActive) return aActive ? -1 : 1;
    const aName = path.basename(docFileName(a) || '');
    const bName = path.basename(docFileName(b) || '');
    return aName.localeCompare(bName, 'zh-CN');
  });
}

/** 读取文档全文（异常时返回空串）。 */
function readDocumentText(doc) {
  if (!doc) return '';
  try {
    return typeof doc.getText === 'function' ? String(doc.getText()) : '';
  } catch (err) {
    return '';
  }
}

/**
 * 解析当前对话上下文的目标文档（§13.7）：
 *  - selectedUri 非空且该文档仍打开 → 该文档（context_source: "selected_file"）；
 *  - 否则用活动编辑器（context_source: "active_editor"）。
 * @returns {{doc: object|null, uri: string, contextSource: 'selected_file'|'active_editor'}}
 */
function resolveContextTarget(selectedUri) {
  const wanted = String(selectedUri || '');
  if (wanted) {
    const doc = findOpenDocByUri(wanted);
    if (doc) return { doc, uri: wanted, contextSource: 'selected_file' };
  }
  const editor = vscode.window ? vscode.window.activeTextEditor : null;
  const doc = editor && editor.document ? editor.document : null;
  return { doc, uri: doc ? uriString(doc) : '', contextSource: 'active_editor' };
}

/**
 * 收集文档诊断（协议 §4.3 diagnostics，行列 1 基）。
 * v0.6（§18.1）：可传入选区行范围（0 基、含首尾，按诊断 range.start.line 判断），只保留范围内诊断；
 * 先过滤再截断到 MAX_DIAGNOSTICS_IN_CONTEXT，避免选区外的大量诊断挤掉选区内的诊断。
 * @param {object} doc
 * @param {{startLine: number, endLine: number}|null} [lineRange] 0 基闭区间；缺省=不过滤
 */
function collectDiagnostics(doc, lineRange) {
  const diagnostics = [];
  if (!doc) return diagnostics;
  try {
    const raw = (vscode.languages && vscode.languages.getDiagnostics && vscode.languages.getDiagnostics(doc.uri)) || [];
    for (const item of raw) {
      if (!item || !item.range) continue;
      const startLine0 = Math.max(0, Math.round(Number(item.range.start && item.range.start.line) || 0));
      if (lineRange) {
        if (startLine0 < lineRange.startLine || startLine0 > lineRange.endLine) continue;
      }
      if (diagnostics.length >= MAX_DIAGNOSTICS_IN_CONTEXT) break;
      diagnostics.push({
        line: startLine0 + 1,
        column: (item.range.start.character || 0) + 1,
        severity: severityName(item.severity),
        message: truncateText(item.message || '', 500),
      });
    }
  } catch (err) {
    /* 忽略：没有诊断 API 时为空 */
  }
  return diagnostics;
}

/**
 * v0.9（§21.2）归一化单条诊断：{line, column, severity, message}。
 * - line/column 为 1 基；line 必须 > 0（否则视为无效返回 null）；column 缺省/非法记 0；
 * - severity 缺省为 'error'（explainDiagnostic 固定 error）；message 原样保留（与 Webview 发送/卡片显示一致），
 *   去空白后为空则视为无效返回 null；
 * - 返回值字段固定为 line/column/severity/message 四个，供 context.diagnostics 严格只放这一条。
 */
function normalizeDiagnostic(raw) {
  const src = raw && typeof raw === 'object' ? raw : {};
  const lineNum = Number(src.line);
  const line = Number.isFinite(lineNum) && lineNum > 0 ? Math.round(lineNum) : 0;
  if (!line) return null;
  const columnNum = Number(src.column);
  const column = Number.isFinite(columnNum) && columnNum > 0 ? Math.round(columnNum) : 0;
  const message = String(src.message === undefined || src.message === null ? '' : src.message);
  if (!message.trim()) return null;
  const severityRaw = String(src.severity || 'error')
    .trim()
    .toLowerCase();
  const severity = ['error', 'warning', 'info', 'hint'].includes(severityRaw) ? severityRaw : 'error';
  return { line, column, severity, message };
}

/** 从 goals 缓存里取该文档可用的目标状态（缓存版本必须与文档版本一致且请求成功）。 */
function goalsFromCache(goalsCache, uri, version) {
  if (!goalsCache || typeof goalsCache.get !== 'function') return null;
  const cached = goalsCache.get(String(uri || ''));
  if (!cached || cached.ok !== true) return null;
  if (cached.version !== version) return null; // 文档已修改，缓存失效
  return {
    rendered: String(cached.rendered || ''),
    goals: Array.isArray(cached.goals) ? cached.goals.slice() : [],
    line: typeof cached.line === 'number' ? cached.line : 0,
  };
}

/**
 * 把编辑器上下文整理成协议 §4.3 / §18.1 的 context 结构（v0.2：支持选中上下文文件与 goals）。
 * v0.6（§18.1）：上下文总是自动携带（开关已删除）。
 *  - 目标文档是活动编辑器且存在非空选区：只发送选中部分（selection_only=true、file_content=""、
 *    selection=<选中文本>），并附带 selection_start_line / selection_end_line（1 基、含首尾）与
 *    full_file_content（整份文件，仅用于后端本地 Lean 校验/回填，绝不拼进发给模型的 prompt）；
 *    diagnostics 只保留选区行范围内（含首尾）的诊断；
 *  - 无选区（或选中的上下文文件不是活动编辑器、没有选区可读）：发送整份文件（与 v0.5 相同）。
 * @param {string} [selectedUri] 选中上下文文件的 uri（空串 = 跟随活动编辑器）
 * @param {{lastCursors?: Map<string,{line:number,character:number}>, goalsCache?: Map<string,object>}} [extras]
 */
function buildEditorContext(selectedUri, extras) {
  const opts = extras || {};
  const target = resolveContextTarget(selectedUri);
  const doc = target.doc;
  const empty = {
    file_path: '',
    file_name: '',
    language_id: '',
    file_content: '',
    selection: '',
    selection_only: false,
    cursor_line: 0,
    diagnostics: [],
    context_source: target.contextSource,
  };
  if (!doc) return empty;
  const activeEditor = vscode.window ? vscode.window.activeTextEditor : null;
  const isActive = !!(activeEditor && activeEditor.document === doc);
  const targetUri = target.uri || uriString(doc);
  const fileName = docFileName(doc);
  const languageId = doc.languageId || '';
  // 只有目标文档就是活动编辑器时才能读到选区；选中的上下文文件不是活动编辑器时没有选区
  const selection = isActive ? activeEditor.selection : null;
  let cursorLine = 0;
  try {
    if (selection && (selection.active || selection.end || selection.start)) {
      const position = selection.active || selection.end || selection.start;
      cursorLine = Math.max(0, Math.round(Number(position.line) || 0)) + 1; // 1 基（后端拼进中文提示）
    } else {
      const remembered =
        opts.lastCursors && typeof opts.lastCursors.get === 'function' ? opts.lastCursors.get(targetUri) : null;
      cursorLine = remembered ? remembered.line + 1 : 1; // 没记录过光标时按第 1 行
    }
  } catch (err) {
    cursorLine = 0;
  }

  // ---- v0.6（§18.1）选区优先：活动编辑器有非空选区时只发送选中部分 ----
  let hasSelection = false;
  let selectionText = '';
  let selectionStartLine = 0; // 1 基（含）
  let selectionEndLine = 0; // 1 基（含）
  try {
    if (selection && typeof doc.getText === 'function') {
      const startPos = selection.start || selection.anchor || selection.active || null;
      const endPos = selection.end || selection.active || selection.anchor || null;
      const samePos =
        !!startPos &&
        !!endPos &&
        startPos.line === endPos.line &&
        startPos.character === endPos.character;
      // 兼容 mock / 旧对象：优先看 isEmpty；没有该字段时按起止位置是否相同判断
      const notEmpty = selection.isEmpty !== undefined ? selection.isEmpty === false : !samePos;
      if (notEmpty && startPos && endPos) {
        const text = doc.getText(selection);
        if (typeof text === 'string' && text.length > 0) {
          selectionText = text;
          let startLine0 = Math.max(0, Math.round(Number(startPos.line) || 0));
          let endLine0 = Math.max(0, Math.round(Number(endPos.line) || 0));
          let startChar = Math.max(0, Math.round(Number(startPos.character) || 0));
          let endChar = Math.max(0, Math.round(Number(endPos.character) || 0));
          if (startLine0 > endLine0 || (startLine0 === endLine0 && startChar > endChar)) {
            [startLine0, endLine0] = [endLine0, startLine0];
            [startChar, endChar] = [endChar, startChar];
          }
          // 选区恰好结束在下一行第 0 列时（如从行首 Shift+↓ 选中整行），最后一行没有选中字符，
          // 选区行范围取上一行，诊断过滤与后端展示的“第 X–Y 行”才准确。
          if (endLine0 > startLine0 && endChar === 0) endLine0 -= 1;
          selectionStartLine = startLine0 + 1;
          selectionEndLine = endLine0 + 1;
          hasSelection = true;
        }
      }
    }
  } catch (err) {
    hasSelection = false;
    selectionText = '';
    selectionStartLine = 0;
    selectionEndLine = 0;
  }
  const fullText = readDocumentText(doc);
  const context = {
    file_path: fileName,
    file_name: path.basename(fileName || ''),
    language_id: languageId,
    file_content: '',
    selection: '',
    selection_only: false,
    cursor_line: cursorLine,
    diagnostics: [],
    context_source: target.contextSource,
  };
  if (hasSelection) {
    // 只发送选中部分；full_file_content 仅供后端本地 Lean 校验/回填，绝不进入 prompt
    context.file_content = '';
    context.selection = selectionText;
    context.selection_only = true;
    context.selection_start_line = selectionStartLine;
    context.selection_end_line = selectionEndLine;
    context.full_file_content = fullText;
    context.diagnostics = collectDiagnostics(doc, {
      startLine: selectionStartLine - 1,
      endLine: selectionEndLine - 1,
    });
  } else {
    // 无选区：发送整份文件（与 v0.5 相同）
    context.file_content = fullText;
    context.selection = '';
    context.selection_only = false;
    context.diagnostics = collectDiagnostics(doc);
  }
  const goals = goalsFromCache(opts.goalsCache, targetUri, doc.version);
  if (goals) context.goals = goals;
  return context;
}

/** 给 webview 的上下文摘要（协议 §9.3 的 context 消息）。 */
function buildEditorSummary() {
  const editor = vscode.window.activeTextEditor;
  if (!editor || !editor.document) {
    return { fileName: '', selectionPreview: '', hasEditor: false };
  }
  const doc = editor.document;
  const fileName = path.basename(doc.fileName || (doc.uri && doc.uri.fsPath) || '');
  let selectionPreview = '';
  try {
    const sel = editor.selection;
    if (sel && !sel.isEmpty) {
      const lines = Math.abs(sel.end.line - sel.start.line) + 1;
      selectionPreview = `已选中 ${lines} 行`;
    }
  } catch (err) {
    selectionPreview = '';
  }
  return { fileName, selectionPreview, hasEditor: true };
}

/** 多行代码插入时按当前缩进对齐（第一行从光标处开始，后续行加缩进）。 */
function buildIndentedText(editor, code, replaceSelection) {
  const text = String(code || '').replace(/\r\n/g, '\n');
  const doc = editor.document;
  const sel = editor.selection || { active: new vscode.Position(0, 0), start: new vscode.Position(0, 0), isEmpty: true };
  if (replaceSelection) {
    const firstLine = doc.lineAt ? doc.lineAt(sel.start.line).text : '';
    const indentMatch = firstLine.match(/^[\t ]*/);
    const indent = indentMatch ? indentMatch[0] : '';
    return text.split('\n').join(`\n${indent}`);
  }
  if (!text.includes('\n')) return text;
  const lineText = doc.lineAt ? doc.lineAt(sel.active.line).text : '';
  const prefix = lineText.slice(0, sel.active.character);
  const atLineStart = prefix.trim() === '';
  const indentMatch = lineText.match(/^[\t ]*/);
  const indent = atLineStart ? prefix : indentMatch ? indentMatch[0] : '';
  const joined = text.split('\n').join(`\n${indent}`);
  return atLineStart ? joined : `\n${indent}${joined}`;
}

// ---------------------------------------------------------------------------
// 行级最小 diff / 声明解析 / 策略判定（applyEdit 用，纯函数，便于 mock 单测）
// ---------------------------------------------------------------------------

/** 统一换行符为 \n。 */
function normalizeText(text) {
  return String(text == null ? '' : text)
    .replace(/\r\n/g, '\n')
    .replace(/\r/g, '\n');
}

/**
 * 把文本切成“行单元”：每个单元包含该行结尾的换行符（最后一行没有换行则不含）。
 * 用带换行符的行单元做 diff，替换文本天然带正确的换行，
 * 避免文件末尾换行被吃掉 / 两个 hunk 拼接时缺换行。
 * @returns {string[]}
 */
function splitLineUnits(text) {
  const t = normalizeText(text);
  const units = [];
  let start = 0;
  while (start < t.length) {
    const nl = t.indexOf('\n', start);
    if (nl < 0) {
      units.push(t.slice(start));
      break;
    }
    units.push(t.slice(start, nl + 1));
    start = nl + 1;
  }
  return units;
}

/** 行单元数组 → 每个单元起始的字符偏移（最后一项等于文本长度）。 */
function lineUnitOffsets(units) {
  const offsets = [0];
  for (const unit of units) offsets.push(offsets[offsets.length - 1] + unit.length);
  return offsets;
}

/** 文本每行的起始字符偏移（第 0 项为 0，最后一行起始偏移可能等于文本长度）。 */
function lineStartOffsetsOf(text) {
  const t = normalizeText(text);
  const starts = [0];
  for (let i = 0; i < t.length; i++) {
    if (t.charCodeAt(i) === 10) starts.push(i + 1);
  }
  return starts;
}

/** 字符偏移 → VS Code Position（line/character 0 基）。 */
function positionAtOffset(text, offset) {
  const t = normalizeText(text);
  const target = Math.max(0, Math.min(Math.round(Number(offset) || 0), t.length));
  let line = 0;
  let lineStart = 0;
  for (let i = 0; i < target; i++) {
    if (t.charCodeAt(i) === 10) {
      line += 1;
      lineStart = i + 1;
    }
  }
  return new vscode.Position(line, target - lineStart);
}

/** VS Code Position → 字符偏移。 */
function offsetOfPosition(text, position) {
  const t = normalizeText(text);
  if (!position) return t.length;
  const starts = lineStartOffsetsOf(t);
  const line = Math.max(0, Math.min(Math.round(Number(position.line) || 0), starts.length - 1));
  const character = Math.max(0, Math.round(Number(position.character) || 0));
  return Math.min(t.length, starts[line] + character);
}

/** 文本行数（"a\nb\n" → 3，与 VS Code 一致）。 */
function countTextLines(text) {
  const t = normalizeText(text);
  let lines = 1;
  for (let i = 0; i < t.length; i++) {
    if (t.charCodeAt(i) === 10) lines += 1;
  }
  return lines;
}

/**
 * 行单元级 LCS diff（动态规划纯函数）。
 * @returns {{edits: Array<{startLine:number,endLine:number,text:string}>, added:number, removed:number}}
 *   startLine/endLine 为行单元下标（endLine 开区间），text 为替换文本。
 */
function diffLineUnits(baseUnits, newUnits) {
  const n = baseUnits.length;
  const m = newUnits.length;
  const edits = [];
  let added = 0;
  let removed = 0;
  const pushHunk = (startI, endI, startJ, endJ) => {
    edits.push({ startLine: startI, endLine: endI, text: newUnits.slice(startJ, endJ).join('') });
    added += endJ - startJ;
    removed += endI - startI;
  };
  // 超大文件：退化为“保留公共前后缀 + 中间整段替换”，避免 O(n*m) 内存
  if (n > MAX_DIFF_LINES || m > MAX_DIFF_LINES) {
    let prefix = 0;
    while (prefix < n && prefix < m && baseUnits[prefix] === newUnits[prefix]) prefix += 1;
    let suffix = 0;
    while (suffix < n - prefix && suffix < m - prefix && baseUnits[n - 1 - suffix] === newUnits[m - 1 - suffix]) {
      suffix += 1;
    }
    if (prefix < n - suffix || prefix < m - suffix) pushHunk(prefix, n - suffix, prefix, m - suffix);
    return { edits, added, removed };
  }
  // dp[i * width + j] = baseUnits[i..] 与 newUnits[j..] 的 LCS 长度
  const width = m + 1;
  const dp = new Uint16Array((n + 1) * width);
  for (let i = n - 1; i >= 0; i -= 1) {
    for (let j = m - 1; j >= 0; j -= 1) {
      dp[i * width + j] =
        baseUnits[i] === newUnits[j]
          ? dp[(i + 1) * width + j + 1] + 1
          : Math.max(dp[(i + 1) * width + j], dp[i * width + j + 1]);
    }
  }
  let i = 0;
  let j = 0;
  let hunkStartI = -1;
  let hunkStartJ = -1;
  while (i < n && j < m) {
    if (baseUnits[i] === newUnits[j]) {
      if (hunkStartI >= 0) {
        pushHunk(hunkStartI, i, hunkStartJ, j);
        hunkStartI = -1;
      }
      i += 1;
      j += 1;
      continue;
    }
    if (hunkStartI < 0) {
      hunkStartI = i;
      hunkStartJ = j;
    }
    if (dp[(i + 1) * width + j] >= dp[i * width + j + 1]) i += 1;
    else j += 1;
  }
  if (hunkStartI >= 0) {
    // 循环结束时仍在一个 hunk 中：把它延伸到两个文本的末尾，避免尾部被拆成“删除 + 新增”两段
    pushHunk(hunkStartI, n, hunkStartJ, m);
  } else if (i < n || j < m) {
    pushHunk(i, n, j, m); // 尾部剩余的行整体删除/新增
  }
  return { edits, added, removed };
}

/**
 * 计算 baseText → newText 的最小行级修改（纯函数，applyEdit 与单测使用）。
 * 每个 edit 同时给出行单元下标 startLine/endLine 与字符偏移 startOffset/endOffset。
 */
function computeMinimalEdits(baseText, newText) {
  const base = normalizeText(baseText);
  const next = normalizeText(newText);
  const baseUnits = splitLineUnits(base);
  const newUnits = splitLineUnits(next);
  const offsets = lineUnitOffsets(baseUnits);
  const diff = diffLineUnits(baseUnits, newUnits);
  const edits = diff.edits.map((hunk) => ({
    startLine: hunk.startLine,
    endLine: hunk.endLine,
    text: hunk.text,
    startOffset: offsets[hunk.startLine],
    endOffset: offsets[hunk.endLine],
  }));
  return { edits, added: diff.added, removed: diff.removed };
}

/** 两段文本的行级相似度（≈ difflib.SequenceMatcher.ratio：2*LCS / 行数之和）。 */
function lineSimilarity(aText, bText) {
  const a = splitLineUnits(aText);
  const b = splitLineUnits(bText);
  if (!a.length && !b.length) return 1;
  if (!a.length || !b.length) return 0;
  let lcs = 0;
  if (a.length > MAX_DIFF_LINES || b.length > MAX_DIFF_LINES) {
    // 大文件：用“共同行多重集计数”近似，避免 O(n*m)
    const counts = new Map();
    for (const unit of a) counts.set(unit, (counts.get(unit) || 0) + 1);
    for (const unit of b) {
      const count = counts.get(unit) || 0;
      if (count > 0) {
        lcs += 1;
        counts.set(unit, count - 1);
      }
    }
  } else {
    const width = b.length + 1;
    const dp = new Uint16Array((a.length + 1) * width);
    for (let i = a.length - 1; i >= 0; i -= 1) {
      for (let j = b.length - 1; j >= 0; j -= 1) {
        dp[i * width + j] =
          a[i] === b[j] ? dp[(i + 1) * width + j + 1] + 1 : Math.max(dp[(i + 1) * width + j], dp[i * width + j + 1]);
      }
    }
    lcs = dp[0];
  }
  return (2 * lcs) / (a.length + b.length);
}

/** 0~1 比例 → 整数百分比文本（如 0.425 → “43%”）。 */
function percentText(ratio) {
  const value = Math.max(0, Math.min(1, Number(ratio) || 0));
  return `${Math.round(value * 100)}%`;
}

/** 顶层声明关键字（§13.9）。 */
const DECLARATION_KEYWORDS = ['theorem', 'lemma', 'example', 'def', 'instance', 'structure', 'inductive'];

/**
 * 顶层声明行正则：行首（可带 @[...] 属性 / private 等修饰）出现声明关键字。
 * 只认行首（列 0）的声明，避免把缩进的 have/let 当成顶层声明。
 */
const TOP_DECLARATION_RE = new RegExp(
  '^(?:@\\[[^\\]]*\\]\\s*)*(?:(?:private|protected|noncomputable|partial|unsafe|scoped)\\s+)*' +
    `(${DECLARATION_KEYWORDS.join('|')})\\b\\s*(.*)$`
);

/** 从声明行的剩余部分解析声明名（example 无名字；instance 名字可省略）。 */
function parseDeclarationName(keyword, rest) {
  const text = String(rest || '').trim();
  if (keyword === 'example') return '';
  if (keyword === 'instance') {
    if (!text || text.charAt(0) === ':' || text.charAt(0) === '(') {
      const prioritized = text.match(/^\(\s*priority\s*:=\s*\d+\s*\)\s*([A-Za-z_][A-Za-z0-9_'.]*)?/);
      return (prioritized && prioritized[1]) || '';
    }
    const named = text.match(/^([A-Za-z_][A-Za-z0-9_'.]*)/);
    return named ? named[1] : '';
  }
  const named = text.match(/^([A-Za-z_][A-Za-z0-9_'.]*)/);
  return named ? named[1] : '';
}

/**
 * 解析文本中的顶层声明（行首关键字；声明结束于下一个顶层声明或 EOF）。
 * @returns {Array<{keyword:string, name:string, startLine:number, endLine:number}>}
 *   startLine/endLine 为行单元下标（endLine 开区间）。
 */
function parseTopLevelDeclarations(text) {
  const units = splitLineUnits(text);
  const lineTexts = units.map((unit) => unit.replace(/\n$/, ''));
  const declarations = [];
  for (let i = 0; i < lineTexts.length; i += 1) {
    const matched = lineTexts[i].match(TOP_DECLARATION_RE);
    if (!matched) continue;
    declarations.push({
      keyword: matched[1],
      name: parseDeclarationName(matched[1], matched[2]),
      startLine: i,
      endLine: lineTexts.length,
    });
  }
  for (let i = 0; i < declarations.length - 1; i += 1) {
    declarations[i].endLine = declarations[i + 1].startLine;
  }
  return declarations;
}

/** 去掉代码块首尾的空行（不动内部缩进/换行）。 */
function trimBlankLines(text) {
  const units = splitLineUnits(text);
  let start = 0;
  let end = units.length;
  while (start < end && units[start].trim() === '') start += 1;
  while (end > start && units[end - 1].trim() === '') end -= 1;
  return units
    .slice(start, end)
    .map((unit) => unit.replace(/\n$/, ''))
    .join('\n');
}

/**
 * 修正 declaration 替换范围的右边界（v0.2.1）：
 * 替换范围到“下一个顶层声明 / 命名空间或 section 的 end / EOF”为止，
 * 但下一个声明前面的文档注释块与空行不算上一个声明的范围，
 * 否则替换同名声明时会把下一个声明的 /-- ... -/ 注释一起吞掉。
 * @param {string[]} units base 的行单元
 * @param {number} startLine 声明起始行
 * @param {number} endLine 边界行（开区间）
 * @returns {number} 修正后的结束行单元下标（开区间）
 */
function trimTrailingDeclarationHeader(units, startLine, endLine) {
  let end = Math.max(startLine + 1, endLine);
  // 1) 尾部空行是声明之间的分隔，不算进替换范围
  while (end > startLine + 1 && units[end - 1].replace(/\n$/, '').trim() === '') end -= 1;
  // 2) 尾部若是块注释（以 -/ 结尾，通常是下一个声明的文档注释），把整个注释块排除在替换范围外
  if (end > startLine + 1) {
    const lastLine = units[end - 1].replace(/\n$/, '');
    if (lastLine.trim().endsWith('-/')) {
      let blockStart = end - 1;
      while (blockStart > startLine && !units[blockStart].replace(/\n$/, '').includes('/-')) blockStart -= 1;
      const startsComment = blockStart > startLine && units[blockStart].replace(/\n$/, '').includes('/-');
      if (startsComment) {
        end = blockStart;
        while (end > startLine + 1 && units[end - 1].replace(/\n$/, '').trim() === '') end -= 1;
      }
    }
  }
  return Math.max(end, startLine + 1);
}

/**
 * declaration 策略：在目标文件里找与代码块同名的顶层声明，计算替换该声明的最小 diff。
 * v0.2.1 修复：
 *  - 替换范围：声明起始行 → 下一个顶层声明/命名空间 end/EOF；**禁止从第 0 行开始**
 *    （同名声明位于文件头时可能把 import 区/文件头一起替换），这种情况回退 insert/selection；
 *  - 替换文本只取代码块“第一个顶层声明 → 末尾”的部分：助手片段常带 import / 前置说明注释，
 *    它们不能插到文件中部（会造成 Lean 编译错误），替换声明时应丢弃。
 * @returns {{name:string, keyword:string, startLine:number, endLine:number,
 *            edits:Array<{startOffset:number,endOffset:number,text:string}>, added:number, removed:number}|null}
 */
function findDeclarationReplacement(baseText, codeText) {
  const rawCode = normalizeText(codeText);
  const codeDeclarations = parseTopLevelDeclarations(rawCode);
  const codeDeclaration = codeDeclarations.find((item) => item.name);
  if (!codeDeclaration) return null;
  const base = normalizeText(baseText);
  const baseDeclarations = parseTopLevelDeclarations(base);
  const matched = baseDeclarations.find((item) => item.name === codeDeclaration.name);
  if (!matched) return null;
  // 安全阀（v0.2.1）：替换范围禁止从第 0 行开始（防止误把文件头/import 区当成声明替换掉）
  if (matched.startLine === 0) return null;
  const baseUnits = splitLineUnits(base);
  // 右边界：下一个顶层声明 / 命名空间的 end / EOF，再排除下一个声明前的注释块与空行
  let boundary = matched.endLine;
  for (let i = matched.startLine + 1; i < baseUnits.length; i += 1) {
    if (/^end\b/.test(baseUnits[i].replace(/\n$/, ''))) {
      boundary = Math.min(boundary, i);
      break;
    }
  }
  const endUnit = trimTrailingDeclarationHeader(baseUnits, matched.startLine, boundary);
  // 替换文本：代码块里从第一个顶层声明开始的部分（丢掉片段自带的 import / 前置说明注释）
  const codeUnits = splitLineUnits(rawCode);
  const firstDeclarationLine = codeDeclarations.length ? codeDeclarations[0].startLine : 0;
  const replacementBody = trimBlankLines(codeUnits.slice(firstDeclarationLine).join(''));
  if (!replacementBody) return null;
  const offsets = lineUnitOffsets(baseUnits);
  const startOffset = offsets[matched.startLine];
  const oldDeclarationText = baseUnits.slice(matched.startLine, endUnit).join('');
  const hadTrailingNewline = oldDeclarationText.endsWith('\n');
  const replacementText = hadTrailingNewline ? `${replacementBody}\n` : replacementBody;
  const diff = computeMinimalEdits(oldDeclarationText, replacementText);
  return {
    name: codeDeclaration.name,
    keyword: codeDeclaration.keyword,
    startLine: matched.startLine,
    endLine: endUnit,
    replacementText,
    edits: diff.edits.map((edit) => ({
      startOffset: startOffset + edit.startOffset,
      endOffset: startOffset + edit.endOffset,
      text: edit.text,
    })),
    added: diff.added,
    removed: diff.removed,
  };
}

/**
 * 行单元 offsets 中，字符偏移 offset 所在的那一行下标（返回值范围 0..units.length）。
 * offsets 是 splitLineUnits 的字符偏移表（长度 = 行数 + 1）。
 */
function lineIndexAtOffset(offsets, offset) {
  const target = Math.max(0, Math.min(Number(offset) || 0, offsets[offsets.length - 1]));
  let lo = 0;
  let hi = offsets.length - 1;
  while (lo < hi) {
    const mid = Math.floor((lo + hi + 1) / 2);
    if (offsets[mid] <= target) lo = mid;
    else hi = mid - 1;
  }
  return lo;
}

/**
 * apply 计划安全校验（v0.2.1，纯函数，便于 mock 单测）：只计算、不修改文档。
 * 规则：
 *  1) full-file：删除/替换掉的原文件非空行 > 40% → 拒绝应用（editResult.ok=false，不写任何编辑）；
 *  2) 任何策略：替换范围覆盖整个文件（第 0 行 → 末行）但代码行数不足原文件 40% → 拒绝；
 *  3) declaration：替换范围覆盖 > 60% 文件行 → 需要二次强确认（modal 里明确“将替换原文件 X%”）。
 * @param {{edits:Array<{startOffset:number,endOffset:number,text:string}>, codeText?:string,
 *          rangeStartLine?:number, rangeEndLine?:number, strategy?:string}} plan
 * @param {string} baseText 目标文件全文
 * @param {string} strategy 策略名（full-file / declaration / selection / insert）
 * @returns {{ok:boolean, code:string, message:string, deletedNonEmpty:number, nonEmptyLines:number,
 *            deletedPercent:number, coveragePercent:number, needsStrongConfirm:boolean, strongConfirmMessage:string}}
 */
function validateEditPlan(plan, baseText, strategy, language) {
  const base = normalizeText(baseText);
  const units = splitLineUnits(base);
  const offsets = lineUnitOffsets(units);
  const lineTexts = units.map((unit) => unit.replace(/\n$/, ''));
  const totalLines = units.length;
  const nonEmptyLines = lineTexts.filter((text) => text.trim() !== '').length;
  const edits = plan && Array.isArray(plan.edits) ? plan.edits : [];
  const codeText = plan && typeof plan.codeText === 'string' ? plan.codeText : '';
  const codeLines = normalizeText(codeText).trim() ? countTextLines(codeText) : 0;
  let deletedNonEmpty = 0;
  let coveredStart = totalLines;
  let coveredEnd = 0;
  let hasReplacement = false;
  for (const edit of edits) {
    const startOffset = Math.max(0, Number(edit.startOffset) || 0);
    const endOffset = Math.max(startOffset, Number(edit.endOffset) || 0);
    if (endOffset <= startOffset) continue; // 纯插入不占“替换范围”
    hasReplacement = true;
    const startLine = Math.min(lineIndexAtOffset(offsets, startOffset), Math.max(0, totalLines - 1));
    let endLine = lineIndexAtOffset(offsets, endOffset);
    if (offsets[Math.min(endLine, offsets.length - 1)] !== endOffset) endLine += 1; // 部分覆盖的行也算进区间
    endLine = Math.min(endLine, totalLines);
    coveredStart = Math.min(coveredStart, startLine);
    coveredEnd = Math.max(coveredEnd, endLine);
    for (let i = startLine; i < Math.min(endLine, totalLines); i += 1) {
      if (offsets[i] >= startOffset && offsets[i + 1] <= endOffset && lineTexts[i].trim() !== '') {
        deletedNonEmpty += 1;
      }
    }
  }
  // declaration 的替换范围以“声明起始行 → 结束行”计（最小 diff 只覆盖其中改动的行，会低估风险）
  if (
    plan &&
    typeof plan.rangeStartLine === 'number' &&
    typeof plan.rangeEndLine === 'number' &&
    totalLines > 0
  ) {
    const rangeStart = Math.max(0, Math.min(Math.round(plan.rangeStartLine), totalLines - 1));
    const rangeEnd = Math.max(rangeStart + 1, Math.min(Math.round(plan.rangeEndLine), totalLines));
    coveredStart = rangeStart;
    coveredEnd = rangeEnd;
    hasReplacement = true;
  }
  // 阈值用未取整的比例比较（避免 40.4% 被四舍五入成 40% 而漏过安全阀）
  const deletedRatio = nonEmptyLines > 0 ? deletedNonEmpty / nonEmptyLines : 0;
  const coverageRatio = totalLines > 0 && hasReplacement ? (coveredEnd - coveredStart) / totalLines : 0;
  const result = {
    ok: true,
    code: '',
    message: '',
    deletedNonEmpty,
    nonEmptyLines,
    deletedPercent: Math.round(deletedRatio * 100),
    coveragePercent: Math.round(coverageRatio * 100),
    needsStrongConfirm: false,
    strongConfirmMessage: '',
  };
  // 1) full-file：删除/替换超过 40% 的非空行 → 拒绝（这是“片段被当成完整文件”的最后一道防线）
  if (strategy === 'full-file' && deletedRatio > FULL_FILE_MAX_DELETE_RATIO) {
    return Object.assign(result, {
      ok: false,
      code: 'full-file-too-destructive',
      message: tr(
        language,
        `代码块看起来不是完整文件（将删除 ${result.deletedPercent}% 内容），已取消；` +
          '请选中要替换的定理或让助手输出完整文件后重试',
        `The code block does not look like a complete file (it would delete ${result.deletedPercent}% of the content), so it was cancelled; ` +
          'select the theorem you want to replace, or ask the assistant to output the complete file and try again'
      ),
    });
  }
  // 2) 任何策略：替换范围覆盖整个文件、但代码行数远小于原文件 → 拒绝
  if (
    hasReplacement &&
    coveredStart === 0 &&
    coveredEnd >= totalLines &&
    codeLines < WHOLE_FILE_SMALL_CODE_RATIO * totalLines
  ) {
    return Object.assign(result, {
      ok: false,
      code: 'whole-file-too-small',
      message: tr(
        language,
        `代码块看起来不是完整文件（仅 ${codeLines} 行，却会替换整份 ${totalLines} 行文件），已取消；` +
          '请选中要替换的定理或让助手输出完整文件后重试',
        `The code block does not look like a complete file (only ${codeLines} line${codeLines === 1 ? '' : 's'}, yet it would replace the entire ${totalLines}-line file), so it was cancelled; ` +
          'select the theorem you want to replace, or ask the assistant to output the complete file and try again'
      ),
    });
  }
  // 3) declaration：替换范围覆盖 > 60% 文件行 → 二次强确认（取消则不动）
  if (strategy === 'declaration' && coverageRatio > DECLARATION_STRONG_CONFIRM_RATIO) {
    result.needsStrongConfirm = true;
    result.strongConfirmMessage = tr(
      language,
      `注意：本次将替换原文件的 ${result.coveragePercent}%（策略：${STRATEGY_LABELS.declaration}）。` +
        '这接近整文件替换，确定继续吗？',
      `Note: this will replace ${result.coveragePercent}% of the original file (strategy: ${STRATEGY_LABELS_EN.declaration}). ` +
        'This is close to a whole-file replacement. Continue?'
    );
  }
  return result;
}

/**
 * 启发式判断代码块是否“被截断”（v0.2.1 补充安全阀，纯函数）。
 * 真实故障（真实 API 回归）：助手因 max_tokens 截断输出的“完整文件”停在 `/-- 13. …`
 * 文档注释中间（`unterminated comment`），但与目标文件的行级相似度仍可能 ≥0.55，
 * 被当成 full-file 应用后会删掉原文件后半部分。
 * 检测项（不解析 Lean 语法，只做括号/引号级别的启发式）：
 *  1) 块注释未闭合（Lean 块注释可嵌套；`/--` 文档注释也算块注释）；
 *  2) 字符串字面量未闭合；
 *  3) 代码围栏（``` / ~~~）未闭合；
 *  4) namespace / section / mutual 与 end 严重不匹配（开多闭少）。
 * @param {string} code 代码块
 * @returns {{truncated:boolean, reasons:string[]}}
 */
function detectTruncatedCode(code, language) {
  const text = normalizeText(code);
  const reasons = [];
  // ---- 1/2) 扫描块注释与字符串（-- 行注释里的内容不算）----
  let blockDepth = 0;
  let inLineComment = false;
  let inString = false;
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    const next = text[i + 1];
    if (inLineComment) {
      if (ch === '\n') inLineComment = false;
      continue;
    }
    if (inString) {
      if (ch === '\\') {
        i += 1; // 跳过转义字符
        continue;
      }
      if (ch === '"') inString = false;
      continue;
    }
    if (blockDepth > 0) {
      if (ch === '/' && next === '-') {
        blockDepth += 1; // Lean 块注释可嵌套
        i += 1;
        continue;
      }
      if (ch === '-' && next === '/') {
        blockDepth -= 1;
        i += 1;
        continue;
      }
      continue;
    }
    if (ch === '-' && next === '-') {
      inLineComment = true;
      i += 1;
      continue;
    }
    if (ch === '/' && next === '-') {
      blockDepth = 1;
      i += 1;
      continue;
    }
    if (ch === '"') inString = true;
  }
  if (blockDepth > 0) {
    reasons.push(
      tr(
        language,
        '块注释未闭合（/- 与 -/ 不匹配，文档注释 /-- 可能被截断）',
        'Block comment is not closed (/- and -/ do not match; the doc comment /-- may be truncated)'
      )
    );
  }
  if (inString) {
    reasons.push(tr(language, '字符串字面量未闭合', 'String literal is not closed'));
  }
  // ---- 3) 代码围栏未闭合（助手原文/代码块里带了围栏时）----
  const fenceLines = text.split('\n').filter((line) => /^\s*(```|~~~)/.test(line));
  if (fenceLines.length % 2 === 1) {
    reasons.push(tr(language, '代码围栏（``` / ~~~）未闭合', 'Code fence (``` / ~~~) is not closed'));
  }
  // ---- 4) namespace / section / mutual 与 end 严重不匹配 ----
  let opens = 0;
  let ends = 0;
  for (const line of text.split('\n')) {
    if (/^\s*(namespace|section|mutual)\b/.test(line)) opens += 1;
    if (/^\s*end\b/.test(line)) ends += 1;
  }
  if (opens > ends) {
    reasons.push(
      tr(
        language,
        `namespace/section 未闭合（${opens} 个开头，只有 ${ends} 个 end）`,
        `namespace/section is not closed (${opens} open, only ${ends} end)`
      )
    );
  }
  return { truncated: reasons.length > 0, reasons };
}

/**
 * 判定 applyEdit 的策略（§13.9；v0.2.1 修复“带 import 的片段被当成完整文件”）：
 *   full-file：与目标全文的行级相似度 ≥ 0.55（**不再**仅凭“有顶格 import”判定——
 *              这正是用户整份文件被替换的根因）；
 *   declaration：目标文件存在同名顶层声明（片段带 import 但相似度低时优先走这条）；
 *   selection：目标是活动编辑器且选区非空；
 *   insert：其余情况（带告警/原因，说明为什么没按完整文件处理）。
 * @param {string} baseText 目标文件全文
 * @param {string} code 代码块
 * @param {{hasSelection?: boolean}} [opts]
 * @returns {{strategy:'full-file'|'declaration'|'selection'|'insert'|'none', declaration?: object,
 *            similarity?: number, warning?: string}}
 */
function detectEditStrategy(baseText, code, opts) {
  const options = opts || {};
  const language = options.language;
  const codeText = String(code == null ? '' : code);
  if (!normalizeText(codeText).trim()) return { strategy: 'none' };
  const hasTopLevelImport = /^import\s+/m.test(normalizeText(codeText));
  const similarity = lineSimilarity(baseText, codeText);
  // full-file 必须相似度达标；仅“带顶格 import”不再视为完整文件（v0.2.1 根因修复）
  if (similarity >= FULL_FILE_MIN_SIMILARITY) return { strategy: 'full-file', similarity };
  const declaration = findDeclarationReplacement(baseText, codeText);
  if (declaration) {
    return {
      strategy: 'declaration',
      declaration,
      similarity,
      warning: hasTopLevelImport
        ? tr(
            language,
            `代码块带 import 但与当前文件相似度只有 ${percentText(similarity)}，已按「替换同名声明」处理。`,
            `The code block contains imports but its line similarity to the current file is only ${percentText(similarity)}; it was treated as "Replace same-name declaration".`
          )
        : '',
    };
  }
  if (options.hasSelection) return { strategy: 'selection', similarity };
  const warning = hasTopLevelImport
    ? tr(
        language,
        `代码块带 import 但与当前文件相似度只有 ${percentText(similarity)}，且目标文件没有同名声明，` +
          '已改为「插入代码」；若要整文件替换，请让助手输出完整文件。',
        `The code block contains imports but its line similarity to the current file is only ${percentText(similarity)}, and the target file has no declaration with the same name; ` +
          'it was changed to "Insert code". To replace the whole file, ask the assistant to output the complete file.'
      )
    : '';
  return { strategy: 'insert', similarity, warning };
}

/**
 * 应用后 Lean 校验失败 → 让助手解释报错并给出修改的 prompt（v0.3 explain_error）。
 * 纯函数，便于 mock 单测。行号按 1 基展示（后端 check_lean 的 line 是 0 基）。
 * @param {string} fileName 应用后的文件名
 * @param {Array<{line?:number,column?:number,message?:string}>} errors
 * @param {Array<{line?:number,column?:number,message?:string}>} [warnings]
 * @returns {string}
 */
function buildFixAfterApplyPrompt(fileName, errors, warnings, language) {
  if (normalizeLanguage(language) === 'en') {
    const errorList = Array.isArray(errors) ? errors : [];
    const warningList = Array.isArray(warnings) ? warnings : [];
    const label = String(fileName || 'the current Lean file');
    const lines = [
      `I applied the assistant's code to ${label}, but the resulting file did not pass Lean checking ` +
        `(${errorList.length} error${errorList.length === 1 ? '' : 's'}${warningList.length ? `, ${warningList.length} warning${warningList.length === 1 ? '' : 's'}` : ''}).`,
      '',
      'Lean errors (line numbers are 1-based):',
    ];
    const shown = errorList.slice(0, FIX_AFTER_APPLY_MAX_ERRORS);
    for (const item of shown) {
      const line = Math.max(0, Math.round(Number(item && item.line) || 0));
      const column = Math.max(0, Math.round(Number(item && item.column) || 0));
      const message = String((item && item.message) || 'Lean error').trim();
      lines.push(`- Line ${line + 1}, column ${column + 1}: ${message}`);
    }
    if (errorList.length > shown.length) {
      lines.push(`- (${errorList.length - shown.length} more error${errorList.length - shown.length === 1 ? '' : 's'} omitted)`);
    }
    lines.push('');
    lines.push(
      'Explain the root causes of these errors (e.g. a missing hypothesis, a type mismatch, wrong condition order / quantifier scope) ' +
        'and provide the corrected complete file (keeping the rest unchanged); I will apply it as a minimal diff. ' +
        'For conditions that still need proof, leave `have ... := by sorry` blank; do not write the complete proof for the error site.'
    );
    return lines.join('\n');
  }
  const errorList = Array.isArray(errors) ? errors : [];
  const warningList = Array.isArray(warnings) ? warnings : [];
  const label = String(fileName || '当前 Lean 文件');
  const lines = [
    `我刚才把助手的代码应用到了 ${label}，但应用后的文件没有通过 Lean 校验` +
      `（${errorList.length} 个错误${warningList.length ? `、${warningList.length} 条警告` : ''}）。`,
    '',
    'Lean 报错（行号从 1 开始）：',
  ];
  const shown = errorList.slice(0, FIX_AFTER_APPLY_MAX_ERRORS);
  for (const item of shown) {
    const line = Math.max(0, Math.round(Number(item && item.line) || 0));
    const column = Math.max(0, Math.round(Number(item && item.column) || 0));
    const message = String((item && item.message) || 'Lean 报错').trim();
    lines.push(`- 第 ${line + 1} 行第 ${column + 1} 列：${message}`);
  }
  if (errorList.length > shown.length) {
    lines.push(`- （其余 ${errorList.length - shown.length} 个错误已省略）`);
  }
  lines.push('');
  lines.push(
    '请解释这些报错的根因（是缺了哪个假设、类型不匹配，还是条件顺序/量词作用域错），' +
      '并给出修正后的完整文件（保留其余内容不变），我会按最小 diff 应用；' +
      '仍需证明的条件用 have ... := by sorry 留空，不要直接代写报错处的证明。'
  );
  return lines.join('\n');
}

// ---------------------------------------------------------------------------
// Python 后端进程管理
// ---------------------------------------------------------------------------

/**
 * 管理 server.py 子进程：懒启动、JSONL 请求/事件分发、超时、取消、崩溃重启。
 * stdout 每行一个 JSON；stdout 之外的人类可读日志走 OutputChannel。
 */
class BackendClient {
  /**
   * @param {string} extensionPath 扩展根目录（同时也是 Python 的 project root）
   * @param {string} projectRoot
   */
  constructor(extensionPath, projectRoot) {
    this.extensionPath = extensionPath;
    this.serverPath = path.join(extensionPath, 'python', 'server.py');
    this.projectRoot = projectRoot;
    this.proc = null;
    this.pending = new Map();
    this.counter = 0;
    this.ready = false;
    this.version = '';
    this.failureCount = 0;
    this._countedForThisProc = false;
    this._starting = null;
    this.disposed = false;
    this.stderrTail = [];
  }

  log(message) {
    logLine(`[后端] ${message}`);
  }

  /** v0.9（§21.3）：后端进程管理错误的界面语言（每次实时读配置）。 */
  language() {
    return readConfig().language;
  }

  isReady() {
    return !!(this.ready && this.proc && this.proc.exitCode === null && !this.proc.killed);
  }

  /** 懒启动：已就绪直接返回；并发调用共享同一次启动过程。 */
  ensureStarted() {
    if (this.disposed) {
      return Promise.reject(new Error(tr(this.language(), '扩展已停用', 'The extension has been deactivated')));
    }
    if (this.isReady()) return Promise.resolve({ ok: true, version: this.version });
    if (this._starting) return this._starting;
    const starting = this._spawn().then(
      (info) => {
        this._starting = null;
        return info;
      },
      (err) => {
        this._starting = null;
        throw err;
      }
    );
    this._starting = starting;
    return starting;
  }

  /** 实际 spawn + 等 ping；失败会杀掉半启动的进程并计数。 */
  async _spawn() {
    if (this.failureCount >= MAX_RESTART_FAILURES) {
      throw new Error(
        tr(
          this.language(),
          `后端已连续启动失败 ${this.failureCount} 次，已停止自动重启。请检查设置 leanProofCoach.pythonPath，` +
            '修正后执行命令「Lean 证明助手：重启后端」。',
          `The backend failed to start ${this.failureCount} times in a row, so automatic restarts have stopped. Check the leanProofCoach.pythonPath setting, ` +
            'then run the "Lean Proof Coach: Restart Backend" command.'
        )
      );
    }
    const cfg = readConfig();
    const pythonPath = cfg.pythonPath;
    this.log(`启动：${pythonPath} "${this.serverPath}" --project-root "${this.projectRoot}"`);
    const child = cp.spawn(pythonPath, [this.serverPath, '--project-root', this.projectRoot], {
      cwd: this.projectRoot,
      env: { ...process.env, PYTHONUNBUFFERED: '1', PYTHONIOENCODING: 'utf-8' },
      stdio: ['pipe', 'pipe', 'pipe'],
    });
    this.proc = child;
    this.ready = false;
    this._countedForThisProc = false;

    child.on('error', (err) => {
      this.log(`进程错误：${err.message}`);
      if (this.proc === child) {
        this.ready = false;
        this._bumpFailure();
        this._rejectAll(
          new Error(
            tr(
              this.language(),
              `无法启动 Python 后端（${pythonPath}）：${err.message}`,
              `Could not start the Python backend (${pythonPath}): ${err.message}`
            )
          )
        );
      }
    });
    child.on('exit', (code, signal) => this._onExit(child, code, signal));

    if (child.stdout) {
      const rl = readline.createInterface({ input: child.stdout });
      rl.on('line', (line) => this._handleLine(line));
      rl.on('error', (err) => this.log(`读取 stdout 出错：${err.message}`));
    }
    if (child.stderr) {
      const errRl = readline.createInterface({ input: child.stderr });
      errRl.on('line', (line) => {
        const text = String(line);
        this.stderrTail.push(text);
        if (this.stderrTail.length > 100) this.stderrTail.shift();
        this.log(`[python] ${text}`);
      });
      errRl.on('error', () => {
        /* 忽略 */
      });
    }

    try {
      const info = await this.requestNow('ping', {}, { timeout: PING_TIMEOUT_MS }).promise;
      this.ready = true;
      this.version = (info && info.version) || '';
      this.failureCount = 0;
      this._countedForThisProc = false;
      this.log(
        `就绪：v${this.version || '?'}，python ${(info && info.python) || '?'}，pid ${(info && info.pid) || '?'}`
      );
      return info || { ok: true };
    } catch (err) {
      this._bumpFailure();
      const tail = this.stderrTail.slice(-3).join(' | ');
      this.log(`启动后 ping 失败（连续失败 ${this.failureCount}/${MAX_RESTART_FAILURES}）：${err.message}`);
      this._killChild(child);
      throw new Error(
        tr(
          this.language(),
          `Python 后端启动失败：${err.message}${tail ? `（stderr 末尾：${truncateText(tail, 400)}）` : ''}`,
          `The Python backend failed to start: ${err.message}${tail ? ` (stderr tail: ${truncateText(tail, 400)})` : ''}`
        )
      );
    }
  }

  /**
   * 发请求（同步返回 {id, promise}；不负责启动，调用方先 ensureStarted）。
   * @param {string} type
   * @param {object} payload
   * @param {{timeout?: number, onEvent?: Function}} [opts]
   */
  requestNow(type, payload, opts = {}) {
    const id = `r-${++this.counter}`;
    const timeoutMs = opts.timeout || REQUEST_TIMEOUT_MS;
    const promise = new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        this.log(`请求 ${id}（${type}）超时（${Math.round(timeoutMs / 1000)}s）`);
        reject(
          new Error(
            tr(
              this.language(),
              `后端响应超时（${Math.round(timeoutMs / 1000)} 秒），请稍后重试。`,
              `The backend timed out (${Math.round(timeoutMs / 1000)}s); please try again later.`
            )
          )
        );
      }, timeoutMs);
      if (timer.unref) timer.unref();
      this.pending.set(id, { type, resolve, reject, onEvent: opts.onEvent, timer });
      try {
        this._write({ id, type, payload: payload || {} });
      } catch (err) {
        this._settlePending(id);
        reject(err);
      }
    });
    return { id, promise };
  }

  /** 发请求（先确保后端启动）。@returns {Promise<{id:string, promise:Promise}>} */
  async request(type, payload, opts = {}) {
    await this.ensureStarted();
    return this.requestNow(type, payload, opts);
  }

  /** 健康检查：确保启动后 ping。 */
  async healthPing() {
    await this.ensureStarted();
    const req = this.requestNow('ping', {}, { timeout: PING_TIMEOUT_MS });
    return req.promise;
  }

  /** 取消指定 chat 请求（发 cancel，不等待结果）。 */
  cancel(target) {
    if (!target) return;
    if (!this.pending.has(target)) {
      this.log(`取消 ${target}：该请求已结束`);
      return;
    }
    const cancelId = `c-${++this.counter}`;
    try {
      this._write({ id: cancelId, type: 'cancel', payload: { target } });
      this.log(`已发送取消：${target}`);
    } catch (err) {
      this._fail(target, err);
    }
  }

  /** 手动重启：清空失败计数、杀掉旧进程（已有 pending 全部报错）。 */
  reset() {
    this.failureCount = 0;
    this._countedForThisProc = false;
    this.ready = false;
    this.version = '';
    const child = this.proc;
    this.proc = null;
    this._rejectAll(
      new Error(
        tr(this.language(), '后端正在重启，本次请求已取消。', 'The backend is restarting; this request was cancelled.')
      )
    );
    if (child) {
      try {
        if (child.stdin && child.stdin.writable) {
          child.stdin.write(`${JSON.stringify({ id: 'shutdown', type: 'shutdown', payload: {} })}\n`);
        }
      } catch (err) {
        /* 忽略 */
      }
      try {
        child.kill('SIGTERM');
      } catch (err) {
        /* 忽略 */
      }
      const timer = setTimeout(() => {
        try {
          child.kill('SIGKILL');
        } catch (err) {
          /* 忽略 */
        }
      }, 1500);
      if (timer.unref) timer.unref();
    }
  }

  /** 停止进程（deactivate 用），返回 Promise 等进程退出或超时。 */
  dispose() {
    this.disposed = true;
    this._rejectAll(new Error(tr(this.language(), '扩展已停用', 'The extension has been deactivated')));
    const child = this.proc;
    this.proc = null;
    this.ready = false;
    if (!child || child.exitCode !== null) {
      this._starting = null;
      return Promise.resolve();
    }
    return new Promise((resolve) => {
      let done = false;
      const finish = () => {
        if (done) return;
        done = true;
        clearTimeout(hardTimer);
        resolve();
      };
      const hardTimer = setTimeout(() => {
        try {
          child.kill('SIGKILL');
        } catch (err) {
          /* 忽略 */
        }
        finish();
      }, 2500);
      if (hardTimer.unref) hardTimer.unref();
      child.once('exit', finish);
      try {
        if (child.stdin && child.stdin.writable) {
          child.stdin.write(`${JSON.stringify({ id: 'shutdown', type: 'shutdown', payload: {} })}\n`);
          child.stdin.end();
        }
      } catch (err) {
        /* 忽略 */
      }
      const softTimer = setTimeout(() => {
        try {
          child.kill('SIGTERM');
        } catch (err) {
          /* 忽略 */
        }
      }, 800);
      if (softTimer.unref) softTimer.unref();
    });
  }

  // ---- 内部实现 ----

  _write(obj) {
    const child = this.proc;
    if (!child || child.exitCode !== null || child.killed) {
      throw new Error(
        tr(
          this.language(),
          'Python 后端进程不可用，请稍后重试或执行「重启后端」。',
          'The Python backend process is not available; try again later or run "Restart Backend".'
        )
      );
    }
    if (!child.stdin || child.stdin.destroyed || !child.stdin.writable) {
      throw new Error(
        tr(
          this.language(),
          'Python 后端 stdin 不可用，请执行「重启后端」。',
          'The Python backend stdin is not available; run "Restart Backend".'
        )
      );
    }
    child.stdin.write(`${JSON.stringify(obj)}\n`, 'utf8');
  }

  _handleLine(line) {
    const text = String(line || '').trim();
    if (!text) return;
    let msg;
    try {
      msg = JSON.parse(text);
    } catch (err) {
      this.log(`无法解析后端 stdout（已忽略）：${truncateText(text, 300)}`);
      return;
    }
    if (!msg || typeof msg !== 'object') {
      this.log(`后端输出不是 JSON 对象（已忽略）：${truncateText(text, 200)}`);
      return;
    }
    const id = msg.id;
    if (msg.type === 'event') {
      const pending = this.pending.get(id);
      if (pending && typeof pending.onEvent === 'function') {
        try {
          pending.onEvent(msg);
        } catch (err) {
          this.log(`onEvent 回调异常：${err && err.message ? err.message : err}`);
        }
      }
      if (msg.event === 'done') this._settle(id, msg);
      else if (msg.event === 'error') {
        this._fail(
          id,
          new Error(msg.message || tr(this.language(), '后端返回错误', 'The backend returned an error'))
        );
      }
      else if (!pending) this.log(`收到未知请求 ${id} 的事件 ${msg.event}（已忽略）`);
      return;
    }
    if (msg.type === 'result') {
      this._settle(id, msg.result);
      return;
    }
    if (msg.type === 'error') {
      const err = new Error(msg.message || tr(this.language(), '后端错误', 'Backend error'));
      err.code = msg.code || '';
      this._fail(id, err);
      return;
    }
    this.log(`未知后端消息类型：${truncateText(text, 200)}`);
  }

  _settlePending(id) {
    const pending = this.pending.get(id);
    if (!pending) return null;
    this.pending.delete(id);
    clearTimeout(pending.timer);
    return pending;
  }

  _settle(id, value) {
    const pending = this._settlePending(id);
    if (pending) pending.resolve(value);
  }

  _fail(id, err) {
    const pending = this._settlePending(id);
    if (pending) pending.reject(err);
  }

  _rejectAll(err) {
    const entries = Array.from(this.pending.values());
    this.pending.clear();
    for (const pending of entries) {
      clearTimeout(pending.timer);
      try {
        pending.reject(err);
      } catch (e) {
        /* 忽略 */
      }
    }
  }

  _onExit(child, code, signal) {
    if (this.proc !== child) return; // 旧进程/已被 reset 替换，不重复处理
    this.ready = false;
    this.proc = null;
    this._rejectAll(
      new Error(
        tr(
          this.language(),
          `Python 后端进程已退出（code=${code}，signal=${signal || '无'}），本次请求未完成；下一次请求会自动重启。`,
          `The Python backend process exited (code=${code}, signal=${signal || 'none'}); this request did not complete. The next request will restart it automatically.`
        )
      )
    );
    if (this.disposed) return;
    this._bumpFailure();
    if (this.failureCount >= MAX_RESTART_FAILURES) {
      this.log(`后端连续失败 ${this.failureCount} 次，已停止自动重启；可执行命令「重启后端」恢复。`);
    } else {
      this.log(`后端进程退出（code=${code}，signal=${signal || '无'}）；下次请求会自动重启。`);
    }
  }

  _bumpFailure() {
    if (this.disposed) return;
    if (this._countedForThisProc) return;
    this._countedForThisProc = true;
    this.failureCount += 1;
  }

  _killChild(child) {
    if (!child) return;
    try {
      if (child.stdin && child.stdin.writable) {
        child.stdin.write(`${JSON.stringify({ id: 'shutdown', type: 'shutdown', payload: {} })}\n`);
      }
    } catch (err) {
      /* 忽略 */
    }
    try {
      child.kill('SIGTERM');
    } catch (err) {
      /* 忽略 */
    }
    const timer = setTimeout(() => {
      try {
        child.kill('SIGKILL');
      } catch (err) {
        /* 忽略 */
      }
    }, 1200);
    if (timer.unref) timer.unref();
  }
}

// ---------------------------------------------------------------------------
// Webview 视图 + 业务桥接
// ---------------------------------------------------------------------------

class LeanCoachController {
  /**
   * @param {vscode.ExtensionContext} context
   * @param {BackendClient} backend
   * @param {vscode.DiagnosticCollection} diagnostics
   */
  constructor(context, backend, diagnostics) {
    this.context = context;
    this.backend = backend;
    this.diagnostics = diagnostics;
    this.extensionVersion =
      (context.extension && context.extension.packageJSON && context.extension.packageJSON.version) ||
      EXTENSION_VERSION;

    this.view = null;
    this.webview = null;
    this.history = []; // [{role:'user'|'assistant', content:string}]
    this.backendVersion = '';
    this.detectedLeanEnv = '';
    this.activeChatId = null;
    this._viewReady = false;
    this._readyPromise = null;
    this._readyResolve = null;
    this._warnedBackendFailure = false;
    this._viewDisposables = [];

    // ---- v0.4（§16）多平台状态 ----
    const initialConfigV4 = readConfig();
    this.provider = initialConfigV4.provider; // 当前 API 平台 id
    this.providers = normalizeProviderList(PROVIDER_FALLBACKS); // 平台注册表（后端 providers 请求成功后替换）
    this.models = modelsForProvider(this.provider, this.providers); // 当前平台模型 [{id,name}]
    this._providersLoaded = false; // 是否已从后端拿到注册表（避免重复请求）
    this._legacyKeyMigration = null; // 旧单一 Key → 分平台 Key 的迁移 Promise（单飞）
    this._apiKeyConsuming = null; // v0.7（§19.3）：设置项 apiKey 写穿的单飞 Promise（防止清空设置递归）
    this._warnedCustomBaseUrl = false; // custom 未填 Base URL 的提示只记一次

    // ---- v0.2（§13）状态 ----
    this.selectedContextUri = ''; // 选中的上下文文件 uri；空串 = 跟随活动编辑器
    this.lastCursors = new Map(); // uri → {line, character}（0 基，非活动文件的上次光标）
    this.goalsCache = new Map(); // uri → 最近一次成功的 goals 结果（含 version，用于失效）
    this.currentGoals = null; // 最近一次推送给 Webview 的 goals 载荷
    this._messageContexts = new Map(); // 聊天请求 id → 本轮上下文快照（applyEdit 用）
    this._autoOpenedOnce = false; // 本窗口是否已经因 Lean 文件自动打开过面板（§13.8）
    this._goalsTimer = null; // goals 防抖计时器
    this._goalsForce = false; // 防抖窗口内是否收到强制刷新
    this._goalsInFlight = false; // 单飞标记
    this._goalsQueued = false; // 请求期间又来了新触发，结束后补一次
    this._goalsSeq = 0; // 请求序号：旧序号响应直接丢弃
    this._filesTimer = null; // files 推送的合并计时器
    this._lastLeanEnvPath = initialConfigV4.leanEnvPath;
    this._lastAutoGoals = initialConfigV4.autoGoals;
    // v0.9（§21.3）：记录最近一次已知语言，handleConfigChange 里检测 language 变化（不重建 HTML，只 postState）
    this._lastLanguage = initialConfigV4.language;
  }

  /** v0.9（§21.3）：当前界面语言（每次实时读配置，设置页/菜单切换后立即生效）。 */
  currentLanguage() {
    return readConfig().language;
  }

  // ---- WebviewViewProvider 接口 ----

  resolveWebviewView(webviewView) {
    this._disposeViewSubscriptions();
    this.view = webviewView;
    this.webview = webviewView.webview;
    this._viewReady = false;
    this._readyPromise = new Promise((resolve) => {
      this._readyResolve = resolve;
    });
    this.webview.options = {
      enableScripts: true,
      localResourceRoots: [vscode.Uri.joinPath(this.context.extensionUri, 'media')],
    };
    this.webview.html = this.buildHtml(this.webview);
    const messageDisposable = this.webview.onDidReceiveMessage((message) => {
      this.handleMessage(message).catch((err) => {
        logLine(`[webview] 处理消息失败：${err && err.stack ? err.stack : err}`);
      });
    });
    if (messageDisposable) this._viewDisposables.push(messageDisposable);
    if (typeof webviewView.onDidDispose === 'function') {
      const disposable = webviewView.onDidDispose(() => {
        if (this.view === webviewView) {
          this.view = null;
          this.webview = null;
          this._viewReady = false;
        }
      });
      if (disposable) this._viewDisposables.push(disposable);
    }
    // resolve 时先推一次 state / context / files（webview 脚本就绪后会自己再要一次 ready）。
    this.postState();
    this.postContext();
    this.postFiles();
    // 用户打开面板即视为“需要使用后端”：此时才懒启动，激活扩展本身不 spawn。
    this.ensureBackendAndModels(true);
  }

  _disposeViewSubscriptions() {
    for (const disposable of this._viewDisposables) {
      try {
        disposable.dispose();
      } catch (err) {
        /* 忽略 */
      }
    }
    this._viewDisposables = [];
  }

  /**
   * 生成 webview HTML（CSP + nonce + 静态骨架，交互逻辑在 media/chat.js）。
   * v0.7（§19.1）UI 方案 A（Copilot Chat 极简）：
   *  - Header：品牌行 + 右侧 #new-session（＋）与 #more-menu（⋯）+ #more-menu-panel（默认 hidden，
   *    分组按钮 data-command 走 runCommand 白名单；后端状态收成品牌行里的状态点 #backend-line）；
   *  - 消息区 #messages / 空状态 #empty-state / toast 保留；
   *  - Composer（footer.composer）自上而下：#diag-card（诊断卡片，默认 hidden）→
   *    .composer-context-row（#context-chip、#selection-chip、spacer、#goals-chip）→
   *    #context-panel（弹出面板，默认 hidden，由 chip 切换，不再是 details 文档流）→
   *    .input-row > #input → .composer-bottom（#mode-select 紧凑模式下拉、#provider-select、
   *    #model-select、#refresh-models、spacer、#stop hidden、圆形 ↑ #send）→ 键盘提示。
   *  - 删除：底部 #open-system-prompt / #open-settings（改由 ⋯ 菜单）、旧平台/模型行与旧发送/新建行
   *    （统一进 .composer-bottom 与 Header）、旧 .context-row、旧 details 版上下文面板；
   *    Webview 内仍无 #settings 面板。
   */
  buildHtml(webview) {
    const nonce = crypto.randomBytes(16).toString('base64');
    const mediaRoot = vscode.Uri.joinPath(this.context.extensionUri, 'media');
    const styleUri = webview.asWebviewUri(vscode.Uri.joinPath(mediaRoot, 'chat.css')).toString();
    const scriptUri = webview.asWebviewUri(vscode.Uri.joinPath(mediaRoot, 'chat.js')).toString();
    // v0.9（§21.3）：菜单/诊断卡片等初始文案按当前语言；其余静态文案可由 Webview applyLanguage 更新。
    const language = this.currentLanguage();
    const isEn = language === 'en';
    const modeLabels = modeLabelsFor(language);
    const csp = [
      "default-src 'none'",
      `style-src ${webview.cspSource} 'unsafe-inline'`,
      `script-src 'nonce-${nonce}'`,
      `img-src ${webview.cspSource} data:`,
    ].join('; ');
    // 视图容器图标（内联 SVG，与 media/icon.svg 同款）
    const brandIcon = `<svg class="brand-svg" xmlns="http://www.w3.org/2000/svg" width="20" height="20" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M4.4 3.6c.66 0 1.2.54 1.2 1.2v5.05h5.63c.66 0 1.2.54 1.2 1.2s-.54 1.2-1.2 1.2H5.6v7.15c0 .66-.54 1.2-1.2 1.2s-1.2-.54-1.2-1.2V4.8c0-.66.54-1.2 1.2-1.2Z"/><path d="M20.86 8.02c.47.47.47 1.23 0 1.7l-7.03 7.03a1.2 1.2 0 0 1-1.7 0l-3.38-3.38a1.2 1.2 0 1 1 1.7-1.7l2.53 2.53 6.18-6.18c.47-.47 1.23-.47 1.7 0Z"/></svg>`;
    // v0.7（§19.1）：⋯ 菜单按钮（与 WEBVIEW_COMMAND_ALLOWLIST 同源；组间分隔线）
    // v0.9（§21.3）：顶部语言区（.more-menu-lang + 分隔线），菜单文案按当前语言。
    const langAreaHtml = [
      '          <div class="more-menu-lang" role="group" aria-label="Language / 语言">',
      '            <span class="more-menu-lang-label">Language / 语言</span>',
      `            <button type="button" class="more-menu-lang-btn${language === 'zh-CN' ? ' active' : ''}" data-set-language="zh-CN" aria-pressed="${language === 'zh-CN'}" title="简体中文">中文</button>`,
      `            <button type="button" class="more-menu-lang-btn${language === 'en' ? ' active' : ''}" data-set-language="en" aria-pressed="${language === 'en'}" title="English">English</button>`,
      '          </div>',
      '          <div class="more-menu-sep" role="separator"></div>',
    ].join('\n');
    const menuHtml = MORE_MENU_GROUPS.map((group, groupIndex) => {
      const items = group
        .map(
          (item) =>
            `          <button type="button" class="more-menu-item" role="menuitem" data-command="${item.command}">${moreMenuLabel(item, language)}</button>`
        )
        .join('\n');
      const sep = groupIndex > 0 ? '          <div class="more-menu-sep" role="separator"></div>\n' : '';
      return `${sep}${items}`;
    }).join('\n');
    return `<!DOCTYPE html>
<html lang="${language}">
<head>
  <meta charset="UTF-8">
  <meta http-equiv="Content-Security-Policy" content="${csp}">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <link rel="stylesheet" href="${styleUri}">
  <title>${isEn ? 'Lean Proof Coach' : 'Lean 证明助手'}</title>
</head>
<body>
  <div id="app" class="app">
    <header class="topbar">
      <div class="brand-row">
        <span class="brand-icon">${brandIcon}</span>
        <h1 class="brand-title">Lean 证明助手</h1>
        <span id="version-badge" class="version-badge" title="扩展版本"></span>
        <span id="backend-line" class="backend-status" title="后端状态">
          <span id="backend-dot" class="dot dot-off"></span>
          <span id="backend-text" class="sr-only">后端未连接</span>
        </span>
        <span class="spacer"></span>
        <button id="new-session" class="icon-btn header-btn" type="button" title="新建会话" aria-label="新建会话">＋</button>
        <div class="more-menu-wrap">
          <button id="more-menu" class="icon-btn header-btn" type="button" title="更多操作" aria-label="更多操作" aria-haspopup="menu" aria-expanded="false">⋯</button>
          <div id="more-menu-panel" class="more-menu-panel" role="menu" aria-label="${isEn ? 'More actions' : '更多操作'}" hidden>
${langAreaHtml}
${menuHtml}
          </div>
        </div>
      </div>
    </header>

    <main id="messages" class="messages" aria-live="polite">
      <div id="empty-state" class="empty-state">
        <div class="empty-icon" aria-hidden="true">⊢</div>
        <h2 class="empty-title">你好，我是 Lean 证明助手</h2>
        <p class="empty-text">直接提问，或粘贴 Lean 报错；解释与补全会结合当前 Lean 文件（以及目标状态）；也可以描述一个数学事实，查询 Mathlib 定理名称。</p>
        <div class="examples">
          <button type="button" class="example" data-example="请补全当前 Lean 文件第 61–79 行里的机械步骤；非机械的洞保留 sorry 并说明原因。">补全第 61–79 行的机械步骤</button>
          <button type="button" class="example" data-example="我的证明里 x > 0，却用 exact hx 去证 x ≥ 0 报错了，请解释原因并给出修改建议。">解释「x > 0 却用 exact hx 证 x ≥ 0」的报错</button>
          <button type="button" class="example" data-example="当前文件里有类型不匹配的 Lean 报错，请指出是缺了哪个条件、还是条件顺序错了，并给出修改。">解释当前文件的类型不匹配报错</button>
          <button type="button" class="example" data-example="两个偶数之和是偶数，应该用哪个 Mathlib 定理？" data-mode="mathlib_lookup">查询「两个偶数之和是偶数」的定理名称</button>
        </div>
        <p class="empty-note">上下文自动附带：选中时只发送选中部分，未选中时发送整份内容（含 Lean 诊断与目标状态）。API Key、平台与提示词可在 VS Code 设置或右上角 ⋯ 菜单中配置；Codex（ChatGPT 订阅）无需 Key，登录请用菜单「登录 Codex（订阅）」。</p>
      </div>
    </main>

    <footer class="composer">
      <div id="diag-card" class="diag-card" role="status" hidden>
        <span class="diag-icon" aria-hidden="true">!</span>
        <div class="diag-main">
          <div id="diag-title" class="diag-title"></div>
          <div id="diag-message" class="diag-message"></div>
        </div>
        <select id="diag-select" class="diag-select" aria-label="选择要解释的报错" hidden></select>
        <span id="diag-count" class="diag-count"></span>
        <button id="diag-explain" class="btn btn-primary btn-small diag-explain" type="button" title="${isEn ? 'Explain this error' : '解释这条报错'}">${isEn ? 'Explain' : '解释'}</button>
        <button id="diag-dismiss" class="icon-btn diag-dismiss" type="button" title="${isEn ? 'Dismiss diagnostic card' : '关闭诊断卡片'}" aria-label="${isEn ? 'Dismiss diagnostic card' : '关闭诊断卡片'}">×</button>
      </div>

      <div class="composer-context-row">
        <button id="context-chip" class="chip chip-context" type="button" title="查看上下文与目标状态" aria-controls="context-panel" aria-expanded="false"><span class="chip-text">上下文</span></button>
        <span id="selection-chip" class="chip chip-selection"><span class="chip-text">未选中</span></span>
        <span class="spacer"></span>
        <button id="goals-chip" class="chip chip-goals" type="button" title="查看 Lean 目标状态" aria-controls="context-panel" aria-expanded="false"><span class="chip-text">⊢ 目标状态</span></button>
      </div>

      <div id="context-panel" class="context-panel" role="region" aria-label="上下文与目标状态" hidden>
        <div class="context-panel-body">
          <div id="context-hint" class="context-hint">选中时只发送选中部分，未选中时发送整份内容（自动附带）</div>
          <div class="context-file-row">
            <select id="context-file" class="select" title="聊天上下文文件：跟随活动编辑器，或指定某个打开的 Lean 文件" aria-label="上下文文件">
              <option value="">跟随活动编辑器</option>
            </select>
            <button id="refresh-files" class="icon-btn" type="button" title="刷新 Lean 文件列表" aria-label="刷新 Lean 文件列表">↻</button>
          </div>
          <div class="goals-head">
            <span class="goals-title">目标状态</span>
            <span id="goals-status" class="goals-status idle" title="Lean LSP 目标状态">未查询</span>
          </div>
          <div id="goals-content" class="goals-content"><div class="goals-hint">把光标移到 Lean 文件的目标处，稍候会显示当前目标。</div></div>
          <div id="goals-meta" class="goals-meta"></div>
          <div class="goals-foot">
            <button id="refresh-goals" class="icon-btn" type="button" title="手动刷新目标状态" aria-label="手动刷新目标状态">↻</button>
            <label class="switch small goals-auto" title="光标移动时自动刷新目标状态（关闭后只能手动刷新）">
              <input type="checkbox" id="auto-goals" checked aria-label="自动刷新目标状态">
              <span class="switch-track"></span><span class="switch-label">自动</span>
            </label>
          </div>
        </div>
      </div>

      <div class="input-row">
        <textarea id="input" class="input textarea" rows="3" placeholder="问点什么，或粘贴 Lean 报错…" aria-label="输入框"></textarea>
      </div>

      <div class="composer-bottom">
        <div class="mode-compact" title="选择功能模式">
          <span class="mode-compact-label" aria-hidden="true">模式</span>
          <select id="mode-select" class="mode-select" aria-label="功能模式">
            <option value="fill_mechanical">${modeLabels.fill_mechanical}</option>
            <option value="explain_error">${modeLabels.explain_error}</option>
            <option value="mathlib_lookup">${modeLabels.mathlib_lookup}</option>
          </select>
        </div>
        <select id="provider-select" class="select select-provider" title="选择 API 平台" aria-label="API 平台"></select>
        <select id="model-select" class="select select-model" title="选择模型" aria-label="模型"></select>
        <button id="refresh-models" class="icon-btn" type="button" title="刷新模型列表" aria-label="刷新模型列表">↻</button>
        <span class="spacer"></span>
        <button id="stop" class="btn btn-danger btn-small" type="button" hidden>停止</button>
        <button id="send" class="send-btn" type="button" title="发送（Enter）" aria-label="发送">↑</button>
      </div>
      <div class="composer-hint"><span>${isEn ? 'Explanations are requested only when you click the diagnostic card · switches to Explain mode' : '点诊断卡片才会请求解释 · 自动切到解释模式'}</span><span class="spacer"></span><span>${isEn ? 'Enter to send · Shift+Enter for a new line' : 'Enter 发送 · Shift+Enter 换行'}</span></div>
    </footer>
  </div>
  <div id="toast" class="toast" hidden></div>
  <script nonce="${nonce}" src="${scriptUri}"></script>
</body>
</html>`;
  }

  /** 向 webview 发消息（视图不在时静默忽略）。 */
  post(message) {
    const webview = this.webview;
    if (!webview || typeof webview.postMessage !== 'function') return;
    try {
      const result = webview.postMessage(message);
      if (result && typeof result.then === 'function') {
        result.then(
          () => {},
          () => {}
        );
      }
    } catch (err) {
      logLine(`[webview] postMessage 失败：${err && err.message ? err.message : err}`);
    }
  }

  /**
   * 推送 state（配置、平台/模型、密钥状态、后端状态）。
   * v0.4（§16.4）：只回当前平台的 hasKey/keyPreview，绝不明文回传 Key；新增 provider/providers/baseUrl。
   * v0.6（§18.2）：新增 requiresKey（Codex（ChatGPT 订阅）为 false）；codex 平台跳过 API Key 读取。
   * 即使 Webview 不再显示平台提示行，这些字段仍保留供旧 Webview / 调试兼容。
   * v0.9（§21.3）：新增 language（zh-CN|en）、当前语言的 modeLabels 与 menuLabels（12 项 command → 标签）。
   */
  async postState() {
    const cfg = readConfig();
    const language = cfg.language;
    const provider = normalizeProviderId(this.provider, this.providers);
    const requiresKey = providerRequiresKey(provider, this.providers);
    let key = '';
    if (requiresKey) {
      try {
        key = await this.providerApiKey(provider);
      } catch (err) {
        key = '';
      }
    }
    const target = this.describeContextTarget();
    this.post({
      type: 'state',
      // ---- v0.4（§16.4）：当前平台 / 平台注册表 / 当前平台覆盖的 Base URL ----
      provider,
      providers: this.providers,
      baseUrl: cfg.baseUrl,
      model: cfg.model,
      models: this.models,
      // ---- v0.2（§13.4）----
      autoGoals: cfg.autoGoals,
      autoOpenWithLeanFile: cfg.autoOpenWithLeanFile,
      contextSource: target.contextSource,
      selectedFileName: target.selectedFileName,
      selectedFileUri: target.selectedFileUri,
      // ---- 密钥（按当前平台） ----
      hasKey: !!key,
      keyPreview: makeKeyPreview(key, language),
      requiresKey, // v0.6：Codex（ChatGPT 订阅）无需 API Key
      backend: { ok: this.backend.isReady(), version: this.backendVersion || this.backend.version || '' },
      leanEnv: cfg.leanEnvPath || this.detectedLeanEnv || '',
      systemPromptPath: cfg.systemPromptPath,
      version: this.extensionVersion,
      // ---- v0.9（§21.3）：语言 / 本地化标签 ----
      language,
      modeLabels: modeLabelsFor(language),
      menuLabels: moreMenuLabels(language),
    });
  }

  /**
   * 推送编辑器/上下文文件摘要（§9.3 v0.2 的 context 消息）。
   * v0.7（§19.2）：新增 `diagnostics`（来自 buildEditorContext：有选区时只含选区行内诊断，
   * 否则整文件诊断，最多 50 条；line/column 1 基、severity 为 error/warning/... 字符串）
   * 以及 `hasSelection` / `selectionLines`，供 Webview 的诊断卡片与上下文/选区 chips 使用；
   * 其余旧字段（fileName / selectionPreview / hasEditor / selectedFileName / selectedFileUri /
   * contextSource / cursorLine / dirty）原样保留，旧 Webview 兼容。
   */
  postContext() {
    const target = this.describeContextTarget();
    // 复用 buildEditorContext 的结果：选区过滤、诊断上限、goals 缓存等语义与 chat 上下文完全一致
    const context = buildEditorContext(this.selectedContextUri, {
      lastCursors: this.lastCursors,
      goalsCache: this.goalsCache,
    });
    const diagnostics = Array.isArray(context.diagnostics) ? context.diagnostics : [];
    const hasSelection = context.selection_only === true;
    const selectionLines = hasSelection
      ? Math.max(0, (Number(context.selection_end_line) || 0) - (Number(context.selection_start_line) || 0) + 1)
      : 0;
    this.post({
      type: 'context',
      fileName: target.fileName,
      selectionPreview: target.selectionPreview,
      hasEditor: target.hasEditor,
      selectedFileName: target.selectedFileName,
      selectedFileUri: target.selectedFileUri,
      contextSource: target.contextSource,
      cursorLine: target.cursorLine,
      dirty: target.dirty,
      // ---- v0.7（§19.2）诊断卡片 / chips 数据 ----
      diagnostics,
      hasSelection,
      selectionLines,
    });
  }

  /** 等 webview 的 ready 消息（超时返回 false）。 */
  waitForViewReady(timeoutMs = 10000) {
    if (this._viewReady && this.webview) return Promise.resolve(true);
    if (!this._readyPromise) return Promise.resolve(false);
    return new Promise((resolve) => {
      let settled = false;
      const timer = setTimeout(() => {
        if (settled) return;
        settled = true;
        resolve(false);
      }, timeoutMs);
      if (timer.unref) timer.unref();
      this._readyPromise.then(() => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        resolve(true);
      });
    });
  }

  // ---- 上下文文件 / 文件列表（§13.7） ----

  /** 当前打开的所有 Lean 文本文档（活动文件排最前）。 */
  leanDocuments() {
    return leanDocumentsFromWorkspace();
  }

  /** 合并推送 files 消息（打字等高频事件用延迟合并）。 */
  scheduleFilesPush(delay = 200) {
    if (this._filesTimer) clearTimeout(this._filesTimer);
    this._filesTimer = setTimeout(() => {
      this._filesTimer = null;
      this.postFiles();
    }, Math.max(0, delay));
    if (this._filesTimer.unref) this._filesTimer.unref();
  }

  /** 推送 files 消息（§13.4）：当前打开的 Lean 文件列表，活动文件排最前。 */
  postFiles() {
    const editor = vscode.window ? vscode.window.activeTextEditor : null;
    const activeDoc = editor && editor.document ? editor.document : null;
    const files = leanDocumentsFromWorkspace().map((doc) => {
      const fullPath = docFileName(doc);
      return {
        uri: uriString(doc),
        name: path.basename(fullPath || ''),
        path: fullPath,
        dirty: !!doc.isDirty,
        active: !!activeDoc && doc === activeDoc,
        isLean: isLeanDocument(doc),
      };
    });
    this.post({ type: 'files', selectedUri: this.selectedContextUri, files });
    return files;
  }

  /** 记录编辑器光标（0 基），供非活动上下文文件构建 goals 位置。 */
  recordCursor(editor) {
    if (!editor || !editor.document) return;
    try {
      const selection = editor.selection;
      const position = selection && selection.active ? selection.active : selection && selection.end ? selection.end : null;
      if (position) {
        this.lastCursors.set(uriString(editor.document), {
          line: Math.max(0, Math.round(Number(position.line) || 0)),
          character: Math.max(0, Math.round(Number(position.character) || 0)),
        });
      }
    } catch (err) {
      /* 忽略：编辑器状态异常 */
    }
  }

  /** 校验选中的上下文文件是否仍打开且仍是 Lean 文件；失效则回退为跟随活动编辑器。 */
  validateSelectedContext() {
    const selected = this.selectedContextUri;
    if (!selected) return false;
    const doc = findOpenDocByUri(selected);
    if (doc && isLeanDocument(doc)) return false;
    this.selectedContextUri = '';
    logLine(`[上下文] 选中的文件已关闭或不再是 Lean 文件，回退为跟随活动编辑器：${selected}`);
    this.post({
      type: 'log',
      message: tr(
        this.currentLanguage(),
        '上次选择的上下文文件已关闭，已回退为跟随活动编辑器。',
        'The previously selected context file was closed; reverted to following the active editor.'
      ),
    });
    return true;
  }

  /** 处理 selectContextFile：空串 = 跟随活动编辑器；文件必须仍打开。 */
  async setContextFile(uriRaw) {
    const uri = String(uriRaw || '').trim();
    if (uri) {
      const doc = findOpenDocByUri(uri);
      if (!doc) {
        logLine(`[上下文] 忽略未打开的文件：${uri}`);
        this.postFiles();
        await this.postState();
        return false;
      }
      if (!isLeanDocument(doc)) {
        logLine(`[上下文] 忽略非 Lean 文件：${uri}`);
        this.postFiles();
        await this.postState();
        return false;
      }
      this.selectedContextUri = uri;
    } else {
      this.selectedContextUri = '';
    }
    logLine(`[上下文] 上下文文件：${this.selectedContextUri || '跟随活动编辑器'}`);
    this.postFiles();
    this.postContext();
    await this.postState();
    this.scheduleGoals(false);
    return true;
  }

  /** 命令/面板：当前上下文目标的描述（context / state 消息用）。 */
  describeContextTarget() {
    const selectedUri = this.selectedContextUri ? String(this.selectedContextUri) : '';
    const target = resolveContextTarget(selectedUri);
    const doc = target.doc;
    const editor = vscode.window ? vscode.window.activeTextEditor : null;
    const isActive = !!(doc && editor && editor.document === doc);
    const targetUri = target.uri || (doc ? uriString(doc) : '');
    let fileName = '';
    let selectionPreview = '';
    let cursorLine = 0;
    let dirty = false;
    if (doc) {
      fileName = path.basename(docFileName(doc) || '');
      try {
        if (isActive && editor.selection && !editor.selection.isEmpty) {
          const lines = Math.abs(editor.selection.end.line - editor.selection.start.line) + 1;
          selectionPreview = tr(
            this.currentLanguage(),
            `已选中 ${lines} 行`,
            `Selected ${lines} line${lines === 1 ? '' : 's'}`
          );
        }
      } catch (err) {
        selectionPreview = '';
      }
      try {
        if (isActive && editor.selection) {
          cursorLine = editor.selection.active.line + 1; // 1 基
        } else {
          const remembered = this.lastCursors.get(targetUri);
          cursorLine = remembered ? remembered.line + 1 : 1;
        }
      } catch (err) {
        cursorLine = 0;
      }
      dirty = !!doc.isDirty;
    }
    const isSelectedFile = target.contextSource === 'selected_file';
    return {
      doc,
      targetUri,
      contextSource: target.contextSource,
      fileName,
      selectionPreview,
      hasEditor: !!doc,
      cursorLine,
      dirty,
      selectedFileName: isSelectedFile ? fileName : '',
      selectedFileUri: isSelectedFile ? targetUri : '',
    };
  }

  /** 命令面板：选择上下文 Lean 文件（含“跟随活动编辑器”）。 */
  async promptContextFile() {
    const language = this.currentLanguage();
    const docs = leanDocumentsFromWorkspace();
    const items = [
      {
        label: tr(language, '跟随活动编辑器', 'Follow the active editor'),
        description: this.selectedContextUri ? '' : tr(language, '当前', 'current'),
        detail: tr(
          language,
          '聊天上下文始终取当前活动编辑器中的文件',
          'Chat context always uses the file in the active editor'
        ),
        contextUri: '',
      },
    ];
    const editor = vscode.window ? vscode.window.activeTextEditor : null;
    for (const doc of docs) {
      const fullPath = docFileName(doc);
      items.push({
        label: path.basename(fullPath || ''),
        description: fullPath,
        detail: [
          uriString(doc) === this.selectedContextUri
            ? tr(language, '当前上下文文件', 'current context file')
            : '',
          editor && editor.document === doc ? tr(language, '活动编辑器', 'active editor') : '',
          doc.isDirty ? tr(language, '未保存', 'unsaved') : '',
        ]
          .filter(Boolean)
          .join(' · '),
        contextUri: uriString(doc),
      });
    }
    const picked = await vscode.window.showQuickPick(items, {
      title: tr(language, '选择对话上下文文件', 'Select Chat Context File'),
      placeHolder: tr(
        language,
        '选择要作为聊天上下文的 Lean 文件（默认跟随活动编辑器）',
        'Choose the Lean file to use as chat context (default: follow the active editor)'
      ),
    });
    if (!picked) return;
    await this.setContextFile(picked.contextUri);
  }

  // ---- 目标状态（Lean LSP goals，§13.6） ----

  /** 当前 goals 的目标文档：选中的上下文文件优先，否则活动编辑器中的 Lean 文件。 */
  goalsTargetDoc() {
    if (this.selectedContextUri) {
      const selected = findOpenDocByUri(this.selectedContextUri);
      if (selected && isLeanDocument(selected)) return selected;
    }
    const editor = vscode.window ? vscode.window.activeTextEditor : null;
    if (editor && editor.document && isLeanDocument(editor.document)) return editor.document;
    return null;
  }

  /** goals 请求位置（0 基）：目标就是活动编辑器时用光标，否则用 lastCursors（默认 0,0）。 */
  goalsPositionFor(doc) {
    const editor = vscode.window ? vscode.window.activeTextEditor : null;
    try {
      if (editor && editor.document === doc && editor.selection && editor.selection.active) {
        return {
          line: Math.max(0, Math.round(Number(editor.selection.active.line) || 0)),
          character: Math.max(0, Math.round(Number(editor.selection.active.character) || 0)),
        };
      }
    } catch (err) {
      /* 忽略 */
    }
    const remembered = this.lastCursors.get(uriString(doc));
    if (remembered) return { line: remembered.line, character: remembered.character };
    return { line: 0, character: 0 };
  }

  /** 构造 goals 消息载荷：所有字段固定存在，方便 Webview 渲染。 */
  makeGoalsPayload(fields) {
    const payload = Object.assign(
      {
        loading: false,
        ok: false,
        checked: false,
        rendered: '',
        goals: [],
        filePath: '',
        fileName: '',
        line: 0,
        character: 0,
        env: '',
        elapsedMs: 0,
        error: '',
      },
      fields || {}
    );
    if (!Array.isArray(payload.goals)) payload.goals = [];
    payload.rendered = String(payload.rendered || '');
    payload.error = String(payload.error || '');
    payload.loading = payload.loading === true;
    payload.ok = payload.ok === true;
    payload.checked = payload.checked === true;
    payload.fileName = payload.fileName || (payload.filePath ? path.basename(String(payload.filePath)) : '');
    return payload;
  }

  /** 推送 goals 消息（§13.4）。 */
  postGoals(fields) {
    const payload = this.makeGoalsPayload(fields);
    this.currentGoals = payload;
    this.post(Object.assign({ type: 'goals' }, payload));
    return payload;
  }

  /** 防抖调度目标状态刷新；force=true 时忽略 autoGoals 与缓存。 */
  scheduleGoals(force = false, delay = GOALS_DEBOUNCE_MS) {
    if (force) this._goalsForce = true;
    if (this._goalsTimer) clearTimeout(this._goalsTimer);
    this._goalsTimer = setTimeout(() => {
      this._goalsTimer = null;
      const forced = !!this._goalsForce;
      this._goalsForce = false;
      this.refreshGoals(forced).catch((err) => logLine(`[目标状态] 刷新异常：${err && err.message ? err.message : err}`));
    }, Math.max(0, delay));
    if (this._goalsTimer.unref) this._goalsTimer.unref();
  }

  /** 立即刷新目标状态（命令 / 面板的“刷新”按钮）。 */
  refreshGoalsNow() {
    this.scheduleGoals(true, 0);
  }

  /** 缓存结果转成 goals 消息载荷。 */
  goalsPayloadFromCache(cached, envFallback) {
    return {
      loading: false,
      ok: cached.ok !== false,
      checked: !!cached.checked,
      rendered: cached.rendered || '',
      goals: Array.isArray(cached.goals) ? cached.goals : [],
      filePath: cached.filePath || '',
      fileName: cached.fileName || '',
      line: typeof cached.line === 'number' ? cached.line : 0,
      character: typeof cached.character === 'number' ? cached.character : 0,
      env: cached.env || envFallback || '',
      elapsedMs: typeof cached.elapsedMs === 'number' ? cached.elapsedMs : 0,
      error: cached.error || '',
    };
  }

  /**
   * 真正执行一次 goals 刷新：单飞 + 序号丢弃过期响应 + 按 uri/行/列/版本缓存。
   * @param {boolean} force 忽略 autoGoals 开关与缓存（手动刷新）
   */
  async refreshGoals(force) {
    if (!this.webview) return; // 只有 Webview 在显示时才请求
    const language = this.currentLanguage();
    // 开发冒烟模式：由 runSelfTest 自己发一次 lsp_goals，避免两个请求同时启动 Lean LSP 拖慢冒烟
    if (!force && process.env.LEAN_COACH_SELFTEST) return;
    const cfg = readConfig();
    if (!force && !cfg.autoGoals) return; // 关闭自动刷新时只能在手动刷新时请求
    const envFallback = cfg.leanEnvPath || this.detectedLeanEnv || '';
    const doc = this.goalsTargetDoc();
    if (!doc) {
      this.postGoals({ loading: false, filePath: '', fileName: '', env: envFallback });
      return;
    }
    const uri = uriString(doc);
    const position = this.goalsPositionFor(doc);
    const version = doc.version;
    const fileName = path.basename(docFileName(doc) || '');
    const filePath = docFileName(doc);
    // 缓存命中（同 uri / 行 / 列 / 文档版本）时直接复用，不再请求
    const cached = this.goalsCache.get(uri);
    if (
      !force &&
      cached &&
      cached.ok &&
      cached.line === position.line &&
      cached.character === position.character &&
      cached.version === version
    ) {
      this.postGoals(this.goalsPayloadFromCache(cached, envFallback));
      return;
    }
    if (this._goalsInFlight) {
      // 单飞：已有请求在飞；序号 +1 让旧响应作废，结束后用最新位置再请求一次
      this._goalsQueued = true;
      this._goalsSeq += 1;
      return;
    }
    this._goalsInFlight = true;
    const seq = (this._goalsSeq += 1);
    const requestPayload = {
      file_path: filePath,
      file_uri: uri,
      file_content: readDocumentText(doc),
      line: position.line,
      character: position.character,
      lean_env_path: cfg.leanEnvPath,
      timeout_s: 60,
    };
    this.postGoals({
      loading: true,
      filePath,
      fileName,
      line: position.line,
      character: position.character,
      env: envFallback,
    });
    try {
      const request = await this.backend.request('lsp_goals', requestPayload, { timeout: GOALS_REQUEST_TIMEOUT_MS });
      const result = (await request.promise) || {};
      if (seq !== this._goalsSeq) return; // 过期响应：已被更新的请求取代
      const ok = result.ok === true;
      const checked = result.checked === true;
      const resultEnv = result.env ? String(result.env) : envFallback;
      if (resultEnv) this.detectedLeanEnv = resultEnv;
      // 后端结果按协议是 snake_case；这里对 camelCase 也做容错，便于联调
      const resultFile = result.file_path || result.filePath || filePath;
      const payload = this.makeGoalsPayload({
        loading: false,
        ok,
        checked,
        rendered: result.rendered ? String(result.rendered) : '',
        goals: Array.isArray(result.goals) ? result.goals : [],
        filePath: resultFile,
        fileName: path.basename(resultFile || ''),
        line: typeof result.line === 'number' ? result.line : position.line,
        character: typeof result.character === 'number' ? result.character : position.character,
        env: resultEnv,
        elapsedMs:
          typeof result.elapsed_ms === 'number'
            ? result.elapsed_ms
            : typeof result.elapsedMs === 'number'
              ? result.elapsedMs
              : 0,
        error: ok
          ? ''
          : result.error
            ? String(result.error)
            : tr(
                language,
                '暂未获取到目标状态（Lean LSP 可能仍在处理，请稍后刷新）',
                'No goals available yet (the Lean LSP may still be processing; refresh again later)'
              ),
      });
      this.postGoals(payload);
      if (ok) {
        this.goalsCache.set(uri, Object.assign({}, payload, { version }));
      } else {
        this.goalsCache.delete(uri);
      }
    } catch (err) {
      if (seq !== this._goalsSeq) return; // 过期请求的异常同样丢弃
      const message = formatBackendError(err, language);
      this.goalsCache.delete(uri);
      logLine(`[目标状态] 请求失败：${message}`);
      this.postGoals({
        loading: false,
        filePath,
        fileName,
        line: position.line,
        character: position.character,
        env: envFallback,
        error: message,
      });
    } finally {
      this._goalsInFlight = false;
      if (this._goalsQueued) {
        this._goalsQueued = false;
        this.scheduleGoals(true, 80); // 用最新位置补一次
      }
    }
  }

  /** 文档内容变化：失效 goals 缓存，目标文档变化时刷新目标状态。 */
  handleDocumentChange(doc) {
    if (!doc || !isLeanDocument(doc)) return; // 只关心 Lean 文档（输出面板等忽略）
    const uri = uriString(doc);
    this.goalsCache.delete(uri);
    const target = this.goalsTargetDoc();
    if (target && uriString(target) === uri) this.scheduleGoals(false);
    this.postContext();
    this.scheduleFilesPush(200); // dirty 状态可能变化
  }

  // ---- 应用修改（最小 diff + 确认框，§13.9） ----

  /** 推送 editResult（§13.4）。 */
  postEditResult(payload) {
    this.post(Object.assign({ type: 'editResult' }, payload));
    return payload;
  }

  /** 应用修改的目标文档：messageId 快照 → 选中上下文文件 → 活动编辑器。 */
  findEditTarget(messageId) {
    const key = messageId === undefined || messageId === null ? '' : String(messageId);
    if (key && this._messageContexts.has(key)) {
      const snapshot = this._messageContexts.get(key);
      const snapshotDoc = snapshot && snapshot.uri ? findOpenDocByUri(snapshot.uri) : null;
      if (snapshotDoc) {
        return { doc: snapshotDoc, source: 'message', fileName: path.basename(docFileName(snapshotDoc) || '') };
      }
    }
    if (this.selectedContextUri) {
      const selectedDoc = findOpenDocByUri(this.selectedContextUri);
      if (selectedDoc) {
        return { doc: selectedDoc, source: 'selected', fileName: path.basename(docFileName(selectedDoc) || '') };
      }
    }
    const editor = vscode.window ? vscode.window.activeTextEditor : null;
    if (editor && editor.document) {
      return {
        doc: editor.document,
        source: 'active',
        editor,
        fileName: path.basename(docFileName(editor.document) || ''),
      };
    }
    return null;
  }

  /**
   * 构造“应用修改”的编辑计划（只计算、不修改文档，便于先弹确认框）。
   * @returns {{strategy:string, strategyLabel:string, edits:Array<{startOffset:number,endOffset:number,text:string}>,
   *            added:number, removed:number, codeText:string, warning:string, unchanged?:boolean}}
   */
  buildApplyEditPlan(code, target) {
    const codeText = String(code == null ? '' : code);
    const language = this.currentLanguage();
    const doc = target.doc;
    const baseText = readDocumentText(doc);
    const editor = vscode.window ? vscode.window.activeTextEditor : null;
    const isActiveTarget = !!(editor && editor.document === doc);
    let selection = null;
    try {
      if (isActiveTarget && editor.selection && !editor.selection.isEmpty) selection = editor.selection;
    } catch (err) {
      selection = null;
    }
    const decision = detectEditStrategy(baseText, codeText, { hasSelection: !!selection, language });
    const strategy = decision.strategy;
    const strategyLabel = strategyLabelsFor(language)[strategy] || strategy;
    const makePlan = (edits, added, removed, extra) =>
      Object.assign(
        {
          strategy,
          strategyLabel,
          edits,
          added,
          removed,
          isActiveTarget,
          codeText, // 安全阀/自动修复要用“原始代码块”，不是最小 diff 片段
          warning: decision.warning || '',
        },
        extra || {}
      );
    if (strategy === 'none') return makePlan([], 0, 0);
    if (strategy === 'full-file') {
      const diff = computeMinimalEdits(baseText, codeText);
      return makePlan(diff.edits, diff.added, diff.removed, { unchanged: !diff.edits.length });
    }
    if (strategy === 'declaration') {
      const declaration =
        decision.declaration || findDeclarationReplacement(baseText, codeText);
      if (!declaration || !declaration.edits.length) return makePlan([], 0, 0, { unchanged: true });
      return makePlan(declaration.edits, declaration.added, declaration.removed, {
        declarationName: declaration.name,
        // 安全阀按“声明整体范围”评估覆盖率（最小 diff 只覆盖其中改动的行，会低估影响面）
        rangeStartLine: declaration.startLine,
        rangeEndLine: declaration.endLine,
      });
    }
    if (strategy === 'selection') {
      const selectionStart = offsetOfPosition(baseText, selection.start);
      const selectionEnd = offsetOfPosition(baseText, selection.end);
      let selectedText = '';
      try {
        selectedText = typeof doc.getText === 'function' ? doc.getText(selection) : '';
      } catch (err) {
        selectedText = '';
      }
      const diff = computeMinimalEdits(selectedText, codeText);
      const edits = diff.edits.map((edit) => ({
        startOffset: selectionStart + edit.startOffset,
        endOffset: selectionStart + edit.endOffset,
        text: edit.text,
      }));
      return makePlan(edits, diff.added, diff.removed, { unchanged: !edits.length, selectionStart, selectionEnd });
    }
    // insert：沿用旧的插入逻辑（活动编辑器按缩进插入；目标不是活动编辑器时追加到文件末尾）
    let insertText;
    let insertOffset;
    if (isActiveTarget && editor) {
      insertText = buildIndentedText(editor, codeText, false);
      insertOffset = offsetOfPosition(baseText, editor.selection ? editor.selection.active : null);
    } else {
      insertText = normalizeText(baseText).length > 0 && !normalizeText(baseText).endsWith('\n') ? `\n${codeText}` : codeText;
      insertOffset = normalizeText(baseText).length;
    }
    return makePlan([{ startOffset: insertOffset, endOffset: insertOffset, text: insertText }], countTextLines(insertText), 0);
  }

  /**
   * 处理 applyEdit：判定策略 → 确认框（+A/−R 行）→ WorkspaceEdit 多段最小替换 → editResult。
   * 不自动保存；应用后可用 Ctrl+Z 撤销。
   */
  async applyEdit(code, messageId) {
    const language = this.currentLanguage();
    const applyLabel = tr(language, '应用修改', 'Apply Changes');
    const cancelLabel = tr(language, '取消', 'Cancel');
    const applyAnywayLabel = tr(language, '仍要应用', 'Apply Anyway');
    const replaceAnywayLabel = tr(language, '继续替换', 'Replace Anyway');
    const cancelledMessage = tr(language, '已取消', 'Cancelled');
    const codeText = String(code == null ? '' : code);
    if (!codeText.trim()) {
      this.postEditResult({
        ok: false,
        strategy: 'none',
        filePath: '',
        added: 0,
        removed: 0,
        message: tr(language, '代码块为空，无法应用。', 'The code block is empty and cannot be applied.'),
      });
      return null;
    }
    const target = this.findEditTarget(messageId);
    if (!target) {
      vscode.window.showWarningMessage(
        tr(
          language,
          '没有可修改的目标文件：请先打开 Lean 文件，或在面板里选择上下文文件。',
          'No target file to edit: open a Lean file first, or select a context file in the panel.'
        )
      );
      this.postEditResult({
        ok: false,
        strategy: 'none',
        filePath: '',
        added: 0,
        removed: 0,
        message: tr(language, '没有可修改的目标文件', 'No target file to edit'),
      });
      return null;
    }
    const doc = target.doc;
    const targetPath = docFileName(doc) || target.fileName || '';
    const fileLabel = target.fileName || tr(language, '当前文件', 'the current file');
    let plan;
    try {
      plan = this.buildApplyEditPlan(codeText, target);
    } catch (err) {
      const detail = err && err.message ? err.message : err;
      const message = tr(language, `应用修改失败：${detail}`, `Failed to apply changes: ${detail}`);
      logLine(`[应用修改] 计算编辑计划失败：${err && err.stack ? err.stack : err}`);
      this.postEditResult({ ok: false, strategy: 'none', filePath: targetPath, added: 0, removed: 0, message });
      vscode.window.showErrorMessage(message);
      return null;
    }
    if (plan.strategy === 'none' || plan.unchanged || !plan.edits.length) {
      const message =
        plan.strategy === 'none'
          ? tr(
              language,
              '无法判定修改方式（代码块为空）。',
              'Cannot determine how to apply the change (the code block is empty).'
            )
          : tr(language, '代码与当前文件一致，无需修改。', 'The code is identical to the current file; no changes are needed.');
      this.postEditResult({
        ok: false,
        strategy: plan.strategy || 'none',
        filePath: targetPath,
        added: 0,
        removed: 0,
        message,
      });
      this.post({ type: 'log', message });
      return null;
    }
    // v0.2.1 补充安全阀：疑似被 max_tokens 截断的代码块（例如停在 `/-- 13. …` 文档注释中间）。
    // 截断的“完整文件”相似度仍可能 ≥0.55 被判 full-file，应用后会删掉原文件后半部分；
    // full-file / declaration 时在确认框之前强制弹 modal，默认「取消」，用户明确选「仍要应用」才继续。
    if (plan.strategy === 'full-file' || plan.strategy === 'declaration') {
      const truncation = detectTruncatedCode(codeText, language);
      if (truncation.truncated) {
        const reasonText = truncation.reasons.join(tr(language, '；', '; '));
        logLine(`[应用修改] 疑似截断（${plan.strategy}）：${fileLabel}，原因：${reasonText}`);
        let truncChoice;
        try {
          truncChoice = await vscode.window.showWarningMessage(
            tr(
              language,
              `代码块疑似被截断（${reasonText}），应用可能删除原文件后段。建议让助手重新输出完整文件。仍要应用吗？`,
              `The code block appears to be truncated (${reasonText}); applying it may delete the rest of the file. Ask the assistant to output the complete file again. Apply anyway?`
            ),
            { modal: true },
            cancelLabel,
            applyAnywayLabel
          );
        } catch (err) {
          truncChoice = cancelLabel;
        }
        if (truncChoice !== applyAnywayLabel) {
          const message = tr(language, '已取消（代码块疑似被截断）', 'Cancelled (the code block appears to be truncated)');
          logLine(`[应用修改] 用户取消疑似截断的代码块：${fileLabel}`);
          this.post({ type: 'log', message });
          this.postEditResult({
            ok: false,
            strategy: plan.strategy,
            filePath: targetPath,
            added: plan.added,
            removed: plan.removed,
            message,
          });
          return null;
        }
        logLine(`[应用修改] 用户坚持应用疑似截断的代码：${fileLabel}`);
      }
    }
    // v0.2.1 安全阀：应用计划先做纯函数校验（拒绝“伪完整文件”；declaration 覆盖率过大时二次强确认）
    const validationBaseText = readDocumentText(doc);
    const guard = validateEditPlan(plan, validationBaseText, plan.strategy, language);
    if (!guard.ok) {
      logLine(`[应用修改] 安全阀拒绝（${guard.code}）：${fileLabel}，${guard.message}`);
      this.post({ type: 'log', message: guard.message });
      this.postEditResult({
        ok: false,
        strategy: plan.strategy,
        filePath: targetPath,
        added: plan.added,
        removed: plan.removed,
        message: guard.message,
      });
      vscode.window.showWarningMessage(guard.message);
      return null;
    }
    let confirmText = tr(
      language,
      `将按最小 diff 修改 ${fileLabel}：+${plan.added}/−${plan.removed} 行（策略：${plan.strategyLabel}），是否应用？`,
      `Apply a minimal diff to ${fileLabel}: +${plan.added}/−${plan.removed} lines (strategy: ${plan.strategyLabel}). Apply?`
    );
    // 策略判定时的告警/原因（例如“带 import 但相似度低，已改为替换同名声明/插入”）一并展示
    if (plan.warning) confirmText = `${plan.warning}\n${confirmText}`;
    const choice = await vscode.window.showInformationMessage(confirmText, { modal: true }, applyLabel, cancelLabel);
    if (choice !== applyLabel) {
      logLine(`[应用修改] 用户取消：${fileLabel}`);
      this.postEditResult({
        ok: false,
        strategy: plan.strategy,
        filePath: targetPath,
        added: plan.added,
        removed: plan.removed,
        message: cancelledMessage,
      });
      return null;
    }
    // declaration 替换范围覆盖 > 60% 文件行：二次强确认（modal 明确“将替换原文件 X%”，取消则不动）
    if (guard.needsStrongConfirm) {
      const strongChoice = await vscode.window.showWarningMessage(
        tr(
          language,
          `将替换原文件 ${guard.coveragePercent}% 内容（文件：${fileLabel}，策略：${plan.strategyLabel}，+${plan.added}/−${plan.removed} 行）。这接近整文件替换，是否继续？`,
          `This will replace ${guard.coveragePercent}% of the original file (file: ${fileLabel}, strategy: ${plan.strategyLabel}, +${plan.added}/−${plan.removed} lines). That is close to a whole-file replacement. Continue?`
        ),
        { modal: true },
        replaceAnywayLabel,
        cancelLabel
      );
      if (strongChoice !== replaceAnywayLabel) {
        logLine(`[应用修改] 用户取消二次强确认：${fileLabel}`);
        this.postEditResult({
          ok: false,
          strategy: plan.strategy,
          filePath: targetPath,
          added: plan.added,
          removed: plan.removed,
          message: cancelledMessage,
        });
        return null;
      }
    }
    // 改动过大 / 片段过多时二次确认（§13.9 的“回退询问”）
    if (plan.added + plan.removed > MAX_DIFF_CHANGED_LINES || plan.edits.length > MAX_DIFF_HUNKS) {
      const warningText = tr(
        language,
        `改动较大：将按最小 diff 修改 ${fileLabel}，+${plan.added}/−${plan.removed} 行、共 ${plan.edits.length} 段（策略：${plan.strategyLabel}）。仍要应用吗？`,
        `Large change: a minimal diff will modify ${fileLabel} by +${plan.added}/−${plan.removed} lines across ${plan.edits.length} hunk${plan.edits.length === 1 ? '' : 's'} (strategy: ${plan.strategyLabel}). Apply anyway?`
      );
      const again = await vscode.window.showInformationMessage(warningText, { modal: true }, applyLabel, cancelLabel);
      if (again !== applyLabel) {
        this.postEditResult({
          ok: false,
          strategy: plan.strategy,
          filePath: targetPath,
          added: plan.added,
          removed: plan.removed,
          message: cancelledMessage,
        });
        return null;
      }
    }
    try {
      const baseText = readDocumentText(doc);
      const workspaceEdit = new vscode.WorkspaceEdit();
      for (const edit of plan.edits) {
        const range = new vscode.Range(
          positionAtOffset(baseText, edit.startOffset),
          positionAtOffset(baseText, edit.endOffset)
        );
        workspaceEdit.replace(doc.uri, range, edit.text);
      }
      const applied = await vscode.workspace.applyEdit(workspaceEdit);
      if (!applied) {
        const message = tr(
          language,
          'VS Code 拒绝了本次编辑（文档可能已被修改或只读）。',
          'VS Code rejected this edit (the document may have changed or be read-only).'
        );
        logLine(`[应用修改] applyEdit 返回 false：${fileLabel}`);
        this.postEditResult({
          ok: false,
          strategy: plan.strategy,
          filePath: targetPath,
          added: plan.added,
          removed: plan.removed,
          message,
        });
        vscode.window.showErrorMessage(message);
        return null;
      }
      this.goalsCache.delete(uriString(doc)); // 文档已改，goals 缓存失效
      const info = tr(
        language,
        `已应用修改：${fileLabel}（策略：${plan.strategyLabel}，+${plan.added}/−${plan.removed} 行），可 Ctrl+Z 撤销。`,
        `Changes applied: ${fileLabel} (strategy: ${plan.strategyLabel}, +${plan.added}/−${plan.removed} lines). Press Ctrl+Z to undo.`
      );
      const resultMessage = plan.warning
        ? tr(language, `${info}（提示：${plan.warning}）`, `${info} (Note: ${plan.warning})`)
        : info;
      logLine(info);
      this.post({ type: 'log', message: resultMessage });
      vscode.window.showInformationMessage(resultMessage);
      this.postEditResult({
        ok: true,
        strategy: plan.strategy,
        filePath: docFileName(doc),
        added: plan.added,
        removed: plan.removed,
        message: resultMessage,
      });
      this.postContext();
      this.scheduleFilesPush(0);
      this.scheduleGoals(false);
      // v0.2.1：应用后自动用 Lean 校验“应用后的文档全文”（异步，不阻塞 UI；校验异常不回滚已应用的修改）
      this.verifyAfterApply(doc, plan).catch((err) => {
        logLine(`[应用后校验] 未捕获异常：${err && err.stack ? err.stack : err}`);
      });
      return plan;
    } catch (err) {
      const detail = err && err.message ? err.message : err;
      const message = tr(language, `应用修改失败：${detail}`, `Failed to apply changes: ${detail}`);
      logLine(`[应用修改] 应用失败：${err && err.stack ? err.stack : err}`);
      this.postEditResult({
        ok: false,
        strategy: plan.strategy,
        filePath: targetPath,
        added: plan.added,
        removed: plan.removed,
        message,
      });
      vscode.window.showErrorMessage(message);
      return null;
    }
  }

  /**
   * 组装本轮 chat 的上下文，并返回目标文件信息（供 applyEdit 的 messageId 映射）。
   * v0.6（§18.1）：上下文总是自动携带（选区优先，无开关）。
   */
  buildChatContext() {
    const context = buildEditorContext(this.selectedContextUri, {
      lastCursors: this.lastCursors,
      goalsCache: this.goalsCache,
    });
    const target = resolveContextTarget(this.selectedContextUri);
    return {
      context,
      targetUri: target.uri || '',
      fileName: (context && context.file_name) || '',
      contextSource: (context && context.context_source) || 'active_editor',
    };
  }

  /** 记住聊天请求对应的上下文快照（保留最近 MAX_MESSAGE_CONTEXTS 条）。 */
  rememberMessageContext(requestId, chatContext) {
    if (!requestId) return;
    this._messageContexts.set(String(requestId), {
      uri: chatContext.targetUri || '',
      fileName: chatContext.fileName || '',
      contextSource: chatContext.contextSource || '',
    });
    while (this._messageContexts.size > MAX_MESSAGE_CONTEXTS) {
      const oldest = this._messageContexts.keys().next();
      if (oldest.done) break;
      this._messageContexts.delete(oldest.value);
    }
  }

  // ---- 活动编辑器 / 文档事件（§13.6、§13.7 触发点） ----

  /** 活动编辑器切换。 */
  handleActiveEditorChange() {
    this.recordCursor(vscode.window ? vscode.window.activeTextEditor : null);
    this.postContext();
    this.postFiles();
    this.postState();
    this.scheduleGoals(false);
  }

  /** 有 Lean 文档打开/关闭/保存。 */
  handleLeanDocumentsChanged() {
    this.validateSelectedContext();
    this.postContext();
    this.postFiles();
    this.postState();
    this.scheduleGoals(false);
  }

  /** 选区/光标移动。 */
  handleSelectionChange(editor) {
    this.recordCursor(editor);
    this.postContext();
    this.scheduleGoals(false);
  }

  /**
   * v0.7（§19.2）：判断一次诊断变化事件是否与当前上下文目标相关。
   * 只在“当前上下文目标（活动编辑器或选中的上下文文件）是 Lean 文档，且变化的 URI 命中它”时返回 true；
   * 用于避免无关文件（其他扩展、Python 输出等）的诊断变化引起 postContext 风暴。
   * 事件未携带 uris（旧接口 / 简化 mock）时，按当前目标是否为 Lean 文档决定是否刷新。
   * @param {{uris?: Array<object|string>}} [event]
   */
  isDiagnosticsRelevant(event) {
    try {
      const target = resolveContextTarget(this.selectedContextUri);
      const doc = target && target.doc;
      if (!doc || !isLeanDocument(doc)) return false;
      const targetUri = String((target && target.uri) || uriString(doc) || '');
      const targetPath = docFileName(doc) || '';
      const uris = event && Array.isArray(event.uris) ? event.uris : [];
      if (!uris.length) return true;
      for (const uri of uris) {
        if (!uri) continue;
        let asString = '';
        try {
          asString = typeof uri === 'string' ? uri : typeof uri.toString === 'function' ? uri.toString() : String(uri);
        } catch (err) {
          asString = '';
        }
        if (asString && targetUri && asString === targetUri) return true;
        if (asString && targetPath && asString === targetPath) return true;
        const fsPath = typeof uri === 'object' ? String(uri.fsPath || uri.path || '') : '';
        if (fsPath && targetPath && fsPath === targetPath) return true;
      }
      return false;
    } catch (err) {
      logLine(`[诊断] 判断诊断事件相关性失败（已忽略）：${err && err.message ? err.message : err}`);
      return false;
    }
  }

  /**
   * v0.9（§21.3）切换界面语言：归一化校验 → 写 Global 配置 → postState（Webview applyLanguage）→ 日志。
   * 不重建 webview HTML（不调用 buildHtml、不改 webview.html）；在 VS Code 设置页直接改 language 由 handleConfigChange 同步。
   * @param {string} rawLanguage 'zh-CN' | 'en'（其它值回退 zh-CN）
   * @returns {Promise<'zh-CN'|'en'>} 生效语言
   */
  async setLanguage(rawLanguage) {
    const language = normalizeLanguage(rawLanguage);
    const rawText = String(rawLanguage === undefined || rawLanguage === null ? '' : rawLanguage);
    if (rawText.trim() !== language) {
      logLine(`[语言] setLanguage 收到「${truncateText(rawText, 40) || '（空）'}」，已归一化为 ${language}`);
    }
    try {
      await vscode.workspace
        .getConfiguration('leanProofCoach')
        .update('language', language, vscode.ConfigurationTarget.Global);
    } catch (err) {
      logLine(`[语言] 写入 leanProofCoach.language 失败：${err && err.message ? err.message : err}`);
      const message = tr(
        language,
        `保存语言设置失败：${err && err.message ? err.message : err}`,
        `Failed to save the language setting: ${err && err.message ? err.message : err}`
      );
      vscode.window.showErrorMessage(message);
      this.post({ type: 'log', message });
    }
    const effective = readConfig().language;
    this._lastLanguage = effective;
    logLine(`[语言] 界面语言已切换为 ${effective}（Webview 按 state.language 应用语言，不重建 HTML）`);
    await this.postState();
    this.post({
      type: 'log',
      message: tr(effective, '界面语言已切换为简体中文。', 'Language switched to English.'),
    });
    return effective;
  }

  // ---- webview 消息处理（严格按 §9.3） ----

  async handleMessage(raw) {
    if (!raw || typeof raw !== 'object') return;
    switch (raw.type) {
      case 'ready': {
        // 先标记 ready，再推 state / context / files，保证 webview 拿到完整状态
        this._viewReady = true;
        if (this._readyResolve) this._readyResolve();
        await this.postState();
        this.postContext();
        this.postFiles();
        this.ensureBackendAndModels(true);
        this.scheduleGoals(false); // §13.6：面板 ready 后刷新一次目标状态（受 autoGoals 控制）
        return;
      }
      case 'selectContextFile':
        await this.setContextFile(raw.uri);
        return;
      case 'refreshFiles':
        this.postFiles();
        return;
      case 'refreshGoals':
        this.refreshGoalsNow();
        return;
      case 'setAutoGoals': {
        const enabled = raw.enabled !== false;
        await vscode.workspace
          .getConfiguration('leanProofCoach')
          .update('autoGoals', enabled, vscode.ConfigurationTarget.Global);
        await this.postState();
        if (enabled) this.scheduleGoals(false);
        return;
      }
      case 'setLanguage':
        // v0.9（§21.3）：Webview ⋯ 菜单语言区切换语言 → 写配置 + postState（不重建 HTML，由 Webview applyLanguage 更新）
        await this.setLanguage(raw.language);
        return;
      case 'applyEdit':
        await this.applyEdit(raw.code, raw.messageId);
        return;
      case 'chat':
        // v0.6（§18.1）：上下文自动携带（选区优先）；旧 Webview 可能附带的额外字段一律忽略
        await this.startChat({ text: raw.text, mode: raw.mode });
        return;
      case 'cancel':
        this.backend.cancel(raw.id);
        return;
      case 'insert':
        await this.insertCode(String(raw.code || ''), raw.replaceSelection === true);
        return;
      case 'copy':
        await this.copyText(String(raw.text || ''));
        return;
      case 'setProvider':
        // v0.4（§16.4）：切换 API 平台（保存配置 → 重置模型 → 拉模型 → 回 state）
        await this.switchProvider(raw.provider);
        return;
      case 'setBaseUrl':
        // v0.4（§16.4）：保存当前平台的 Base URL 覆盖值（空串 = 平台默认）
        await this.saveBaseUrl(raw.baseUrl);
        return;
      case 'saveKey': {
        await this.ensureLegacyKeyMigrated();
        // §16.4：saveKey 增加 provider 字段；旧消息（无 provider）按 v0.3 语义默认 deepseek
        const provider = this.resolveMessageProvider(raw.provider);
        const key = String(raw.key || '').trim();
        if (!key) {
          await this.postState();
          return;
        }
        const label = providerDisplayLabel(provider, this.providers, this.currentLanguage());
        await this.context.secrets.store(secretKeyFor(provider), key);
        logLine(`[密钥] ${label} API Key 已保存到 SecretStorage（${secretKeyFor(provider)}）`);
        await this.postState();
        this.post({
          type: 'log',
          message: tr(
            this.currentLanguage(),
            `${label} API Key 已保存到 VS Code 密钥库。`,
            `${label} API key saved to the VS Code secret storage.`
          ),
        });
        return;
      }
      case 'clearKey': {
        await this.ensureLegacyKeyMigrated();
        const provider = this.resolveMessageProvider(raw.provider);
        const label = providerDisplayLabel(provider, this.providers, this.currentLanguage());
        await this.context.secrets.delete(secretKeyFor(provider));
        logLine(`[密钥] ${label} API Key 已清除（${secretKeyFor(provider)}）`);
        await this.postState();
        this.post({
          type: 'log',
          message: tr(
            this.currentLanguage(),
            `${label} API Key 已清除（后端将回退该平台环境变量 / .env）。`,
            `${label} API key cleared (the backend will fall back to the platform's environment variable / .env).`
          ),
        });
        return;
      }
      case 'refreshModels':
        await this.ensureBackendAndModels(true);
        return;
      case 'setModel': {
        const model = String(raw.model || '').trim();
        if (!model) return;
        await vscode.workspace
          .getConfiguration('leanProofCoach')
          .update('model', model, vscode.ConfigurationTarget.Global);
        await this.postState();
        return;
      }
      case 'newSession':
        this.newSession();
        return;
      case 'checkFile':
        await this.checkCurrentFile();
        return;
      case 'openSystemPrompt':
        await this.openSystemPrompt();
        return;
      case 'openSettings':
        await this.openSettings();
        return;
      case 'explainDiagnostic':
        // v0.7（§19.2）诊断卡片「解释」→ 固定以 explain_error 发起 chat；
        // v0.9（§21.1）：Webview 会先把模式切为 explain_error，扩展保证 start 事件 / 请求 mode / prompt 三者一致；
        // v0.9（§21.2）：payload 可为选中的某一条报错，startChat 只把这一条放进 context.diagnostics。
        await this.explainDiagnostic(raw);
        return;
      case 'runCommand': {
        // v0.7（§19.1）：⋯ 菜单命令 → 仅执行白名单内的 leanProofCoach.* 命令
        await this.runWebviewCommand(raw.command);
        return;
      }
      default:
        logLine(`[webview] 未知消息类型：${String(raw.type)}`);
    }
  }

  // ---- 后端 / 平台 / 模型（v0.4，§16） ----

  /** 确保后端启动并（可选）刷新平台注册表与当前平台模型列表，然后推 state。 */
  async ensureBackendAndModels(fetchModels) {
    try {
      if (!this.backend.isReady()) await this.postState();
      await this.backend.ensureStarted();
      this.backendVersion = this.backend.version || '';
      this._warnedBackendFailure = false;
      await this.fetchProviders(); // v0.4：平台注册表（失败时保留内置 fallback，不阻塞后续）
      // v0.7（§19.3）：providers 加载后消费设置里预填的 leanProofCoach.apiKey（写密钥库 + 清空设置 + 刷新模型）
      const consumedFromSetting = await this.consumeApiKeySetting();
      if (fetchModels !== false && !consumedFromSetting) await this.fetchModels();
      await this.postState();
    } catch (err) {
      this.backendVersion = '';
      logLine(`[后端] 连接失败：${err && err.stack ? err.stack : err}`);
      await this.postState();
      if (!this._warnedBackendFailure) {
        this._warnedBackendFailure = true;
        this.post({
          type: 'log',
          message: tr(
            this.currentLanguage(),
            `后端连接失败：${formatBackendError(err)}`,
            `Backend connection failed: ${formatBackendError(err, this.currentLanguage())}`
          ),
        });
      }
    }
  }

  /** 读取某个平台的 API Key（v0.4：SecretStorage 名按平台；旧单一 Key 先迁移到 deepseek）。 */
  async providerApiKey(provider) {
    const target = normalizeProviderId(provider === undefined ? this.provider : provider, this.providers);
    await this.ensureLegacyKeyMigrated();
    try {
      const key = await this.context.secrets.get(secretKeyFor(target));
      return key || '';
    } catch (err) {
      return '';
    }
  }

  /**
   * v0.4（§16.4）SecretStorage 迁移：旧 `leanProofCoach.apiKey` → `leanProofCoach.apiKey.deepseek`。
   * 单飞、幂等；迁移成功后删除旧单一 Key（否则用户清除 deepseek Key 后会被旧值“复活”）。
   */
  async ensureLegacyKeyMigrated() {
    if (this._legacyKeyMigration) return this._legacyKeyMigration;
    this._legacyKeyMigration = (async () => {
      try {
        const legacy = (await this.context.secrets.get(LEGACY_SECRET_KEY)) || '';
        if (!legacy) return;
        const targetKey = secretKeyFor(DEFAULT_PROVIDER);
        const existing = (await this.context.secrets.get(targetKey)) || '';
        if (!existing) await this.context.secrets.store(targetKey, legacy);
        await this.context.secrets.delete(LEGACY_SECRET_KEY);
        logLine(`[密钥] 已把旧单一 API Key 迁移到 ${targetKey}`);
      } catch (err) {
        this._legacyKeyMigration = null; // 允许下次重试
        logLine(`[密钥] 旧 API Key 迁移失败（已忽略）：${err && err.message ? err.message : err}`);
      }
    })();
    return this._legacyKeyMigration;
  }

  /** 归一化 webview 消息里的 provider：缺省（v0.3 旧消息）按 §16.4 兼容为 deepseek。 */
  resolveMessageProvider(rawProvider) {
    if (rawProvider === undefined || rawProvider === null || String(rawProvider).trim() === '') {
      return DEFAULT_PROVIDER;
    }
    return normalizeProviderId(rawProvider, this.providers);
  }

  /** 请求后端 providers 注册表（v0.4，§16.2）；失败/旧后端时保留内置 fallback，不抛错。 */
  async fetchProviders(force) {
    if (this._providersLoaded && !force) return this.providers;
    try {
      const request = await this.backend.request('providers', {}, { timeout: REQUEST_TIMEOUT_MS });
      const result = await request.promise;
      const rawList = result && Array.isArray(result.providers) ? result.providers : [];
      const mapped = normalizeProviderList(rawList);
      if (!mapped.length) {
        logLine('[平台] 后端返回空平台列表，继续用内置 fallback');
        return this.providers;
      }
      this.providers = mapped;
      this._providersLoaded = true;
      const previous = this.provider;
      const defaultId =
        result && result.default_provider
          ? normalizeProviderId(result.default_provider, this.providers)
          : DEFAULT_PROVIDER;
      this.provider = normalizeProviderId(this.provider, this.providers);
      if (!this.providers.some((item) => item.id === this.provider)) {
        this.provider = defaultId;
        logLine(`[平台] 配置的平台 ${previous} 不在后端注册表中，回退为 ${this.provider}`);
      }
      // 平台列表变化后，若当前没有模型列表则用注册表预设填充（已从 /models 拉到的列表由 fetchModels 覆盖）
      const presets = modelsForProvider(this.provider, this.providers);
      if (presets.length && !this.models.length) this.models = presets;
      logLine(`[平台] 注册表已加载：${this.providers.map((p) => p.id).join(', ')}（默认 ${defaultId}）`);
    } catch (err) {
      if (!this._providersLoaded) {
        logLine(`[平台] providers 请求失败，使用内置平台列表：${formatBackendError(err)}`);
      }
    }
    return this.providers;
  }

  /** 通过后端拉取当前平台的模型列表（API 失败时后端会回退该平台 fallback 预设）。 */
  async fetchModels() {
    const cfg = readConfig();
    const provider = normalizeProviderId(this.provider, this.providers);
    const label = providerLabel(provider, this.providers);
    // v0.6（§18.2）：Codex（ChatGPT 订阅）无需 API Key / Base URL；跳过密钥读取
    const requiresKey = providerRequiresKey(provider, this.providers);
    const apiKey = requiresKey ? await this.providerApiKey(provider) : '';
    // v0.4（§16.4）：base_url 传当前平台覆盖值，空串 = 后端用平台默认（custom 必填）
    const baseUrl = provider === 'codex' ? '' : cfg.baseUrl;
    let models = [];
    try {
      const request = await this.backend.request(
        'models',
        { provider, api_key: apiKey, base_url: baseUrl },
        { timeout: REQUEST_TIMEOUT_MS }
      );
      const result = await request.promise;
      models = toModelOptions(result && Array.isArray(result.models) ? result.models : []);
      const warning = result && result.warning ? String(result.warning) : '';
      if (result && result.source === 'fallback' && warning) {
        logLine(`[模型] ${label} 使用后端 fallback 预设：${warning}`);
      }
    } catch (err) {
      const warning = formatBackendError(err);
      logLine(`[模型] 获取 ${label} 模型列表失败，使用内置预设：${warning}`);
      models = modelsForProvider(provider, this.providers);
    }
    if (!models.length) {
      models = modelsForProvider(provider, this.providers);
      if (!models.length) {
        logLine(`[模型] ${label} 没有可用的内置预设；请先填写 Base URL 后点刷新，或在 VS Code 设置中手动填写模型 id`);
      }
    }
    this.models = models;
    if (models.length) logLine(`[模型] ${label} 列表已更新：${models.map((m) => m.id).join(', ')}`);
    return this.models;
  }

  /** 切换 API 平台（v0.4，§16.4）：保存配置 → 重置为该平台默认/首个模型 → 拉模型 → 回 state。 */
  async switchProvider(rawProvider) {
    const language = this.currentLanguage();
    const provider = normalizeProviderId(rawProvider, this.providers);
    if (provider === this.provider) {
      // 幂等：已在该平台只回一次 state（避免无谓重置模型 / 重复请求）
      await this.postState();
      return;
    }
    const previous = this.provider;
    const label = providerDisplayLabel(provider, this.providers, language);
    await vscode.workspace
      .getConfiguration('leanProofCoach')
      .update('provider', provider, vscode.ConfigurationTarget.Global);
    this.provider = provider;
    // 旧平台的“覆盖值”若只是旧平台默认地址（例如 v0.3 的 deepseek 默认），切平台时清掉，避免串到新平台
    const cfg = readConfig();
    const previousDefault = providerDefaultBaseUrl(previous, this.providers);
    if (cfg.baseUrl && previousDefault && cfg.baseUrl === previousDefault) {
      await vscode.workspace
        .getConfiguration('leanProofCoach')
        .update('baseUrl', '', vscode.ConfigurationTarget.Global);
      logLine(`[平台] 已清除沿用的旧平台默认 Base URL（${previousDefault}），改用 ${label} 的平台默认地址`);
    }
    const defaultModel = defaultModelForProvider(provider, this.providers);
    await vscode.workspace
      .getConfiguration('leanProofCoach')
      .update('model', defaultModel, vscode.ConfigurationTarget.Global);
    this.models = modelsForProvider(provider, this.providers);
    logLine(
      `[平台] 已切换 API 平台：${label}（${provider}），默认模型：${defaultModel || '（待从 /models 选择）'}`
    );
    await this.fetchModels();
    await this.postState();
    const switchMessage = tr(
      language,
      provider === 'codex'
        ? `已切换 API 平台：${label}；模型：${defaultModel || '待选择'}；使用 ChatGPT 订阅额度，无需 API Key（登录请用命令「登录 Codex（订阅）」，状态用「查看 Codex 登录状态」）。`
        : `已切换 API 平台：${label}；模型：${defaultModel || '待选择'}；API Key 与 Base URL 按平台生效。`,
      provider === 'codex'
        ? `Switched API platform to ${label}; model: ${defaultModel || 'to be selected'}; using your ChatGPT subscription quota and no API key is needed (sign in with "Sign in to Codex (Subscription)", check status with "Check Codex Sign-in Status").`
        : `Switched API platform to ${label}; model: ${defaultModel || 'to be selected'}; the API key and Base URL apply per platform.`
    );
    this.post({
      type: 'log',
      message: switchMessage,
    });
  }

  /** 保存当前平台的 Base URL 覆盖值（空串 = 平台默认；custom 必填）。 */
  async saveBaseUrl(rawBaseUrl) {
    const language = this.currentLanguage();
    const provider = normalizeProviderId(this.provider, this.providers);
    const label = providerDisplayLabel(provider, this.providers, language);
    const value = sanitizeBaseUrl(rawBaseUrl);
    await vscode.workspace
      .getConfiguration('leanProofCoach')
      .update('baseUrl', value, vscode.ConfigurationTarget.Global);
    const defaultBase = providerDefaultBaseUrl(provider, this.providers);
    logLine(`[平台] ${label} Base URL 已保存为「${value || `平台默认（${defaultBase || '空'}）`}」`);
    await this.fetchModels();
    await this.postState();
    const requires = !!findProvider(provider, this.providers).requiresBaseUrl;
    if (requires && !value) {
      this._warnedCustomBaseUrl = true;
      this.post({
        type: 'log',
        message: tr(
          language,
          `自定义平台（custom）必须填写 Base URL 后才能调用模型。`,
          'The custom platform requires a Base URL before models can be called.'
        ),
      });
    } else {
      this.post({
        type: 'log',
        message: tr(
          language,
          `${label} Base URL 已保存：${value || `使用平台默认 ${defaultBase || '（无）'}`}。`,
          `${label} Base URL saved: ${value || `using the platform default ${defaultBase || '(none)'}`}.`
        ),
      });
    }
  }

  // ---- 聊天 ----

  historySnapshot(maxHistoryTurns) {
    const maxMessages = Math.max(0, Math.round(maxHistoryTurns)) * 2;
    return this.history.slice(-maxMessages).map((item) => ({ role: item.role, content: item.content }));
  }

  _trimHistory() {
    if (this.history.length > MAX_HISTORY_MESSAGES) {
      this.history = this.history.slice(-MAX_HISTORY_MESSAGES);
    }
  }

  /**
   * 发起一次 chat：组装上下文/历史/options → 流式转发 → done.text 覆盖并写历史。
   * v0.6（§18.1）：上下文自动携带（选区优先），不再接收/发送开关字段。
   * v0.9（§21.2）：可传 diagnostic（单条报错）→ buildChatContext 后把 context.diagnostics 替换为仅这一条，
   * 其余上下文字段（file_content / selection / selection_only / full_file_content / goals 等）原样保留；
   * 不传 diagnostic（手动模式 / 右键 explain）保持全量诊断。
   * @param {{text: string, mode?: string, diagnostic?: {line?: number|string, column?: number|string, severity?: string, message?: string}}} options
   */
  async startChat({ text, mode, diagnostic } = {}) {
    const language = this.currentLanguage();
    const userText = String(text || '').trim();
    if (!userText) {
      this.post({
        type: 'log',
        message: tr(language, '请输入内容后再发送。', 'Please enter a message before sending.'),
      });
      return;
    }
    const cfg = readConfig();
    const provider = normalizeProviderId(this.provider, this.providers);
    const providerName = providerDisplayLabel(provider, this.providers, language);
    if (!cfg.model) {
      const hint = tr(
        language,
        `请先选择 ${providerName} 的模型（输入框下方模型下拉 / 命令「选择模型」）后再发送。`,
        `Please select a model for ${providerName} first (model dropdown below the input / "Select Model" command), then send again.`
      );
      logLine(`[chat] 当前平台 ${providerName} 未选择模型，已提示用户`);
      this.post({ type: 'log', message: hint });
      return;
    }
    const modeId = normalizeMode(mode);
    const historyBefore = this.history.length;
    // 注意：history 只放“之前轮次”（协议 §4.3），本轮用户输入走 text 字段
    const historyForRequest = this.historySnapshot(cfg.maxHistoryTurns);
    this.history.push({ role: 'user', content: userText });
    this._trimHistory();
    // v0.2：上下文按选中文件/活动编辑器构建，并附带 goals（§13.3）
    // v0.6（§18.1）：自动上下文（活动编辑器有选区时只发送选区 + full_file_content）
    const chatContext = this.buildChatContext();
    // v0.9（§21.2）：指定单条诊断时严格只保留这一条（其它字段/选区/full_file_content/goals 保留）；
    // 未传 diagnostic（或无效）时保持 buildEditorContext 的全量诊断。
    const singleDiagnostic = diagnostic ? normalizeDiagnostic(diagnostic) : null;
    if (singleDiagnostic && chatContext && chatContext.context && typeof chatContext.context === 'object') {
      chatContext.context.diagnostics = [singleDiagnostic];
    }
    const payload = {
      mode: modeId,
      text: userText,
      history: historyForRequest,
      context: chatContext.context,
      options: {
        model: cfg.model,
        // v0.4（§16.2）：chat 增加 provider/api_key/base_url；空 Key 由后端回退平台环境变量/.env
        provider,
        api_key: '', // 先占位，稍后从当前平台 SecretStorage 取（异步）
        base_url: provider === 'codex' ? '' : cfg.baseUrl, // 空串 = 后端使用当前平台默认 Base URL；Codex 不使用 Base URL
        // v0.6（§18.2）：Codex CLI 路径（当前设置值；留空由后端自动探测）
        codex_path: cfg.codexPath,
        temperature: cfg.temperature,
        // v0.3（§15.5）：coach_level / auto_lean_check / max_lean_rounds 已删除；
        // 行为由功能固定（fill_mechanical 后端强制 3 次编译尝试，explain_error 不自动校验）。
        lean_env_path: cfg.leanEnvPath,
        system_prompt_path: cfg.systemPromptPath,
        // v0.9（§21.3）：界面/提示词语言（后端按 language 选 prompts/en 与英文标签/消息）
        language: cfg.language,
        max_history_turns: cfg.maxHistoryTurns,
        max_tokens: 16384,
        // v0.5（§17.3）：三段提示词追加（追加于内置提示词之后，不覆盖内置规则）。
        // 空串照常传，后端忽略；单段过长由后端截断并警告。
        prompt_append: {
          general: cfg.promptAppend.general,
          fill_mechanical: cfg.promptAppend.fillMechanical,
          explain_error: cfg.promptAppend.explainError,
        },
      },
    };
    let requestId = null;
    let streamedText = '';
    try {
      let apiKey = '';
      // v0.6（§18.2）：Codex（ChatGPT 订阅）不需要 API Key，跳过密钥读取
      if (providerRequiresKey(provider, this.providers)) {
        try {
          apiKey = await this.providerApiKey(provider);
        } catch (err) {
          apiKey = '';
        }
      }
      payload.options.api_key = apiKey; // 空串时由后端回退该平台环境变量 / .env（Codex 为空属正常）
      await this.backend.ensureStarted();
      this.backendVersion = this.backend.version || this.backendVersion;
      const request = this.backend.requestNow('chat', payload, {
        timeout: CHAT_TIMEOUT_MS,
        onEvent: (event) => {
          if (event.event === 'delta') {
            const delta = String(event.text || '');
            streamedText += delta;
            this.post({ type: 'stream', id: requestId, text: delta });
          } else if (event.event === 'status') {
            this.post({ type: 'status', id: requestId, text: String(event.text || '') });
          }
          // done / error 由 BackendClient 统一 settle / reject
        },
      });
      requestId = request.id;
      this.activeChatId = requestId;
      // 记录本轮上下文快照：applyEdit 可用 messageId 找回上下文文件（§13.9）
      this.rememberMessageContext(requestId, chatContext);
      this.post({ type: 'start', id: requestId, mode: modeId });
      this.postState();
      const done = await request.promise;
      const finalText = done && done.text !== undefined && done.text !== null ? String(done.text) : streamedText;
      this.history.push({ role: 'assistant', content: finalText });
      this._trimHistory();
      if (done && done.lean && done.lean.env) this.detectedLeanEnv = String(done.lean.env);
      this.post({
        type: 'done',
        id: requestId,
        text: finalText,
        policy: (done && done.policy) || {},
        lean: (done && done.lean) || null,
        usage: (done && done.usage) || null,
        elapsedMs:
          done && typeof done.elapsed_ms === 'number'
            ? done.elapsed_ms
            : done && typeof done.elapsedMs === 'number'
              ? done.elapsedMs
              : 0,
      });
      await this.postState();
    } catch (err) {
      // 本轮失败：回滚用户消息，避免历史里留下悬空提问
      this.history.length = Math.min(this.history.length, historyBefore);
      const message = formatBackendError(err, language);
      logLine(`[chat] 请求失败：${err && err.stack ? err.stack : err}`);
      this.post({ type: 'error', id: requestId || `err-${Date.now()}`, message });
      await this.postState();
    } finally {
      if (requestId && this.activeChatId === requestId) this.activeChatId = null;
    }
  }

  /**
   * v0.7（§19.2）诊断卡片「解释」；v0.9（§21.1/§21.2）固定以 `mode: 'explain_error'` 自动发起一次 chat，
   * 只解释选中的这一条报错：
   *  - zh：`请只解释当前文件第 ${line} 行的这一条 Lean 报错（不要解释其他报错）：${message}\n\n` + 中文 explain_error 命令提示；
   *  - en：`Please explain ONLY this Lean error at line ${line} in the current file (do not explain any other errors): ${message}\n\n` + 英文 explain_error 命令提示；
   *  - 同时把 {line, column, severity:'error', message} 作为 diagnostic 传给 startChat（context.diagnostics 仅这一条）。
   * 固定 mode='explain_error'（忽略 payload 里任何 mode 字段）；Webview 会先把模式切为 explain_error，
   * 扩展 start 事件 / chat 请求 / prompt 三者一致；不改 Webview 的 HTML。
   * line / column 来自 context.diagnostics（1 基）；无有效 line/message 时只提示、不发起请求。
   * @param {{line?: number|string, message?: string, column?: number|string}} payload
   * @returns {Promise<boolean>} 是否发起了 chat
   */
  async explainDiagnostic(payload) {
    const raw = payload && typeof payload === 'object' ? payload : {};
    const language = this.currentLanguage();
    const lineNum = Number(raw.line);
    const line = Number.isFinite(lineNum) && lineNum > 0 ? Math.round(lineNum) : 0;
    // message 原样拼进 prompt（与 Webview 发送值一致）；校验时只看去空白后是否为空
    const rawMessage = String(raw.message === undefined || raw.message === null ? '' : raw.message);
    const message = rawMessage.trim();
    const columnNum = Number(raw.column);
    const column = Number.isFinite(columnNum) && columnNum > 0 ? Math.round(columnNum) : 0;
    if (!line || !message) {
      const hint = tr(
        language,
        '诊断信息不完整（缺少行号或报错内容），无法解释；请刷新诊断后重试。',
        'Incomplete diagnostic (missing line number or error message); cannot explain it. Refresh the diagnostics and try again.'
      );
      logLine(
        `[诊断卡片] 忽略无效的 explainDiagnostic：line=${String(raw.line || '')} column=${String(raw.column || '')} message=${truncateText(String(raw.message || ''), 80)}`
      );
      vscode.window.showErrorMessage(hint);
      this.post({ type: 'log', message: hint });
      return false;
    }
    const prompt =
      language === 'en'
        ? `Please explain ONLY this Lean error at line ${line} in the current file (do not explain any other errors): ${rawMessage}\n\n${commandPrompt('explain_error', language)}`
        : `请只解释当前文件第 ${line} 行的这一条 Lean 报错（不要解释其他报错）：${rawMessage}\n\n${commandPrompt('explain_error', language)}`;
    // 仅这一条：context.diagnostics 会被 startChat 替换为 [diagnostic]，其它字段保留
    const diagnostic = { line, column, severity: 'error', message: rawMessage };
    logLine(
      `[诊断卡片] 解释第 ${line} 行${column ? `第 ${column} 列` : ''}的 Lean 报错：${truncateText(message, 160)}`
    );
    this.post({
      type: 'log',
      message: tr(language, `正在解释第 ${line} 行的 Lean 报错…`, `Explaining the Lean error at line ${line}…`),
    });
    // v0.9（§21.1）：永远固定 mode='explain_error'（不接受 payload.mode）
    await this.startChat({ text: prompt, mode: 'explain_error', diagnostic });
    return true;
  }

  // ---- 编辑器交互 ----

  async copyText(text) {
    if (!text) return;
    const language = this.currentLanguage();
    try {
      await vscode.env.clipboard.writeText(text);
      this.post({ type: 'log', message: tr(language, '已复制到剪贴板。', 'Copied to clipboard.') });
    } catch (err) {
      this.post({
        type: 'log',
        message: tr(
          language,
          `复制失败：${err && err.message ? err.message : err}`,
          `Copy failed: ${err && err.message ? err.message : err}`
        ),
      });
    }
  }

  /** 插入代码：有编辑器插到光标/选区（多行保留缩进），没有编辑器则新建 Lean 文件。 */
  async insertCode(code, replaceSelection) {
    const text = String(code || '');
    if (!text.trim()) return;
    const language = this.currentLanguage();
    const editor = vscode.window.activeTextEditor;
    if (!editor) {
      const createLabel = tr(language, '新建并插入', 'New File & Insert');
      const choice = await vscode.window.showInformationMessage(
        tr(
          language,
          '当前没有活动编辑器，是否新建一个 Lean 文件并插入代码？',
          'There is no active editor. Create a new Lean file and insert the code?'
        ),
        { modal: true },
        createLabel
      );
      if (choice !== createLabel) return;
      try {
        const doc = await vscode.workspace.openTextDocument({ language: 'lean4', content: text });
        await vscode.window.showTextDocument(doc, { preview: false });
        this.post({
          type: 'log',
          message: tr(language, '已新建 Lean 文件并插入代码。', 'Created a new Lean file and inserted the code.'),
        });
      } catch (err) {
        this.post({
          type: 'log',
          message: tr(
            language,
            `新建文件失败：${err && err.message ? err.message : err}`,
            `Failed to create the file: ${err && err.message ? err.message : err}`
          ),
        });
      }
      return;
    }
    const selection = editor.selection;
    const hasSelection = !!(selection && !selection.isEmpty);
    const willReplace = hasSelection && replaceSelection;
    const actionLabel = willReplace
      ? tr(language, '替换选中', 'Replace Selection')
      : tr(language, '插入', 'Insert');
    const fileName = path.basename(editor.document.fileName || tr(language, '未命名文件', 'untitled'));
    const confirmText = tr(
      language,
      `是否将代码${actionLabel}到当前编辑器（${fileName}）？`,
      `Do you want to ${willReplace ? 'replace the selected text' : 'insert the code'} in the current editor (${fileName})?`
    );
    const choice = await vscode.window.showInformationMessage(
      confirmText,
      { modal: true },
      actionLabel
    );
    if (choice !== actionLabel) return;
    try {
      const insertText = buildIndentedText(editor, text, willReplace);
      const editBuilder = (builder) => {
        if (willReplace) builder.replace(selection, insertText);
        else builder.insert(selection ? selection.active : new vscode.Position(0, 0), insertText);
      };
      const ok = await editor.edit(editBuilder);
      this.post({
        type: 'log',
        message: ok
          ? tr(language, '代码已插入编辑器。', 'Code inserted into the editor.')
          : tr(
              language,
              '插入失败：编辑器拒绝了本次编辑。',
              'Insert failed: the editor rejected this edit.'
            ),
      });
    } catch (err) {
      this.post({
        type: 'log',
        message: tr(
          language,
          `插入失败：${err && err.message ? err.message : err}`,
          `Insert failed: ${err && err.message ? err.message : err}`
        ),
      });
    }
  }

  /** 用后端 Lean 校验当前文件，并写入 VS Code 诊断集合。 */
  async checkCurrentFile() {
    const language = this.currentLanguage();
    const editor = vscode.window.activeTextEditor;
    if (!editor || !editor.document) {
      vscode.window.showWarningMessage(tr(language, '请先打开一个 Lean 文件。', 'Please open a Lean file first.'));
      this.post({
        type: 'log',
        message: tr(language, '没有活动编辑器，无法校验。', 'No active editor; cannot run Lean checking.'),
      });
      return null;
    }
    const doc = editor.document;
    const isLean = doc.languageId === 'lean4' || /\.lean$/i.test(doc.fileName || '');
    if (!isLean) {
      vscode.window.showWarningMessage(
        tr(language, '当前文件不是 Lean 文件（.lean）。', 'The current file is not a Lean file (.lean).')
      );
      this.post({
        type: 'log',
        message: tr(
          language,
          '当前文件不是 Lean 文件，无法校验。',
          'The current file is not a Lean file; cannot run Lean checking.'
        ),
      });
      return null;
    }
    const cfg = readConfig();
    this.post({
      type: 'log',
      message: tr(
        language,
        '正在用 Lean 校验当前文件（首次加载 Mathlib 可能需要十几秒）…',
        'Checking the current file with Lean (loading Mathlib for the first time may take a while)…'
      ),
    });
    let result;
    try {
      const request = await this.backend.request(
        'check_lean',
        { code: doc.getText(), lean_env_path: cfg.leanEnvPath, timeout_s: 180 },
        { timeout: LEAN_CHECK_TIMEOUT_MS }
      );
      result = await request.promise;
    } catch (err) {
      const message = formatBackendError(err, language);
      const text = tr(language, `Lean 校验失败：${message}`, `Lean check failed: ${message}`);
      this.post({ type: 'error', id: 'check-file', message: text });
      vscode.window.showErrorMessage(text);
      return null;
    }
    const errors = Array.isArray(result.errors) ? result.errors : [];
    const warnings = Array.isArray(result.warnings) ? result.warnings : [];
    if (result.env) this.detectedLeanEnv = String(result.env);
    this.applyDiagnostics(doc, errors, warnings);
    this.post({
      type: 'leanResult',
      ok: result.ok === true,
      errors,
      warnings,
      env: result.env || '',
      durationMs: typeof result.duration_ms === 'number' ? result.duration_ms : 0,
    });
    const seconds = ((typeof result.duration_ms === 'number' ? result.duration_ms : 0) / 1000).toFixed(1);
    if (result.ok === true) {
      this.post({
        type: 'log',
        message: tr(
          language,
          `Lean 校验通过${warnings.length ? `（${warnings.length} 条警告）` : ''}，用时 ${seconds}s。`,
          `Lean check passed${warnings.length ? ` (${warnings.length} warning${warnings.length === 1 ? '' : 's'})` : ''} in ${seconds}s.`
        ),
      });
    } else {
      this.post({
        type: 'log',
        message: tr(
          language,
          `Lean 校验发现 ${errors.length} 个错误，已写入诊断面板。`,
          `Lean check found ${errors.length} error${errors.length === 1 ? '' : 's'}; diagnostics have been updated.`
        ),
      });
    }
    await this.postState();
    return result;
  }

  /** 后端 check_lean 返回的是 0 基坐标（§8），直接用于 VS Code 诊断。 */
  applyDiagnostics(doc, errors, warnings) {
    if (!this.diagnostics) return;
    const list = [];
    const push = (item, severity) => {
      if (!item) return;
      const line = Math.max(0, Math.round(Number(item.line) || 0));
      const column = Math.max(0, Math.round(Number(item.column) || 0));
      const message = String(item.message || tr(this.currentLanguage(), 'Lean 报错', 'Lean error'));
      try {
        const range = new vscode.Range(
          new vscode.Position(line, column),
          new vscode.Position(line, column + 1)
        );
        list.push(new vscode.Diagnostic(range, message, severity));
      } catch (err) {
        /* 忽略单条诊断构造失败 */
      }
    };
    for (const error of errors) push(error, vscode.DiagnosticSeverity.Error);
    for (const warning of warnings) push(warning, vscode.DiagnosticSeverity.Warning);
    try {
      this.diagnostics.set(doc.uri, list);
    } catch (err) {
      logLine(`[诊断] 写入失败：${err && err.message ? err.message : err}`);
    }
  }

  // ---- 应用后 Lean 校验 + 自动修复（v0.2.1，用户实测反馈 #2） ----

  /**
   * 应用修改后自动用后端校验“应用后的文档全文”（设置 leanProofCoach.checkAfterApply 可关）。
   * - 异步执行、不阻塞 UI，也绝不因校验异常回滚用户已应用的修改；
   * - 结果按既有 leanResult 消息推给 Webview（命中现有 UI），并写入诊断集合（复用 applyDiagnostics）；
   * - 未通过时询问是否让助手解释报错并给出修改（explain_error 对话 + 应用后的文件上下文）。
   * @param {object} doc 应用后的文本文档
   * @param {object} plan 已应用的编辑计划（用于日志/定位）
   */
  async verifyAfterApply(doc, plan) {
    const cfg = readConfig();
    const language = cfg.language;
    if (!cfg.checkAfterApply) {
      logLine('[应用后校验] 设置 leanProofCoach.checkAfterApply=false，跳过应用后校验');
      return null;
    }
    if (!doc || !isLeanDocument(doc)) {
      logLine('[应用后校验] 目标不是 Lean 文件，跳过应用后校验');
      return null;
    }
    const fileName = path.basename(docFileName(doc) || '') || tr(language, '当前文件', 'the current file');
    const text = readDocumentText(doc); // 取“应用后的文档全文”，而不是助手代码块
    const startedAt = Date.now();
    logLine(
      `[应用后校验] 开始校验 ${fileName}（${countTextLines(text)} 行，策略：${(plan && plan.strategy) || '?'}）`
    );
    this.post({
      type: 'log',
      message: tr(
        language,
        `已应用修改，正在用 Lean 校验 ${fileName}…（首次加载 Mathlib 可能需要十几秒）`,
        `Changes applied. Checking ${fileName} with Lean… (loading Mathlib for the first time may take a while)`
      ),
    });
    try {
      vscode.window.showInformationMessage(
        tr(
          language,
          `已应用修改，正在用 Lean 校验 ${fileName}…`,
          `Changes applied. Checking ${fileName} with Lean…`
        )
      );
    } catch (err) {
      /* 忽略：没有 UI 的环境 */
    }
    let result;
    try {
      const request = await this.backend.request(
        'check_lean',
        { code: text, lean_env_path: cfg.leanEnvPath, timeout_s: 180 },
        { timeout: LEAN_CHECK_TIMEOUT_MS }
      );
      result = await request.promise;
    } catch (err) {
      const reason = formatBackendError(err, language);
      logLine(`[应用后校验] 未能运行 Lean 校验：${reason}`);
      this.post({
        type: 'log',
        message: tr(
          language,
          `未能运行 Lean 校验（${reason}），已应用的修改不受影响。`,
          `Could not run Lean checking (${reason}); the applied changes are unaffected.`
        ),
      });
      return null;
    }
    if (!result || result.checked === false) {
      const reason =
        (result && (result.error || result.message)) ||
        tr(language, '后端未返回校验结果', 'the backend returned no check result');
      logLine(`[应用后校验] 未能运行 Lean 校验：${reason}`);
      this.post({
        type: 'log',
        message: tr(
          language,
          `未能运行 Lean 校验（${reason}），已应用的修改不受影响。`,
          `Could not run Lean checking (${reason}); the applied changes are unaffected.`
        ),
      });
      return null;
    }
    const errors = Array.isArray(result.errors) ? result.errors : [];
    const warnings = Array.isArray(result.warnings) ? result.warnings : [];
    if (result.env) this.detectedLeanEnv = String(result.env);
    this.applyDiagnostics(doc, errors, warnings);
    const durationMs =
      typeof result.duration_ms === 'number' ? result.duration_ms : Date.now() - startedAt;
    this.post({
      type: 'leanResult',
      ok: result.ok === true,
      errors,
      warnings,
      env: result.env || '',
      durationMs,
    });
    await this.postState();
    if (result.ok === true) {
      const message = tr(
        language,
        `已应用并通过 Lean 校验${warnings.length ? `（${warnings.length} 条警告）` : ''}。`,
        `Applied and passed Lean checking${warnings.length ? ` (${warnings.length} warning${warnings.length === 1 ? '' : 's'})` : ''}.`
      );
      logLine(`[应用后校验] ${message}`);
      this.post({ type: 'log', message });
      try {
        vscode.window.showInformationMessage(message);
      } catch (err) {
        /* 忽略 */
      }
      return result;
    }
    logLine(`[应用后校验] 应用后的代码有 ${errors.length} 个错误，已写入诊断`);
    this.post({
      type: 'log',
      message: tr(
        language,
        `应用后的代码未通过 Lean 校验（${errors.length} 个错误），已写入诊断面板。`,
        `The applied code failed Lean checking (${errors.length} error${errors.length === 1 ? '' : 's'}); diagnostics have been updated.`
      ),
    });
    if (!errors.length) return result; // 没有具体错误可交给助手时只提示
    let choice;
    const explainLabel = tr(language, '让助手解释报错', 'Explain Errors');
    const laterLabel = tr(language, '稍后', 'Later');
    try {
      choice = await vscode.window.showWarningMessage(
        tr(
          language,
          `应用后的代码未通过 Lean 校验（${errors.length} 个错误）。是否让助手解释这些报错并给出修改？`,
          `The applied code failed Lean checking (${errors.length} error${errors.length === 1 ? '' : 's'}). Ask the assistant to explain these errors and suggest fixes?`
        ),
        { modal: true },
        explainLabel,
        laterLabel
      );
    } catch (err) {
      choice = laterLabel;
    }
    if (choice !== explainLabel) {
      logLine('[应用后校验] 用户选择稍后处理');
      return result;
    }
    await this.startFixAfterApply(doc, errors, warnings);
    return result;
  }

  /**
   * 应用后校验失败 → 确保聊天面板打开，把报错交回助手发起 explain_error 对话。
   * 先把 selectedContextUri 切到“应用后的文件”，让下一轮上下文取应用后的全文。
   */
  async startFixAfterApply(doc, errors, warnings) {
    const language = this.currentLanguage();
    const fileName = path.basename(docFileName(doc) || '') || tr(language, '当前文件', 'the current file');
    // 让下一轮上下文取应用后的文件（而不是旧的活动编辑器 / 旧消息快照）
    this.selectedContextUri = uriString(doc);
    this.postFiles();
    this.postContext();
    await this.postState();
    await this.openChatPanel();
    let ready = await this.waitForViewReady(12000);
    if (!ready) {
      await this.openChatPanel();
      ready = await this.waitForViewReady(5000);
    }
    if (!ready) {
      const message = tr(
        language,
        '聊天面板尚未就绪，未能自动发起解释报错请求；请点击「解释 Lean 报错」命令重试。',
        'The chat panel is not ready yet, so the explain request could not be started automatically; run the "Explain Lean Errors" command to retry.'
      );
      logLine(`[应用后校验] ${message}`);
      this.post({ type: 'log', message });
      try {
        vscode.window.showWarningMessage(message);
      } catch (err) {
        /* 忽略 */
      }
      return;
    }
    const prompt = buildFixAfterApplyPrompt(fileName, errors, warnings, language);
    logLine(`[应用后校验] 自动发起解释报错对话：${fileName}（${errors.length} 个错误）`);
    this.post({
      type: 'log',
      message: tr(
        language,
        '已根据 Lean 报错让助手解释并给出修改…',
        'Asking the assistant to explain the Lean errors and suggest fixes…'
      ),
    });
    await this.startChat({ text: prompt, mode: 'explain_error' });
  }

  // ---- 命令 ----

  async openChatPanel() {
    try {
      await vscode.commands.executeCommand(`${VIEW_ID}.focus`);
    } catch (err) {
      try {
        await vscode.commands.executeCommand(`workbench.view.extension.${VIEW_CONTAINER_ID}`);
      } catch (err2) {
        /* 视图命令不可用（例如在非 UI 环境），忽略 */
      }
    }
  }

  /** 右键菜单/命令面板：打开面板并自动带上下文发送。 */
  async sendCommandChat(mode) {
    const language = this.currentLanguage();
    const editor = vscode.window.activeTextEditor;
    if (!editor) {
      vscode.window.showWarningMessage(
        tr(
          language,
          '请先打开一个 Lean 文件，或在编辑器中选中代码。',
          'Please open a Lean file or select code in the editor first.'
        )
      );
      return;
    }
    await this.openChatPanel();
    let ready = await this.waitForViewReady(12000);
    if (!ready) {
      await this.openChatPanel();
      ready = await this.waitForViewReady(5000);
    }
    if (!ready) {
      vscode.window.showWarningMessage(
        tr(
          language,
          '聊天面板尚未就绪，请打开「Lean 证明助手」侧边栏后重试。',
          'The chat panel is not ready yet. Open the "Lean Proof Coach" sidebar and try again.'
        )
      );
      return;
    }
    this.postContext();
    // v0.9（§21.3）：手动模式/右键 explain 不传 diagnostic → 保持全量诊断；prompt 按当前语言取命令提示词。
    const fallbackPrompt = tr(language, '请帮我处理当前 Lean 代码。', 'Please help me with the current Lean code.');
    await this.startChat({ text: commandPrompt(mode, language) || fallbackPrompt, mode });
  }

  /**
   * v0.8（§20.3）命令「查询定理名称…」：打开聊天面板 → 弹 InputBox 收集自然语言描述 →
   * 以 `mode: 'mathlib_lookup'` 直接发起一次 chat（无需用户再点发送）。
   * - 面板先就绪再弹 InputBox（与 sendCommandChat 相同的打开/等待/重试流程）；
   * - 用户取消（undefined）或空白输入不发任何请求；
   * - startChat 仍自动附带当前上下文（选区优先 / 未选中整份文件，可引用当前文件）；
   * - 失败捕获后中文提示（日志 + 面板 log + showErrorMessage），不抛出。
   * @returns {Promise<boolean>} 是否发起了 chat
   */
  async lookupTheorem() {
    const language = this.currentLanguage();
    try {
      await this.openChatPanel();
      let ready = await this.waitForViewReady(12000);
      if (!ready) {
        await this.openChatPanel();
        ready = await this.waitForViewReady(5000);
      }
      if (!ready) {
        vscode.window.showWarningMessage(
          tr(
            language,
            '聊天面板尚未就绪，请打开「Lean 证明助手」侧边栏后重试。',
            'The chat panel is not ready yet. Open the "Lean Proof Coach" sidebar and try again.'
          )
        );
        return false;
      }
      this.postContext();
      const value = await vscode.window.showInputBox({
        title: tr(language, '查询定理名称', 'Look Up Theorem Names'),
        prompt: tr(
          language,
          '用自然语言描述你想找的数学事实或定理（例如：两个偶数之和是偶数）',
          'Describe the mathematical fact or theorem you are looking for in natural language (e.g. the sum of two even numbers is even)'
        ),
        placeHolder: tr(
          language,
          '例如：两个偶数之和是偶数 / 单调函数在区间端点取最值',
          'e.g. the sum of two even numbers is even / a monotone function attains its extrema at the interval endpoints'
        ),
        validateInput: (v) =>
          v && v.trim() ? undefined : tr(language, '请输入描述', 'Please enter a description'),
      });
      if (value === undefined || value === null) {
        logLine('[定理名称查询] 已取消，不发送请求');
        return false;
      }
      const text = String(value).trim();
      if (!text) return false; // 防御：validateInput 应已拦截空白输入
      logLine(`[定理名称查询] 发起查询：${truncateText(text, 160)}`);
      this.post({
        type: 'log',
        message: tr(language, '正在查询 Mathlib 定理名称…', 'Looking up Mathlib theorem names…'),
      });
      await this.startChat({ text, mode: 'mathlib_lookup' });
      return true;
    } catch (err) {
      const message = tr(
        language,
        `查询定理名称失败：${err && err.message ? err.message : err}`,
        `Theorem name lookup failed: ${err && err.message ? err.message : err}`
      );
      logLine(`[定理名称查询] ${message}`);
      this.post({ type: 'log', message });
      try {
        vscode.window.showErrorMessage(message);
      } catch (err2) {
        /* 忽略：提示失败不影响日志 */
      }
      return false;
    }
  }

  /**
   * v0.7（§19.1/§19.2）Webview `runCommand`：仅允许 `leanProofCoach.` 前缀且在
   * WEBVIEW_COMMAND_ALLOWLIST 内的命令（⋯ 菜单 12 项 + openChat / refreshGoals）。
   * 任何其他命令（含 workbench.*、扩展外命令、fillDirtyWork/fixErrors 等）一律拒绝并提示；
   * 执行失败 `showErrorMessage` + 日志 + 回推 `log`；绝不执行任意命令。
   * @param {string} rawCommand
   * @returns {Promise<{ok: boolean, command: string, error?: string}>}
   */
  async runWebviewCommand(rawCommand) {
    const language = this.currentLanguage();
    const command = String(rawCommand === undefined || rawCommand === null ? '' : rawCommand).trim();
    const allowed =
      command.startsWith('leanProofCoach.') && WEBVIEW_COMMAND_ALLOWLIST.includes(command);
    if (!allowed) {
      const shownCommand = truncateText(command || tr(language, '（空）', '(empty)'), 120);
      const message = tr(
        language,
        `不允许执行的命令：${shownCommand}（仅允许白名单内的 Lean 证明助手命令）。`,
        `Command not allowed: ${shownCommand} (only whitelisted Lean Proof Coach commands are allowed).`
      );
      logLine(`[webview] 拒绝 runCommand：${truncateText(command || '（空）', 120)}`);
      vscode.window.showErrorMessage(message);
      this.post({ type: 'log', message });
      return { ok: false, command, error: message };
    }
    try {
      await vscode.commands.executeCommand(command);
      logLine(`[webview] 菜单命令已执行：${command}`);
      return { ok: true, command };
    } catch (err) {
      const reason = err && err.message ? err.message : String(err);
      const message = tr(
        language,
        `执行命令失败：${command}（${reason}）`,
        `Failed to run command: ${command} (${reason})`
      );
      logLine(`[webview] runCommand 执行失败：${command}：${reason}`);
      vscode.window.showErrorMessage(message);
      this.post({ type: 'log', message });
      return { ok: false, command, error: message };
    }
  }

  newSession() {
    this.history = [];
    this.activeChatId = null;
    logLine('[会话] 已清空对话历史');
    this.post({
      type: 'log',
      message: tr(this.currentLanguage(), '已新建会话，历史已清空。', 'New session started; conversation history cleared.'),
    });
  }

  /** v0.4（§16.4）命令「设置 API Key」：先选平台，再输入该平台的 Key（存到分平台 SecretStorage）。 */
  async promptApiKey() {
    const language = this.currentLanguage();
    // v0.6（§18.2）：Codex（ChatGPT 订阅）无需 API Key，不在可选平台中列出
    const provider = await this.pickProviderForCommand(
      tr(language, '设置 API Key', 'Set API Key'),
      tr(language, '选择要设置 API Key 的 API 平台', 'Choose the API platform to set the API key for'),
      {
        requireKeyOnly: true,
      }
    );
    if (!provider) return;
    await this.ensureLegacyKeyMigrated();
    const label = providerDisplayLabel(provider, this.providers, language);
    let current = '';
    try {
      current = (await this.providerApiKey(provider)) || '';
    } catch (err) {
      current = '';
    }
    const value = await vscode.window.showInputBox({
      title: tr(language, `设置 ${label} API Key`, `Set ${label} API Key`),
      prompt: current
        ? tr(
            language,
            `已保存 ${label} 的 Key；输入新 Key 可覆盖（只保存在 VS Code 密钥库，不写入设置 / 日志 / .env）`,
            `An API key is already saved for ${label}; enter a new key to overwrite it (stored only in the VS Code secret storage; never written to settings, logs or .env)`
          )
        : tr(
            language,
            `输入 ${label} API Key（保存到 VS Code 密钥库；留空可继续使用该平台环境变量 / .env 回退）`,
            `Enter the ${label} API key (saved to the VS Code secret storage; leave empty to keep using the platform's environment variable / .env fallback)`
          ),
      password: true,
      ignoreFocusOut: true,
      placeHolder: 'sk-...',
    });
    if (value === undefined) return;
    const key = String(value).trim();
    if (!key) {
      vscode.window.showWarningMessage(
        tr(
          language,
          'API Key 不能为空。若要清除已保存的 Key，请使用命令「清除 API Key」。',
          'The API key cannot be empty. To remove a saved key, use the "Clear API Key" command.'
        )
      );
      return;
    }
    const secretName = secretKeyFor(provider);
    await this.context.secrets.store(secretName, key);
    logLine(`[密钥] ${label} API Key 已保存到 SecretStorage（${secretName}）`);
    vscode.window.showInformationMessage(
      tr(language, `${label} API Key 已保存到 VS Code 密钥库。`, `${label} API key saved to the VS Code secret storage.`)
    );
    await this.postState();
    this.post({
      type: 'log',
      message: tr(language, `${label} API Key 已保存。`, `${label} API key saved.`),
    });
  }

  /**
   * v0.5（§17.2）新增命令「清除 API Key」：删除**当前平台**的 SecretStorage 条目。
   * Webview 不再有 Key 输入/清除按钮，Key 只由命令管理（分平台保存，互不影响）。
   */
  async clearApiKey() {
    const language = this.currentLanguage();
    const provider = normalizeProviderId(this.provider, this.providers);
    const label = providerDisplayLabel(provider, this.providers, language);
    const secretName = secretKeyFor(provider);
    if (!providerRequiresKey(provider, this.providers)) {
      const message = tr(
        language,
        `${label} 无需 API Key（使用 ChatGPT 订阅额度；登录状态请用命令「查看 Codex 登录状态」）。`,
        `${label} does not need an API key (it uses your ChatGPT subscription quota; use the "Check Codex Sign-in Status" command to check sign-in).`
      );
      logLine(`[密钥] ${message}`);
      this.post({ type: 'log', message });
      vscode.window.showInformationMessage(message);
      return;
    }
    await this.ensureLegacyKeyMigrated();
    let hadKey = false;
    try {
      hadKey = !!(await this.providerApiKey(provider));
      await this.context.secrets.delete(secretName);
    } catch (err) {
      logLine(`[密钥] 清除 ${label} API Key 失败：${err && err.message ? err.message : err}`);
      vscode.window.showErrorMessage(
        tr(
          language,
          `清除 ${label} API Key 失败：${err && err.message ? err.message : err}`,
          `Failed to clear the ${label} API key: ${err && err.message ? err.message : err}`
        )
      );
      return;
    }
    logLine(`[密钥] ${label} API Key 已清除（${secretName}）`);
    await this.postState();
    this.post({
      type: 'log',
      message: hadKey
        ? tr(
            language,
            `${label} API Key 已清除（后端将回退该平台环境变量 / .env）。`,
            `${label} API key cleared (the backend will fall back to the platform's environment variable / .env).`
          )
        : tr(
            language,
            `${label} 当前没有已保存的 API Key（后端使用该平台环境变量 / .env）。`,
            `${label} has no saved API key (the backend uses the platform's environment variable / .env).`
          ),
    });
    vscode.window.showInformationMessage(
      hadKey
        ? tr(language, `${label} API Key 已清除。`, `${label} API key cleared.`)
        : tr(language, `${label} 当前没有已保存的 API Key。`, `${label} has no saved API key.`)
    );
  }

  /**
   * v0.7（§19.3）把设置项 `leanProofCoach.apiKey` 里的明文 Key 写穿到密钥库：
   *  1) 读 cfg.apiKey（空 → return false；只有空白 → 清空设置后 return false）；
   *  2) 用“当前平台”确定 provider（providers 未加载时以配置 provider 为准）；
   *  3) 平台需要 Key：先 secrets.store('leanProofCoach.apiKey.<provider>', key)，
   *     再 config.update('apiKey', '', Global) 清空设置，再 fetchModels() 刷新模型并 postState()；
   *     提示「API Key 已保存到 VS Code 密钥库（<平台>），已从设置中清除明文。」；
   *  4) Codex 等无需 Key 平台：只清空设置 + 提示无需 Key，不写密钥、不覆盖其他平台 Key；
   *  5) 日志 / state / 提示均不打印明文 Key；清空设置触发的 config change 再次进入时 apiKey 为空
   *     （或单飞中），不会递归；`_apiKeyConsuming` 保证并发/重入只处理一次。
   * 激活（启动预填）、providers 加载后（ensureBackendAndModels）与 handleConfigChange 都会调用。
   * @param {{skipModelsIfBackendNotReady?: boolean}} [options] 激活时后端尚未启动：跳过 fetchModels 以保持懒启动
   * @returns {Promise<boolean>} 非空 apiKey 已处理（保存或清空提示）→ true；无内容/失败 → false
   */
  async consumeApiKeySetting(options) {
    if (this._apiKeyConsuming) return this._apiKeyConsuming;
    const opts = options || {};
    const task = (async () => {
      const cfg = readConfig();
      const rawSetting = String(cfg.apiKey === undefined || cfg.apiKey === null ? '' : cfg.apiKey);
      const key = rawSetting.trim();
      const configApi = vscode.workspace.getConfiguration('leanProofCoach');
      // 清空设置：若写在 workspace / workspaceFolder 级（会覆盖 Global 清空），一并清掉，避免明文残留与重复触发
      const clearSetting = async () => {
        let cleared = false;
        try {
          if (typeof configApi.inspect === 'function') {
            const inspected = configApi.inspect('apiKey') || {};
            if (inspected.workspaceFolderValue !== undefined) {
              try {
                await configApi.update('apiKey', '', vscode.ConfigurationTarget.WorkspaceFolder);
                cleared = true;
              } catch (err) {
                /* 忽略：workspaceFolder 级不可写时继续尝试其他级别 */
              }
            }
            if (inspected.workspaceValue !== undefined) {
              try {
                await configApi.update('apiKey', '', vscode.ConfigurationTarget.Workspace);
                cleared = true;
              } catch (err) {
                /* 忽略：workspace 级不可写时继续尝试 Global */
              }
            }
          }
          await configApi.update('apiKey', '', vscode.ConfigurationTarget.Global);
          cleared = true;
        } catch (err) {
          logLine(`[密钥] 清空设置项 leanProofCoach.apiKey 失败：${err && err.message ? err.message : err}`);
        }
        return cleared;
      };
      if (!key) {
        // 纯空白也顺手清掉，避免设置项残留；清空触发的 config change 里 apiKey 为空 → 直接 return false
        if (rawSetting !== '') {
          logLine('[密钥] 设置项 leanProofCoach.apiKey 为空白，已清空');
          await clearSetting();
        }
        return false;
      }
      // 确定当前平台：providers 未加载时以配置里的 provider 为准；已加载时用 controller.provider（已归一化）
      const configuredProvider = normalizeProviderId(cfg.provider, this.providers);
      const provider = normalizeProviderId(this._providersLoaded ? this.provider : configuredProvider, this.providers);
      const label = providerDisplayLabel(provider, this.providers, cfg.language);
      const requiresKey = providerRequiresKey(provider, this.providers);

      if (!requiresKey) {
        // Codex（ChatGPT 订阅）等无需 Key 的平台：只清空设置并提示，不写入/不覆盖任何平台密钥
        const cleared = await clearSetting();
        const message = tr(
          cfg.language,
          `${label} 无需 API Key（使用 ChatGPT 订阅额度），已清空设置中的 leanProofCoach.apiKey${cleared ? '' : '（清空失败，请手动删除该设置）'}。登录请用命令「登录 Codex（订阅）」，状态可用「查看 Codex 登录状态」。`,
          `${label} does not need an API key (it uses your ChatGPT subscription quota); cleared leanProofCoach.apiKey from settings${cleared ? '' : ' (clearing failed; please delete the setting manually)'}. Use "Sign in to Codex (Subscription)" to sign in and "Check Codex Sign-in Status" to check status.`
        );
        logLine(`[密钥] ${message}`);
        vscode.window.showInformationMessage(message);
        this.post({ type: 'log', message });
        await this.postState();
        return true;
      }

      const secretName = secretKeyFor(provider);
      try {
        await this.ensureLegacyKeyMigrated();
        await this.context.secrets.store(secretName, key);
        logLine(
          `[密钥] 已从设置 leanProofCoach.apiKey 读取 ${label} API Key 并保存到 SecretStorage（${secretName}，长度 ${key.length}；不打印明文）`
        );
      } catch (err) {
        const message = tr(
          cfg.language,
          `保存 API Key 到 VS Code 密钥库失败：${err && err.message ? err.message : err}。设置项 leanProofCoach.apiKey 中的明文已保留，请重试或改用命令「设置 API Key」。`,
          `Failed to save the API key to the VS Code secret storage: ${err && err.message ? err.message : err}. The plaintext in leanProofCoach.apiKey was kept; please retry or use the "Set API Key" command instead.`
        );
        logLine(`[密钥] ${message}`);
        vscode.window.showErrorMessage(message);
        this.post({ type: 'log', message });
        return false;
      }
      const cleared = await clearSetting();
      // 重新加载当前平台的模型列表（新 Key 可能让 /models 返回真实列表）；
      // 激活时后端尚未启动可跳过（保持“激活不 spawn 后端”的懒启动），打开面板 / ready 后会正常拉取。
      const backendReady = !!(this.backend && typeof this.backend.isReady === 'function' && this.backend.isReady());
      if (opts.skipModelsIfBackendNotReady && !backendReady) {
        logLine('[模型] 激活时后端尚未启动，暂不刷新模型（打开面板 / ready 后会按新 Key 重新拉取）');
      } else {
        try {
          await this.fetchModels();
        } catch (err) {
          logLine(`[模型] 设置中的 API Key 写穿后刷新模型失败（已忽略）：${err && err.message ? err.message : err}`);
        }
      }
      await this.postState();
      const message = tr(
        cfg.language,
        `API Key 已保存到 VS Code 密钥库（${label}），已从设置中清除明文。${cleared ? '' : '（清空设置项失败，请手动删除 leanProofCoach.apiKey）'}`,
        `API key saved to the VS Code secret storage (${label}); the plaintext has been cleared from settings.${cleared ? '' : ' (Failed to clear the setting; please delete leanProofCoach.apiKey manually.)'}`
      );
      logLine(`[密钥] ${message}`);
      vscode.window.showInformationMessage(message);
      this.post({ type: 'log', message });
      return true;
    })();
    this._apiKeyConsuming = task;
    try {
      return await task;
    } catch (err) {
      logLine(`[密钥] 消费设置 leanProofCoach.apiKey 失败（已忽略）：${err && err.message ? err.message : err}`);
      return false;
    } finally {
      if (this._apiKeyConsuming === task) this._apiKeyConsuming = null;
    }
  }

  // ---- v0.6（§18.2）Codex 订阅额度：登录 / 登录状态 ----

  /**
   * 命令「登录 Codex（订阅）」：在 VS Code 集成终端运行 `<codex> login`（shellPath=codexPath，
   * shellArgs=['login']），提示用户在浏览器完成 ChatGPT 登录（使用订阅额度，无需 API Key）。
   * 找不到 CLI 时给中文错误并提示设置 leanProofCoach.codexPath。
   */
  async codexLogin() {
    const cfg = readConfig();
    const language = cfg.language;
    const resolved = resolveCodexCliPath(cfg.codexPath);
    if (!resolved.path) {
      const message = buildCodexCliMissingMessage(
        resolved,
        tr(language, '登录 Codex', 'Sign in to Codex'),
        language
      );
      logLine(`[Codex] ${message}`);
      vscode.window.showErrorMessage(message);
      this.post({
        type: 'log',
        message: tr(language, `登录 Codex 失败：${message}`, `Codex sign-in failed: ${message}`),
      });
      return { ok: false, loggedIn: false, status: 'missing', path: '', source: resolved.source || '', error: message };
    }
    const codexPath = resolved.path;
    let terminal = null;
    try {
      terminal = vscode.window.createTerminal({
        name: tr(language, 'Codex 登录', 'Codex Sign-in'),
        shellPath: codexPath,
        shellArgs: ['login'],
      });
      if (terminal && typeof terminal.show === 'function') terminal.show(true);
    } catch (err) {
      const message = tr(
        language,
        `无法启动 Codex 登录终端（${codexPath}）：${err && err.message ? err.message : err}。请在终端手动执行：${codexPath} login`,
        `Could not start the Codex sign-in terminal (${codexPath}): ${err && err.message ? err.message : err}. Run it manually in a terminal: ${codexPath} login`
      );
      logLine(`[Codex] ${message}`);
      vscode.window.showErrorMessage(message);
      this.post({ type: 'log', message });
      return {
        ok: false,
        loggedIn: false,
        status: 'error',
        path: codexPath,
        source: resolved.source,
        error: message,
      };
    }
    const message = tr(
      language,
      '已在 VS Code 集成终端运行 Codex 登录（codex login）：请在浏览器中完成 ChatGPT 登录（选择 Sign in with ChatGPT，使用订阅额度，无需 API Key）。登录完成后可运行命令「Lean 证明助手：查看 Codex 登录状态」确认。',
      'Started Codex sign-in in the VS Code integrated terminal (codex login): complete the ChatGPT sign-in in your browser (choose Sign in with ChatGPT; this uses your subscription quota and needs no API key). When done, run the "Lean Proof Coach: Check Codex Sign-in Status" command to confirm.'
    );
    logLine(`[Codex] 已启动登录：${codexPath} login（来源：${resolved.source}）`);
    vscode.window.showInformationMessage(message);
    this.post({ type: 'log', message });
    return {
      ok: true,
      loggedIn: false,
      status: 'login_started',
      path: codexPath,
      source: resolved.source,
      terminal,
    };
  }

  /**
   * 命令「查看 Codex 登录状态」：运行 `codex login status`（execFile，超时 10 秒），把 stdout/stderr
   * 结果与“已登录/未登录”判断用 showInformationMessage / showErrorMessage 显示，并写入 OutputChannel。
   */
  async codexStatus() {
    const cfg = readConfig();
    const language = cfg.language;
    const resolved = resolveCodexCliPath(cfg.codexPath);
    if (!resolved.path) {
      const message = buildCodexCliMissingMessage(
        resolved,
        tr(language, '查看 Codex 登录状态', 'Check Codex Sign-in Status'),
        language
      );
      logLine(`[Codex] ${message}`);
      vscode.window.showErrorMessage(message);
      return {
        ok: false,
        loggedIn: false,
        status: 'missing',
        path: '',
        source: resolved.source || '',
        text: '',
        error: message,
      };
    }
    const codexPath = resolved.path;
    logLine(`[Codex] 检查登录状态：${codexPath} login status（来源：${resolved.source}）`);
    const raw = await runCodexLoginStatus(codexPath, CODEX_LOGIN_STATUS_TIMEOUT_MS);
    const verdict = interpretCodexLoginStatus(raw);
    const text = verdict.text;
    logLine(
      `[Codex] login status 退出码=${raw.code}；stdout=${raw.stdout || '（空）'}；stderr=${raw.stderr || '（空）'}`
    );
    if (verdict.status === 'missing') {
      const message = tr(
        language,
        `无法运行 Codex CLI（${codexPath}）：${raw.error || '找不到可执行文件'}。请在 VS Code 设置 leanProofCoach.codexPath 中填写正确的 Codex CLI 路径。`,
        `Could not run the Codex CLI (${codexPath}): ${raw.error || 'executable not found'}. Set the correct Codex CLI path in the VS Code setting leanProofCoach.codexPath.`
      );
      logLine(`[Codex] ${message}`);
      vscode.window.showErrorMessage(message);
      return {
        ok: false,
        loggedIn: false,
        status: 'missing',
        path: codexPath,
        source: resolved.source,
        text,
        error: message,
      };
    }
    if (verdict.status === 'timeout') {
      const seconds = Math.round(CODEX_LOGIN_STATUS_TIMEOUT_MS / 1000);
      const message = tr(
        language,
        `检查 Codex 登录状态超时（${seconds} 秒）：${codexPath} login status。请稍后重试，或在终端手动执行该命令确认。`,
        `Checking Codex sign-in status timed out (${seconds}s): ${codexPath} login status. Try again later, or run the command manually in a terminal to confirm.`
      );
      logLine(`[Codex] ${message}`);
      vscode.window.showErrorMessage(message);
      return {
        ok: false,
        loggedIn: false,
        status: 'timeout',
        path: codexPath,
        source: resolved.source,
        text,
        error: message,
      };
    }
    if (verdict.loggedIn) {
      const detail = text
        ? tr(language, `输出：${text}`, `output: ${text}`)
        : tr(language, '（CLI 未返回额外信息）', '(the CLI returned no extra information)');
      const message = tr(
        language,
        `Codex CLI 已登录（${codexPath}）：${detail}。将使用 ChatGPT 订阅额度，无需 API Key。`,
        `Codex CLI is signed in (${codexPath}): ${detail}. Your ChatGPT subscription quota will be used and no API key is needed.`
      );
      logLine(`[Codex] ${message}`);
      vscode.window.showInformationMessage(message);
      this.post({
        type: 'log',
        message: tr(
          language,
          'Codex CLI 已登录（ChatGPT 订阅，无需 API Key）。',
          'Codex CLI is signed in (ChatGPT subscription; no API key needed).'
        ),
      });
      return {
        ok: true,
        loggedIn: true,
        status: 'logged_in',
        path: codexPath,
        source: resolved.source,
        text,
        raw,
      };
    }
    const detail = text || tr(language, '（CLI 未返回更多信息）', '(the CLI returned no more information)');
    const message = tr(
      language,
      `Codex CLI 未登录（${codexPath}）：${detail}。请运行命令「Lean 证明助手：登录 Codex（订阅）」或在终端执行 codex login（选择 Sign in with ChatGPT，使用订阅额度，无需 API Key）。`,
      `Codex CLI is not signed in (${codexPath}): ${detail}. Run the "Lean Proof Coach: Sign in to Codex (Subscription)" command or run codex login in a terminal (choose Sign in with ChatGPT; this uses your subscription quota and needs no API key).`
    );
    logLine(`[Codex] ${message}`);
    vscode.window.showErrorMessage(message);
    this.post({
      type: 'log',
      message: tr(
        language,
        'Codex CLI 未登录：请运行命令「登录 Codex（订阅）」或在终端执行 codex login。',
        'Codex CLI is not signed in: run the "Sign in to Codex (Subscription)" command or run codex login in a terminal.'
      ),
    });
    return {
      ok: false,
      loggedIn: false,
      status: 'not_logged_in',
      path: codexPath,
      source: resolved.source,
      text,
      raw,
    };
  }

  /** v0.5（§17.2）新增命令「打开设置」：打开 VS Code 设置页并过滤到本扩展。 */
  async openSettings() {
    await vscode.commands.executeCommand('workbench.action.openSettings', 'leanProofCoach');
  }

  /** v0.4（§16.4）新增命令「选择 API 平台」：QuickPick 后切换平台并刷新模型。 */
  async promptProvider() {
    const language = this.currentLanguage();
    const provider = await this.pickProviderForCommand(
      tr(language, '选择 API 平台', 'Select API Platform'),
      tr(language, '选择要使用的 API 平台', 'Choose the API platform to use')
    );
    if (!provider) return;
    await this.switchProvider(provider);
    const label = providerDisplayLabel(provider, this.providers, language);
    const message = tr(
      language,
      provider === 'codex'
        ? `已切换 API 平台：${label}。请确保已登录 Codex（命令「登录 Codex（订阅）」），可用「查看 Codex 登录状态」确认。`
        : `已切换 API 平台：${label}。`,
      provider === 'codex'
        ? `Switched API platform to ${label}. Make sure you are signed in to Codex (command "Sign in to Codex (Subscription)"; confirm with "Check Codex Sign-in Status").`
        : `Switched API platform to ${label}.`
    );
    vscode.window.showInformationMessage(message);
  }

  /**
   * QuickPick 选择平台（返回 provider id；取消返回空串）。
   * v0.6（§18.2）：requireKeyOnly=true 时过滤掉无需 API Key 的平台（Codex（ChatGPT 订阅））。
   */
  async pickProviderForCommand(title, placeHolder, options) {
    const opts = options || {};
    const language = this.currentLanguage();
    try {
      await this.fetchProviders();
    } catch (err) {
      /* 后端不可用时用内置 fallback 平台列表 */
    }
    const current = this.provider;
    const usable = opts.requireKeyOnly
      ? this.providers.filter((provider) => providerRequiresKey(provider.id, this.providers))
      : this.providers;
    if (!usable.length) {
      vscode.window.showWarningMessage(
        tr(language, '当前没有需要 API Key 的 API 平台。', 'There are no API platforms that require an API key.')
      );
      return '';
    }
    const items = usable.map((provider) => {
      let protocolLabel = tr(language, 'OpenAI 兼容协议', 'OpenAI-compatible protocol');
      if (provider.protocol === 'anthropic') {
        protocolLabel = tr(language, 'Anthropic Messages 协议', 'Anthropic Messages protocol');
      } else if (provider.protocol === 'codex') {
        protocolLabel = tr(
          language,
          'Codex CLI（ChatGPT 订阅，无需 API Key）',
          'Codex CLI (ChatGPT subscription; no API key needed)'
        );
      }
      return {
        label: providerDisplayLabel(provider.id, this.providers, language),
        description: provider.id,
        detail:
          provider.id === current
            ? tr(language, `当前平台 · ${protocolLabel}`, `Current platform · ${protocolLabel}`)
            : protocolLabel,
        providerId: provider.id,
      };
    });
    const picked = await vscode.window.showQuickPick(items, { title, placeHolder });
    return picked && picked.providerId ? picked.providerId : '';
  }

  /** v0.4（§16.4）命令「选择模型」：QuickPick 当前平台的模型。 */
  async promptModel() {
    try {
      await this.ensureBackendAndModels(true);
    } catch (err) {
      /* 后端不可用也可以用内置 fallback 选择 */
    }
    const cfg = readConfig();
    const language = cfg.language;
    const provider = normalizeProviderId(this.provider, this.providers);
    const label = providerDisplayLabel(provider, this.providers, language);
    const current = cfg.model;
    if (!this.models.length) {
      const message = tr(
        language,
        `${label} 暂无可选模型：请在 VS Code 设置 leanProofCoach.baseUrl 中填写 Base URL（custom 平台必填）后，点聊天输入框下方的刷新按钮。`,
        `${label} has no available models: set the Base URL in the VS Code setting leanProofCoach.baseUrl (required for the custom platform), then click the refresh button below the chat input.`
      );
      vscode.window.showWarningMessage(message);
      this.post({ type: 'log', message });
      return;
    }
    const items = this.models.map((model) => ({
      label: model.name,
      description: model.id,
      detail: model.id === current ? tr(language, '当前使用', 'Currently in use') : undefined,
    }));
    const picked = await vscode.window.showQuickPick(items, {
      title: tr(language, `选择模型（${label}）`, `Select Model (${label})`),
      placeHolder: tr(
        language,
        `当前模型：${current || '未选择'}`,
        `Current model: ${current || 'none'}`
      ),
    });
    if (!picked) return;
    const modelId = picked.description || picked.label;
    await vscode.workspace
      .getConfiguration('leanProofCoach')
      .update('model', modelId, vscode.ConfigurationTarget.Global);
    await this.postState();
    vscode.window.showInformationMessage(
      tr(language, `已切换模型：${modelId}（${label}）`, `Switched model: ${modelId} (${label})`)
    );
  }

  /**
   * v0.9（§21.3）打开系统提示词：systemPromptPath 优先；否则 zh 打开 prompts/system_prompt.md，
   * en 打开 prompts/en/system_prompt.md（不存在时回退中文 prompts/system_prompt.md 并提示；都不存在则报错）。
   */
  async openSystemPrompt() {
    const cfg = readConfig();
    const language = cfg.language;
    const promptsRoot = path.join(this.context.extensionPath, 'prompts');
    const zhPrompt = path.join(promptsRoot, 'system_prompt.md');
    const enPrompt = path.join(promptsRoot, 'en', 'system_prompt.md');
    let target = cfg.systemPromptPath;
    let fellBack = false;
    if (!target) {
      if (language === 'en') {
        if (fs.existsSync(enPrompt)) {
          target = enPrompt;
        } else {
          target = zhPrompt;
          fellBack = true;
        }
      } else {
        target = zhPrompt;
      }
    }
    if (!fs.existsSync(target)) {
      vscode.window.showErrorMessage(
        tr(language, `系统提示词文件不存在：${target}`, `System prompt file not found: ${target}`)
      );
      return;
    }
    if (fellBack) {
      const note = tr(
        language,
        '未找到英文系统提示词（prompts/en/system_prompt.md），已改为打开中文版 prompts/system_prompt.md。',
        'English system prompt (prompts/en/system_prompt.md) was not found; opened the Chinese version (prompts/system_prompt.md) instead.'
      );
      logLine(`[提示词] ${note}`);
      this.post({ type: 'log', message: note });
    }
    try {
      const doc = await vscode.workspace.openTextDocument(vscode.Uri.file(target));
      await vscode.window.showTextDocument(doc, { preview: true });
    } catch (err) {
      vscode.window.showErrorMessage(
        tr(
          language,
          `无法打开系统提示词：${err && err.message ? err.message : err}`,
          `Could not open the system prompt: ${err && err.message ? err.message : err}`
        )
      );
    }
  }

  /**
   * 打开提示词文件（v0.9，§21.3）：zh 列 prompts/ 四个内置文件；en 列 prompts/en/ 四个英文文件；
   * 另含 systemPromptPath 自定义项（若设置）与「提示词追加」设置项。QuickPick 文案按当前语言。
   */
  async openPromptFiles() {
    const cfg = readConfig();
    const language = cfg.language;
    const promptRoot = path.join(this.context.extensionPath, 'prompts');
    const base = language === 'en' ? path.join(promptRoot, 'en') : promptRoot;
    const items = [];
    if (cfg.systemPromptPath) {
      items.push({
        label: tr(
          language,
          '$(file) 自定义系统提示词（systemPromptPath）',
          '$(file) Custom system prompt (systemPromptPath)'
        ),
        fsPath: cfg.systemPromptPath,
      });
    }
    const files = [
      {
        file: 'system_prompt.md',
        zh: '$(file) 通用系统提示词（system_prompt.md）',
        en: '$(file) General system prompt (system_prompt.md)',
      },
      {
        file: 'fill_mechanical.md',
        zh: '$(file) 补充机械步骤提示词（fill_mechanical.md）',
        en: '$(file) Fill Mechanical Steps prompt (fill_mechanical.md)',
      },
      {
        file: 'explain_error.md',
        zh: '$(file) 解释 Lean 报错提示词（explain_error.md）',
        en: '$(file) Explain Lean Error prompt (explain_error.md)',
      },
      {
        file: 'mathlib_lookup.md',
        zh: '$(file) 定理名称查询提示词（mathlib_lookup.md）',
        en: '$(file) Look Up Theorems prompt (mathlib_lookup.md)',
      },
    ];
    for (const entry of files) {
      items.push({ label: tr(language, entry.zh, entry.en), fsPath: path.join(base, entry.file) });
    }
    items.push({
      label: tr(
        language,
        '$(settings-gear) 在 VS Code 设置中编辑「提示词追加」',
        '$(settings-gear) Edit "Prompt Append" in VS Code Settings'
      ),
      settings: 'leanProofCoach.promptAppend',
    });
    const picked = await vscode.window.showQuickPick(items, {
      placeHolder: tr(
        language,
        '选择要打开/编辑的提示词（内置文件可直接修改；追加规则在 VS Code 设置中）',
        'Choose a prompt file to open/edit (built-in files can be edited directly; append rules live in VS Code Settings)'
      ),
    });
    if (!picked) return;
    if (picked.settings) {
      await vscode.commands.executeCommand('workbench.action.openSettings', picked.settings);
      return;
    }
    if (!fs.existsSync(picked.fsPath)) {
      vscode.window.showErrorMessage(
        tr(language, `提示词文件不存在：${picked.fsPath}`, `Prompt file not found: ${picked.fsPath}`)
      );
      return;
    }
    try {
      const doc = await vscode.workspace.openTextDocument(vscode.Uri.file(picked.fsPath));
      await vscode.window.showTextDocument(doc, { preview: true });
    } catch (err) {
      vscode.window.showErrorMessage(
        tr(
          language,
          `无法打开提示词：${err && err.message ? err.message : err}`,
          `Could not open the prompt file: ${err && err.message ? err.message : err}`
        )
      );
    }
  }

  async restartBackend() {
    const language = this.currentLanguage();
    logLine('[后端] 手动重启');
    this.backend.reset();
    this.backendVersion = '';
    this._warnedBackendFailure = false;
    this._providersLoaded = false; // 后端代码可能已更新：重启后重新请求平台注册表（§16.2）
    await this.postState();
    try {
      await this.backend.ensureStarted();
      this.backendVersion = this.backend.version || '';
      await this.fetchProviders(true);
      await this.fetchModels();
      await this.postState();
      logLine(`[后端] 已重启${this.backendVersion ? `（v${this.backendVersion}）` : ''}`);
      vscode.window.showInformationMessage(
        tr(
          language,
          `后端已重启${this.backendVersion ? `（v${this.backendVersion}）` : ''}。`,
          `Backend restarted${this.backendVersion ? ` (v${this.backendVersion})` : ''}.`
        )
      );
      this.post({
        type: 'log',
        message: tr(
          language,
          `后端已重启${this.backendVersion ? `（v${this.backendVersion}）` : ''}。`,
          `Backend restarted${this.backendVersion ? ` (v${this.backendVersion})` : ''}.`
        ),
      });
      // 后端重启后 Lean LSP 需要重新启动：强制刷新一次目标状态（§13.6）
      this.refreshGoalsNow();
    } catch (err) {
      await this.postState();
      const detail = formatBackendError(err, language);
      const message = tr(language, `重启后端失败：${detail}`, `Backend restart failed: ${detail}`);
      logLine(`[后端] 重启失败：${message}`);
      this.post({ type: 'log', message });
      vscode.window.showErrorMessage(message);
    }
  }

  showOutput() {
    if (outputChannel) outputChannel.show(true);
  }

  /** 配置变化：推 state；leanEnvPath/autoGoals 变化时刷新目标状态（§13.6）。 */
  handleConfigChange() {
    const cfg = readConfig();
    // v0.9（§21.3）：用户在 VS Code 设置里改 leanProofCoach.language → 只 postState（Webview applyLanguage），
    // 不重建 HTML；菜单/QuickPick/通知等扩展文案每次实时读配置，自动跟随。
    if (cfg.language !== this._lastLanguage) {
      this._lastLanguage = cfg.language;
      logLine(`[语言] 设置中的 language 变为 ${cfg.language}，同步界面语言（不重建 HTML，由 Webview applyLanguage 更新）`);
    }
    // v0.4（§16.4）：用户在 VS Code 设置里直接改 leanProofCoach.provider 时同步切换平台
    if (cfg.provider !== this.provider) {
      const provider = cfg.provider;
      const label = providerDisplayLabel(provider, this.providers, cfg.language);
      this.provider = provider;
      logLine(`[平台] 设置中的 provider 变为 ${provider}（${label}），同步切换平台`);
      Promise.resolve()
        .then(async () => {
          const defaultModel = defaultModelForProvider(provider, this.providers);
          if (defaultModel && cfg.model !== defaultModel) {
            await vscode.workspace
              .getConfiguration('leanProofCoach')
              .update('model', defaultModel, vscode.ConfigurationTarget.Global);
          }
          this.models = modelsForProvider(provider, this.providers);
          await this.fetchModels();
          await this.postState();
          this.post({
            type: 'log',
            message: tr(
              this.currentLanguage(),
              `已按设置切换 API 平台：${label}。`,
              `Switched API platform from settings: ${label}.`
            ),
          });
        })
        .catch((err) => logLine(`[平台] 按设置切换平台失败：${err && err.message ? err.message : err}`));
    }
    // v0.7（§19.3）：用户在 VS Code 设置里填写当前平台的 leanProofCoach.apiKey → 立即写穿到密钥库并清空设置；
    // 清空设置会再次触发配置变化，此时 apiKey 为空（或单飞中）直接返回，不会递归。
    this.consumeApiKeySetting().catch((err) => {
      logLine(`[密钥] 处理设置中的 leanProofCoach.apiKey 失败：${err && err.message ? err.message : err}`);
    });
    this.postState();
    if (cfg.leanEnvPath !== this._lastLeanEnvPath) {
      this._lastLeanEnvPath = cfg.leanEnvPath;
      logLine(`[目标状态] leanEnvPath 变化为「${cfg.leanEnvPath || '自动探测'}」，重新请求目标状态`);
      this.scheduleGoals(false);
    }
    if (cfg.autoGoals && !this._lastAutoGoals) this.scheduleGoals(false); // 重新打开自动刷新
    this._lastAutoGoals = cfg.autoGoals;
  }

  async dispose() {
    this._disposeViewSubscriptions();
    this._goalsSeq += 1; // 让进行中的 goals 响应作废
    if (this._goalsTimer) {
      clearTimeout(this._goalsTimer);
      this._goalsTimer = null;
    }
    if (this._filesTimer) {
      clearTimeout(this._filesTimer);
      this._filesTimer = null;
    }
    this.view = null;
    this.webview = null;
    await this.backend.dispose();
  }
}

// ---------------------------------------------------------------------------
// 开发冒烟钩子（§9.2）：仅当 LEAN_COACH_SELFTEST 指向 JSON 路径时启用
// ---------------------------------------------------------------------------

/**
 * 冒烟测试的目标状态（LSP goals）部分：对 /tmp 下的一份临时 Lean 内容真实请求一次 lsp_goals。
 * 无论成功失败都返回固定形状的 goals 字段，绝不让整个自测卡住或不写结果。
 */
async function runSelfTestGoals(controller) {
  const goals = {
    ok: false,
    checked: false,
    goalsCount: 0,
    rendered: '',
    renderedHasTurnstile: false,
    filePath: SELFTEST_GOALS_FILE,
    line: SELFTEST_GOALS_LINE,
    character: SELFTEST_GOALS_CHARACTER,
    env: '',
    elapsedMs: 0,
    error: '',
  };
  try {
    fs.writeFileSync(SELFTEST_GOALS_FILE, SELFTEST_GOALS_CONTENT, 'utf8');
  } catch (err) {
    goals.error = `写临时 Lean 文件失败：${err && err.message ? err.message : err}`;
    logLine(`[自测] goals：${goals.error}`);
    return goals;
  }
  const cfg = readConfig();
  goals.env = cfg.leanEnvPath || '';
  try {
    logLine(`[自测] 请求 Lean LSP 目标状态（${SELFTEST_GOALS_FILE}:${SELFTEST_GOALS_LINE}:${SELFTEST_GOALS_CHARACTER}）…`);
    const request = await controller.backend.request(
      'lsp_goals',
      {
        file_path: SELFTEST_GOALS_FILE,
        file_uri: url.pathToFileURL(SELFTEST_GOALS_FILE).toString(),
        file_content: SELFTEST_GOALS_CONTENT,
        line: SELFTEST_GOALS_LINE,
        character: SELFTEST_GOALS_CHARACTER,
        lean_env_path: cfg.leanEnvPath,
        timeout_s: 60,
      },
      { timeout: GOALS_REQUEST_TIMEOUT_MS }
    );
    const result = (await request.promise) || {};
    goals.ok = result.ok === true;
    goals.checked = result.checked === true;
    goals.goalsCount = Array.isArray(result.goals) ? result.goals.length : 0;
    goals.rendered = String(result.rendered || '');
    goals.renderedHasTurnstile = goals.rendered.indexOf('⊢') >= 0;
    if (result.file_path) goals.filePath = String(result.file_path);
    if (typeof result.line === 'number') goals.line = result.line;
    if (typeof result.character === 'number') goals.character = result.character;
    if (result.env) {
      goals.env = String(result.env);
      controller.detectedLeanEnv = goals.env;
    }
    if (typeof result.elapsed_ms === 'number') goals.elapsedMs = result.elapsed_ms;
    goals.error = result.error ? String(result.error) : goals.ok ? '' : '未返回目标状态';
    logLine(
      `[自测] goals 完成：ok=${goals.ok} checked=${goals.checked} 条数=${goals.goalsCount} 含⊢=${goals.renderedHasTurnstile} 用时=${goals.elapsedMs}ms`
    );
  } catch (err) {
    goals.error = formatBackendError(err);
    logLine(`[自测] goals 请求失败：${goals.error}`);
  }
  return goals;
}

async function runSelfTest(controller, resultPath) {
  const result = {
    activated: true,
    backend: { ok: false, version: '' },
    webviewReady: false,
    error: null,
  };
  try {
    const info = await controller.backend.healthPing();
    result.backend = { ok: !!(info && info.ok), version: (info && info.version) || '' };
    controller.backendVersion = result.backend.version;
  } catch (err) {
    result.error = formatBackendError(err);
    logLine(`[自测] 后端 ping 失败：${result.error}`);
  }
  try {
    // 刚激活时工作台可能还没准备好聚焦视图：重试几轮，最多等 20 秒
    const deadline = Date.now() + 20000;
    let lastError = '';
    while (Date.now() < deadline) {
      try {
        await vscode.commands.executeCommand('leanProofCoach.openChat');
      } catch (err) {
        lastError = err && err.message ? err.message : String(err);
        logLine(`[自测] openChat 失败（将重试）：${lastError}`);
      }
      const remaining = Math.max(1000, deadline - Date.now());
      if (await controller.waitForViewReady(Math.min(4000, remaining))) {
        result.webviewReady = true;
        break;
      }
      await new Promise((resolve) => setTimeout(resolve, 500));
    }
    if (!result.webviewReady) {
      const message = lastError || '等待 webview ready 超时';
      result.error = result.error ? `${result.error}；打开面板失败：${message}` : `打开面板失败：${message}`;
      logLine(`[自测] webview 未就绪：${message}`);
    }
  } catch (err) {
    const message = err && err.message ? err.message : String(err);
    result.error = result.error ? `${result.error}；打开面板失败：${message}` : `打开面板失败：${message}`;
    logLine(`[自测] 打开面板失败：${message}`);
  }
  // v0.4（§16.5）：把当前 API 平台/模型/Base URL 写进自测结果，便于真实 VS Code 冒烟核对。
  // 仅记录信息，任何异常都只进 provider.error，不影响 goals 流程与结果写入。
  try {
    await controller.ensureLegacyKeyMigrated();
    const cfg = readConfig();
    const requiresKey = providerRequiresKey(controller.provider, controller.providers);
    result.provider = {
      id: controller.provider,
      label: providerLabel(controller.provider, controller.providers),
      providers: controller.providers.map((item) => item.id),
      providersLoaded: controller._providersLoaded === true,
      model: cfg.model,
      baseUrl: cfg.baseUrl,
      // v0.6（§18.2）：Codex（ChatGPT 订阅）无需 API Key，不读取/不要求 Key
      requiresKey,
      hasKey: requiresKey ? !!(await controller.providerApiKey(controller.provider)) : false,
      codexPath: cfg.codexPath,
    };
  } catch (err) {
    result.provider = { id: '', error: err && err.message ? err.message : String(err) };
    logLine(`[自测] 记录 API 平台信息失败（已忽略）：${result.provider.error}`);
  }
  // v0.2：webviewReady 之后真实请求一次 LSP goals，把结果写进自测 JSON。
  // 用 try/catch 包住：goals 失败/超时只体现在 goals.error，不能阻止写结果与退出。
  try {
    result.goals = await runSelfTestGoals(controller);
  } catch (err) {
    result.goals = {
      ok: false,
      checked: false,
      goalsCount: 0,
      rendered: '',
      renderedHasTurnstile: false,
      filePath: SELFTEST_GOALS_FILE,
      line: SELFTEST_GOALS_LINE,
      character: SELFTEST_GOALS_CHARACTER,
      env: readConfig().leanEnvPath || '',
      elapsedMs: 0,
      error: `自测 goals 未捕获异常：${err && err.message ? err.message : err}`,
    };
    logLine(`[自测] goals 未捕获异常：${result.goals.error}`);
  }
  try {
    fs.writeFileSync(resultPath, `${JSON.stringify(result, null, 2)}\n`, 'utf8');
    logLine(`[自测] 结果已写入 ${resultPath}`);
  } catch (err) {
    logLine(`[自测] 写结果失败：${err && err.message ? err.message : err}`);
  }
  try {
    await vscode.commands.executeCommand('workbench.action.quit');
  } catch (err) {
    /* 非 UI 环境没有该命令：直接退出进程，避免冒烟测试卡住 */
    setTimeout(() => process.exit(0), 50);
  }
}

// ---------------------------------------------------------------------------
// activate / deactivate
// ---------------------------------------------------------------------------

function activate(context) {
  // 防御：若上一次激活的扩展级订阅尚未释放（例如测试中连续 activate），先释放避免重复监听
  disposeActiveEventDisposables();
  outputChannel = vscode.window.createOutputChannel(OUTPUT_NAME);
  outputChannel.appendLine(
    `${OUTPUT_NAME} v${(context.extension && context.extension.packageJSON && context.extension.packageJSON.version) || EXTENSION_VERSION} 已激活`
  );
  logLine(`扩展目录：${context.extensionPath}`);

  const extensionPath = context.extensionPath;
  const projectRoot = extensionPath; // 扩展根目录即 Python 的 project root（§2）
  const backend = new BackendClient(extensionPath, projectRoot);
  const diagnostics = vscode.languages.createDiagnosticCollection('Lean 证明助手');
  if (diagnostics) context.subscriptions.push(diagnostics);
  const controller = new LeanCoachController(context, backend, diagnostics);
  activeController = controller;

  // v0.4（§16.4）：激活时把旧单一 API Key（leanProofCoach.apiKey）迁移到 leanProofCoach.apiKey.deepseek。
  // 单飞/幂等，失败只记日志，不阻塞激活；postState / chat / models 读取 Key 前也会 await 同一个 Promise。
  controller.ensureLegacyKeyMigrated().catch((err) => {
    logLine(`[密钥] 激活时迁移旧 API Key 失败（已忽略）：${err && err.message ? err.message : err}`);
  });
  // v0.7（§19.3）：启动时若用户已在 settings.json 预填 leanProofCoach.apiKey，立即消费（写入密钥库 + 清空设置）。
  // 后端尚未启动时跳过 fetchModels，保持“激活不 spawn 后端”的懒启动；打开面板 / ready 后会按新 Key 重新拉模型。
  controller.consumeApiKeySetting({ skipModelsIfBackendNotReady: true }).catch((err) => {
    logLine(`[密钥] 激活时消费 leanProofCoach.apiKey 失败（已忽略）：${err && err.message ? err.message : err}`);
  });

  // Webview 视图
  // 说明：WebviewView 没有 retainContextWhenHidden；侧边栏切走可能销毁 webview，
  // 因此聊天历史保存在扩展内存（controller.history），webview 用 setState 恢复消息列表。
  const providerDisposable = vscode.window.registerWebviewViewProvider(VIEW_ID, controller);
  if (providerDisposable) context.subscriptions.push(providerDisposable);

  // 命令
  const register = (id, handler) => {
    const disposable = vscode.commands.registerCommand(id, (...args) => {
      try {
        return Promise.resolve(handler(...args)).catch((err) => {
          const message = err && err.message ? err.message : String(err);
          logLine(`[命令] ${id} 失败：${message}`);
          vscode.window.showErrorMessage(
            tr(readConfig().language, `执行失败：${message}`, `Command failed: ${message}`)
          );
        });
      } catch (err) {
        const message = err && err.message ? err.message : String(err);
        logLine(`[命令] ${id} 失败：${message}`);
        vscode.window.showErrorMessage(
          tr(readConfig().language, `执行失败：${message}`, `Command failed: ${message}`)
        );
        return undefined;
      }
    });
    if (disposable) context.subscriptions.push(disposable);
  };

  register('leanProofCoach.openChat', async () => {
    await controller.openChatPanel();
  });
  // v0.3（§15.5）：功能命令（fill_mechanical / explain_error）；v0.8 起增加 mathlib_lookup 命令
  register('leanProofCoach.fillDirtyWork', async () => controller.sendCommandChat('fill_mechanical'));
  register('leanProofCoach.fixErrors', async () => controller.sendCommandChat('explain_error'));
  // v0.8（§20.3）：第三模式「定理名称查询」命令（InputBox → startChat mode=mathlib_lookup）；命令总数 19
  register('leanProofCoach.lookupTheorem', async () => controller.lookupTheorem());
  register('leanProofCoach.checkFile', async () => controller.checkCurrentFile());
  register('leanProofCoach.setApiKey', async () => controller.promptApiKey());
  // v0.5（§17.2）：Webview 不再有 Key/BaseURL 输入，设置能力收敛到命令 + VS Code 设置页
  register('leanProofCoach.clearApiKey', async () => controller.clearApiKey());
  register('leanProofCoach.openSettings', async () => controller.openSettings());
  // v0.4（§16.4）：新增「选择 API 平台」命令
  register('leanProofCoach.selectProvider', async () => controller.promptProvider());
  register('leanProofCoach.selectModel', async () => controller.promptModel());
  // v0.6（§18.2）：Codex（ChatGPT 订阅）登录 / 登录状态；v0.8 起命令总数 19
  register('leanProofCoach.codexLogin', async () => controller.codexLogin());
  register('leanProofCoach.codexStatus', async () => controller.codexStatus());
  register('leanProofCoach.openSystemPrompt', async () => controller.openSystemPrompt());
  register('leanProofCoach.openPromptFiles', async () => controller.openPromptFiles());
  register('leanProofCoach.newSession', async () => controller.newSession());
  register('leanProofCoach.restartBackend', async () => controller.restartBackend());
  register('leanProofCoach.showOutput', async () => controller.showOutput());
  // v0.2（§13.7 / §13.6）：选择上下文文件、刷新目标状态
  register('leanProofCoach.selectContextFile', async () => controller.promptContextFile());
  register('leanProofCoach.refreshGoals', async () => {
    // 面板没打开时先尝试打开，再强制刷新（命令面板触发也能看到结果）
    if (!controller.webview) await controller.openChatPanel();
    controller.refreshGoalsNow();
  });

  // ---- v0.2（§13.8）打开 Lean 文件时自动聚焦左侧聊天面板（每窗口仅一次）----
  /** 满足条件时延迟 ~150ms 自动打开聊天面板；失败静默记日志。 */
  const maybeAutoOpenWithLeanFile = () => {
    try {
      if (controller._autoOpenedOnce) return;
      if (!readConfig().autoOpenWithLeanFile) return;
      const editor = vscode.window.activeTextEditor;
      if (!editor || !editor.document || !isLeanDocument(editor.document)) return;
      controller._autoOpenedOnce = true; // 先置位，避免连续事件重复安排
      logLine(
        `[自动打开] 检测到 Lean 文件 ${path.basename(docFileName(editor.document) || '')}，将自动聚焦聊天面板（本窗口仅一次）`
      );
      const timer = setTimeout(() => {
        Promise.resolve()
          .then(() => controller.openChatPanel())
          .catch((err) => logLine(`[自动打开] 打开聊天面板失败（已忽略）：${err && err.message ? err.message : err}`));
      }, AUTO_OPEN_DELAY_MS);
      if (timer.unref) timer.unref();
    } catch (err) {
      logLine(`[自动打开] 异常（已忽略）：${err && err.message ? err.message : err}`);
    }
  };

  // 编辑器上下文推送（防抖）：选区变化
  const scheduleContext = debounce(() => controller.postContext(), 300);

  // 活动编辑器切换（§13.6 / §13.7 / §13.8）
  context.subscriptions.push(
    subscribe(
      (listener) => vscode.window.onDidChangeActiveTextEditor && vscode.window.onDidChangeActiveTextEditor(listener),
      (editor) => {
        controller.recordCursor(editor || (vscode.window ? vscode.window.activeTextEditor : null));
        maybeAutoOpenWithLeanFile();
        controller.handleActiveEditorChange();
      }
    )
  );

  // 选区/光标变化（§13.6）
  context.subscriptions.push(
    subscribe(
      (listener) => vscode.window.onDidChangeTextEditorSelection && vscode.window.onDidChangeTextEditorSelection(listener),
      (event) => {
        const editor = event && event.textEditor ? event.textEditor : vscode.window.activeTextEditor;
        controller.recordCursor(editor);
        scheduleContext();
        controller.scheduleGoals(false);
      }
    )
  );

  // v0.7（§19.2）：诊断变化 → 300ms 防抖后 postContext（携带 diagnostics，驱动诊断卡片）。
  // 只在当前上下文目标是 Lean 文档且变化的 URI 命中它时触发，避免无关文件的诊断风暴；
  // 异常只记日志，绝不影响编辑器事件循环；dispose 交给 context.subscriptions（已通过 subscribe 包装）。
  const diagnosticsDisposable = subscribe(
    (listener) => vscode.languages.onDidChangeDiagnostics && vscode.languages.onDidChangeDiagnostics(listener),
    (event) => {
      try {
        if (!controller.isDiagnosticsRelevant(event)) return;
        scheduleContext();
      } catch (err) {
        logLine(`[诊断] 诊断变化处理异常（已忽略）：${err && err.message ? err.message : err}`);
      }
    }
  );
  context.subscriptions.push(diagnosticsDisposable);
  activeEventDisposables.push(diagnosticsDisposable); // deactivate 兜底释放（mock / 非标准宿主）

  // 文档打开（§13.7 / §13.8）
  context.subscriptions.push(
    subscribe(
      (listener) => vscode.workspace.onDidOpenTextDocument && vscode.workspace.onDidOpenTextDocument(listener),
      (doc) => {
        if (!doc || !isLeanDocument(doc)) return;
        controller.validateSelectedContext();
        maybeAutoOpenWithLeanFile();
        controller.handleLeanDocumentsChanged();
      }
    )
  );

  // 文档关闭（§13.7：选中的上下文文件关闭后回退为跟随活动编辑器）
  context.subscriptions.push(
    subscribe(
      (listener) => vscode.workspace.onDidCloseTextDocument && vscode.workspace.onDidCloseTextDocument(listener),
      (doc) => {
        if (!doc) return;
        const uri = uriString(doc);
        controller.lastCursors.delete(uri);
        controller.goalsCache.delete(uri);
        if (isLeanDocument(doc)) controller.handleLeanDocumentsChanged();
      }
    )
  );

  // 文档内容变化（§13.6：目标文档内容变化时失效缓存并刷新）
  context.subscriptions.push(
    subscribe(
      (listener) => vscode.workspace.onDidChangeTextDocument && vscode.workspace.onDidChangeTextDocument(listener),
      (event) => {
        if (event && event.document) controller.handleDocumentChange(event.document);
      }
    )
  );

  // 文档保存（files 消息里的 dirty 状态变化）
  context.subscriptions.push(
    subscribe(
      (listener) => vscode.workspace.onDidSaveTextDocument && vscode.workspace.onDidSaveTextDocument(listener),
      (doc) => {
        if (doc && isLeanDocument(doc)) controller.scheduleFilesPush(0);
      }
    )
  );

  // 配置变化（含 leanEnvPath / autoGoals）
  context.subscriptions.push(
    subscribe((listener) =>
      vscode.workspace.onDidChangeConfiguration((event) => {
        if (event && typeof event.affectsConfiguration === 'function') {
          if (event.affectsConfiguration('leanProofCoach')) listener();
        } else {
          listener();
        }
      })
    , () => controller.handleConfigChange())
  );

  // 激活时窗口里可能已经打开了 Lean 文件：启动时也尝试一次自动打开并记录光标
  try {
    controller.recordCursor(vscode.window.activeTextEditor);
  } catch (err) {
    /* 忽略 */
  }
  maybeAutoOpenWithLeanFile();

  // 开发冒烟钩子：激活后 spawn+ping → openChat → 等 ready → 写 JSON → quit
  const selftestPath = process.env.LEAN_COACH_SELFTEST;
  if (selftestPath) {
    logLine(`[自测] 检测到 LEAN_COACH_SELFTEST=${selftestPath}，启动冒烟流程`);
    setTimeout(() => {
      runSelfTest(controller, selftestPath).catch((err) => {
        logLine(`[自测] 未捕获异常：${err && err.stack ? err.stack : err}`);
        try {
          fs.writeFileSync(
            selftestPath,
            `${JSON.stringify(
              {
                activated: true,
                backend: { ok: false, version: '' },
                webviewReady: false,
                error: `自测未捕获异常：${err && err.message ? err.message : err}`,
              },
              null,
              2
            )}\n`,
            'utf8'
          );
        } catch (e) {
          /* 忽略 */
        }
        try {
          vscode.commands.executeCommand('workbench.action.quit');
        } catch (e) {
          process.exit(0);
        }
      });
    }, 0);
  }

  logLine('[激活] 命令与视图已注册（后端懒启动，打开面板或首次请求时才 spawn）');
}

async function deactivate() {
  disposeActiveEventDisposables();
  const controller = activeController;
  activeController = null;
  if (controller) {
    try {
      await controller.dispose();
    } catch (err) {
      logLine(`[停用] 清理失败：${err && err.message ? err.message : err}`);
    }
  }
  if (outputChannel) {
    try {
      outputChannel.dispose();
    } catch (err) {
      /* 忽略 */
    }
    outputChannel = null;
  }
}

module.exports = { activate, deactivate };
// 便于 /tmp 下的 Node 冒烟测试直接调用内部工具（正常加载扩展不受影响）
module.exports._internals = {
  BackendClient,
  LeanCoachController,
  buildEditorContext,
  buildEditorSummary,
  buildIndentedText,
  makeKeyPreview,
  formatBackendError,
  readConfig,
  clampNumber,
  // ---- v0.6（§18）版本 / 自动上下文 / Codex 订阅 ----
  EXTENSION_VERSION,
  CODEX_BUILTIN_PATH,
  CODEX_LOGIN_STATUS_TIMEOUT_MS,
  expandHomePath,
  isExecutableFile,
  resolveCodexCliPath,
  runCodexLoginStatus,
  interpretCodexLoginStatus,
  buildCodexCliMissingMessage,
  providerRequiresKey,
  // ---- v0.4（§16）多平台：平台注册表 / 分平台 Key / models 请求 helper ----
  DEFAULT_PROVIDER,
  LEGACY_SECRET_KEY,
  SECRET_KEY_PREFIX,
  PROVIDER_FALLBACKS,
  DEFAULT_MODELS,
  normalizeProviderId,
  secretKeyFor,
  findProvider,
  toModelOptions,
  modelsForProvider,
  defaultModelForProvider,
  providerDefaultBaseUrl,
  providerLabel,
  PROVIDER_LABEL_EN,
  providerDisplayLabel,
  sanitizeBaseUrl,
  mapProviderFromBackend,
  normalizeProviderEntry,
  normalizeProviderList,
  // ---- v0.3（§15）/ v0.8（§20.3）模式与旧 mode 回退 ----
  MODE_IDS,
  MODE_LABELS,
  DEFAULT_MODE,
  LEGACY_MODE_MAP,
  normalizeMode,
  COMMAND_PROMPTS,
  // ---- v0.9（§21）语言 / 本地化 / 单条诊断 ----
  SUPPORTED_LANGUAGES,
  DEFAULT_LANGUAGE,
  normalizeLanguage,
  tr,
  MODE_LABELS_I18N,
  modeLabelsFor,
  moreMenuLabel,
  moreMenuLabels,
  COMMAND_PROMPTS_EN,
  commandPrompt,
  normalizeDiagnostic,
  STRATEGY_LABELS_EN,
  strategyLabelsFor,
  // ---- v0.7（§19）⋯ 菜单 / runCommand 白名单 ----
  MORE_MENU_GROUPS,
  MORE_MENU_COMMANDS,
  WEBVIEW_COMMAND_ALLOWLIST,
  // ---- v0.2（§13）纯函数，便于 mock 单测 ----
  computeMinimalEdits,
  diffLineUnits,
  splitLineUnits,
  lineUnitOffsets,
  lineSimilarity,
  detectEditStrategy,
  parseTopLevelDeclarations,
  findDeclarationReplacement,
  trimBlankLines,
  positionAtOffset,
  offsetOfPosition,
  countTextLines,
  isLeanDocument,
  docFileName,
  uriString,
  findOpenDocByUri,
  leanDocumentsFromWorkspace,
  resolveContextTarget,
  goalsFromCache,
  STRATEGY_LABELS,
  // ---- v0.2.1 修复（applyEdit 安全阀 / 应用后自动校验）纯函数，便于 mock 单测 ----
  validateEditPlan,
  trimTrailingDeclarationHeader,
  lineIndexAtOffset,
  percentText,
  buildFixAfterApplyPrompt,
  detectTruncatedCode,
  FULL_FILE_MIN_SIMILARITY,
  FULL_FILE_MAX_DELETE_RATIO,
  DECLARATION_STRONG_CONFIRM_RATIO,
};
