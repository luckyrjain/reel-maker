"""One-time proof for docs/specs/2026-12-metered-llm-design.md, commit 5: each retargeted test file
equals its version at BASE (the commit before the move) with exactly the three moved patch strings
rewritten, compared by ast.dump (so comments and formatting do not count, but any other change
does), and no old name is left. A negative control checks the comparison detects an extra edit.

It compares BASE with the working tree, so it holds only while those six files carry no later
edit; a later change to them makes it fail by design (a pinned one-time proof, not a CI guard).

Run from the repository root: python docs/specs/2026-12-metered-llm-retarget-proof.py
"""
import ast
import subprocess
import sys

BASE = "2e712dc"
FILES = [
    "tests/test_generate_task.py", "tests/test_structured_niche.py", "tests/test_enrich_context_task.py",
    "tests/test_job_lifecycle.py", "tests/test_r4_gaps.py", "tests/test_tasks_real_db.py",
]
MAP = {
    "worker.tasks.generate.record_stage": "engine.observability.record_stage",
    "worker.tasks.generate.paid_call_count": "engine.observability.paid_call_count",
    "worker.tasks.enrich_context.record_stage": "engine.observability.record_stage",
}
class R(ast.NodeTransformer):
    n = 0
    def visit_Constant(self, node):
        if isinstance(node.value, str) and node.value in MAP:
            R.n += 1
            return ast.copy_location(ast.Constant(MAP[node.value]), node)
        return node
ok = True
for f in FILES:
    old = subprocess.run(["git", "show", f"{BASE}:{f}"], capture_output=True, text=True, check=True).stdout
    new = open(f).read()
    R.n = 0
    t_old = R().visit(ast.parse(old)); count = R.n
    same = ast.dump(t_old) == ast.dump(ast.parse(new))
    left = sum(new.count(k) for k in MAP)
    print(f"{f}: {count} rewrites, identical={same}, old names left={left}")
    ok &= same and left == 0 and count > 0
# negative control: an extra edit must be detected
old = subprocess.run(["git", "show", f"{BASE}:tests/test_r4_gaps.py"], capture_output=True, text=True, check=True).stdout
t = R().visit(ast.parse(old))
bad = ast.parse(open("tests/test_r4_gaps.py").read().replace("return_value=0", "return_value=1", 1))
detected = ast.dump(t) != ast.dump(bad)
print("negative control detected:", detected)
ok &= detected
sys.exit(0 if ok else 1)
