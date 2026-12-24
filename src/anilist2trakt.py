"""Offline AniList export to Trakt CSV importer converter.

AniList IDs are not Trakt catalog IDs. Importable rows require a supplied external
catalog ID or a high-confidence match from Trakt's public catalog search.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import tempfile
import zipfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Mapping, Sequence

from matching import TraktCatalogMatcher, TraktMatchError
from anilist_api import AniListClient, AniListExportError

ID_FIELDS = ("trakt_id", "imdb_id", "tmdb_id", "tvdb_id")
TRAKT_FIELDS = (*ID_FIELDS, "type", "watched_at", "watchlisted_at", "rating", "rated_at")
ALIASES = {
    "id": ("media_id", "id", "anilist_id"),
    "title": ("media_name_english", "english_title", "title_english", "media_name", "title", "name", "media_name_romaji", "romaji_title"),
    "year": ("media_start_year", "start_year", "year", "release_year"),
    "format": ("media_format", "format"),
    "status": ("list_status", "status"),
    "score": ("list_score", "score"),
    "progress": ("list_progress", "progress"),
    "repeat": ("list_repeat", "repeat", "repeat_count"),
    "completed_at": ("list_completed_at", "completed_at"),
    "synonyms": ("media_synonyms", "synonyms", "alternate_titles"),
}


@dataclass
class EntryResult:
    source_file: str
    source_row: int
    anilist_id: str = ""
    title: str = ""
    status: str = ""
    decision: str = ""
    reason: str = ""
    warnings: list[str] = field(default_factory=list)
    source_data: dict[str, str] = field(default_factory=dict)
    match_status: str = ""
    match_candidates: list[dict] = field(default_factory=list)


def _normalise(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", value.strip().lower()).strip("_")


def _value(row: Mapping[str, str], key: str) -> str:
    normalised = {_normalise(name): value for name, value in row.items()}
    for alias in ALIASES[key]:
        value = normalised.get(_normalise(alias))
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _read_csv(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        sample = f.read(4096)
        f.seek(0)
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
        except csv.Error:
            dialect = csv.excel
        reader = csv.DictReader(f, dialect=dialect)
        if not reader.fieldnames:
            raise ValueError(f"{path}: CSV has no header row")
        return [dict(row) for row in reader]


def _year(raw: str) -> str:
    match = re.search(r"\b(?:19|20)\d{2}\b", raw or "")
    return match.group(0) if match else ""


def _anilist_date(raw: str) -> str:
    """Convert AniList date/epoch metadata to UTC ISO-8601 without guessing."""
    raw = (raw or "").strip()
    if not raw:
        return ""
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
            parsed = datetime.fromisoformat(raw).replace(tzinfo=timezone.utc)
        elif raw.isdigit():
            parsed = datetime.fromtimestamp(int(raw), tz=timezone.utc)
        else:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            parsed = parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError, OSError):
        return ""
    return parsed.isoformat(timespec="seconds").replace("+00:00", "Z")


def _row_identity(row: Mapping[str, str]) -> tuple[str, str] | None:
    identifier = next((row.get(key, "") for key in ID_FIELDS if row.get(key, "")), "")
    return (row.get("type", ""), identifier) if identifier else None


def _deduplicate_rows(rows: list[dict[str, str]], report: list[EntryResult],
                      decision: str) -> list[dict[str, str]]:
    """Collapse repeated Trakt catalog items while retaining every AniList source row."""
    entries = [item for item in report if item.decision == decision]
    kept: dict[tuple[str, str], tuple[dict[str, str], EntryResult]] = {}
    output: list[dict[str, str]] = []
    for row, item in zip(rows, entries):
        identity = _row_identity(row)
        if identity is None or identity not in kept:
            if identity is not None:
                kept[identity] = (row, item)
            output.append(row)
            continue
        original, original_item = kept[identity]
        if original.get("rating", "") != row.get("rating", ""):
            original["rating"] = ""
            original_item.warnings.append(
                "Multiple AniList entries mapped to this Trakt item with different ratings; the import rating was omitted."
            )
        if original.get("watched_at", "") != row.get("watched_at", ""):
            original["watched_at"] = ""
            original_item.warnings.append(
                "Multiple AniList entries mapped to this Trakt item with different completion dates; watched_at was omitted."
            )
        item.decision = "duplicate_merged"
        item.reason = "This AniList entry maps to a Trakt item already emitted; duplicate import row suppressed."
        item.warnings.append("Source entry retained in conversion_report.json; one Trakt catalog item is emitted only once.")
    return output


def _rating(raw: str, scale: int | None) -> str:
    if not raw or scale is None:
        return ""
    try:
        score = float(raw)
    except ValueError:
        return ""
    if not 0 < score <= scale:
        return ""
    return str(max(1, min(10, int(score * 10 / scale + 0.5))))


def _preferred_ids(ids: Mapping[str, str]) -> dict[str, str]:
    """Emit one canonical external ID per CSV row, preferring Trakt's own ID."""
    selected = next((key for key in ("trakt_id", "tmdb_id", "imdb_id", "tvdb_id") if ids.get(key)), "")
    return {key: (ids.get(key, "") if key == selected else "") for key in ID_FIELDS}


def _load_mapping(path: Path | None) -> dict[str, dict[str, str]]:
    if path is None:
        return {}
    result: dict[str, dict[str, str]] = {}
    seen_ids: set[str] = set()
    for row in _read_csv(path):
        anilist_id = (row.get("anilist_id") or row.get("media_id") or "").strip()
        if not anilist_id:
            raise ValueError(f"{path}: every mapping row must have anilist_id")
        if anilist_id in seen_ids:
            raise ValueError(f"{path}: duplicate AniList ID {anilist_id}")
        seen_ids.add(anilist_id)
        ids = {field: (row.get(field) or "").strip() for field in ID_FIELDS}
        if any(ids.values()):
            result[anilist_id] = ids
    return result


def _convert_rows(
    rows: Iterable[Mapping[str, str]], source: Path, mapping: Mapping[str, dict[str, str]],
    score_scale: int | None, history: list[dict[str, str]], watchlist: list[dict[str, str]],
    matches: Mapping[str, dict] | None = None,
    use_anilist_completion_date: bool = False,
) -> list[EntryResult]:
    report = []
    for number, row in enumerate(rows, 2):
        anilist_id, title, status = _value(row, "id"), _value(row, "title"), _value(row, "status").upper()
        match_info = (matches or {}).get(anilist_id, {})
        item = EntryResult(source.name, number, anilist_id, title, status,
                           source_data={str(k): str(v or "") for k, v in row.items()},
                           match_status=match_info.get("status", ""),
                           match_candidates=match_info.get("candidates", []))
        if not any(str(v).strip() for v in row.values() if v is not None):
            item.decision, item.reason = "skipped", "blank row"
        elif not title or not anilist_id:
            item.decision, item.reason = "manual_review", "AniList ID or title missing"
        elif status not in {"COMPLETED", "PLANNING"}:
            item.decision, item.reason = "manual_review", f"AniList status {status or '(empty)'} has no exact Trakt import equivalent"
        else:
            ids = mapping.get(anilist_id, {})
            if not any(ids.get(k) for k in ID_FIELDS):
                if match_info.get("status") == "ambiguous":
                    item.decision, item.reason = "ambiguous_match", "Several Trakt catalog candidates are plausible; select one in the mapping CSV"
                elif match_info.get("status") == "not_found":
                    item.decision, item.reason = "not_found", "No Trakt catalog candidate was found; add an external catalog ID manually"
                else:
                    item.decision, item.reason = "needs_id", "No Trakt/IMDb/TMDB/TVDB catalog ID supplied; title-only rows are not importable"
            else:
                output = _preferred_ids(ids)
                media_type = "movie" if _value(row, "format").upper() == "MOVIE" else "show"
                output.update({"type": media_type,
                               "watched_at": _anilist_date(_value(row, "completed_at")) if use_anilist_completion_date else "",
                               "watchlisted_at": "",
                               "rating": _rating(_value(row, "score"), score_scale), "rated_at": ""})
                if status == "COMPLETED":
                    history.append(output)
                    item.decision, item.reason = "history", "completed entry mapped using supplied external catalog ID"
                    item.warnings.append("A completed anime movie/show is marked watched at title level; AniList episode progress is not mapped.")
                    if _value(row, "completed_at") and not use_anilist_completion_date:
                        item.warnings.append("AniList completion date was not imported as watched_at because it records list completion, not a verified watch timestamp. Use --use-anilist-completion-date to opt in.")
                else:
                    output["rating"] = ""
                    watchlist.append(output)
                    if row.get("list_created_at") or row.get("created_at"):
                        item.warnings.append("AniList list-entry creation date was not imported as watchlisted_at because it does not prove when the item entered the watchlist.")
                    item.decision, item.reason = "watchlist", "planning entry mapped using supplied external catalog ID"
        if _value(row, "score") and score_scale is None:
            item.warnings.append("Score retained in report; supply --score-scale 5, 10, or 100 to include it in history CSV.")
        if _value(row, "progress"):
            item.warnings.append("AniList progress retained in report but not mapped to Trakt episode history.")
        if _value(row, "repeat"):
            item.warnings.append("Repeat count retained in report; no direct Trakt importer equivalent.")
        report.append(item)
    return report


def convert(anime: Path | None, output_dir: Path,
            score_scale: int | None, mapping_path: Path | None = None,
            matcher: TraktCatalogMatcher | None = None,
            progress_callback=None, use_anilist_completion_date: bool = False) -> dict:
    output_dir.mkdir(parents=True, exist_ok=True)
    # Reuse the prior output mapping template automatically. This lets interrupted
    # matching runs resume without repeating searches and preserves manual corrections.
    template_path = output_dir / "id_mapping_template.csv"
    mapping = _load_mapping(template_path if template_path.is_file() else None)
    if mapping_path is not None:
        explicit_mapping = _load_mapping(mapping_path)
        mapping.update(explicit_mapping)
    matches: dict[str, dict] = {}
    if matcher and anime is not None:
        source_rows = _read_csv(anime)
        eligible = [
            row for row in source_rows
            if _value(row, "id") and _value(row, "title")
            and _value(row, "status").upper() in {"COMPLETED", "PLANNING"}
            and not any(mapping.get(_value(row, "id"), {}).get(key) for key in ID_FIELDS)
        ]
        total_to_match = len(eligible)
        if progress_callback:
            progress_callback(
                f"Trakt matching stage: {total_to_match} eligible anime; "
                f"{len(source_rows) - total_to_match} rows skipped (already mapped or not eligible)."
            )
        for index, source_row in enumerate(eligible, 1):
            source_id, title = _value(source_row, "id"), _value(source_row, "title")
            status = _value(source_row, "status").upper()
            media_type = "movie" if _value(source_row, "format").upper() == "MOVIE" else "show"
            if progress_callback:
                progress_callback(
                    f"Trakt matching [{index}/{total_to_match}]: {title} "
                    f"({media_type}, AniList ID {source_id}, status {status})."
                )
            raw_aliases = _value(source_row, "synonyms")
            try:
                aliases = json.loads(raw_aliases) if raw_aliases else []
            except json.JSONDecodeError:
                aliases = [part.strip() for part in re.split(r"[|;]", raw_aliases) if part.strip()]
            if not isinstance(aliases, list):
                aliases = []
            aliases.extend([
                _value(source_row, "title"),
                source_row.get("media_name_romaji", ""),
                source_row.get("media_name_native", ""),
            ])
            aliases = [str(alias) for alias in aliases if alias and str(alias).strip()]
            match = matcher.match(title, _year(_value(source_row, "year")), media_type, aliases=aliases)
            matches[source_id] = match
            if match.get("status") == "matched":
                mapping[source_id] = {key: match["match"].get(key, "") for key in ID_FIELDS}
            if progress_callback:
                progress_callback(
                    f"Trakt matching progress [{index}/{total_to_match}]: "
                    f"{match.get('status', 'unknown')}; "
                    f"{sum(1 for value in matches.values() if value.get('status') == 'matched')} matched, "
                    f"{sum(1 for value in matches.values() if value.get('status') == 'ambiguous')} ambiguous, "
                    f"{sum(1 for value in matches.values() if value.get('status') == 'not_found')} not found."
                )
        if progress_callback:
            progress_callback("Trakt matching stage complete.")
    if progress_callback:
        progress_callback("Conversion stage: translating AniList rows into Trakt decisions.")
    history: list[dict[str, str]] = []
    watchlist: list[dict[str, str]] = []
    report: list[EntryResult] = []
    if anime is not None:
        if not anime.is_file():
            raise FileNotFoundError(anime)
        report.extend(_convert_rows(_read_csv(anime), anime, mapping, score_scale, history, watchlist, matches,
                                    use_anilist_completion_date))
        history = _deduplicate_rows(history, report, "history")
        watchlist = _deduplicate_rows(watchlist, report, "watchlist")
        history_identities = {_row_identity(row) for row in history}
        watchlist_entries = [item for item in report if item.decision == "watchlist"]
        unique_watchlist = []
        for row, item in zip(watchlist, watchlist_entries):
            if _row_identity(row) in history_identities:
                item.decision = "duplicate_merged"
                item.reason = "The same Trakt item is already present in watched history; history takes precedence over watchlist."
                item.warnings.append("Duplicate watchlist row suppressed to avoid conflicting Trakt import state.")
            else:
                unique_watchlist.append(row)
        watchlist = unique_watchlist

    if progress_callback:
        progress_callback("Output stage: writing mapping template, match review, history, watchlist, and JSON report.")
    # Keep user-edited IDs, expose automatic matches, and append newly seen source entries.
    template = output_dir / "id_mapping_template.csv"
    template_rows: dict[str, dict[str, str]] = {}
    if template.exists():
        for old_row in _read_csv(template):
            old_id = (old_row.get("anilist_id") or old_row.get("media_id") or "").strip()
            if old_id:
                template_rows[old_id] = {key: (old_row.get(key) or "").strip() for key in ID_FIELDS}
    for item in report:
        if not item.anilist_id or item.decision in {"manual_review", "skipped"}:
            continue
        current = template_rows.setdefault(item.anilist_id, {key: "" for key in ID_FIELDS})
        for key in ID_FIELDS:
            if not current.get(key) and mapping.get(item.anilist_id, {}).get(key):
                current[key] = mapping[item.anilist_id][key]
    with template.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(("anilist_id", "trakt_id", "imdb_id", "tmdb_id", "tvdb_id", "title", "year"))
        seen = set()
        for item in report:
            if not item.anilist_id or item.anilist_id in seen or item.anilist_id not in template_rows:
                continue
            seen.add(item.anilist_id)
            ids = template_rows[item.anilist_id]
            writer.writerow((item.anilist_id, ids["trakt_id"], ids["imdb_id"], ids["tmdb_id"], ids["tvdb_id"],
                             item.title, _year(item.source_data.get("media_start_year", item.source_data.get("start_year", "")))))
        # Preserve mapping entries for AniList IDs not present in this input batch.
        for source_id, ids in template_rows.items():
            if source_id not in seen:
                writer.writerow((source_id, ids["trakt_id"], ids["imdb_id"], ids["tmdb_id"], ids["tvdb_id"], "", ""))

    with (output_dir / "trakt_match_review.csv").open("w", encoding="utf-8-sig", newline="") as f:
        review_fields = ("anilist_id", "source_title", "source_year", "decision", "match_status",
                         "reason", "candidate_title", "candidate_year", "trakt_id", "imdb_id",
                         "tmdb_id", "tvdb_id", "confidence", "trakt_url")
        writer = csv.DictWriter(f, fieldnames=review_fields)
        writer.writeheader()
        for item in report:
            unresolved = item.decision in {"ambiguous_match", "not_found", "needs_id", "manual_review"}
            if not unresolved and item.match_status not in {"ambiguous", "not_found"}:
                continue
            candidates = item.match_candidates or [{}]
            for candidate in candidates:
                writer.writerow({
                    "anilist_id": item.anilist_id,
                    "source_title": item.title,
                    "source_year": _year(item.source_data.get("media_start_year", item.source_data.get("start_year", ""))),
                    "decision": item.decision,
                    "match_status": item.match_status,
                    "reason": item.reason,
                    "candidate_title": candidate.get("title", candidate.get("candidate_title", "")),
                    "candidate_year": candidate.get("year", candidate.get("candidate_year", "")),
                    **{key: candidate.get(key, "") for key in ("trakt_id", "imdb_id", "tmdb_id", "tvdb_id", "confidence", "trakt_url")},
                })

    for filename, rows in (("trakt_history.csv", history), ("trakt_watchlist.csv", watchlist)):
        with (output_dir / filename).open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=TRAKT_FIELDS)
            writer.writeheader()
            writer.writerows(rows)

    counts: dict[str, int] = {}
    for item in report:
        counts[item.decision] = counts.get(item.decision, 0) + 1
    payload = {"tool": "anilist2trakt", "version": "0.4.0", "score_scale": score_scale,
               "summary": {"total": len(report), "history": len(history), "watchlist": len(watchlist),
                           "needs_id": counts.get("needs_id", 0), "ambiguous_matches": counts.get("ambiguous_match", 0),
                           "not_found": counts.get("not_found", 0), "decisions": counts},
               "entries": [asdict(item) for item in report]}
    (output_dir / "conversion_report.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if progress_callback:
        progress_callback(
            f"Conversion complete: {len(report)} rows; {len(history)} history, "
            f"{len(watchlist)} watchlist, {counts.get('ambiguous_match', 0)} ambiguous, "
            f"{counts.get('not_found', 0)} not found, {counts.get('needs_id', 0)} still need IDs."
        )
    return payload


def _extract_export_zip(archive: Path, destination: Path) -> Path:
    """Copy only known AniList CSV members to safe temporary paths."""
    anime_names = {"anime.csv", "animelist.csv", "anime_list.csv"}
    
    selected: dict[str, list[str]] = {"anime": []}
    try:
        with zipfile.ZipFile(archive) as bundle:
            for member in bundle.infolist():
                if member.is_dir():
                    continue
                basename = Path(member.filename).name.casefold()
                if basename in anime_names:
                    selected["anime"].append(member.filename)
            for kind, names in selected.items():
                if len(names) > 1:
                    raise ValueError(f"{archive}: multiple {kind} CSV files found; pass a single CSV explicitly")
            anime_path: Path | None = None
            for kind, names in selected.items():
                if names:
                    target = destination / f"{kind}.csv"
                    target.write_bytes(bundle.read(names[0]))
                    anime_path = target
    except zipfile.BadZipFile as exc:
        raise ValueError(f"{archive}: not a valid ZIP archive") from exc
    if anime_path is None:
        raise ValueError(f"{archive}: no animeList.csv found")
    return anime_path


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Export AniList lists and convert them into Trakt importer CSV files.")
    parser.add_argument("--anilist-username", help="Fetch anime directly from AniList by username (public lists need no token).")
    parser.add_argument("--anilist-token", "--anilist-access-token", dest="anilist_token", help="AniList OAuth access token for private lists; prefer ANILIST_ACCESS_TOKEN environment variable.")
    parser.add_argument("--export-zip", type=Path, help="AniList export ZIP containing animeList.csv.")
    parser.add_argument("--anime", type=Path, help="AniList anime CSV export.")
    parser.add_argument("--mapping", type=Path, help="CSV mapping anilist_id to trakt_id, imdb_id, tmdb_id, or tvdb_id.")
    parser.add_argument("--match", action="store_true", help="Search Trakt automatically; requires TRAKT_CLIENT_ID or --trakt-client-id.")
    parser.add_argument("--trakt-client-id", help="Trakt API application client ID (or set TRAKT_CLIENT_ID).")
    parser.add_argument("--trakt-cache", type=Path, help="Persistent Trakt search cache (defaults to OUTPUT_DIR/trakt_search_cache.json).")
    parser.add_argument("--output-dir", type=Path, default=Path("out"))
    parser.add_argument("--score-scale", type=int, choices=(5, 10, 100), help="Explicit AniList score scale.")
    parser.add_argument("--use-anilist-completion-date", action="store_true",
                        help="Use AniList list_completed_at as watched_at (opt-in; this is a completion date, not a verified watch timestamp).")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.anilist_username and (args.export_zip or args.anime):
        parser.error("--anilist-username cannot be combined with --export-zip or --anime")
    if args.anilist_token and not args.anilist_username:
        parser.error("--anilist-token requires --anilist-username")
    if args.anilist_username and args.score_scale not in (None, 100):
        parser.error("direct AniList API exports request scores in POINT_100 format; use --score-scale 100 or omit it")
    if args.export_zip and args.anime:
        parser.error("--export-zip cannot be combined with --anime")
    if not args.anilist_username and not args.export_zip and not args.anime:
        parser.error("provide --anilist-username, --export-zip, or --anime")
    try:
        progress = lambda message: print(message, file=sys.stderr)
        matcher = TraktCatalogMatcher(client_id=args.trakt_client_id, progress_callback=progress,
                                      cache_path=args.trakt_cache or (args.output_dir / "trakt_search_cache.json")) if args.match else None
        if args.anilist_username:
            exported = AniListClient(access_token=args.anilist_token).export(
                args.anilist_username, args.output_dir,
                progress_callback=progress,
            )
            anime_path = Path(exported["anime_csv"])
            progress("AniList export stage complete; starting local conversion.")
            result = convert(anime_path, args.output_dir, 100, args.mapping, matcher, progress,
                             args.use_anilist_completion_date)
            result["anilist_export"] = exported
            (args.output_dir / "conversion_report.json").write_text(
                json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            print(json.dumps({
                "anilist_username": exported["username"],
                "anilist_anime_entries": exported["anime_entries"],
                "anilist_truncated_types": exported.get("truncated_types", []),
                **result["summary"],
            }, ensure_ascii=False, indent=2))
            print(f"Output written to: {args.output_dir.resolve()}")
            return 0
        if args.export_zip:
            with tempfile.TemporaryDirectory(prefix="anilist2trakt-") as temp:
                anime_path = _extract_export_zip(args.export_zip, Path(temp))
                result = convert(anime_path, args.output_dir, args.score_scale, args.mapping, matcher, progress,
                                 args.use_anilist_completion_date)
        else:
            result = convert(args.anime, args.output_dir, args.score_scale, args.mapping, matcher, progress,
                             args.use_anilist_completion_date)
    except (OSError, ValueError, TraktMatchError, AniListExportError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result["summary"], ensure_ascii=False, indent=2))
    print(f"Output written to: {args.output_dir.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
