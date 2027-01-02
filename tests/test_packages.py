"""overrides.txt: a newer Pillow than MoviePy asks for. Any later `pip install` puts the old one back, silently."""
from importlib.metadata import version
from pathlib import Path


def test_the_installed_versions_are_those_of_overrides_txt():
    lines = (Path(__file__).parent.parent / "overrides.txt").read_text().splitlines()
    wanted = dict(line.split("==") for line in lines if line and not line.startswith("#"))
    assert wanted
    assert {name: version(name) for name in wanted} == wanted, "run: pip install --no-deps -r overrides.txt"
