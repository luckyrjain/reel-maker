"""The boundary between the two products, so splitting them stays possible.

This repository is two products sharing a database: a reel generator, and a children's learning
platform that uses the reel generator's own components to make the videos a child watches. That is a
deliberate product decision (`docs/product.md`), and it only stays a *decision* rather than a tangle
while the dependency runs one way:

    learning  ---->  reel-making          allowed, through named bridge modules
    learning  <----  reel-making          never

Nothing enforced it. These checks do, in the same AST style as `tests/test_module_seams.py` (the C2
split) and `tests/test_render_output.py`'s G-C — a tripwire, not a proof: an `importlib` call, a
`__import__`, or a module reached by name through another object is invisible to all three.
"""
import ast
import pathlib

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent

#: The reel generator. A children's-learning module may import from these.
REEL_MAKING = ("engine.render", "engine.generation", "engine.analytics", "engine.publish")

#: The children's learning platform.
LEARNING = ("engine.learning",)

#: The modules allowed to reach across — every one of them exists to BUILD a video, which is the
#: one thing the learning platform genuinely cannot do by itself. Every other learning module must
#: get what it needs from `packages.py`/`play.py`/`children.py`, so the platform's own surface stays
#: describable without reference to video rendering. Widen this deliberately; each entry is
#: separately checked below for still crossing, so a module that stops crossing gets removed rather
#: than sitting here making the rule look narrower than it is.
BRIDGES = (
    "engine/learning/from_cut.py",      # an approved Cut becomes a lesson
    "engine/learning/make_lesson.py",   # a typed topic becomes a lesson (drafting + narration)
    "engine/learning/lesson_video.py",  # the narration and captions of a made lesson
    "engine/learning/studio.py",        # plans a course, so it drafts through the same provider
)

#: Reel-making code, plus the operator routers and workers that drive it. None of it may know the
#: learning platform exists. `worker/tasks/learning_backup.py` is a LEARNING task that happens to
#: live in the worker package, not reel-making code, so it is not listed.
REEL_SIDE = (
    "engine/render", "engine/generation", "engine/analytics", "engine/publish",
    "engine/names.py", "engine/hidden_text.py", "engine/observability.py",
    "api/routers/reels.py", "api/routers/cuts.py", "api/routers/cut_media.py",
    "api/routers/insights.py", "api/routers/jobs.py", "api/routers/credentials.py",
    "api/templating.py",   # the operator UI's one Jinja environment: it must not learn about lessons
    "worker/tasks/generate.py", "worker/tasks/render.py", "worker/tasks/publish.py",
    "worker/tasks/enrich_context.py", "worker/tasks/metrics.py",
)


def _imports(path: pathlib.Path) -> list[tuple[int, str]]:
    """(line, dotted name) for every import in the file, at any scope."""
    tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
    out: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out += [(node.lineno, a.name) for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            out.append((node.lineno, node.module))
            out += [(node.lineno, f"{node.module}.{a.name}") for a in node.names if a.name != "*"]
    return out


def _under(name: str, roots: tuple[str, ...]) -> bool:
    return any(name == r or name.startswith(r + ".") for r in roots)


def _python_files(*relative: str) -> list[pathlib.Path]:
    found: list[pathlib.Path] = []
    for rel in relative:
        target = REPO / rel
        found += sorted(target.rglob("*.py")) if target.is_dir() else [target]
    return [f for f in found if f.exists()]


def test_reel_making_never_imports_the_learning_platform():
    """The direction that makes a split possible. A single import the other way and the reel
    generator stops being extractable without the children's platform coming with it."""
    problems = [
        f"{path.relative_to(REPO)}:{line} imports {name}"
        for path in _python_files(*REEL_SIDE)
        for line, name in _imports(path)
        if _under(name, LEARNING)
    ]
    assert problems == [], "reel-making must not know the learning platform exists:\n" + "\n".join(problems)


def test_only_the_bridge_modules_reach_into_reel_making():
    """Concentrating the crossing in a named few is what keeps it reviewable. Widen this
    deliberately, by adding the module here, not by letting an import drift in."""
    problems = [
        f"{path.relative_to(REPO)}:{line} imports {name}"
        for path in _python_files("engine/learning")
        if str(path.relative_to(REPO)) not in BRIDGES
        for line, name in _imports(path)
        if _under(name, REEL_MAKING)
    ]
    assert problems == [], (
        f"only {', '.join(BRIDGES)} may import reel-making; the rest must not:\n" + "\n".join(problems)
    )


@pytest.mark.parametrize("bridge", BRIDGES)
def test_every_bridge_really_does_cross_so_this_is_not_vacuous(bridge):
    """If a listed module stopped importing reel-making, the test above would pass for the wrong
    reason and nobody would notice the boundary had stopped being tested there."""
    crossings = [name for _line, name in _imports(REPO / bridge) if _under(name, REEL_MAKING)]
    assert crossings, f"{bridge} no longer imports reel-making — take it out of BRIDGES"


@pytest.mark.parametrize("snippet, allowed", [
    ("from engine.learning import packages", False),
    ("import engine.learning.play", False),
    ("from engine.learning.packages import PackageError", False),
    ("def f():\n    from engine.learning import children", False),   # any scope, not just module level
    ("from engine.render.srt import srt_to_vtt", True),
    ("from api import models", True),
])
def test_the_checker_sees_a_learning_import_in_any_form(tmp_path, snippet, allowed):
    """Synthetic controls: the rules above are only worth having if they actually fire."""
    f = tmp_path / "probe.py"
    f.write_text(snippet, encoding="utf-8")
    hits = [name for _line, name in _imports(f) if _under(name, LEARNING)]
    assert bool(hits) is (not allowed), f"{snippet!r} -> {hits}"


def test_every_named_reel_side_path_actually_exists():
    """`_python_files` filters by `.exists()`, so a renamed or typo'd entry silently resolves to
    nothing and the guard stops covering that module without failing. Mutation-verified: typoing two
    entries left all 15 tests passing while `cuts.py` and `cut_media.py` went unchecked."""
    missing = [rel for rel in REEL_SIDE if not (REPO / rel).exists()]
    assert missing == [], f"REEL_SIDE names paths that do not exist: {missing}"
    # A whole root emptying (a package renamed) would pass the check above, since the directory
    # itself still exists. A floor on the resolved count catches that too.
    assert len(_python_files(*REEL_SIDE)) >= 40


def test_the_child_app_is_covered_by_its_own_stricter_check():
    """Not a duplicate: `tests/test_child_app.py` asserts on the modules the child app actually LOADS
    in a fresh subprocess, which catches a transitive import these static rules cannot see. This one
    records that the pairing is deliberate, so neither gets deleted as redundant."""
    source = (REPO / "tests" / "test_child_app.py").read_text(encoding="utf-8")
    assert "engine.generation" in source and "subprocess" in source


def test_every_status_a_page_can_show_has_a_word_for_it():
    """`api/templating.py::STATUS_LABELS` claims to cover ReelStatus, CutStatus and JobStatus, and 40
    lines of operator-facing vocabulary had no test at all. `_label` falls back to the softened enum
    value, so a gap degrades rather than raises — which is exactly why nobody would notice one."""
    from api import models
    from api.templating import STATUS_LABELS

    every = {m.value for enum in (models.ReelStatus, models.CutStatus, models.JobStatus) for m in enum}
    assert every <= set(STATUS_LABELS), f"no label for: {sorted(every - set(STATUS_LABELS))}"


def test_every_platform_and_beat_type_has_a_word_for_it():
    from api import models
    from api.templating import BEAT_TYPE_LABELS, PLATFORM_LABELS

    assert {m.value for m in models.CutPlatform} <= set(PLATFORM_LABELS)
    assert {"hook", "body", "cta"} <= set(BEAT_TYPE_LABELS)
