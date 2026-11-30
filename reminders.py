
import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from zoneinfo import ZoneInfo

# Configuration
TIMEZONE = ZoneInfo("America/Denver")
WEBHOOK_URL = os.environ["DISCORD_WEBHOOK_URL"]
STATE_FILE = Path("seen_reminders.json")
TEST_NOTIFICATION = os.getenv("TEST_NOTIFICATION", "false").lower() == "true"

# Keep this schedule synchronized with index.html.
EVENTS = {
    "AB Quiz": {
        "Monday": [
            "06:10", "08:10", "10:10",
            "12:10", "14:10", "16:10",
            "18:10", "20:10", "22:10"
        ],
        "Thursday": [
            "06:10", "08:10", "10:10",
            "12:10", "14:10", "16:10",
            "18:10", "20:10", "22:10"
        ],
        "Sunday": ["06:10", "12:10", "18:10"]
    },
    "Memory Match": {
        "Tuesday": [
            "06:10", "08:10", "10:10",
            "12:10", "14:10", "16:10",
            "18:10", "20:10", "22:10"
        ],
        "Friday": [
            "06:10", "08:10", "10:10",
            "12:10", "14:10", "16:10",
            "18:10", "20:10", "22:10"
        ],
        "Sunday": ["08:10", "14:10", "20:10"]
    },
    "Boat Race": {
        "Wednesday": [
            "06:10", "08:10", "10:10",
            "12:10", "14:10", "16:10",
            "18:10", "20:10", "22:10"
        ],
        "Saturday": [
            "06:10", "08:10", "10:10",
            "12:10", "14:10", "16:10",
            "18:10", "20:10", "22:10"
        ],
        "Sunday": ["10:10", "16:10", "22:10"]
    }
}



def send_discord(event, start_time, test=False):
    if test:
        title = "Discord Reminder Test"
        description = (
            "Your PlayVille minigame reminder system "
            "is successfully connected!"
        )
        timestamp = datetime.now(TIMEZONE)
    else:
        title = f"{event} starts in 5 minutes!"
        description = (
            "Get ready to join the PlayVille minigame!"
        )
        timestamp = start_time

    embed = {
        "title": f"🐻 {title}",
        "description": description,
        "color": 0x8B5CF6,
        "fields": [
            {
                "name": "Event",
                "value": event if not test else "Test notification",
                "inline": True
            },
            {
                "name": "Starts",
                "value": (
                    timestamp.strftime("%A, %I:%M %p")
                    if not test else "Test"
                ),
                "inline": True
            },
            {
                "name": "Timezone",
                "value": "America/Denver",
                "inline": True
            }
        ],
        "footer": {
            "text": "PlayVille Minigame Schedule"
        }
    }

    payload = {
        "username": "PlayVille Reminders",
        "embeds": [embed]
    }

    request = Request(
        WEBHOOK_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "User-Agent": "PlayVilleMinigameReminders/1.0 (Discord Webhook)"
        },
        method="POST"
    )

    try:
        with urlopen(request, timeout=30) as response:
            print(f"Discord response: {response.status}")

    except HTTPError as error:
        print(f"Discord error status: {error.code}")
        print(f"Discord error details: {error.read().decode('utf-8')}")
        raise

def load_seen():
    if not STATE_FILE.exists():
        return set()

    try:
        return set(json.loads(STATE_FILE.read_text()))
    except (json.JSONDecodeError, OSError):
        return set()


def save_seen(seen):
    STATE_FILE.write_text(
        json.dumps(sorted(seen), indent=2)
    )


def get_due_events(now):
    due = []

    # Check today and the next 7 days.
    for offset in range(8):
        day = now.date() + timedelta(days=offset)
        weekday = day.strftime("%A")

        for event, schedule in EVENTS.items():
            for time in schedule.get(weekday, []):
                hour, minute = map(int, time.split(":"))

                start = datetime(
                    day.year,
                    day.month,
                    day.day,
                    hour,
                    minute,
                    tzinfo=TIMEZONE
                )

                remaining = start - now

                # Send during the 5-minute reminder window.
                if timedelta(0) <= remaining <= timedelta(minutes=5):
                    due.append((event, start))

    return due


def main():
    if TEST_NOTIFICATION:
        send_discord("Test", None, test=True)
        print("Test notification sent.")
        return

    now = datetime.now(TIMEZONE)
    seen = load_seen()

    due_events = get_due_events(now)

    for event, start in due_events:
        reminder_id = f"{event}|{start.isoformat()}"

        if reminder_id in seen:
            print(f"Already reminded: {reminder_id}")
            continue

        print(f"Sending reminder: {event} at {start}")

        try:
            send_discord(event, start)
            seen.add(reminder_id)
        except (HTTPError, OSError) as error:
            print(f"Failed to send reminder: {error}")
            raise

    save_seen(seen)

    print(f"Checked schedule at {now.isoformat()}")
    print(f"Events requiring reminders: {len(due_events)}")


if __name__ == "__main__":
    main()
