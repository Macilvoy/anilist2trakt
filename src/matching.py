"""Resumable, alias-aware Trakt catalog matching."""
from __future__ import annotations

import json
import os
import re
import tempfile
import time
from difflib import SequenceMatcher
from pathlib import Path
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
    sequence = SequenceMatcher(None, a, b).ratio()
    token_a, token_b = set(a.split()), set(b.split())
    overlap = 2 * len(token_a & token_b) / (len(token_a) + len(token_b))
    sorted_tokens = SequenceMatcher(None, " ".join(sorted(token_a)), " ".join(sorted(token_b))).ratio()
    return max(sequence, overlap * 0.94, sorted_tokens * 0.97)


class TraktCatalogMatcher:
    def __init__(self, client_id: str | None = None, timeout: float = 15.0,
                 threshold: float = 0.90, margin: float = 0.07,
                 pause_seconds: float = 0.31, progress_callback=None,
                 cache_path: Path | None = None):
        self.client_id = client_id or os.environ.get("TRAKT_CLIENT_ID", "")
        if not self.client_id:
            raise TraktMatchError("Trakt matching requires --trakt-client-id or TRAKT_CLIENT_ID.")
        self.timeout = timeout
        self.threshold = threshold
        self.margin = margin
        self.pause_seconds = pause_seconds
        self.progress_callback = progress_callback
        self.cache_path = Path(cache_path) if cache_path else None
        self.cache: dict[tuple[str, str], dict] = {}
        self._last_request = 0.0
        if self.cache_path and self.cache_path.is_file():
            try:
                payload = json.loads(self.cache_path.read_text(encoding="utf-8"))
                for item in payload.get("searches", []):
                    self.cache[(item["title_key"], item["media_type"])] = {"results": item["results"]}
            except (OSError, ValueError, KeyError, TypeError):
                self._progress("Trakt cache: existing cache is unreadable; starting with an empty cache.")

    def _progress(self, message: str) -> None:
        callback = getattr(self, "progress_callback", None)
        if callback:
            callback(message)

    def _save_cache(self) -> None:
        if not self.cache_path:
            return
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "searches": [
            {"title_key": key[0], "media_type": key[1], "results": value.get("results", [])}
            for key, value in self.cache.items()
        ]}
        fd, name = tempfile.mkstemp(prefix="trakt-cache-", suffix=".json", dir=self.cache_path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, ensure_ascii=False)
                stream.write("\n")
            os.replace(name, self.cache_path)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def _request_search(self, title: str, media_type: str, exact: bool) -> list[dict]:
        suffix = "/exact" if exact else ""
        params = urlencode({"query": title, "extended": "full", "limit": 10})
        request = Request(
            f"https://api.trakt.tv/search/{media_type}{suffix}?{params}",
            headers={"Content-Type": "application/json", "trakt-api-version": "2",
                     "trakt-api-key": self.client_id, "User-Agent": "anilist2trakt/0.4.0"},
        )
        for attempt in range(4):
            delay = self.pause_seconds - (time.monotonic() - self._last_request)
            if delay > 0:
                time.sleep(delay)
            started = time.monotonic()
            self._progress(f"Trakt API: requesting {'exact' if exact else 'broad'} {media_type} search for {title!r}...")
            try:
                with urlopen(request, timeout=self.timeout) as response:
                    data = json.loads(response.read().decode("utf-8"))
                self._last_request = time.monotonic()
                break
            except HTTPError as exc:
                self._last_request = time.monotonic()
                if exc.code == 429 and attempt < 3:
                    try:
                        wait = float((exc.headers or {}).get("Retry-After", "5"))
                    except (TypeError, ValueError):
                        wait = 5.0
                    wait = min(max(wait, 1.0), 60.0)
                    self._progress(f"Trakt rate limit: HTTP 429; waiting {wait:g}s before retry {attempt + 1}/3.")
                    time.sleep(wait)
                    continue
                detail = exc.read().decode("utf-8", errors="replace")[:500]
                raise TraktMatchError(f"Trakt search returned HTTP {exc.code}: {detail}") from exc
            except (URLError, TimeoutError, json.JSONDecodeError) as exc:
                if attempt < 3:
                    wait = min(2 ** attempt, 8)
                    self._progress(f"Trakt request failed for {title!r}: {exc}; retrying in {wait}s ({attempt + 1}/3).")
                    time.sleep(wait)
                    continue
                raise TraktMatchError(f"Trakt catalog search failed: {exc}") from exc
        else:
            raise TraktMatchError(f"Trakt search retries exhausted for {title!r}.")
        if not isinstance(data, list):
            raise TraktMatchError("Trakt search returned an unexpected response.")
        self._progress(f"Trakt API: received {len(data)} {media_type} candidates for {title!r} in {time.monotonic() - started:.1f}s.")
        return data

    def _search(self, title: str, media_type: str = "show") -> list[dict]:
        if media_type not in {"show", "movie"}:
            raise ValueError(f"Unsupported Trakt media type: {media_type}")
        cache_key = (_key(title), media_type)
        if cache_key in self.cache:
            self._progress(f"Trakt cache: reusing catalog results for {title!r}.")
            return self.cache[cache_key].get("results", [])
        results = self._request_search(title, media_type, exact=True)
        if not results:
            self._progress(f"Trakt API: exact search found no candidates for {title!r}; broadening the search.")
            results = self._request_search(title, media_type, exact=False)
        self.cache[cache_key] = {"results": results}
        self._save_cache()
        return results

    def match(self, title: str, year: str = "", media_type: str = "show",
              aliases: list[str] | tuple[str, ...] | None = None) -> dict:
        aliases = list(dict.fromkeys(alias.strip() for alias in (aliases or []) if alias and alias.strip() and _key(alias) != _key(title)))
        self._progress(f"Trakt matching: evaluating {title!r} ({media_type}, year {year or 'unknown'}); {len(aliases)} alternate title(s).")
        query_titles = [title]
        ranked_by_id: dict[str, dict] = {}

        def consume(query_title: str) -> None:
            for result in self._search(query_title, media_type):
                media = result.get(media_type) or result.get("show") or result.get("movie") or {}
                result_type = result.get("type")
                if result_type not in (None, media_type) and not result.get(media_type):
                    continue
                candidate_title = media.get("title") or ""
                candidate_year = str(media.get("year") or "")
                ids = media.get("ids") or {}
                if not ids.get("trakt"):
                    continue
                similarity = max(_similarity(query, candidate_title) for query in query_titles + [query_title])
                year_match = bool(year and candidate_year and str(year) == candidate_year)
                year_penalty = -0.12 if year and candidate_year and not year_match else 0.0
                confidence = max(0.0, min(1.0, similarity + (0.04 if year_match else 0.0) + year_penalty))
                candidate = {
                    "title": candidate_title, "year": candidate_year,
                    "trakt_id": str(ids.get("trakt") or ""),
                    "imdb_id": str(ids.get("imdb") or ""),
                    "tmdb_id": str(ids.get("tmdb") or ""),
                    "tvdb_id": str(ids.get("tvdb") or ""),
                    "similarity": round(similarity, 4), "confidence": round(confidence, 4),
                    "year_match": year_match, "matched_alias": query_title,
                    "trakt_url": f"https://trakt.tv/{'movies' if media_type == 'movie' else 'shows'}/{ids.get('slug') or ids.get('trakt')}",
                }
                old = ranked_by_id.get(candidate["trakt_id"])
                if old is None or candidate["confidence"] > old["confidence"]:
                    ranked_by_id[candidate["trakt_id"]] = candidate

        consume(title)
        ranked = sorted(ranked_by_id.values(), key=lambda x: (x["confidence"], x["similarity"]), reverse=True)
        # Alternate AniList titles are queried only when the primary query is not decisive.
        if not ranked or ranked[0]["confidence"] < self.threshold or (
            len(ranked) > 1 and ranked[0]["confidence"] - ranked[1]["confidence"] < self.margin
        ):
            for alias in aliases[:5]:
                if _key(alias) in {_key(x) for x in query_titles}:
                    continue
                query_titles.append(alias)
                consume(alias)
            ranked = sorted(ranked_by_id.values(), key=lambda x: (x["confidence"], x["similarity"]), reverse=True)

        if not ranked:
            self._progress(f"Trakt matching: no usable catalog candidates for {title!r}.")
            return {"status": "not_found", "candidates": []}
        best = ranked[0]
        second = ranked[1]["confidence"] if len(ranked) > 1 else 0.0
        decisive = best["confidence"] >= self.threshold and (best["confidence"] - second) >= self.margin
        if decisive:
            self._progress(f"Trakt matching: accepted {best['title']!r} ({best['year'] or 'year unknown'}; confidence {best['confidence']:.3f}; query {best['matched_alias']!r}).")
            return {"status": "matched", "match": best, "candidates": ranked[:5]}
        self._progress(f"Trakt matching: {len(ranked)} plausible candidate(s); leaving {title!r} for manual review.")
        return {"status": "ambiguous", "candidates": ranked[:5]}

    def match_show(self, title: str, year: str = "") -> dict:
        return self.match(title, year, "show")
