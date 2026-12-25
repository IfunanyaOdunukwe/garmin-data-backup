import tempfile
import unittest
from pathlib import Path
from unittest import mock

import requests
from garmin_personal_api import HttpError

from garmin_data_handler import sync


def http(status):
    return HttpError(status_code=status, method="GET", url="https://garmin.test/x", response_text="")


class ApiTest(unittest.TestCase):
    """Api with a fake Garmin client: ``answer(path)`` returns the response or raises."""

    def setUp(self):
        self.paths = []
        self.auth, self.client = mock.Mock(), mock.Mock()
        self.client.get.side_effect = lambda path, params=None: (self.paths.append(path), self.answer(path))[1]
        self.sleep = mock.Mock()
        for owner, name, new in ((sync, "PersonalApiAuthenticator", mock.Mock(return_value=self.auth)),
                                 (sync, "GarminPersonalApiClient", mock.Mock(return_value=self.client)),
                                 (sync.time, "sleep", self.sleep)):
            p = mock.patch.object(owner, name, new)
            p.start()
            self.addCleanup(p.stop)

    def waited(self):
        return sum(c.args[0] for c in self.sleep.call_args_list)

    def raising(self, error):
        def answer(path):
            raise error
        return answer

    def api(self):
        return sync.Api(Path(tempfile.gettempdir()), "key")

    def test_lasting_rate_limit_stops_the_run(self):
        self.answer = self.raising(http(429))
        with self.assertRaisesRegex(sync.StopRun, "HTTP 429"):
            self.api().get("/a/1")
        self.assertEqual(len(self.paths), 6)

    def test_outage_stops_the_run_after_three_failures(self):
        self.answer = self.raising(http(503))
        api = self.api()
        for _ in range(2):
            with self.assertRaises(HttpError):
                api.get("/a/1")
        with self.assertRaisesRegex(sync.StopRun, "not available"):
            api.get("/a/1")
        self.assertLess(self.waited(), 120)

    def test_one_broken_service_does_not_stop_or_slow_down_the_run(self):
        def answer(path):
            if path.startswith("/broken/"):
                raise http(500)
            return "data"
        self.answer = answer
        api = self.api()
        for _ in range(50):
            with self.assertRaises(HttpError):
                api.get("/broken/1")
            self.assertEqual(api.get("/works/1"), "data")
        self.assertEqual(self.waited(), 90)

    def test_answer_that_is_not_json_is_not_retried(self):
        self.answer = self.raising(requests.JSONDecodeError("Expecting value", "<html>", 0))
        with self.assertRaises(requests.JSONDecodeError):
            self.api().get("/a/1")
        self.sleep.assert_not_called()

    def test_token_request_is_retried_and_only_a_refusal_blames_the_key(self):
        token = mock.Mock(access_token="t")
        self.auth.obtain_token.side_effect = [http(503), requests.ConnectionError(), token]
        self.api()
        self.auth.obtain_token.side_effect = http(503)
        with self.assertRaises(sync.StopRun) as e:
            self.api()
        self.assertNotIsInstance(e.exception, sync.AuthError)
        self.auth.obtain_token.side_effect = http(401)
        with self.assertRaisesRegex(sync.AuthError, "API key rejected"):
            self.api()

    def test_key_revoked_during_a_run_stops_it(self):
        self.answer = self.raising(http(401))
        api = self.api()
        self.auth.obtain_token.side_effect = http(401)
        with self.assertRaisesRegex(sync.AuthError, "API key rejected"):
            api.get("/a/1")
        self.assertEqual(len(self.paths), 1)


if __name__ == "__main__":
    unittest.main()
