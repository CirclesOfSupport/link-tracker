"""Finding 4: every package the service installs is pinned in requirements.txt, and is what is installed here."""
from importlib import metadata
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parent.parent


def pinned(name="requirements.txt"):
    pins = {}
    for line in (ROOT / name).read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        assert "==" in line and not any(c in line for c in "<>~!*"), f"not an exact pin: {line}"
        package, version = line.split("==")
        pins[canonicalize_name(package)] = version
    return pins


def needed_by(name, extras=frozenset()):
    """The packages `name` requires here (this Python, this platform), with the extras asked of it."""
    out = []
    for text in metadata.distribution(name).requires or []:
        req = Requirement(text)
        if req.marker is None or any(req.marker.evaluate({"extra": e}) for e in ({""} | set(extras))):
            out.append((canonicalize_name(req.name), frozenset(req.extras)))
    return out


def test_f4_every_package_the_service_installs_is_pinned():
    pins = pinned()
    seen, todo = set(), [(name, frozenset()) for name in pins]
    while todo:
        item = todo.pop()
        if item in seen:
            continue
        seen.add(item)
        name, extras = item
        assert name in pins, f"{name} is installed by the service but not pinned in requirements.txt"
        todo.extend(needed_by(name, extras))
    assert {name for name, _ in seen} == set(pins)


def test_f4_what_is_installed_is_what_is_pinned():
    for name, version in {**pinned(), **pinned("requirements-dev.txt")}.items():
        assert metadata.version(name) == version, name
