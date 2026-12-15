"""Offline verification for reminders.py. Run: python -m unittest -v"""
import io
import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

import reminders

TZ = reminders.TIMEZONE
HOOK = "https://discord.test/hook"
SUBS = [
    {"id": "a", "webhookUrl": "https://discord.test/a"},
    {"id": "b", "webhookUrl": "https://discord.test/b"},
]


def at(y, m, d, hh, mm, ss=0):
    return datetime(y, m, d, hh, mm, ss, tzinfo=TZ)


def http_error(code, body=b"{}", headers=None):
    return HTTPError(HOOK, code, "err", headers or {}, io.BytesIO(body))


def ok():
    response = MagicMock()
    response.status = 204
    response.__enter__.return_value = response
    return response


class DueEvents(unittest.TestCase):
    def labels(self, now):
        return [(e, s.strftime("%H:%M")) for e, s in reminders.get_due_events(now)]

    def test_fires_three_minutes_before(self):
        # Monday 2026-12-14
        self.assertEqual(self.labels(at(2026, 12, 14, 8, 7)), [("AB Quiz", "08:10")])

    def test_fires_exactly_at_start(self):
        self.assertEqual(self.labels(at(2026, 12, 14, 8, 10)), [("AB Quiz", "08:10")])

    def test_not_too_early(self):
        self.assertEqual(self.labels(at(2026, 12, 14, 8, 4)), [])

    def test_not_after_start(self):
        self.assertEqual(self.labels(at(2026, 12, 14, 8, 10, 1)), [])

    def test_no_events_late_night(self):
        self.assertEqual(self.labels(at(2026, 12, 14, 23, 57)), [])

    def test_one_event_per_weekday(self):
        expected = [
            (14, "AB Quiz"), (15, "Memory Match"), (16, "Boat Race"),
            (17, "AB Quiz"), (18, "Memory Match"), (19, "Boat Race"),
            (20, "Memory Match"),  # Sunday 14:10
        ]
        for day, event in expected:
            with self.subTest(day=day):
                self.assertEqual(self.labels(at(2026, 12, day, 14, 7)), [(event, "14:10")])

    def test_sunday_rotation(self):
        cases = [
            (6, "AB Quiz"), (8, "Memory Match"), (10, "Boat Race"),
            (12, "AB Quiz"), (14, "Memory Match"), (16, "Boat Race"),
            (18, "AB Quiz"), (20, "Memory Match"), (22, "Boat Race"),
        ]
        for hour, event in cases:
            with self.subTest(hour=hour):
                self.assertEqual(
                    self.labels(at(2026, 12, 13, hour, 7)), [(event, f"{hour:02d}:10")]
                )

    def test_schedule_shape(self):
        self.assertEqual(
            reminders.EVERY_TWO_HOURS,
            ["06:10", "08:10", "10:10", "12:10", "14:10",
             "16:10", "18:10", "20:10", "22:10"],
        )
        for event, days in reminders.EVENTS.items():
            with self.subTest(event=event):
                self.assertEqual(sum(len(t) for t in days.values()), 21)


class Payload(unittest.TestCase):
    def test_title_uses_actual_minutes_left(self):
        start = at(2026, 12, 14, 8, 10)
        for now, text in [
            (at(2026, 12, 14, 8, 7), "starts in 3 minutes"),
            (at(2026, 12, 14, 8, 9), "starts in 1 minute"),
            (at(2026, 12, 14, 8, 10), "starts now"),
        ]:
            with self.subTest(text=text):
                embed = reminders.build_payload("AB Quiz", start, now)["embeds"][0]
                self.assertEqual(embed["title"], f"🐻 AB Quiz {text}!")


class RolePing(unittest.TestCase):
    START = at(2026, 12, 14, 8, 10)
    NOW = at(2026, 12, 14, 8, 7)

    def payload(self, role_id, test=False):
        with patch.dict(os.environ, {"PING_ROLE_ID": role_id}):
            return reminders.build_payload("AB Quiz", self.START, self.NOW, test)

    def test_pings_role_when_configured(self):
        p = self.payload("123456789012345678")
        self.assertEqual(p["content"], "<@&123456789012345678>")
        self.assertEqual(p["allowed_mentions"], {"roles": ["123456789012345678"]})

    def test_no_ping_when_unset_or_blank(self):
        for value in ("", "   "):
            with self.subTest(value=value):
                p = self.payload(value)
                self.assertNotIn("content", p)
                self.assertNotIn("allowed_mentions", p)

    def test_ignores_malformed_role_id(self):
        p = self.payload("@everyone")
        self.assertNotIn("content", p)
        self.assertNotIn("allowed_mentions", p)

    def test_test_notification_never_pings(self):
        p = self.payload("123456789012345678", test=True)
        self.assertNotIn("content", p)


class PostJson(unittest.TestCase):
    def test_retries_429_using_retry_after(self):
        err = http_error(429, headers={"Retry-After": "1.5"})
        with patch("reminders.urlopen", side_effect=[err, ok()]) as urlopen, \
             patch("reminders.time.sleep") as sleep:
            reminders.post_json(HOOK, {})
        self.assertEqual(urlopen.call_count, 2)
        sleep.assert_called_once_with(1.5)

    def test_uses_json_retry_after_when_no_header(self):
        err = http_error(429, body=json.dumps({"retry_after": 2.0}).encode())
        with patch("reminders.urlopen", side_effect=[err, ok()]), \
             patch("reminders.time.sleep") as sleep:
            reminders.post_json(HOOK, {})
        sleep.assert_called_once_with(2.0)

    def test_retry_wait_is_capped(self):
        err = http_error(429, headers={"Retry-After": "9999"})
        with patch("reminders.urlopen", side_effect=[err, ok()]), \
             patch("reminders.time.sleep") as sleep:
            reminders.post_json(HOOK, {})
        sleep.assert_called_once_with(reminders.MAX_RETRY_WAIT)

    def test_backs_off_on_server_error(self):
        with patch("reminders.urlopen", side_effect=[http_error(500), ok()]), \
             patch("reminders.time.sleep") as sleep:
            reminders.post_json(HOOK, {})
        sleep.assert_called_once_with(1)

    def test_gives_up_after_max_retries(self):
        errors = [http_error(429, headers={"Retry-After": "0"})
                  for _ in range(reminders.MAX_RETRIES + 1)]
        with patch("reminders.urlopen", side_effect=errors) as urlopen, \
             patch("reminders.time.sleep") as sleep:
            with self.assertRaises(HTTPError):
                reminders.post_json(HOOK, {})
        self.assertEqual(urlopen.call_count, reminders.MAX_RETRIES + 1)
        self.assertEqual(sleep.call_count, reminders.MAX_RETRIES)

    def test_bad_request_not_retried(self):
        with patch("reminders.urlopen", side_effect=[http_error(400)]) as urlopen, \
             patch("reminders.time.sleep") as sleep:
            with self.assertRaises(HTTPError):
                reminders.post_json(HOOK, {})
        self.assertEqual(urlopen.call_count, 1)
        sleep.assert_not_called()

    def test_deleted_webhook_is_dead_and_not_retried(self):
        with patch("reminders.urlopen", side_effect=[http_error(404)]) as urlopen, \
             patch("reminders.time.sleep") as sleep:
            with self.assertRaises(reminders.DeadWebhook):
                reminders.post_json(HOOK, {})
        self.assertEqual(urlopen.call_count, 1)
        sleep.assert_not_called()


class Prune(unittest.TestCase):
    def test_prunes_old_and_malformed_keeps_recent(self):
        now = at(2026, 12, 14, 8, 7)
        seen = {
            "a|AB Quiz|2026-12-01T08:10:00-07:00",   # old
            "a|AB Quiz|2026-12-14T06:10:00-07:00",   # recent
            "garbage",                               # malformed
        }
        self.assertEqual(
            reminders.prune_seen(seen, now),
            {"a|AB Quiz|2026-12-14T06:10:00-07:00"},
        )


class MainFlow(unittest.TestCase):
    NOW = at(2026, 12, 14, 8, 7)
    ID_A = "a|AB Quiz|2026-12-14T08:10:00-07:00"
    ID_B = "b|AB Quiz|2026-12-14T08:10:00-07:00"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "seen.json"
        for p in [
            patch.object(reminders, "STATE_FILE", self.state),
            patch("reminders.time.sleep"),
            patch.dict(os.environ, {"TEST_NOTIFICATION": "false"}),
            patch("reminders.get_subscribers", return_value=SUBS),
        ]:
            p.start()
            self.addCleanup(p.stop)
        self.sent = []

    def run_main(self, fail=None, now=None):
        """fail(url) may raise to simulate Discord errors for a given webhook."""
        self.sent = []

        def fake_urlopen(request, timeout=None):
            if fail:
                fail(request.full_url)
            self.sent.append(request.full_url)
            return ok()

        with patch("reminders.urlopen", side_effect=fake_urlopen):
            reminders.main(now=now or self.NOW)

    def saved(self):
        return set(json.loads(self.state.read_text())) if self.state.exists() else set()

    def test_sends_once_per_subscriber_then_dedupes(self):
        self.run_main()
        self.assertEqual(sorted(self.sent), [s["webhookUrl"] for s in SUBS])
        self.assertEqual(self.saved(), {self.ID_A, self.ID_B})

        self.run_main()  # same minute again, e.g. a duplicate/late workflow run
        self.assertEqual(self.sent, [])

    def test_nothing_sent_when_no_event_due(self):
        self.run_main(now=at(2026, 12, 14, 3, 0))
        self.assertEqual(self.sent, [])

    def test_partial_failure_saves_successes_and_retries_failures(self):
        def fail_b(url):
            if url.endswith("/b"):
                raise http_error(500)

        with self.assertRaises(RuntimeError):
            self.run_main(fail=fail_b)
        self.assertEqual(self.sent, ["https://discord.test/a"])
        self.assertEqual(self.saved(), {self.ID_A})

        self.run_main()  # b recovered
        self.assertEqual(self.sent, ["https://discord.test/b"])
        self.assertEqual(self.saved(), {self.ID_A, self.ID_B})

    def test_dead_webhook_does_not_fail_run_or_retry(self):
        def dead_b(url):
            if url.endswith("/b"):
                raise http_error(404)

        self.run_main(fail=dead_b)  # must not raise
        self.assertEqual(self.sent, ["https://discord.test/a"])
        self.assertEqual(self.saved(), {self.ID_A, self.ID_B})

        self.run_main()
        self.assertEqual(self.sent, [])

    def test_run_budget_defers_remaining_sends(self):
        with patch.object(reminders, "RUN_BUDGET_SECONDS", 0):
            with self.assertRaises(RuntimeError):
                self.run_main()
        self.assertEqual(self.sent, [])

    def test_old_records_pruned_on_run(self):
        self.state.write_text(json.dumps([
            "a|AB Quiz|2026-12-01T08:10:00-07:00",
            "a|AB Quiz|2026-12-14T06:10:00-07:00",
        ]))
        self.run_main(now=at(2026, 12, 14, 3, 0))
        self.assertEqual(self.saved(), {"a|AB Quiz|2026-12-14T06:10:00-07:00"})

    def test_test_notification_mode_sends_to_all_and_keeps_no_state(self):
        with patch.dict(os.environ, {"TEST_NOTIFICATION": "true"}):
            self.run_main(now=at(2026, 12, 14, 3, 0))
        self.assertEqual(sorted(self.sent), [s["webhookUrl"] for s in SUBS])
        self.assertFalse(self.state.exists())


if __name__ == "__main__":
    unittest.main()