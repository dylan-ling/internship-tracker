"""Offline tests for check_internships.py.

Fixtures in tests/fixtures/ are trimmed copies of the real tracker READMEs
(saved Dec 2026), so no test touches the network.
"""

import json
import urllib.error
from pathlib import Path

import pytest

import check_internships as m

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name: str) -> str:
    return (FIXTURES / f"{name}.md").read_text()


# ---------- normalize / is_target ----------

@pytest.mark.parametrize("raw, expected", [
    ("https://x.com/job/1?utm_source=gh&utm_medium=x", "https://x.com/job/1"),
    ("https://x.com/job/1?gh_jid=42&gh_src=abc", "https://x.com/job/1?gh_jid=42"),
    ("https://x.com/job/1).", "https://x.com/job/1"),
    ("https://x.com/job/1", "https://x.com/job/1"),
])
def test_normalize(raw, expected):
    assert m.normalize(raw) == expected


@pytest.mark.parametrize("text, expected", [
    ("Jane Street · QT", True),
    ("SIG · Quant Trading Intern", True),
    ("Jump Trading · SWE", True),
    ("Product Design Intern", False),        # "sig" inside "Design"
    ("Signal Processing Intern", False),     # "sig" inside "Signal"
    ("Simco Software Intern", False),        # "imc" must not match inside words
    ("Jump to bottom", False),               # bare "jump" is not a target
])
def test_is_target_uses_word_boundaries(text, expected):
    assert m.is_target(text) is expected


# ---------- extract: one test per tracker format ----------

def test_quant_rows_carry_company_from_heading():
    urls = m.extract(fixture("northwesternfintech"), section_is_company=True)
    akuna = {u: c for u, c in urls.items() if "akunacapital" in u}
    assert len(akuna) == 8  # QD, QR, 5 SWE links, HW
    assert all(c.startswith("Akuna Capital") for c in akuna.values())
    jane = [c for u, c in urls.items() if "janestreet.com/join-jane-street/position" in u]
    assert len(jane) == 5 and all(m.is_target(c) for c in jane)


def test_quant_skips_company_website_links():
    urls = m.extract(fixture("northwesternfintech"), section_is_company=True)
    assert not any("careers#careers" in u for u in urls)
    assert not any("open-roles" in u for u in urls)  # Jane Street **Website** line


def test_swe_skips_company_homepages_and_badges():
    urls = m.extract(fixture("speedyapply"))
    assert "https://www.salesforce.com" not in urls
    assert not any("imgur" in u or "speedyapply.com" in u for u in urls)
    assert any("salesforce.wd12.myworkdayjobs.com" in u for u in urls)
    salesforce = next(c for u, c in urls.items() if "salesforce.wd12" in u)
    assert salesforce.startswith("Salesforce")


def test_all_tracker_keeps_redirect_links_and_drops_nav():
    urls = m.extract(fixture("vanshb03"))
    assert urls and all("go.vansh.nyc" in u for u in urls)
    assert "https://go.vansh.nyc/1YR?s=y" in urls


# ---------- health check ----------

def test_health_rejects_empty_parse():
    with pytest.raises(m.ScraperError, match="0 posting URLs"):
        m.check_health("src", {}, None)


def test_health_rejects_sharp_drop():
    prev = {f"u{i}": "" for i in range(40)}
    with pytest.raises(m.ScraperError, match="fell from 40 to 5"):
        m.check_health("src", {f"u{i}": "" for i in range(5)}, prev)


def test_health_allows_normal_churn():
    prev = {f"u{i}": "" for i in range(40)}
    m.check_health("src", {f"u{i}": "" for i in range(35)}, prev)


# ---------- fetch retries ----------

class FakeResponse:
    def __init__(self, body: str):
        self.body = body.encode()

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def make_opener(outcomes):
    """Each call pops the next outcome: an exception to raise or a body to return."""
    calls = []

    def opener(req, timeout):
        calls.append(req.full_url)
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return FakeResponse(outcome)

    return opener, calls


def http_error(code):
    return urllib.error.HTTPError("https://x", code, "err", {}, None)


def test_fetch_retries_transient_errors_then_succeeds():
    opener, calls = make_opener([urllib.error.URLError("dns"), http_error(503), "ok"])
    sleeps = []
    assert m.fetch("https://x", opener=opener, sleep=sleeps.append) == "ok"
    assert len(calls) == 3
    assert sleeps == [2.0, 4.0]  # exponential backoff


def test_fetch_gives_up_after_max_attempts():
    opener, calls = make_opener([TimeoutError()] * 3)
    with pytest.raises(m.ScraperError, match="after 3 attempts"):
        m.fetch("https://x", opener=opener, sleep=lambda s: None)
    assert len(calls) == 3


def test_fetch_does_not_retry_404():
    opener, calls = make_opener([http_error(404)])
    with pytest.raises(m.ScraperError, match="HTTP 404"):
        m.fetch("https://x", opener=opener, sleep=lambda s: None)
    assert len(calls) == 1


# ---------- end-to-end runs ----------

SOURCES = {
    "quant": {"url": "quant", "section_is_company": True},
    "all": {"url": "all", "section_is_company": False},
}

NEW_JANE_ROW = "|QT2|[✅ ](https://www.janestreet.com/join-jane-street/position/9999999999/?utm_source=x)|\n"


class Harness:
    """Runs the monitor against in-memory READMEs and records webhook posts."""

    def __init__(self, tmp_path):
        self.state = tmp_path / "seen_urls.json"
        self.digest = tmp_path / "digest.md"
        self.pages = {"quant": fixture("northwesternfintech"), "all": fixture("vanshb03")}
        self.posts = []

    def fetch(self, url):
        page = self.pages[url]
        if isinstance(page, Exception):
            raise page
        return page

    def run(self, sources=SOURCES, hook="https://discord.com/api/webhooks/test"):
        return m.run(sources, str(self.state), str(self.digest), hook,
                     fetch_fn=self.fetch, post_fn=lambda h, t: self.posts.append(t),
                     today="2026-12-13")


def test_first_run_seeds_silently(tmp_path):
    h = Harness(tmp_path)
    assert h.run() == 0
    assert h.posts == []
    assert set(json.loads(h.state.read_text())) == {"quant", "all"}


def test_detects_only_the_new_posting_and_stars_target(tmp_path):
    h = Harness(tmp_path)
    h.run()
    h.pages["quant"] = h.pages["quant"].replace("|FPGA|", NEW_JANE_ROW + "|FPGA|")
    assert h.run() == 0
    assert len(h.posts) == 1
    digest = h.digest.read_text()
    assert "position/9999999999/" in digest
    assert "utm_source" not in digest
    assert "Jane Street · QT2 ⭐" in digest
    assert digest.count("\n- ") == 1  # exactly one new posting


def test_no_changes_means_no_webhook(tmp_path):
    h = Harness(tmp_path)
    h.run()
    assert h.run() == 0
    assert h.posts == []
    assert "No new postings today" in h.digest.read_text()


def test_adding_a_source_later_does_not_flood(tmp_path):
    h = Harness(tmp_path)
    h.run(sources={"quant": SOURCES["quant"]})
    assert h.run() == 0  # "all" is new: seeded, not reported
    assert h.posts == []


def test_format_change_alerts_and_keeps_baseline(tmp_path):
    h = Harness(tmp_path)
    h.run()
    before = json.loads(h.state.read_text())["all"]
    h.pages["all"] = "# README redesigned\nNo tables here anymore.\n"
    assert h.run() == 1  # non-zero exit marks the Actions run as failed
    assert json.loads(h.state.read_text())["all"] == before
    assert any("all: parsed 0 posting URLs" in p for p in h.posts)
    assert "Scraper problems" in h.digest.read_text()


def test_one_failed_source_does_not_block_the_others(tmp_path):
    h = Harness(tmp_path)
    h.run()
    h.pages["all"] = m.ScraperError("HTTP 404 for all (not retried)")
    h.pages["quant"] = h.pages["quant"].replace("|FPGA|", NEW_JANE_ROW + "|FPGA|")
    assert h.run() == 1
    assert any("9999999999" in p for p in h.posts)  # new posting still reported
    assert any("HTTP 404" in p for p in h.posts)    # and the failure alerted


def test_webhook_payload_matches_service():
    assert m.webhook_payload("https://discord.com/api/webhooks/1", "x" * 5000) == {"content": "x" * 1900}
    assert m.webhook_payload("https://hooks.slack.com/services/1", "x" * 5000) == {"text": "x" * 3500}
