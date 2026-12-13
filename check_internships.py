#!/usr/bin/env python3
"""
Daily internship monitor for three GitHub tracker READMEs.

How it works
- A "new posting" is an apply URL not seen on the previous run. URLs are the
  only stable key across all three trackers: northwesternfintech has no date
  column, and speedyapply rewrites its relative "age" column every day, so a
  text diff would flag every row as new.
- State lives in seen_urls.json, committed back to the repo by the workflow.
- A source seen for the first time is seeded silently (no flood of alerts).

Failure handling
- Fetches are retried with exponential backoff on network errors, timeouts,
  HTTP 429 and 5xx. Other 4xx errors (e.g. 404 after a repo renames its
  branch) are not retried, because retrying cannot fix them.
- A health check catches silent format changes: if a source suddenly yields no
  URLs, or far fewer than last time, the scraper is treated as broken.
- A broken source keeps its previous baseline, so fixing the scraper does not
  produce a flood of false "new" postings the next day.
- Any failure sends an alert to the webhook and exits non-zero, so the GitHub
  Actions run is marked failed (and GitHub emails the repo owner).

Standard library only, so the scheduled job needs no pip install.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from html import unescape
from typing import Callable

# label -> raw README URL and parsing options.
# northwesternfintech groups rows under "## Company" headings, so the heading
# is the only place the company name appears.
SOURCES: dict[str, dict] = {
    "quant (northwesternfintech)": {
        "url": "https://raw.githubusercontent.com/northwesternfintech/2027QuantInternships/main/README.md",
        "section_is_company": True,
    },
    "swe (speedyapply)": {
        "url": "https://raw.githubusercontent.com/speedyapply/2027-SWE-College-Jobs/main/README.md",
        "section_is_company": False,
    },
    "all (vanshb03)": {
        "url": "https://raw.githubusercontent.com/vanshb03/Summer2027-Internships/dev/README.md",
        "section_is_company": False,
    },
}

# Target firms, matched as whole words so "sig" does not match "Design".
TARGETS = [
    "jane street", "citadel", "hudson river trading", "hrt", "susquehanna",
    "sig", "five rings", "optiver", "jump trading", "de shaw", "d. e. shaw",
    "tower research", "imc", "drw", "point72", "cubist", "two sigma",
    "arrowstreet", "aquatic",
]
TARGET_RE = re.compile(
    r"(?<![a-z0-9])(" + "|".join(re.escape(t) for t in TARGETS) + r")(?![a-z0-9])",
    re.I,
)

# Health check: a source that drops below this fraction of its previous URL
# count is treated as a format change, not a mass delisting.
MIN_RATIO = 0.5

# Links that are never postings: badges, tracker nav, community links.
JUNK_HOST = re.compile(
    r"(i\.imgur\.com|img\.shields\.io|github\.com|githubusercontent\.com|"
    r"speedyapply\.com|simplify\.jobs|simplifyjobs|cvrve\.me|"
    r"buymeacoffee|linkedin\.com/in|discord\.gg|discord\.com|forms\.gle|"
    r"chromewebstore\.google\.com)",
    re.I,
)
URL_RE = re.compile(r"https?://[^\s\"'<>)\]]+")
TAG_RE = re.compile(r"<[^>]+>")
# speedyapply links each company name to its homepage: <a href=...><strong>X</strong></a>.
# Those are not postings; keep the name, drop the link.
COMPANY_LINK_RE = re.compile(r"<a href=\"[^\"]*\">\s*<strong>(.*?)</strong>\s*</a>", re.I)
HEADING_RE = re.compile(r"^##\s+(.+?)\s*$")

RETRY_STATUS = {429, 500, 502, 503, 504}


class ScraperError(Exception):
    """A source could not be fetched or parsed reliably."""


# ---------- fetching ----------

def fetch(
    url: str,
    attempts: int = 3,
    base_delay: float = 2.0,
    opener: Callable = urllib.request.urlopen,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    """GET a URL, retrying transient failures with exponential backoff."""
    last_err: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "internship-monitor"})
            with opener(req, timeout=30) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code not in RETRY_STATUS:
                raise ScraperError(f"HTTP {e.code} for {url} (not retried)") from e
            last_err = e
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last_err = e
        if attempt < attempts:
            sleep(base_delay * 2 ** (attempt - 1))
    raise ScraperError(f"failed after {attempts} attempts: {last_err}")


# ---------- parsing ----------

def normalize(url: str) -> str:
    """Drop tracking params (utm_*, gh_src) but keep identifying ones (gh_jid)."""
    url = url.rstrip(".,);]")
    if "?" not in url:
        return url
    base, _, query = url.partition("?")
    kept = [p for p in query.split("&") if p and not p.lower().startswith(("utm_", "gh_src"))]
    return base + ("?" + "&".join(kept) if kept else "")


def is_target(text: str) -> bool:
    return bool(TARGET_RE.search(text))


def context_for(line: str, section: str | None = None) -> str:
    """Turn a raw table row into a readable one-liner."""
    txt = unescape(TAG_RE.sub(" ", line))
    txt = re.sub(r"https?://\S+", "", txt)
    txt = txt.replace("|", " · ").replace("↳", "").replace("✅", "")
    txt = re.sub(r"[\[\]()]", " ", txt)
    txt = re.sub(r"(\s*·\s*)+", " · ", txt)
    txt = re.sub(r"\s+", " ", txt).strip(" ·-")
    if section:
        txt = f"{section} · {txt}" if txt else section
    return txt[:160]


def extract(readme: str, section_is_company: bool = False) -> dict[str, str]:
    """Map normalized apply URL -> readable context line."""
    found: dict[str, str] = {}
    section: str | None = None
    for line in readme.splitlines():
        heading = HEADING_RE.match(line)
        if heading:
            section = heading.group(1)
            continue
        if "**Website**" in line:  # northwesternfintech company homepage, not a posting
            continue
        line = COMPANY_LINK_RE.sub(r"\1", line)
        for raw in URL_RE.findall(line):
            if JUNK_HOST.search(raw):
                continue
            ctx = context_for(line, section if section_is_company else None)
            found.setdefault(normalize(raw), ctx)
    return found


def check_health(label: str, current: dict, previous: dict | None) -> None:
    """Raise ScraperError if the parse looks like a silent format change."""
    if not current:
        raise ScraperError(f"{label}: parsed 0 posting URLs (format change?)")
    if previous and len(current) < MIN_RATIO * len(previous):
        raise ScraperError(
            f"{label}: URL count fell from {len(previous)} to {len(current)} (format change?)"
        )


def diff(previous: dict, current: dict) -> dict:
    return {u: ctx for u, ctx in current.items() if u not in previous}


# ---------- output ----------

def render_digest(today: str, new_by_source: dict, failures: list[str]) -> str:
    lines = [f"# New internship postings: {today}", ""]
    total = sum(len(v) for v in new_by_source.values())
    if not total:
        lines.append("_No new postings today._")
        lines.append("")
    for label, fresh in new_by_source.items():
        lines.append(f"## {label} ({len(fresh)})")
        for url, ctx in fresh.items():
            star = " ⭐" if is_target(ctx) else ""
            lines.append(f"- {ctx}{star}\n  {url}")
        lines.append("")
    if failures:
        lines.append("## ⚠️ Scraper problems")
        lines.extend(f"- {f}" for f in failures)
        lines.append("")
    return "\n".join(lines)


def webhook_payload(hook: str, text: str) -> dict:
    """Discord and Slack use different keys and length limits."""
    if "discord" in hook:
        return {"content": text[:1900]}
    return {"text": text[:3500]}


def post_webhook(hook: str, text: str, opener: Callable = urllib.request.urlopen,
                 sleep: Callable[[float], None] = time.sleep, attempts: int = 3) -> None:
    data = json.dumps(webhook_payload(hook, text)).encode()
    last_err: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            req = urllib.request.Request(hook, data=data, headers={"Content-Type": "application/json"})
            with opener(req, timeout=20):
                return
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last_err = e
            if attempt < attempts:
                sleep(2.0 * 2 ** (attempt - 1))
    print(f"[warn] webhook failed: {last_err}", file=sys.stderr)


# ---------- main loop ----------

def load_state(path: str) -> dict:
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    return {}


def run(
    sources: dict,
    state_path: str,
    digest_path: str,
    hook: str | None,
    fetch_fn: Callable[[str], str] = fetch,
    post_fn: Callable[[str, str], None] = post_webhook,
    today: str | None = None,
) -> int:
    """One monitor pass. Returns 0 on success, 1 if any source failed."""
    today = today or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    state = load_state(state_path)
    new_by_source: dict[str, dict] = {}
    failures: list[str] = []
    seeded: list[str] = []

    for label, cfg in sources.items():
        previous = state.get(label)
        try:
            current = extract(fetch_fn(cfg["url"]), cfg.get("section_is_company", False))
            check_health(label, current, previous)
        except ScraperError as e:
            failures.append(str(e) if str(e).startswith(label) else f"{label}: {e}")
            continue  # keep the old baseline for this source
        if previous is None:
            seeded.append(label)  # first time seeing this source: seed silently
        else:
            fresh = diff(previous, current)
            if fresh:
                new_by_source[label] = fresh
        state[label] = current

    with open(state_path, "w") as f:
        json.dump(state, f, indent=1, ensure_ascii=False)

    digest = render_digest(today, new_by_source, failures)
    if seeded:
        digest += "\n_Seeded baseline for: " + ", ".join(seeded) + "_\n"
    with open(digest_path, "w") as f:
        f.write(digest + "\n")
    print(digest)

    if hook:
        if new_by_source:
            post_fn(hook, digest)
        if failures:
            post_fn(hook, "⚠️ Internship monitor problem:\n" + "\n".join(f"- {f}" for f in failures))

    return 1 if failures else 0


def main() -> int:
    return run(
        SOURCES,
        state_path=os.environ.get("STATE_FILE", "seen_urls.json"),
        digest_path=os.environ.get("DIGEST_FILE", "digest.md"),
        hook=os.environ.get("WEBHOOK_URL") or None,
    )


if __name__ == "__main__":
    raise SystemExit(main())
