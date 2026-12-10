import re
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def test_bootstrap_uv_pin_matches_uv_build_version():
    bootstrap = (PROJECT_ROOT / "requirements-bootstrap.txt").read_text()
    build_version = (PROJECT_ROOT / "uv-build-version").read_text().strip()

    match = re.search(r"^uv==(\S+)", bootstrap, re.MULTILINE)

    assert match, "requirements-bootstrap.txt must pin uv"
    assert match.group(1) == build_version, (
        "requirements-bootstrap.txt is out of date; run `make generate-bootstrap-requirements`"
    )
