#!/usr/bin/env python3
"""
Collects Cincinnati headlines, City meetings and weather, and writes site/news.json.

How it works, in short:
  1. Read every feed listed in config.json (RSS = a site's list of latest headlines),
     plus today's City meetings from the City's Legistar calendar.
  2. Group headlines that are about the same story, even across outlets.
  3. Score each story twice: overall (how many outlets + how new) and for City work
     (city staff, elected officials, departments, laws that affect local government).
  4. Remember the last run (read back from the live site) so leads don't flip-flop,
     "first seen" times stay put, and weather survives a hiccup.
  5. Ask the National Weather Service (free, no key) for now + next 24 hours.
  6. Save it all as one small JSON file that the display page reads.

Run locally:   python scripts/collect.py
"""

import json
import math
import re
import sys
import html
import os
import urllib.parse
import urllib.request
from urllib.parse import urlparse, quote
from datetime import datetime, timezone, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import feedparser

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config.json"
OUT_PATH = ROOT / "site" / "news.json"
RAW_PATH = ROOT / "debug" / "items.json"      # not inside site/, so it isn't published

USER_AGENT = "cincy-news-glance/1.1 (personal ambient news display; github.com)"
TIMEOUT = 20

STOPWORDS = set("""
a an the and or but of to in on at for from by with as is are was were be been being it its this that
these those after before over under into about amid against new says say said will would could can may
what why how who when where up down out off more most than then there their they he she his her you your
our we us not no yes vs via just still also first last next one two three four five six live update updates
video watch photos photo report reports cincinnati cincy ohio kentucky local news today tonight week
""".split())


# ---------------------------------------------------------------- fetching

def fetch(url, accept="application/rss+xml, application/xml, text/xml, */*"):
    """Download a URL and return its bytes (raises on failure)."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": accept})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return resp.read()


def fetch_json(url):
    return json.loads(fetch(url, accept="application/geo+json, application/json"))


# ---------------------------------------------------------------- text helpers

def clean_text(s):
    s = html.unescape(re.sub(r"<[^>]+>", " ", s or ""))
    return re.sub(r"\s+", " ", s).strip()


# "WATCH: …", "UPDATE: …", "… | WCPO 9 Cincinnati", "… (VIDEO)" — tags that make the same story look different.
HEADLINE_PREFIX = re.compile(r"^(?:(?:WATCH|VIDEO|UPDATE|UPDATED|LIVE|BREAKING|PHOTOS|GALLERY|LISTEN|NEW|EXCLUSIVE|"
                             r"LIVE UPDATES|DEVELOPING)\s*[:|\-–—]\s*)+", re.I)
HEADLINE_SUFFIX = re.compile(r"\s*(?:[|–—]\s*(?:WCPO|WLWT|FOX19|Local 12|WKRC|WVXU|Signal|Enquirer|Cincinnati)[^|]*"
                             r"|\((?:VIDEO|PHOTOS|WATCH|UPDATE)\))\s*$", re.I)


def clean_headline(t):
    t = HEADLINE_PREFIX.sub("", t.strip())
    return HEADLINE_SUFFIX.sub("", t).strip()


def strip_outlet_suffix(title, outlet):
    """
    Google News titles end with " - Outlet name". When the outlet's name has a hyphen in it
    ("Springfield News-Sun", "Journal-News.com", "Tri-City Herald") the generic split below can't
    find the break, so the outlet's name stayed in the headline. Dec 17: two Springfield News-Sun
    headlines (data center rules; a tax-tracking tool for 6K governing bodies) were joined as one
    story only because both ended with "Springfield News-Sun". Strip the name we know exactly.
    Returns the shortened title, or None when the title doesn't end with this outlet's name.
    """
    outlet = (outlet or "").strip()
    if outlet and title.lower().endswith(" - " + outlet.lower()):
        rest = title[: -len(outlet) - 3].strip()
        if rest:
            return rest
    return None


def tokens(title):
    words = re.findall(r"[a-z0-9']+", title.lower())
    out = set()
    for w in words:
        w = w.strip("'")
        if (len(w) < 3 and not (len(w) == 2 and w.isdigit())) or w in STOPWORDS:   # keep ages/counts like "20", "44"
            continue
        if w.endswith("ies") and len(w) > 4:
            w = w[:-3] + "y"
        elif w.endswith("s") and not w.endswith("ss") and len(w) > 3:
            w = w[:-1]
        out.add(w)
    return out


def term_regex(term):
    """Acronyms / capitalised single words (CPD, Metro) match case-sensitively; phrases don't."""
    pattern = r"(?<![A-Za-z0-9])" + re.escape(term) + r"(?![A-Za-z0-9])"
    single_word_with_caps = (" " not in term) and any(c.isupper() for c in term)
    return re.compile(pattern, 0 if single_word_with_caps else re.IGNORECASE)


def first_hit(patterns, text):
    for rx in patterns:
        m = rx.search(text)
        if m:
            return m.group(0)
    return None


# ---------------------------------------------------------------- source names

def make_alias_lookup(aliases):
    return [(k.lower(), canonical) for canonical, keys in aliases.items() for k in keys]


def canonical_source(raw, alias_pairs, default):
    low = (raw or "").lower()
    for key, canonical in alias_pairs:
        if key in low:
            return canonical
    return raw.strip() if raw else default


# ---------------------------------------------------------------- junk filter

# "Michael Elmer Bouchonnet", "Mary Ann (Smith) Jones", "Robert 'Bob' Lee Jr." — a bare name is an obituary.
NAME_WORD = r"(?:[A-Z][a-zA-Z'’.-]+|[A-Z]\.|\"[^\"]+\"|'[^']+'|\([^)]+\)|Jr\.?|Sr\.?|II|III|IV)"
NAME_ONLY = re.compile(rf"^{NAME_WORD}(?:,?\s+{NAME_WORD}){{1,5}}$")
NOT_NAMES = re.compile(r"\b(Cincinnati|Bengals|Reds|FC|Bearcats|Musketeers|Council|County|City|Ohio|Kentucky|"
                       r"Park|Parks|Street|Road|Bridge|School|Schools|Police|Fire|Day|Week|Weekend|News|Update|Live)\b")


_LOCAL_CACHE = {}


def looks_like_press_release(item, cfg):
    """
    cincinnati.com also hosts wire press releases ("Viirtue Now Live in OpenAI's Plugin Marketplace…").
    They come through the Google News search, never name a local place, and Capitalize Every Word
    or SHOUT. The Enquirer's own headlines are sentence case.
    """
    if not item.get("_google") or item.get("_official") or item.get("_narrow"):
        return False          # City releases and newsroom-only searches never contain press releases
    key = id(cfg)
    if key not in _LOCAL_CACHE:
        terms = list(cfg.get("local_terms", [])) + list(cfg.get("cincinnati_anchors", []))
        _LOCAL_CACHE[key] = [term_regex(t) for t in terms]
    title = item["title"]
    if first_hit(_LOCAL_CACHE[key], title):
        return False
    words = [w for w in re.findall(r"[A-Za-z][A-Za-z'’.-]*", title) if len(w) > 3]
    if len(words) < 4:
        return False
    if title.upper() == title:
        return True
    capitalized = sum(1 for w in words if w[0].isupper())
    return capitalized / len(words) >= 0.8


# "… Docket 11.04.26", "… Agenda 11/04/2026", "… 2026-11-04" at the end of a City page title.
DATE_STAMP = re.compile(r"(?:\b\d{1,2}[./\-]\d{1,2}[./\-]\d{2,4}|\b\d{4}-\d{2}-\d{2})\s*$")


CITY_SITE = re.compile(r"cincinnati-oh\.gov", re.I)
CITY_OUTLET = re.compile(r"\s*city of cincinnati\s*(\(\.gov\))?\s*", re.I)


def is_junk(item, cfg):
    ex = cfg.get("exclude", {})
    title, link = item["title"], item["link"].lower()
    # No real headline: an untitled page ("- City of Cincinnati (.gov)"), a site name, or a couple of words.
    words = re.findall(r"[A-Za-z0-9']+", title)
    if len(words) < ex.get("min_title_words", 3) or re.fullmatch(r"[\s\-–—|:]*(city of cincinnati|cincinnati)[^a-z]*(\(\.gov\))?\s*", title, re.I):
        return True
    low = (title + " " + item.get("summary", "")).lower()
    if any(t.lower() in low for t in ex.get("title_terms", [])):
        return True
    # "Celebration of life", "passed away"…: a paid obituary when it comes from a broad Google search,
    # but news when a newsroom wrote it (Dec 1: six outlets' "Celebration of life for Fiona the hippo"
    # were all dropped). Newsroom feeds and newsroom-only searches don't carry paid obituaries.
    if (item.get("_google") and not item.get("_narrow") and not item.get("_official")
            and any(t.lower() in low for t in ex.get("memorial_terms", []))):
        return True
    site = item.get("_source_site", "").lower()
    if any(t.lower() in link or t.lower() in site for t in ex.get("url_terms", [])):
        return True
    if cfg.get("exclude", {}).get("drop_press_releases", True) and looks_like_press_release(item, cfg):
        return True
    # City website pages count only from the City's news section. Pages from elsewhere on the site
    # (events, programs, park and guideline pages, closure notices) are informational, not stories.
    if item.get("_official") and not item.get("_narrow") and ex.get("official_news_section_only", True):
        return True
    # The same rule for City pages that come in through a search sweep instead of the City's own
    # source: a sweep can't tell a news release from a notice page, and news releases already arrive
    # through the City source (Nov 6: "Proposed Use of TIF Funds at Grant Park in Over-the-Rhine").
    if (not item.get("_official") and ex.get("official_news_section_only", True)
            and (CITY_SITE.search(link + " " + site) or CITY_OUTLET.fullmatch(item.get("outlet", "")))):
        return True
    # Meeting paperwork from the City's own site ("Zoning Hearing Examiner Docket 11.04.26").
    if item.get("_official"):
        if any(term_regex(t).search(title) for t in ex.get("official_paperwork_terms", [])):
            return True
        if DATE_STAMP.search(title):
            return True
    # Name-only check: only for Google News results (where obituaries slip in), and never
    # when the "name" is a City official or a Cincinnati place.
    if (ex.get("drop_name_only_titles", True) and item.get("_google") and not item.get("_official")
            and NAME_ONLY.match(title) and not NOT_NAMES.search(title)
            and not any(a.lower() in title.lower() for a in cfg.get("cincinnati_anchors", []))):
        return True
    return False


# ---------------------------------------------------------------- feeds → items

def parse_feed(data, source_name, is_google, alias_pairs, now, official=False, narrow=False):
    parsed = feedparser.parse(data)
    items = []
    for e in parsed.entries:
        title = clean_text(e.get("title", ""))
        if not title:
            continue
        outlet = source_name
        if is_google:
            # Google News titles end with " - Outlet name"; the outlet is also in <source>.
            src_title, src_href = "", ""
            if e.get("source") and isinstance(e.source, dict):
                src_title = e.source.get("title", "")
                src_href = e.source.get("href", "")
            m = re.match(r"^(.*?)\s*-\s+([^-]+)$", title)
            known = strip_outlet_suffix(title, src_title)
            if known:
                title = known
            elif m:
                title, tail = m.group(1).strip(), m.group(2).strip()
                src_title = src_title or tail
            outlet = source_name if official else canonical_source(src_title, alias_pairs, source_name)
        ts = e.get("published_parsed") or e.get("updated_parsed")
        published = datetime(*ts[:6], tzinfo=timezone.utc) if ts else now
        if published > now + timedelta(minutes=10):
            published = now
        items.append({
            "title": clean_headline(title),
            "link": e.get("link", ""),
            "outlet": outlet,
            # Google News "summaries" just repeat the headline + outlet name, so drop them.
            "summary": "" if is_google else clean_text(e.get("summary", ""))[:280],
            "published": published,
            "_google": is_google,
            "_official": official,
            # Google hides the real address; its <source> tag still names the site (e.g. vehiclesforsale…cincinnati.com).
            "_source_site": src_href if is_google else "",
            "_narrow": narrow,
            "_via": source_name,      # which configured source fetched it (for the source-health report)
        })
    return items


def _same_headline(a, b):
    """Lenient: the same article's headline in two feeds (Google sometimes shows the page title)."""
    if a.lower() == b.lower():
        return True
    ta, tb = tokens(a), tokens(b)
    if not ta or not tb:
        return False
    return same_story(ta, tb) or len(ta & tb) / len(ta | tb) >= 0.5


def drop_misdated_pickups(items):
    """
    Google News sometimes re-dates an old article as new: Local 12's "Mayor Aftab Pureval addresses
    recent violence around UC..." (published Sept 4) came through the City Hall sweep on Nov 9 dated
    that night. When a Google result is credited to a newsroom whose own feed we read, and that feed
    reaches back past the date Google gives, a really new article would be in it. If it isn't, the
    date is wrong: drop it. Newsrooms we only reach through Google (the Enquirer) are unaffected.
    Returns (kept, dropped).
    """
    direct = {}
    for i in items:
        if not i.get("_google"):
            direct.setdefault(i["outlet"], []).append(i)
    kept, dropped = [], []
    for i in items:
        own = direct.get(i["outlet"])
        if (i.get("_google") and not i.get("_official") and own
                and i["published"] >= min(d["published"] for d in own)
                and not any(_same_headline(i["title"], d["title"]) for d in own)):
            dropped.append(i)
        else:
            kept.append(i)
    return kept, dropped


def collect_items(cfg, now):
    alias_pairs = make_alias_lookup(cfg.get("source_aliases", {}))
    all_items, status = [], []
    for src in cfg["sources"]:
        got, used, errors, dropped, dropped_titles = [], None, [], 0, []
        fetched = False          # reached a feed, even if it had nothing new
        candidates = list(src.get("feeds", []))
        if src.get("fallback"):
            candidates.append(src["fallback"])
        for url in candidates:
            try:
                data = fetch(url)
                narrow = bool(re.search(r"site:[a-z0-9.-]+/[a-z]", url))     # e.g. site:cincinnati.com/story
                items = parse_feed(data, src["name"], "news.google.com" in url, alias_pairs, now, src.get("official", False), narrow)
                fetched = True
                kept = [i for i in items if not is_junk(i, cfg)]
                dropped = len(items) - len(kept)
                dropped_titles = [i["title"] for i in items if is_junk(i, cfg)][:12]
                if kept:
                    if src.get("max_items"):
                        kept = sorted(kept, key=lambda i: i["published"], reverse=True)[: src["max_items"]]
                    got, used = kept, url
                    break
                errors.append(f"empty: {url}")
            except Exception as ex:  # network errors, bad XML, etc.
                errors.append(f"{type(ex).__name__}: {url}")
        # "empty_ok" sources (the City's news section) often have nothing new: a quiet day, not a failure.
        ok = bool(got) or (bool(src.get("empty_ok")) and fetched)
        status.append({
            "source": src["name"], "ok": ok, "items": len(got), "junk_dropped": dropped,
            "junk_examples": dropped_titles,
            "used": used, "used_fallback": bool(used and used == src.get("fallback")), "errors": errors[:3],
        })
        all_items.extend(got)
    all_items, misdated = drop_misdated_pickups(all_items)
    for i in misdated:
        for st in status:
            if st["source"] == i.get("_via"):
                st["items"] -= 1
                st["junk_dropped"] += 1
                st["junk_examples"].append(f"{i['title']} (old {i['outlet']} story Google dated as new)")
    return all_items, status


# ---------------------------------------------------------------- City meetings (Legistar)

def http_error_text(ex):
    """'HTTP 403: Token is required' instead of a bare 'HTTPError'."""
    code = getattr(ex, "code", None)
    body = ""
    try:
        body = ex.read().decode("utf-8", "replace")[:160] if hasattr(ex, "read") else ""
    except Exception:
        pass
    body = clean_text(body)
    return f"HTTP {code}: {body}" if code else f"{type(ex).__name__}: {ex}"[:200]


def get_meetings(cfg, now):
    """Today's City Council and committee meetings, or the next meeting day within a week."""
    lg = cfg.get("legistar")
    if not lg:
        return {"ok": False, "error": "not configured"}
    local = now.astimezone(timezone(timedelta(hours=-4 if is_dst(now) else -5)))
    start = local.date()
    end = start + timedelta(days=lg.get("look_ahead_days", 7))

    rows, errors, used = None, [], None
    # 1) Legistar's data service. The client name matches the calendar's web address:
    #    cincinnatioh.legistar.com  →  "cincinnatioh".
    clients = lg.get("clients") or [lg.get("client", "cincinnatioh")]
    token = os.environ.get("LEGISTAR_TOKEN") or lg.get("token") or ""
    flt = f"EventDate ge datetime'{start.isoformat()}' and EventDate lt datetime'{end.isoformat()}'"
    for client in clients:
        url = f"https://webapi.legistar.com/v1/{client}/events?$filter={quote(flt)}&$orderby=EventDate"
        if token:
            url += f"&token={quote(token)}"
        try:
            rows = legistar_rows(fetch_json(url))
            used = f"web API ({client})"
            break
        except Exception as ex:
            errors.append(f"{client}: {http_error_text(ex)}")
    # 2) Backup: the calendar's RSS link, copied from the City's Legistar calendar page.
    if rows is None and lg.get("rss"):
        try:
            rows = legistar_rss_rows(fetch(lg["rss"]))
            used = "calendar RSS"
        except Exception as ex:
            errors.append(f"rss: {http_error_text(ex)}")
    if rows is None:
        return {"ok": False, "error": " | ".join(errors)[:400]}

    rows = [r for r in rows if start.isoformat() <= r["date"] < end.isoformat()]
    rows.sort(key=lambda r: (r["date"], parse_clock(r["time"])))
    first_day = rows[0]["date"] if rows else None
    shown = [r for r in rows if r["date"] == first_day]
    return {
        "ok": True,
        "used": used,
        "day": first_day,
        "is_today": first_day == start.isoformat(),
        "meetings": shown[:6],
        "bodies": sorted({r["body"] for r in rows if r["body"]}),
    }


def legistar_rss_rows(data):
    """Calendar RSS items look like 'Budget, Finance & Governance Committee - 10/28/2026 - 1:00 PM'."""
    rows = []
    for e in feedparser.parse(data).entries:
        t = clean_text(e.get("title", ""))
        m = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})", t)
        if not m:
            continue
        day = f"{m.group(3)}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
        tm = re.search(r"\d{1,2}:\d{2}\s*[AP]M", t, re.I)
        body = re.split(r"\s+-\s+\d{1,2}/", t)[0].strip(" -")
        rows.append({"date": day, "time": tm.group(0).upper() if tm else "", "body": body,
                     "location": "", "agenda": "", "url": e.get("link", "")})
    return rows


def legistar_rows(events):
    rows = []
    for e in events:
        if (e.get("EventAgendaStatusName") or "").lower() in ("cancelled", "canceled"):
            continue
        day = (e.get("EventDate") or "")[:10]
        rows.append({
            "date": day,
            "time": (e.get("EventTime") or "").strip(),
            "body": (e.get("EventBodyName") or "").strip(),
            "location": (e.get("EventLocation") or "").strip(),
            "agenda": e.get("EventAgendaFile") or "",
            "url": e.get("EventInSiteURL") or "",
        })
    return rows


def parse_clock(t):
    m = re.match(r"(\d{1,2}):(\d{2})\s*([AP]M)", t or "", re.I)
    if not m:
        return 99 * 60
    h, mnt, ap = int(m.group(1)) % 12, int(m.group(2)), m.group(3).upper()
    return (h + (12 if ap == "PM" else 0)) * 60 + mnt


def is_dst(now):
    """US Eastern daylight time: 2nd Sunday of March to 1st Sunday of November."""
    y = now.year
    march = datetime(y, 3, 8, 7, tzinfo=timezone.utc)
    nov = datetime(y, 11, 1, 6, tzinfo=timezone.utc)
    start = march + timedelta(days=(6 - march.weekday()) % 7)
    end = nov + timedelta(days=(6 - nov.weekday()) % 7)
    return start <= now < end


# ---------------------------------------------------------------- grouping

# Words in almost every crime headline: sharing only these ("arrest made in fatal shooting")
# says nothing about whether two headlines are the same incident.
CRIME_STOCK = set("""arrest arrested arrest made fatal fatally shooting shot shoot killed kill killing police man woman men
women people person dead deadly death die died dy charged charge suspect crash injured hurt hospitalized
investigating investigate investigation year old teen boy girl involved connection
missing sheriff sheriff' deputy
convicted conviction sentence sentenced sentencing guilty plea plead pleaded indicted indictment trial jury
judge court prison jail probation learn officer rescue rescued rescuing
accused accuse accusing alleged allegedly
sexual sexually
gunshot wound
serious seriously
steal stealing theft thief thieve""".split())
# Nov 6: "missing" and "sheriff" chained a missing Lockland girl, a missing Texas teen and a change
# to Sheriff patrols in Whitewater Township into one story.
# Nov 11: court words ("convicted… learn sentences") joined Adams County corrections officers with a
# Warren County couple's sex-crimes case, and "officer rescues woman from burning…" joined a Nov 7
# apartment rescue with a Nov 10 car-fire rescue in Hamilton.
# Nov 12: "14-year-old … accused" joined a Georgetown (Brown County) stabbing to a Cincinnati
# juvenile sexual-assault case.
# Nov 13: "sexually assaulting" joined a Colerain Township man's case to that same CUF juvenile case.
# Nov 20: "gunshot wound(s)" joined a Nov 18 Fairfield shooting to the Westwood 4-year-old's death, which
# then showed Fairfield as its place and lost its City Hall label.
# Nov 30: "left seriously" (hurt/injured) joined WCPO's Walnut Hills shooting on McMillan Avenue with its
# Middletown two-vehicle crash: "Person left seriously hurt after shooting" / "Two left seriously injured after crash".
# Dec 15: "stealing" (plus "donation") joined FOX19's "Police seek man suspected of stealing donation box for fallen
# police officer" with three reports of a donation jar stolen for a baby needing a liver transplant, and the
# fallen-officer headline titled the entry. Theft words are crime vocabulary like "shooting". Not "stolen": in
# "stolen dealership car" it describes the thing taken, and it is what tied Nov 24's three reports of one Fairfield
# Township joyride ("3 juveniles arrested, stolen dealership car recovered…" / "…vehicle stolen from dealership").
# ("assaulted" and "sex" stay distinctive: "officers assaulted" and "sex offender" name one story.)

# Same idea for road and traffic coverage (Nov 11: "traffic", "drivers", "detour", "work" joined the
# Riverside Drive beaver delays with the Brent Spence Bridge closures).
TRAFFIC_STOCK = set("""traffic driver driving detour closure close closing closed lane ramp road construction
project work delay delayed commute commuter""".split())


# Explainer and service-headline formulas ("here's what you can expect", "what to know", "need to know"):
# they name no story. Nov 24: WVXU's "Traveling for the holidays? Here's what you can expect" and Local 12's
# "Christkindlmarkt returns to Cincinnati; here's what you can expect this holiday season" showed as one entry.
EXPLAINER_STOCK = {"here", "here'", "expect", "know", "need", "everything"}


# A kind of school, not its name: "Middle School" is shared by every middle school
# (Nov 6: a Colerain Middle School visitor joined New Richmond Middle School threats).
SCHOOL_WORDS = {"school", "middle", "high", "elementary", "academy", "junior", "senior", "prep", "preparatory"}


# Same idea for election coverage (Nov 4: "Democrat … wins race", "election results, Nov. 3",
# "levy passes" chained 83 different election stories into one).
ELECTION_STOCK = set("""election elect elected reelection win won winner race result live update nov day night democrat
democratic republican gop defeat beat seat vote voted voter ballot district congressional statewide victory claim
concede lead narrow projected project call poll levy pass passe fail flip incumbent candidate general midterm
issue amendment measure office map county state did across""".split())

# Same idea for Statehouse coverage: every bill "moves forward" and ends up "heading to Gov. DeWine's desk";
# only its name or subject says which bill. Dec 3: "Charlie Kirk American Heritage Act moves forward in Ohio"
# joined a guardianship bill "named after local man" that also "moves forward", and an anti-abortion video bill
# "heading to Gov. DeWine's desk" joined an indecent-exposure bill also "heading to Gov. DeWine's desk".
# Only those phrase words: "bill", "lawmakers" and "DeWine" still count, because outlets covering one bill
# often share little else ("Charlie Kirk bill advances…" / "…Ten Commandments bill honoring Charlie Kirk";
# "DeWine signs bill lifting restrictions on short-barrel guns, suppressors" / "DeWine signs SB 214…").
LEGISLATION_STOCK = set("""move forward heading desk gov""".split())
# On a bill-signing day those words are no longer rare: the governor signs and vetoes a dozen different bills at once
# and every outlet writes "DeWine signs bill…" (Dec 31, the outgoing governor's last day to act: "dewine" was in 18
# of the run's 222 headlines and "bill" in 15, and "Local judges will lose power under bill signed by Gov. Mike DeWine",
# "Gov. Mike DeWine signs bill approving blackout license plates in Ohio" and "New law in Ohio requires all driving
# tests be conducted in English" joined the data center bill's coverage as one 12-headline Biggest lead, titled by the
# judges story). When one of these words is in at least this many of the run's headlines, it's a bill-signing day, and
# any of them that two headlines share ("signed", "Mike" too) count together as a single specific word, so it takes the
# bill's subject as well ("traffic cameras" + "DeWine vetoes bill"; "data center" + "DeWine signs bill") to join two
# headlines. Not zero: the Dispatch's "DeWine vetoes bill that
# allowed voters to OK local traffic cameras" shares only "cameras" with the other outlets' versions besides these words
# ("traffic" and "voters" are stock words), and it would have split off. On an ordinary day, with one bill in the news,
# each still counts.
LEGISLATION_BUSY = set("""dewine governor bill law lawmaker legislation legislature statehouse sign signed veto vetoe
vetoed mike""".split())
LEGISLATION_BUSY_HEADLINES = 6
BUSY_TODAY = set()

# Words in a large share of this run's headlines (set in cluster()): on a big event day they're
# everywhere, so sharing one proves nothing. A single big story stays well below this share.
COMMON_SHARE = 0.12
COMMON_TODAY = set()

_PLACE_WORDS = None


def place_words():
    """Words from neighborhood and town names (walnut, hill, price…): a shared place isn't a shared story."""
    global _PLACE_WORDS
    if _PLACE_WORDS is None:
        try:
            cfg = json.loads(CONFIG_PATH.read_text())
        except Exception:
            cfg = {}
        _PLACE_WORDS = set().union(*(tokens(t) for t in cfg.get("local_terms", []) + cfg.get("other_municipalities", [])), set())
    return _PLACE_WORDS


def distinctive(shared):
    """Shared words that actually point at one story: not crime vocabulary, not a neighborhood name."""
    return (shared - CRIME_STOCK - ELECTION_STOCK - TRAFFIC_STOCK - EXPLAINER_STOCK - LEGISLATION_STOCK - COMMON_TODAY
            - place_words())


def same_story(a_tokens, b_tokens):
    if not a_tokens or not b_tokens:
        return False
    # Two specific shared words, or one plus the same place ("20" + "Norwood"). A place with only
    # crime words ("Walnut Hills shooting") isn't enough: different incidents, same neighborhood.
    shared_all = a_tokens & b_tokens
    specific = distinctive(shared_all)
    # On a bill-signing day the shared Statehouse words ("DeWine signs bill") count once, together (see LEGISLATION_BUSY).
    # They never stand in for the specific word next to a shared place: "Ohio" + "DeWine signs bill" isn't one story.
    statehouse = 1 if shared_all & BUSY_TODAY else 0
    if len(specific) + statehouse < 2 and not (specific and shared_all & place_words()):
        return False
    shared = len(a_tokens & b_tokens)
    jaccard = shared / len(a_tokens | b_tokens)
    return jaccard >= 0.34 or (shared >= 4 and jaccard >= 0.22)


def _slug_text(url):
    """Words from an article's web address ("/officers-assaulted-short-vine-halloween/") — often the clearest summary."""
    if not url or "news.google.com" in url:
        return ""
    path = urlparse(url).path.lower()
    for tag in SLUG_TAGS:
        path = re.sub(r"(?<![a-z0-9])" + re.escape(tag) + r"(?![a-z0-9])", "-", path)
    return " ".join(p for p in re.split(r"[/_.\-]+", path)
                    if p.isalpha() and len(p) > 2 and p not in SLUG_JUNK)


def _content_words(text):
    """Headline words in order, minus filler — for two-word phrases like "short vine" or "officers assaulted"."""
    out = []
    for w in re.findall(r"[a-z0-9']+", (text or "").lower()):
        t = tokens(w)
        out.extend(t)
    return out


SLUG_JUNK = {"article", "articles", "news", "local", "story", "stories", "amp", "html", "htm", "index", "politics",
             "wcpo", "wlwt", "fox", "wkrc", "wvxu", "enquirer", "cincinnati", "region", "metro", "community"}
# Topic tags a newsroom appends to many unrelated web addresses. They say nothing about the story
# (Nov 26: Local 12 ended a Whitewater Township house fire's, an I-275 crash's and an I-75 crash's
# addresses with "...-emergency-rapid-response-...", and that shared phrase joined all three as one entry).
# Local 12 also ends its feel-good stories with "...-good-cause-..." (Dec 21: a Cincinnati barber's free haircuts and
# college EMTs delivering a baby in Vermont showed as one entry; Dec 9 and Dec 17 had the same kind of pairing).
SLUG_TAGS = ("emergency-rapid-response", "good-cause")
# Words too common in local news to make a two-word phrase distinctive ("year-old boy", "man killed").
# Also feel-good stock wording (Dec 11: FOX19's "Community rallies to help riders after 11 horses killed in fire"
# and WLWT's "Hamilton community rallies around widowed dad…" showed as one entry, joined by "community rallies").
PHRASE_GENERIC = {"year", "old", "man", "woman", "boy", "girl", "people", "person", "teen", "child", "says", "said",
                  "report", "new", "day", "night", "week", "month", "first", "election", "vote", "voter",
                  "community", "rally"}
_STOCK_PHRASES = None


def stock_phrases():
    """
    Two-word phrases that recur every day in local news, so sharing one proves nothing: the City terms
    and neighborhood names from config.json ("city council", "police officer", "walnut hill").
    """
    global _STOCK_PHRASES
    if _STOCK_PHRASES is None:
        try:
            cfg = json.loads(CONFIG_PATH.read_text())
        except Exception:
            cfg = {}
        terms = [t for g in cfg.get("city_relevance", []) for t in g.get("terms", [])]
        terms += cfg.get("local_terms", []) + cfg.get("cincinnati_anchors", []) + cfg.get("other_municipalities", [])
        terms += ["police officer", "police officers", "city council", "school board", "county commissioners",
                  "fire department", "police department", "police chief", "news conference"]
        out = set()
        for t in terms:
            seq = _content_words(t)
            out |= set(zip(seq, seq[1:]))
        _STOCK_PHRASES = out
    return _STOCK_PHRASES


_CITY_ROLES = None
_OFFICIAL_WORDS = None
_NAME_WORDS = None
# City roles held by people who are in many different stories a day: sharing one proves nothing about the story.
OFFICE_ROLES = {"City Manager", "City staff", "Mayor", "Council", "City Hall"}


def _load_roles():
    global _CITY_ROLES, _OFFICIAL_WORDS, _NAME_WORDS
    try:
        cfg = json.loads(CONFIG_PATH.read_text())
    except Exception:
        cfg = {}
    # City roles: the City-relevance groups, minus Police/Fire (whose words are in every crime report)
    # and state/federal legislation.
    _CITY_ROLES = [(g["label"], [term_regex(t) for t in g.get("terms", [])]) for g in cfg.get("city_relevance", [])
                   if not g.get("incident_rule") and g.get("kind") != "legislation"]
    terms = [t for g in cfg.get("city_relevance", []) for t in g.get("terms", [])] + cfg.get("cincinnati_anchors", [])
    _OFFICIAL_WORDS = set().union(*(tokens(t) for t in terms), set())
    # Words from the names of City departments and offices ("Water Works", "Cincinnati Health Department"): two
    # headlines that both name the department share these whatever the story is.
    _NAME_WORDS = set().union(*(tokens(t) for g in cfg.get("city_relevance", []) for t in g.get("terms", [])
                                if any(ch.isupper() for ch in t)), set())


def _city_roles(title):
    """Which City roles a headline names ("police chief" -> City staff, "council member" -> Council)."""
    if _CITY_ROLES is None:
        _load_roles()
    return {label for label, rxs in _CITY_ROLES if first_hit(rxs, title)}


def department_name_words():
    """Words from capitalized City terms, the names of departments and people (water, work, health, department…)."""
    if _NAME_WORDS is None:
        _load_roles()
    return _NAME_WORDS


OPINION = re.compile(r"\|\s*(?:Opinion|Letters?|Editorial|Commentary)\s*$", re.I)


def official_words():
    """Words from City officials' names and City terms (pureval, long, kearney…): in many stories every day."""
    if _OFFICIAL_WORDS is None:
        _load_roles()
    return _OFFICIAL_WORDS


TITLE_CASE_SHARE = 0.6     # "Two Cincinnati Police Officers Assaulted…" — capitals mean nothing in such headlines
GENERIC_NAMES = {"cincinnati", "cincy", "ohio", "kentucky", "indiana", "police", "city", "county", "council",
                 "explainer", "watch", "update", "breaking", "video", "photos", "tri-state", "tri"}


def _proper_words(title):
    """Capitalized words that aren't the first word: places, names, events (Short Vine, Halloween, Riley Green)."""
    words = re.findall(r"[A-Za-z][A-Za-z'\-]*", title or "")
    if len(words) < 3:
        return set()
    caps = [w for w in words[1:] if w[0].isupper()]
    if len(caps) / max(1, len(words) - 1) > TITLE_CASE_SHARE:
        return set()
    out = set()
    for w in caps:
        if w.isupper() and len(w) > 4:          # "EXPLAINER", "BREAKING" labels
            continue
        out |= tokens(w)
    return out - GENERIC_NAMES


# Street names ("May Street", "Sparkle Drive", "E. McMillan St."): the same street in two crime
# reports from the same day is the same incident (Nov 16: one Walnut Hills homicide on May Street
# showed as four entries; one Roselawn shooting on Sparkle Drive as two). Kept as the last name word
# plus the street type, so "East McMillan Street" in a web address matches "E. McMillan St." in a summary.
STREET_TYPES = {"street": "street", "st": "street", "avenue": "avenue", "ave": "avenue", "road": "road", "rd": "road",
                "drive": "drive", "boulevard": "boulevard", "blvd": "boulevard", "lane": "lane",
                "pike": "pike", "parkway": "parkway", "pkwy": "parkway", "circle": "circle"}
# Not "Court" ("Supreme Court"), "Place" ("took place") or "Dr." ("Dr. Grant"): in news text those are rarely streets.
STREET_TEXT = re.compile(r"\b([A-Z][a-z']+)\.?\s+(" + "|".join(sorted(STREET_TYPES, key=len, reverse=True))
                         + r")\b", re.I)
STREET_NOT_NAMES = {"the", "a", "an", "on", "off", "of", "in", "at", "near", "to", "and", "one", "two", "this", "that",
                    "side", "dead", "end", "same", "main", "wall", "high", "front", "back", "busy", "city", "county",
                    "state", "new", "old", "private", "public", "residential", "dr", "st"}
# What happened there: the two reports must share one of these, not just "police" or "man".
STREET_INCIDENT = (CRIME_STOCK - {"police", "man", "woman", "men", "women", "people", "person", "year", "old", "teen", "boy",
                                  "girl", "involved", "connection", "officer", "learn", "judge", "court", "investigating",
                                  "investigate", "investigation", "sheriff", "sheriff'", "deputy", "missing"}) \
    | {"fire", "blaze", "stabbing", "stabbed", "robbery", "robbed", "carjacking", "explosion", "gunfire"}
# More crime-report vocabulary: rare on a given day, but it never shows two reports are about one incident.
RARE_NOT_SPECIFIC = {"assault", "assaulted", "assaulting", "victim", "custody", "manhunt", "gunman", "gun", "weapon",
                     "armed", "injury", "injure", "wanted", "search", "searching", "deputie", "detective",
                     "hospital", "critical", "condition", "stable", "scene", "standoff", "chase", "pursuit",
                     "theft", "stolen", "steal", "burglary", "fraud", "vehicle", "car", "truck", "motorcycle",
                     "pedestrian", "rollover", "home", "house", "apartment", "residence", "business", "store"}
# Names too wide to tell two places apart: the whole city, county or region.
# A fire in one neighborhood the same morning (Nov 17: one 3-alarm fire in Oakley showed as four entries,
# worded "large fire burning commercial building", "3-alarm blaze", "roads blocked off", "storage facility").
FIRE_WORDS = {"fire", "blaze", "flame", "inferno"}
FIRE_WINDOW_HOURS = 6
# A crash on the same interstate within a few hours (Nov 25: one deadly I-275 crash near Turkeyfoot Road showed
# as two entries, worded "32-year-old Newport man hit, killed running across I-275 after crash" and "All lanes
# reopened on Interstate 275 after serious crash in Kenton County"; outlets wrote "I-275", "Interstate 275" and
# "i-275" in web addresses, and no other word tied them).
HIGHWAY_TEXT = re.compile(r"(?<![A-Za-z0-9])(?:I|Interstate)[\s\-]?(\d{2,3})(?![0-9])", re.I)
HIGHWAY_OUTCOME = {"struck", "hit", "killed", "fatal", "fatally", "die", "died", "dead", "pedestrian", "wrong", "overturn",
                   "overturned", "rollover", "fiery"} | FIRE_WORDS | {"flaming"}
# A vehicle fire is an outcome too, not just "fiery" (Dec 22: one car fire on I-75 NB at the Norwood Lateral showed as
# two entries; Local 12's "At least one lane open after multi-car incident, fire on I-75" shared only "I-75" and "fire").
HIGHWAY_WINDOW_HOURS = 12
HIGHWAY_MAX_GROUPS = 8
PLACE_WIDE = {"cincinnati", "cincy", "queen city", "tri-state", "tristate", "northern kentucky", "nky", "hamilton county",
              "downtown", "ohio river", "butler county", "warren county", "clermont county", "boone county",
              "kenton county", "campbell county", "brown county", "dearborn county"}
_PLACE_NAMES = None


def _named_places(it):
    """Neighborhoods and towns an article names, as written ("Walnut Hills", "Newport"), minus the whole city/region."""
    global _PLACE_NAMES
    if _PLACE_NAMES is None:
        try:
            cfg = json.loads(CONFIG_PATH.read_text())
        except Exception:
            cfg = {}
        people = " | ".join(t for g in cfg.get("city_relevance", []) for t in g.get("terms", []))
        anchors = [a for a in cfg.get("cincinnati_anchors", []) if not a.isupper() and a not in people]   # not CPD, Pureval…
        names = {n for n in cfg.get("local_terms", []) + cfg.get("other_municipalities", []) + anchors
                 if n.lower() not in PLACE_WIDE}
        _PLACE_NAMES = [(n.lower(), re.compile(r"(?<![A-Za-z])" + re.escape(n) + r"(?![A-Za-z])"),
                         re.compile(r"(?<![a-z])" + re.escape(n.lower().replace("-", " ").replace(".", "")) + r"(?![a-z])"))
                        for n in sorted(names, key=len, reverse=True)]
    text = f"{it['title']} {(it.get('summary') or '')[:240]}"
    slug = _slug_text(it.get("link"))
    # "Hamilton County" is the county, not the city of Hamilton (Nov 23: a Local 12 web address's
    # "...hamilton-county..." read as Hamilton tied two unrelated Hamilton County police stories).
    for wide in PLACE_WIDE:
        if " " in wide:
            text = re.sub(r"(?i)(?<![a-z])" + re.escape(wide) + r"(?![a-z])", " ", text)
            slug = re.sub(r"(?<![a-z])" + re.escape(wide) + r"(?![a-z])", " ", slug)
    found = set()
    for low, rx, rx_slug in _PLACE_NAMES:
        if rx.search(text) or rx_slug.search(slug):
            text, slug = rx.sub(" ", text), rx_slug.sub(" ", slug)     # "East Walnut Hills" isn't also "Walnut Hills"
            found.add(low)
    return found


def _streets(it):
    out = set()
    title, summary = it["title"], (it.get("summary") or "")[:240]
    for text, cased in ((title, True), (summary, True), (_slug_text(it.get("link")), False)):
        for m in STREET_TEXT.finditer(text):
            name, kind = m.group(1), m.group(2).lower()
            if cased and not (name[0].isupper() and m.group(2)[0].isupper()):
                continue           # "the street", "on the road": not a street name
            if name.lower() in STREET_NOT_NAMES:
                # A two-word name whose last word isn't a name on its own: "Queen City Avenue" (Nov 23: one
                # deadly Westwood crash on Queen City Avenue showed as three entries). Keep both words.
                prev = re.search(r"([A-Za-z][a-z']+)\s+$", text[:m.start()])
                if not prev or prev.group(1).lower() in STREET_NOT_NAMES or (cased and not prev.group(1)[0].isupper()):
                    continue
                name = f"{prev.group(1)} {name}"
            out.add(f"{name.lower()} {STREET_TYPES[kind]}")
    return out


def _highways(it):
    """Interstates an article names in its headline, summary or web address: {"275"} for "I-275" or "interstate-275"."""
    link = it.get("link") or ""
    path = "" if "news.google.com" in link else re.sub(r"[-_/.]+", " ", urlparse(link).path)
    text = f"{it['title']} {(it.get('summary') or '')[:240]} {path}"
    return {m.group(1) for m in HIGHWAY_TEXT.finditer(text)}


# A person's full name in a summary ("Gary Reece", "Domonic Davis"): two capitalized words in a row. Follow-up
# stories about a victim often share nothing else (Dec 25: FOX19's "'I can't get him back': Mother spends Christmas
# Eve mourning son killed in Roselawn" and Local 12's "'Over a game': Mother speaks after shooting in Roselawn leaves
# 1 dead, 2 charged" showed as two entries; both summaries name Gary Reece).
FULL_NAME = re.compile(r"(?<![A-Za-z'’.])([A-Z][a-z]+(?:-[A-Z][a-z]+)?)\s+([A-Z][a-z]+(?:-[A-Z][a-z]+)?)(?![A-Za-z])")
# Capitalized words that aren't part of a person's name.
NOT_NAME_WORDS = {"the", "a", "an", "this", "that", "these", "those", "his", "her", "their", "our", "its", "one", "two",
                  "three", "four", "five", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
                  "january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
                  "november", "december", "jan", "feb", "aug", "sept", "oct", "nov", "dec", "christmas", "eve", "new",
                  "year", "years", "thanksgiving", "easter", "halloween", "day", "north", "south", "east", "west",
                  "northern", "southern", "eastern", "western", "street", "avenue", "road", "drive", "lane", "park",
                  "police", "fire", "sheriff", "county", "township", "department", "office", "court", "hospital",
                  "university", "college", "school", "center", "church", "state", "federal", "united", "states",
                  "american", "national", "news", "said", "says", "according", "after", "before", "when", "while",
                  "if", "in", "on", "at", "of", "for", "with", "and", "but", "or", "as", "by", "from", "to"}
# A name right after a title is an official, spokesperson or professional who speaks in many different stories a day
# ("Capt. Danita Pettis told WCPO", "Prosecutor Connie Pillich said"): it never ties two stories.
NAME_TITLE_BEFORE = re.compile(r"(?:\b(?:Capt|Captain|Lt|Lieutenant|Sgt|Sergeant|Officer|Detective|Det|Chief|Sheriff|"
                               r"Deputy|Prosecutor|Judge|Coroner|Mayor|Councilmember|Councilman|Councilwoman|"
                               r"Commissioner|Rep|Sen|Gov|Governor|Senator|Representative|Dr|Doctor|Coach|Pastor|Rev|"
                               r"Director|Superintendent|President|Spokesperson|Spokesman|Spokeswoman|Attorney|"
                               r"Lawyer|Manager|Officials?|Councilmembers?)\.?\s*,?\s*)$", re.I)


def _people(it):
    """Full names of people a summary mentions ("gary reece"), minus places, officials and anyone named with a title."""
    summary = DATELINE.sub("", (it.get("summary") or "")[:240])
    out = set()
    for m in FULL_NAME.finditer(summary):
        first, last = m.group(1), m.group(2)
        words = {first.lower(), last.lower()}
        if words & NOT_NAME_WORDS or words & GENERIC_NAMES:
            continue
        if any(tokens(w) & (place_words() | official_words()) for w in (first, last)):
            continue
        if last.lower() in STREET_TYPES:
            continue
        if NAME_TITLE_BEFORE.search(summary[:m.start()]):
            continue
        out.add(f"{first.lower()} {last.lower()}")
    return out


def _names_person(it, name):
    """Does an article name this person anywhere: headline, summary or web address ("...-gary-reece-...")?"""
    text = re.sub(r"[^a-z]+", " ", f"{it['title']} {(it.get('summary') or '')[:240]}".lower())
    return f" {name} " in f" {text} " or f" {name} " in f" {_slug_text(it.get('link'))} "


def _profile(it):
    text = f"{it['title']} {(it.get('summary') or '')[:240]} {_slug_text(it.get('link'))}"
    seq = _content_words(it["title"]) + ["|"] + _content_words(_slug_text(it.get("link")))
    return {"rich": tokens(text), "proper": _proper_words(it["title"]), "streets": _streets(it), "people": _people(it),
            "highways": _highways(it), "roles": _city_roles(it["title"]),
            "headline": tokens(f"{it['title']} {_slug_text(it.get('link'))}"),
            "bigrams": {(a, b) for a, b in zip(seq, seq[1:])
                        if "|" not in (a, b) and a != b
                        and not ({a, b} & (PHRASE_GENERIC | CRIME_STOCK | ELECTION_STOCK | TRAFFIC_STOCK | EXPLAINER_STOCK
                                           | LEGISLATION_STOCK))}}


def _merge_related(clusters, window_hours=18):
    """
    Second pass: join stories the headline check missed because outlets worded them differently
    ("officers injured after Short Vine crowds" / "officers assaulted… near UC").
    Two groups join only when one article in each matches the other article directly, within the
    same day — never on a group's pooled words, which grow with every join until they match
    anything (Nov 3: a shooting story swallowed Halloween stories and a Taco Bell robbery).
    A pair of articles matches when they have
      - nearly the same headline (the same story arriving twice, via an outlet and via Google), or
      - a distinctive two-word phrase in common ("officers assaulted", "short vine") plus 4+ shared words, or
      - 2+ names or places in common and a solid weighted share of their words.
    Phrases that recur daily (City terms, neighborhood names) or that show up across many of today's
    groups don't count, and neither do generic words ("year-old", "election").
    """
    for c in clusters:
        for it in c["items"]:
            if "_prof" not in it:
                it["_prof"] = _profile(it)
    n = len(clusters)
    df, bdf, sdf, hdf, hwdf, pdf = {}, {}, {}, {}, {}, {}
    for c in clusters:
        for t in set().union(*(it["_prof"]["headline"] for it in c["items"])):
            hdf[t] = hdf.get(t, 0) + 1
        for t in set().union(*(it["_prof"]["rich"] for it in c["items"])):
            df[t] = df.get(t, 0) + 1
        for b in set().union(*(it["_prof"]["bigrams"] for it in c["items"])):
            bdf[b] = bdf.get(b, 0) + 1
        for s in set().union(*(it["_prof"]["streets"] for it in c["items"])):
            sdf[s] = sdf.get(s, 0) + 1
        for h in set().union(*(it["_prof"]["highways"] for it in c["items"])):
            hwdf[h] = hwdf.get(h, 0) + 1
        for p in set().union(*(it["_prof"]["people"] for it in c["items"])):
            pdf[p] = pdf.get(p, 0) + 1
    idf = {t: math.log((n + 1) / (k + 0.5)) for t, k in df.items()}
    stock = stock_phrases()
    window = window_hours * 3600

    def pair(x, y):
        if abs((x["published"] - y["published"]).total_seconds()) > window:
            return False
        tx, ty = x["_tok"], y["_tok"]
        if tx and ty and len(tx & ty) / len(tx | ty) >= 0.6 and len(distinctive(tx & ty)) >= 2:
            return True
        # The headline test from the first pass. The first pass puts each article in the first group it
        # matches, so an article that matches two groups never joins them (Nov 11: "Hamilton, Fairfield
        # officers pull woman from burning car" stayed apart from the WCPO and Local 12 versions).
        if same_story(tx, ty):
            return True
        # Word-for-word the same headline from two outlets, with at least one specific word: a syndicated copy
        # (Nov 23: Sinclair's WHP Harrisburg ran Local 12's "1 hospitalized after being shot with crossbow in
        # Cincinnati" word for word; "crossbow" alone fell short of the two-word test, so it showed twice).
        if x["title"].strip().lower() == y["title"].strip().lower() and distinctive(tx) - GENERIC_NAMES:
            return True
        px, py = x["_prof"], y["_prof"]
        shared = px["rich"] & py["rich"]
        phrases = {b for b in px["bigrams"] & py["bigrams"] if bdf.get(b, 0) <= 4 and b not in stock}
        if phrases and len(distinctive(shared)) + (1 if shared & BUSY_TODAY else 0) >= 4:
            return True
        # The same street in two crime reports ("shooting near May Street" / "shot on May Street"), as long
        # as the street isn't in many of today's groups and the two don't name different places
        # (Washington Street in Covington and Washington Street in Newport are different streets).
        streets = {s for s in px["streets"] & py["streets"] if sdf.get(s, 0) <= 4}
        if streets and shared & STREET_INCIDENT:
            gx, gy = _named_places(x), _named_places(y)
            if not (gx and gy and not gx & gy):
                return True
        # The same unusual thing in the same neighborhood, in two incident reports (Nov 23: a man shot "by arrow on
        # Purcell Avenue" and "with an arrow in East Price Hill" showed as two stories, and only the web addresses
        # tied them: "...bow-arrow-cincinnati-east-price-hill-purcell..."). The word must be in the headline or web
        # address, specific (not crime, traffic or place vocabulary), and rare today (in at most 3 of today's
        # first-pass groups, which may be pieces of the one story); the reports must name the same neighborhood
        # or town and share a word for what happened.
        rare = {t for t in distinctive(px["headline"] & py["headline"]) - GENERIC_NAMES - STREET_INCIDENT - RARE_NOT_SPECIFIC
                if hdf.get(t, 0) <= 3}
        if rare and shared & STREET_INCIDENT:
            gx, gy = _named_places(x), _named_places(y)
            if gx & gy:
                return True
        # A fire in the same neighborhood or town within a few hours, when both headlines are about the fire and
        # share one more specific word ("large", "3-alarm", "building", "displaced"). The place alone never
        # joins two stories; it has to be a fire, close in time, with another word in common.
        if (tx & FIRE_WORDS and ty & FIRE_WORDS
                and abs((x["published"] - y["published"]).total_seconds()) <= FIRE_WINDOW_HOURS * 3600
                and distinctive(tx & ty) - FIRE_WORDS):
            gx, gy = _named_places(x), _named_places(y)
            if gx & gy:
                return True
        # A crash on the same interstate within a few hours, when both headlines (or web addresses) share the
        # same outcome ("struck", "killed", "pedestrian"), not just "crash": I-71 has a fender-bender most days.
        # The highway mustn't be in many of today's first-pass groups (Nov 25's one crash was in 5 of them, all
        # pieces of the one story). Two reports that name different towns stay apart (an I-75 crash in Florence
        # and one in Lockland the same day are two crashes).
        highways = {h for h in px["highways"] & py["highways"] if hwdf.get(h, 0) <= HIGHWAY_MAX_GROUPS}
        if (highways and px["headline"] & py["headline"] & HIGHWAY_OUTCOME
                and abs((x["published"] - y["published"]).total_seconds()) <= HIGHWAY_WINDOW_HOURS * 3600):
            gx, gy = _named_places(x), _named_places(y)
            if not (gx and gy and not gx & gy):
                return True
        # The same person in the same City role, on the same day (Nov 30: the Enquirer's "Ex-Police Chief Theetge and
        # city meeting behind closed doors today" and WLWT's "Appeal hearing expected to begin Monday for fired
        # Cincinnati police chief" showed as the City Hall lead and #2; WLWT names Theetge only in its summary and web
        # address). The name must be capitalized in one headline, named somewhere in both articles, rare today (in at
        # most 3 of today's first-pass groups), and not a City official's own name (Pureval, Long… are in many
        # different stories a day); both headlines must name the same City role ("police chief", "council").
        if px["roles"] & py["roles"]:
            person = {t for t in distinctive((px["proper"] | py["proper"]) & shared) - GENERIC_NAMES - official_words()
                      if df.get(t, 0) <= 3}
            if person:
                return True
        # The same City department's business in both headlines, sharing two specific words (headline or web address), same day
        # (Dec 8: the Budget Committee's water rate vote showed as four City Hall entries: "City Council budget
        # committee advances proposed water rate hike", "Cincinnati water rate increase to replace aging pipes moving
        # forward", "Cincinnati residents face potential 50%+ water bill hike as rate plan moves forward" and Axios's
        # "Cincinnati's water rate vote could cost you more at the tap" share only "water" and "rate"). Only department
        # roles count (Water & Sewers, Transportation, Zoning…), not Council, the Mayor or the City Manager, who are in
        # many different stories a day. At least one shared word must be about the story, not the department's name
        # ("Cincinnati Health Department" in two headlines is not one story); opinion pieces stay apart from the news
        # (Nov 18: "Cincinnati should approve water rate hikes one year at a time | Opinion" would otherwise have
        # titled the news story); and two reports that name different neighborhoods or towns stay apart (two water
        # main breaks the same morning are two breaks).
        dept = (px["roles"] & py["roles"]) - OFFICE_ROLES
        topic = distinctive(px["headline"] & py["headline"]) - GENERIC_NAMES
        if (dept and len(topic) >= 2 and topic - department_name_words()
                and not OPINION.search(x["title"]) and not OPINION.search(y["title"])):
            gx, gy = _named_places(x), _named_places(y)
            if not (gx and gy and not gx & gy):
                return True
        # The same person, named in full, in both articles on the same day (Dec 25: a Roselawn shooting victim's
        # mother in FOX19's and Local 12's follow-ups, both naming Gary Reece; and Domonic Davis, the boy killed at a
        # West End park in 2023, in FOX19's and WLWT's birthday stories). One article names the person in its
        # summary and the other anywhere (headline, summary or web address). The name must be rare today (in at most
        # 3 of today's first-pass groups), not an official's or anyone named with a title (a police spokesperson or
        # the prosecutor is in many different stories a day), and both articles must name the same neighborhood or
        # town: a famous name alone ("Joe Burrow") is in several different stories a day.
        people = {p for p in (px["people"] & py["people"]) | {p for p in px["people"] if _names_person(y, p)}
                  | {p for p in py["people"] if _names_person(x, p)} if pdf.get(p, 0) <= 3}
        if people and _named_places(x) & _named_places(y):
            return True
        names = distinctive(px["proper"] & py["proper"] & shared)     # "Walnut Hills" alone isn't a shared name
        if names <= SCHOOL_WORDS and not (shared & place_words()):   # "Middle School" alone isn't either
            names = set()
        if len(names) >= 2:
            w = lambda S: sum(idf.get(t, 0) for t in S)
            return w(shared) / max(1e-9, min(w(px["rich"]), w(py["rich"]))) >= 0.4
        return False

    merged = True
    while merged:
        merged = False
        for i in range(len(clusters)):
            for j in range(i + 1, len(clusters)):
                a, b = clusters[i], clusters[j]
                if any(pair(x, y) for x in a["items"] for y in b["items"]):
                    for it in b["items"]:
                        if not (it.get("link") and any(x["link"] == it["link"] for x in a["items"])):
                            a["items"].append(it)
                    a["_tok"] |= b["_tok"]
                    del clusters[j]
                    merged = True
                    break
            if merged:
                break
    for c in clusters:
        for it in c["items"]:
            it.pop("_prof", None)
    return clusters


def prefer_own_copies(items):
    """
    The same article often arrives twice: from the newsroom's own feed (with a summary and its real web
    address) and from a Google sweep (no summary, a news.google.com link, the time rounded down to the
    minute). Grouping kept whichever came first, which was usually the Google copy because of that rounding
    (Nov 18: FOX19's "Cincinnati city manager reports decrease in shootings…" showed with no summary and a
    Google link). Keep the newsroom's own copy and drop its Google twin. Google-only articles are untouched.
    """
    own = {(i["outlet"], i["title"].lower()) for i in items if not i.get("_google")}
    return [i for i in items if not (i.get("_google") and not i.get("_official") and (i["outlet"], i["title"].lower()) in own)]


def cluster(items):
    """Greedy grouping: each headline joins the first story it closely matches; then a looser second pass."""
    global COMMON_TODAY, BUSY_TODAY
    df = {}
    for it in items:
        for t in tokens(it["title"]):
            df[t] = df.get(t, 0) + 1
    COMMON_TODAY = {t for t, k in df.items() if k >= 15 and k / max(1, len(items)) > COMMON_SHARE}
    busy_day = any(df.get(t, 0) >= LEGISLATION_BUSY_HEADLINES for t in LEGISLATION_BUSY)
    BUSY_TODAY = set(LEGISLATION_BUSY) if busy_day else set()
    COMMON_TODAY |= BUSY_TODAY
    items = prefer_own_copies(items)
    clusters = []
    for it in sorted(items, key=lambda x: x["published"]):
        it["_tok"] = tokens(it["title"])
        # Compare with each headline already in a group, not the group's pooled words: a pool grows
        # with every join until it matches unrelated stories ("shooting", "arrested", "election").
        homes = [c for c in clusters if any(same_story(it["_tok"], x["_tok"]) for x in c["items"])]
        home = homes[0] if homes else None
        if home is None:
            clusters.append({"items": [it], "_tok": set(it["_tok"])})
        else:
            # A headline that directly matches an article in two groups bridges them (Dec 23: Ohio
            # Capital Journal's "Split Ohio Supreme Court overhauls home rule precedent in city tobacco
            # ban case" matched both WSYX's tobacco-ban story and Ideastream's "home rule" story, but
            # joined only the first, so one ruling showed as two City Hall entries).
            for other in homes[1:]:
                home["items"].extend(other["items"])
                home["_tok"] |= other["_tok"]
                clusters.remove(other)
            # Skip exact duplicates (same outlet re-listing the same headline/link).
            if any(x["link"] == it["link"] or (x["outlet"] == it["outlet"] and x["title"] == it["title"]) for x in home["items"]):
                continue
            home["items"].append(it)
            home["_tok"] |= it["_tok"]
    return _merge_related(clusters)


# ---------------------------------------------------------------- City relevance

# Outlet names contain "Cincinnati"; strip them before asking "is this story about Cincinnati?"
OUTLET_NAMES = re.compile(r"Cincinnati Enquirer|WCPO 9 Cincinnati|WCPO Cincinnati|cincinnati\.com|"
                          r"Cincinnati Public Radio|Signal Cincinnati|Cincinnati Business Courier|CityBeat", re.I)


AMBIGUOUS_LOCAL = {"downtown"}


class Rules:
    """Everything from config.json that scoring needs, compiled once."""

    def __init__(self, cfg, extra_anchors=()):
        self.cfg = cfg
        self.th = cfg["thresholds"]
        self.summary_weight = self.th.get("summary_weight", 0.8)
        self.groups = [{
            "label": g["label"],
            "kind": g.get("kind", "city"),
            "weight": g["weight"],
            "terms": [term_regex(t) for t in g["terms"]],
            "requires": [term_regex(t) for t in g.get("requires_any", [])],
            "national": g.get("national", False),
            "incident_rule": g.get("incident_rule", False),
        } for g in cfg["city_relevance"]]
        ir = cfg.get("incident_rule", {})
        self.incident_terms = [term_regex(t) for t in ir.get("incident_terms", [])]
        self.business_terms = [term_regex(t) for t in ir.get("department_business_terms", [])]
        self.incident_factor = ir.get("factor", 0.35)
        # Anywhere in the Tri-State counts as local: Cincinnati places, suburbs, and the teams.
        self.local_terms = [term_regex(t) for t in list(cfg["local_terms"]) + list(cfg.get("other_municipalities", []))
                            + list(cfg.get("cincinnati_anchors", [])) + list(cfg.get("local_teams", []))]
        self.ohio_terms = [term_regex(t) for t in cfg.get("ohio_terms", ["Ohio"])]
        self.down_terms = [term_regex(t) for t in cfg.get("downweight_terms", [])]
        self.breaking_terms = [term_regex(t) for t in cfg.get("breaking_terms", [])]
        self.local_outlets = {s["name"] for s in cfg["sources"] if not s.get("sweep") and not s.get("statewide")}
        # Every newsroom with its own feed here (local and statewide), not the Google sweeps' pickups.
        self.newsroom_outlets = {s["name"] for s in cfg["sources"] if not s.get("sweep")}
        # Newsrooms that can trigger the breaking-news alert (not the City's own press releases).
        self.alert_outlets = {s["name"] for s in cfg["sources"]
                              if not s.get("sweep") and not s.get("statewide") and not s.get("official")}
        # "Greater Cincinnati", "Tri-State"…: the region, not the City. Blanked out before the place
        # check and City-term matching (so "Greater Cincinnati police" isn't "Cincinnati police"),
        # except in names that really are City (Greater Cincinnati Water Works).
        self.regional = [term_regex(t) for t in cfg.get("regional_phrases", [])]
        self.regional_keep = [term_regex(t) for t in cfg.get("regional_exceptions", [])]
        self.anchors = [term_regex(t) for t in list(cfg.get("cincinnati_anchors", ["Cincinnati"])) + list(extra_anchors)]
        self.anchors_i = [re.compile(rx.pattern, re.I) for rx in self.anchors]
        # "Hamilton" the city, not "Hamilton County" (which includes Cincinnati), and not
        # Cincinnati streets named after suburbs (Reading Road, Montgomery Road, Colerain Avenue...).
        # Townships (Delhi, Green, Anderson, Colerain...) are not part of the city, so they DO count as other places.
        tail = r"(?!\s+(County|Road|Rd|Avenue|Ave|Street|St|Pike|Boulevard|Blvd|Parkway))"
        self.others = [re.compile(term_regex(t).pattern + tail, term_regex(t).flags)
                       for t in list(cfg.get("other_municipalities", [])) + list(cfg.get("far_places", []))]
        self.others_i = [re.compile(rx.pattern, re.I) for rx in self.others]
        # Places outside the Tri-State (Cleveland, North Royalton...): used to spot a local station's
        # pickup of a faraway story, which isn't local just because the station ran it.
        self.far_i = [re.compile(term_regex(t).pattern, re.I) for t in cfg.get("far_places", [])]
        # Local words every city has ("Downtown"): they don't make a faraway story local (Nov 30: FOX19's
        # "Downtown to see additional police presence after shooting" was about Cleveland's Public Square).
        self.local_terms_far = [term_regex(t) for t in list(cfg["local_terms"]) + list(cfg.get("other_municipalities", []))
                                + list(cfg.get("cincinnati_anchors", [])) + list(cfg.get("local_teams", []))
                                if t.lower() not in AMBIGUOUS_LOCAL]


# TV stations start most summaries with "CINCINNATI (WKRC) —" even for suburban stories.
DATELINE = re.compile(r"^\s*[A-Z][A-Z .,'’-]{2,40}(?:\s*\([A-Za-z0-9 .]+\))?\s*[—–:-]+\s*")


def earliest(patterns, text):
    """(position, matched text) of the first match of any pattern, or (None, None)."""
    best = (None, None)
    for rx in patterns:
        m = rx.search(text)
        if m and (best[0] is None or m.start() < best[0]):
            best = (m.start(), m.group(0))
    return best


def deregion(text, rules):
    """Replace regional phrases with a neutral word, keeping City names that contain them."""
    kept = []

    def hold(m):
        kept.append(m.group(0))
        return f"\x00{len(kept) - 1}\x00"

    for rx in rules.regional_keep:
        text = rx.sub(hold, text)
    for rx in rules.regional:
        text = rx.sub("the region", text)
    return re.sub(r"\x00(\d+)\x00", lambda m: kept[int(m.group(1))], text)


def place_check(titles, summaries, rules, url_words=""):
    """
    Is the story about the City of Cincinnati?  Returns (verdict, evidence).
      'yes'   - about Cincinnati (a neighborhood, a City official or department...)
      'other' - about a different place (Delhi Township, Hamilton, Covington, Norwood...)
      'maybe' - names no place at all ("city council will hear proposals...")
    The headline decides first; then whichever place the summary mentions first; then the
    story's web address. Datelines like "CINCINNATI (WKRC) —" are ignored.
    """
    titles = deregion(titles, rules)
    summaries = [deregion(x, rules) for x in summaries]
    for text, ci in ((titles, False), (" ".join(DATELINE.sub("", x) for x in summaries), False), (url_words, True)):
        a_pos, a_hit = earliest(rules.anchors_i if ci else rules.anchors, text)
        o_pos, o_hit = earliest(rules.others_i if ci else rules.others, text)
        if a_pos is None and o_pos is None:
            continue
        # Where a City name and another place start at the same word, the longer name is the one meant (Dec 25:
        # "In Pendleton County, Kentucky…" read as Pendleton, the Cincinnati neighborhood).
        if o_pos is None or (a_pos is not None and (a_pos < o_pos or (a_pos == o_pos and len(a_hit) >= len(o_hit)))):
            return "yes", a_hit
        return "other", o_hit
    return "maybe", None


def item_matches(item, rules):
    """Which City-relevance groups one headline matches, and whether in the headline or only the summary."""
    title = deregion(OUTLET_NAMES.sub(" ", item["title"]), rules)
    summary = deregion(OUTLET_NAMES.sub(" ", item.get("summary", "")), rules)
    both = title + " " + summary
    found = []
    # "1 dead after shooting, Cincinnati police say" is a crime report, not news about the
    # Police Department. Police/Fire matches count much less on incident reports unless the
    # story is about the department itself (chief, staffing, drones, an officer-involved shooting...).
    incident = first_hit(rules.incident_terms, both)
    business = first_hit(rules.business_terms, both)
    for g in rules.groups:
        if g["requires"] and not first_hit(g["requires"], both):
            continue
        factor = rules.incident_factor if (g["incident_rule"] and incident and not business) else 1.0
        t = first_hit(g["terms"], title)
        if t:
            found.append((g, t, "headline", factor, incident if factor < 1 else None))
            continue
        s = first_hit(g["terms"], summary)
        if s:
            found.append((g, s, "summary", factor, incident if factor < 1 else None))
    if item.get("_official") and not any(f[0]["kind"] != "legislation" for f in found):
        # The City's own news releases are City news by definition.
        hall = next((g for g in rules.groups if g["label"] == "City Hall"), None)
        if hall:
            found.append((hall, "City of Cincinnati release", "source", 1.0, None))
    return found


def city_relevance(items, rules, is_local, is_ohio, place):
    """
    Score how much a story matters for City work.
      - headline matches count fully, summary-only matches count a bit less (summary_weight)
      - generic words count fully only when the story is clearly about Cincinnati
      - in a story several outlets covered, a lone summary mention doesn't count
    """
    place_factor = {"yes": 1.0, "maybe": 0.4, "other": 0.0}[place]
    per_item = [(it, item_matches(it, rules)) for it in items]
    matched_items = [(it, m) for it, m in per_item if m]
    if len(items) > 1 and len(matched_items) == 1 and all(f[2] == "summary" for f in matched_items[0][1]):
        return 0.0, [], [{"note": "only one outlet mentions it, and only in the summary", "outlet": matched_items[0][0]["outlet"]}]

    best = {}       # group label -> (weight, term, where, outlet, incident word)
    for it, found in matched_items:
        for g, term, where, factor, incident in found:
            w = g["weight"] * (rules.summary_weight if where == "summary" else 1.0) * factor
            if g["kind"] == "legislation":
                if not (is_local or is_ohio or g["national"]):
                    w *= 0.6
            else:
                w *= 1.0 if it.get("_official") else place_factor
                if not is_local:
                    w *= 0.25          # not even a Tri-State story
            if w > 0 and w > best.get(g["label"], (0,))[0]:
                best[g["label"]] = (w, term, where, it["outlet"], incident)
    order = [g["label"] for g in rules.groups]
    labels = sorted(best, key=order.index)
    score = min(sum(best[k][0] for k in labels), 10.0)
    why = [{"group": k, "term": best[k][1], "where": best[k][2], "outlet": best[k][3], "points": round(best[k][0], 2),
            **({"incident": best[k][4]} if best[k][4] else {})} for k in labels]
    return score, labels, why


# ---------------------------------------------------------------- memory between runs

def match_memory(tok, memory):
    for m in memory:
        if same_story(tok, set(m["tok"])):
            return m
    return None


def score_clusters(clusters, rules, now, memory=None):
    th = rules.th
    memory = memory or []
    stories = []
    for c in clusters:
        its = c["items"]
        outlets = sorted({i["outlet"] for i in its})
        first = min(i["published"] for i in its)
        latest = max(i["published"] for i in its)
        remembered = next((m for m in memory if any(same_story(i["_tok"], set(m["tok"])) for i in its)), None)
        if remembered:
            # Keep the time we first saw this story, so it can't come back as "new".
            first = min(first, datetime.fromisoformat(remembered["first_seen"]))
        text = OUTLET_NAMES.sub(" ", " ".join(i["title"] + " " + i["summary"] for i in its))
        # Story web addresses often name the place: local12.com/news/local/hamilton-ohio-...
        url_words = " ".join(re.sub(r"[-_/.]+", " ", urlparse(i["link"]).path) for i in its if "news.google.com" not in i["link"])
        place, place_hint = place_check(OUTLET_NAMES.sub(" ", " | ".join(i["title"] for i in its)),
                                        [OUTLET_NAMES.sub(" ", i["summary"]) for i in its], rules, url_words)
        if any(i.get("_official") for i in its):
            place, place_hint = "yes", "City of Cincinnati release"

        # A local outlet's own feed is local by definition. Results from a Google search under its name
        # (e.g. USA TODAY network stories on cincinnati.com) have to name somewhere local themselves.
        # Exception: a story whose place is far away (FOX19's pickups of Cleveland-area news, Nov 9)
        # and that names nowhere local isn't local just because a local station ran it.
        far_away = place == "other" and bool(place_hint) and bool(first_hit(rules.far_i, place_hint))
        is_local = bool(first_hit(rules.local_terms_far if far_away else rules.local_terms, text)) or (not far_away and any(
            i["outlet"] in rules.local_outlets and (not i.get("_google") or i.get("_official")) for i in its))
        is_ohio = bool(first_hit(rules.ohio_terms, text))
        city_score, reasons, why = city_relevance(its, rules, is_local, is_ohio, place)
        is_legislation = any(r in ("State law", "Federal") for r in reasons)
        # National or other-state policy news (e.g. HUD rules covered by a national site): shown in the
        # river, but never the lead story. Ohio legislation and anything local still lead normally.
        is_national = bool(reasons) and all(r in ("State law", "Federal") for r in reasons) and not (is_local or is_ohio)
        is_city = city_score >= th.get("city_min_score", 3)

        n = len(outlets)
        age_h = max((now - latest).total_seconds() / 3600, 0)
        recency = math.exp(-age_h / 6)   # a story loses ~half its weight every 4 hours
        down = 0.5 if first_hit(rules.down_terms, text) else 1.0

        # Biggest overall: mostly how many newsrooms have it, and how fresh it is.
        score = (2.5 * n + (1.0 if is_local else -1.0)) * recency * down
        # Biggest for City work: relevance first, coverage second.
        city_rank = (1.6 * city_score + 1.2 * n) * recency * down if is_city else 0.0

        # Breaking news only counts our own newsrooms, so one outlet syndicated through
        # Google News (Yahoo, MSN...) can't inflate the count.
        dev_outlets = sorted(set(outlets) & rules.alert_outlets)
        fresh = (now - first) <= timedelta(hours=th["developing_window_hours"])
        breaking = first_hit(rules.breaking_terms, text)
        developing = is_local and fresh and (
            len(dev_outlets) >= th["developing_outlets"]
            or (bool(breaking) and len(dev_outlets) >= th["big_story_outlets"])
        )

        # Headline to show: one that's typical of the group (matches many of its other headlines), and
        # among those prefer the City angle, then a local outlet's, then the newest. A one-off headline
        # that happens to name a Council member shouldn't title a story that's mostly about levies.
        links = {id(i): sum(1 for j in its if j is not i and same_story(i["_tok"], j["_tok"])) for i in its}
        top = max(links.values()) if links else 0
        typical = [i for i in its if links[id(i)] >= top / 2] or its
        # A headline written more than a day before the newest one from a newsroom we follow is likely
        # out of date ("bills await Gov. DeWine action" after he had signed and vetoed them), so it only
        # titles the group when it's no more than a day older than that. If every typical headline is
        # that stale, the title comes from our newsrooms' fresh headlines (the best-connected of them).
        # Only our own newsrooms count as fresher, so a late aggregator rewrite (Wisevoter) can't take
        # the title from the original.
        ours = [i for i in its if i["outlet"] in rules.newsroom_outlets]
        if ours:
            newest = max(i["published"] for i in ours)
            fresh = lambda i: newest - i["published"] <= timedelta(hours=24)  # noqa: E731
            current = [i for i in typical if fresh(i)]
            if not current:
                current = [i for i in ours if fresh(i)]
                best = max(links[id(i)] for i in current)
                current = [i for i in current if links[id(i)] >= best / 2]
            typical = current
        city_items = {id(it) for it in typical if is_city and item_matches(it, rules)}
        lead = sorted(typical, key=lambda i: (id(i) not in city_items, i["outlet"] not in rules.local_outlets,
                                              -i["published"].timestamp()))[0]
        stories.append({
            "id": re.sub(r"[^a-z0-9]+", "-", lead["title"].lower())[:60].strip("-"),
            "title": lead["title"],
            "link": lead["link"],
            "outlet": lead["outlet"],
            "summary": lead["summary"],
            "outlets": outlets,
            # Each outlet's own version of the story, for the clickable outlet labels.
            "links": {o: max((i for i in its if i["outlet"] == o), key=lambda i: i["published"])["link"] for o in outlets},
            "outlet_count": n,
            "first_seen": first.isoformat(),
            "updated": latest.isoformat(),
            "is_city": is_city,
            "national": is_national,
            "city_reasons": reasons if is_city else [],
            "city_score": round(city_score, 2),
            "place": place,
            "is_big": n >= th["big_story_outlets"],
            "is_new": (now - first) <= timedelta(minutes=th["new_minutes"]),
            "developing": developing,
            "score": round(score, 3),
            "city_rank": round(city_rank, 3),
            # Shown only in the ?debug=1 view: why the story scored the way it did.
            "why": {
                "matches": why,
                "place": place, "place_evidence": place_hint,
                "local": is_local, "ohio": is_ohio,
                "breaking_word": breaking, "newsrooms_for_alert": dev_outlets,
                "remembered": bool(remembered), "downweighted": down < 1,
                "versions": [[i["outlet"], i["title"]] for i in its][:40],
            },
            "_tok": sorted(lead["_tok"]),                     # the shown headline's words (memory, lead stability)
            "_item_toks": [sorted(i["_tok"]) for i in its],
            "_age_h": age_h,
            # Keep it if it's local, a City-relevant law, or a local outlet's story that uses City words
            # ("Council budget committee takes up…") even when it names no place.
            "_keep": is_local or (is_legislation and is_city) or (
                bool(why) and not is_legislation and place != "other" and any(o in rules.local_outlets for o in outlets)),
        })

    lookback = th["lookback_hours"]
    stories = [s for s in stories if s["_age_h"] <= lookback and s["_keep"] and s["score"] > 0]
    stories.sort(key=lambda s: s["score"], reverse=True)
    top = stories[: th["max_stories"]]
    # Never let the overall cut push out City-relevant stories.
    extra_city = [s for s in stories[th["max_stories"]:] if s["is_city"]][:15]
    out = top + extra_city
    for s in out:
        s.pop("_age_h", None)
        s.pop("_keep", None)
    return out


def pick_lead(candidates, rank_key, prev_lead, margin):
    """Top story by rank, but keep the previous lead unless the newcomer clearly beats it."""
    if not candidates:
        return None, "no candidates"
    best = max(candidates, key=lambda s: s[rank_key])
    if prev_lead:
        incumbent = next((s for s in candidates
                          if any(same_story(set(t), set(prev_lead["tok"])) for t in s.get("_item_toks", [s["_tok"]]))), None)
        if incumbent and incumbent is not best and best[rank_key] < incumbent[rank_key] * margin:
            return incumbent, f"kept previous lead (challenger {best[rank_key]:.2f} < {margin}× {incumbent[rank_key]:.2f})"
        if incumbent is best:
            return best, "same lead as last run"
    return best, "highest score"


def load_previous(cfg):
    """Last run's output, read back from the live site (or a local copy when testing)."""
    url = cfg.get("site_url")
    if url:
        try:
            return json.loads(fetch(url.rstrip("/") + "/news.json", accept="application/json"))
        except Exception:
            pass
    if OUT_PATH.exists():
        try:
            return json.loads(OUT_PATH.read_text())
        except Exception:
            pass
    return None


# ---------------------------------------------------------------- weather (National Weather Service)

def describe_change(hourly, alerts, now_temp):
    """One short line about anything notable in the next 24 hours."""
    if alerts:
        a = alerts[0]
        return {"text": a["event"] + (f" until {a['ends']}" if a.get("ends") else ""), "level": "alert", "kind": "alert"}

    next24 = hourly[:24]
    if not next24:
        return {"text": "", "level": "none"}

    tz = ZoneInfo("America/New_York")
    today = datetime.fromisoformat(next24[0]["time"]).astimezone(tz).date()

    def hour_label(iso):
        t = datetime.fromisoformat(iso).astimezone(tz)
        return t.strftime("%-I %p") + (" tomorrow" if t.date() > today else "")

    first_pop = next24[0]["pop"] or 0
    for h in next24:
        pop = h["pop"] or 0
        if pop >= 50 and first_pop < 40:
            sf = h["short"].lower()
            kind = "Snow" if "snow" in sf else "Storms" if "thunder" in sf else "Rain"
            return {"text": f"{kind} likely around {hour_label(h['time'])}", "level": "notable",
                    "kind": "snow" if kind == "Snow" else "precip", "at": h["time"]}

    temps = [h["temp"] for h in next24 if h["temp"] is not None]
    if temps and now_temp is not None:
        lo, hi = min(temps), max(temps)
        if now_temp - lo >= 15:
            when = next(h for h in next24 if h["temp"] == lo)
            return {"text": f"Turning colder — {lo}° by {hour_label(when['time'])}", "level": "notable", "kind": "temp", "at": when["time"]}
        if hi - now_temp >= 15:
            when = next(h for h in next24 if h["temp"] == hi)
            return {"text": f"Warming up — {hi}° by {hour_label(when['time'])}", "level": "notable", "kind": "temp", "at": when["time"]}
        if lo <= 32 < now_temp:
            when = next(h for h in next24 if h["temp"] <= 32)
            return {"text": f"Freezing by {hour_label(when['time'])}", "level": "notable", "kind": "temp", "at": when["time"]}

    return {"text": "No big changes in the next 24 hours", "level": "none"}


def alert_parts(desc):
    """NWS alert text has '* WHAT...', '* WHEN...', '* IMPACTS...' paragraphs; keep those as plain sentences."""
    out = {}
    for key in ("what", "when", "impacts"):
        m = re.search(rf"\*\s*{key.upper()}\.\.\.(.*?)(?=\n\s*\*|\n\s*\n|$)", desc, re.S)
        if m:
            out[key] = re.sub(r"\s+", " ", m.group(1)).strip()
    return out


def _sentences(text):
    return [x.strip() for x in re.split(r"(?<=[.!?])\s+", text or "") if x.strip()]


PRECIP_WORDS = re.compile(r"storm|shower|rain|drizzle|snow|sleet|freezing|severe|damaging|hail|tornado|flood|"
                          r"rainfall|accumulation|precipitation|gust", re.I)


SEVERE_WORDS = re.compile(r"severe|damaging|hail|tornado|flood|gusts? (?:as high as|up to)", re.I)


def _iso_span(valid):
    """'2026-11-03T09:00:00+00:00/PT6H' -> (start, end)."""
    start_s, dur = valid.split("/")
    start = datetime.fromisoformat(start_s)
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?)?", dur)
    d, h, mi = (int(x or 0) for x in m.groups()) if m else (0, 1, 0)
    return start, start + timedelta(days=d, hours=h, minutes=mi)


def _grid_total(grid, field, start, end):
    """Sum a gridpoint amount (mm) over the hours start..end, sharing out each interval by overlap."""
    total = 0.0
    for v in ((grid.get("properties") or {}).get(field) or {}).get("values", []):
        if v.get("value") is None:
            continue
        a, b = _iso_span(v["validTime"])
        overlap = (min(b, end) - max(a, start)).total_seconds()
        if overlap > 0:
            total += v["value"] * overlap / (b - a).total_seconds()
    return total


def change_details(change, hourly, periods, point, alerts):
    """
    One to three sentences behind the weather note, for its hover card — mostly the Weather
    Service's own words: how severe, how much, how long.
    """
    kind = change.get("kind")
    tz = ZoneInfo("America/New_York")
    if kind == "alert" and alerts:
        a = alerts[0]
        lines = [x for x in (a.get("what"), a.get("when") and f"When: {a['when']}", a.get("impacts")) if x]
        return [x if x.endswith(".") else x + "." for x in lines[:3]] or _sentences(a.get("headline"))[:2]
    if not kind or not change.get("at"):
        return []
    at = datetime.fromisoformat(change["at"])
    period = next((p for p in periods if p.get("endTime")
                   and datetime.fromisoformat(p["startTime"]) <= at < datetime.fromisoformat(p["endTime"])), None)
    text = _sentences(period.get("detailedForecast")) if period else []
    out = []
    if kind in ("precip", "snow"):
        # What's coming (the forecast's first rain/storm sentence), then how severe if it says so,
        # otherwise the chance. Its "new rainfall amounts…" line is replaced by the total worked out below.
        what = [x for x in text if PRECIP_WORDS.search(x) and "%" not in x and "amounts" not in x.lower()]
        severe = [x for x in text if SEVERE_WORDS.search(x) and x not in what[:1]]
        chance = [x for x in text if "chance of precipitation" in x.lower()]
        out += what[:1] + (severe[:1] or chance[:1])
        # How long: from the first likely hour until chances drop under 40%.
        idx = next((i for i, h in enumerate(hourly) if h["time"] == change["at"]), None)
        if idx is not None:
            end_i = idx
            while end_i + 1 < len(hourly) and (hourly[end_i + 1]["pop"] or 0) >= 40:
                end_i += 1
            hours = end_i - idx + 1
            end_t = datetime.fromisoformat(hourly[end_i]["time"]).astimezone(tz) + timedelta(hours=1)
            amount = ""
            try:
                grid = fetch_json(point["properties"]["forecastGridData"])
                field = "snowfallAmount" if kind == "snow" else "quantitativePrecipitation"
                inches = _grid_total(grid, field, at, end_t) / 25.4
                word = "snow" if kind == "snow" else "rain"
                if inches >= 0.05:
                    amount = f"about {inches:.1f} in. of {word}" if inches < 1 else f"about {inches:.1f} inches of {word}"
                else:
                    amount = f"only a little {word}"
            except Exception:
                pass
            span = (f"Likely for about {hours} hour{'s' if hours != 1 else ''}, easing around {end_t.strftime('%-I %p')}"
                    if hours > 1 else "Likely brief")
            out.append(span + (f", with {amount} in all." if amount else "."))
        if not out and period:
            out = text[:2]
    else:
        out = text[:2]
    return out[:3]


def today_high_low(point, now, prev_weather, periods=None):
    """
    Today's forecast high and low from the NWS 12-hour forecast. Once the afternoon is over the
    forecast drops "Today", so the high this morning's runs saw is carried forward (same date only).
    """
    tz = ZoneInfo("America/New_York")
    today = now.astimezone(tz).date()
    hi = lo = None
    if periods is None:
        try:
            periods = fetch_json(point["properties"]["forecast"])["properties"]["periods"]
        except Exception:
            periods = []
    for p in periods:
        if datetime.fromisoformat(p["startTime"]).astimezone(tz).date() != today:
            continue
        if p.get("isDaytime") and hi is None:
            hi = p.get("temperature")            # "Today" / "This Afternoon"
        elif not p.get("isDaytime") and lo is None:
            lo = p.get("temperature")            # "Tonight" (or "Overnight" before dawn)
    old = prev_weather or {}
    if hi is None and old.get("date") == today.isoformat():
        hi = old.get("high")
    return {"date": today.isoformat(), "high": hi, "low": lo}


ACIS_URL = "https://data.rcc-acis.org/StnData"


def _deg(v):
    """ACIS temperatures arrive as strings ("58", "58.3"); "M" means missing."""
    m = re.match(r"-?\d+(?:\.\d+)?", str(v).strip())
    return int(round(float(m.group()))) if m else None


def get_climate(cfg, now, prev_weather):
    """
    Normal (1991-2020) and record high/low for today's date in Cincinnati, from NOAA's Regional
    Climate Centers (ACIS, free, no key). "CVGthr" is Cincinnati's official threaded record, which
    stitches the downtown and airport readings back to 1871. Changes once a day, so it's cached.
    """
    tz = ZoneInfo("America/New_York")
    today = now.astimezone(tz).date()
    old = (prev_weather or {}).get("climate") or {}
    if old.get("date") == today.isoformat() and old.get("ok"):
        return old
    sid = cfg.get("climate_station", "CVGthr")

    def acis(params):
        url = ACIS_URL + "?params=" + urllib.parse.quote(json.dumps(params, separators=(",", ":")))
        return json.loads(fetch(url, accept="application/json"))

    # The same calendar day in every year on record (interval = 1 year), through last year.
    md = today.strftime("%m-%d") if today.strftime("%m-%d") != "02-29" else "02-28"
    hist = acis({"sid": sid, "sdate": f"1870-{md}", "edate": f"{today.year - 1}-{md}",
                 "elems": [{"name": "maxt", "interval": [1, 0, 0]}, {"name": "mint", "interval": [1, 0, 0]}]})
    rows = [(r[0][:4], _deg(r[1]), _deg(r[2])) for r in hist.get("data", [])]
    highs = [(t, y) for y, t, _ in rows if t is not None]
    lows = [(t, y) for y, _, t in rows if t is not None]
    if not highs or not lows:
        raise ValueError(hist.get("error") or "no climate data")
    rec_hi = max(t for t, _ in highs)
    rec_lo = min(t for t, _ in lows)
    norm = acis({"sid": sid, "sdate": today.isoformat(), "edate": today.isoformat(),
                 "elems": [{"name": "maxt", "normal": "1"}, {"name": "mint", "normal": "1"}]})
    nrow = (norm.get("data") or [[None, None, None]])[0]
    return {
        "ok": True,
        "date": today.isoformat(),
        "normal_high": _deg(nrow[1]),
        "normal_low": _deg(nrow[2]),
        "record_high": rec_hi,
        "record_high_years": sorted({y for t, y in highs if t == rec_hi}, reverse=True)[:5],
        "record_low": rec_lo,
        "record_low_years": sorted({y for t, y in lows if t == rec_lo}, reverse=True)[:5],
        "since": min(y for _, y in highs),
    }


def get_weather(cfg, now, prev_weather=None):
    loc = cfg["location"]
    point = fetch_json(f"https://api.weather.gov/points/{loc['lat']},{loc['lon']}")
    hourly_raw = fetch_json(point["properties"]["forecastHourly"])["properties"]["periods"]
    hourly = [{
        "time": p["startTime"],
        "temp": p.get("temperature"),
        "short": p.get("shortForecast", ""),
        "pop": (p.get("probabilityOfPrecipitation") or {}).get("value"),
        "is_day": p.get("isDaytime", True),
    } for p in hourly_raw]

    alerts = []
    try:
        al = fetch_json(f"https://api.weather.gov/alerts/active?point={loc['lat']},{loc['lon']}")
        for f in al.get("features", [])[:3]:
            p = f["properties"]
            ends = p.get("ends") or p.get("expires")
            ends_label = datetime.fromisoformat(ends).strftime("%-I %p") if ends else ""
            alerts.append({"event": p.get("event", "Weather alert"), "headline": p.get("headline", ""), "ends": ends_label,
                           **alert_parts(p.get("description") or "")})
    except Exception:
        pass

    now_h = hourly[0] if hourly else {}
    try:
        periods = fetch_json(point["properties"]["forecast"])["properties"]["periods"]
    except Exception:
        periods = []
    hl = today_high_low(point, now, prev_weather, periods)
    change = describe_change(hourly, alerts, now_h.get("temp"))
    try:
        change["details"] = change_details(change, hourly, periods, point, alerts)
    except Exception as ex:
        change["details"] = []
        change["details_error"] = type(ex).__name__
    try:
        climate = get_climate(cfg, now, prev_weather)
    except Exception as ex:
        climate = {"ok": False, "error": http_error_text(ex)}
    return {
        "ok": True,
        "date": hl["date"],
        "high": hl["high"],
        "low": hl["low"],
        "climate": climate,
        "as_of": now.isoformat(),
        "temp": now_h.get("temp"),
        "short": now_h.get("short", ""),
        "is_day": now_h.get("is_day", True),
        "change": change,
        "alerts": alerts,
    }


# ---------------------------------------------------------------- game days (ESPN's public scoreboards)

def game_odds(comp, ours, them):
    """
    The betting line ESPN shows for a game (from its sportsbook partner): who's favored,
    by how much, the moneylines and the over/under. None if no line is posted yet.
    """
    lines = comp.get("odds") or []
    if not lines:
        return None
    o = lines[0]
    home_is_us = ours.get("homeAway") == "home"
    side_us = o.get("homeTeamOdds" if home_is_us else "awayTeamOdds") or {}
    side_them = o.get("awayTeamOdds" if home_is_us else "homeTeamOdds") or {}

    def ml(side, key):
        v = side.get("moneyLine")
        if v is None:                                    # newer layout: odds.moneyline.home.close.odds
            v = (((o.get("moneyline") or {}).get(key) or {}).get("close") or {}).get("odds")
        try:
            return int(str(v).replace("+", "")) if v not in (None, "", "EVEN") else (100 if v == "EVEN" else None)
        except ValueError:
            return None

    us_ml = ml(side_us, "home" if home_is_us else "away")
    them_ml = ml(side_them, "away" if home_is_us else "home")
    fav = None
    if side_us.get("favorite") or side_them.get("favorite"):
        fav = "us" if side_us.get("favorite") else "them"
    elif us_ml is not None and them_ml is not None and us_ml != them_ml:
        fav = "us" if us_ml < them_ml else "them"
    spread = o.get("spread")
    return {
        "provider": ((o.get("provider") or {}).get("name") or "").strip() or None,
        "details": o.get("details"),                    # e.g. "CIN -3.5"
        "spread": abs(float(spread)) if isinstance(spread, (int, float)) else None,
        "over_under": o.get("overUnder"),
        "favorite": fav,                                # "us" / "them" / None (pick'em)
        "moneyline": [us_ml, them_ml],
    }


def get_games(cfg, now):
    """
    Bengals / Reds / FC Cincinnati games from 3 days ago through 5 days ahead, from ESPN's free
    scoreboard data: upcoming games for the top bar, recent results for the glowing stadiums.
    """
    local = now.astimezone(timezone(timedelta(hours=-4 if is_dst(now) else -5)))
    first, last = local - timedelta(days=3), local + timedelta(days=5)
    span = f"{first.strftime('%Y%m%d')}-{last.strftime('%Y%m%d')}"
    games, errors = [], []
    for t in cfg.get("teams", []):
        base = f"https://site.api.espn.com/apis/site/v2/sports/{t['league']}/scoreboard"
        events = None
        try:
            events = fetch_json(f"{base}?dates={span}&limit=200").get("events", [])
        except Exception as ex:
            # Some leagues don't take a date range: fall back to asking day by day.
            events, day_errors = [], []
            d = first
            while d.date() <= last.date():
                try:
                    events += fetch_json(f"{base}?dates={d.strftime('%Y%m%d')}").get("events", [])
                except Exception as ex2:
                    day_errors.append(http_error_text(ex2))
                d += timedelta(days=1)
            if day_errors and not events:
                errors.append(f"{t['name']}: {http_error_text(ex)}")
                continue
        for e in events:
            comp = (e.get("competitions") or [{}])[0]
            sides = comp.get("competitors", [])
            ours = next((c for c in sides if (c.get("team") or {}).get("abbreviation", "").upper() == t["abbr"].upper()), None)
            if not ours:
                continue
            them = next((c for c in sides if c is not ours), {})
            state = ((e.get("status") or {}).get("type") or {})
            done = state.get("state") == "post"
            result = None
            if done:
                if ours.get("winner"):
                    result = "W"
                elif them.get("winner"):
                    result = "L"
                else:
                    result = "T"
            games.append({
                "team": t["name"],
                "stadium": t.get("stadium"),
                "colors": t.get("colors", []),
                "home": ours.get("homeAway") == "home",
                "opponent": (them.get("team") or {}).get("shortDisplayName") or (them.get("team") or {}).get("name", ""),
                "start": e.get("date"),
                "state": state.get("state", "pre"),          # pre / in / post
                "detail": state.get("shortDetail", ""),
                "score": [ours.get("score"), them.get("score")] if state.get("state") in ("in", "post") else None,
                "result": result,
                "odds": game_odds(comp, ours, them) if state.get("state") == "pre" else None,
            })
    games.sort(key=lambda g: g["start"] or "")
    # The same game can show up twice when day-by-day results overlap.
    seen, unique = set(), []
    for g in games:
        k = (g["team"], g["start"])
        if k not in seen:
            seen.add(k)
            unique.append(g)
    return {"ok": not errors or bool(unique), "games": unique, "error": " | ".join(errors) or None}


def pending_case_count():
    """How many 'wrong call' reports from the screen are waiting for the rules to be tuned."""
    try:
        cases = json.loads((ROOT / "tests" / "cases.json").read_text())
        return len(cases.get("pending", []))
    except Exception:
        return 0


# ---------------------------------------------------------------- main

def build(cfg, now=None, previous=None):
    now = now or datetime.now(timezone.utc)
    prev_mem = (previous or {}).get("memory", {})
    th = cfg["thresholds"]

    # City meetings first: committee names become extra proof a story is about Cincinnati.
    try:
        meetings = get_meetings(cfg, now)
    except Exception as ex:
        meetings = {"ok": False, "error": type(ex).__name__}
    bodies = [b for b in meetings.get("bodies", []) if "&" in b or len(b.split()) >= 4]

    items, status = collect_items(cfg, now)
    # The exact articles this run grouped, for replaying a bad grouping offline (saved to the
    # "data" branch only, never published with the page).
    try:
        RAW_PATH.parent.mkdir(parents=True, exist_ok=True)
        RAW_PATH.write_text(json.dumps([{k: (v.isoformat() if isinstance(v, datetime) else v)
                                         for k, v in i.items() if not k.startswith("_") or k in ("_google", "_official", "_narrow")}
                                        for i in items], indent=0))
    except Exception:
        pass
    status.append({"source": "City meetings (Legistar)", "ok": meetings.get("ok", False),
                   "items": len(meetings.get("meetings") or []), "used": meetings.get("used"),
                   "error": meetings.get("error")})
    rules = Rules(cfg, extra_anchors=bodies)
    seen = prev_mem.get("seen", [])
    stories = score_clusters(cluster(items), rules, now, memory=seen)

    try:
        games = get_games(cfg, now)
    except Exception as ex:
        games = {"ok": False, "games": [], "error": type(ex).__name__}
    status.append({"source": "Game days (ESPN)", "ok": games.get("ok", False), "items": len(games.get("games", [])),
                   "error": games.get("error")})

    # Source health: how many runs in a row each source has failed.
    streaks = dict(prev_mem.get("fail_streak", {}))
    for st in status:
        streaks[st["source"]] = 0 if st["ok"] else streaks.get(st["source"], 0) + 1
        st["fail_streak"] = streaks[st["source"]]

    try:
        weather = get_weather(cfg, now, (previous or {}).get("weather"))
    except Exception as ex:
        old = (previous or {}).get("weather") or {}
        if old.get("ok"):
            weather = dict(old, stale=True)        # keep the last good reading, marked with its time
        else:
            weather = {"ok": False, "error": type(ex).__name__}

    margin = th.get("lead_switch_margin", 1.25)
    prev_lead = prev_mem.get("lead", {})
    dev_list = [s for s in stories if s["developing"]]
    developing = max(dev_list, key=lambda s: (len(s["why"]["newsrooms_for_alert"]), s["first_seen"])) if dev_list else None
    leadable = [s for s in stories if not s["national"]]       # national policy stories stay in the river
    lead_city, why_city = pick_lead([s for s in leadable if s["is_city"]], "city_rank", prev_lead.get("city"), margin)
    lead_general, why_general = pick_lead(leadable, "score", prev_lead.get("general"), margin)

    # Memory for next run: every story seen in the last ~36 hours.
    keep_after = now - timedelta(hours=36)
    new_seen = [{"tok": s["_tok"], "first_seen": s["first_seen"], "title": s["title"]} for s in stories]
    for m in seen:
        if datetime.fromisoformat(m["first_seen"]) >= keep_after and not any(same_story(set(m["tok"]), set(x["tok"])) for x in new_seen):
            new_seen.append(m)
    memory = {
        "fail_streak": streaks,
        "seen": new_seen[:400],
        "lead": {
            "city": {"tok": lead_city["_tok"], "id": lead_city["id"]} if lead_city else None,
            "general": {"tok": lead_general["_tok"], "id": lead_general["id"]} if lead_general else None,
        },
    }
    for s in stories:
        s.pop("_tok", None)
        s.pop("_item_toks", None)

    return {
        "generated_at": now.isoformat(),
        # Which version of the code made this file; the open page reloads itself when it changes.
        "site_version": os.environ.get("GITHUB_SHA", "local")[:12],
        "weather": weather,
        "meetings": {k: meetings.get(k) for k in ("ok", "day", "is_today", "meetings")},
        "games": games.get("games", []),
        "timer_token_expires": cfg.get("timer_token_expires"),
        "pending_cases": pending_case_count(),
        "developing": developing["id"] if developing else None,
        "lead": {
            "city": lead_city["id"] if lead_city else None,
            "general": lead_general["id"] if lead_general else None,
            "why": {"city": why_city, "general": why_general},
        },
        # = what's on screen. "city" counts the City stories the arrows can show; national ones are counted apart.
        "counts": {"stories": len(stories),
                   "city": sum(1 for s in stories if s["is_city"] and not s["national"]),
                   "city_national": sum(1 for s in stories if s["is_city"] and s["national"])},
        "stories": stories,
        "sources_status": status,
        "memory": memory,
    }


def main():
    cfg = json.loads(CONFIG_PATH.read_text())
    previous = load_previous(cfg)
    out = build(cfg, previous=previous)
    news_sources = [s for s in out["sources_status"] if not s["source"].startswith(("City meetings", "Game days"))]
    ok = sum(1 for s in news_sources if s["ok"])
    if ok == 0 and previous:
        # Every feed failed (network hiccup): keep the last good file instead of blanking the screen.
        out = previous
        print("All news sources failed; republishing the previous news.json")
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(out, indent=1))
    print(f"{len(out['stories'])} stories from {ok}/{len(news_sources)} sources; weather ok={out['weather'].get('ok')}; "
          f"developing={out['developing']}; lead={out['lead']}")
    for s in out["sources_status"]:
        flag = "OK " if s["ok"] else "-- "
        detail = s.get("used") or "; ".join(s.get("errors") or []) or s.get("error") or ""
        print(f"  {flag}{s['source']:<26} {s['items']:>3} items  {detail}")


if __name__ == "__main__":
    sys.exit(main())
