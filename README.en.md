# Lean Proof Assistant

A VS Code assistant for **Lean 4 + Mathlib**: fill mechanical steps, explain Lean errors (optionally one selected error), and look up Mathlib theorem names from natural-language descriptions. UI and prompts available in **English / 简体中文**; supports OpenAI-compatible providers, Anthropic, and Codex (ChatGPT subscription).

[简体中文](README.md) · [Download & install](#download--install) · [Quick start](#quick-start) · [Features](#features) · [Changelog](CHANGELOG.md) · [License](#license)

![English UI](docs/ui-mockups/real-v0.9-en.png)

*Real Webview template rendered in Chrome with a warm preview theme (not the actual VS Code theme).*

---

## Download & install

**Download (recommended):** [GitHub Releases · latest](https://github.com/loading-R/lean-proof-assistant/releases/latest) → **`lean-proof-coach-0.9.0.vsix`** (about 0.32 MB).

Install:

1. **Command line** (`code` must be on PATH):
   ```bash
   code --install-extension lean-proof-coach-0.9.0.vsix
   ```
2. **VS Code UI**: Extensions view → top-right `…` → **Install from VSIX…** → pick the `.vsix` → **Reload Window**.

Requirements:

- VS Code ≥ 1.85 (macOS / Windows / Linux), Python ≥ 3.9 (backend uses the standard library only — no pip install), and a Lean 4 + Mathlib project (e.g. `~/mathematics_in_lean`, or set `leanProofCoach.leanEnvPath`).
- An API key for one supported provider, **or** a ChatGPT login in a local Codex CLI (see [Codex subscription](#codex-subscription-no-api-key)).

Build from source: `python3 scripts/package_vsix.py` (pure Python; no npm; builds and smoke-installs the VSIX).

## Quick start

1. **Open your Lean project** in VS Code. When you open a `.lean` file, the **Lean Proof Assistant** view opens on the left automatically (once per window).
2. **Configure API** — `Ctrl/Cmd + ,`, search `leanProofCoach`, then set `provider`, `model`, `baseUrl` (empty = provider default), and **`apiKey`** for the current provider. Saving `apiKey` moves it into VS Code SecretStorage and clears the setting immediately (no long-lived plaintext); you can also run the command **Set API Key**. Prefer no API key? Use **Codex (ChatGPT subscription)** — see below.
3. **Pick a mode and ask** — below the input box choose **Fill Mechanical Steps / Explain Lean Error / Look Up Theorems**; `Enter` sends, `Shift+Enter` adds a newline.
4. **Apply edits** — click **Apply edit** on a Lean code block; confirm the minimal diff; the file is checked with local Lean afterwards and you can ask the assistant to fix failures.
5. **Explain one specific error** — open a file with Lean errors; the diagnostic card appears above the input. With multiple errors, use the card's dropdown to select **one**, then click **Explain** — the mode switches to Explain Lean Error and only the selected diagnostic is sent to the model.
6. **Switch language** — Header **⋯ → `中文 / English`** (or setting `leanProofCoach.language`); UI, menus, dialogs, prompts and replies switch language.
7. **Verify theorem names** — when unsure of a Mathlib name, the assistant emits a `mathlib-query` block and verifies it against local `#check` + Loogle before writing code/conclusions. You can also ask directly in **Look Up Theorems** mode.

## Features

### Fill Mechanical Steps (`fill_mechanical`)

- Fills only **mechanical** `sorry` holes directly; non-mechanical holes keep `sorry` + a `-- TODO:` and an explanation.
- Mechanical criteria (prompt + deterministic backend checks): ≤ **3 compilation attempts**; ≤ **10 lines** added/replaced per hole; difficulty/depth. A hole over 10 lines reverts that declaration; failing 3 attempts reverts the whole file to the original.
- Uncertain Mathlib names are verified first; when compilation reports unknown identifiers, the backend attaches lookup suggestions to the next repair prompt (still within the 3-attempt / 10-line rules).

### Explain Lean Error (`explain_error`)

- Diagnostic card above the input (errors only; warnings do not appear). Multiple errors: choose one; **Explain** sends only that diagnostic.
- Output: error classification → root cause (missing condition, order/direction, type/quantifier/scope) → suggested fix; remaining proof obligations written as `have ... := by sorry`; avoids handing you a complete proof for the reported error; does not require compilation (no Lean check is run in this mode).
- Clicking Explain switches the mode to Explain Lean Error so the mode selector, message header and actual prompt always match.

### Look Up Theorems (`mathlib_lookup`)

Describe a mathematical fact in natural language (or use the 4th empty-state example / **⋯ → Look Up Theorem Names…**). Candidates (3–6, max 8) include: **theorem name**, **statement** (exact local `#check` type), **module**, **why it matches**, and **verification status** (locally verified / Loogle hit only). No compilation, no file edits, no fabricated names.

### Mathlib name verification

- **Local `#check`** (authoritative for this machine): batch `#check @name` via `lake env lean --json`, cached; types come from the local Mathlib.
- **Loogle** (`https://loogle.lean-lang.org/json?q=...`): name fragments, type patterns, quoted keywords; timeout ~12 s; graceful fallback (set `LEAN_COACH_LOOGLE_URL` for a mirror).
- All three modes can emit a `mathlib-query` block (max 2 rounds; hidden from stream/final answer; does not consume compile attempts):
  ````markdown
  ```mathlib-query
  {"names": ["Even.add"], "queries": ["Even.add", "Even _ → Even _ → Even (_ + _)"]}
  ```
  ````
  Results are appended as verification results; only locally verified or non-rejected Loogle candidates may be used; otherwise `sorry` + TODO or an explicit "not found".
- Loogle is a public service: query text (theorem names/type keywords) is sent to it — do not include sensitive content.

### Context & goals

- No context toggle: context is automatic. With a **selection**, only the selected text is sent (plus its line range; diagnostics filtered to the selection); the full file stays local for Lean checks/apply and never enters the prompt. Without a selection, the whole file is sent.
- Lean diagnostics and goal state (Lean LSP `$/lean/plainGoal`) are included; composer chips open a floating context/goals panel (context file, refresh/auto-refresh goals, retry).

### Codex subscription (no API key)

- Uses a local **Codex CLI** with your ChatGPT login (subscription quota), no API key or base URL:
  1. Run **Sign in to Codex (Subscription)** (runs `codex login` in the terminal) → complete ChatGPT login; confirm with **Check Codex Sign-in Status**.
  2. Select **Codex (ChatGPT Subscription)** in the composer's provider dropdown; keep the default model (or set a Codex model id in settings).
- CLI path: `leanProofCoach.codexPath` → `CODEX_CLI_PATH` → bundled ChatGPT.app CLI → `codex` on PATH. Runs read-only and strips `OPENAI_API_KEY`/`CODEX_API_KEY`/`OPENAI_BASE_URL`. Not signed in → fast, friendly error. Real logged-in Codex chat needs your own ChatGPT login.

## How it compares with built-in GitHub Copilot

Built-in GitHub Copilot is an excellent **general-purpose coding assistant** (agent mode, MCP, custom agents, BYOK/multiple models, and evolving quickly). This extension is not a replacement: it turns the **Lean 4 + Mathlib proof workflow** into the default experience. Copilot can also do these things by reading files, running a terminal, and using custom instructions — but you have to wire them yourself; this plugin ships them as an out-of-the-box, deterministic loop:

| Area | Built-in GitHub Copilot (general default workflow) | This extension (Lean 4 + Mathlib focused) |
| --- | --- | --- |
| Theorem-name reliability | Relies on model memory + reading source/terminal; Mathlib names are easily guessed wrong (a common Lean-community report) unless you prompt it to verify | **Verify before compiling**: a `mathlib-query` tool loop (local Lean `#check` + Loogle) checks names/types/modules; fill attaches verification suggestions to the next repair prompt on unknown names; a dedicated **Look Up Theorems** mode returns real types with verification status |
| Mechanical completion | General agent may rewrite/complete proofs; no hard "mechanical vs non-mechanical" policy | **Deterministic guardrails**: 3 compile attempts, ≤10 lines per hole, revert that declaration if over; revert the whole file after 3 failures; non-mechanical holes keep `sorry` + TODO — no broken code handed back |
| Error explanation | General chat; may explain all errors at once or hand over a full fix | **Diagnostic card + select one error**: only the selected diagnostic is sent; mode auto-switches to Explain Lean Error (UI == prompt); structured classification → root cause → fix, `have ... := by sorry` left blank, avoids giving the complete proof at the error; no compilation required |
| Lean context | General editor context | Automatic **Lean LSP goal state** and diagnostics (selection-filtered); with a selection only the selected text is sent, while the full file stays local for Lean checks and never enters the prompt |
| Applying edits | Direct edits/patches; quality depends on the model | Minimal-diff strategies (full-file/declaration/selection/insert) + similarity/deletion/truncation safety gates + post-apply Lean check + auto-fix loop; avoids silent whole-file overwrite by truncated output |
| Auditability & customization | Closed source; extensible via instructions/skills/MCP | **Open source** (extension + local Python backend + prompts); 8 prompt files (zh/en) directly editable plus `promptAppend` settings; mechanical rules, 10-line threshold and 3-attempt cap are deterministic and auditable/local |
| Billing & providers | Copilot subscription or BYOK/local models | Your own keys (OpenAI-compatible / Anthropic / custom base URL) or a **Codex subscription**; per-provider keys in local SecretStorage; no Copilot subscription required |

**When to still use built-in Copilot**: general coding, multi-file refactors, terminals/scaffolding, PR review, non-Lean tasks, and complex engineering with MCP/custom agents. This extension focuses on Lean proving; they can coexist. The comparison is about default workflows, not about denying Copilot's extensibility; if you have already configured Copilot instructions/tools for Lean, use whichever fits your workflow.

## Configuration

All settings live in VS Code settings (`leanProofCoach`) or the Header ⋯ menu / Command Palette. API section: `provider → model → baseUrl → apiKey`.

| Provider | Protocol | Default Base URL | Key |
| --- | --- | --- | --- |
| `deepseek` (default) | OpenAI-compatible | `https://api.deepseek.com` | required |
| `openai` | OpenAI-compatible | `https://api.openai.com/v1` | required |
| `anthropic` | Anthropic Messages | `https://api.anthropic.com` | required |
| `gemini` | OpenAI-compatible | `https://generativelanguage.googleapis.com/v1beta/openai` | required |
| `custom` | OpenAI-compatible | required | optional |
| `codex` | local Codex CLI (ChatGPT subscription) | none | not required |

- **Models**: use the model dropdown below the input (↻ refreshes via the provider's `/models`; falls back to built-in presets), or set `model` manually (must match the provider; Codex uses `default` or a Codex model id).
- **API keys**: stored per provider in VS Code SecretStorage. The `apiKey` setting is a write-through field: it is saved to SecretStorage and cleared from settings immediately. For a brief moment it may appear in `settings.json`; if Settings Sync matters, use the **Set API Key** command instead. Without a key, the backend falls back to environment variables / `.env` (`DEEPSEEK_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`/`GOOGLE_API_KEY`, `LEAN_COACH_API_KEY`); see `.env.example`.
- **Lean environment**: auto-detects `leanEnvPath` → `LEAN_COACH_ENV` → `~/mathematics_in_lean` → elan; set `leanProofCoach.leanEnvPath` for other lake projects. Python via `leanProofCoach.pythonPath`.
- **Language**: `leanProofCoach.language` (`zh-CN` default / `en`) or ⋯ menu. English UI/menus/dialogs, English prompts (`prompts/en/`), English backend status/lookup messages and English replies. VS Code Command Palette titles/settings descriptions follow the extension manifest (Chinese currently); OutputChannel logs stay Chinese; already-rendered message bodies are not rewritten; English replies are prompt-enforced (verified with real lookups).
- **Prompts**: Chinese in `prompts/`, English in `prompts/en/` (general + 3 modes each). `promptAppend.general/fillMechanical/explainError` append after the built-in rules; `systemPromptPath` fully replaces the general prompt. Open them from ⋯ → Open System Prompt / Open Prompt Files. See [docs/PROMPT_DESIGN.md](docs/PROMPT_DESIGN.md).
- **Commands (19)**: Header ⋯ menu contains 12 (Look Up Theorem Names…, Set/Clear API Key, Codex sign-in/status, Open Settings, Open System Prompt, Open Prompt Files, Select Context File, Check Current File, Restart Backend, View Backend Log); Command Palette also has Open Chat, Fill Mechanical Steps, Explain Lean Error, Select API Provider, Select Model, New Session, Refresh Goals.

## Security & limitations

- API keys are stored in SecretStorage; never logged; `apiKey` is cleared after transfer; no `.env`, keys, VSIX or `demo/output` are committed to the repository. Real keys exist only in the local `.env`; `sk-...` strings in tests are fake.
- Loogle queries (theorem names/type keywords) are sent to a public service; do not include sensitive content.
- Mechanical 10-line rule is a per-hole line-diff heuristic; the 3-attempt cap is deliberate — complex holes stay `sorry`.
- "Avoid giving the complete proof at the error" is a prompt-level soft constraint; verify with real Lean/`#check`.
- Mathlib verification depends on Loogle (network; mirror via `LEAN_COACH_LOOGLE_URL`) and local `#check` (~seconds per batch, cached); local vs Loogle versions may differ (local wins; unverified candidates are labelled). Tool rounds may add 1–2 model calls.
- Diagnostic card lists errors only; selecting one filters diagnostics only when triggered from the card; manual/right-click explain still passes all diagnostics (prompt focuses on the most relevant one).
- Codex: requires local CLI + ChatGPT login; logged-in real chat is not validated on the dev machine (unlogged fast-fail, JSONL/cancel/errors are tested); output may arrive as one final chunk; model/quota depend on your plan.
- English coverage: Webview/menus/dialogs/prompts/backend user messages; Command Palette titles/settings descriptions, OutputChannel logs, some wrapped LLM errors/raw Lean diagnostics remain Chinese or original; historical message bodies are not rewritten; missing `prompts/en/` files fall back to Chinese.
- `.vsix` is unsigned; first install may show an unknown-publisher warning.

## Verification & development

Latest **v0.9.0** check (2026-12-28; macOS arm64, VS Code 1.150, Python 3.9.6, Lean 4.30 + Mathlib):

- Backend **615** tests, static **42**, protocol **23** (5 live tests skipped by default); live API **5/5** (fill / explain / lookup zh / lookup en / cancel).
- Extension mock **26/26**; Webview real-template Chrome CDP **19/19 × 360/280** viewports plus English-template/old-template/sparse/old-state cases; no horizontal overflow at 280–500 px.
- Real VS Code smoke: extension/backend `0.9.0`, Webview, 6 providers, 1 LSP goal (~5.4 s).
- Package: **36 files / 0.32 MB**, isolated install verified; the Release asset is this VSIX.
- Real API checks: Chinese/English theorem lookup returns `Even.add` with the real local type/module; fill verifies names before compiling; explain skips Lean checks; cancel/truncation/rollback paths covered.

Reproduce locally:

```bash
python3 scripts/setup_check.py --live
python3 -m unittest discover -s python/tests -q
python3 -m unittest tests.test_protocol -q
LEAN_COACH_LIVE=1 python3 -m unittest tests.test_protocol.TestLiveChat -q
python3 -m unittest tests.test_static -q
python3 demo/demo_headless.py
python3 scripts/package_vsix.py
python3 scripts/smoke_vscode.py
```

Docs: [CHANGELOG.md](CHANGELOG.md) · [docs/PROMPT_DESIGN.md](docs/PROMPT_DESIGN.md) · [docs/PROTOCOL.md](docs/PROTOCOL.md) · [docs/ui-mockups/](docs/ui-mockups/) (design archive). Source: `extension.js` + `media/` (extension/Webview), `python/` (stdlib backend), `prompts/`, `tests/`, `scripts/`, `demo/`, `docs/`.

## License

This project is licensed under the **Apache License 2.0** (see [LICENSE](LICENSE) and [NOTICE](NOTICE)); Copyright 2026 loading-R.

You may use, modify, and distribute it (including commercially), provided you keep the copyright and license notices; see [LICENSE](LICENSE) for the full terms.

## Version

**v0.9.0** (current): consistent diagnostic-explain mode, selectable single-error explanation (only the selected diagnostic sent), 简体中文 / English language switch, English prompts/backend messages, Mathlib verification + theorem name lookup mode. Full history: [CHANGELOG.md](CHANGELOG.md).

Issues and suggestions are welcome on GitHub.
