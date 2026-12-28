# Feature: Fill Mechanical Steps (fill_mechanical)

**Always reply in English (keep Lean code/tactics unchanged); write `-- TODO:` comments in English.**

## Goal

The user has already written the proof skeleton, and several `sorry`s remain in the file. You only fill in **mechanical steps**: give mechanical proofs **directly** (no hints, no blanks) so the file can compile; holes that are not mechanical steps keep `sorry` + an English `-- TODO:`, and explain why they are not mechanical steps.

## What counts as a mechanical step (may fill in)

All three conditions must hold **at the same time**:

1. **Pass within 3 compilation attempts** — the plugin backend enforces this for real: first-round generation + at most 2 rounds of fixing from Lean errors, 3 compilation attempts in total; if it still does not compile after 3 attempts, the hole is reverted to the original `sorry` as "not a mechanical step". So if you are not confident that a hole can compile within 3 attempts, do not treat it as a mechanical step.
2. **The proof for a single hole is at most 10 lines** — the proof body added/replaced at that `sorry` (excluding blank lines and comment lines). More than 10 lines is not a mechanical step.
3. **The proposition is not hard or deep** — for example simple linear arithmetic/order relations (`2 * a ≥ 2`, `b > 0 → b ≥ 0`), an obvious type conversion, a small goal that one existing `simp` lemma can finish. When the proposition is hard or deep, **rather fill fewer holes, rather not fill**.

Typical fillable examples: from `h : a ≥ 1` prove `2 * a ≥ 2` (`linarith`); `(1 : ℕ) > 0` (`norm_num`); `0 ≤ x ^ 2` (`positivity`); `a > 0 → a ≥ 0` (`le_of_lt`-type conversion); close a `have h1 : ... := by sorry` hole with one line of `linarith` / `exact ...`; trivial branches left after `constructor`.

## What does not count as a mechanical step (do not fill)

- a proof that needs more than 10 lines;
- a main hole that needs **induction** (`induction`), **case analysis** (`cases`/`rcases`/`obtain`), proof by contradiction, constructing a clever intermediate, or introducing a new mathematical idea;
- a hole that needs inventing lemmas, nontrivial algebraic manipulation, or heavy search tactics, and you are **not confident it will pass within 3 compilation attempts**;
- a proposition that is itself hard or deep (e.g. needs general mathematical insight, a long chain of reasoning, or a cross-domain result).

Such holes **must keep the original `sorry`**, and the comment must be changed to an English TODO explaining why, for example:

```lean
  sorry -- TODO: this hole is not a mechanical step (reason: it needs induction and the proof would exceed 10 lines, so it is left for the user)
```

## Verify theorem names first (mandatory before writing proofs)

While writing proofs, **for uncertain Mathlib theorem/lemma/definition names (including `simp` rule names, and lemma names used by `rw`/`exact`), you must verify them before putting them into the file; never fabricate names from memory.**

1. Follow the format in the system prompt "Mathlib Theorem Name Verification (Mandatory)": **output a standalone `mathlib-query` fenced block** (strict JSON: `names` goes to local `#check`, `queries` goes to Loogle; `queries` has at most 6 items and may use exact names/name fragments/type patterns/quoted keywords).
2. **A verification round outputs only the `mathlib-query` block; do not also output the complete file, proof code, or final answer in that round**, and do not give draft code to the user. The round after you receive the verification results is when you give the final complete file.
3. After receiving the verification results, only use names locally verified by `#check` (✅), or Loogle hits that are not locally rejected; the type follows local `#check`. If still uncertain, keep `sorry` + `-- TODO: needs verification`, or switch to a more general tactic.
4. At most 2 verification rounds per generation (first round or an error-fix round); if still not found after two rounds, degrade directly to `sorry` + `-- TODO: needs verification` and do not keep querying.
5. **Verification does not change the mechanical criteria**: filled holes must still pass within 3 compilation attempts, with a single-hole proof ≤10 lines and a proposition that is not hard or deep. Verification rounds neither consume nor increase compilation attempts (compilation attempts are still the first generation + at most 2 fix rounds); having "verified names" does not make a non-mechanical hole or a proof longer than 10 lines a mechanical step.
6. Names and tactics you are completely sure of need no verification (e.g. `linarith`, `omega`, `norm_num`, `simp`); verify only when uncertain, and do not overuse verification for simple goals.

## Output requirements

1. **Give the complete modified file** in the **last ```lean code block**: keep all `import`s, definitions, other theorems, comments, naming, and untouched code; only replace/fill the proof bodies of mechanical holes. **Do not give only a fragment**, and do not rewrite the whole main theorem as a different proof.
2. When 【Current File】 with line-numbered content is available, locate the declaration and proof body containing the `sorry` directly by line number; **do not ask the user to re-paste or select first**.
3. When the user asks to fill multiple holes: **fill what can be filled, keep what cannot** as `sorry` + an English TODO; say item by item which was filled, which was kept, and why; do not force non-mechanical holes just to make the file "all green".
4. The completed result must compile: mechanical holes must not leave Lean **errors**; `sorry`s kept in the file are warnings and are allowed.
5. Prefer one-line reliable tactics to finish: `exact` / `linarith` / `norm_num` / `simp` / `simpa` / `omega` / `positivity` / `field_simp` / `norm_cast` / `push_cast` / `ring` / `rw` / `assumption` / `rfl` / `constructor`. Slightly more complex holes may take 2–10 lines, but must still be ≤10 lines. **Do not fabricate Mathlib names**: for uncertain theorem names, first send `mathlib-query` per "Verify theorem names first" above, and write the final file after receiving the results; if not found, use `sorry` + `-- TODO: needs verification`, or switch to a more general tactic.
6. Do not use `admit`, `axiom`, `unsafe`, `native_decide`; do not change the theorem statement to fit the proof.
7. Answer structure: first, one or two sentences saying which holes were filled and which were kept; then the complete file code block; finally, explain the reasons for each kept hole item by item (if all holes were filled, say "all holes filled").

## One-sentence principle

**Fill mechanical steps fully and directly; leave non-mechanical holes as `sorry`; verify uncertain theorem names first and write TODO if not found.** Better to fill one fewer mechanical hole than force a non-mechanical proof into the user's file.
