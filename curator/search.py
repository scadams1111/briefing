"""Search.

1. Instant: docs/search-index.json holds everything the briefing has collected
   (recent candidates, past picks, the explainer library); search.html filters it
   in the browser.
2. Fresh: `python -m curator search "<query>"` (run by the Search workflow when you
   open an issue titled "search: ...") finds new articles on the topic, has the AI
   pick the best and most relevant, and writes docs/search/<slug>.html.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import html
import json
import logging
import re
import time
import urllib.parse as up
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .extract import fetch_article, is_english
from .llm import LLM
from .sources import Candidate, _parse_feed, domain, normalize_url
from .summarize import summarize

log = logging.getLogger("curator")
DATA, DOCS = Path("data"), Path("docs")
POOL = DATA / "pool.json"
e = html.escape


def slug(q: str) -> str:
    """Must match slug() in the search page's JavaScript."""
    return re.sub(r"[^a-z0-9]+", "-", q.lower()).strip("-")[:60] or "search"


# ── the rolling pool of everything collected ──────────────────────────
def remember_pool(cands: list[Candidate], date: str, keep_days: int = 21) -> None:
    pool = json.loads(POOL.read_text()) if POOL.exists() else []
    have = {p["u"] for p in pool}
    for c in cands:
        key = normalize_url(c.url)
        if key in have or not c.title:
            continue
        have.add(key)
        pool.append({"u": c.url, "t": c.title, "s": c.source, "x": " ".join(c.summary.split()[:40]),
                     "d": date, "k": c.topic})
    cutoff = (dt.date.fromisoformat(date) - dt.timedelta(days=keep_days)).isoformat()
    pool = [p for p in pool if p["d"] >= cutoff]
    DATA.mkdir(exist_ok=True)
    POOL.write_text(json.dumps(pool, separators=(",", ":")))


def build_index(topic_names: dict) -> None:
    """docs/search-index.json: compact records the search page filters in the browser."""
    out, seen = [], set()

    def add(u, t, s, x, d, tag=""):
        k = normalize_url(u)
        if k in seen or not t:
            return
        seen.add(k)
        out.append({"u": u, "t": t, "s": s, "x": x[:220], "d": d, "g": tag})

    for f in sorted((DATA / "days").glob("????-??-??.json"), reverse=True):
        for i in json.loads(f.read_text()):
            pts = " ".join(b.get("point", "") for b in i.get("bullets", []))
            add(i["url"], i.get("headline") or i["title"], i["source"], pts, f.stem, "Briefing pick")
    for f in sorted((DATA / "days").glob("????-??-??-smarter.json"), reverse=True):
        sm = json.loads(f.read_text())
        for i in sm.get("picks", []):
            add(i["url"], i.get("headline") or i["title"], i["source"],
                " ".join(b.get("point", "") for b in i.get("bullets", [])), f.stem[:10], "Get smarter")
        d = sm.get("deep")
        if d:
            add(d["wiki_url"], "Deep dive: " + d["headline"], "Wikipedia",
                " ".join(p["point"] for p in d["points"]), f.stem[:10], "Deep dive")
    pool = json.loads(POOL.read_text()) if POOL.exists() else []
    for p in sorted(pool, key=lambda p: p["d"], reverse=True):
        add(p["u"], p["t"], p["s"], p.get("x", ""), p["d"], topic_names.get(p.get("k", ""), ""))
    lib = DATA / "library.json"
    for x in (json.loads(lib.read_text()) if lib.exists() else []):
        when = dt.datetime.fromtimestamp(x.get("published") or x.get("added") or time.time()).date().isoformat()
        add(x["url"], x["title"], x["source"], x.get("summary", ""), when, "Explainer")
    DOCS.mkdir(exist_ok=True)
    (DOCS / "search-index.json").write_text(json.dumps(out, separators=(",", ":")))


# ── fresh search ───────────────────────────────────────────────────────
PLAN = """Someone wants good articles about: "{q}"
{context}
Write 5 web search queries that will find in-depth, well-written articles (explainers, features, research
coverage, history) on exactly what they mean, not on other things that share the name. Make the queries
specific (add the place, field or proper names that pin it down). If no likely subject is given and
you're not sure what the words refer to, keep the queries close to their exact words rather than guessing. Return JSON: {{"meaning": "one line on what
they're after", "queries": ["...", "..."]}}"""

RANK = """Someone searched for: "{q}"
What they mean: {meaning}

Score each candidate 0-10: how relevant it is to THAT meaning AND how good it is to read.
Give 0 to anything about a different subject that merely shares words with the search
(e.g. a video game character, product or band with the same name).
Then judge quality
(original reporting, real analysis, clear explanation, strong writing). Penalize press releases,
thin news rewrites, listicles, promos, and duplicates of the same story.

Return JSON: {{"scores": [{{"id": <int>, "score": <number>}}]}}

CANDIDATES:
{items}
"""


GENERIC = re.compile(r"\b(archa?eology|archa?eological|history|historical|analysis|research|science|news|latest|"
                     r"current|theories|theory|explained|significance|facts|study|studies)\b", re.I)


def _wiki_background(q: str) -> dict | None:
    """Find the Wikipedia article the search is most likely about.
    Searches article text for the exact phrase, then scores candidates on how well they match every word."""
    from .smarter import get
    core = " ".join(GENERIC.sub(" ", q).split()) or q
    extra = [w.lower() for w in GENERIC.findall(q)]
    tries = [f'"{core}" ' + " ".join(extra), f'"{core}"', q]
    seen, best = set(), None
    for t in tries:
        try:
            hits = get("https://en.wikipedia.org/w/api.php", params={
                "action": "query", "list": "search", "srsearch": t.strip(), "srlimit": 4, "format": "json"}).json()
        except Exception:
            continue
        for h in (hits.get("query") or {}).get("search", []):
            title = h["title"]
            if title in seen:
                continue
            seen.add(title)
            try:
                r = get(f"https://en.wikipedia.org/api/rest_v1/page/summary/{up.quote(title.replace(' ', '_'))}").json()
            except Exception:
                continue
            if r.get("type") == "disambiguation" or not r.get("extract"):
                continue
            text = (title + " " + r["extract"] + " " + re.sub("<[^>]+>", "", h.get("snippet", ""))).lower()
            score = (4 if core.lower() in text else 0) + sum(w in text for w in core.lower().split()) \
                + sum(w[:6] in text for w in extra) - (3 if core.lower() not in text and title.lower() != core.lower() else 0)
            if best is None or score > best[0]:
                best = (score, {"title": r.get("title", title), "text": r["extract"],
                                "url": (r.get("content_urls") or {}).get("mobile", {}).get("page")
                                or f"https://en.wikipedia.org/wiki/{up.quote(title)}"})
        if best and best[0] >= 5:
            break
    return best[1] if best and best[0] >= 2 else None


SKIP_REF = re.compile(r"(archive\.org|books\.google|worldcat|doi\.org/10\.\d+/\w+$|jstor\.org/stable|wikipedia\.org|"
                      r"wikidata|wikimedia|geohack|google\.com/maps|openstreetmap|\.pdf($|\?))", re.I)


def _wiki_refs(title: str, limit: int = 15) -> list[str]:
    """Outside sources the Wikipedia article itself cites: often the best long reads on a topic."""
    from .smarter import get
    try:
        j = get("https://en.wikipedia.org/w/api.php", params={
            "action": "parse", "page": title, "prop": "externallinks", "format": "json", "formatversion": 2}).json()
        links = [u if u.startswith("http") else "https:" + u for u in (j.get("parse") or {}).get("externallinks", [])]
        return [u for u in links if not SKIP_REF.search(u)][:limit]
    except Exception:
        return []


def _plan(q: str, bg: dict | None, llm) -> tuple[str, list[str]]:
    context = f'Likely subject (from Wikipedia): {bg["title"]}: {bg["text"][:400]}' if bg else ""
    if llm.available:
        res = llm.json(PLAN.format(q=q, context=context)) or {}
        qs = [str(x)[:140] for x in res.get("queries") or [] if str(x).strip()]
        if qs:
            core = " ".join(GENERIC.sub(" ", q).split())
            extra = [core] if core and core.lower() != q.lower() else []
            return str(res.get("meaning") or q), [q] + extra + qs[:5]
    qs = [q]
    if bg and bg["title"].lower() != q.lower():
        qs += [f"{q} {bg['title']}", bg["title"]]
    return (f"{bg['title']}: {bg['text'][:200]}" if bg else q), qs


def run(q: str, cfg: dict, who: str, n: int = 6) -> Path:
    q = " ".join(q.split())[:120]
    s = slug(q)
    llm = LLM(cfg)
    bg = _wiki_background(q)
    meaning, queries = _plan(q, bg, llm)
    log.info("search plan for %r: %s | %s", q, meaning, queries)
    cands: dict[str, Candidate] = {}
    for query in queries:
        # the wider web finds explainers and history; news finds what's new
        for url in (f"https://www.bing.com/search?q={up.quote_plus(query)}&format=rss&count=20",
                    f"https://www.bing.com/news/search?q={up.quote_plus(query)}&format=rss"):
            try:
                for c in _parse_feed(url, {"id": "search"}, 1.0, None):
                    cands.setdefault(normalize_url(c.url), c)
            except Exception as ex:
                log.warning("search failed (%s): %s", url[:60], ex)
    if bg:
        for u in _wiki_refs(bg["title"]):
            cands.setdefault(normalize_url(u), Candidate(url=u, title="", source=domain(u), topic="search",
                                                         published=time.time(), summary=""))
    # things already collected
    idx = json.loads((DOCS / "search-index.json").read_text()) if (DOCS / "search-index.json").exists() else []
    toks = {w for w in re.findall(r"[a-z0-9]+", q.lower()) if len(w) > 2}
    def hit(r):
        text = (r["t"] + " " + r.get("x", "")).lower()
        return sum(w in text for w in toks)
    for r in sorted((r for r in idx if hit(r) >= max(1, len(toks) // 2 + (len(toks) > 1))), key=hit, reverse=True)[:20]:
        cands.setdefault(normalize_url(r["u"]), Candidate(url=r["u"], title=r["t"], source=r["s"], topic="search",
                                                          published=time.time(), summary=r.get("x", "")))
    pool = [c for c in cands.values() if not re.search(r"wikipedia\.org|youtube\.com|tripadvisor\.", c.url)][:60]

    def grab(c):
        try:
            c.text, meta = fetch_article(c.url)
            c.extra["image"] = meta.get("image") or ""
            if meta.get("sitename") and ("bing" in c.source.lower() or "." in c.source):
                c.source = meta["sitename"]
            if not c.title:
                c.title = meta.get("title") or c.url
        except Exception:
            c.text = ""
        c.words = len(c.text.split())
    with ThreadPoolExecutor(8) as ex:
        list(ex.map(grab, pool))
    pool = [c for c in pool if c.words >= 350 and is_english(c.text)]
    if not llm.available and bg:  # no AI to judge relevance: require the subject's name in the text
        key = [w for w in re.findall(r"[a-z]+", bg["title"].lower()) if len(w) > 3]
        pool = [c for c in pool if sum(w in c.text.lower() for w in key) >= max(1, len(key) // 2)]
    if llm.available and pool:
        items = "\n".join(f"[{i}] ({c.source}, {c.words} words) {c.title}\n    {' '.join(c.text.split()[:80])}"
                          for i, c in enumerate(pool))
        res = llm.json(RANK.format(q=q, meaning=meaning, items=items)) or {}
        for x in res.get("scores", []):
            try:
                pool[int(x["id"])].llm_score = float(x["score"])
            except (KeyError, ValueError, IndexError, TypeError):
                pass
    pool.sort(key=lambda c: (c.llm_score if c.llm_score is not None else 0, c.words), reverse=True)
    chosen, per_src = [], {}
    for c in pool:
        if len(chosen) >= n:
            break
        if c.llm_score is not None and c.llm_score < 5:
            continue
        if per_src.get(c.source, 0) >= 2:
            continue
        per_src[c.source] = per_src.get(c.source, 0) + 1
        chosen.append(c)
    results = []
    for c in chosen:
        summ = summarize(c.title, c.source, c.text, llm, who)
        results.append({"id": hashlib.sha1(normalize_url(c.url).encode()).hexdigest()[:12], "url": c.url,
                        "title": c.title, "headline": summ.get("headline") or c.title, "source": c.source,
                        "topic": "search", "topic_name": "Search", "minutes": max(1, round(c.words / 230)),
                        "bullets": summ["bullets"], "room_line": summ.get("room_line", ""),
                        "image": c.extra.get("image", ""), "ai": summ.get("ai", False)})
    data = {"q": q, "slug": s, "when": dt.datetime.now(dt.timezone.utc).isoformat(timespec="minutes"),
            "background": bg, "results": results}
    (DATA / "searches").mkdir(parents=True, exist_ok=True)
    (DATA / "searches" / f"{s}.json").write_text(json.dumps(data, indent=1))
    from . import web
    path = web.write_search_result(data)
    web.write_search_page()
    log.info("search %r: %d results -> %s", q, len(results), path)
    return path
