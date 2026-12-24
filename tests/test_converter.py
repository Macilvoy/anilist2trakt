import csv
import json
import tempfile
import unittest
from pathlib import Path

from anilist2trakt import convert


class ConverterTests(unittest.TestCase):
    def write_csv(self, folder: Path, name: str, rows: list[dict]) -> Path:
        path = folder / name
        with path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
        return path

    def test_completed_and_planning_are_split_for_trakt(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            anime = self.write_csv(root, "anime.csv", [
                {"media_id": "1", "media_name": "Finished", "media_start_year": "2012",
                 "list_status": "COMPLETED", "list_score": "85"},
                {"media_id": "2", "media_name": "Upcoming", "media_start_year": "2025",
                 "list_status": "PLANNING", "list_score": "0"},
            ])
            out = root / "out"
            summary = convert(anime, None, out, 100)
            with (out / "trakt_history.csv").open(encoding="utf-8-sig", newline="") as handle:
                history = list(csv.DictReader(handle))
            with (out / "trakt_watchlist.csv").open(encoding="utf-8-sig", newline="") as handle:
                watchlist = list(csv.DictReader(handle))
            self.assertEqual(summary["summary"]["history"], 1)
            self.assertEqual(history[0]["title"], "Finished")
            self.assertEqual(history[0]["rating"], "9")
            self.assertEqual(watchlist[0]["title"], "Upcoming")
            self.assertEqual(watchlist[0]["type"], "show")

    def test_unrepresentable_statuses_and_manga_are_reported(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            anime = self.write_csv(root, "anime.csv", [
                {"media_name": "Currently Watching", "list_status": "CURRENT"},
                {"media_name": "Paused", "list_status": "PAUSED"},
            ])
            manga = self.write_csv(root, "manga.csv", [
                {"media_name": "A Manga", "list_status": "COMPLETED"},
            ])
            out = root / "out"
            convert(anime, manga, out, None)
            report = json.loads((out / "conversion_report.json").read_text(encoding="utf-8"))
            self.assertEqual(report["summary"]["decisions"]["manual_review"], 3)
            self.assertEqual(report["summary"]["history"], 0)
            self.assertEqual(report["summary"]["watchlist"], 0)

    def test_scores_are_not_guessed_without_scale(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            anime = self.write_csv(root, "anime.csv", [
                {"media_name": "Rated", "list_status": "COMPLETED", "list_score": "8"},
            ])
            out = root / "out"
            convert(anime, None, out, None)
            with (out / "trakt_history.csv").open(encoding="utf-8-sig", newline="") as handle:
                row = next(csv.DictReader(handle))
            self.assertEqual(row["rating"], "")
            report = json.loads((out / "conversion_report.json").read_text(encoding="utf-8"))
            self.assertTrue(report["entries"][0]["warnings"])


if __name__ == "__main__":
    unittest.main()
