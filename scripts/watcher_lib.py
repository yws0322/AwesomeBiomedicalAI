#!/usr/bin/env python3
"""
Shared functions for the multimodal.md paper-watch pipeline.
Used by discover.py, screen.py, and notify.py.
"""

import os
import re
import json
import urllib.request
import urllib.parse
import xml.etree.ElementTree as ET

import feedparser
import requests

ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY")
ANTHROPIC_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5")

HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (compatible; multimodal-watch/1.0; "
        "+https://github.com/medfm-flare/AwesomeBiomedicalAI)"
    )
}

ARXIV_CATEGORIES = ["cs.CV", "cs.CL", "cs.LG", "q-bio.QM", "eess.IV"]
ARXIV_KEYWORDS = ["multimodal", "vision-language", "foundation model"]
ARXIV_DOMAIN_KEYWORDS = [
    "biomedical", "clinical", "pathology", "radiology", "histopathology",
    "genomics", "EHR", "medical imaging", "proteomics",
]

JOURNAL_FEEDS = {
    # Nature family
    "Nature": "https://www.nature.com/nature.rss",
    "Nature Medicine": "https://www.nature.com/nm.rss",
    "Nature Communications": "https://www.nature.com/ncomms.rss",
    "Nature Cancer": "https://www.nature.com/natcancer.rss",
    "Nature Biomedical Engineering": "https://www.nature.com/natbiomedeng.rss",
    "Nature Methods": "https://www.nature.com/nmeth.rss",
    "npj Digital Medicine": "https://www.nature.com/npjdigitalmed.rss",
    # Cell Press (in-press feeds; dates come as dc:date)
    "Cell": "https://www.cell.com/cell/inpress.rss",
    "Cancer Cell": "https://www.cell.com/cancer-cell/inpress.rss",
    "Cell Reports Medicine": "https://www.cell.com/cell-reports-medicine/inpress.rss",
    "Med": "https://www.cell.com/med/inpress.rss",
    # Other major journals
    "The Lancet Digital Health": "https://www.thelancet.com/rssfeed/landig_online.xml",
    # ScienceDirect feed: title + authors only, no abstract or parsed date
    "Medical Image Analysis": "https://rss.sciencedirect.com/publication/science/13618415",
}

MAX_ARXIV_RESULTS = 40
LOOKBACK_DAYS = 8


# ---- Collect candidates -----------------------------------------------------

def fetch_arxiv_candidates():
    import datetime
    import time as time_module

    query_terms = [f'abs:"{kw}"' for kw in ARXIV_KEYWORDS]
    kw_query = "(" + " OR ".join(query_terms) + ")"
    domain_terms = [f'abs:"{kw}"' for kw in ARXIV_DOMAIN_KEYWORDS]
    domain_query = "(" + " OR ".join(domain_terms) + ")"
    cat_terms = [f"cat:{c}" for c in ARXIV_CATEGORIES]
    cat_query = "(" + " OR ".join(cat_terms) + ")"
    search_query = f"{cat_query} AND {kw_query} AND {domain_query}"

    params = {
        "search_query": search_query,
        "sortBy": "submittedDate",
        "sortOrder": "descending",
        "max_results": str(MAX_ARXIV_RESULTS),
    }
    url = "https://export.arxiv.org/api/query?" + urllib.parse.urlencode(params)

    raw = None
    last_error = None
    for attempt in range(3):
        try:
            resp = requests.get(url, headers=HTTP_HEADERS, timeout=60)
            resp.raise_for_status()
            raw = resp.content
            break
        except requests.RequestException as e:
            last_error = e
            print(f"  arXiv API attempt {attempt + 1}/3 failed: {e}")
            time_module.sleep(5 * (attempt + 1))
    if raw is None:
        print(f"  arXiv API unreachable after 3 attempts, skipping arXiv this run: {last_error}")
        return []

    ns = {"atom": "http://www.w3.org/2005/Atom"}
    root = ET.fromstring(raw)
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=LOOKBACK_DAYS)

    candidates = []
    for entry in root.findall("atom:entry", ns):
        arxiv_id = entry.find("atom:id", ns).text.strip().split("/abs/")[-1]
        title = entry.find("atom:title", ns).text.strip().replace("\n", " ")
        summary = entry.find("atom:summary", ns).text.strip().replace("\n", " ")
        published = entry.find("atom:published", ns).text.strip()
        published_dt = datetime.datetime.fromisoformat(published.replace("Z", "+00:00"))
        if published_dt < cutoff:
            continue
        authors = [
            a.find("atom:name", ns).text.strip()
            for a in entry.findall("atom:author", ns)
            if a.find("atom:name", ns) is not None
        ]
        candidates.append({
            "source": "arXiv",
            "id": arxiv_id,
            "title": title,
            "summary": summary,
            "authors": authors,
            "link": f"https://arxiv.org/abs/{arxiv_id}",
            "date": published_dt.date().isoformat(),
        })
    return candidates


def fetch_nature_family_candidates():
    import datetime
    import socket
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=LOOKBACK_DAYS)
    all_keywords = [k.lower() for k in ARXIV_KEYWORDS + ARXIV_DOMAIN_KEYWORDS]

    candidates = []
    for journal, feed_url in JOURNAL_FEEDS.items():
        try:
            socket.setdefaulttimeout(30)
            parsed = feedparser.parse(feed_url, agent=HTTP_HEADERS["User-Agent"])
        except Exception as e:
            print(f"  RSS fetch failed for {journal}: {e}")
            continue
        if getattr(parsed, "bozo", False) and not getattr(parsed, "entries", None):
            print(f"  RSS parse issue for {journal}: {parsed.get('bozo_exception')}")
            continue
        for entry in parsed.entries:
            title = getattr(entry, "title", "")
            summary = getattr(entry, "summary", "")
            # normalize en/em dashes so "vision–language" matches "vision-language"
            text = re.sub("[‐-―]", "-", (title + " " + summary).lower())
            if not any(kw in text for kw in all_keywords):
                continue
            if not any(kw in text for kw in ["multimodal", "multi-modal", "vision-language"]):
                continue

            # Nature feeds use pubDate (published_parsed); Cell Press uses
            # dc:date, which feedparser exposes as updated_parsed.
            published_dt = None
            date_struct = getattr(entry, "published_parsed", None) or getattr(entry, "updated_parsed", None)
            if date_struct:
                published_dt = datetime.datetime(*date_struct[:6], tzinfo=datetime.timezone.utc)
            if published_dt and published_dt < cutoff:
                continue

            # feedparser maps RSS <dc:creator> / <author> to entry.author;
            # some journal feeds also expose a list in entry.authors.
            authors = []
            if getattr(entry, "authors", None):
                authors = [a.get("name", "").strip() for a in entry.authors if a.get("name")]
            elif getattr(entry, "author", None):
                authors = [entry.author.strip()]
            else:
                # ScienceDirect feeds put "Author(s): A, B, C" in the description
                m = re.search(r"Author\(s\):\s*(.+?)(?:</p>|$)", summary)
                if m:
                    authors = [a.strip() for a in m.group(1).split(",") if a.strip()]

            candidates.append({
                "source": journal,
                "id": getattr(entry, "id", entry.link),
                "title": title.strip(),
                "summary": re.sub("<[^<]+?>", "", summary).strip(),
                "authors": authors,
                "link": entry.link,
                "date": published_dt.date().isoformat() if published_dt else "unknown",
            })
    return candidates


# ---- De-duplication -----------------------------------------------------------

def extract_identifiers(text):
    ids = set()
    ids.update(re.findall(r"(?:arxiv\.org/(?:abs|pdf)/)([0-9]{4}\.[0-9]{4,5})", text))
    ids.update(re.findall(r"doi\.org/(\S+?)[)\]\s]", text))
    ids.update(re.findall(r"https?://\S+", text))
    return ids


def dedupe(candidates, seen):
    return [c for c in candidates if c["id"] not in seen and c["link"] not in seen]


# ---- Screening with Claude -----------------------------------------------------

JUDGE_SYSTEM_PROMPT = """\
You are a screening assistant helping curate the "AwesomeBiomedicalAI" \
repository's multimodal.md file. That file only covers papers that meet ALL \
of these criteria:
- Clearly "multimodal" biomedical AI (combines 2+ distinct modalities: \
imaging, text, genomics, EHR, omics, etc.)
- Published in a journal (Nature-family, Cell-family such as Cell, Cancer \
Cell, Cell Reports Medicine and Med, Lancet-family, Medical Image Analysis, \
npj, JCO, Signal Transduct Target Ther, etc.) OR a preprint of one \
(arXiv/medRxiv/bioRxiv)
- Conference proceedings (MICCAI, IEEE, etc.) are OUT OF SCOPE and must be \
rejected
- Single-modality papers are rejected

When judging priority, use the author list you're given like this:
- HIGH priority if a specific well-known lab/PI in this space is present \
(e.g. Faisal Mahmood, Jakob Nikolas Kather, or similar pathology/multimodal \
foundation model groups you recognize), OR if the paper is in a major \
journal (Nature-family, Cell-family, Lancet-family, or Medical Image \
Analysis), OR the abstract reports standout benchmark results.
- Some journal feeds (e.g. Medical Image Analysis) give only a title and \
authors with no abstract. Judge relevance from the title in that case, and \
do not reject a paper just because the abstract is missing.
- If you don't recognize a specific lab/PI by name but the author list or \
their apparent affiliation (when inferable from the text) points to a major \
tech company's research org (Google/DeepMind, Microsoft Research, Meta AI, \
NVIDIA, Amazon, Apple, IBM Research) or a top-tier university/hospital \
system (e.g. MIT, Stanford, Harvard/MGH, Johns Hopkins, MSKCC, Mayo Clinic, \
UCSF, Oxford, Cambridge, ETH Zurich, and similarly ranked institutions), \
treat that as at least MEDIUM priority even without recognizing the \
individual author.
- Otherwise, judge priority on the work's own merits (novelty, benchmark \
results) rather than assuming low priority just because the institution is \
unfamiliar to you — institution/lab fame is a boost, not a requirement.

Given the paper info below (title, authors, abstract, source), respond with \
ONLY the following JSON. No other text.
{"relevant": true or false, "priority": "high" or "medium" or "low", "reason": "1-2 sentences in English explaining why this is or isn't a good candidate, mentioning the lab/institution if that's part of why"}
"""


def judge_with_claude(candidate):
    authors = ", ".join(candidate.get("authors") or []) or "not available"
    prompt = (
        f"Source: {candidate['source']}\n"
        f"Title: {candidate['title']}\n"
        f"Authors: {authors}\n"
        f"Abstract/summary: {candidate['summary'][:1200]}\n"
    )
    resp = requests.post(
        "https://api.anthropic.com/v1/messages",
        headers={
            "x-api-key": ANTHROPIC_API_KEY,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
        json={
            "model": ANTHROPIC_MODEL,
            "max_tokens": 300,
            "system": JUDGE_SYSTEM_PROMPT,
            "messages": [{"role": "user", "content": prompt}],
        },
        timeout=60,
    )
    resp.raise_for_status()
    data = resp.json()
    text = "".join(block.get("text", "") for block in data.get("content", []))
    text = text.strip().strip("`")
    if text.startswith("json"):
        text = text[4:].strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {"relevant": False, "priority": "low", "reason": "Failed to parse the judge response"}
