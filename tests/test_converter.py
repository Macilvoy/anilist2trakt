import csv
import json
import tempfile
import unittest
from pathlib import Path

from anilist2trakt import convert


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
            summary = convert(anime, None, out, None)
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
            summary = convert(anime, None, out, 100, mapping)
            history = self.read_csv(out / "trakt_history.csv")
            watchlist = self.read_csv(out / "trakt_watchlist.csv")
            self.assertEqual(summary["summary"]["history"], 1)
            self.assertEqual(history[0]["imdb_id"], "tt1234567")
            self.assertEqual(history[0]["rating"], "9")
            self.assertEqual(watchlist[0]["tmdb_id"], "12345")
            self.assertEqual(watchlist[0]["type"], "show")

    def test_unrepresentable_statuses_and_manga_are_reported(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            anime = self.write_csv(root, "anime.csv", [
                {"media_id": "1", "media_name": "Currently Watching", "list_status": "CURRENT"},
                {"media_id": "2", "media_name": "Paused", "list_status": "PAUSED"},
            ])
            manga = self.write_csv(root, "manga.csv", [
                {"media_id": "3", "media_name": "A Manga", "list_status": "COMPLETED"},
            ])
            out = root / "out"
            convert(anime, manga, out, None)
            report = json.loads((out / "conversion_report.json").read_text(encoding="utf-8"))
            self.assertEqual(report["summary"]["decisions"]["manual_review"], 3)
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
                convert(anime, None, root / "out", None, mapping)


    def test_edited_mapping_template_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            anime = self.write_csv(root, "anime.csv", [
                {"media_id": "1", "media_name": "Finished", "list_status": "COMPLETED"},
            ])
            out = root / "out"
            convert(anime, None, out, None)
            template = out / "id_mapping_template.csv"
            rows = self.read_csv(template)
            rows[0]["imdb_id"] = "tt7654321"
            with template.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
                writer.writeheader()
                writer.writerows(rows)
            result = convert(anime, None, out, None, template)
            self.assertEqual(result["summary"]["history"], 1)
            self.assertEqual(self.read_csv(template)[0]["imdb_id"], "tt7654321")


if __name__ == "__main__":
    unittest.main()
