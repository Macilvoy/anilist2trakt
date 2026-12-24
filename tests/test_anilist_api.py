import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from anilist_api import AniListClient, AniListExportError, CSV_FIELDS
from anilist2trakt import main


def collection_entry(entry_id, media_id, title, status="COMPLETED", fmt="TV"):
    return {
        "id": entry_id,
        "status": status,
        "score": 8,
        "progress": 12,
        "progressVolumes": 0,
        "repeat": 1,
        "priority": 0,
        "advancedScores": [8.5, 9.0],
        "private": False,
        "notes": "local note",
        "hiddenFromStatusLists": False,
        "customLists": ["Favorites"],
        "startedAt": {"year": 2020, "month": 1, "day": 2},
        "completedAt": {"year": 2021, "month": 3, "day": 4},
        "updatedAt": 1700000000,
        "createdAt": 1600000000,
        "media": {
            "id": media_id,
            "title": {"romaji": title, "english": title + " English", "native": "原題"},
            "format": fmt,
            "status": "FINISHED",
            "episodes": 12,
            "chapters": None,
            "volumes": None,
            "startDate": {"year": 2020, "month": 1, "day": 1},
            "endDate": {"year": 2021, "month": 1, "day": 1},
            "season": "WINTER",
            "seasonYear": 2020,
            "countryOfOrigin": "JP",
            "source": "MANGA",
            "siteUrl": "https://anilist.co/anime/123",\n            "synonyms": ["Alternate Example", "別題"],
        },
    }


class Response:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return json.dumps(self.payload).encode("utf-8")


def read_csv_rows(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


class AniListExporterTests(unittest.TestCase):
    def test_exports_anime_and_preserves_custom_list_metadata(self):
        anime_entry = collection_entry(1, 123, "Example")
        duplicate = collection_entry(1, 123, "Example")
        custom_only = collection_entry(2, 456, "Custom Only", "PLANNING")
        responses = [
            {"data": {"MediaListCollection": {"hasNextChunk": False, "lists": [
                {"name": "Completed", "isCustomList": False, "isSplitCompletedList": False,
                 "entries": [anime_entry]},
                {"name": "Favorites", "isCustomList": True, "isSplitCompletedList": False,
                 "entries": [duplicate, custom_only]},
            ]}}},
        ]
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "out"
            out.mkdir(parents=True)
            (out / "anilist_manga.csv").write_text("legacy manga data", encoding="utf-8")
            with patch("anilist_api.urlopen", side_effect=[Response(x) for x in responses]) as mocked, \
                 patch("anilist_api.time.sleep"):
                result = AniListClient().export("sample_user", out)

            self.assertEqual(result["anime_entries"], 2)
            self.assertFalse((out / "anilist_manga.csv").exists())
            self.assertEqual(mocked.call_count, 1)
            self.assertIn("MediaListCollection", mocked.call_args_list[0].args[0].data.decode())
            self.assertIn("score(format: POINT_100)", mocked.call_args_list[0].args[0].data.decode())
            anime_rows = read_csv_rows(out / "anilist_anime.csv")
            self.assertEqual(len(anime_rows), 2)
            self.assertEqual(anime_rows[0]["media_id"], "123")
            self.assertEqual(anime_rows[0]["list_entry_id"], "1")
            self.assertEqual(anime_rows[0]["media_start_date"], "2020-01-01")
            self.assertEqual(anime_rows[0]["list_score"], "8")
            self.assertEqual(anime_rows[0]["list_progress_volumes"], "0")
            self.assertEqual(anime_rows[0]["list_priority"], "0")
            self.assertEqual(anime_rows[0]["list_private"], "False")
            self.assertEqual(anime_rows[0]["list_hidden_from_status_lists"], "False")
            self.assertEqual(json.loads(anime_rows[0]["list_advanced_scores"]), [8.5, 9.0])
            self.assertEqual(anime_rows[0]["media_name_english"], "Example English")
            self.assertEqual(json.loads(anime_rows[0]["media_synonyms"]), ["Alternate Example", "別題"])\n            self.assertEqual(anime_rows[0]["list_started_at"], "2020-01-02")
            self.assertEqual(json.loads(anime_rows[0]["list_names"]), ["Completed", "Favorites"])
            self.assertEqual(json.loads(anime_rows[1]["list_names"]), ["Favorites"])
            self.assertEqual(set(anime_rows[0]), set(CSV_FIELDS))
            snapshot = json.loads((out / "anilist_snapshot.json").read_text(encoding="utf-8"))
            self.assertEqual(snapshot["username"], "sample_user")
            self.assertIn("responses", snapshot)
            self.assertEqual(snapshot["unique_entries"]["anime"], 2)

    def test_fetches_all_chunks_and_merges_custom_lists(self):
        first = {"data": {"MediaListCollection": {"hasNextChunk": True, "lists": [
            {"name": "Completed", "isCustomList": False, "isSplitCompletedList": False,
             "entries": [collection_entry(1, 123, "First")]},
        ]}}}
        second = {"data": {"MediaListCollection": {"hasNextChunk": False, "lists": [
            {"name": "Favorites", "isCustomList": True, "isSplitCompletedList": False,
             "entries": [collection_entry(1, 123, "First"), collection_entry(2, 456, "Second")]},
        ]}}}
        with tempfile.TemporaryDirectory() as temp:
            with patch("anilist_api.urlopen", side_effect=[Response(first), Response(second)]) as mocked:
                with patch("anilist_api.time.sleep"):
                    result = AniListClient().export("chunked_user", Path(temp))
            self.assertEqual(result["anime_entries"], 2)
            self.assertEqual(mocked.call_count, 2)
            first_vars = json.loads(mocked.call_args_list[0].args[0].data)["variables"]
            second_vars = json.loads(mocked.call_args_list[1].args[0].data)["variables"]
            self.assertEqual(first_vars["chunk"], 1)
            self.assertEqual(second_vars["chunk"], 2)
            self.assertEqual(first_vars["perChunk"], 500)
            rows = read_csv_rows(Path(temp) / "anilist_anime.csv")
            self.assertEqual(len(rows), 2)
            self.assertEqual(json.loads(rows[0]["list_names"]), ["Completed", "Favorites"])
            snapshot = json.loads((Path(temp) / "anilist_snapshot.json").read_text(encoding="utf-8"))
            self.assertEqual(len(snapshot["responses"]["anime"]), 2)
            self.assertEqual(snapshot["truncated_types"], [])

    def test_private_access_token_is_sent_as_bearer_header(self):
        payload = {"data": {"MediaListCollection": {"lists": []}}}
        with tempfile.TemporaryDirectory() as temp:
            with patch("anilist_api.urlopen", side_effect=[Response(payload), Response(payload)]) as mocked, \
                 patch("anilist_api.time.sleep"):
                AniListClient(access_token="secret-token").export("private_user", Path(temp))
            self.assertEqual(mocked.call_args_list[0].args[0].get_header("Authorization"), "Bearer secret-token")

    def test_missing_or_inaccessible_user_list_is_reported(self):
        with tempfile.TemporaryDirectory() as temp:
            with patch("anilist_api.urlopen", return_value=Response({"data": {"MediaListCollection": None}})), \
                 patch("anilist_api.time.sleep"):
                with self.assertRaisesRegex(AniListExportError, "username"):
                    AniListClient().export("not_a_user", Path(temp))

    def test_graphql_errors_are_not_silently_ignored(self):
        with tempfile.TemporaryDirectory() as temp:
            payload = {"errors": [{"message": "Invalid query", "status": 400}], "data": None}
            with patch("anilist_api.urlopen", return_value=Response(payload)), \
                 patch("anilist_api.time.sleep"):
                with self.assertRaisesRegex(AniListExportError, "GraphQL error"):
                    AniListClient().export("sample_user", Path(temp))

    def test_cli_runs_direct_export_through_existing_conversion_pipeline(self):
        class FakeAniListClient:
            def __init__(self, access_token=None):
                self.access_token = access_token
            def export(self, username, output_dir, progress_callback=None):
                output_dir.mkdir(parents=True, exist_ok=True)
                anime = output_dir / "anilist_anime.csv"
                anime.write_text("media_id,media_name_english,media_format,list_status,list_score\n1,Example,TV,COMPLETED,85\n", encoding="utf-8")
                return {"username": username, "anime_entries": 1,
                        "anime_csv": str(anime), "snapshot": str(output_dir / "anilist_snapshot.json")}
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "out"
            with patch("anilist2trakt.AniListClient", FakeAniListClient):
                result = main(["--anilist-username", "sample_user", "--output-dir", str(out)])
            self.assertEqual(result, 0)
            self.assertTrue((out / "trakt_history.csv").is_file())
            self.assertTrue((out / "anilist_anime.csv").is_file())
            report = json.loads((out / "conversion_report.json").read_text(encoding="utf-8"))
            self.assertEqual(report["anilist_export"]["username"], "sample_user")
            self.assertEqual(report["score_scale"], 100)

    def test_request_timeout_and_retry_configuration_from_environment(self):
        with patch.dict("os.environ", {"ANILIST_REQUEST_TIMEOUT_SECONDS": "12.5", "ANILIST_MAX_RETRIES": "2"}):
            client = AniListClient()
        self.assertEqual(client.timeout, 12.5)
        self.assertEqual(client.max_retries, 2)

    def test_invalid_retry_configuration_is_rejected(self):
        with patch.dict("os.environ", {"ANILIST_MAX_RETRIES": "11"}):
            with self.assertRaisesRegex(AniListExportError, "between 0 and 10"):
                AniListClient()

    def test_connection_retry_reports_wait_and_then_succeeds(self):
        payload = {"data": {"MediaListCollection": {"hasNextChunk": False, "lists": []}}}
        messages = []
        with tempfile.TemporaryDirectory() as temp:
            with patch("anilist_api.urlopen", side_effect=[TimeoutError("timed out"), Response(payload)]), patch("anilist_api.time.sleep"):
                AniListClient(max_retries=1).export("retry_user", Path(temp), messages.append)
        self.assertTrue(any("timed out" in message and "retry 1/1 in 1s" in message for message in messages))
        self.assertTrue(any("Received AniList anime chunk 1" in message for message in messages))
    def test_empty_username_is_rejected_before_network_access(self):
        with tempfile.TemporaryDirectory() as temp:
            with patch("anilist_api.urlopen") as mocked:
                with self.assertRaisesRegex(AniListExportError, "cannot be empty"):
                    AniListClient().export("  ", Path(temp))
                mocked.assert_not_called()


if __name__ == "__main__":
    unittest.main()
