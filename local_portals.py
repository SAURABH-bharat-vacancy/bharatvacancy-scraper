"""Runs the portals that refuse data-centre IPs from a home connection in India instead.

Coal India, NTPC, BSF, BPCL and several state commissions answer 403 or refuse the
connection when asked from GitHub Actions or from Bluehost, but load fine from a normal
Indian broadband line. This script fetches them from the user's own PC and sends the result
through the same ingest path as every other scraper, so rows dedupe against the ones the
other pipelines add.

It needs very little AI quota:
  * the text of each page is remembered, and only lines that were not on the page last time
    are looked at, so an unchanged page costs nothing and a changed one costs a few lines;
  * those lines go to the AI extractor when a provider answers, and otherwise to the
    rule-based reader in rule_extract.py, so the run still adds rows with no API keys at all.

Meant to be started by a Windows scheduled task (see install_local_task.ps1).
Secrets are read from a git-ignored .env file next to this script, never from the repo.

truststore makes Python use the Windows certificate store. Several of these sites send an
incomplete certificate chain, which Python's own bundle rejects but Windows (like a browser)
completes by itself, so certificate verification stays ON.
"""
import os
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))  # so the sibling scraper modules import however the script is started
# A Windows console/log file defaults to cp1252 and would crash on characters in some titles.
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def load_env(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip())


load_env(HERE / ".env")
os.environ.setdefault("ANTHROPIC_API_KEY", "unset")  # the client object needs a value; that tier is skipped when it fails

import truststore  # noqa: E402

truststore.inject_into_ssl()

from extract_jobs_ai import extract_jobs  # noqa: E402
from ingest_client import post_jobs  # noqa: E402
from rule_extract import looks_like_notice, rule_based_jobs  # noqa: E402
from tier1_batch import fetch_page_text, MIN_USEFUL_TEXT_LENGTH  # noqa: E402

# Free Groq tiers allow few tokens per minute, so the AI only gets the new lines, capped.
EXTRACT_MAX_CHARS = 10000
PAUSE_AFTER_AI_CALL_SECONDS = 45
POST_BATCH = 10
STATE_DIR = HERE / ".page-state"

# (portal_name, organization, url, category). Names match the other pipelines so a notice
# found by two of them is stored once.
PORTALS = [
    ("Coal India", "Coal India Limited", "https://www.coalindia.in/career-cil/jobs-coal-india/", "PSU"),
    ("NTPC", "NTPC Limited", "https://careers.ntpc.co.in/recruitment/", "PSU"),
    ("BSF", "Border Security Force", "https://rectt.bsf.gov.in/", "Police"),
    ("BPCL", "Bharat Petroleum Corporation Limited", "https://www.bharatpetroleum.in/careers/job-openings", "PSU"),
    ("BPSC", "Bihar Public Service Commission", "https://bpsc.bihar.gov.in/", "State"),
    ("Punjab PSC", "Punjab Public Service Commission", "https://ppsc.gov.in/", "State"),
    ("JKPSC", "Jammu and Kashmir Public Service Commission", "https://jkpsc.nic.in/", "State"),
    ("Assam PSC", "Assam Public Service Commission", "https://apsc.nic.in/", "State"),
    # Added 2026-10-28: loaded fine from home while the Bluehost job stayed silent for weeks.
    # (EPFO moved to epfo.gov.in and renders its list by script, so it runs in headless_portals.py.)
    ("ONGC", "Oil and Natural Gas Corporation", "https://www.ongcindia.com/web/eng/career/recruitment-notice", "PSU"),
    ("Rajasthan PSC", "Rajasthan Public Service Commission", "https://rpsc.rajasthan.gov.in/", "State"),
    # Added 2027-01-02: the www. address now answers 400; the bare domain works.
    ("Indian Coast Guard", "Indian Coast Guard", "https://indiancoastguard.gov.in/", "Defence"),
]

CATCH_UP_SINCE = "2026-11-01"
_LINK_END = re.compile(r"(\[https?://[^\]\s]+\])")
_ISO_DATE = re.compile(r"(?<!\d)(20\d{2}-\d{2}-\d{2})(?!\d)")
_NUMERIC_DATE = re.compile(r"(?<!\d)(\d{1,2})[./-](\d{1,2})[./-](20\d{2})(?!\d)")
_NAMED_DATE = re.compile(r"(?<!\d)(\d{1,2})\s+([A-Za-z]{3,9})\.?,?\s+(20\d{2})")
_MONTH_NUMBERS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}


def _state_file(portal_name: str, suffix: str = ".seg.txt") -> Path:
    safe = "".join(c if c.isalnum() else "-" for c in portal_name.lower())
    return STATE_DIR / f"{safe}{suffix}"


def load_seen_lines(portal_name: str) -> set[str] | None:
    path = _state_file(portal_name)
    if not path.exists():
        return None
    return set(path.read_text(encoding="utf-8").splitlines())


def save_seen_lines(portal_name: str, lines: set[str]) -> None:
    STATE_DIR.mkdir(exist_ok=True)
    _state_file(portal_name).write_text("\n".join(sorted(lines)), encoding="utf-8")


def split_segments(text: str) -> list[str]:
    """One entry per link. Big pages arrive as a few enormous lines (PPSC and ONGC: ~170,000
    characters), so comparing whole lines marked everything "new" after any change while the AI
    only ever saw the first few thousand characters, i.e. the navigation menu. Split after every
    link instead."""
    return [s.strip() for s in _LINK_END.sub(r"\1\n", text).splitlines() if s.strip()]


def notice_candidates(lines: list[str]) -> list[str]:
    """Only lines that could be a notice (and the line after an unlinked one, which may hold its
    link), so the AI's small allowance is not spent on menus."""
    keep: set[int] = set()
    for i, line in enumerate(lines):
        if looks_like_notice(line):
            keep.add(i)
            if "[http" not in line and i + 1 < len(lines):
                keep.add(i + 1)
    return [line for i, line in enumerate(lines) if i in keep]


def dated_since(line: str, cutoff: str) -> bool:
    if any(iso >= cutoff for iso in _ISO_DATE.findall(line)):
        return True
    for d, m, y in _NUMERIC_DATE.findall(line):
        if f"{y}-{int(m):02d}-{int(d):02d}" >= cutoff:
            return True
    for d, mon, y in _NAMED_DATE.findall(line):
        month = _MONTH_NUMBERS.get(mon.lower()[:3])
        if month and f"{y}-{month:02d}-{int(d):02d}" >= cutoff:
            return True
    return False


def main() -> int:
    if not os.environ.get("INGEST_API_KEY"):
        print("INGEST_API_KEY missing: create a .env next to this file", file=sys.stderr)
        return 1

    print(f"=== local portal run {time.strftime('%Y-%m-%d %H:%M:%S')} ===")
    ai_available = True  # switched off for the rest of the run once every provider has refused

    for portal_name, organization, url, category in PORTALS:
        try:
            text = fetch_page_text(url)
        except Exception as e:
            print(f"[{portal_name}] failed to fetch {url}: {e}")
            continue

        if len(text) < MIN_USEFUL_TEXT_LENGTH:
            print(f"[{portal_name}] SKIPPED: content too short ({len(text)} chars), likely blocked")
            continue

        lines = split_segments(text)
        seen = load_seen_lines(portal_name)
        # A portal read under the old whole-line format: some of what it "saw" was never processed,
        # so take the notices dated recently once and mark the rest as read.
        catching_up = seen is None and _state_file(portal_name, ".txt").exists()
        new_lines = [line for line in lines if seen is None or line not in seen]
        candidates = notice_candidates(new_lines)
        if catching_up:
            candidates = [line for line in candidates if dated_since(line, CATCH_UP_SINCE)]
        print(f"[{portal_name}] {len(lines)} lines, {len(new_lines)} new, {len(candidates)} possible notices")
        if not candidates:
            if new_lines:
                save_seen_lines(portal_name, (seen or set()) | set(new_lines))
            continue

        # The AI sees as many candidates as fit; the others stay "unseen" for a later run. The
        # catch-up goes straight to the rules, which read every candidate at once.
        chunk, used = [], 0
        for line in candidates:
            if used + len(line) > EXTRACT_MAX_CHARS and chunk:
                break
            chunk.append(line)
            used += len(line) + 1

        jobs, unread, method = None, set(candidates) - set(chunk), "ai"
        if ai_available and not catching_up:
            try:
                jobs = extract_jobs("\n".join(chunk)[:EXTRACT_MAX_CHARS], portal_name, url, raise_on_failure=True)
            except RuntimeError as e:
                print(f"[{portal_name}] AI unavailable ({e}); using the rule-based reader")
                ai_available = False
        if jobs is None:
            # The catch-up can hold weeks of notices (Rajasthan PSC had ~250), so no 40 cap then.
            jobs = rule_based_jobs(candidates, url, limit=400 if catching_up else 40)
            unread, method = set(), "rules"
        handled_lines = [line for line in new_lines if line not in unread]

        for job in jobs:
            job["source_portal"] = portal_name
            job["category"] = category
            if not job.get("organization"):
                job["organization"] = organization
        print(f"[{portal_name}] {method}: {len(jobs)} notices found")

        # Small batches: the site reads new rows' PDFs while it inserts, so a large batch times out.
        failed_batches = 0
        for start in range(0, len(jobs), POST_BATCH):
            try:
                post_jobs(jobs[start:start + POST_BATCH], portal_name)
            except SystemExit:
                # post_jobs() exits when the site can't be reached or refuses the batch. Carry on:
                # the server often finishes a batch it was slow to answer.
                failed_batches += 1
        if failed_batches:
            # Not marked as seen, so the next run sends these again (inserted ones count as duplicates).
            print(f"[{portal_name}] {failed_batches} batch(es) unconfirmed, will retry next run")
            continue
        save_seen_lines(portal_name, (seen or set()) | set(handled_lines))

        if method == "ai":
            time.sleep(PAUSE_AFTER_AI_CALL_SECONDS)
    return 0


if __name__ == "__main__":
    sys.exit(main())
