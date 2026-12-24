"""Conservative Trakt catalog search using the public Trakt API."""
from __future__ import annotations

import json
import os
import re
import time
from difflib import SequenceMatcher
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


class TraktMatchError(RuntimeError):
    pass


def _key(value: str) -> str:
    value = (value or "").casefold()
    value = "".join(ch if ch.isalnum() else " " for ch in value)
    return " ".join(value.split())


def _similarity(left: str, right: str) -> float:
    a, b = _key(left), _key(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return SequenceMatcher(None, a, b).ratio()


class TraktCatalogMatcher:
    def __init__(self, client_id: str | None = None, timeout: float = 15.0,
                 threshold: float = 0.94, margin: float = 0.10,
                 pause_seconds: float = 1.1, progress_callback=None):
        self.client_id = client_id or os.environ.get("TRAKT_CLIENT_ID", "")
        if not self.client_id:
            raise TraktMatchError("Trakt matching requires --trakt-client-id or TRAKT_CLIENT_ID.")
        self.timeout = timeout
        self.threshold = threshold
        self.margin = margin
        self.pause_seconds = pause_seconds
        self.progress_callback = progress_callback
        self.cache: dict[tuple[str, str], dict] = {}

    def _progress(self, message: str) -> None:
        callback = getattr(self, "progress_callback", None)
        if callback:
            callback(message)

    def _request_search(self, title: str, media_type: str, exact: bool) -> list[dict]:
        suffix = "/exact" if exact else ""
        params = urlencode({"query": title, "extended": "full", "limit": 10})
        request = Request(
            f"https://api.trakt.tv/search/{media_type}{suffix}?{params}",
            headers={
                "Content-Type": "application/json",
                "trakt-api-version": "2",
                "trakt-api-key": self.client_id,
                "User-Agent": "anilist2trakt/0.3.0",
            },
        )
        started = time.monotonic()
        self._progress(f"Trakt API: requesting {'exact' if exact else 'broad'} {media_type} search for {title!r}...")
        try:
            with urlopen(request, timeout=self.timeout) as response:
                data = json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            raise TraktMatchError(f"Trakt search returned HTTP {exc.code}: {detail}") from exc
        except (URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise TraktMatchError(f"Trakt catalog search failed: {exc}") from exc
        if not isinstance(data, list):
            raise TraktMatchError("Trakt search returned an unexpected response.")
        elapsed = time.monotonic() - started
        self._progress(f"Trakt API: received {len(data)} {media_type} candidates for {title!r} in {elapsed:.1f}s.")
        if self.pause_seconds:
            self._progress(f"Trakt API: respecting configured {self.pause_seconds:.1f}s request spacing.")
            time.sleep(self.pause_seconds)
        return data

    def _search(self, title: str, media_type: str = "show") -> list[dict]:
        if media_type not in {"show", "movie"}:
            raise ValueError(f"Unsupported Trakt media type: {media_type}")
        cache_key = (_key(title), media_type)
        if cache_key in self.cache:
            return self.cache[cache_key].get("results", [])
        # Exact-title search is cheaper and safer. Broaden only when it yields no
        # candidates, avoiding unnecessary API calls for large AniList exports.
        results = self._request_search(title, media_type, exact=True)
        if not results:
            self._progress(f"Trakt API: exact search found no candidates for {title!r}; broadening the search.")
            results = self._request_search(title, media_type, exact=False)
        self.cache[cache_key] = {"results": results}
        return results

    def match(self, title: str, year: str = "", media_type: str = "show") -> dict:
        self._progress(f"Trakt matching: evaluating candidates for {title!r} ({media_type}, year {year or 'unknown'}).")
        results = self._search(title, media_type)
        ranked = []
        for result in results:
            if result.get("type") != media_type:
                continue
            media = result.get(media_type) or result.get("show") or result.get("movie") or {}
            show = media
            candidate_title = show.get("title") or ""
            candidate_year = str(show.get("year") or "")
            similarity = _similarity(title, candidate_title)
            year_match = bool(year and candidate_year and str(year) == candidate_year)
            # Prefer a matching year, but never let year alone override a poor title match.
            year_penalty = -0.20 if year and candidate_year and not year_match else 0.0
            confidence = max(0.0, min(1.0, similarity + (0.04 if year_match else 0.0) + year_penalty))
            ids = show.get("ids") or {}
            if not ids.get("trakt"):
                continue
            ranked.append({
                "title": candidate_title,
                "year": candidate_year,
                "trakt_id": str(ids.get("trakt") or ""),
                "imdb_id": str(ids.get("imdb") or ""),
                "tmdb_id": str(ids.get("tmdb") or ""),
                "tvdb_id": str(ids.get("tvdb") or ""),
                "similarity": round(similarity, 4),
                "confidence": round(confidence, 4),
                "year_match": year_match,
                "trakt_url": f"https://trakt.tv/{'movies' if media_type == 'movie' else 'shows'}/{ids.get('slug') or ids.get('trakt')}",
            })
        ranked.sort(key=lambda x: (x["confidence"], x["similarity"]), reverse=True)
        if not ranked:
            self._progress(f"Trakt matching: no usable catalog candidates for {title!r}.")
            return {"status": "not_found", "candidates": []}
        best = ranked[0]
        second = ranked[1]["confidence"] if len(ranked) > 1 else 0.0
        decisive = best["confidence"] >= self.threshold and (best["confidence"] - second) >= self.margin
        if decisive:
            self._progress(f"Trakt matching: accepted {best['title']!r} ({best['year'] or 'year unknown'}; confidence {best['confidence']:.3f}).")
            return {"status": "matched", "match": best, "candidates": ranked[:5]}
        self._progress(f"Trakt matching: {len(ranked)} plausible candidate(s); leaving {title!r} for manual review.")
        return {"status": "ambiguous", "candidates": ranked[:5]}

    def match_show(self, title: str, year: str = "") -> dict:
        """Backward-compatible show-only convenience method."""
        return self.match(title, year, "show")
