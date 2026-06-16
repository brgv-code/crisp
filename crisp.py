#!/usr/bin/env python3
"""
crisp — crisp, quiet AI code review for solo devs and small teams.

One file. BYO API key, or point it at a local model (Ollama / LM Studio / vLLM).
Silence-by-default: it speaks only when a senior engineer would.

Design notes (where each idea came from):
  - generate -> grade -> gate pipeline ........ Uber uReview (generator + grader)
  - count fixes, not comments (funnel log) .... Meta MetaMateCR
  - calibrate precision; one-click fixes ...... Google ML review edits
  - precision vs recall is the whole game ..... Martian Code Review Bench
  - multi-stage prompt chaining ............... agentic-review write-ups

Usage:
  crisp                      review staged changes (git diff --cached)
  crisp --base main          review your branch vs main
  crisp path/to/file.diff    review a diff file
  cat x.diff | crisp -        review a diff from stdin
  crisp --profile balanced   loosen the filter
  crisp --format markdown     emit a markdown report
  crisp --funnel             print the generate->shown funnel and exit code only

Config: crisp.toml in the repo root (see sample). Env vars override nothing
secret except the API key, named by [model].api_key_env.
"""
from __future__ import annotations
import argparse, json, os, re, subprocess, sys, time, urllib.request, urllib.error

try:
    import tomllib  # py3.11+
except ModuleNotFoundError:  # pragma: no cover
    tomllib = None

# ----------------------------- defaults ------------------------------------

DEFAULTS = {
    "model": {
        # OpenAI-compatible endpoint. Works with OpenAI, OpenRouter, Groq,
        # Together, DeepSeek, vLLM, LM Studio, and Ollama (/v1).
        "base_url": "http://localhost:11434/v1",   # Ollama default
        "name": "qwen2.5-coder:7b",
        "api_key_env": "",                          # empty = no auth (local)
        "grader_name": "",                          # "" = reuse `name` for grading
        "temperature": 0.0,
        "timeout": 120,
    },
    "review": {
        "profile": "quiet",          # quiet | balanced | paranoid
        "grade": True,               # run the second (grader) pass
        "max_file_bytes": 24000,     # per-file content budget sent to the model
        "ignore": [                  # never review these (don't fight the linter)
            "*.lock", "*.min.js", "*.min.css", "*.map",
            "**/dist/**", "**/build/**", "**/vendor/**",
            "**/node_modules/**", "**/*.generated.*", "**/migrations/**",
            "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock",
        ],
    },
}

PROFILES = {
    # severity_floor: keep issues at or above this rank
    # min_confidence: drop graded findings below this
    # budget: hard cap on comments actually shown (the noise killer)
    "quiet":    {"severity_floor": "major",    "min_confidence": 0.70, "budget": 5},
    "balanced": {"severity_floor": "minor",    "min_confidence": 0.55, "budget": 10},
    "paranoid": {"severity_floor": "nit",      "min_confidence": 0.0,  "budget": 25},
}

SEV_RANK = {"critical": 4, "major": 3, "minor": 2, "nit": 1}
# Categories we never want, ever — this is the documented #1 complaint (noise).
BANNED_CATEGORIES = {"style", "formatting", "naming"}

# ----------------------------- prompts -------------------------------------

GENERATOR_SYSTEM = """You are a senior software engineer doing a focused pull-request review.
You care about correctness, security, data loss, concurrency, resource leaks,
error handling, and API misuse. You do NOT comment on formatting, naming,
import order, missing docstrings, or anything a linter or formatter handles.

You are reviewing the NEW state of changed files plus the diff. Only flag issues
that are introduced or made worse by the change. When you are unsure, say so via
a low confidence rather than inventing problems.

Return ONLY valid JSON, no prose, in this exact shape:
{"findings":[
  {"file":"path","line":<int line in the new file>,"severity":"critical|major|minor|nit",
   "category":"bug|security|performance|concurrency|correctness|maintainability",
   "title":"<=10 words","detail":"1-3 sentences, concrete","suggestion":"<replacement code for that line, or empty>",
   "confidence":0.0-1.0}
]}
If there is nothing worth a senior engineer's attention, return {"findings":[]}."""

GRADER_SYSTEM = """You are a strict reviewer of code-review comments. For each finding,
decide if a busy senior engineer would genuinely act on it, or dismiss it as noise.
Be harsh: nitpicks, speculative concerns, and anything a linter handles are noise.

Return ONLY JSON: {"verdicts":[{"keep":true|false,"confidence":0.0-1.0,"severity":"critical|major|minor|nit"}]}
with exactly one verdict per finding, in the same order."""

# ----------------------------- model client --------------------------------

def call_model(cfg_model, system, user, expect="object"):
    """Call any OpenAI-compatible chat endpoint. Returns parsed JSON (dict)."""
    url = cfg_model["base_url"].rstrip("/") + "/chat/completions"
    headers = {"Content-Type": "application/json"}
    key_env = cfg_model.get("api_key_env") or ""
    if key_env:
        key = os.environ.get(key_env, "")
        if not key:
            die(f"API key env var ${key_env} is empty. export it, or use a local model.")
        headers["Authorization"] = f"Bearer {key}"
    body = {
        "model": cfg_model["name"],
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}],
        "temperature": cfg_model.get("temperature", 0.0),
    }
    data = json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=cfg_model.get("timeout", 120)) as r:
            payload = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        die(f"model HTTP {e.code}: {e.read().decode()[:300]}")
    except urllib.error.URLError as e:
        die(f"could not reach model at {url}: {e.reason}. Is the server running?")
    content = payload["choices"][0]["message"]["content"]
    return extract_json(content, expect)


def extract_json(text, expect="object"):
    """Robustly pull JSON out of a model reply (handles ```fences and stray prose)."""
    text = text.strip()
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.MULTILINE).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    open_ch, close_ch = ("{", "}") if expect == "object" else ("[", "]")
    start, end = text.find(open_ch), text.rfind(close_ch)
    if start != -1 and end != -1 and end > start:
        try:
            return json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            pass
    return {} if expect == "object" else []

# ----------------------------- diff handling -------------------------------

def get_diff(args):
    """Return (diff_text, source_label)."""
    if args.target == "-":
        return sys.stdin.read(), "stdin"
    if args.target and os.path.isfile(args.target):
        with open(args.target) as f:
            return f.read(), args.target
    if args.base:
        return run(["git", "diff", f"{args.base}...HEAD"]), f"vs {args.base}"
    staged = run(["git", "diff", "--cached"])
    if staged.strip():
        return staged, "staged"
    return run(["git", "diff"]), "working tree"


CHANGED_FILE_RE = re.compile(r"^\+\+\+ b/(.+)$", re.MULTILINE)

def changed_files(diff_text):
    files = []
    for m in CHANGED_FILE_RE.finditer(diff_text):
        p = m.group(1).strip()
        if p != "/dev/null":
            files.append(p)
    return files


def matches_ignore(path, patterns):
    from fnmatch import fnmatch
    return any(fnmatch(path, pat) or fnmatch("**/" + path, pat) for pat in patterns)


def build_review_input(diff_text, files, max_bytes):
    """Full new-file content (bounded) + the diff. Beats hunk-only context cheaply."""
    parts = ["## DIFF\n```diff\n" + diff_text.strip()[: max_bytes * 4] + "\n```\n"]
    for path in files:
        if not os.path.isfile(path):
            continue
        try:
            content = open(path, encoding="utf-8", errors="replace").read()
        except OSError:
            continue
        if len(content.encode()) > max_bytes:
            content = content[:max_bytes] + "\n... [truncated]"
        numbered = "\n".join(f"{i+1}\t{ln}" for i, ln in enumerate(content.splitlines()))
        parts.append(f"## NEW FILE: {path}\n```\n{numbered}\n```\n")
    return "\n".join(parts)

# ----------------------------- pipeline ------------------------------------

def review(diff_text, cfg, profile, _call=call_model):
    files = [f for f in changed_files(diff_text)
             if not matches_ignore(f, cfg["review"]["ignore"])]
    funnel = {"files": len(files), "generated": 0, "after_grade": 0, "shown": 0}
    if not files:
        return [], funnel

    user = build_review_input(diff_text, files, cfg["review"]["max_file_bytes"])

    # 1) GENERATE (recall-oriented broad pass)
    gen = _call(cfg["model"], GENERATOR_SYSTEM, user, expect="object")
    findings = gen.get("findings", []) if isinstance(gen, dict) else []
    findings = [f for f in findings if isinstance(f, dict) and f.get("title")]
    funnel["generated"] = len(findings)

    # 2) GRADE (precision pass — the Uber generator+grader split)
    if cfg["review"]["grade"] and findings:
        grader_model = dict(cfg["model"])
        if cfg["model"].get("grader_name"):
            grader_model["name"] = cfg["model"]["grader_name"]
        compact = [{"title": f.get("title"), "detail": f.get("detail"),
                    "category": f.get("category"), "severity": f.get("severity")}
                   for f in findings]
        verd = _call(grader_model, GRADER_SYSTEM,
                     "Findings:\n" + json.dumps(compact, indent=2), expect="object")
        verdicts = verd.get("verdicts", []) if isinstance(verd, dict) else []
        graded = []
        for f, v in zip(findings, verdicts):
            if not isinstance(v, dict) or not v.get("keep", True):
                continue
            f["confidence"] = float(v.get("confidence", f.get("confidence", 0.5)))
            f["severity"] = v.get("severity", f.get("severity", "minor"))
            graded.append(f)
        findings = graded
    funnel["after_grade"] = len(findings)

    # 3) GATE (severity floor, confidence floor, no banned categories, dedupe, budget)
    p = PROFILES[profile]
    floor = SEV_RANK[p["severity_floor"]]
    kept, seen = [], set()
    for f in findings:
        sev = f.get("severity", "minor")
        cat = (f.get("category") or "").lower()
        conf = float(f.get("confidence", 0.0))
        if cat in BANNED_CATEGORIES:
            continue
        if SEV_RANK.get(sev, 0) < floor:
            continue
        if conf < p["min_confidence"]:
            continue
        key = (f.get("file"), f.get("line"), f.get("title"))
        if key in seen:
            continue
        seen.add(key)
        kept.append(f)
    kept.sort(key=lambda f: (-SEV_RANK.get(f.get("severity", "minor"), 0),
                             -float(f.get("confidence", 0.0))))
    kept = kept[: p["budget"]]
    funnel["shown"] = len(kept)
    return kept, funnel

# ----------------------------- output --------------------------------------

C = {"critical": "\033[1;31m", "major": "\033[31m", "minor": "\033[33m",
     "nit": "\033[36m", "dim": "\033[2m", "bold": "\033[1m", "reset": "\033[0m",
     "green": "\033[32m"}

def supports_color():
    return sys.stdout.isatty() and os.environ.get("NO_COLOR") is None

def c(key, s):
    return f"{C[key]}{s}{C['reset']}" if supports_color() else s

def print_terminal(findings, funnel, source):
    if not findings:
        print(c("green", "✓ LGTM") + c("dim", f"  ({funnel['generated']} raised, 0 worth showing · {source})"))
        return
    print(c("bold", f"\n{len(findings)} issue(s) worth your time") +
          c("dim", f"  · {source}\n"))
    for f in findings:
        sev = f.get("severity", "minor")
        badge = c(sev, f"[{sev.upper()}]")
        loc = c("dim", f"{f.get('file')}:{f.get('line')}")
        conf = c("dim", f"({int(float(f.get('confidence',0))*100)}%)")
        print(f"{badge} {c('bold', f.get('title',''))}  {loc} {conf}")
        print(f"  {f.get('detail','')}")
        if f.get("suggestion"):
            print(c("green", "  fix: ") + str(f["suggestion"]).replace("\n", "\n       "))
        print(c("dim", f"  · {f.get('category','')}\n"))
    print(c("dim", f"funnel: {funnel['generated']} generated → "
                   f"{funnel['after_grade']} graded → {funnel['shown']} shown"))

def to_markdown(findings, funnel, source):
    if not findings:
        return f"### ✓ LGTM\n\n_{funnel['generated']} raised, none worth showing ({source})._\n"
    out = [f"### Code review — {len(findings)} issue(s)\n", f"_Source: {source}_\n"]
    for f in findings:
        out.append(f"**[{f.get('severity','').upper()}] {f.get('title','')}** "
                   f"`{f.get('file')}:{f.get('line')}` "
                   f"· {int(float(f.get('confidence',0))*100)}% · {f.get('category','')}\n")
        out.append(f"{f.get('detail','')}\n")
        if f.get("suggestion"):
            out.append("```suggestion\n" + str(f["suggestion"]) + "\n```\n")
    out.append(f"\n<sub>funnel: {funnel['generated']} generated → "
               f"{funnel['after_grade']} graded → {funnel['shown']} shown</sub>\n")
    return "\n".join(out)

# ----------------------------- funnel log ----------------------------------

def log_funnel(cfg, profile, funnel, source):
    """Append one JSON line so you can compute your own usefulness/funnel later."""
    try:
        os.makedirs(".crisp", exist_ok=True)
        rec = {"ts": int(time.time()), "model": cfg["model"]["name"],
               "profile": profile, "source": source, **funnel}
        with open(os.path.join(".crisp", "log.jsonl"), "a") as fh:
            fh.write(json.dumps(rec) + "\n")
    except OSError:
        pass

# ----------------------------- plumbing ------------------------------------

def run(cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, check=True).stdout
    except FileNotFoundError:
        die(f"command not found: {cmd[0]}")
    except subprocess.CalledProcessError as e:
        die(f"{' '.join(cmd)} failed: {e.stderr.strip()}")

def die(msg, code=2):
    print(f"crisp: {msg}", file=sys.stderr)
    sys.exit(code)

def deep_merge(base, override):
    out = dict(base)
    for k, v in (override or {}).items():
        out[k] = deep_merge(base[k], v) if isinstance(v, dict) and k in base else v
    return out

def load_config(path):
    cfg = DEFAULTS
    if path and os.path.isfile(path) and tomllib:
        with open(path, "rb") as f:
            cfg = deep_merge(DEFAULTS, tomllib.load(f))
    return cfg

def main(argv=None):
    ap = argparse.ArgumentParser(prog="crisp", description="crisp, quiet AI code review")
    ap.add_argument("target", nargs="?", default=None, help="diff file, '-' for stdin, or omit for git")
    ap.add_argument("--base", help="review branch vs this base (e.g. main)")
    ap.add_argument("--profile", choices=list(PROFILES), help="quiet|balanced|paranoid")
    ap.add_argument("--config", default="crisp.toml")
    ap.add_argument("--format", choices=["terminal", "markdown"], default="terminal")
    ap.add_argument("--no-grade", action="store_true", help="skip the grader pass (cheaper, noisier)")
    ap.add_argument("--funnel", action="store_true", help="print only the funnel + set exit code")
    args = ap.parse_args(argv)

    cfg = load_config(args.config)
    if args.no_grade:
        cfg["review"]["grade"] = False
    profile = args.profile or cfg["review"]["profile"]
    if profile not in PROFILES:
        die(f"unknown profile {profile!r}")

    diff_text, source = get_diff(args)
    if not diff_text.strip():
        print(c("green", "✓ nothing to review"))
        return 0

    findings, funnel = review(diff_text, cfg, profile)
    log_funnel(cfg, profile, funnel, source)

    if args.funnel:
        print(json.dumps(funnel))
    elif args.format == "markdown":
        print(to_markdown(findings, funnel, source))
    else:
        print_terminal(findings, funnel, source)

    # exit code: nonzero if any blocking (critical/major) issue shown → CI gate
    blocking = any(SEV_RANK.get(f.get("severity"), 0) >= SEV_RANK["major"] for f in findings)
    return 1 if blocking else 0

if __name__ == "__main__":
    sys.exit(main())
