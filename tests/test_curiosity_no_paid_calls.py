"""PIA Curiosity is built and tested without a single paid call (docs/curiosity/PLAN.md, 16.1): Groq is always a fake."""

from pathlib import Path

import pytest

from pia.llm.client import GroqClient

TESTS = Path(__file__).parent


def test_no_curiosity_test_module_names_the_real_client():
    own = Path(__file__).name
    offenders = [path.name for path in sorted(TESTS.glob("test_curiosity_*.py")) + [TESTS / "curiosity_helpers.py"]
                 if path.name != own and "GroqClient" in path.read_text(encoding="utf-8")]
    assert offenders == []


def test_building_the_real_client_inside_a_curiosity_test_is_refused():
    with pytest.raises(AssertionError, match="scripted fake"):
        GroqClient("key", None)


def test_the_curiosity_package_never_imports_the_real_client_outside_the_service_wiring():
    package = TESTS.parent / "src" / "pia" / "curiosity"
    assert [p.name for p in package.glob("*.py") if "GroqClient" in p.read_text(encoding="utf-8")] == []
