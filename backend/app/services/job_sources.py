from datetime import datetime, timezone
from html import unescape
import re
import requests

HEADERS = {"User-Agent": "SkillBridge/1.0 (public internship listing sync)", "Accept": "application/json"}
COMPANY_NAMES = {
    "shopback-2": "ShopBack", "wayground": "Wayground",
    "csit": "Centre for Strategic Infocomm Technologies", "veeva": "Veeva Systems",
    "palantir": "Palantir Technologies", "woven-by-toyota": "Woven by Toyota",
    "getwingapp": "Wing Assistant", "studentprogram": "Esri",
}
SKILL_TERMS = ["Python", "Java", "JavaScript", "TypeScript", "React", "Node.js", "SQL", "MongoDB", "AWS", "GCP", "Azure", "Docker", "Kubernetes", "C++", "Go", "Rust", "Machine Learning", "Data Science", "Data Analysis", "TensorFlow", "PyTorch", "Figma", "HTML", "CSS", "Communication", "Research", "Excel"]
ROLE_TERMS = ("intern", "interns", "internship", "internships", "apprentice", "apprentices", "apprenticeship", "assistantship", "graduate programme", "graduate program", "early career", "early talent", "entry-level programme", "entry-level program", "entry level programme", "entry level program", "new grad", "student programme", "student program", "rotational program", "rotational programme")

def is_student_role(title):
    value = (title or "").lower()
    return any(re.search(r"(?<![A-Za-z0-9])" + re.escape(term) + r"(?![A-Za-z0-9])", value) for term in ROLE_TERMS)

def plain_text(value):
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]*>", " ", unescape(value or "")))).strip()

def mentioned_skills(description):
    text = description or ""
    return [term for term in SKILL_TERMS if re.search(r"(?<![A-Za-z0-9])" + re.escape(term) + r"(?![A-Za-z0-9])", text, re.IGNORECASE)]

def published_deadline(description):
    text = plain_text(description)
    date_patterns = [
        re.compile(r"\b(20\d{2})-(\d{1,2})-(\d{1,2})\b"),
        re.compile(r"\b(January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\.?\s+(\d{1,2})(?:st|nd|rd|th)?[,]?\s+(20\d{2})\b", re.I),
        re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\.?[,]?\s+(20\d{2})\b", re.I),
    ]
    for sentence in re.split(r"(?<=[.!?])\s+|[\r\n]+", text):
        if not re.search(r"application deadline|deadline|apply by|apply before|applications? (?:are )?(?:accepted|collected|due|close|closed|through|until)|closing date", sentence, re.I):
            continue
        for pattern in date_patterns:
            found = pattern.search(sentence)
            if not found:
                continue
            try:
                if found.re.pattern.startswith(r"\b(20"):
                    year, month, day = map(int, found.groups())
                elif found.re.pattern.startswith(r"\b(January"):
                    month_name, day, year = found.groups(); month = __import__("datetime").datetime.strptime(month_name[:3].title(), "%b").month; day = int(day); year = int(year)
                else:
                    day, month_name, year = found.groups(); month = __import__("datetime").datetime.strptime(month_name[:3].title(), "%b").month; day = int(day); year = int(year)
                return datetime(int(year), int(month), int(day), 23, 59, 59, tzinfo=timezone.utc)
            except (ValueError, TypeError):
                continue
    return None

def published_eligibility(description):
    text = plain_text(description)
    for sentence in re.split(r"(?<=[.!?])\s+|[\r\n]+", text):
        if re.search(r"eligibility|qualifications?|requirements?|currently enrolled|must be enrolled|who you are|what you bring", sentence, re.I):
            return sentence[:600]
    return None

def _base(title, company, source_url, application_url, source, source_id, location=None, description=None, deadline=None, stipend=None, duration=None, eligibility=None, category=None):
    description = plain_text(description)
    deadline = deadline or published_deadline(description)
    eligibility = eligibility or published_eligibility(description)
    return {
        "title": title, "company": COMPANY_NAMES.get(str(company).lower(), company),
        "description": description, "location": location, "required_skills": mentioned_skills(description),
        "application_url": application_url, "source_url": source_url, "source_provider": source,
        "source_id": str(source_id), "deadline": deadline, "stipend": stipend,
        "duration": duration, "eligibility": eligibility, "category": category,
        "active": True, "verified": True, "last_verified_at": datetime.now(timezone.utc),
    }

def fetch_greenhouse(board):
    url = f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs?content=true"
    r = requests.get(url, headers=HEADERS, timeout=20); r.raise_for_status()
    result = []
    for job in r.json().get("jobs", []):
        title = job.get("title", "")
        if not is_student_role(title): continue
        job_url = job.get("absolute_url")
        if not job_url: continue
        detail_url = f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{job.get('id')}?pay_transparency=true"
        detail_response = requests.get(detail_url, headers=HEADERS, timeout=20); detail_response.raise_for_status()
        detail = detail_response.json()
        ranges = detail.get("pay_input_ranges") or []
        stipend = None
        if ranges:
            first = ranges[0]
            if first.get("min_cents") is not None and first.get("max_cents") is not None:
                stipend = {"min": first["min_cents"] / 100, "max": first["max_cents"] / 100, "currency": first.get("currency_type"), "interval": None}
        departments = detail.get("departments") or job.get("departments") or []
        category = ", ".join(d.get("name", "") for d in departments if d.get("name")) or None
        result.append(_base(title, COMPANY_NAMES.get(board.lower(), detail.get("company_name") or board), job_url, job_url, "Greenhouse public job board", f"{board}:{job.get('id')}", (detail.get("location") or job.get("location") or {}).get("name"), detail.get("content") or job.get("content"), detail.get("application_deadline"), stipend, category=category))
    return result

def fetch_lever(site):
    url = f"https://api.lever.co/v0/postings/{site}?mode=json"
    r = requests.get(url, headers=HEADERS, timeout=20); r.raise_for_status()
    result = []
    for job in r.json():
        title = job.get("text", "")
        if not is_student_role(title): continue
        source_url = job.get("hostedUrl") or job.get("applyUrl")
        application_url = job.get("applyUrl") or job.get("hostedUrl")
        if not source_url or not application_url: continue
        cats = job.get("categories") or {}; salary = job.get("salaryRange") or {}
        stipend = None
        if salary.get("currency") and salary.get("min") is not None and salary.get("max") is not None:
            stipend = {"currency": salary["currency"], "interval": salary.get("interval"), "min": salary["min"], "max": salary["max"]}
        description = job.get("descriptionPlain") or job.get("description") or ""
        result.append(_base(title, site, source_url, application_url, "Lever public postings", f"{site}:{job.get('id')}", cats.get("location"), description, stipend=stipend, duration=cats.get("commitment"), category=cats.get("department") or cats.get("team")))
    return result

def sync_public_boards(database, greenhouse_boards, lever_sites, logger=None):
    stats = {"created": 0, "updated": 0, "skipped": 0, "errors": []}
    sources = [("Greenhouse public job board", greenhouse_boards, fetch_greenhouse), ("Lever public postings", lever_sites, fetch_lever)]
    for provider, slugs, fetcher in sources:
        for slug in slugs:
            try:
                items = fetcher(slug)
                database.internships.update_many({"source_provider": provider, "$or": [{"source_board": slug}, {"source_board": {"$exists": False}}]}, {"$set": {"active": False, "last_seen_at": datetime.now(timezone.utc)}})
                for item in items:
                    item["source_provider"] = provider; item["source_board"] = slug
                    item["last_verified_at"] = datetime.now(timezone.utc)
                    deadline = item.get("deadline")
                    if isinstance(deadline, str):
                        try:
                            parsed = datetime.fromisoformat(deadline.replace("Z", "+00:00"))
                            if parsed.tzinfo is None: parsed = parsed.replace(tzinfo=timezone.utc)
                            if parsed.hour == 0 and parsed.minute == 0 and parsed.second == 0: parsed = parsed.replace(hour=23, minute=59, second=59)
                            item["deadline"] = parsed
                        except ValueError: item["deadline"] = None
                    if item.get("deadline") and item["deadline"] < datetime.now(timezone.utc): item["active"] = False
                    legacy_id = item["source_id"].split(":", 1)[-1]
                    old = database.internships.find_one({"source_provider": provider, "source_id": {"$in": [item["source_id"], legacy_id]}})
                    if old:
                        database.internships.update_one({"_id": old["_id"]}, {"$set": item}); stats["updated"] += 1
                    else:
                        duplicate = database.internships.find_one({"application_url": item["application_url"], "active": True})
                        if duplicate:
                            database.internships.update_one({"_id": duplicate["_id"]}, {"$set": {"last_verified_at": item["last_verified_at"], "last_seen_at": item["last_verified_at"]}})
                            stats["skipped"] += 1
                            continue
                        database.internships.insert_one(item); stats["created"] += 1
            except Exception as exc:
                stats["errors"].append({"source": provider, "board": slug, "error": str(exc)})
                if logger: logger.exception("Internship feed sync failed for %s/%s", provider, slug)
    return stats
