"""Unit tests: python3 -m unittest -v. No network, no gh, no notifications."""
import io
import unittest
import urllib.error
from contextlib import redirect_stdout
from unittest import mock

import uptime_probe as up

TARGETS = [{"label": "alpha", "url": "https://alpha.invalid/"},
           {"label": "beta", "url": "https://beta.invalid/"}]


def http_error(code):
    return urllib.error.HTTPError("https://x.invalid/", code, "err", {}, None)


def response(code):
    return mock.Mock(status=code)


class ProbeOnce(unittest.TestCase):
    def check(self, outcome, expected):
        with mock.patch("urllib.request.urlopen", side_effect=[outcome]):
            self.assertIs(up.probe_once("https://x.invalid/")[0], expected)

    def test_2xx_and_3xx_are_up(self):
        for code in (200, 204):
            self.check(response(code), True)
        self.check(http_error(304), True)

    def test_4xx_and_5xx_are_down(self):
        for code in (401, 403, 404, 429, 500, 502):
            self.check(http_error(code), False)

    def test_connection_error_is_down(self):
        self.check(urllib.error.URLError("refused"), False)


class ProbeRetry(unittest.TestCase):
    def test_one_failure_then_success_is_up(self):
        with mock.patch.object(up, "probe_once", side_effect=[(False, "HTTP 502"), (True, "HTTP 200")]) as once, \
             mock.patch("time.sleep") as sleep:
            self.assertEqual(up.probe("https://x.invalid/"), (True, "HTTP 200"))
        self.assertEqual(once.call_count, 2)
        sleep.assert_called_once_with(up.RETRY_DELAY)

    def test_two_failures_are_down(self):
        with mock.patch.object(up, "probe_once", return_value=(False, "HTTP 404")) as once, mock.patch("time.sleep"):
            self.assertEqual(up.probe("https://x.invalid/"), (False, "HTTP 404"))
        self.assertEqual(once.call_count, 2)

    def test_success_is_not_retried(self):
        with mock.patch.object(up, "probe_once", return_value=(True, "HTTP 200")) as once:
            up.probe("https://x.invalid/")
        self.assertEqual(once.call_count, 1)


class PerSiteAlerts(unittest.TestCase):
    def run_main(self, down, issue=None, token=True):
        """Run main() with `down` labels failing and an optional open issue (number, body)."""
        calls, cards = [], []

        def gh(args, capture=True):
            calls.append(args)
            return 0, "https://github.invalid/issues/1"

        def probe(url):
            return (False, "HTTP 404") if any(label in url for label in down) else (True, "HTTP 200")

        with mock.patch.object(up, "load_targets", return_value=TARGETS), \
             mock.patch.object(up, "probe", side_effect=probe), \
             mock.patch.object(up, "gh", side_effect=gh), \
             mock.patch.object(up, "have_issue_token", return_value=token), \
             mock.patch.object(up, "find_open_issue", return_value=issue or (None, "")), \
             mock.patch.object(up, "notify", side_effect=lambda *a, **k: cards.append((a[0], a[1]))), \
             mock.patch.object(up.sys, "argv", ["uptime_probe.py"]), \
             redirect_stdout(io.StringIO()) as out:
            up.main()
        self.assertNotIn(".invalid", out.getvalue(), "the public log must not carry URLs")
        return calls, cards

    @staticmethod
    def arg(calls, verb, flag="--body"):
        for c in calls:
            if c[:2] == ["issue", verb]:
                return c[c.index(flag) + 1]
        return None

    @staticmethod
    def issue_for(*labels):
        return ("7", up.issue_body([(label, f"https://{label}.invalid/", "HTTP 404") for label in labels]))

    def test_first_outage_opens_issue_and_notifies(self):
        calls, cards = self.run_main(["alpha"])
        self.assertEqual(up.down_labels(self.arg(calls, "create")), ["alpha"])
        self.assertEqual(cards, [("🔴 站点宕机", ["alpha — HTTP 404"])])

    def test_second_site_going_down_is_notified_on_its_own(self):
        calls, cards = self.run_main(["alpha", "beta"], self.issue_for("alpha"))
        self.assertEqual(cards, [("🔴 站点宕机", ["beta — HTTP 404"])])
        self.assertIn("beta", self.arg(calls, "comment"))
        self.assertNotIn("alpha", self.arg(calls, "comment"))
        self.assertEqual(up.down_labels(self.arg(calls, "edit")), ["alpha", "beta"])

    def test_still_down_is_not_repeated(self):
        calls, cards = self.run_main(["alpha"], self.issue_for("alpha"))
        self.assertEqual(cards, [])
        self.assertIsNone(self.arg(calls, "comment"))

    def test_one_of_two_recovering_is_notified(self):
        calls, cards = self.run_main(["beta"], self.issue_for("alpha", "beta"))
        self.assertEqual(cards, [("✅ 站点恢复", ["alpha"])])
        self.assertIn("alpha", self.arg(calls, "comment"))
        self.assertEqual(up.down_labels(self.arg(calls, "edit")), ["beta"])
        self.assertFalse(any(c[:2] == ["issue", "close"] for c in calls))

    def test_all_recovered_notifies_and_closes(self):
        calls, cards = self.run_main([], self.issue_for("alpha"))
        self.assertEqual(cards, [("✅ 站点恢复", ["alpha"])])
        self.assertTrue(any(c[:2] == ["issue", "close"] for c in calls))

    def test_issue_written_by_the_previous_version_is_understood(self):
        old = "**站点不可达**（自动探活，恢复后自动关闭）：\n\n🔴 alpha — HTTP 502\n  https://alpha.invalid/"
        self.assertEqual(up.down_labels(old), ["alpha"])

    def test_without_issue_token_outage_is_still_notified(self):
        calls, cards = self.run_main(["alpha"], token=False)
        self.assertEqual(calls, [])
        self.assertEqual(cards, [("🔴 站点宕机", ["alpha — HTTP 404"])])


if __name__ == "__main__":
    unittest.main()
