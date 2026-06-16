"""Offline smoke test — mocks the model so we can verify the whole pipeline."""
import json, sys, os
sys.path.insert(0, os.path.dirname(__file__))
import crisp

# A fake diff that introduces a real bug (unawaited async call) plus a nit.
DIFF = """diff --git a/svc.py b/svc.py
index 111..222 100644
--- a/svc.py
+++ b/svc.py
@@ -1,5 +1,8 @@
 import asyncio
+
+async def save(user):
+    db.update(user)            # pretend async, not awaited below
+
 def handler(user):
+    save(user)                 # BUG: floating coroutine, never awaited
     return "ok"
"""

# Write the file referenced by the diff so full-content context works.
open("svc.py", "w").write(
    "import asyncio\n\nasync def save(user):\n    db.update(user)\n\n"
    "def handler(user):\n    save(user)\n    return \"ok\"\n"
)

def fake_call(model, system, user, expect="object"):
    if "strict reviewer" in system:  # grader pass
        return {"verdicts": [
            {"keep": True, "confidence": 0.92, "severity": "major"},   # the real bug
            {"keep": False, "confidence": 0.2, "severity": "nit"},     # graded out
        ]}
    return {"findings": [
        {"file": "svc.py", "line": 7, "severity": "major", "category": "bug",
         "title": "Unawaited coroutine", "detail": "save() is async but called without await; the update never runs.",
         "suggestion": "    await save(user)", "confidence": 0.8},
        {"file": "svc.py", "line": 7, "severity": "nit", "category": "style",
         "title": "Add a docstring", "detail": "handler has no docstring.",
         "suggestion": "", "confidence": 0.5},
    ]}

cfg = crisp.load_config(None)            # defaults
findings, funnel = crisp.review(DIFF, cfg, "quiet", _call=fake_call)

print("funnel:", funnel)
print("shown:", json.dumps(findings, indent=2))

# assertions
assert funnel["files"] == 1, funnel
assert funnel["generated"] == 2, funnel
assert funnel["after_grade"] == 1, funnel          # grader dropped the nit
assert funnel["shown"] == 1, funnel                # budget/gate kept the real bug
assert findings[0]["title"] == "Unawaited coroutine"
assert findings[0]["severity"] == "major"

# ignore patterns work
assert crisp.matches_ignore("package-lock.json", cfg["review"]["ignore"])
assert crisp.matches_ignore("src/x.min.js", cfg["review"]["ignore"])
assert not crisp.matches_ignore("src/app.py", cfg["review"]["ignore"])

# json extraction is robust to fences + prose
assert crisp.extract_json('```json\n{"a":1}\n```')["a"] == 1
assert crisp.extract_json('sure!\n{"findings":[]}\nhope that helps')["findings"] == []

# banned category is dropped even if grader keeps it
findings2, f2 = crisp.review(DIFF, cfg, "paranoid", _call=fake_call)
assert all(x["category"] not in crisp.BANNED_CATEGORIES for x in findings2), findings2

# terminal + markdown render without error
crisp.print_terminal(findings, funnel, "test")
md = crisp.to_markdown(findings, funnel, "test")
assert "```suggestion" in md

os.remove("svc.py")
print("\nALL TESTS PASSED")
