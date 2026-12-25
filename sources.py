"""Fetch recent job postings from companies' official careers portals.

Each fetcher takes a company entry from companies.json and returns a list of Job
objects posted within the age window. Descriptions are filled lazily by
`load_description`, so only jobs that survive the cheap filters cost an extra request.
"""
from __future__ import annotations

import html
import json
import re
import threading
import time
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import requests

import config

UA = {"User-Agent": "Mozilla/5.0 (job-search-bot)", "Content-Type": "application/json"}
TIMEOUT = (10, 30)  # seconds to connect, seconds to wait for data
INDIA_COUNTRY_ID = "c4f78be1a8f14da0ab49ce1162348a5e"  # Workday's global reference id for India

session = requests.Session()
session.headers.update(UA)
_workday_slots = threading.Semaphore(1)  # one Workday company or description at a time; bursts trip its bot check
_adapter = requests.adapters.HTTPAdapter(pool_connections=64, pool_maxsize=32)
session.mount("https://", _adapter)


@dataclass
class Job:
    company: str
    careers_url: str
    title: str
    url: str
    location: str
    posted: datetime | None
    description: str = ""
    _detail: dict = field(default_factory=dict, repr=False)  # how to fetch the description later


def strip_html(text: str) -> str:
    text = html.unescape(text or "")
    text = re.sub(r"<(br|/p|/li|/div|/h\d)[^>]*>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"[ \t\xa0]+", " ", text).strip()


class WorkdayBlocked(Exception):
    """Workday's Cloudflare showed a bot check for this company; it waits for the next run."""


def _send(method, url, **kw):
    """Make a request, waiting and retrying if the site says we're going too fast."""
    is_workday = "myworkdayjobs.com" in url
    for attempt in range(6):
        r = session.request(method, url, timeout=TIMEOUT, **kw)
        # A 429 from Workday is a Cloudflare bot check (per company, not a rate limit); retrying only keeps us flagged.
        if is_workday and (r.status_code == 429 or r.headers.get("Cf-Mitigated") == "challenge"):
            raise WorkdayBlocked(f"blocked ({r.status_code})")
        if r.status_code != 429 or attempt == 5:
            break
        wait = r.headers.get("Retry-After", "")
        time.sleep(min(int(wait), 30) if wait.isdigit() else 3 + 4 * attempt)
    r.raise_for_status()
    return r.json()


def _get(url, **kw):
    return _send("GET", url, **kw)


def _post(url, body):
    return _send("POST", url, json=body)


def _iso(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


# --- Greenhouse ---------------------------------------------------------------

def greenhouse(c, cutoff):
    t = c["token"]
    jobs = []
    for j in _get(f"https://boards-api.greenhouse.io/v1/boards/{t}/jobs")["jobs"]:
        posted = _iso(j.get("first_published") or j.get("updated_at"))
        if posted and posted < cutoff:
            continue
        loc = (j.get("location") or {}).get("name") or ""
        jobs.append(Job(c["name"], c["careers_url"], j["title"], j["absolute_url"], loc, posted,
                        _detail={"kind": "greenhouse", "url": f"https://boards-api.greenhouse.io/v1/boards/{t}/jobs/{j['id']}"}))
    return jobs


# --- Lever ----------------------------------------------------------------------

def lever(c, cutoff):
    jobs = []
    for j in _get(f"https://api.lever.co/v0/postings/{c['token']}?mode=json"):
        posted = datetime.fromtimestamp(j["createdAt"] / 1000, tz=timezone.utc)
        if posted < cutoff:
            continue
        cats = j.get("categories") or {}
        locs = [cats.get("location") or ""] + (cats.get("allLocations") or [])
        if j.get("country") == "IN":
            locs.append("India")
        if j.get("workplaceType") == "remote":
            locs.append("Remote")
        desc = "\n".join([j.get("descriptionPlain") or ""] +
                         [l.get("text", "") + "\n" + strip_html(l.get("content", "")) for l in j.get("lists") or []] +
                         [j.get("additionalPlain") or ""])
        jobs.append(Job(c["name"], c["careers_url"], j["text"], j["hostedUrl"], " | ".join(filter(None, locs)), posted, desc))
    return jobs


# --- Ashby ----------------------------------------------------------------------

def ashby(c, cutoff):
    jobs = []
    for j in _get(f"https://api.ashbyhq.com/posting-api/job-board/{c['token']}")["jobs"]:
        if j.get("isListed") is False:
            continue
        posted = _iso(j.get("publishedAt"))
        if posted and posted < cutoff:
            continue
        locs = [j.get("location") or ""] + [s.get("location", "") for s in j.get("secondaryLocations") or []]
        country = (((j.get("address") or {}).get("postalAddress") or {}).get("addressCountry")) or ""
        locs.append(country)
        if j.get("isRemote") or j.get("workplaceType") == "Remote":
            locs.append("Remote")
        jobs.append(Job(c["name"], c["careers_url"], j["title"], j["jobUrl"], " | ".join(filter(None, locs)), posted,
                        j.get("descriptionPlain") or strip_html(j.get("descriptionHtml", ""))))
    return jobs


# --- SmartRecruiters ------------------------------------------------------------

def smartrecruiters(c, cutoff):
    t = c["token"]
    jobs, offset = [], 0
    while True:
        d = _get(f"https://api.smartrecruiters.com/v1/companies/{t}/postings",
                 params={"country": "in", "limit": 100, "offset": offset})
        for j in d["content"]:
            posted = _iso(j.get("releasedDate"))
            if posted and posted < cutoff:
                continue
            loc = j.get("location") or {}
            loc_s = " | ".join(filter(None, [loc.get("city"), loc.get("region"), "India" if loc.get("country") == "in" else loc.get("country"),
                                             "Remote" if loc.get("remote") else ""]))
            jobs.append(Job(c["name"], c["careers_url"], j["name"], f"https://jobs.smartrecruiters.com/{t}/{j['id']}", loc_s, posted,
                            _detail={"kind": "smartrecruiters", "url": f"https://api.smartrecruiters.com/v1/companies/{t}/postings/{j['id']}"}))
        offset += 100
        if offset >= d.get("totalFound", 0):
            return jobs


# --- Workday --------------------------------------------------------------------

def _workday_days(posted_on: str) -> int | None:
    s = (posted_on or "").lower()
    if "today" in s:
        return 0
    if "yesterday" in s:
        return 1
    m = re.search(r"(\d+)\+? days", s)
    return int(m.group(1)) if m else None


def _find_india_facet(facets):
    for f in facets or []:
        for v in f.get("values", []):
            if v.get("id") == INDIA_COUNTRY_ID or v.get("descriptor") == "India":
                return f.get("facetParameter"), v["id"]
            if "values" in v:  # nested facet groups
                found = _find_india_facet([v])
                if found:
                    return found[0] or f.get("facetParameter"), found[1]
    return None


# Workday's bot check trips on request volume, so each run asks as little as it can: a few companies with
# pauses between them, giving up after a few blocks in a row. The India filter of each company is saved.
WORKDAY_FILE = Path(__file__).parent / "workday_state.json"
_wd_state = json.loads(WORKDAY_FILE.read_text()) if WORKDAY_FILE.exists() else {}
_wd_state.setdefault("facets", {})   # company -> [facetParameter, id], or null when it has no India filter
_wd_state.setdefault("checked", {})  # company -> date of its last successful fetch
_wd_state.setdefault("tried", {})    # company -> time of its last attempt, blocked or not
_wd_lock = threading.Lock()
_wd_blocks = 0   # blocks in a row this run
_wd_last = None  # when the last Workday turn ended


class WorkdayStopped(WorkdayBlocked):
    """Not asked at all, because Workday had already blocked several requests in a row this run."""


def pick_workday(companies):
    """A few Workday companies per run, longest untried first.

    Ordered by attempt rather than success, so companies that keep getting blocked don't hold up the rest."""
    def last(c):
        return _wd_state["tried"].get(c["name"]) or _wd_state["checked"].get(c["name"], "")

    wd = sorted((c for c in companies if c["ats"] == "workday"), key=last)
    picked = {c["name"] for c in wd[:config.WORKDAY_PER_RUN]}
    return [c for c in companies if c["ats"] != "workday" or c["name"] in picked]


def unmark_workday(company):
    """Some of its descriptions didn't load, so check it again on the next run."""
    with _wd_lock:
        _wd_state["checked"].pop(company, None)
        _wd_state["tried"].pop(company, None)


def save_workday_state() -> None:
    WORKDAY_FILE.write_text(json.dumps(_wd_state, indent=1, sort_keys=True))


@contextmanager
def _workday_turn():
    """Wait for our turn and a pause since the last one; refuse once Workday has blocked us too often."""
    global _wd_blocks, _wd_last
    with _workday_slots:
        if _wd_blocks >= config.WORKDAY_MAX_BLOCKS:
            raise WorkdayStopped("stopped for this run")
        if _wd_last is not None:
            time.sleep(max(0, _wd_last + config.WORKDAY_PAUSE_SECONDS - time.monotonic()))
        try:
            yield
            _wd_blocks = 0
        except WorkdayBlocked:
            _wd_blocks += 1
            raise
        finally:
            _wd_last = time.monotonic()


def workday(c, cutoff, max_days):
    with _workday_turn():
        with _wd_lock:
            _wd_state["tried"][c["name"]] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        return _workday(c, cutoff, max_days)


def _workday(c, cutoff, max_days):
    host, tenant, site = c["host"], c["tenant"], c["site"]
    api = f"https://{host}/wday/cxs/{tenant}/{site}"
    if c["name"] in _wd_state["facets"]:
        facet = _wd_state["facets"][c["name"]]
    else:
        first = _post(f"{api}/jobs", {"limit": 20, "offset": 0, "searchText": "", "appliedFacets": {}})
        facet = _find_india_facet(first.get("facets"))
        with _wd_lock:
            _wd_state["facets"][c["name"]] = list(facet) if facet else None
    applied = {facet[0]: [facet[1]]} if facet else {}
    search = "" if facet else "India"

    jobs, offset, total = [], 0, 0
    while offset < 1000:
        try:
            d = _post(f"{api}/jobs", {"limit": 20, "offset": offset, "searchText": search, "appliedFacets": applied})
        except WorkdayBlocked:
            raise  # a partial list would be marked as checked
        except requests.RequestException:
            if not offset:
                with _wd_lock:  # maybe the saved filter went stale; look it up again next time
                    _wd_state["facets"].pop(c["name"], None)
                raise
            break  # keep the pages we already have
        posts = d.get("jobPostings") or []
        recent = 0
        for j in posts:
            days = _workday_days(j.get("postedOn"))
            if days is None or days > max_days:
                continue
            recent += 1
            path = j["externalPath"]
            jobs.append(Job(c["name"], c["careers_url"], j["title"], f"{c['careers_url']}{path}", j.get("locationsText", ""),
                            datetime.now(timezone.utc) - timedelta(days=days),
                            _detail={"kind": "workday", "url": f"{api}{path}"}))
        # Facet results are newest-first, so stop once a whole page is older than the window.
        # Text-search results are ordered by relevance, so those have to be read to the end.
        if not posts or (facet and recent == 0):
            break
        # Workday reports the total only on the first page, and past the end it repeats the last page instead of stopping.
        total = total or d.get("total") or 0
        offset += 20
        if total and offset >= total:
            break
    with _wd_lock:
        _wd_state["checked"][c["name"]] = datetime.now(timezone.utc).date().isoformat()
    return jobs


# --- SuccessFactors (RSS feed of the career site, newest first, max 20 items) ----

def successfactors(c, cutoff):
    jobs, seen = [], set()
    # "keywords" can hold several searches split by "|", since each feed stops at 20 items
    for keywords in c.get("keywords", "").split("|"):
        r = session.get(f"https://{c['host']}/services/rss/job/", timeout=TIMEOUT,
                        params={"locale": "en_US", "keywords": keywords})
        r.raise_for_status()
        for item in ET.fromstring(r.content).iter("item"):
            pub = item.findtext("pubDate")
            if not pub:  # the "no jobs currently available" placeholder
                continue
            posted = parsedate_to_datetime(pub)
            url = (item.findtext("link") or "").split("?")[0]
            if posted < cutoff or url in seen:
                continue
            seen.add(url)
            # Titles look like "Senior Data Engineer (Bangalore, IN, 562122)"
            title, _, loc = (item.findtext("title") or "").strip().rpartition(" (")
            loc = loc.rstrip(")")
            if "IN" in [p.strip() for p in loc.split(",")]:
                loc += " | India"
            jobs.append(Job(c["name"], c["careers_url"], title or loc, url, loc, posted,
                            strip_html(item.findtext("description") or "")))
    return jobs


# --- Mercedes-Benz (its own job search API; country filters are ignored, so filter here) ---

MB_FIELDS = ["ID", "PositionTitle", "PositionURI", "PositionLocation.CityName",
             "PositionLocation.CountryCode", "PublicationStartDate"]


def mercedes(c, cutoff):
    jobs, first = [], 1
    while first < 5000:
        query = {"LanguageCode": "EN", "SearchCriteria": [],
                 "SearchParameters": {"FirstItem": first, "CountItem": 100, "MatchedObjectDescriptor": MB_FIELDS,
                                      "Sort": [{"Criterion": "PublicationStartDate", "Direction": "DESC"}]}}
        items = _get("https://jobs.api.mercedes-benz.com/search", params={"data": json.dumps(query)})["SearchResult"]["SearchResultItems"]
        too_old = False
        for it in items:
            j = it["MatchedObjectDescriptor"]
            day = j.get("PublicationStartDate") or ((j.get("PublicationChannel") or [{}])[0].get("StartDate"))
            posted = datetime.fromisoformat(day).replace(tzinfo=timezone.utc) if day else None
            if posted and posted.date() < cutoff.date():
                too_old = True
                break
            locs = j.get("PositionLocation") or []
            if not any(l.get("CountryCode") == "IN" for l in locs):
                continue
            url = j["PositionURI"].replace("jobs.mercedes-benz.com/", "jobs.mercedes-benz.com/en/", 1)
            loc = " | ".join(filter(None, [l.get("CityName") for l in locs] + ["India"]))
            jobs.append(Job(c["name"], c["careers_url"], j["PositionTitle"], url, loc, posted,
                            _detail={"kind": "page", "url": url}))
        if too_old or len(items) < 100:
            return jobs
        first += 100
    return jobs


# --- PeopleStrong (the career site's own JSON API) -----------------------------

def peoplestrong(c, cutoff):
    base = f"https://{c['host']}/api/cp/rest/altone/cp"
    jobs, offset = [], 0
    while offset < 1000:
        d = session.post(f"{base}/jobs/v1", params={"offset": offset, "limit": 45}, json={}, timeout=TIMEOUT)
        d.raise_for_status()
        d = d.json()
        posts = d.get("response") or []
        for j in posts:
            posted = datetime.fromisoformat(j["jobPostedDate"]).replace(tzinfo=timezone.utc)
            if posted.date() < cutoff.date():
                continue
            code = j["jobDetailUrl"].rstrip("/").rsplit("/", 1)[-1]
            jobs.append(Job(c["name"], c["careers_url"], j["jobTitle"], j["jobDetailUrl"],
                            (j.get("locationHierarchyComplete") or "").replace(">", " | "), posted,
                            _detail={"kind": "peoplestrong", "exp": j.get("expRange") or "",
                                     "url": f"{base}/job/{code}/v2?part=basic,descriprion,skill,qualification&isReqId=false"}))
        offset += 45
        if not posts or offset >= d.get("totalRecords", 0):
            return jobs
    return jobs


# --- Oracle Cloud HCM (newest first; location ids differ per company, so filter India here) ---

def oracle(c, cutoff):
    host, site = c["host"], c["site"]
    api = f"https://{host}/hcmRestApi/resources/latest"
    jobs, offset = [], 0
    while offset < 2000:
        finder = f"findReqs;siteNumber={site},limit=25,offset={offset},sortBy=POSTING_DATES_DESC"
        items = _get(f"{api}/recruitingCEJobRequisitions?onlyData=true&expand=requisitionList.secondaryLocations&finder={finder}")["items"]
        posts = (items[0].get("requisitionList") or []) if items else []
        for j in posts:
            posted = datetime.fromisoformat(j["PostedDate"]).replace(tzinfo=timezone.utc)
            if posted.date() < cutoff.date():
                return jobs
            others = j.get("secondaryLocations") or []
            if j.get("PrimaryLocationCountry") != "IN" and not any(o.get("CountryCode") == "IN" for o in others):
                continue
            loc = " | ".join(filter(None, [j.get("PrimaryLocation")] + [o.get("Name") for o in others] + ["India"]))
            jobs.append(Job(c["name"], c["careers_url"], j["Title"],
                            f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{j['Id']}", loc, posted,
                            _detail={"kind": "oracle", "url": f"{api}/recruitingCEJobRequisitionDetails?onlyData=true&expand=all"
                                                              f"&finder=ById;Id=%22{j['Id']}%22,siteNumber={site}"}))
        if len(posts) < 25:
            return jobs
        offset += 25
    return jobs


# --- Eightfold (the career site's own search API) --------------------------------

def eightfold(c, cutoff):
    host, domain = c["host"], c["domain"]
    jobs, start = [], 0
    while start < 1000:
        posts = _get(f"https://{host}/api/pcsx/search",
                     params={"domain": domain, "query": "", "location": "India", "start": start, "sort_by": "timestamp"})["data"]["positions"]
        recent = 0
        for j in posts:
            posted = datetime.fromtimestamp(j["postedTs"], tz=timezone.utc)
            if posted < cutoff:
                continue
            recent += 1
            jobs.append(Job(c["name"], c["careers_url"], j["name"], f"https://{host}{j['positionUrl']}",
                            " | ".join(j.get("locations") or []), posted,
                            _detail={"kind": "eightfold", "url": f"https://{host}/api/pcsx/position_details?position_id={j['id']}&domain={domain}&hl=en"}))
        if not posts or recent == 0:
            return jobs
        start += len(posts)
    return jobs


# --- iCIMS Jibe career sites (AMD, ZS): /api/jobs search, descriptions included ----

def jibe(c, cutoff):
    host = c["host"]
    jobs, page = [], 1
    while page <= 20:
        d = _get(f"https://{host}/api/jobs",
                 params={"location": "India", "page": page, "limit": 100, "sortBy": "posted_date", "descending": "true"})
        posts = d.get("jobs") or []
        for x in posts:
            j = x["data"]
            posted = datetime.strptime(j["posted_date"], "%Y-%m-%dT%H:%M:%S%z")
            if posted < cutoff:
                return jobs
            if j.get("country_code") != "IN":
                continue
            desc = "\n".join(strip_html(j.get(k) or "") for k in ("description", "qualifications", "responsibilities"))
            jobs.append(Job(c["name"], c["careers_url"], j["title"], f"https://{host}/{c['job_path']}/{j['slug']}",
                            f"{j.get('full_location') or j.get('city') or ''} | India", posted, desc))
        if len(posts) < 100:
            return jobs
        page += 1
    return jobs


# --- Amazon (amazon.jobs search API, descriptions included; "recent" order is only roughly by date) ---

def amazon(c, cutoff):
    jobs, offset = [], 0
    while offset < 3000:
        posts = _get("https://www.amazon.jobs/en/search.json",
                     params={"country": "IND", "sort": "recent", "result_limit": 100, "offset": offset}).get("jobs") or []
        recent = 0
        for j in posts:
            posted = datetime.strptime(j["posted_date"], "%B %d, %Y").replace(tzinfo=timezone.utc)
            if posted.date() < cutoff.date():
                continue
            recent += 1
            if j.get("is_intern"):
                continue
            desc = "\n".join(strip_html(j.get(k) or "") for k in ("description", "basic_qualifications", "preferred_qualifications"))
            jobs.append(Job(c["name"], c["careers_url"], j["title"], f"https://www.amazon.jobs{j['job_path']}",
                            f"{j.get('normalized_location') or j.get('location') or ''} | India", posted, desc))
        if len(posts) < 100 or recent == 0:
            return jobs
        offset += 100
    return jobs


# --- Apple (jobs.apple.com renders on the client; search results and job details sit in the page's hydration JSON) ---

def _apple_data(page: str) -> dict:
    m = re.search(r"window\.__staticRouterHydrationData\s*=\s*JSON\.parse\((\".*?\")\);", page, re.S)
    return json.loads(json.loads(m.group(1)))["loaderData"]


def apple(c, cutoff):
    jobs, page = [], 1
    while page <= 30:
        r = session.get("https://jobs.apple.com/en-in/search",
                        params={"location": "india-INDC", "sort": "newest", "page": page}, timeout=TIMEOUT)
        r.raise_for_status()
        posts = _apple_data(r.text)["search"].get("searchResults") or []
        for j in posts:
            posted = datetime.strptime(j["postingDate"], "%d %b %Y").replace(tzinfo=timezone.utc)
            if posted.date() < cutoff.date():
                return jobs
            url = f"https://jobs.apple.com/en-in/details/{j['positionId']}/{j['transformedPostingTitle']}"
            names = [l.get("name") for l in j.get("locations") or [] if l.get("name")]
            loc = " | ".join(names if "India" in names else names + ["India"])
            jobs.append(Job(c["name"], c["careers_url"], j["postingTitle"], url, loc, posted,
                            _detail={"kind": "apple", "url": url}))
        if len(posts) < 20:
            return jobs
        page += 1
    return jobs


# --- First-seen dates, for sources that give no posting date: a job counts as posted the day we first see it ---

SEEN_FILE = Path(__file__).parent / "first_seen.json"
_seen = None


def _first_seen(company: str, urls) -> dict:
    """Map each url to the date we first saw it. A company's first run marks everything as old."""
    global _seen
    if _seen is None:
        _seen = json.loads(SEEN_FILE.read_text()) if SEEN_FILE.exists() else {}
    today = datetime.now(timezone.utc).date().isoformat()
    known = _seen.get(company)
    mine = _seen.setdefault(company, {})
    for url in urls:
        mine.setdefault(url, today if known is not None else "2000-01-01")
    return {u: datetime.fromisoformat(mine[u]).replace(tzinfo=timezone.utc) for u in urls}


def save_first_seen() -> None:
    if _seen is not None:
        SEEN_FILE.write_text(json.dumps(_seen, indent=0, sort_keys=True))


# --- IBM (its own search API, no posting dates) ---

def ibm(c, cutoff):
    found, offset = {}, 0
    while offset < 5000:
        body = {"appId": "careers", "scopes": ["careers2"], "query": {"bool": {"must": []}},
                "post_filter": {"term": {"field_keyword_05": "India"}}, "size": 100, "from": offset, "sort": [{"_id": "asc"}],
                "lang": "zz", "localeSelector": {}, "sm": {"query": "", "lang": "zz"},
                "_source": ["title", "url", "body", "field_keyword_19"]}
        hits = _post("https://www-api.ibm.com/search/api/v2", body)["hits"]
        found.update((h["_source"]["url"], h["_source"]) for h in hits["hits"])
        offset += 100
        if not hits["hits"] or offset >= hits["total"]["value"]:
            break

    posted = _first_seen(c["name"], found)
    return [Job(c["name"], c["careers_url"], j["title"], url, f"{j.get('field_keyword_19') or ''} | India", posted[url],
                strip_html(j.get("body") or ""))
            for url, j in found.items() if posted[url].date() >= cutoff.date()]


# --- Juspay (its careers page API; no posting dates, but it gives the years of experience) ---

def juspay(c, cutoff):
    found = {}
    for j in _get("https://joinus.juspay.in/api/careerJobOpening?limit=1000")["allJobs"]:
        if j.get("opening_status") is False or j.get("is_global"):
            continue
        found.setdefault(f"https://joinus.juspay.in/?jobId={j['job_id']}", j)  # juspay.io has pages only for global jobs; one entry per job type, so dedupe
    posted = _first_seen(c["name"], found)
    jobs = []
    for url, j in found.items():
        if posted[url].date() < cutoff.date():
            continue
        exp = j.get("experience_year")
        desc = (f"Required experience: {exp} years\n" if exp is not None else "") + strip_html(j.get("job_description_career") or "")
        jobs.append(Job(c["name"], c["careers_url"], j["job_title"].strip(), url, f"{j.get('job_location') or ''} | India",
                        posted[url], desc))
    return jobs


# --- Keka (Indian HR suite; the careers widget feed has descriptions and an experience field) ---

def keka(c, cutoff):
    t = c["token"]
    jobs = []
    for j in _get(f"https://{t}.keka.com/careers/api/embedjobs/default/active/{c['portal_id']}"):
        posted = _iso(j.get("publishedOn"))
        if posted and posted < cutoff:
            continue
        locs = [", ".join(filter(None, [l.get("city"), l.get("countryName")])) for l in j.get("jobLocations") or []]
        exp = j.get("experience") or ""
        desc = (f"Required experience: {exp}\n" if exp else "") + strip_html(j.get("description") or "")
        jobs.append(Job(c["name"], c["careers_url"], j["title"], f"https://{t}.keka.com/careers/jobdetails/{j['id']}",
                        " | ".join(filter(None, locs)), posted, desc))
    return jobs


# --- Freshteam (public jobs widget; branches hold the office locations) ---

def freshteam(c, cutoff):
    d = _get(f"https://{c['token']}.freshteam.com/hire/widgets/jobs.json")
    branches = {b["id"]: b.get("location") or b.get("city") or "" for b in d.get("branches") or []}
    jobs = []
    for j in d.get("jobs") or []:
        posted = _iso(j.get("created_at"))
        if posted and posted < cutoff:
            continue
        locs = [branches.get(j.get("branch_id"), ""), j.get("preferred_remote_job_locations") or ""]
        if j.get("remote"):
            locs.append("Remote")
        jobs.append(Job(c["name"], c["careers_url"], j["title"], j["url"], " | ".join(filter(None, locs)), posted,
                        strip_html(j.get("description") or "")))
    return jobs


# --- Workable (apply.workable.com; the list has no description, so it is loaded later) ---

def workable(c, cutoff):
    t = c["token"]
    jobs, token = [], None
    for _ in range(20):
        body = {"query": "", "location": [], "department": [], "worktype": [], "remote": []}
        if token:
            body["token"] = token
        d = _post(f"https://apply.workable.com/api/v3/accounts/{t}/jobs", body)
        for j in d.get("results") or []:
            posted = _iso(j.get("published"))
            if posted and posted < cutoff:
                continue
            locs = [", ".join(filter(None, [l.get("city"), l.get("country")])) for l in j.get("locations") or [j.get("location") or {}]]
            if j.get("remote") or j.get("workplace") == "remote":
                locs.append("Remote")
            jobs.append(Job(c["name"], c["careers_url"], j["title"], f"https://apply.workable.com/{t}/j/{j['shortcode']}/",
                            " | ".join(filter(None, locs)), posted,
                            _detail={"kind": "workable", "url": f"https://apply.workable.com/api/v2/accounts/{t}/jobs/{j['shortcode']}"}))
        token = d.get("nextPage")
        if not token:
            break
    return jobs


# --- Rippling ATS (the list has no dates, so India jobs with a relevant title get their detail here) ---

def rippling(c, cutoff):
    from matching import title_ok
    t = c["token"]
    picked, page = [], 0
    while page < 30:
        d = _get(f"https://ats.rippling.com/api/v2/board/{t}/jobs", params={"page": page, "pageSize": 100})
        for j in d.get("items") or []:
            if any(l.get("countryCode") == "IN" for l in j.get("locations") or []) and title_ok(j["name"]):
                picked.append(j)
        page += 1
        if page >= d.get("totalPages", 0):
            break
    jobs = []
    for j in picked:
        info = _get(f"https://api.rippling.com/platform/api/ats/v1/board/{t}/jobs/{j['id']}")
        posted = _iso(info.get("createdOn"))
        if posted and posted < cutoff:
            continue
        locs = [", ".join(filter(None, [l.get("name"), l.get("country")])) +
                (" (Remote)" if l.get("workplaceType") == "REMOTE" else "") for l in j.get("locations") or []]
        desc = "\n".join(strip_html(v or "") for v in (info.get("description") or {}).values())
        jobs.append(Job(c["name"], c["careers_url"], j["name"], j["url"], " | ".join(locs), posted, desc))
    return jobs


# --- Company career sites whose job pages carry schema.org JobPosting data (Kula, JazzHR, Trakstar...) ---
# The list page is scanned for job links; only links whose slug looks like a relevant title are opened.

def _job_posting_ld(page: str) -> dict | None:
    for raw in re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', page, re.S | re.I):
        try:
            data = json.loads(raw, strict=False)
        except ValueError:
            continue
        stack = [data]
        while stack:
            d = stack.pop()
            if isinstance(d, list):
                stack.extend(d)
            elif isinstance(d, dict):
                if d.get("@type") == "JobPosting":
                    return d
                stack.extend(d.get("@graph") or [])
    return None


def _ld_location(ld: dict) -> str:
    places = ld.get("jobLocation") or []
    places = places if isinstance(places, list) else [places]
    locs = []
    for p in places:
        a = (p or {}).get("address") or {}
        if isinstance(a, str):
            locs.append(a)
        else:
            country = a.get("addressCountry")
            country = country.get("name") if isinstance(country, dict) else country
            locs.append(", ".join(filter(None, [a.get("addressLocality"), a.get("addressRegion"), country])))
    if ld.get("jobLocationType") == "TELECOMMUTE":
        locs.append("Remote")
    return " | ".join(filter(None, locs))


def jobpages(c, cutoff):
    from matching import title_ok
    r = session.get(c["list_url"], timeout=TIMEOUT)
    r.raise_for_status()
    base = re.match(r"https?://[^/]+", r.url).group(0)
    links = []
    for href in re.findall(r'href="([^"#?]+)', r.text):
        url = href if href.startswith("http") else base + href
        if re.search(c["link_re"], url) and url not in links:
            links.append(url)
    jobs = []
    for url in links:
        slug_title = re.sub(r"^\d+-|[-_]+", " ", url.rstrip("/").rsplit("/", 1)[-1]).strip()
        if c.get("slug_titles", True) and not title_ok(slug_title):
            continue
        page = session.get(url, timeout=TIMEOUT)
        if page.status_code != 200:
            continue
        ld = _job_posting_ld(page.text)
        if not ld:
            continue
        posted = _iso(ld.get("datePosted"))
        if posted and posted.tzinfo is None:
            posted = posted.replace(tzinfo=timezone.utc)
        if posted and posted < cutoff:
            continue
        jobs.append(Job(c["name"], c["careers_url"], html.unescape(ld.get("title") or slug_title), url, _ld_location(ld), posted,
                        strip_html(ld.get("description") or "")))
    return jobs


# --- ainterviews.com job boards (Lenskart) ---

def ainterviews(c, cutoff):
    t = c["token"]
    jobs = []
    for j in _get(f"https://ainterviews.com/api/job_board/{t}/jobs/").get("jobs") or []:
        posted = _iso(j.get("posted_date"))
        if posted and posted < cutoff:
            continue
        level = j.get("experience_level") or ""
        desc = (f"Experience level: {level}\n" if level else "") + strip_html(j.get("description") or "")
        jobs.append(Job(c["name"], c["careers_url"], j["title"], f"https://ainterviews.com{j['apply_url']}",
                        j.get("location") or "", posted, desc))
    return jobs


# --- Gem job boards (Greenhouse-style API, descriptions included) ---

def gem(c, cutoff):
    jobs = []
    for j in _get(f"https://api.gem.com/job_board/v0/{c['token']}/job_posts/"):
        posted = _iso(j.get("first_published_at") or j.get("created_at"))
        if posted and posted < cutoff:
            continue
        locs = [(j.get("location") or {}).get("name") or ""] + [o.get("name", "") for o in j.get("offices") or []]
        if j.get("location_type") == "remote":
            locs.append("Remote")
        jobs.append(Job(c["name"], c["careers_url"], j["title"], j["absolute_url"], " | ".join(filter(None, locs)), posted,
                        j.get("content_plain") or strip_html(j.get("content") or "")))
    return jobs


# --- Wellfound (startup jobs; one public "<role> jobs in India" page per role, then each job's page) ---
# Pages are fetched one at a time with a pause, since Wellfound blocks bursts.

_wellfound_slot = threading.Semaphore(1)


def _wellfound_page(url):
    with _wellfound_slot:
        r = session.get(url, timeout=TIMEOUT)
        time.sleep(3)
    r.raise_for_status()
    return r.text


def wellfound(c, cutoff):
    jobs, seen = [], set()
    for role in c["roles"]:
        page = _wellfound_page(f"https://wellfound.com/role/l/{role}/india")
        m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.S)
        state = json.loads(m.group(1))["props"]["pageProps"]["apolloState"]["data"] if m else {}
        owner = {}  # job id -> its startup
        for v in state.values():
            if isinstance(v, dict) and v.get("__typename") == "StartupResult":
                for ref in v.get("highlightedJobListings") or []:
                    owner[ref.get("__ref", "").split(":")[-1]] = v
        for v in state.values():
            if not (isinstance(v, dict) and v.get("__typename") == "JobListingSearchResult") or v["id"] in seen:
                continue
            seen.add(v["id"])
            posted = datetime.fromtimestamp(int(v.get("liveStartAt") or 0), tz=timezone.utc)
            co = owner.get(v["id"])
            if posted < cutoff or not co:
                continue
            locs = list(v.get("locationNames") or [])
            if v.get("remote"):
                locs.append("Remote (" + ", ".join(v.get("acceptedRemoteLocationNames") or []) + ")")
            jobs.append(Job(co["name"], f"https://wellfound.com/company/{co['slug']}/jobs", v["title"],
                            f"https://wellfound.com/jobs/{v['id']}-{v['slug']}", " | ".join(locs), posted,
                            _detail={"kind": "wellfound", "url": f"https://wellfound.com/jobs/{v['id']}-{v['slug']}",
                                     "exp": v.get("yearsExperienceMin")}))
    return jobs


def _mark_remote_india(jobs):
    """India-based companies often list a role as just "Remote"; for them that means remote within India."""
    for j in jobs:
        parts = [p.strip() for p in re.split(r"[|,;/()\-]", j.location) if p.strip()]
        if parts and all(re.fullmatch(r"remote|work from home|wfh|hybrid|anywhere", p, re.I) for p in parts):
            j.location += " | India"
    return jobs


def fetch_company(c, cutoff, max_days):
    if c["ats"] == "workday":
        jobs = workday(c, cutoff, max_days)
    else:
        jobs = {"greenhouse": greenhouse, "lever": lever, "ashby": ashby, "smartrecruiters": smartrecruiters,
                "successfactors": successfactors, "mercedes": mercedes, "peoplestrong": peoplestrong,
                "oracle": oracle, "eightfold": eightfold, "jibe": jibe, "amazon": amazon, "ibm": ibm,
                "keka": keka, "freshteam": freshteam, "workable": workable, "rippling": rippling,
                "jobpages": jobpages, "ainterviews": ainterviews, "gem": gem, "juspay": juspay, "apple": apple, "wellfound": wellfound}[c["ats"]](c, cutoff)
    return _mark_remote_india(jobs) if c.get("remote_india") else jobs


def load_description(job: Job) -> None:
    """Fill job.description (and a better location for Workday) for sources that need a second request."""
    d = job._detail
    if job.description or not d:
        return
    if d["kind"] == "page":  # plain HTML job page; Mercedes returns 500s under parallel load, so retry
        for attempt in range(4):
            r = session.get(d["url"], timeout=TIMEOUT)
            if r.status_code < 500:
                break
            time.sleep(2 + 3 * attempt)
        r.raise_for_status()
        job.description = strip_html(re.sub(r"<(script|style)\b.*?</\1>", " ", r.text, flags=re.S | re.I))
        return
    if d["kind"] == "wellfound":
        ld = _job_posting_ld(_wellfound_page(d["url"])) or {}
        exp = d["exp"]
        job.description = (f"Required experience: {exp} years\n" if exp is not None else "") + strip_html(ld.get("description") or "")
        return
    if d["kind"] == "apple":
        r = session.get(d["url"], timeout=TIMEOUT)
        r.raise_for_status()
        info = _apple_data(r.text)["jobDetails"]["jobsData"]
        job.description = "\n".join(strip_html(info.get(k) or "") for k in
                                    ("jobSummary", "description", "minimumQualifications", "preferredQualifications"))
        return
    if d["kind"] == "workday":
        with _workday_turn():
            data = _get(d["url"])
    else:
        data = _get(d["url"])
    if d["kind"] == "greenhouse":
        job.description = strip_html(data.get("content", ""))
        offices = [o.get("location") or o.get("name") or "" for o in data.get("offices") or []]
        job.location = " | ".join(filter(None, [job.location] + offices))
    elif d["kind"] == "oracle":
        info = (data.get("items") or [{}])[0]
        job.description = "\n".join(strip_html(info.get(k) or "") for k in
                                    ("ExternalDescriptionStr", "ExternalResponsibilitiesStr", "ExternalQualificationsStr"))
    elif d["kind"] == "workable":
        job.description = "\n".join(strip_html(data.get(k) or "") for k in ("description", "requirements"))
    elif d["kind"] == "eightfold":
        job.description = strip_html((data.get("data") or {}).get("jobDescription", ""))
    elif d["kind"] == "peoplestrong":
        desc = strip_html((data.get("response") or {}).get("jobDescription", ""))
        job.description = (f"Required experience: {d['exp']}\n" if d["exp"] else "") + desc
    elif d["kind"] == "smartrecruiters":
        sections = (data.get("jobAd") or {}).get("sections") or {}
        job.description = "\n".join(strip_html(s.get("text", "")) for s in sections.values())
    elif d["kind"] == "workday":
        info = data.get("jobPostingInfo") or {}
        job.description = strip_html(info.get("jobDescription", ""))
        locs = [info.get("location") or ""] + (info.get("additionalLocations") or []) + [(info.get("country") or {}).get("descriptor", "")]
        job.location = " | ".join(filter(None, locs))
        if info.get("externalUrl"):
            job.url = info["externalUrl"]
