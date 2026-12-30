#!/usr/bin/env python3
"""Import Koch_Plex TV shows into data/shows.json, with missing/partial seasons from TMDB.

Requires env:
  PLEX_TOKEN     Plex account token (never commit this)
  TMDB_API_KEY   TMDB v3 key (never commit this)

Optional env:
  PLEX_SERVER_NAME   Prefer this friendly name (default: Koch_Plex)
  PLEX_BASE          Skip discovery and hit this base URL directly
  OUT_PATH           Output JSON path (default: data/shows.json)

For each show in the Plex TV library this records the seasons (and episode
counts) on Plex, then compares them with TMDB's regular seasons (season 0
"Specials" is ignored). A season is:
  complete  Plex has at least as many episodes as TMDB lists
  partial   Plex has some, but fewer than TMDB lists
  missing   Plex has none
Upcoming TMDB seasons with 0 episodes are ignored.
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
from import_plex import die, discover_base, http_get, plex_headers, with_token  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = REPO_ROOT / "data" / "shows.json"
TZ = ZoneInfo("America/Chicago")
TMDB = "https://api.themoviedb.org/3"


def plex_get(base: str, token: str, path: str, tries: int = 6) -> ET.Element:
    """GET a Plex path as XML, retrying (the plex.tv relay drops connections now and then)."""
    last = None
    for attempt in range(tries):
        try:
            return ET.fromstring(http_get(with_token(f"{base}{path}", token), headers=plex_headers(token), timeout=120))
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(2 + attempt * 2)
    raise RuntimeError(f"Plex request failed: {path}: {type(last).__name__}")


def tmdb_get(path: str, key: str, **params) -> dict | None:
    params["api_key"] = key
    url = f"{TMDB}{path}?{urllib.parse.urlencode(params)}"
    for attempt in range(5):
        try:
            with urllib.request.urlopen(url, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code == 429:
                time.sleep(2 + attempt * 2)
                continue
            time.sleep(1 + attempt)
        except Exception:  # noqa: BLE001
            time.sleep(1 + attempt)
    return None


def guid_id(guids: list[str], prefix: str) -> str | None:
    for g in guids:
        if g.startswith(prefix):
            return g.split("://", 1)[1]
    return None


def fetch_shows(base: str, token: str) -> list[dict]:
    sections = [
        d for d in plex_get(base, token, "/library/sections").findall(".//Directory") if d.get("type") == "show"
    ]
    if not sections:
        die("No TV library sections found")
    print("sections:", ", ".join(f"{s.get('title')}({s.get('key')})" for s in sections))
    shows = []
    for sec in sections:
        listing = plex_get(base, token, f"/library/sections/{sec.get('key')}/all?includeGuids=1")
        for s in listing.findall("Directory"):
            rk = s.get("ratingKey")
            leaves = plex_get(base, token, f"/library/metadata/{rk}/allLeaves")
            counts: dict[int, set] = {}
            loose = 0
            for i, v in enumerate(leaves.findall("Video")):
                season = v.get("parentIndex")
                if season is None or not str(season).lstrip("-").isdigit():
                    loose += 1
                    continue
                ep = v.get("index")
                counts.setdefault(int(season), set()).add(ep if ep is not None else f"_{i}")
            guids = [g.get("id") for g in s.findall("Guid") if g.get("id")]
            year = s.get("year")
            shows.append(
                {
                    "plex_rating_key": rk,
                    "title": s.get("title") or "Untitled",
                    "year": int(year) if year and str(year).isdigit() else None,
                    "guid": s.get("guid"),
                    "tmdb_id": guid_id(guids, "tmdb://"),
                    "tvdb_id": guid_id(guids, "tvdb://"),
                    "imdb_id": guid_id(guids, "imdb://"),
                    "genres": [g.get("tag") for g in s.findall("Genre") if g.get("tag")],
                    "studio": s.get("studio") or None,
                    "content_rating": s.get("contentRating") or None,
                    "summary": s.get("summary") or "",
                    "added_at": s.get("addedAt"),
                    "section": sec.get("title"),
                    "_plex_counts": {k: len(v) for k, v in counts.items()},
                    "_loose_episodes": loose,
                }
            )
        print(f"  fetched {len(shows)} shows from {sec.get('title')}")
    return shows


def resolve_tmdb(show: dict, key: str) -> tuple[dict | None, str | None]:
    """Return (TMDB tv details, how matched). Only trusts Plex's own ids, never a fuzzy title guess."""
    if show["tmdb_id"]:
        d = tmdb_get(f"/tv/{show['tmdb_id']}", key)
        if d:
            return d, "tmdb"
    if show["tvdb_id"]:
        f = tmdb_get(f"/find/{show['tvdb_id']}", key, external_source="tvdb_id") or {}
        res = f.get("tv_results") or []
        if res:
            d = tmdb_get(f"/tv/{res[0]['id']}", key)
            if d:
                return d, "tvdb"
    if show["imdb_id"]:
        f = tmdb_get(f"/find/{show['imdb_id']}", key, external_source="imdb_id") or {}
        res = f.get("tv_results") or []
        if res:
            d = tmdb_get(f"/tv/{res[0]['id']}", key)
            if d:
                return d, "imdb"
    return None, None


def compare(show: dict, tmdb: dict | None) -> dict:
    plex = show.pop("_plex_counts")
    loose = show.pop("_loose_episodes")
    specials = plex.get(0, 0)
    owned_regular = {k: v for k, v in plex.items() if k > 0}
    out = {
        "specials_owned": specials,
        "unassigned_episodes": loose,
        "plex_seasons": [{"season": k, "episodes": v} for k, v in sorted(owned_regular.items())],
        "plex_episode_count": sum(owned_regular.values()),
    }
    if not tmdb:
        out.update(
            {
                "tmdb_matched": False,
                "seasons": [],
                "total_seasons": None,
                "owned_seasons": sorted(owned_regular),
                "complete_seasons": [],
                "partial_seasons": [],
                "missing_seasons": [],
                "extra_seasons": [],
                "status": "unknown",
            }
        )
        return out

    tmdb_regular = {
        int(s["season_number"]): s
        for s in tmdb.get("seasons", [])
        if int(s.get("season_number") or 0) > 0
    }
    numbers = sorted(set(n for n, s in tmdb_regular.items() if (s.get("episode_count") or 0) > 0) | set(owned_regular))
    seasons = []
    for n in numbers:
        t = tmdb_regular.get(n)
        tcount = (t or {}).get("episode_count") or 0
        pcount = owned_regular.get(n, 0)
        if pcount == 0:
            status = "missing"
        elif t is None:
            status = "extra"  # on Plex, but TMDB has no such season (numbering differs)
        elif tcount and pcount < tcount:
            status = "partial"
        else:
            status = "complete"
        seasons.append(
            {
                "season": n,
                "name": (t or {}).get("name") or f"Season {n}",
                "plex_episodes": pcount,
                "tmdb_episodes": tcount if t is not None else None,
                "status": status,
            }
        )
    missing = [s["season"] for s in seasons if s["status"] == "missing"]
    partial = [s["season"] for s in seasons if s["status"] == "partial"]
    extra = [s["season"] for s in seasons if s["status"] == "extra"]
    complete = [s["season"] for s in seasons if s["status"] == "complete"]
    tmdb_total_eps = sum((s.get("episode_count") or 0) for n, s in tmdb_regular.items() if n > 0)
    if not missing and not partial and not extra:
        status = "complete"
    elif extra and not missing and out["plex_episode_count"] >= tmdb_total_eps:
        # Plex split the show into more seasons than TMDB, but every episode is there.
        status = "complete"
    elif extra:
        status = "check"  # season numbering differs; compare episode totals instead
    else:
        status = "incomplete"
    out.update(
        {
            "tmdb_matched": True,
            "tmdb_status": tmdb.get("status"),
            "seasons": seasons,
            "total_seasons": len([s for s in seasons if s["status"] != "extra"]),
            "owned_seasons": sorted(owned_regular),
            "complete_seasons": complete,
            "partial_seasons": partial,
            "missing_seasons": missing,
            "extra_seasons": extra,
            "tmdb_episode_count": tmdb_total_eps,
            "status": status,
        }
    )
    return out


def main() -> None:
    token = os.environ.get("PLEX_TOKEN", "").strip()
    key = os.environ.get("TMDB_API_KEY", "").strip()
    if not token:
        die("Set PLEX_TOKEN in the environment (do not commit it).")
    if not key:
        die("Set TMDB_API_KEY in the environment (do not commit it).")
    out_path = Path(os.environ.get("OUT_PATH", str(DEFAULT_OUT)))
    prefer = os.environ.get("PLEX_SERVER_NAME", "Koch_Plex").strip() or None
    forced = os.environ.get("PLEX_BASE", "").strip() or None

    if forced:
        base, server_name = forced.rstrip("/"), prefer or "Plex"
        plex_get(base, token, "/identity")
        print(f"connected via PLEX_BASE: {base}")
    else:
        base, server_name = discover_base(token, prefer)

    shows = fetch_shows(base, token)
    with ThreadPoolExecutor(max_workers=6) as ex:
        matches = list(ex.map(lambda s: resolve_tmdb(s, key), shows))

    unmatched = []
    for show, (tmdb, how) in zip(shows, matches):
        show.update(compare(show, tmdb))
        show["tmdb_id"] = str(tmdb["id"]) if tmdb else show["tmdb_id"]
        show["tmdb_match"] = how
        show["poster"] = (tmdb or {}).get("poster_path")
        show["backdrop"] = (tmdb or {}).get("backdrop_path")
        if not tmdb:
            unmatched.append(show["title"])

    shows.sort(key=lambda s: (s["title"].lower(), s["year"] or 0))
    payload = {
        "source": server_name,
        "imported_at": datetime.now(TZ).strftime("%Y-%m-%dT%H:%M:%S%z"),
        "show_count": len(shows),
        "tmdb_unmatched": unmatched,
        "shows": shows,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    by = {}
    for s in shows:
        by[s["status"]] = by.get(s["status"], 0) + 1
    print(f"wrote {len(shows)} shows → {out_path}")
    print("status:", ", ".join(f"{k} {v}" for k, v in sorted(by.items())))
    if unmatched:
        print("no TMDB match:", "; ".join(unmatched))


if __name__ == "__main__":
    main()
