"""The Agent Skill that ships inside the package: the one Blueping serves at /.well-known/agent-skills."""

from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[1]
SKILL = PACKAGE / "src" / "blueping" / "skills" / "blueping" / "SKILL.md"


def test_the_skill_ships_inside_the_package() -> None:
    text = SKILL.read_text(encoding="utf-8")
    assert text.startswith("---\nname: blueping\ndescription: ")
    assert "\nlicense: " in text and "\ncompatibility: " in text
    assert "## Email tools" in text
    lowered = text.lower()
    for word in ("imessage", " sms", "telegram", "slack", "keyword"):
        assert word not in lowered


def test_the_skill_is_the_copy_blueping_serves() -> None:
    # Inside the Blueping repository, scripts/build-skills.mjs writes this copy and the npm package's from the same source.
    twin = PACKAGE.parent / "blueping-js" / "skills" / "blueping" / "SKILL.md"
    if not twin.exists():
        pytest.skip("outside the Blueping repository")
    assert SKILL.read_text(encoding="utf-8") == twin.read_text(encoding="utf-8")
