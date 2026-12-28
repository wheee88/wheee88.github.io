#!/usr/bin/env python3
"""Append newly indexed publications to _data/publications.yml.

Queries OpenAlex for works by Hwanhee Cho (KRRI), cross-checks the ORCID
public record (0000-0002-4966-0099) for anything OpenAlex missed, and appends
papers that are not already in the data file. Existing entries are never
modified, so manual edits (titles, venues, months, highlight flags) are
preserved. Entries are matched by DOI when available, otherwise by
OpenAlex work id / ORCID put-code.

Every newly added paper also prepends a line to data/news.json
("YYYY.MM — Paper published in <venue>").

Run manually:  python3 scripts/update_publications.py
Run by CI:     .github/workflows/update-data.yml (weekly)

If a new paper does not appear within a few weeks of publication it is usually
because OpenAlex has not indexed it yet, or indexed it under a stray author
profile. In that case simply add the entry to _data/publications.yml by hand.

OpenAlex retired the old "polite pool" (mailto) in 2026 and now uses free API
keys. Without a key, requests share a tiny daily budget per network IP, and
GitHub-hosted runners share theirs with everyone else on that IP, so a weekly
run can suddenly get HTTP 429. The workflow passes the optional
OPENALEX_API_KEY secret (sent as an Authorization: Bearer header); either way,
requests are paced and 429/5xx responses are retried with Retry-After or
exponential backoff. Nothing is written unless the whole fetch succeeds, so a
failed run leaves the existing _data/publications.yml untouched.
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import yaml

# Optional OpenAlex API key (GitHub Actions secret OPENALEX_API_KEY). With a key
# the daily budget is $1 and is tied to the key instead of the runner's IP.
OPENALEX_API_KEY = os.environ.get("OPENALEX_API_KEY", "").strip()
USER_AGENT = "wheee88.github.io publication updater"

RETRYABLE_STATUS = {429, 500, 502, 503, 504}
MAX_ATTEMPTS = 6
MAX_WAIT_SECONDS = 120  # a longer wait (e.g. daily budget reset) is left for the next run
REQUEST_INTERVAL = 1.0  # seconds between requests; keyless limit is 10 requests/s

# OpenAlex author profiles for Hwanhee Cho.
# A5043946628 is the main profile linked to ORCID 0000-0002-4966-0099.
# A5015337744 is a stray "H. Cho" profile that holds a few of his papers mixed
# with papers from unrelated researchers; the name filter + exclude list below
# keep the unrelated ones out.
AUTHOR_IDS = ["A5043946628", "A5015337744"]

# OpenAlex work ids that match the name filter but belong to other people.
EXCLUDE_WORKS = {
    "W7117463295",  # Building Damage Assessment Captioning (remote sensing, UNIST)
    # Same-name "H. Cho" co-author papers from unrelated researchers:
    "W3043308624",  # Magnetic fabric ... Dadaepo Basin (geology, AGUFM 2014)
    "W2073813042",  # Magnetic field anisotropy based MR tractography (J. Magn. Reson. 2011)
    "W2085144041",  # 360° domain walls in NiFe/NiO film (J. Appl. Phys. 2000)
}

NAME_RE = re.compile(r"^hwan[\s-]?hee\s+cho$", re.I)
MONTHS = ["", "Jan.", "Feb.", "Mar.", "Apr.", "May", "Jun.",
          "Jul.", "Aug.", "Sep.", "Oct.", "Nov.", "Dec."]

DATA_FILE = Path(__file__).resolve().parent.parent / "_data" / "publications.yml"
NEWS_FILE = Path(__file__).resolve().parent.parent / "data" / "news.json"
ORCID_ID = "0000-0002-4966-0099"

HEADER = (
    "# Publication list rendered on the homepage (index.md).\n"
    "# Updated automatically by scripts/update_publications.py (weekly GitHub Action),\n"
    "# which appends newly indexed papers from OpenAlex (matched by ORCID profile).\n"
    "# Existing entries are matched by DOI / openalex id, so manual edits here\n"
    "# (titles, venues, months, highlight flags) are preserved.\n"
)


def _error_body(err):
    try:
        body = json.loads(err.read().decode("utf-8", "replace"))
        return body if isinstance(body, dict) else {}
    except Exception:
        return {}


def _retry_wait(err, body):
    """Seconds to wait from the Retry-After header, else the body's retryAfter."""
    retry_after = err.headers.get("Retry-After") if err.headers else None
    if retry_after:
        try:
            return max(0.0, float(retry_after))
        except ValueError:
            pass
    value = body.get("retryAfter")
    if isinstance(value, (int, float)):
        return max(0.0, float(value))
    return None


_last_request_at = 0.0


def fetch_json(url, headers, label="request"):
    """GET a JSON URL with pacing and retries for 429/5xx (Retry-After aware)."""
    global _last_request_at
    for attempt in range(1, MAX_ATTEMPTS + 1):
        pause = _last_request_at + REQUEST_INTERVAL - time.monotonic()
        if pause > 0:
            time.sleep(pause)
        _last_request_at = time.monotonic()
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as err:
            if err.code not in RETRYABLE_STATUS:
                raise
            body = _error_body(err)
            reason = body.get("reason", "")
            message = body.get("message", "")
            wait = _retry_wait(err, body)
            if wait is None:
                wait = min(60.0, 2.0 ** attempt)  # 2, 4, 8, ... seconds
            if attempt == MAX_ATTEMPTS or wait > MAX_WAIT_SECONDS:
                hint = ""
                if err.code == 429 and not OPENALEX_API_KEY and "api.openalex.org" in url:
                    hint = ("; no OPENALEX_API_KEY is set and the keyless daily budget is "
                            "shared per network IP — see https://openalex.org/settings/api-key")
                print(f"{label}: HTTP {err.code} {reason} {message}".rstrip()
                      + f"; giving up after {attempt} attempt(s) (wait {wait:.0f}s){hint}")
                raise
            print(f"{label}: HTTP {err.code} {reason}; retrying in {wait:g}s "
                  f"(attempt {attempt}/{MAX_ATTEMPTS})")
            time.sleep(wait)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as err:
            if attempt == MAX_ATTEMPTS:
                raise
            wait = min(30.0, 2.0 ** attempt)
            print(f"{label}: {err!r}; retrying in {wait:g}s (attempt {attempt}/{MAX_ATTEMPTS})")
            time.sleep(wait)


def fetch_works():
    headers = {"User-Agent": USER_AGENT}
    if OPENALEX_API_KEY:
        headers["Authorization"] = f"Bearer {OPENALEX_API_KEY}"
    print("OpenAlex: using OPENALEX_API_KEY." if OPENALEX_API_KEY
          else "OpenAlex: no OPENALEX_API_KEY set, calling keyless.")
    works = []
    for aid in AUTHOR_IDS:
        cursor = "*"
        while cursor:
            params = urllib.parse.urlencode({
                "filter": f"authorships.author.id:{aid}",
                "per-page": 50,
                "cursor": cursor,
                "select": "id,doi,title,publication_date,primary_location,authorships,type",
            })
            data = fetch_json(f"https://api.openalex.org/works?{params}", headers,
                              label=f"OpenAlex author {aid}")
            works.extend(data["results"])
            cursor = data["meta"].get("next_cursor")
    return works


def is_me(authorship):
    raw = (authorship.get("raw_author_name") or "").replace("‐", "-")
    display = authorship["author"]["display_name"].replace("‐", "-")
    return bool(NAME_RE.match(raw) or NAME_RE.match(display))


def initials(name):
    parts = name.replace("‐", "-").strip().split()
    return f"{parts[0][0]}. {parts[-1]}"


def to_entry(work):
    doi = (work.get("doi") or "").replace("https://doi.org/", "") or None
    year = int(work["publication_date"][:4])
    month = 0 if work["publication_date"].endswith("-01-01") else int(work["publication_date"][5:7])
    source = (work.get("primary_location") or {}).get("source") or {}
    authorships = work.get("authorships") or []
    entry = {
        "openalex": work["id"].replace("https://openalex.org/", ""),
        "title": (work.get("title") or "").replace("‐", "-"),
        "authors": ", ".join(initials(a["author"]["display_name"]) for a in authorships),
        "venue": source.get("display_name") or "",
        "year": year,
        "month": month,
        "date_label": (MONTHS[month] + " " if month else "") + str(year),
        "highlight": bool(authorships and is_me(authorships[0])),
    }
    if doi:
        entry["doi"] = doi
        entry["url"] = "https://doi.org/" + doi
    return entry


def norm_title(t):
    return re.sub(r"[^a-z0-9가-힣]", "", (t or "").lower())


# Belt and braces: the same three same-name-author papers, matched by title, in
# case OpenAlex re-indexes them under a new work id or ORCID gains a copy.
EXCLUDE_TITLES = frozenset(norm_title(t) for t in (
    "Magnetic fabric (anisotropy of magnetic susceptibility) constraints on "
    "emplacement mechanism of clastic dikes: an example from the Cretaceous "
    "Dadaepo Basin in SE Korea",
    "Magnetic field anisotropy based MR tractography",
    "Study of 360° domain walls in NiFe/NiO film by tip–sample interaction on "
    "magnetic force microscope",
))


def fetch_orcid_missing(known, known_titles):
    """Return entries from the ORCID public record whose DOI is unknown."""
    groups = fetch_json(
        f"https://pub.orcid.org/v3.0/{ORCID_ID}/works",
        {"Accept": "application/json", "User-Agent": USER_AGENT},
        label="ORCID works",
    ).get("group", [])

    added = []
    for g in groups:
        summaries = g.get("work-summary") or []
        if not summaries:
            continue
        s = summaries[0]
        doi = ""
        for eid in (g.get("external-ids") or {}).get("external-id", []):
            if eid.get("external-id-type") == "doi":
                doi = (eid.get("external-id-value") or "").lower()
                break
        put_code = f"orcid-{s.get('put-code')}"
        if (doi and doi in known) or put_code in known:
            continue
        title = (((s.get("title") or {}).get("title") or {}).get("value") or "").strip()
        if not title or norm_title(title) in known_titles:
            continue
        if norm_title(title) in EXCLUDE_TITLES:
            continue
        pdate = s.get("publication-date") or {}
        year = int(((pdate.get("year") or {}).get("value")) or 0)
        month = int(((pdate.get("month") or {}).get("value")) or 0)
        if not year:
            continue
        entry = {
            "openalex": put_code,  # dedup key for ORCID-only works
            "title": title,
            "authors": "",  # ORCID summaries carry no author list; fill by hand
            "venue": ((s.get("journal-title") or {}).get("value") or ""),
            "year": year,
            "month": month,
            "date_label": (MONTHS[month] + " " if month else "") + str(year),
            "highlight": False,
        }
        if doi:
            entry["doi"] = doi
            entry["url"] = "https://doi.org/" + doi
        added.append(entry)
        known.add(put_code)
        known_titles.add(norm_title(title))
        if doi:
            known.add(doi)
    return added


def push_news(new_entries):
    """Prepend one news line per newly added paper to data/news.json."""
    if not new_entries:
        return
    try:
        news = json.loads(NEWS_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        news = {"items": []}
    items = news.get("items", [])
    for e in sorted(new_entries, key=lambda x: (x.get("year", 0), x.get("month", 0))):
        venue = e.get("venue") or "a journal"
        date = f"{e['year']}.{e['month']:02d}" if e.get("month") else str(e["year"])
        items.insert(0, {
            "date": date,
            "en": f"Paper published in {venue}.",
            "ko": f"{venue}에 논문이 게재되었습니다.",
            "title": e.get("title", ""),
        })
    news["items"] = items[:30]
    NEWS_FILE.parent.mkdir(exist_ok=True)
    NEWS_FILE.write_text(json.dumps(news, ensure_ascii=False, indent=2) + "\n",
                         encoding="utf-8")
    print(f"Added {len(new_entries)} news item(s).")


def main():
    existing = yaml.safe_load(DATA_FILE.read_text()) or []
    known = set()
    for e in existing:
        if e.get("doi"):
            known.add(e["doi"].lower())
        if e.get("openalex"):
            known.add(e["openalex"])

    added = []
    for work in fetch_works():
        wid = work["id"].replace("https://openalex.org/", "")
        doi = (work.get("doi") or "").replace("https://doi.org/", "").lower()
        if wid in EXCLUDE_WORKS or wid in known or (doi and doi in known):
            continue
        if not work.get("title"):
            continue
        if not any(is_me(a) for a in work.get("authorships") or []):
            continue
        if norm_title(work.get("title")) in EXCLUDE_TITLES:
            continue
        entry = to_entry(work)
        added.append(entry)
        known.add(wid)
        if doi:
            known.add(doi)

    # Backstop: ORCID public record for anything OpenAlex has not indexed yet
    known_titles = {norm_title(e.get("title")) for e in existing}
    known_titles.update(norm_title(e.get("title")) for e in added)
    try:
        added.extend(fetch_orcid_missing(known, known_titles))
    except Exception as e:
        print(f"ORCID cross-check failed (non-fatal, OpenAlex result kept): {e!r}")

    if not added:
        print("No new publications found.")
        return

    merged = existing + added
    merged.sort(key=lambda e: (e.get("year", 0), e.get("month", 0)), reverse=True)
    with DATA_FILE.open("w") as f:
        f.write(HEADER)
        yaml.dump(merged, f, sort_keys=False, allow_unicode=True, width=1000)

    print(f"Added {len(added)} new publication(s):")
    for e in added:
        print(f"  - [{e['date_label']}] {e['title']}")

    push_news(added)


if __name__ == "__main__":
    sys.exit(main())
