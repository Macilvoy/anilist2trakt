"""Offline AniList export to Trakt import converter.

The converter intentionally avoids guessing identifiers and watch dates. AniList
media IDs are not Trakt IDs; Trakt's importer receives title/year for matching.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Iterable, Mapping, Sequence


ALIASES = {
    "id": ("media_id", "id", "anilist_id"),
    "title": ("media_name", "title", "name", "media_name_romaji", "romaji_title"),
    "english_title": ("media_name_english", "english_title", "title_english"),
    "romaji_title": ("media_name_romaji", "romaji_title", "title_romaji"),
    "native_title": ("media_name_native", "native_title", "title_native"),
    "format": ("media_format", "format"),
    "year": ("media_start_year", "start_year", "year", "release_year"),
    "start_date": ("list_started_at", "started_at", "start_date"),
    "completed_date": ("list_completed_at", "completed_at", "completion_date"),
    "status": ("list_status", "status"),
    "score": ("list_score", "score"),
    "progress": ("list_progress", "progress"),
    "repeat": ("list_repeat", "repeat", "repeat_count"),
    "notes": ("list_notes", "notes", "note"),
    "updated_at": ("list_updated_at", "updated_at"),
}

TRAKT_FIELDS = ("title", "year", "type", "watched_at", "watchlisted_at", "rating", "rated_at")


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


def _normalise_header(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", value.strip().lower()).strip("_")


def _value(row: Mapping[str, str], logical_name: str) -> str:
    aliases = {_normalise_header(v) for v in ALIASES[logical_name]}
    for key, value in row.items():
        if _normalise_header(key) in aliases and value is not None:
            return str(value).strip()
    return ""


def _parse_year(raw: str) -> str:
    if not raw:
        return ""
    match = re.search(r"\b(19|20)\d{2}\b", raw)
    return match.group(0) if match else ""


def _parse_date(raw: str) -> str:
    """Return an ISO date if the source value is unambiguous; otherwise empty."""
    if not raw:
        return ""
    raw = raw.strip()
    if raw.lower() in {"null", "none", "0", "0000-00-00"}:
        return ""
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y-%m", "%Y"):
        try:
            parsed = datetime.strptime(raw, fmt)
            return parsed.date().isoformat()
        except ValueError:
            pass
    # AniList export variants may encode dates as JSON-ish year/month/day.
    match = re.fullmatch(r"(\d{4})[./-](\d{1,2})[./-](\d{1,2})", raw)
    if match:
        try:
            return date(int(match[1]), int(match[2]), int(match[3])).isoformat()
        except ValueError:
            return ""
    return ""


def _rating(raw: str, scale: int | None) -> str:
    if not raw or scale is None:
        return ""
    try:
        score = float(raw)
    except ValueError:
        return ""
    if not 0 <= score <= scale or score == 0:
        return ""
    # Trakt accepts integer ratings 1..10. Round half up without float surprises.
    converted = int(score * 10 / scale + 0.5)
    return str(max(1, min(10, converted)))


def _read_csv(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        sample = handle.read(4096)
        handle.seek(0)
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
        except csv.Error:
            dialect = csv.excel
        reader = csv.DictReader(handle, dialect=dialect)
        if not reader.fieldnames:
            raise ValueError(f"{path}: CSV has no header row")
        return [dict(row) for row in reader]


def _convert_rows(
    rows: Iterable[Mapping[str, str]],
    source_path: Path,
    media_kind: str,
    score_scale: int | None,
    history: list[dict[str, str]],
    watchlist: list[dict[str, str]],
) -> list[EntryResult]:
    report: list[EntryResult] = []
    for row_number, row in enumerate(rows, start=2):
        title = _value(row, "title") or _value(row, "english_title") or _value(row, "romaji_title")
        english = _value(row, "english_title")
        if english and title and english.casefold() != title.casefold():
            # Prefer the English title when available, but preserve all source fields.
            title = english
        status = _value(row, "status").upper()
        result = EntryResult(
            source_file=source_path.name,
            source_row=row_number,
            anilist_id=_value(row, "id"),
            title=title,
            status=status,
            source_data={str(k): str(v or "") for k, v in row.items()},
        )
        if not any(str(v).strip() for v in row.values() if v is not None):
            result.decision, result.reason = "skipped", "blank row"
        elif media_kind == "manga":
            result.decision, result.reason = "manual_review", "Trakt has no manga catalog/list equivalent"
        elif not title:
            result.decision, result.reason = "manual_review", "no usable title; cannot safely match in Trakt"
        elif status == "COMPLETED":
            output = {"title": title, "year": _parse_year(_value(row, "year")), "type": "show",
                      "watched_at": "", "watchlisted_at": "",
                      "rating": _rating(_value(row, "score"), score_scale), "rated_at": ""}
            history.append(output)
            result.decision = "history"
            result.reason = "completed AniList entry mapped to a Trakt show-level watched item"
            result.warnings.append("Trakt may mark the entire show watched; AniList episode progress is not represented.")
        elif status == "PLANNING":
            output = {"title": title, "year": _parse_year(_value(row, "year")), "type": "show",
                      "watched_at": "", "watchlisted_at": "", "rating": "", "rated_at": ""}
            watchlist.append(output)
            result.decision = "watchlist"
            result.reason = "planning AniList entry mapped to Trakt watchlist"
        elif status in {"CURRENT", "PAUSED", "DROPPED", "REPEATING"}:
            result.decision = "manual_review"
            result.reason = f"AniList status {status} has no exact Trakt importer equivalent"
        else:
            result.decision = "manual_review"
            result.reason = f"unrecognised or missing AniList list status: {status or '(empty)'}"
        if _value(row, "score") and score_scale is None:
            result.warnings.append("Score preserved in report but omitted from Trakt output; pass --score-scale 5, 10, or 100 to convert.")
        if _value(row, "progress"):
            result.warnings.append("Progress preserved in report; not mapped to Trakt because episode-level matches are unavailable.")
        if _value(row, "repeat"):
            result.warnings.append("Repeat count preserved in report; Trakt importer has no equivalent.")
        report.append(result)
    return report


def convert(anime: Path | None, manga: Path | None, output_dir: Path, score_scale: int | None) -> dict:
    output_dir.mkdir(parents=True, exist_ok=True)
    history: list[dict[str, str]] = []
    watchlist: list[dict[str, str]] = []
    report: list[EntryResult] = []
    for path, kind in ((anime, "anime"), (manga, "manga")):
        if path is None:
            continue
        if not path.is_file():
            raise FileNotFoundError(path)
        rows = _read_csv(path)
        report.extend(_convert_rows(rows, path, kind, score_scale, history, watchlist))

    for filename, rows in (("trakt_history.csv", history), ("trakt_watchlist.csv", watchlist)):
        with (output_dir / filename).open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=TRAKT_FIELDS, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)

    counts: dict[str, int] = {}
    for entry in report:
        counts[entry.decision] = counts.get(entry.decision, 0) + 1
    payload = {
        "tool": "anilist2trakt",
        "version": "0.1.0",
        "score_scale": score_scale,
        "summary": {"total": len(report), "history": len(history), "watchlist": len(watchlist), "decisions": counts},
        "entries": [asdict(item) for item in report],
    }
    (output_dir / "conversion_report.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return payload


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Convert AniList CSV exports into Trakt importer CSV files.")
    parser.add_argument("--anime", type=Path, help="Path to AniList anime CSV export.")
    parser.add_argument("--manga", type=Path, help="Path to AniList manga CSV export (reported, not imported).")
    parser.add_argument("--output-dir", type=Path, default=Path("out"), help="Output directory (default: out).")
    parser.add_argument("--score-scale", type=int, choices=(5, 10, 100),
                        help="Explicit AniList score scale; omit to preserve scores only in the report.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.anime and not args.manga:
        parser.error("provide --anime, --manga, or both")
    try:
        result = convert(args.anime, args.manga, args.output_dir, args.score_scale)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result["summary"], ensure_ascii=False, indent=2))
    print(f"Output written to: {args.output_dir.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
