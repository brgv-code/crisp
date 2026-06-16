# crisp

**Crisp, quiet AI code review for solo devs, indie hackers, and small teams.**

One Python file. No account, no SaaS. Bring your own API key, *or* run it fully local against Ollama, nothing leaves your machine. It reviews a diff and speaks only when a senior engineer would. Silence is the default, not a setting you have to fight for.

```
$ crisp
✓ LGTM  (4 raised, 0 worth showing · staged)

$ crisp --base main

2 issue(s) worth your time  · vs main

[CRITICAL] SQL built from f-string  api/users.py:42 (94%)
  user_id is interpolated directly into the query; this is injectable.
  fix:     cur.execute("... WHERE id = %s", (user_id,))
  · security

[MAJOR] Unawaited coroutine  api/jobs.py:88 (88%)
  enqueue() is async but called without await; the job is silently dropped.
  fix:     await enqueue(job)
  · bug

funnel: 9 generated → 3 graded → 2 shown
```

## Why this exists

Every benchmark says the same thing: the #1 reason teams abandon AI code review
is **noise**. The tools default to maximum sensitivity and bury one real bug under ten nitpicks about naming and docstrings. crisp is built backwards from that complaint, its whole job is to throw away its own output until only the parts worth your attention remain.

## Install (60 seconds)

```bash
git clone <your-repo> crisp && cd crisp
cp crisp.toml your-project/        # edit one [model] block
# fully local:  ollama pull qwen2.5-coder:7b
# or hosted:    export OPENROUTER_API_KEY=sk-...
python3 crisp.py                   # review staged changes
```

No dependencies beyond the Python 3.11+ standard library and `requests`.
Symlink `crisp.py` onto your PATH as `crisp` if you want the short command.

## Usage

```bash
crisp                    # review staged changes (git diff --cached)
crisp --base main        # review your whole branch vs main
crisp file.diff          # review a diff file
cat x.diff | crisp -     # review a diff from stdin
crisp --profile balanced # loosen the filter (quiet | balanced | paranoid)
crisp --format markdown  # emit a markdown report (for PR comments / CI)
crisp --no-grade         # skip the second pass (cheaper, noisier)
crisp --funnel           # print only the funnel; exit 1 if a blocking issue
```

Exit code is `1` when a critical/major issue is shown, so it doubles as a CI gate.

## Architecture

A four-stage pipeline. The model only writes stage 1; the rest is your taste,
enforced in code.

```
   git diff / file / stdin
            │
            ▼
   ┌─────────────────┐   ignore globs drop lockfiles, generated code, vendor —
   │ 0. context prep │   don't fight the linter. Sends full NEW file content
   └─────────────────┘   + the diff (cheap cross-file context, beats hunk-only)
            │
            ▼
   ┌─────────────────┐   one broad, recall-oriented LLM call → JSON findings
   │ 1. GENERATE     │   {file,line,severity,category,title,detail,suggestion,conf}
   └─────────────────┘
            │
            ▼
   ┌─────────────────┐   a second "strict reviewer" pass judges each finding:
   │ 2. GRADE        │   would a busy senior act on this, or is it noise?
   └─────────────────┘   drops the rejects, recalibrates confidence + severity
            │
            ▼
   ┌─────────────────┐   severity floor + confidence floor + banned categories
   │ 3. GATE         │   (style/naming/formatting) + dedupe + a HARD comment
   └─────────────────┘   budget. This is the noise killer.
            │
            ▼
   terminal / markdown / exit code   +   .crisp/log.jsonl  (the funnel, every run)
```

## What each part learned from whom


| Feature in crisp                                                                                           | Where it comes from                                                                                                             |
| ---------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------- |
| **Generate → Grade two-pass** (a separate grader culls the generator's output)                             | Uber **uReview**: a comment generator paired with a separate review grader scored the best F1 in their model bake-off.          |
| **Count fixes, not comments** — every run logs a `generated → graded → shown` funnel to `.crisp/log.jsonl` | Meta **MetaMateCR**: the honest metric is how many comments survive to *applied*, not how many were generated.                  |
| **Hard comment budget + severity/confidence floors + banned categories**                                   | The universal noise complaint, and Meta's "shown" gate. Precision is a dial you set, not a score you receive.                   |
| **One-click `suggestion` blocks** in markdown output                                                       | Google's ML review: suggestions that apply in one click get applied 40–50% of the time.                                         |
| `**eval/run_eval.py` — golden set, precision/recall/F1, clean-PR controls**                                | **Martian** Code Review Bench + Uber's offline golden set: never change a prompt without re-scoring against fixed, known cases. |
| **Full-file context, not just hunks**                                                                      | Martian/agentic write-ups: most missed bugs are cross-file; diff-only review is blind to them.                                  |
| **Profiles (quiet/balanced/paranoid) defaulting to quiet**                                                 | CodeRabbit's "chill vs assertive" — but defaulting to chill, because noise-by-default is what kills adoption.                   |
| **Local-or-API via one OpenAI-compatible client**                                                          | Uber built in-house partly to avoid third-party platform lock-in; solo devs need the same freedom + privacy.                    |


## The eval loop (don't skip this)

`eval/golden/*.json` holds real PRs whose bugs you already know, plus clean
controls. Run it whenever you touch a prompt, switch models, or change a profile:

```bash
python3 eval/run_eval.py            # scores your real model
python3 eval/run_eval.py --mock     # sanity-checks the harness with no model
```

It prints precision, recall, F1, false positives on clean PRs, and the funnel.
Two starter cases ship in `eval/golden/`. Add your own — every bug that ever
slipped past you is a golden case waiting to happen.

## Switching models

crisp speaks the OpenAI `chat/completions` protocol, so the same code path runs:

- **Ollama / LM Studio / vLLM** (local, private, free) — `base_url` to `localhost`, no key
- **OpenRouter / OpenAI / Groq / Together / DeepSeek** (hosted) — `base_url` + `api_key_env`
- Anthropic models via OpenRouter, or any gateway that exposes a compatible endpoint

Use a strong model to generate and a cheap one to grade (`grader_name` in config) to cut cost without losing the precision pass, exactly Uber's split.

## Limits (on purpose)

It reviews the diff plus changed-file content, not your whole repo (no embeddings index yet). It is line-precise but not architecture-aware across many files. It is not a 40-linter suite, run your linter too; crisp deliberately won't repeat it. That narrowness is the point: small, fast, quiet, and yours.