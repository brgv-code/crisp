#!/usr/bin/env python3
"""
eval/run_eval.py — score crisp against your own golden set.

This is the single most important file in the repo. It is how Uber, Meta, and
Martian keep themselves honest: a fixed set of real PRs with known issues, scored
on precision and recall, run again every time you change a prompt or model.

A golden case is a JSON file in eval/golden/:
  {
    "name": "floating-promise",
    "diff": "<unified diff text>",
    "files": {"svc.py": "<full new content of each changed file>"},
    "golden": [
      {"file": "svc.py", "line": 7, "severity": "major",
       "match": ["await", "coroutine", "floating"]}   # any keyword => a hit
    ],
    "clean": false       # true = a control PR with NO real issues
  }

Matching is keyword-based and deliberately simple. For a stricter setup, swap in
an LLM judge ("do these describe the same issue?") as Martian's benchmark does.

Run:  python3 eval/run_eval.py            (uses your crisp.toml model)
      python3 eval/run_eval.py --mock     (no model; sanity-checks the harness)
"""
import argparse, glob, json, os, sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import crisp


def mock_call(model, system, user, expect="object"):
    """Pretends to find an 'await' bug whenever the diff mentions async/await."""
    if "strict reviewer" in system:
        n = user.count('"title"')
        return {"verdicts": [{"keep": True, "confidence": 0.9, "severity": "major"}] * max(n, 1)}
    if "async" in user or "await" in user:
        return {"findings": [{"file": "svc.py", "line": 7, "severity": "major",
                "category": "bug", "title": "Unawaited coroutine",
                "detail": "coroutine never awaited", "suggestion": "await save(user)",
                "confidence": 0.85}]}
    return {"findings": []}


def hit(finding, golden):
    if finding.get("file") != golden.get("file"):
        return False
    text = (str(finding.get("title", "")) + " " + str(finding.get("detail", ""))).lower()
    return any(kw.lower() in text for kw in golden.get("match", []))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mock", action="store_true", help="run without a model")
    ap.add_argument("--profile", default=None)
    ap.add_argument("--config", default="crisp.toml")
    args = ap.parse_args()

    cfg = crisp.load_config(args.config)
    profile = args.profile or cfg["review"]["profile"]
    call = mock_call if args.mock else crisp.call_model

    cases = sorted(glob.glob(os.path.join(os.path.dirname(__file__), "golden", "*.json")))
    if not cases:
        print("no golden cases in eval/golden/ — add some real PRs you care about.")
        return 0

    tp = fp = fn = 0
    fp_clean = 0
    tot = {"generated": 0, "after_grade": 0, "shown": 0}
    print(f"{'case':28} {'shown':>5} {'hits':>5} {'misses':>7} {'noise':>6}")
    print("-" * 56)

    for path in cases:
        case = json.load(open(path))
        # materialize the changed files so full-content context works
        written = []
        for fpath, content in case.get("files", {}).items():
            os.makedirs(os.path.dirname(fpath) or ".", exist_ok=True)
            open(fpath, "w").write(content)
            written.append(fpath)
        try:
            findings, funnel = crisp.review(case["diff"], cfg, profile, _call=call)
        finally:
            for fpath in written:
                try: os.remove(fpath)
                except OSError: pass

        for k in tot: tot[k] += funnel[k]
        golden = case.get("golden", [])
        matched_g, matched_f = set(), set()
        for gi, g in enumerate(golden):
            for fi, f in enumerate(findings):
                if fi not in matched_f and hit(f, g):
                    matched_g.add(gi); matched_f.add(fi); break
        case_tp = len(matched_g)
        case_fn = len(golden) - case_tp
        case_fp = len(findings) - len(matched_f)
        tp += case_tp; fn += case_fn; fp += case_fp
        if case.get("clean"):
            fp_clean += len(findings)
        print(f"{case['name']:28} {funnel['shown']:>5} {case_tp:>5} {case_fn:>7} {case_fp:>6}")

    prec = tp / (tp + fp) if (tp + fp) else 0.0
    rec = tp / (tp + fn) if (tp + fn) else 0.0
    f1 = 2 * prec * rec / (prec + rec) if (prec + rec) else 0.0
    print("-" * 56)
    print(f"precision {prec:.2f}   recall {rec:.2f}   F1 {f1:.2f}")
    print(f"false positives on clean PRs: {fp_clean}")
    print(f"funnel totals: {tot['generated']} generated → "
          f"{tot['after_grade']} graded → {tot['shown']} shown")
    return 0


if __name__ == "__main__":
    sys.exit(main())
