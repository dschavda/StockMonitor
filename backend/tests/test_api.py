import json
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

from backend.api import main


class ScanResultsApiTests(unittest.TestCase):
    def setUp(self):
        main._SCAN_CACHE.clear()

    def test_reads_saved_scan_results(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "watchlist.json"
            path.write_text(json.dumps({"hits": [{"symbol": "RELIANCE"}]}), encoding="utf-8")
            with patch.object(main, "RESULTS_DIR", Path(directory)):
                result = main.get_scan_results("scanner")
        self.assertEqual(result["hits"][0]["symbol"], "RELIANCE")

    def test_missing_results_return_a_command_to_generate_them(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(main, "RESULTS_DIR", Path(directory)):
                with self.assertRaises(HTTPException) as raised:
                    main.get_scan_results("daystocks")
        self.assertEqual(raised.exception.status_code, 404)
        self.assertIn("day_stocks.py", raised.exception.detail)

    def test_unknown_scanner_is_rejected(self):
        with self.assertRaises(HTTPException) as raised:
            main.get_scan_results("../watchlist")
        self.assertEqual(raised.exception.status_code, 404)

    def test_old_short_scan_results_are_not_served_as_current(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "swingshorts.json"
            path.write_text(json.dumps({"hits": []}), encoding="utf-8")
            with patch.object(main, "RESULTS_DIR", Path(directory)):
                with self.assertRaises(HTTPException) as raised:
                    main.get_scan_results("swingshorts")
        self.assertEqual(raised.exception.status_code, 409)
        self.assertIn("old universe", raised.exception.detail)

    def test_github_results_are_used_before_local_results(self):
        remote = {"hits": [{"symbol": "REMOTE"}]}
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "watchlist.json").write_text(
                json.dumps({"hits": [{"symbol": "LOCAL"}]}),
                encoding="utf-8",
            )
            with patch.dict("os.environ", {"RESULTS_BASE_URL": "https://raw.githubusercontent.com/acme/repo/main/results"}):
                with patch.object(main, "_fetch_github_document", return_value=remote):
                    with patch.object(main, "RESULTS_DIR", Path(directory)):
                        result = main.get_scan_results("scanner")
        self.assertEqual(result["hits"][0]["symbol"], "REMOTE")

    def test_github_token_is_sent_as_server_authorization_header(self):
        response = BytesIO(json.dumps({"hits": [{"symbol": "PRIVATE"}]}).encode("utf-8"))
        response.status = 200
        response.headers = {}

        class ResponseContext:
            def __enter__(self):
                return response

            def __exit__(self, exc_type, exc_value, traceback):
                response.close()

        with patch.dict(
            "os.environ",
            {
                "RESULTS_BASE_URL": "https://raw.githubusercontent.com/acme/private/main/results",
                "GITHUB_TOKEN": "secret-token",
                "SCANNER_CACHE_SECONDS": "60",
            },
        ):
            with patch("urllib.request.urlopen", return_value=ResponseContext()) as urlopen:
                result = main._fetch_github_document("watchlist.json")

        self.assertEqual(result["hits"][0]["symbol"], "PRIVATE")
        request = urlopen.call_args.args[0]
        self.assertIn("secret-token", request.get_header("Authorization"))

    def test_github_document_cache_prevents_repeated_requests(self):
        response = BytesIO(json.dumps({"hits": [{"symbol": "CACHED"}]}).encode("utf-8"))
        response.status = 200
        response.headers = {}

        class ResponseContext:
            def __enter__(self):
                return response

            def __exit__(self, exc_type, exc_value, traceback):
                response.close()

        with patch.dict(
            "os.environ",
            {
                "RESULTS_BASE_URL": "https://raw.githubusercontent.com/acme/repo/main/results",
                "SCANNER_CACHE_SECONDS": "60",
            },
        ):
            with patch("urllib.request.urlopen", return_value=ResponseContext()) as urlopen:
                first = main._fetch_github_document("watchlist.json")
                second = main._fetch_github_document("watchlist.json")

        self.assertEqual(first, second)
        self.assertEqual(urlopen.call_count, 1)


if __name__ == "__main__":
    unittest.main()
