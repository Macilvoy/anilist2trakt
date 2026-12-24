# AniList → Trakt

Export anime directly from AniList and convert it into CSV files for Trakt's data importer. Manga is excluded because Trakt has no manga importer.

This is a **local-first converter**. CSV/ZIP conversion runs entirely offline and writes files locally. Direct AniList export contacts AniList's read-only GraphQL API; optional `--match` mode contacts Trakt's public catalog-search API using your Trakt application client ID. Your AniList list is not uploaded to Trakt, and the tool never modifies either account.

## What it does

- Fetches the anime list directly from AniList by username through the official GraphQL API; private lists are supported with an AniList OAuth access token.
- Traverses anime standard status lists and custom lists, deduplicates entries that appear in multiple groups, and preserves the full API response in a local JSON snapshot. Manga is not fetched or exported; a stale legacy `anilist_manga.csv` in a reused output directory is removed during direct export.
- Reads AniList anime CSV exports (common header variants supported).
- Maps `COMPLETED` anime entries to Trakt watched history and `PLANNING` entries to the Trakt watchlist.
- Preserves original AniList rows and conversion decisions in `conversion_report.json`.
- Creates an ID-mapping template because AniList media IDs are not valid Trakt catalog IDs.
- Emits import rows only when a real Trakt, IMDb, TMDB, or TVDB ID has been supplied.
- Can search Trakt's public catalog using AniList English, Romaji, native, and synonym titles; matching results are cached persistently so interrupted runs resume without repeating API searches.
- Converts direct-API scores from a fixed AniList `POINT_100` response to Trakt's 1–10 scale; CSV imports require you to explicitly provide `--score-scale`.

## Why Trakt catalog IDs are required

Trakt's CSV importer expects a catalog identifier column such as `trakt_id`, `imdb_id`, `tmdb_id`, or `tvdb_id`. AniList's `media_id` belongs to a different catalog and cannot be used as one. Title-only rows are not valid import rows, so this converter refuses to invent IDs or create misleading files. See [Trakt's importer format discussion and field requirements](https://forums.trakt.tv/t/csv-import-doesnt-find-accurate-tv-series/57941/5) and [Trakt's importer announcement](https://forums.trakt.tv/t/import-from-imdb-letterboxd-tv-time-csv-or-json-files/32483).

## Requirements

- Python 3.11+
- No runtime third-party dependencies

## Install

From the repository root:

```powershell
python -m pip install .
```

If you already installed an earlier version, installing once is not enough to update it. Pull the latest repository changes and reinstall into the same Python interpreter you use to run the tool:

```powershell
git pull
python -m pip install --force-reinstall .
python -m anilist2trakt --help
```

The help output should include `--anilist-username` and `--anilist-token`; there is no manga option. If you downloaded a ZIP instead of cloning the repository, download the latest `main` ZIP, extract it, and run the install command from that new folder.

## Usage

### All-in-one: fetch directly from AniList

For public lists, provide your AniList username. No AniList token or third-party exporter is needed:

```powershell
python -m anilist2trakt --anilist-username YOUR_ANILIST_USERNAME --output-dir out
```

Add `--match` to search Trakt's public catalog during the same run:

```powershell
$env:TRAKT_CLIENT_ID = "YOUR_TRAKT_CLIENT_ID"
python -m anilist2trakt --anilist-username YOUR_ANILIST_USERNAME --match --output-dir out
```

Private AniList lists require an OAuth access token. Create an AniList application in [AniList developer settings](https://anilist.co/settings/developer), then follow [AniList's official OAuth guide](https://docs.anilist.co/guide/auth/) to authorize the account and obtain a token. Set the resulting token in your environment. AniList tokens currently last one year and do not have a refresh-token flow, so you must authorize again after expiry. Prefer the environment variable over a command-line argument so the token is not saved in shell history:

```powershell
$env:ANILIST_ACCESS_TOKEN = "YOUR_ANILIST_ACCESS_TOKEN"
python -m anilist2trakt --anilist-username YOUR_ANILIST_USERNAME --match --output-dir out
```

The equivalent explicit option is `--anilist-token`, but environment-variable configuration is safer. The token is sent only to AniList as a Bearer token. This tool performs read-only GraphQL queries; it does not modify your AniList lists or send your list to Trakt.

Progress is printed to the terminal's standard error throughout the full run:
AniList reports each chunk request, retries, waits, and received entry counts;
Trakt reports the current title and completed/total count, exact-versus-broad
catalog requests, candidate counts, matching decisions, and running matched /
ambiguous / not-found totals; conversion then reports its output-writing stage
and final decision totals. The JSON summary remains on standard output. This
makes long stages observable instead of leaving the terminal apparently idle.

Trakt search uses conservative request spacing and retries HTTP 429 responses according to `Retry-After`. The persistent cache is stored in `OUTPUT_DIR/trakt_search_cache.json`; delete that file only if you explicitly want to refresh catalog searches. A run interrupted halfway through can be restarted with the same output directory and will reuse completed searches and mappings.\n\nTune AniList request behavior with environment variables (defaults shown):

```powershell
$env:ANILIST_REQUEST_TIMEOUT_SECONDS = "30"
$env:ANILIST_MAX_RETRIES = "3"
```

The timeout is per HTTP request. Retries are additional attempts after the first;
`ANILIST_MAX_RETRIES` accepts `0` through `10`. AniList's HTTP 429
`Retry-After` value is honored, capped at five minutes per retry. Clear either
variable to return to its default.

The direct export creates:

- `anilist_anime.csv` — a normalized local copy of the retrieved anime list.
- `anilist_snapshot.json` — the full AniList GraphQL responses, including original list-entry metadata and custom-list groups. Treat this as private data if your list contains private notes.
- The usual Trakt conversion outputs described below.

### Existing CSV and ZIP imports

First convert your AniList anime export:

```powershell
python -m anilist2trakt --anime path\to\anime.csv --output-dir out
```

The conversion creates:

- `id_mapping_template.csv` — AniList IDs and titles with blank external-ID columns.
- `conversion_report.json` — every source row, preserved source fields, decisions, match candidates, and warnings.
- `trakt_match_review.csv` — every unresolved entry, including ambiguous matches, missing catalog IDs, and AniList statuses that Trakt's importer cannot represent; candidate titles, years, IDs, confidence, and links are included when Trakt returns candidates.
- `trakt_history.csv` and `trakt_watchlist.csv` — valid-header CSV files; unresolved rows are deliberately excluded.

**Automatic matching (recommended first pass):** create a [Trakt API application](https://trakt.tv/oauth/applications) to obtain its public client ID, then set `TRAKT_CLIENT_ID` in your shell or pass `--trakt-client-id`. A **Client ID** identifies your Trakt API application. It is not your Trakt username, account ID, password, Client Secret, or OAuth access token. You only need the Client ID: this tool searches Trakt's public catalog and never signs in to or changes your Trakt account.

#### Get your Trakt Client ID

1. Sign in to [Trakt](https://trakt.tv/).
2. Open [Trakt API Applications](https://app.trakt.tv/settings/apps).
3. If prompted, connect and verify your GitHub account in the Trakt Developer panel.
4. Choose **New Application** and create an application (for example, name it `AniList2Trakt`). Complete the required fields and save it.
5. Open the application details and copy **Client ID**. Do not copy the Client Secret; this converter does not use it.

Trakt's [official Create an App guide](https://developer.trakt.tv/docs/create-an-app) explains the registration requirements.

Set the ID in PowerShell for the current terminal window:

```powershell
$env:TRAKT_CLIENT_ID = "PASTE_CLIENT_ID_HERE"
```

Then run matching with your AniList export or CSV input, for example:

```powershell
python -m anilist2trakt --anilist-username YOUR_ANILIST_USERNAME --match --output-dir out
```

Alternatively, pass it directly with `--trakt-client-id YOUR_CLIENT_ID`. The environment-variable method is preferable because it keeps the ID out of command history.

```powershell
python -m anilist2trakt --anime anime.csv --match --output-dir out
```

Matching searches Trakt's movie or show catalog based on AniList's `media_format`. It evaluates English, Romaji, native, and AniList synonym titles, uses token-order-tolerant similarity and release-year evidence, and only auto-accepts a high-confidence result with a sufficient margin over the next candidate. Search responses are persisted in `trakt_search_cache.json` (or `--trakt-cache`) after each successful search, so interrupted runs resume without repeating completed API calls. Existing `id_mapping_template.csv` IDs are automatically reused on subsequent runs; manually corrected mappings do not need to be passed again with `--mapping`. Candidate titles, years, IDs, confidence scores, and review status are written to `conversion_report.json` and, for unresolved results, `trakt_match_review.csv`. Similar/duplicate titles are left unresolved. Movie and show candidate payloads are parsed separately. The generated mapping template contains accepted IDs and can be edited to resolve the rest.

**Manual mapping:** fill at least one external ID column in `id_mapping_template.csv` for each unresolved anime. Accepted columns are `trakt_id`, `imdb_id`, `tmdb_id`, and `tvdb_id`. The output selects one identifier per item (preferring Trakt ID, then TMDB, IMDb, and TVDB). If multiple AniList entries resolve to the same media type and selected Trakt catalog ID, only one importer row is emitted; all source entries remain in the JSON report and the suppressed entries are marked `duplicate_merged`. If duplicate source ratings conflict, the merged importer row omits its rating rather than choosing arbitrarily. A completed-history row takes precedence over a watchlist row for the same Trakt item. Keep the `anilist_id` column unchanged. Then rerun:

```powershell
python -m anilist2trakt --anime anime.csv --mapping out\id_mapping_template.csv --output-dir out
```

You can use your own mapping CSV with the same columns. Each AniList ID must appear only once.

### Score conversion

Scores are omitted unless you explicitly identify their source scale. Supported scales are 5, 10, and 100:

```powershell
python -m anilist2trakt --anime anime.csv --mapping out\id_mapping_template.csv --score-scale 100 --output-dir out
```

Only mapped completed entries receive a rating in the history CSV. A rating is converted to Trakt's integer 1–10 scale. The converter does not fabricate a `rated_at` date.

## AniList API behaviour and limitations

- Public and unlisted lists can be fetched without authentication. Private lists require the account owner's OAuth access token. AniList does not support OAuth scopes; treat the token as a sensitive credential and do not share it.
- The exporter requests anime in 500-entry chunks, walks every returned status/custom-list group, deduplicates repeated appearances of the same list entry, and preserves advanced scores.
- AniList currently documents a temporary API limit of 30 requests per minute (normally 90). Requests are spaced conservatively, and HTTP 429 responses honour `Retry-After` with bounded retries.
- AniList currently documents that `MediaListCollection` returns at most the 11,000 most recently updated unique entries for the anime list. The raw snapshot records if the list still reports another chunk after that ceiling; the exporter does not claim to bypass it.
- The API export is read-only. AniList and Trakt credentials are never written into the JSON snapshot. Personal list scores are requested in the fixed `POINT_100` format, and the direct API workflow converts them automatically.

## Output semantics and limitations

- `trakt_history.csv`: completed anime entries with supplied external IDs. TV entries are emitted as `type=show`; AniList `MOVIE` entries are emitted as `type=movie`. A show-level entry may mark every episode watched. AniList progress is not episode-level watch history and is not translated into episode rows.
- `trakt_watchlist.csv`: planning entries with supplied external IDs.
- `conversion_report.json`: complete source data and decisions, including entries requiring IDs or manual review.
- `id_mapping_template.csv`: a convenient starting point for matching AniList items to Trakt's catalog.
- `trakt_match_review.csv`: unresolved Trakt candidates with IDs, years, confidence, and links.

Other important constraints:

- `CURRENT`, `PAUSED`, `DROPPED`, and `REPEATING` have no exact equivalent in this simple Trakt import workflow. They are retained in the review CSV with a reason instead of being silently omitted.
- AniList list start/completion dates are not necessarily actual watch timestamps. By default, the converter leaves `watched_at` and `watchlisted_at` blank. If you explicitly want to use AniList's list completion date as an approximation, pass `--use-anilist-completion-date`; the value is normalized to UTC ISO-8601. This is opt-in because list completion is not proof of the actual viewing time. AniList list-entry creation dates are not used as watchlist timestamps.
- Repeat counts, notes, and episode progress remain in the report.
- A title/year is included in the mapping template for human matching, but is not treated as an importer catalog ID.

Always inspect the generated CSVs before importing them at [Trakt's importer](https://trakt.tv/import). Importing is a separate manual action; this program never modifies your Trakt account.

## Tests

```powershell
python -m unittest discover -s tests -v
```

## License

MIT
