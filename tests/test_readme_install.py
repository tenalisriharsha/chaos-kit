"""Regression test for issue #40: the README's `pip install chaos-kit[k8s]`
command names a package that has never been published to PyPI, so running
it in a fresh virtualenv fails with "No matching distribution found" instead
of installing this project. The README must instead give an install command
that actually works: one that points at an installable source (a git+ URL,
a local path, or similar), not a bare, unqualified PyPI package name.
"""

import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parent.parent

# Same extra-name pattern used by tests/test_packaging.py, which requires a
# `pip install ... chaos-kit[k8s]`-shaped command to appear in the README.
INSTALL_COMMAND_RE = re.compile(
    r"pip install [^\n`]*chaos-kit\[[\w-]*k8s[\w-]*\][^\n`]*"
)

# Markers that make a pip argument resolvable without the package being on
# PyPI: a VCS/direct URL, a local filesystem path, or a built artifact.
INSTALLABLE_SOURCE_MARKERS = ("git+", "file://", ".tar.gz", ".whl")


def test_readme_k8s_install_command_points_to_an_installable_source():
    readme = (ROOT / "README.md").read_text()

    match = INSTALL_COMMAND_RE.search(readme)
    assert match, (
        "expected README.md to document a `pip install ... chaos-kit[k8s]` "
        "command for installing the optional kubernetes extra"
    )
    command = match.group(0)

    assert any(marker in command for marker in INSTALLABLE_SOURCE_MARKERS), (
        f"README install command {command!r} names the chaos-kit[k8s] extra "
        "but does not point to an installable source (e.g. a git+ URL or a "
        "local path). chaos-kit is not published on PyPI, so this command "
        "fails with 'No matching distribution found for chaos-kit[k8s]' in "
        "a fresh virtualenv"
    )


def test_readme_does_not_tell_users_to_pip_install_the_bare_package_name():
    readme = (ROOT / "README.md").read_text()

    # The exact, unqualified command from the issue: this is what a user
    # copy-pastes, and it has no chance of resolving since chaos-kit was
    # never published to PyPI.
    assert "pip install chaos-kit[k8s]" not in readme, (
        "README.md still tells users to run the bare `pip install "
        "chaos-kit[k8s]`, which is not a published package on PyPI and "
        "cannot be installed as written"
    )
