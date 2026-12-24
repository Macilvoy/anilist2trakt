"""AniList GraphQL client and loss-minimising media-list snapshot exporter.

Only read-only GraphQL queries are used. Public lists need no token; private lists
require the user's own long-lived AniList OAuth access token.
"""
from __future__ import annotations

import csv
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

API_URL = "https://graphql.anilist.co"
USER_AGENT = "anilist2trakt/0.3.0"
# AniList currently documents a temporary 30 requests/minute degraded limit.
MIN_REQUEST_INTERVAL = 2.1
MAX_RETRIES = 3

QUERY = """
query ExportMediaList($userName: String!, $type: MediaType!, $chunk: Int, $perChunk: Int) {
  MediaListCollection(userName: $userName, type: $type, chunk: $chunk, perChunk: $perChunk) {
    hasNextChunk
    lists {
      name
      isCustomList
      isSplitCompletedList
      entries {
        id
        status
        score(format: POINT_100)
        progress
        progressVolumes
        repeat
        priority
        advancedScores
        private
        notes
        hiddenFromStatusLists
        customLists
        startedAt { year month day }
        completedAt { year month day }
        updatedAt
        createdAt
        media {
          id
          title { romaji english native }
          format
          status
          episodes
          chapters
          volumes
          startDate { year month day }
          endDate { year month day }
          season
          seasonYear
          countryOfOrigin
          source
          siteUrl
        }
      }
    }
  }
}
"""

CSV_FIELDS = (
    "list_entry_id", "media_id", "media_name_english", "media_name_romaji", "media_name_native",
    "media_start_year", "media_start_date", "media_end_date", "media_format", "list_status", "list_score",
    "list_progress", "list_progress_volumes", "list_repeat", "list_priority", "list_advanced_scores",
    "list_private", "list_notes", "list_started_at", "list_completed_at",
    "list_updated_at", "list_created_at", "list_hidden_from_status_lists",
    "list_custom_lists", "list_names", "media_status", "media_episodes",
    "media_chapters", "media_volumes", "media_season", "media_season_year",
    "media_country", "media_source", "media_url",
)


class AniListExportError(RuntimeError):
    """An AniList API, authentication, or export error."""


class AniListClient:
    def __init__(self, access_token: str | None = None, timeout: float = 30.0):
        self.access_token = access_token or os.environ.get("ANILIST_ACCESS_TOKEN", "")
        self.timeout = timeout
        self._last_request = 0.0

    def _query(self, username: str, media_type: str, chunk: int = 1, per_chunk: int = 500) -> dict[str, Any]:
        payload = json.dumps({
            "query": QUERY,
            "variables": {"userName": username, "type": media_type, "chunk": chunk, "perChunk": per_chunk},
        }).encode("utf-8")
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        }
        if self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
        for attempt in range(MAX_RETRIES + 1):
            delay = MIN_REQUEST_INTERVAL - (time.monotonic() - self._last_request)
            if delay > 0:
                time.sleep(delay)
            request = Request(API_URL, data=payload, headers=headers, method="POST")
            try:
                with urlopen(request, timeout=self.timeout) as response:
                    raw = response.read()
                    self._last_request = time.monotonic()
                    data = json.loads(raw.decode("utf-8"))
                    break
            except HTTPError as exc:
                self._last_request = time.monotonic()
                detail = exc.read().decode("utf-8", errors="replace")[:1000]
                if exc.code == 429 and attempt < MAX_RETRIES:
                    retry_after = (exc.headers or {}).get("Retry-After", "")
                    try:
                        wait = max(float(retry_after), MIN_REQUEST_INTERVAL)
                    except (TypeError, ValueError):
                        wait = 60.0
                    time.sleep(min(wait, 300.0))
                    continue
                if exc.code in (401, 403):
                    raise AniListExportError(
                        "AniList rejected the request. Check that the access token is valid "
                        "and belongs to the account whose private list you are exporting."
                    ) from exc
                raise AniListExportError(f"AniList returned HTTP {exc.code}: {detail}") from exc
            except (URLError, TimeoutError) as exc:
                if attempt < MAX_RETRIES:
                    time.sleep(min(2 ** attempt, 8))
                    continue
                raise AniListExportError(f"Could not reach AniList: {exc}") from exc
            except json.JSONDecodeError as exc:
                raise AniListExportError("AniList returned invalid JSON.") from exc
        else:
            raise AniListExportError("AniList request retries were exhausted.")

        errors = data.get("errors") or []
        if errors:
            messages = "; ".join(str(item.get("message", "GraphQL error")) for item in errors)
            if "Not Found" in messages or "User" in messages:
                raise AniListExportError(
                    f"Could not retrieve the {media_type.lower()} list for '{username}'. "
                    "Check the username and whether the list is accessible."
                )
            raise AniListExportError(f"AniList GraphQL error: {messages}")
        if "data" not in data:
            raise AniListExportError("AniList response did not contain GraphQL data.")
        collection = (data.get("data") or {}).get("MediaListCollection")
        if collection is None:
            raise AniListExportError(
                f"AniList returned no {media_type.lower()} list for '{username}'. "
                "The username may be incorrect or the list may be private; try an access token."
            )
        return data

    @staticmethod
    def _date(value: dict[str, Any] | None) -> str:
        if not value:
            return ""
        parts = [value.get("year"), value.get("month"), value.get("day")]
        if not parts[0]:
            return ""
        return "-".join(str(part).zfill(2) if part else "00" for part in parts)

    def export(self, username: str, output_dir: Path, progress_callback: Callable[[str], None] | None = None) -> dict[str, Any]:
        username = username.strip()
        if not username:
            raise AniListExportError("AniList username cannot be empty.")
        output_dir.mkdir(parents=True, exist_ok=True)
        responses: dict[str, Any] = {}
        exported: dict[str, list[dict[str, str]]] = {}
        unique_counts: dict[str, int] = {}
        truncated_types: list[str] = []
        for media_type, kind in (("ANIME", "anime"), ("MANGA", "manga")):
            pages = []
            chunk = 1
            has_next_chunk = True
            # AniList supports 500 entries per chunk and documents an 11,000-entry ceiling.
            while has_next_chunk and chunk <= 22:
                if progress_callback:
                    progress_callback(f"Fetching AniList {kind} list (chunk {chunk}/22)...")
                response = self._query(username, media_type, chunk=chunk, per_chunk=500)
                pages.append(response)
                collection = response["data"]["MediaListCollection"]
                has_next_chunk = bool(collection.get("hasNextChunk"))
                chunk += 1
            if has_next_chunk:
                truncated_types.append(kind)
            responses[kind] = pages
            entries: dict[str, dict[str, Any]] = {}
            for response in pages:
                collection = response["data"]["MediaListCollection"]
                for group in collection.get("lists") or []:
                    group_name = str(group.get("name") or "")
                    for entry in group.get("entries") or []:
                        entry_id = str(entry.get("id") or "")
                        media = entry.get("media") or {}
                        media_id = str(media.get("id") or "")
                        key = entry_id or media_id
                        if not key:
                            continue
                        if key not in entries:
                            entries[key] = {"entry": entry, "media": media, "list_names": []}
                        if group_name and group_name not in entries[key]["list_names"]:
                            entries[key]["list_names"].append(group_name)
            rows = []
            for item in entries.values():
                entry, media = item["entry"], item["media"]
                title = media.get("title") or {}
                start_date = media.get("startDate") or {}
                row = {
                    "list_entry_id": entry.get("id", ""),
                    "media_id": media.get("id", ""),
                    "media_name_english": title.get("english") or "",
                    "media_name_romaji": title.get("romaji") or "",
                    "media_name_native": title.get("native") or "",
                    "media_start_year": start_date.get("year") or media.get("seasonYear") or "",
                    "media_start_date": self._date(media.get("startDate")),
                    "media_end_date": self._date(media.get("endDate")),
                    "media_format": media.get("format") or "",
                    "list_status": entry.get("status") or "",
                    "list_score": entry.get("score") if entry.get("score") is not None else "",
                    "list_progress": entry.get("progress") if entry.get("progress") is not None else "",
                    "list_progress_volumes": entry.get("progressVolumes") if entry.get("progressVolumes") is not None else "",
                    "list_repeat": entry.get("repeat") if entry.get("repeat") is not None else "",
                    "list_priority": entry.get("priority") if entry.get("priority") is not None else "",
                    "list_advanced_scores": json.dumps(entry.get("advancedScores") or [], ensure_ascii=False),
                    "list_private": entry.get("private") if entry.get("private") is not None else "",
                    "list_notes": entry.get("notes") or "",
                    "list_started_at": self._date(entry.get("startedAt")),
                    "list_completed_at": self._date(entry.get("completedAt")),
                    "list_updated_at": entry.get("updatedAt") or "",
                    "list_created_at": entry.get("createdAt") or "",
                    "list_hidden_from_status_lists": entry.get("hiddenFromStatusLists") if entry.get("hiddenFromStatusLists") is not None else "",
                    "list_custom_lists": json.dumps(entry.get("customLists") or [], ensure_ascii=False),
                    "list_names": json.dumps(item["list_names"], ensure_ascii=False),
                    "media_status": media.get("status") or "",
                    "media_episodes": media.get("episodes") if media.get("episodes") is not None else "",
                    "media_chapters": media.get("chapters") if media.get("chapters") is not None else "",
                    "media_volumes": media.get("volumes") if media.get("volumes") is not None else "",
                    "media_season": media.get("season") or "",
                    "media_season_year": media.get("seasonYear") or "",
                    "media_country": media.get("countryOfOrigin") or "",
                    "media_source": media.get("source") or "",
                    "media_url": media.get("siteUrl") or "",
                }
                rows.append({field: str(row.get(field, "")) for field in CSV_FIELDS})
            exported[kind] = rows
            unique_counts[kind] = len(rows)
            with (output_dir / f"anilist_{kind}.csv").open("w", encoding="utf-8-sig", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=CSV_FIELDS)
                writer.writeheader()
                writer.writerows(rows)

        snapshot = {
            "source": "AniList GraphQL API",
            "username": username,
            "exported_at": datetime.now(timezone.utc).isoformat(),
            "api_endpoint": API_URL,
            "score_format": "POINT_100",
            "unique_entries": unique_counts,
            "truncated_types": truncated_types,
            "notes": [
                "AniList MediaListCollection currently returns up to 11,000 most recently updated unique entries per media type.",
                "Requests use 500-entry chunks and continue until hasNextChunk is false or the documented 11,000-entry ceiling is reached.",
                "Personal list scores are explicitly requested in POINT_100 format so their scale is consistent across accounts.",
                "All returned status and custom-list groups across every fetched chunk were traversed and duplicate list-entry appearances were collapsed.",
                "This snapshot contains the complete GraphQL responses returned by AniList for both media types.",
            ],
            "responses": responses,
        }
        (output_dir / "anilist_snapshot.json").write_text(
            json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        return {
            "username": username,
            "anime_entries": unique_counts["anime"],
            "manga_entries": unique_counts["manga"],
            "truncated_types": truncated_types,
            "snapshot": str(output_dir / "anilist_snapshot.json"),
            "anime_csv": str(output_dir / "anilist_anime.csv"),
            "manga_csv": str(output_dir / "anilist_manga.csv"),
        }
