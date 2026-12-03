"""Check the README against the files shipped with the project (FP-DOC-2)."""

import re
from pathlib import Path
from urllib.parse import unquote, urlsplit


ROOT = Path(__file__).resolve().parents[2]
README = ROOT / "README.md"
ISSUE_FORMS = ROOT / ".github" / "ISSUE_TEMPLATE"


def local_links(markdown):
    paths = set()
    for target in re.findall(r"\[[^\]\n]*\]\(([^)\s]+)\)", markdown):
        url = urlsplit(target)
        if url.path and not url.scheme and not url.netloc:
            paths.add(unquote(url.path))
    return paths


def test_readme_local_links_resolve():
    links = local_links(README.read_text(encoding="utf-8"))
    missing = sorted(path for path in links if not (ROOT / path).exists())
    assert not missing, f"README links to missing paths: {missing}"


def test_document_index_links_each_audit_form():
    readme = README.read_text(encoding="utf-8")
    index = readme.split("## Document Index\n", 1)[1].split("\n## ", 1)[0]
    forms = {path.relative_to(ROOT).as_posix() for path in ISSUE_FORMS.glob("bug_report_*.yml")}
    assert forms, "No audit forms in the project tree"
    assert forms <= local_links(index), "The Document Index must link to each shipped audit form"
