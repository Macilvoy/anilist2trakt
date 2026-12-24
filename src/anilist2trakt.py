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
    rows: Iterable[Mapping[str, str]], source: Path, kind: str, mapping: Mapping[str, dict[str, str]],
    score_scale: int | None, history: list[dict[str, str]], watchlist: list[dict[str, str]],
    matches: Mapping[str, dict] | None = None,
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
        elif kind == "manga":
            item.decision, item.reason = "manual_review", "Trakt does not provide a manga catalog/list equivalent"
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
                output.update({"type": media_type, "watched_at": "", "watchlisted_at": "",
                               "rating": _rating(_value(row, "score"), score_scale), "rated_at": ""})
                if status == "COMPLETED":
                    history.append(output)
                    item.decision, item.reason = "history", "completed entry mapped using supplied external catalog ID"
                    item.warnings.append("A completed anime movie/show is marked watched at title level; AniList episode progress is not mapped.")
                else:
                    output["rating"] = ""
                    watchlist.append(output)
                    item.decision, item.reason = "watchlist", "planning entry mapped using supplied external catalog ID"
        if _value(row, "score") and score_scale is None:
            item.warnings.append("Score retained in report; supply --score-scale 5, 10, or 100 to include it in history CSV.")
        if _value(row, "progress"):
            item.warnings.append("AniList progress retained in report but not mapped to Trakt episode history.")
        if _value(row, "repeat"):
            item.warnings.append("Repeat count retained in report; no direct Trakt importer equivalent.")
        report.append(item)
    return report


def convert(anime: Path | None, manga: Path | None, output_dir: Path,
            score_scale: int | None, mapping_path: Path | None = None,
            matcher: TraktCatalogMatcher | None = None) -> dict:
    output_dir.mkdir(parents=True, exist_ok=True)
    mapping = _load_mapping(mapping_path)
    matches: dict[str, dict] = {}
    if matcher and anime is not None:
        for source_row in _read_csv(anime):
            source_id, title = _value(source_row, "id"), _value(source_row, "title")
            status = _value(source_row, "status").upper()
            if source_id and title and status in {"COMPLETED", "PLANNING"} and not any(mapping.get(source_id, {}).get(k) for k in ID_FIELDS):
                media_type = "movie" if _value(source_row, "format").upper() == "MOVIE" else "show"
                match = matcher.match(title, _year(_value(source_row, "year")), media_type)
                matches[source_id] = match
                if match.get("status") == "matched":
                    mapping[source_id] = {key: match["match"].get(key, "") for key in ID_FIELDS}
    history: list[dict[str, str]] = []
    watchlist: list[dict[str, str]] = []
    report: list[EntryResult] = []
    for path, kind in ((anime, "anime"), (manga, "manga")):
        if path is not None:
            if not path.is_file():
                raise FileNotFoundError(path)
            report.extend(_convert_rows(_read_csv(path), path, kind, mapping, score_scale, history, watchlist, matches))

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
        review_fields = ("anilist_id", "source_title", "source_year", "match_status", "candidate_title",
                         "candidate_year", "trakt_id", "imdb_id", "tmdb_id", "tvdb_id",
                         "confidence", "trakt_url")
        writer = csv.DictWriter(f, fieldnames=review_fields)
        writer.writeheader()
        for item in report:
            if item.match_status not in {"ambiguous", "not_found"}:
                continue
            candidates = item.match_candidates or [{}]
            for candidate in candidates:
                writer.writerow({
                    "anilist_id": item.anilist_id,
                    "source_title": item.title,
                    "source_year": _year(item.source_data.get("media_start_year", item.source_data.get("start_year", ""))),
                    "match_status": item.match_status,
                    **{key: candidate.get(key, "") for key in review_fields[4:]},
                })

    for filename, rows in (("trakt_history.csv", history), ("trakt_watchlist.csv", watchlist)):
        with (output_dir / filename).open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=TRAKT_FIELDS)
            writer.writeheader()
            writer.writerows(rows)

    counts: dict[str, int] = {}
    for item in report:
        counts[item.decision] = counts.get(item.decision, 0) + 1
    payload = {"tool": "anilist2trakt", "version": "0.3.0", "score_scale": score_scale,
               "summary": {"total": len(report), "history": len(history), "watchlist": len(watchlist),
                           "needs_id": counts.get("needs_id", 0), "ambiguous_matches": counts.get("ambiguous_match", 0),
                           "not_found": counts.get("not_found", 0), "decisions": counts},
               "entries": [asdict(item) for item in report]}
    (output_dir / "conversion_report.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return payload


def _extract_export_zip(archive: Path, destination: Path) -> tuple[Path | None, Path | None]:
    """Copy only known AniList CSV members to safe temporary paths."""
    anime_names = {"anime.csv", "animelist.csv", "anime_list.csv"}
    manga_names = {"manga.csv", "mangalist.csv", "manga_list.csv"}
    selected: dict[str, list[str]] = {"anime": [], "manga": []}
    try:
        with zipfile.ZipFile(archive) as bundle:
            for member in bundle.infolist():
                if member.is_dir():
                    continue
                basename = Path(member.filename).name.casefold()
                if basename in anime_names:
                    selected["anime"].append(member.filename)
                elif basename in manga_names:
                    selected["manga"].append(member.filename)
            for kind, names in selected.items():
                if len(names) > 1:
                    raise ValueError(f"{archive}: multiple {kind} CSV files found; pass a single CSV explicitly")
            paths: dict[str, Path | None] = {"anime": None, "manga": None}
            for kind, names in selected.items():
                if names:
                    target = destination / f"{kind}.csv"
                    target.write_bytes(bundle.read(names[0]))
                    paths[kind] = target
    except zipfile.BadZipFile as exc:
        raise ValueError(f"{archive}: not a valid ZIP archive") from exc
    if not any(paths.values()):
        raise ValueError(f"{archive}: no animeList.csv or mangaList.csv found")
    return paths["anime"], paths["manga"]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Export AniList lists and convert them into Trakt importer CSV files.")
    parser.add_argument("--anilist-username", help="Fetch anime and manga directly from AniList by username (public lists need no token).")
    parser.add_argument("--anilist-token", "--anilist-access-token", dest="anilist_token", help="AniList OAuth access token for private lists; prefer ANILIST_ACCESS_TOKEN environment variable.")
    parser.add_argument("--export-zip", type=Path, help="AniList export ZIP containing animeList.csv and/or mangaList.csv.")
    parser.add_argument("--anime", type=Path, help="AniList anime CSV export.")
    parser.add_argument("--manga", type=Path, help="AniList manga CSV export (reported, not imported).")
    parser.add_argument("--mapping", type=Path, help="CSV mapping anilist_id to trakt_id, imdb_id, tmdb_id, or tvdb_id.")
    parser.add_argument("--match", action="store_true", help="Search Trakt automatically; requires TRAKT_CLIENT_ID or --trakt-client-id.")
    parser.add_argument("--trakt-client-id", help="Trakt API application client ID (or set TRAKT_CLIENT_ID).")
    parser.add_argument("--output-dir", type=Path, default=Path("out"))
    parser.add_argument("--score-scale", type=int, choices=(5, 10, 100), help="Explicit AniList score scale.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.anilist_username and (args.export_zip or args.anime or args.manga):
        parser.error("--anilist-username cannot be combined with --export-zip, --anime, or --manga")
    if args.anilist_token and not args.anilist_username:
        parser.error("--anilist-token requires --anilist-username")
    if args.anilist_username and args.score_scale not in (None, 100):
        parser.error("direct AniList API exports request scores in POINT_100 format; use --score-scale 100 or omit it")
    if args.export_zip and (args.anime or args.manga):
        parser.error("--export-zip cannot be combined with --anime or --manga")
    if not args.anilist_username and not args.export_zip and not args.anime and not args.manga:
        parser.error("provide --anilist-username, --export-zip, --anime, --manga, or both CSV files")
    try:
        matcher = TraktCatalogMatcher(client_id=args.trakt_client_id) if args.match else None
        if args.anilist_username:
            exported = AniListClient(access_token=args.anilist_token).export(
                args.anilist_username, args.output_dir,
                progress_callback=lambda message: print(message, file=sys.stderr),
            )
            anime_path = Path(exported["anime_csv"])
            manga_path = Path(exported["manga_csv"])
            result = convert(anime_path, manga_path, args.output_dir, 100, args.mapping, matcher)
            result["anilist_export"] = exported
            (args.output_dir / "conversion_report.json").write_text(
                json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            print(json.dumps({
                "anilist_username": exported["username"],
                "anilist_anime_entries": exported["anime_entries"],
                "anilist_manga_entries": exported["manga_entries"],
                "anilist_truncated_types": exported.get("truncated_types", []),
                **result["summary"],
            }, ensure_ascii=False, indent=2))
            print(f"Output written to: {args.output_dir.resolve()}")
            return 0
        if args.export_zip:
            with tempfile.TemporaryDirectory(prefix="anilist2trakt-") as temp:
                anime_path, manga_path = _extract_export_zip(args.export_zip, Path(temp))
                result = convert(anime_path, manga_path, args.output_dir, args.score_scale, args.mapping, matcher)
        else:
            result = convert(args.anime, args.manga, args.output_dir, args.score_scale, args.mapping, matcher)
    except (OSError, ValueError, TraktMatchError, AniListExportError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result["summary"], ensure_ascii=False, indent=2))
    print(f"Output written to: {args.output_dir.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
