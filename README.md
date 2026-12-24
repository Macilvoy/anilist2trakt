# AniList → Trakt

Convert an AniList data export into files accepted by Trakt's data importer.

This project is deliberately an **offline converter**: it reads files you export from AniList and writes import files locally. It does not ask for either account password, call either service, or upload your data.

## Current scope

- Read AniList anime and manga CSV exports (including common header variants).
- Convert anime entries to Trakt's CSV import format, using titles and years for Trakt's catalog matching.
- Map AniList `COMPLETED` entries to watched history and `PLANNING` entries to the Trakt watchlist.
- Preserve source status, progress, repeat count, notes, dates, score, and source IDs in a sidecar review report so unsupported information is not silently lost.
- Optionally convert AniList scores to Trakt's 1–10 scale when the source score scale is explicitly supplied.
- Report entries that cannot be represented safely (including manga) instead of inventing Trakt matches.

## Requirements

- Python 3.11+
- No third-party dependencies

## Usage

Export your data from AniList, then extract the downloaded archive. Pass the anime CSV to the converter:

```powershell
python -m anilist2trakt --anime path\to\anime.csv --output-dir out
```

If your export also contains a manga CSV, include it so manga entries appear in the report:

```powershell
python -m anilist2trakt --anime anime.csv --manga manga.csv --output-dir out
```

AniList scores are not converted unless you explicitly state the source scale. Supported scales are 5, 10, and 100:

```powershell
python -m anilist2trakt --anime anime.csv --output-dir out --score-scale 100
```

The output directory contains:

- `trakt_history.csv` — completed anime, as watched shows.
- `trakt_watchlist.csv` — planned anime.
- `conversion_report.json` — per-entry decisions, source metadata, warnings, and entries needing manual attention.

Review the files before importing them at [Trakt's data importer](https://trakt.tv/import). The converter never contacts Trakt and never imports anything automatically.

## Important mapping limitations

Trakt tracks movies and television shows; it is not an anime/manga list manager. Therefore:

- Manga entries are reported as unsupported; they are not emitted as movies or shows.
- AniList's `CURRENT`, `PAUSED`, `DROPPED`, and `REPEATING` statuses do not have exact equivalents in Trakt's importer. They are retained in the report, not silently misrepresented.
- A completed show is emitted as a show-level watched item. Trakt may interpret this as watching the entire show; AniList episode progress cannot be mapped precisely without reliable episode-level identifiers and matching.
- A planned item becomes a watchlist entry. Trakt's importer may match by title/year; inspect ambiguous or unmatched titles.
- AniList media IDs are not Trakt IDs and are never placed in a Trakt ID column.
- AniList dates describe list activity, not necessarily individual episode watch dates. The converter does not invent watch timestamps.
- Ratings are omitted by default. Supply `--score-scale` only when you know the exported score values' scale. The original score remains in the report.

## Development

Run tests:

```powershell
python -m unittest discover -s tests -v
```

## License

MIT
