"""Regression test for issue #7: the kubernetes client must be declared as
an optional extra in pyproject.toml, with a compatible (upper-bounded)
version range, and the README must tell users to install it that way."""

import pathlib
import re
try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10 has no tomllib
    import tomli as tomllib

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _load_pyproject():
    with open(ROOT / "pyproject.toml", "rb") as fh:
        return tomllib.load(fh)


def test_kubernetes_is_declared_as_optional_extra():
    data = _load_pyproject()
    extras = data["project"].get("optional-dependencies", {})

    k8s_extras = [
        requirement
        for deps in extras.values()
        for requirement in deps
        if re.match(r"kubernetes\b", requirement)
    ]

    assert k8s_extras, (
        "expected an optional-dependencies extra declaring the 'kubernetes' "
        f"package so `pip install chaos-kit[...]` can pull it in; "
        f"found extras: {extras}"
    )

    # A real range, not just a lower bound: "pyyaml>=6.0"-style single bound
    # silently picks up breaking major releases.
    requirement = k8s_extras[0]
    assert re.search(r"[<!]=?", requirement.split("kubernetes", 1)[1]), (
        "kubernetes requirement should pin a compatible range (e.g. "
        f"'kubernetes>=X,<Y'), got {requirement!r}"
    )


def test_readme_documents_the_k8s_extra_install():
    readme = (ROOT / "README.md").read_text()
    assert re.search(r"pip install .*chaos-kit\[[\w-]*k8s[\w-]*\]", readme), (
        "README install docs should tell users to run "
        "`pip install chaos-kit[k8s]` (or similar extra name) rather than "
        "a bare `pip install kubernetes`"
    )
