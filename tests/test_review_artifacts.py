import copy
import re
from pathlib import Path
from html.parser import HTMLParser

import pytest

from foxforge.denkit import TOKENS, css
from foxforge import review_artifacts
from foxforge.plan_schema import validate_plan
from foxforge.review_artifacts import render_html, write_artifacts


TASK = {"id": "task-1", "repository": "owner/project", "issue_number": 12, "base_sha": "a" * 40}
CRITERION = "The result remains safe."
PLAN = {
    "schema_version": 1,
    "summary": "Review <the> change & its boundaries.",
    "acceptance_criteria": [CRITERION],
    "assumptions": ["Assume <b>bold</b> stays inert."],
    "unknowns": ["Whether <script>alert(1)</script> is escaped."],
    "subtasks": [{"id": "review", "title": "Review", "description": "Inspect the candidate.",
                  "capability": "code.review", "depends_on": [],
                  "acceptance_criteria": [CRITERION], "owned_paths": ["docs/a.md"],
                  "validation": ["Run the tests."]}],
}
TELEMETRY = {"configured_model": "plan-file", "routed_via": None}


def hostile_plan():
    bad = '"><img src=x onerror=alert(1)><script>x</script>'
    plan = copy.deepcopy(PLAN)
    plan["summary"] = "S" + bad
    plan["assumptions"] = ["A" + bad]
    plan["unknowns"] = ["U" + bad]
    plan["acceptance_criteria"] = ["C" + bad]
    plan["subtasks"] = [
        {"id": "first", "title": "T" + bad, "description": "D" + bad, "capability": "code.review", "depends_on": [],
         "acceptance_criteria": ["C" + bad], "owned_paths": ["P" + bad], "validation": ["V" + bad]},
        {"id": "second", "title": "T2", "description": "D2", "capability": "code.review", "depends_on": ["first"],
         "acceptance_criteria": ["C" + bad], "owned_paths": [], "validation": []},
    ]
    return plan


class Structure(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags, self.attrs = [], []

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        self.attrs.extend((tag, name, value) for name, value in attrs)


def parse(document):
    parser = Structure()
    parser.feed(document)
    return parser


def csp(document):
    match = re.search(r'http-equiv="Content-Security-Policy" content="([^"]*)"', document)
    return dict(part.strip().split(" ", 1) for part in match.group(1).split(";"))


def test_denkit_has_the_complete_v01_palette():
    assert TOKENS == {
        "midnight": "#0B1423", "slate": "#25384B", "mint": "#97E7CA",
        "coral": "#F68D91", "amber": "#F5AD66", "cream": "#F7F5E9",
        "raised": "#142335", "border": "#36495D", "muted": "#AFC0D1",
        "critical": "#EF5261",
    }
    stylesheet = css()
    assert all(value in stylesheet for value in TOKENS.values())
    assert "prefers-reduced-motion" in stylesheet and ":focus-visible" in stylesheet


def test_primary_denkit_color_pairs_meet_wcag_aa_contrast():
    def luminance(value: str) -> float:
        channels = [int(value[index:index + 2], 16) / 255 for index in (1, 3, 5)]
        channels = [channel / 12.92 if channel <= .04045 else ((channel + .055) / 1.055) ** 2.4
                    for channel in channels]
        return .2126 * channels[0] + .7152 * channels[1] + .0722 * channels[2]

    def ratio(foreground: str, background: str) -> float:
        lighter, darker = sorted((luminance(foreground), luminance(background)), reverse=True)
        return (lighter + .05) / (darker + .05)

    pairs = [
        (TOKENS["cream"], TOKENS["midnight"]),
        (TOKENS["cream"], TOKENS["raised"]),
        (TOKENS["cream"], TOKENS["slate"]),
        (TOKENS["muted"], TOKENS["raised"]),
        (TOKENS["midnight"], TOKENS["coral"]),
        (TOKENS["midnight"], TOKENS["mint"]),
        (TOKENS["midnight"], TOKENS["amber"]),
    ]
    assert all(ratio(foreground, background) >= 4.5 for foreground, background in pairs)


def test_html_review_is_portable_accessible_and_escapes_plan_content():
    document = render_html(TASK, PLAN, {"configured_model": 'model"><script>x</script>', "routed_via": None})
    assert "Awaiting human review" in document
    assert "authorizes no implementation" in document
    assert "Content-Security-Policy" in document
    assert "https://" not in document and "<script" not in document
    assert "Review &lt;the&gt; change &amp; its boundaries." in document
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in document
    assert 'model&quot;&gt;&lt;script&gt;x&lt;/script&gt;' in document


def test_fixtures_are_schema_valid():
    assert validate_plan(PLAN) is PLAN
    validate_plan(hostile_plan())


def test_every_subtask_field_is_rendered_inside_its_card():
    document = render_html(TASK, PLAN, TELEMETRY)
    card = document[document.index('<article class="task">'):document.index("</article>")]
    for heading in ("Acceptance criteria", "Owned paths", "Validation"):
        assert f"<h4>{heading}</h4>" in card
    assert "<code>docs/a.md</code>" in card and "<li class=\"prose\">Run the tests.</li>" in card
    assert CRITERION in card


def test_empty_subtask_lists_render_explicitly_and_consistently():
    plan = copy.deepcopy(PLAN)
    plan["subtasks"][0].update(owned_paths=[], validation=[])
    card = render_html(TASK, plan, TELEMETRY)
    card = card[card.index('<article class="task">'):card.index("</article>")]
    assert card.count("None recorded.") == 2


def test_hostile_content_is_inert_in_every_dynamic_field():
    document = render_html({**TASK, "id": 'x"><b>', "repository": "o/<i>r", "issue_number": "1<u>"},
                           hostile_plan(), {"configured_model": 'm"><svg onload=1>', "routed_via": "<iframe>"})
    parsed = parse(document)
    assert not {"script", "img", "svg", "iframe", "b", "i", "u", "object", "embed", "link", "form"} & set(parsed.tags)
    assert parsed.tags.count("a") == 1  # only the fixed skip link
    assert not [attr for attr in parsed.attrs if attr[1].startswith("on") or attr[1] in {"src", "srcset", "style"}]
    assert document.count("&lt;img src=x onerror=alert(1)&gt;") >= 8
    for token in ("&lt;iframe&gt;", "&lt;svg onload=1&gt;", "&lt;i&gt;r"):
        assert token in document
    assert "http://" not in document and "https://" not in document


def test_csp_directives_are_restrictive():
    policy = csp(render_html(TASK, PLAN, TELEMETRY))
    assert policy == {"default-src": "'none'", "style-src": "'unsafe-inline'", "img-src": "data:",
                      "base-uri": "'none'", "form-action": "'none'"}


def test_multiline_prose_is_preserved_selectively_and_escaped():
    plan = copy.deepcopy(PLAN)
    plan["subtasks"][0]["description"] = "Line one\n\n    indented <b>\nünï 日本語 🦊"
    document = render_html(TASK, plan, TELEMETRY)
    assert '<p class="prose">Line one\n\n    indented &lt;b&gt;\nünï 日本語 🦊</p>' in document
    stylesheet = css()
    assert ".prose { white-space: pre-wrap; }" in stylesheet and "overflow-wrap: anywhere" in stylesheet
    assert "white-space: pre-wrap" not in stylesheet.replace(".prose { white-space: pre-wrap; }", "")


def test_stylesheet_lets_grid_and_flex_children_shrink():
    stylesheet = css()
    assert stylesheet.count("minmax(0, 1fr)") == 3 and "min-width: 0" in stylesheet
    assert "minmax(min(13rem, 100%), 1fr)" in stylesheet
    assert "overflow-x: hidden" not in stylesheet and "overflow: hidden" not in stylesheet


def test_maximum_length_schema_valid_plan_renders_every_item():
    plan = copy.deepcopy(PLAN)
    criteria = [f"criterion {n} " + "x" * 1900 for n in range(32)]
    plan["acceptance_criteria"] = criteria
    plan["subtasks"] = [{"id": f"t{n}", "title": "T" * 4000, "description": "D" * 4000, "capability": "code.review",
                         "depends_on": [f"t{m}" for m in range(n)] if n else [], "acceptance_criteria": criteria,
                         "owned_paths": ["/".join(["p" * 40] * 12)[:512]] * 64, "validation": ["v" * 2000] * 32}
                        for n in range(24)]
    validate_plan(plan)
    document = render_html(TASK, plan, TELEMETRY)
    assert document.count('<article class="task">') == 24 and document.count("<code>") > 24 * 64


def test_write_artifacts_reports_success_and_writes_all_files(tmp_path):
    assert write_artifacts(tmp_path, TASK, PLAN, {"commit": "a" * 40}, TELEMETRY) == []
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "model-telemetry.json", "plan.html", "plan.json", "plan.md", "repository-discovery.json"]


def test_html_render_failure_is_isolated_and_reported(tmp_path, monkeypatch):
    def broken(*args):
        raise KeyError("secret-token-value")
    monkeypatch.setattr(review_artifacts, "render_html", broken)
    assert write_artifacts(tmp_path, TASK, PLAN, {}, TELEMETRY) == ["html_render_failed"]
    assert (tmp_path / "plan.json").is_file() and (tmp_path / "plan.md").is_file()
    assert not (tmp_path / "plan.html").exists() and not list(tmp_path.glob("*.tmp"))


def test_html_filesystem_failure_is_isolated_and_leaves_no_partial_file(tmp_path, monkeypatch):
    original = Path.replace
    def failing(self, target):
        if Path(target).name == "plan.html":
            raise OSError("disk full")
        return original(self, target)
    monkeypatch.setattr(Path, "replace", failing)
    assert write_artifacts(tmp_path, TASK, PLAN, {}, TELEMETRY) == ["html_write_failed"]
    assert not (tmp_path / "plan.html").exists() and not list(tmp_path.glob("*.tmp"))


def test_interrupted_html_write_preserves_prior_document(tmp_path, monkeypatch):
    (tmp_path / "plan.html").write_text("previous valid document", encoding="utf-8")
    monkeypatch.setattr(review_artifacts.os, "fsync", lambda fd: (_ for _ in ()).throw(OSError("interrupted")))
    with pytest.raises(review_artifacts.PresentationArtifactError):
        review_artifacts.write_html_atomic(tmp_path / "plan.html", TASK, PLAN, TELEMETRY)
    assert (tmp_path / "plan.html").read_text(encoding="utf-8") == "previous valid document"
    assert not list(tmp_path.glob("*.tmp"))


def test_required_artifact_failure_still_propagates(tmp_path, monkeypatch):
    def broken(*args):
        raise OSError("required write failed")
    monkeypatch.setattr(review_artifacts, "atomic_json", broken)
    with pytest.raises(OSError):
        write_artifacts(tmp_path, TASK, PLAN, {}, TELEMETRY)
    assert not (tmp_path / "plan.html").exists()
