"""
tmdb.py — TMDB poster and rating fetching.

The API key comes from /bsettings → TMDB Key (saved in MongoDB) or the TMDB_API_KEY env var.
"""
import re
import asyncio
import requests

import state
from config import TMDB_API_KEY, log

LANG_TMDB_CODE = {
    "tamil": "ta", "telugu": "te", "hindi": "hi",
    "malayalam": "ml", "kannada": "kn", "english": "en",
    "bengali": "bn", "marathi": "mr",
}


def _key() -> str:
    return (state.settings.get("tmdb_api_key") or TMDB_API_KEY or "").strip()


def _title_similarity(a: str, b: str) -> float:
    a_w = set(re.sub(r"[^\w\s]", "", a.lower()).split())
    b_w = set(re.sub(r"[^\w\s]", "", b.lower()).split())
    if not a_w:
        return 0.0
    return len(a_w & b_w) / len(a_w)


def _fetch_tmdb_sync(title: str, year: int | None, languages: list, key: str) -> tuple[str | None, str | None]:
    """Returns (poster_url, rating_str). Runs in an executor to avoid blocking."""
    lang_codes = []
    for lang in languages:
        code = LANG_TMDB_CODE.get(lang.lower())
        if code and code not in lang_codes:
            lang_codes.append(code)
    if not lang_codes:
        lang_codes = [None]

    session = requests.Session()
    try:
        for endpoint in ("movie", "tv"):
            best_poster = best_rating = None
            best_score = 0.0

            # First with the year, then without it (the year in a file name is often off by one)
            for with_year in ((True, False) if year else (False,)):
                for lang_code in (lang_codes + [None]):
                    params = {"api_key": key, "query": title, "language": "en-US"}
                    if with_year:
                        params["year"] = year
                    if lang_code:
                        params["with_original_language"] = lang_code

                    r = session.get(f"https://api.themoviedb.org/3/search/{endpoint}",
                                    params=params, timeout=8)
                    if r.status_code == 401:
                        log.warning("TMDB rejected the API key (401) — check /bsettings → TMDB Key")
                        return None, None
                    r.raise_for_status()

                    for result in r.json().get("results", [])[:5]:
                        result_title = result.get("title") or result.get("name") or ""
                        date_str     = result.get("release_date") or result.get("first_air_date") or ""
                        result_year  = int(date_str[:4]) if date_str[:4].isdigit() else None
                        if year and result_year and abs(result_year - year) > 1:
                            continue

                        sim        = _title_similarity(title, result_title)
                        lang_boost = 0.3 if (lang_code and result.get("original_language") == lang_code) else 0.0
                        score      = sim + lang_boost
                        if score > best_score:
                            best_score  = score
                            best_poster = result.get("poster_path")
                            vote = result.get("vote_average")
                            best_rating = f"⭐ {float(vote):.1f}/10" if vote and float(vote) > 0 else None

                    if best_score >= 0.4:
                        break
                if best_score >= 0.4:
                    break

            if best_score >= 0.4:
                poster_url = f"https://image.tmdb.org/t/p/w500{best_poster}" if best_poster else None
                log.info("✅ TMDB: %r score=%.2f poster=%s rating=%s",
                         title, best_score, bool(poster_url), best_rating)
                return poster_url, best_rating

        log.info("TMDB: no match for %r (year %s)", title, year)
    except Exception as exc:
        log.warning("TMDB error for %r: %s", title, exc)
    finally:
        session.close()
    return None, None


async def fetch_tmdb(title: str, year: int | None, languages: list) -> tuple[str | None, str | None]:
    """Non-blocking TMDB fetch."""
    key = _key()
    if not key:
        log.info("TMDB key not set — no poster/rating (set it in /bsettings → TMDB Key)")
        return None, None
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _fetch_tmdb_sync, title, year, languages, key)


def _check_tmdb_sync(key: str) -> tuple[bool | None, str]:
    """(True/False/None, message). None = no key configured."""
    if not key:
        return None, "key not set"
    try:
        r = requests.get("https://api.themoviedb.org/3/configuration",
                         params={"api_key": key}, timeout=8)
        return r.status_code == 200, ("valid" if r.status_code == 200 else f"HTTP {r.status_code} (invalid key?)")
    except Exception as exc:
        return False, str(exc)[:60]


async def check_tmdb() -> tuple[bool | None, str]:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _check_tmdb_sync, _key())
    
