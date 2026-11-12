"""Item 7 — what makes two readings the same posting.

Source posting ID first, canonical URL second, title/company/location as the
documented fallback (app/scraping/identity.py).
"""
import pytest

from app.scraping.identity import Identity, canonical_url, identity_of, source_posting_id, text_key

UUID = "2f0e1a3c-9b7d-4c1e-8a55-0123456789ab"


# ---------------------------------------------------------------------------
# 1. The source's own posting ID
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://boards.greenhouse.io/acme/jobs/4012345", "greenhouse:4012345"),
        ("https://job-boards.greenhouse.io/acme/jobs/4012345?gh_src=abc", "greenhouse:4012345"),
        ("https://boards.greenhouse.io/embed/job_app?for=acme&token=4012345", "greenhouse:4012345"),
        # A company's own careers site embedding a Greenhouse board.
        ("https://careers.acme.com/open-roles/senior-engineer?gh_jid=4012345", "greenhouse:4012345"),
        (f"https://jobs.lever.co/acme/{UUID}", f"lever:{UUID}"),
        (f"https://jobs.lever.co/acme/{UUID.upper()}/apply?lever-source=x", f"lever:{UUID}"),
        (f"https://jobs.eu.lever.co/acme/{UUID}", f"lever:{UUID}"),
        (f"https://jobs.ashbyhq.com/acme/{UUID}/application", f"ashby:{UUID}"),
        ("https://apply.workable.com/acme/j/1a2B3C4D5E/", "workable:1A2B3C4D5E"),
        ("https://jobs.smartrecruiters.com/Acme/743999912345678-senior-engineer", "smartrecruiters:743999912345678"),
        ("https://acme.wd5.myworkdayjobs.com/en-US/External/job/Berlin/Senior-Engineer_R-12345", "workday:acme:R-12345"),
        ("https://acme.wd1.myworkdayjobs.com/Careers/job/Remote/Data-Lead_JR100234-1", "workday:acme:JR100234-1"),
        ("https://acme.teamtailor.com/jobs/1234567-senior-engineer", "teamtailor:acme:1234567"),
        ("https://acme.bamboohr.com/careers/45", "bamboohr:acme:45"),
        ("https://acme.bamboohr.com/jobs/view.php?id=45", "bamboohr:acme:45"),
        ("https://acme.jobs.personio.de/job/123456?language=en", "personio:acme:123456"),
        ("https://www.linkedin.com/jobs/view/senior-engineer-at-acme-3812345678/", "linkedin:3812345678"),
        ("https://www.linkedin.com/jobs/view/3812345678", "linkedin:3812345678"),
        ("https://de.indeed.com/viewjob?jk=0123456789ABCDEF&from=serp", "indeed:0123456789abcdef"),
    ],
)
def test_known_systems_yield_their_posting_id(url, expected):
    assert source_posting_id(url) == expected
    assert identity_of(url=url, title="Whatever") == Identity("id", f"id:{expected}")


@pytest.mark.parametrize(
    "url",
    [
        "https://boards.greenhouse.io/acme",                      # the board, not a posting
        "https://boards.greenhouse.io/acme/jobs/",                # no ID
        "https://jobs.lever.co/acme",                             # the board
        "https://jobs.lever.co/acme/not-a-uuid",
        "https://apply.workable.com/acme/",
        "https://acme.wd5.myworkdayjobs.com/en-US/External",      # a listing
        "https://acme.teamtailor.com/jobs",
        "https://www.linkedin.com/company/acme/jobs/",
        "https://www.indeed.com/jobs?q=engineer",
        "https://jobs.example.com/jobs/4012345",                  # unknown system: no guessing
        "https://jobs.example.com/job?id=77",
        "not a url", "", "javascript:alert(1)",
    ],
)
def test_no_id_is_guessed_where_the_pattern_is_not_unmistakable(url):
    assert source_posting_id(url) == ""


def test_the_id_survives_everything_else_about_the_url_changing():
    first = identity_of(url="https://boards.greenhouse.io/acme/jobs/4012345")
    renamed = identity_of(url="https://careers.acme.com/jobs/staff-engineer-renamed?gh_jid=4012345&utm_source=x")
    assert first == renamed
    assert first != identity_of(url="https://boards.greenhouse.io/acme/jobs/4012346")


# ---------------------------------------------------------------------------
# 2. The canonical URL
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "variant",
    [
        "https://jobs.example.com/jobs/1001",
        "HTTPS://Jobs.Example.COM/jobs/1001",
        "https://jobs.example.com/jobs/1001/",
        "https://jobs.example.com:443/jobs/1001",
        "https://jobs.example.com/jobs/1001#apply",
        "https://jobs.example.com/jobs/1001?utm_source=newsletter&utm_campaign=x",
        "https://jobs.example.com/jobs/1001?fbclid=abc&gclid=def&_hsenc=g",
        "https://jobs.example.com/jobs/1001;jsessionid=A1B2C3",
        "https://jobs.example.com/jobs/1001?PHPSESSID=deadbeef",
        "  https://jobs.example.com/jobs/1001  ",
    ],
)
def test_addresses_of_the_same_page_are_one_identity(variant):
    assert canonical_url(variant) == "https://jobs.example.com/jobs/1001"
    assert identity_of(url=variant) == Identity("url", "url:https://jobs.example.com/jobs/1001")


def test_parameters_that_may_select_content_are_kept_and_ordered():
    a = canonical_url("https://jobs.example.com/job?id=77&lang=en&utm_medium=email")
    b = canonical_url("https://jobs.example.com/job?lang=en&id=77")
    assert a == b == "https://jobs.example.com/job?id=77&lang=en"
    # Never dropped: such a parameter may be the posting's own reference.
    assert canonical_url("https://jobs.example.com/job?ref=77") != canonical_url("https://jobs.example.com/job?ref=78")
    assert canonical_url("https://jobs.example.com/job?source=a") != canonical_url("https://jobs.example.com/job")


@pytest.mark.parametrize(
    "a, b",
    [
        ("https://jobs.example.com/jobs/1001", "https://jobs.example.com/jobs/1002"),
        ("https://jobs.example.com/jobs/1001", "http://jobs.example.com/jobs/1001"),
        ("https://jobs.example.com/jobs/1001", "https://jobs.example.com:8443/jobs/1001"),
        ("https://jobs.example.com/Jobs/1001", "https://jobs.example.com/jobs/1001"),  # paths are case-sensitive
        ("https://jobs.example.com/", "https://careers.example.com/"),
    ],
)
def test_different_pages_stay_different(a, b):
    assert canonical_url(a) and canonical_url(b) and canonical_url(a) != canonical_url(b)


@pytest.mark.parametrize("value", ["", "not a url", "/jobs/1", "javascript:alert(1)", "mailto:jobs@example.com", "https://", "http://[bad"])
def test_non_links_have_no_canonical_form(value):
    assert canonical_url(value) == ""


# ---------------------------------------------------------------------------
# 3. The fallback
# ---------------------------------------------------------------------------

def test_without_a_link_identity_is_title_company_and_location():
    posting = identity_of(title="Senior Engineer", company="Acme", location="Berlin")
    assert posting == Identity("text", "text:senior engineer|acme|berlin")
    assert not posting.is_link
    # Wording differences that are not differences.
    assert posting == identity_of(title="  senior   ENGINEER ", company="ACME", location="berlin")
    assert posting == identity_of(title="Ｓenior Engineer", company="Acme", location="Berlin")  # full-width S
    # A link that is not a link falls back too.
    assert posting == identity_of(url="javascript:void(0)", title="Senior Engineer", company="Acme", location="Berlin")


def test_fallback_limits_are_what_the_documentation_says():
    base = dict(title="Senior Engineer", company="Acme", location="Berlin")
    # Indistinguishable without a link: tracked as one.
    assert identity_of(**base) == identity_of(**base)
    # Any of the three differing makes it another posting.
    assert identity_of(**base) != identity_of(**{**base, "location": "Paris"})
    assert identity_of(**base) != identity_of(**{**base, "company": "Globex"})
    assert identity_of(**base) != identity_of(**{**base, "title": "Senior Engineer II"})


def test_a_link_always_beats_the_wording():
    # Same title, company and location — two links, two postings.
    one = identity_of(url="https://jobs.example.com/jobs/1", title="Engineer", company="Acme", location="Berlin")
    two = identity_of(url="https://jobs.example.com/jobs/2", title="Engineer", company="Acme", location="Berlin")
    assert one != two and one.is_link and two.is_link
    # Same link — one posting, whatever the title says now.
    renamed = identity_of(url="https://jobs.example.com/jobs/1", title="Staff Engineer", company="Acme", location="Remote")
    assert one == renamed


def test_text_key_separates_its_parts():
    assert text_key("A", "B C", "") != text_key("A B", "C", "")
    assert text_key("Engineer") == "engineer||"
