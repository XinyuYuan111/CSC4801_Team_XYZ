"""A listing must describe one saved revision even if an edit commits mid-read."""

import re
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.services import applications, jobs, profiles


@pytest.fixture
def read_during_edit(db, run_in_context):
    # WAL lets the writer commit while the reader still holds its snapshot.
    assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"

    def interleave(read, before_select, edit):
        with ThreadPoolExecutor(max_workers=1) as pool:
            writer = None

            def before_statement(sql):
                nonlocal writer
                if writer is None and sql.lstrip().startswith(before_select):
                    writer = pool.submit(run_in_context, edit)
                    writer.result()

            db.set_trace_callback(before_statement)
            try:
                response = read()
            finally:
                db.set_trace_callback(None)
            assert writer is not None, f"The reader never reached {before_select}"
            # SQLite does not propagate exceptions raised inside a trace callback.
            writer.result()
        return response

    return interleave


def assert_match(response, marker, name, skills, score):
    assert response.status_code == 200
    rows = re.findall(r"<tr>(.*?)</tr>", response.get_data(as_text=True), re.S)
    row, = [row for row in rows if marker in row]
    assert f">{name}<" in row
    assert re.findall(r'<span class="pill">([^<]+)</span>', row) == skills
    assert int(re.search(r'<td class="score"[^>]*>(\d+)</td>', row)[1]) == score


def test_dashboard_keeps_job_title_skills_and_score_together(client, world, read_during_edit):
    ids = world()
    owner, job = ids["users"]["ana"], ids["jobs"]["backend"]
    jobs.update_job(owner, job, "Revision Python", "Python role", "Python")
    client.login("alice@test.local", "Password123!")

    def edit():
        jobs.update_job(owner, job, "Revision Rust", "Rust role", "Rust")

    page = read_during_edit(lambda: client.get("/dashboard"), "SELECT skill FROM job_skills", edit)
    marker = f'href="/jobs/{job}"'
    assert_match(page, marker, "Revision Python", ["python"], 100)
    assert_match(client.get("/dashboard"), marker, "Revision Rust", ["rust"], 0)


def test_applicants_keep_candidate_name_skills_and_score_together(client, world, read_during_edit):
    ids = world()
    alice, job = ids["users"]["alice"], ids["jobs"]["backend"]
    profiles.update_candidate_profile(alice, "Candidate Python", "Python")
    application = applications.apply_to_job(alice, job)
    client.login("ana@test.local", "Password123!")
    url = f"/jobs/{job}/applicants"

    def edit():
        profiles.update_candidate_profile(alice, "Candidate Rust", "Rust")

    page = read_during_edit(lambda: client.get(url), "SELECT skill FROM candidate_skills", edit)
    marker = f'action="/applications/{application}/status"'
    assert_match(page, marker, "Candidate Python", ["python"], 50)
    assert_match(client.get(url), marker, "Candidate Rust", ["rust"], 0)


def test_applicant_scores_match_the_job_in_the_heading(client, world, read_during_edit):
    ids = world()
    owner, job = ids["users"]["ana"], ids["jobs"]["backend"]
    jobs.update_job(owner, job, "Revision Python", "Python role", "Python")
    application = applications.apply_to_job(ids["users"]["alice"], job)
    client.login("ana@test.local", "Password123!")
    url = f"/jobs/{job}/applicants"

    def edit():
        jobs.update_job(owner, job, "Revision Rust", "Rust role", "Rust")

    earlier = read_during_edit(lambda: client.get(url), "SELECT skill FROM job_skills", edit)
    marker = f'action="/applications/{application}/status"'
    for page, title, score in ((earlier, "Revision Python", 100), (client.get(url), "Revision Rust", 0)):
        assert f"<h1>Applicants for {title}</h1>" in page.get_data(as_text=True)
        assert_match(page, marker, "Alice Chen", ["python", "sql"], score)
