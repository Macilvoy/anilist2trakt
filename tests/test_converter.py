import csv
import json
import tempfile
import unittest
from unittest.mock import patch
import zipfile
from pathlib import Path

from anilist2trakt import _extract_export_zip, convert
from matching import TraktCatalogMatcher, _similarity


class ConverterTests(unittest.TestCase):
    def write_csv(self, folder: Path, name: str, rows: list[dict]) -> Path:
        path = folder / name
        fieldnames = list(dict.fromkeys(key for row in rows for key in row))
        with path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)
        return path

    def read_csv(self, path: Path):
        with path.open(encoding="utf-8-sig", newline="") as handle:
            return list(csv.DictReader(handle))

    def test_no_external_id_means_no_invalid_trakt_import_row(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            anime = self.write_csv(root, "anime.csv", [
                {"media_id": "1", "media_name": "Finished", "media_start_year": "2012",
                 "list_status": "COMPLETED"},
                {"media_id": "2", "media_name": "Upcoming", "media_start_year": "2025",
                 "list_status": "PLANNING"},
            ])
            out = root / "out"
            summary = convert(anime, out, None)
            self.assertEqual(summary["summary"]["history"], 0)
            self.assertEqual(summary["summary"]["watchlist"], 0)
            self.assertEqual(summary["summary"]["needs_id"], 2)
            self.assertEqual(len(self.read_csv(out / "trakt_history.csv")), 0)
            self.assertEqual(len(self.read_csv(out / "trakt_watchlist.csv")), 0)
            self.assertEqual(len(self.read_csv(out / "id_mapping_template.csv")), 2)

    def test_external_ids_enable_import_and_score_conversion(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            anime = self.write_csv(root, "anime.csv", [
                {"media_id": "1", "media_name": "Finished", "media_start_year": "2012",
                 "list_status": "COMPLETED", "list_score": "85"},
                {"media_id": "2", "media_name": "Upcoming", "media_start_year": "2025",
                 "list_status": "PLANNING"},
            ])
            mapping = self.write_csv(root, "mapping.csv", [
                {"anilist_id": "1", "imdb_id": "tt1234567"},
                {"anilist_id": "2", "tmdb_id": "12345"},
            ])
            out = root / "out"
            summary = convert(anime, out, 100, mapping)
            history = self.read_csv(out / "trakt_history.csv")
            watchlist = self.read_csv(out / "trakt_watchlist.csv")
            self.assertEqual(summary["summary"]["history"], 1)
            self.assertEqual(history[0]["imdb_id"], "tt1234567")
            self.assertEqual(history[0]["rating"], "9")
            self.assertEqual(watchlist[0]["tmdb_id"], "12345")
            self.assertEqual(watchlist[0]["type"], "show")

    def test_unrepresentable_anime_statuses_are_reported(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            anime = self.write_csv(root, "anime.csv", [
                {"media_id": "1", "media_name": "Currently Watching", "list_status": "CURRENT"},
                {"media_id": "2", "media_name": "Paused", "list_status": "PAUSED"},
            ])
            out = root / "out"
            convert(anime, out, None)
            report = json.loads((out / "conversion_report.json").read_text(encoding="utf-8"))
            self.assertEqual(report["summary"]["decisions"]["manual_review"], 2)
            self.assertEqual(report["summary"]["history"], 0)

    def test_duplicate_mapping_ids_are_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            anime = self.write_csv(root, "anime.csv", [
                {"media_id": "1", "media_name": "Finished", "list_status": "COMPLETED"},
            ])
            mapping = self.write_csv(root, "mapping.csv", [
                {"anilist_id": "1", "trakt_id": "10"},
                {"anilist_id": "1", "trakt_id": "11"},
            ])
            with self.assertRaisesRegex(ValueError, "duplicate AniList ID"):
                convert(anime, root / "out", None, mapping)


    def test_edited_mapping_template_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            anime = self.write_csv(root, "anime.csv", [
                {"media_id": "1", "media_name": "Finished", "list_status": "COMPLETED"},
            ])
            out = root / "out"
            convert(anime, out, None)
            template = out / "id_mapping_template.csv"
            rows = self.read_csv(template)
            rows[0]["imdb_id"] = "tt7654321"
            with template.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
                writer.writeheader()
                writer.writerows(rows)
            result = convert(anime, out, None, template)
            self.assertEqual(result["summary"]["history"], 1)
            self.assertEqual(self.read_csv(template)[0]["imdb_id"], "tt7654321")


    def test_automatic_matcher_uses_confident_external_catalog_id(self):
        class FakeMatcher:
            def match(self, title, year="", media_type="show", aliases=None):
                return {
                    "status": "matched",
                    "match": {"trakt_id": "9876", "imdb_id": "tt1234567", "tmdb_id": "123", "tvdb_id": "456"},
                    "candidates": [{"title": title, "year": year, "confidence": 1.0}],
                }

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            anime = self.write_csv(root, "anime.csv", [
                {"media_id": "99", "media_name": "Example Show", "media_start_year": "2020",
                 "list_status": "COMPLETED"},
            ])
            out = root / "out"
            result = convert(anime, out, None, matcher=FakeMatcher())
            history = self.read_csv(out / "trakt_history.csv")
            template = self.read_csv(out / "id_mapping_template.csv")
            report = json.loads((out / "conversion_report.json").read_text(encoding="utf-8"))
            self.assertEqual(result["summary"]["history"], 1)
            self.assertEqual(history[0]["trakt_id"], "9876")
            self.assertEqual(history[0]["imdb_id"], "")
            self.assertEqual(history[0]["tmdb_id"], "")
            self.assertEqual(template[0]["trakt_id"], "9876")
            self.assertEqual(report["entries"][0]["match_status"], "matched")
            self.assertEqual(report["entries"][0]["match_candidates"][0]["confidence"], 1.0)

    def test_matcher_refuses_ambiguous_results(self):
        matcher = TraktCatalogMatcher.__new__(TraktCatalogMatcher)
        matcher.threshold = 0.94
        matcher.margin = 0.10
        matcher._search = lambda title, media_type="show": [
            {"type": "show", "show": {"title": "Fullmetal Alchemist", "year": 2003,
             "ids": {"trakt": 1, "imdb": "tt0421357"}}},
            {"type": "show", "show": {"title": "Fullmetal Alchemist", "year": 2003,
             "ids": {"trakt": 2, "imdb": "tt1355642"}}},
        ]
        result = matcher.match_show("Fullmetal Alchemist")
        self.assertEqual(result["status"], "ambiguous")
        self.assertEqual(len(result["candidates"]), 2)


    def test_unicode_titles_are_comparable(self):
        self.assertEqual(_similarity("進撃の巨人", "進撃の巨人"), 1.0)


    def test_anilist_movie_format_exports_as_trakt_movie(self):
        class FakeMatcher:
            def match(self, title, year="", media_type="show", aliases=None):
                self.media_type = media_type
                return {
                    "status": "matched",
                    "match": {"trakt_id": "444", "imdb_id": "", "tmdb_id": "555", "tvdb_id": ""},
                    "candidates": [{"title": title, "year": year, "confidence": 1.0}],
                }

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            anime = self.write_csv(root, "anime.csv", [
                {"media_id": "7", "media_name": "Anime Film", "media_format": "MOVIE",
                 "media_start_year": "2022", "list_status": "COMPLETED"},
            ])
            out = root / "out"
            fake = FakeMatcher()
            convert(anime, out, None, matcher=fake)
            history = self.read_csv(out / "trakt_history.csv")
            self.assertEqual(fake.media_type, "movie")
            self.assertEqual(history[0]["type"], "movie")


    def test_ambiguous_matches_are_written_to_review_csv(self):
        class FakeMatcher:
            def match(self, title, year="", media_type="show", aliases=None):
                return {
                    "status": "ambiguous",
                    "candidates": [
                        {"title": "Candidate A", "year": "2001", "trakt_id": "1", "confidence": 0.96,
                         "trakt_url": "https://trakt.tv/shows/candidate-a"},
                        {"title": "Candidate B", "year": "2002", "trakt_id": "2", "confidence": 0.95,
                         "trakt_url": "https://trakt.tv/shows/candidate-b"},
                    ],
                }

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            anime = self.write_csv(root, "anime.csv", [
                {"media_id": "8", "media_name": "Ambiguous", "list_status": "COMPLETED"},
            ])
            out = root / "out"
            result = convert(anime, out, None, matcher=FakeMatcher())
            review = self.read_csv(out / "trakt_match_review.csv")
            self.assertEqual(result["summary"]["ambiguous_matches"], 1)
            self.assertEqual(len(review), 2)
            self.assertEqual(review[0]["trakt_id"], "1")
            self.assertEqual(result["summary"]["history"], 0)


    def test_anilist_export_zip_is_read_without_extracting_untrusted_paths(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archive = root / "anilist-export.zip"
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("export/animeList.csv",
                    "media_id,media_name,media_format,list_status\n"
                    "11,Zip Anime,TV,COMPLETED\n")
                bundle.writestr("../../outside.txt", "must not be extracted")
            destination = root / "safe-temp"
            destination.mkdir()
            anime = _extract_export_zip(archive, destination)
            self.assertIsNotNone(anime)
            self.assertTrue(anime.is_file())
            self.assertFalse((root / "outside.txt").exists())
            out = root / "out"
            result = convert(anime, out, None)
            self.assertEqual(result["summary"]["total"], 1, result)
            self.assertEqual(result["summary"]["needs_id"], 1, result["entries"])


    def test_matcher_does_not_auto_accept_same_title_with_wrong_year(self):
        matcher = TraktCatalogMatcher.__new__(TraktCatalogMatcher)
        matcher.threshold = 0.94
        matcher.margin = 0.10
        matcher._search = lambda title, media_type="show": [
            {"type": "show", "show": {"title": "Fruits Basket", "year": 2001,
             "ids": {"trakt": 11, "imdb": "tt0306997"}}},
        ]
        result = matcher.match_show("Fruits Basket", "2019")
        self.assertEqual(result["status"], "ambiguous")
        self.assertLess(result["candidates"][0]["confidence"], 0.94)


    def test_catalog_search_uses_exact_first_then_broader_fallback(self):
        class Response:
            def __init__(self, payload):
                self.payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps(self.payload).encode("utf-8")

        matcher = TraktCatalogMatcher(client_id="test-client", pause_seconds=0)
        exact_result = [{"type": "show", "show": {"title": "Exact Title", "year": 2020,
            "ids": {"trakt": 12}}}]
        with patch("matching.urlopen", side_effect=[Response([]), Response(exact_result)]) as mocked:
            result = matcher._search("Exact Title", "show")
            self.assertEqual(result, exact_result)
            self.assertIn("/search/show/exact?", mocked.call_args_list[0].args[0].full_url)
            self.assertIn("/search/show?", mocked.call_args_list[1].args[0].full_url)
            self.assertEqual(matcher._search("Exact Title", "show"), exact_result)
            self.assertEqual(mocked.call_count, 2)


    def test_progress_callback_reports_matching_and_conversion_stages(self):
        class FakeMatcher:
            def match(self, title, year="", media_type="show", aliases=None):
                return {
                    "status": "not_found",
                    "candidates": [],
                }

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            anime = self.write_csv(root, "anime.csv", [
                {"media_id": "1", "media_name": "First Anime", "list_status": "COMPLETED"},
                {"media_id": "2", "media_name": "Second Anime", "list_status": "PLANNING"},
                {"media_id": "3", "media_name": "Currently Watching", "list_status": "CURRENT"},
            ])
            messages = []
            result = convert(
                anime, root / "out", None, matcher=FakeMatcher(),
                progress_callback=messages.append,
            )

            self.assertTrue(any("2 eligible anime" in message for message in messages))
            self.assertTrue(any("Trakt matching [1/2]: First Anime" in message for message in messages))
            self.assertTrue(any("Trakt matching [2/2]: Second Anime" in message for message in messages))
            self.assertTrue(any("0 matched, 0 ambiguous, 1 not found" in message for message in messages))
            self.assertTrue(any("Conversion stage:" in message for message in messages))
            self.assertTrue(any("Output stage:" in message for message in messages))
            self.assertTrue(any("Conversion complete:" in message for message in messages))
            self.assertEqual(result["summary"]["not_found"], 2)


    def test_review_csv_uses_actual_candidate_title_and_year_keys(self):
        class FakeMatcher:
            def match(self, title, year="", media_type="show", aliases=None):
                return {"status": "ambiguous", "candidates": [
                    {"title": "Candidate Show", "year": "2019", "trakt_id": "55",
                     "confidence": 0.97, "trakt_url": "https://trakt.tv/shows/candidate-show"}
                ]}
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            anime = self.write_csv(root, "anime.csv", [
                {"media_id": "1", "media_name": "Source Show", "media_start_year": "2020",
                 "list_status": "COMPLETED"},
            ])
            out = root / "out"
            convert(anime, out, None, matcher=FakeMatcher())
            row = self.read_csv(out / "trakt_match_review.csv")[0]
            self.assertEqual(row["candidate_title"], "Candidate Show")
            self.assertEqual(row["candidate_year"], "2019")
            self.assertEqual(row["trakt_id"], "55")

    def test_duplicate_trakt_rows_are_suppressed_and_reported(self):
        class FakeMatcher:
            def match(self, title, year="", media_type="show", aliases=None):
                return {"status": "matched", "match": {"trakt_id": "77"},
                        "candidates": [{"title": "Same Trakt Show", "year": "2020", "trakt_id": "77",
                                        "confidence": 1.0}]}
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            anime = self.write_csv(root, "anime.csv", [
                {"media_id": "1", "media_name": "Original", "list_status": "COMPLETED"},
                {"media_id": "2", "media_name": "Season entry", "list_status": "COMPLETED"},
            ])
            out = root / "out"
            result = convert(anime, out, None, matcher=FakeMatcher())
            history = self.read_csv(out / "trakt_history.csv")
            self.assertEqual(len(history), 1)
            self.assertEqual(result["summary"]["decisions"]["duplicate_merged"], 1)

    def test_anilist_completion_date_is_opt_in_and_iso_formatted(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            anime = self.write_csv(root, "anime.csv", [
                {"media_id": "1", "media_name": "Finished", "list_status": "COMPLETED",
                 "list_completed_at": "2024-05-06"},
            ])
            mapping = self.write_csv(root, "mapping.csv", [{"anilist_id": "1", "trakt_id": "10"}])
            default_out = root / "default"
            convert(anime, default_out, None, mapping)
            self.assertEqual(self.read_csv(default_out / "trakt_history.csv")[0]["watched_at"], "")
            opted_out_report = json.loads((default_out / "conversion_report.json").read_text())
            self.assertTrue(any("not imported as watched_at" in warning
                                for warning in opted_out_report["entries"][0]["warnings"]))
            opted_in_out = root / "opted-in"
            convert(anime, opted_in_out, None, mapping, use_anilist_completion_date=True)
            self.assertEqual(self.read_csv(opted_in_out / "trakt_history.csv")[0]["watched_at"],
                             "2024-05-06T00:00:00Z")

    def test_movie_candidates_are_read_from_movie_payload(self):
        matcher = TraktCatalogMatcher.__new__(TraktCatalogMatcher)
        matcher.threshold = 0.94
        matcher.margin = 0.10
        matcher._search = lambda title, media_type="movie": [
            {"type": "movie", "movie": {"title": "Example Film", "year": 2020,
             "ids": {"trakt": 12}}}
        ]
        result = matcher.match("Example Film", "2020", "movie")
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["match"]["trakt_id"], "12")


    def test_matcher_queries_anilist_alias_when_primary_title_is_ambiguous(self):
        matcher = TraktCatalogMatcher(client_id="test-client", pause_seconds=0)
        calls = []
        def fake_search(title, media_type="show"):
            calls.append(title)
            if title == "English Name":
                return [{"type": "show", "show": {"title": "Wrong Candidate", "year": 2020,
                        "ids": {"trakt": 1}}}]
            return [{"type": "show", "show": {"title": "Japanese Official Name", "year": 2020,
                    "ids": {"trakt": 2}}}]
        matcher._search = fake_search
        result = matcher.match("English Name", "2020", "show", aliases=["Japanese Official Name"])
        self.assertEqual(calls, ["English Name", "Japanese Official Name"])
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["match"]["trakt_id"], "2")

    def test_search_cache_persists_and_is_reused(self):
        with tempfile.TemporaryDirectory() as temp:
            cache_path = Path(temp) / "trakt_search_cache.json"
            first = TraktCatalogMatcher(client_id="test-client", pause_seconds=0, cache_path=cache_path)
            expected = [{"type": "show", "show": {"title": "Cached", "ids": {"trakt": 5}}}]
            calls = []
            first._request_search = lambda title, media_type, exact: calls.append(title) or expected
            self.assertEqual(first._search("Cached"), expected)
            self.assertTrue(cache_path.is_file())
            second = TraktCatalogMatcher(client_id="test-client", pause_seconds=0, cache_path=cache_path)
            second._request_search = lambda *args: self.fail("persistent cache should prevent another HTTP request")
            self.assertEqual(second._search("Cached"), expected)

    def test_existing_mapping_template_is_reused_without_explicit_mapping(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            anime = self.write_csv(root, "anime.csv", [
                {"media_id": "1", "media_name": "Mapped", "list_status": "COMPLETED"},
            ])
            out = root / "out"
            out.mkdir()
            template = out / "id_mapping_template.csv"
            with template.open("w", newline="", encoding="utf-8") as stream:
                writer = csv.writer(stream)
                writer.writerow(["anilist_id", "trakt_id", "imdb_id", "tmdb_id", "tvdb_id", "title", "year"])
                writer.writerow(["1", "12345", "", "", "", "Mapped", "2020"])
            class NeverMatcher:
                def match(self, *args, **kwargs):
                    self.fail("saved mapping should skip Trakt matching")
            result = convert(anime, out, None, matcher=NeverMatcher())
            self.assertEqual(result["summary"]["history"], 1)
            self.assertEqual(self.read_csv(out / "trakt_history.csv")[0]["trakt_id"], "12345")


    def test_review_csv_includes_unmapped_and_non_importable_statuses(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            anime = self.write_csv(root, "anime.csv", [
                {"media_id": "1", "media_name": "Needs catalog ID", "list_status": "COMPLETED"},
                {"media_id": "2", "media_name": "Currently watching", "list_status": "CURRENT"},
            ])
            out = root / "out"
            convert(anime, out, None)
            rows = self.read_csv(out / "trakt_match_review.csv")
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["decision"], "needs_id")
            self.assertIn("external catalog ID", rows[0]["reason"])
            self.assertEqual(rows[1]["decision"], "manual_review")
            self.assertIn("CURRENT", rows[1]["reason"])


if __name__ == "__main__":
    unittest.main()
