import hashlib
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import gspread
import requests

# --- CONFIGURATION ---
SIMPLIFY_URL = (
    "https://raw.githubusercontent.com/SimplifyJobs/New-Grad-Positions/"
    "dev/.github/scripts/listings.json"
)
SEEN_FILE = Path("seen_jobs.json")

# Add or remove company board slugs (found in each company's careers URL)
GREENHOUSE_COMPANIES = ["stripe", "airbnb", "databricks", "figma", "discord", "coinbase"]
LEVER_COMPANIES = ["palantir", "netflix", "zoox", "plaid"]
ASHBY_COMPANIES = ["openai", "ramp", "linear", "vercel", "notion", "anthropic"]

# Title filters for raw ATS boards (SimplifyJobs is already pre-filtered for new grads)
INCLUDE_TITLE = re.compile(
    r"\b(software|swe|backend|frontend|full[\s-]?stack|developer|engineer|member of technical staff)\b",
    re.IGNORECASE,
)
EXCLUDE_TITLE = re.compile(
    r"\b(senior|sr\.?|staff|principal|lead|manager|director|vp|head|intern|internship|co-op|ii|iii|iv|v|architect|security|sales|solutions|support|qa|test|data scientist|product)\b",
    re.IGNORECASE,
)
NEW_GRAD_SIGNAL = re.compile(
    r"\b(new grad|university|early career|entry[\s-]?level|graduate|2026|2027|junior|associate|i\b|1\b)\b",
    re.IGNORECASE,
)
US_LOCATION = re.compile(
    r"\b(united states|usa|u\.s\.|remote|san francisco|new york|nyc|seattle|austin|boston|chicago|los angeles|mountain view|palo alto|menlo park|washington,?\s*dc|atlanta|denver|dallas|san jose|sunnyvale|cupertino|ca|ny|wa|tx|ma|il|va|co|ga|nc|nj|pa|md)\b",
    re.IGNORECASE,
)
NON_US_EXCLUDE = re.compile(
    r"\b(uk|united kingdom|london|canada|toronto|vancouver|montreal|india|bengaluru|bangalore|hyderabad|germany|berlin|munich|france|paris|ireland|dublin|singapore|australia|sydney|japan|tokyo|poland|warsaw|brazil|mexico|europe|emea|apac)\b",
    re.IGNORECASE,
)


def make_job_id(company: str, title: str, url: str) -> str:
    clean_url = url.split("?")[0].rstrip("/").lower()
    raw = f"{company.strip().lower()}|{title.strip().lower()}|{clean_url}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def is_us_location(location: str) -> bool:
    if not location:
        return False
    if NON_US_EXCLUDE.search(location) and not re.search(r"\b(united states|usa|u\.s\.)\b", location, re.I):
        return False
    return bool(US_LOCATION.search(location))


def is_new_grad_swe(title: str, require_ng_signal: bool = True) -> bool:
    if not INCLUDE_TITLE.search(title) or EXCLUDE_TITLE.search(title):
        return False
    if require_ng_signal and not NEW_GRAD_SIGNAL.search(title):
        return False
    return True


def fetch_simplify() -> list[dict]:
    jobs = []
    try:
        resp = requests.get(SIMPLIFY_URL, timeout=20)
        resp.raise_for_status()
        for item in resp.json():
            if not item.get("active") or not item.get("is_visible", True):
                continue
            locations = ", ".join(item.get("locations", []))
            if not is_us_location(locations):
                continue
            title = item.get("title", "")
            category = item.get("category", "")
            if "Software" not in category and not INCLUDE_TITLE.search(title):
                continue
            url = item.get("url", "")
            if not url:
                continue
            jobs.append({
                "company": item.get("company_name", "Unknown"),
                "title": title,
                "location": locations,
                "url": url,
                "source": "SimplifyJobs",
            })
    except Exception as e:
        print(f"[SimplifyJobs] Error: {e}")
    return jobs


def fetch_greenhouse() -> list[dict]:
    jobs = []
    for slug in GREENHOUSE_COMPANIES:
        try:
            url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs"
            resp = requests.get(url, timeout=15)
            if resp.status_code != 200:
                continue
            for item in resp.json().get("jobs", []):
                title = item.get("title", "")
                loc = (item.get("location") or {}).get("name", "")
                if is_new_grad_swe(title) and is_us_location(loc):
                    jobs.append({
                        "company": slug.capitalize(),
                        "title": title,
                        "location": loc,
                        "url": item.get("absolute_url", ""),
                        "source": "Greenhouse",
                    })
        except Exception as e:
            print(f"[Greenhouse:{slug}] Error: {e}")
    return jobs


def fetch_lever() -> list[dict]:
    jobs = []
    for slug in LEVER_COMPANIES:
        try:
            url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
            resp = requests.get(url, timeout=15)
            if resp.status_code != 200:
                continue
            for item in resp.json():
                title = item.get("text", "")
                loc = (item.get("categories") or {}).get("location", "")
                if is_new_grad_swe(title) and is_us_location(loc):
                    jobs.append({
                        "company": slug.capitalize(),
                        "title": title,
                        "location": loc,
                        "url": item.get("hostedUrl", ""),
                        "source": "Lever",
                    })
        except Exception as e:
            print(f"[Lever:{slug}] Error: {e}")
    return jobs


def fetch_ashby() -> list[dict]:
    jobs = []
    for slug in ASHBY_COMPANIES:
        try:
            url = f"https://api.ashbyhq.com/posting-api/job-board/{slug}"
            resp = requests.get(url, timeout=15)
            if resp.status_code != 200:
                continue
            for item in resp.json().get("jobs", []):
                title = item.get("title", "")
                loc = item.get("location", "")
                if is_new_grad_swe(title) and is_us_location(loc):
                    jobs.append({
                        "company": slug.capitalize(),
                        "title": title,
                        "location": loc,
                        "url": item.get("jobUrl", ""),
                        "source": "Ashby",
                    })
        except Exception as e:
            print(f"[Ashby:{slug}] Error: {e}")
    return jobs


def send_discord_alerts(new_jobs: list[dict]) -> None:
    webhook_url = os.environ.get("DISCORD_WEBHOOK_URL")
    if not webhook_url or not new_jobs:
        return

    # Discord allows up to 10 embeds per webhook request
    for i in range(0, len(new_jobs), 10):
        batch = new_jobs[i : i + 10]
        embeds = [
            {
                "title": f"{j['company']} — {j['title']}",
                "url": j["url"],
                "color": 0x2ECC71,
                "fields": [
                    {"name": "Location", "value": j["location"] or "US", "inline": True},
                    {"name": "Source", "value": j["source"], "inline": True},
                ],
            }
            for j in batch
        ]
        resp = requests.post(webhook_url, json={"embeds": embeds}, timeout=15)
        if resp.status_code == 429:
            retry_after = resp.json().get("retry_after", 2)
            time.sleep(retry_after)
            requests.post(webhook_url, json={"embeds": embeds}, timeout=15)
        time.sleep(0.5)


def append_to_google_sheet(new_jobs: list[dict]) -> None:
    creds_json = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")
    sheet_id = os.environ.get("GOOGLE_SHEET_ID")
    if not creds_json or not sheet_id or not new_jobs:
        return

    gc = gspread.service_account_from_dict(json.loads(creds_json))
    worksheet = gc.open_by_key(sheet_id).sheet1
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    # Matches schema: Date Added | Company | Role | URL | Source | Status
    rows = [
        [today, j["company"], j["title"], j["url"], f"Script ({j['source']})", "New"]
        for j in new_jobs
    ]
    worksheet.append_rows(rows, value_input_option="USER_ENTERED")


def main() -> None:
    first_run = not SEEN_FILE.exists()
    seen_ids: set[str] = set(json.loads(SEEN_FILE.read_text())) if not first_run else set()

    all_jobs = (
        fetch_simplify()
        + fetch_greenhouse()
        + fetch_lever()
        + fetch_ashby()
    )

    new_jobs = []
    for job in all_jobs:
        job_id = make_job_id(job["company"], job["title"], job["url"])
        if job_id not in seen_ids:
            seen_ids.add(job_id)
            new_jobs.append(job)

    # Persist updated seen IDs
    SEEN_FILE.write_text(json.dumps(sorted(seen_ids), indent=2))

    if first_run:
        print(f"Initial seed complete: recorded {len(seen_ids)} existing jobs without alerting.")
        return

    if not new_jobs:
        print("No new jobs found.")
        return

    print(f"Found {len(new_jobs)} new jobs.")
    send_discord_alerts(new_jobs)
    append_to_google_sheet(new_jobs)


if __name__ == "__main__":
    main()