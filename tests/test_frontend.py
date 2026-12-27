"""The window page shows names as text: none of its script builds HTML from
strings. File names, collection mod names and error messages come from
Nexus and collection authors; a name such as <img src=x onerror=...> parsed
as HTML would run script with the window's whole API."""
import re
from pathlib import Path

import pytest

FRONTEND = Path(__file__).resolve().parent.parent / "frontend"

# assigning or inserting HTML, and inline event handlers written in strings
BUILDS_HTML = re.compile(
    r"\.(?:innerHTML|outerHTML)\s*\+?=|insertAdjacentHTML|document\.write"
    r"|createContextualFragment|\bon[a-z]+\s*=\s*\\?['\"]")


@pytest.mark.parametrize("script", sorted(FRONTEND.glob("*.js")), ids=lambda p: p.name)
def test_script_builds_no_html_from_strings(script):
    source = script.read_text(encoding="utf-8")
    assert [m.group() for m in BUILDS_HTML.finditer(source)] == []


@pytest.mark.parametrize("line", [
    "list.innerHTML = rows;", "list.innerHTML += row;", "el.outerHTML = x;",
    "el.insertAdjacentHTML('beforeend', x);", "document.write(x);",
    "'<button onclick=\"go()\">'", "'<img onerror=\\'x\\'>'",
])
def test_the_check_finds_html(line):
    assert BUILDS_HTML.search(line)


@pytest.mark.parametrize("line", [
    "el.textContent = name;", "button.onclick = () => go();",
    "button.addEventListener('click', go);", "list.replaceChildren(...rows);",
])
def test_the_check_passes_text(line):
    assert not BUILDS_HTML.search(line)
