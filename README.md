# Internship monitor

Checks three internship-tracker repos every morning and reports postings that
weren't there yesterday, starring target firms.

- [northwesternfintech/2027QuantInternships](https://github.com/northwesternfintech/2027QuantInternships)
- [speedyapply/2027-SWE-College-Jobs](https://github.com/speedyapply/2027-SWE-College-Jobs)
- [vanshb03/Summer2027-Internships](https://github.com/vanshb03/Summer2027-Internships)

## How it works

A posting is identified by its apply URL, the only key that is stable across
all three formats (one repo has no dates, another rewrites a relative "age"
column daily). Each run diffs today's URLs against `seen_urls.json` from the
previous run and writes `digest.md`.

## Reliability

- **Retries:** network errors, timeouts, HTTP 429 and 5xx are retried with
  exponential backoff. Other 4xx errors fail immediately.
- **Format-change detection:** a source that parses to zero URLs, or drops
  below 50% of its previous count, is treated as broken, not as delistings.
- **Safe failure:** a broken source keeps its old baseline, other sources still
  run, a webhook alert is sent, and the job exits non-zero so the Actions run
  shows as failed.

## Tests

```
pip install -r requirements-dev.txt
pytest
```

Tests run offline against trimmed copies of the real READMEs in
`tests/fixtures/`. CI runs them on every push, and the daily job runs them
before the scraper.

## Setup

1. Push this repo to GitHub (private is fine).
2. Optional: add a Discord or Slack incoming webhook as the repo secret
   `WEBHOOK_URL`.
3. Actions tab -> "Daily internship check" -> Run workflow once. The first run
   seeds the baseline and reports nothing.
