import json
import math
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

# Configuration
TIMEZONE = ZoneInfo("America/Denver")
STATE_FILE = Path("seen_reminders.json")
USER_AGENT = "GitHubActions-PlayVille/1.0"

# Timing and rate-limit settings
REMINDER_WINDOW = timedelta(minutes=5)  # remind when an event is 0-5 min away
SEEN_TTL = timedelta(days=2)            # forget sent-reminder records after this
SEND_DELAY = 0.35                       # pause between sends (~3 per second)
MAX_RETRIES = 3                         # retries per send on HTTP 429 / 5xx
MAX_RETRY_WAIT = 30                     # never sleep longer than this (seconds)
RUN_BUDGET_SECONDS = 240                # stop sending before the 5-min job timeout

# Keep this schedule synchronized with index.html.
EVERY_TWO_HOURS = [f"{hour:02d}:10" for hour in range(6, 23, 2)]  # 06:10 ... 22:10

EVENTS = {
    "AB Quiz": {
        "Monday": EVERY_TWO_HOURS,
        "Thursday": EVERY_TWO_HOURS,
        "Sunday": ["06:10", "12:10", "18:10"],
    },
    "Memory Match": {
        "Tuesday": EVERY_TWO_HOURS,
        "Friday": EVERY_TWO_HOURS,
        "Sunday": ["08:10", "14:10", "20:10"],
    },
    "Boat Race": {
        "Wednesday": EVERY_TWO_HOURS,
        "Saturday": EVERY_TWO_HOURS,
        "Sunday": ["10:10", "16:10", "22:10"],
    },
}


class DeadWebhook(Exception):
    """The webhook no longer exists (deleted or invalid); retrying is pointless."""


def get_subscribers():
    api_url = os.environ["SUBSCRIBER_API_URL"].rstrip("/")
    api_key = os.environ["SUBSCRIBER_API_KEY"]

    request = Request(
        f"{api_url}/subscribers",
        headers={
            "Authorization": f"Bearer {api_key}",
            "User-Agent": USER_AGENT,
        },
    )

    try:
        with urlopen(request, timeout=15) as response:
            data = json.loads(response.read().decode("utf-8"))

        return data["subscribers"]

    except (HTTPError, OSError, KeyError, json.JSONDecodeError) as error:
        print(f"Failed to retrieve subscribers: {error}")
        raise


def lead_text(remaining):
    minutes = math.ceil(remaining.total_seconds() / 60)
    if minutes <= 0:
        return "starts now"
    return f"starts in {minutes} minute{'s' if minutes != 1 else ''}"


def build_payload(event, start_time, now, test=False):
    if test:
        title = "Discord Reminder Test"
        description = (
            "Your PlayVille minigame reminder system "
            "is successfully connected!"
        )
        timestamp = now
    else:
        title = f"{event} {lead_text(start_time - now)}!"
        description = "Get ready to join the PlayVille minigame!"
        timestamp = start_time

    embed = {
        "title": f"🐻 {title}",
        "description": description,
        "color": 0x8B5CF6,
        "fields": [
            {
                "name": "Event",
                "value": event if not test else "Test notification",
                "inline": True,
            },
            {
                "name": "Starts",
                "value": (
                    timestamp.strftime("%A, %I:%M %p")
                    if not test else "Test"
                ),
                "inline": True,
            },
            {
                "name": "Timezone",
                "value": "America/Denver",
                "inline": True,
            },
        ],
        "footer": {"text": "PlayVille Minigame Schedule"},
    }

    payload = {"username": "PlayVille Reminders", "embeds": [embed]}

    # Optional role ping (real reminders only). Mentions inside an embed don't
    # notify anyone, so the mention goes in `content`.
    role_id = os.getenv("PING_ROLE_ID", "").strip()
    if role_id.isdigit() and not test:
        payload["content"] = f"<@&{role_id}>"
        payload["allowed_mentions"] = {"roles": [role_id]}

    return payload


def retry_delay(error, body, attempt):
    """Seconds to wait before retrying: Retry-After header, then Discord's
    JSON retry_after, then exponential backoff."""
    candidates = []
    if error.headers:
        candidates.append(error.headers.get("Retry-After"))
    try:
        candidates.append(json.loads(body).get("retry_after"))
    except (ValueError, AttributeError):
        pass

    for value in candidates:
        try:
            return min(max(float(value), 0.0), MAX_RETRY_WAIT)
        except (TypeError, ValueError):
            continue

    return min(2 ** attempt, MAX_RETRY_WAIT)


def post_json(url, payload):
    """POST JSON, retrying on rate limits (429) and server errors (5xx)."""
    request = Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )

    for attempt in range(MAX_RETRIES + 1):
        try:
            with urlopen(request, timeout=15) as response:
                if response.status not in (200, 204):
                    raise RuntimeError(
                        f"Discord returned status {response.status}"
                    )
                return

        except HTTPError as error:
            body = error.read().decode("utf-8", errors="replace")

            # Deleted / invalid webhook. Not an IP-level 403, so don't treat
            # 403 as dead: it can be a temporary Cloudflare block.
            if error.code in (401, 404, 410):
                raise DeadWebhook(f"HTTP {error.code}: {body}") from error

            retryable = error.code == 429 or error.code >= 500
            if not retryable or attempt == MAX_RETRIES:
                print(
                    f"Discord rejected notification "
                    f"(HTTP {error.code}): {body}"
                )
                raise

            wait = retry_delay(error, body, attempt)
            print(
                f"HTTP {error.code} from Discord; retry "
                f"{attempt + 1}/{MAX_RETRIES} in {wait:.1f}s"
            )
            time.sleep(wait)


def send_discord(webhook_url, event, start_time, test=False, now=None):
    now = now or datetime.now(TIMEZONE)
    payload = build_payload(event, start_time, now, test)
    post_json(webhook_url, payload)
    print(f"Discord reminder sent: {event}")


def load_seen():
    if not STATE_FILE.exists():
        return set()

    try:
        return set(json.loads(STATE_FILE.read_text()))
    except (json.JSONDecodeError, OSError):
        return set()


def save_seen(seen):
    STATE_FILE.write_text(json.dumps(sorted(seen), indent=2))


def prune_seen(seen, now):
    """Drop records for events that started more than SEEN_TTL ago."""
    cutoff = now - SEEN_TTL
    kept = set()

    for reminder_id in seen:
        try:
            start = datetime.fromisoformat(reminder_id.rsplit("|", 1)[1])
        except (IndexError, ValueError):
            continue  # malformed record

        if start >= cutoff:
            kept.add(reminder_id)

    return kept


def get_due_events(now):
    due = []

    # Today and tomorrow cover anything inside the reminder window.
    for offset in range(2):
        day = now.date() + timedelta(days=offset)
        weekday = day.strftime("%A")

        for event, schedule in EVENTS.items():
            for time_text in schedule.get(weekday, []):
                hour, minute = map(int, time_text.split(":"))

                start = datetime(
                    day.year, day.month, day.day,
                    hour, minute,
                    tzinfo=TIMEZONE,
                )

                remaining = start - now

                if timedelta(0) <= remaining <= REMINDER_WINDOW:
                    due.append((event, start))

    return due


def run_test_notification(subscribers):
    failures = []

    for subscriber in subscribers:
        try:
            send_discord(subscriber["webhookUrl"], "Test", None, test=True)
        except (HTTPError, OSError, RuntimeError, DeadWebhook) as error:
            print(
                f"Failed to send test to subscriber "
                f"{subscriber['id']}: {error}"
            )
            failures.append(subscriber["id"])

        time.sleep(SEND_DELAY)

    if failures:
        raise RuntimeError(
            f"Failed to send test notifications to "
            f"{len(failures)} subscriber(s)."
        )

    print("All test notifications sent successfully.")


def main(now=None):
    subscribers = get_subscribers()

    if not subscribers:
        print("No active subscribers found.")
        return

    print(f"Active subscribers: {len(subscribers)}")

    if os.getenv("TEST_NOTIFICATION", "false").lower() == "true":
        run_test_notification(subscribers)
        return

    now = now or datetime.now(TIMEZONE)
    seen = prune_seen(load_seen(), now)
    due_events = get_due_events(now)
    failures = []
    deadline = time.monotonic() + RUN_BUDGET_SECONDS

    for event, start in due_events:
        for subscriber in subscribers:
            reminder_id = (
                f"{subscriber['id']}|{event}|{start.isoformat()}"
            )

            if reminder_id in seen:
                print(f"Already reminded: {reminder_id}")
                continue

            if time.monotonic() >= deadline:
                print("Run time budget reached; deferring remaining sends.")
                failures.append(reminder_id)
                continue

            print(
                f"Sending {event} reminder to "
                f"subscriber {subscriber['id']}"
            )

            try:
                send_discord(
                    subscriber["webhookUrl"], event, start, now=now
                )
                seen.add(reminder_id)
                save_seen(seen)  # persist right away so a crash can't re-send

            except DeadWebhook as error:
                # Webhook was deleted: record it so we stop retrying every run.
                print(
                    f"::warning::Subscriber {subscriber['id']} webhook "
                    f"is dead ({error}); skipping."
                )
                seen.add(reminder_id)
                save_seen(seen)

            except (HTTPError, OSError, RuntimeError) as error:
                print(
                    f"Failed to send to subscriber "
                    f"{subscriber['id']}: {error}"
                )
                failures.append(reminder_id)

            time.sleep(SEND_DELAY)

    save_seen(seen)  # also persists pruning

    print(f"Checked schedule at {now.isoformat()}")
    print(f"Events requiring reminders: {len(due_events)}")

    if failures:
        raise RuntimeError(
            f"Failed to send {len(failures)} subscriber reminder(s)."
        )


if __name__ == "__main__":
    main()