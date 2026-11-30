"""Issue forms of the beta (.github/ISSUE_TEMPLATE).

GitHub reads the forms only from the default branch and falls back to a blank issue
when one is invalid, so a broken form would show only after merge. These checks cover
the rules of GitHub's form schema that a later edit most easily breaks (docs: "Syntax
for issue forms" and "Syntax for GitHub's form schema"), and the privacy rule of a
public repository: every form makes the reporter confirm that installation data were
removed.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

TEMPLATES = Path(__file__).resolve().parents[2] / ".github" / "ISSUE_TEMPLATE"
FORMS = sorted(p for p in TEMPLATES.glob("*.yml") if p.name != "config.yml")
TYPES = {"markdown", "textarea", "input", "dropdown", "checkboxes"}
# Keys GitHub's form schema allows per element type; a misspelt key (validation instead of
# validations) would otherwise silently make a required field optional.
ELEMENT_KEYS = {"type", "id", "attributes", "validations"}
ATTRIBUTES = {
    "markdown": {"value"},
    "textarea": {"label", "description", "placeholder", "value", "render"},
    "input": {"label", "description", "placeholder", "value"},
    "dropdown": {"label", "description", "multiple", "options", "default"},
    "checkboxes": {"label", "description", "options"},
}
FORM_KEYS = {"name", "description", "body", "assignees", "labels", "title", "type", "projects"}
# Labels the forms may use; they exist in the repository (a missing one is silently dropped).
LABELS = {"bug", "beta", "installation", "analysis-feedback"}


def load(path: Path) -> Any:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_there_are_forms() -> None:
    assert [p.name for p in FORMS] == ["1-bug.yml", "2-analysis-feedback.yml", "3-installation.yml"]


@pytest.mark.parametrize("path", FORMS, ids=lambda p: p.name)
def test_form_follows_the_schema(path: Path) -> None:
    form = load(path)
    assert set(form) <= FORM_KEYS
    assert isinstance(form["name"], str)
    assert form["name"]
    assert isinstance(form["description"], str)
    assert form["description"]
    assert set(form["labels"]) <= LABELS
    ids: list[str] = []
    for element in form["body"]:
        assert element["type"] in TYPES
        assert set(element) <= ELEMENT_KEYS
        attrs = element["attributes"]
        assert set(attrs) <= ATTRIBUTES[element["type"]], attrs
        if "validations" in element:
            assert element["type"] != "markdown"
            assert set(element["validations"]) == {"required"}
            assert isinstance(element["validations"]["required"], bool)
        if element["type"] == "markdown":
            assert "id" not in element
            assert isinstance(attrs["value"], str)
            continue
        assert isinstance(attrs["label"], str)
        assert attrs["label"]
        if "id" in element:
            ids.append(element["id"])
        if element["type"] == "dropdown":
            options = attrs["options"]
            # YAML turns a bare Yes, No or None into a bool or null: GitHub rejects the form.
            assert options
            assert all(isinstance(o, str) for o in options), options
            assert len(options) == len(set(options))
        if element["type"] == "checkboxes":
            for option in attrs["options"]:
                assert set(option) <= {"label", "required"}
                assert isinstance(option["label"], str)
                assert isinstance(option.get("required", False), bool)
    assert len(ids) == len(set(ids))


def test_form_names_are_unique() -> None:
    names = [load(f)["name"] for f in FORMS]
    assert len(names) == len(set(names))


@pytest.mark.parametrize("path", FORMS, ids=lambda p: p.name)
def test_form_requires_the_privacy_confirmation(path: Path) -> None:
    form = load(path)
    privacy = [e for e in form["body"] if e.get("id") == "privacy"]
    assert len(privacy) == 1
    assert privacy[0]["type"] == "checkboxes"
    assert all(o.get("required") is True for o in privacy[0]["attributes"]["options"])
    assert "public" in form["body"][0]["attributes"]["value"]


def test_config_turns_off_blank_issues_and_sends_security_reports_away() -> None:
    config = load(TEMPLATES / "config.yml")
    assert config["blank_issues_enabled"] is False
    urls = [link["url"] for link in config["contact_links"]]
    assert "https://github.com/xomtra/xomtra/security/advisories/new" in urls
    assert all(u.startswith("https://") for u in urls)
