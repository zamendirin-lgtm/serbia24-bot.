"""Save a safe Afisha publication heartbeat on every workflow invocation.

Exposes whether scheduled GitHub jobs ran and where the pipeline stopped.
Only booleans, counts and timestamps are persisted. No API tokens, prompts,
event descriptions, user IDs or Telegram messages are stored here.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

STATE = Path("data/afisha_seen.json")
REPORT = Path("reports/afisha_health.json")
DEST = Path("data/afisha_last_run.json")


def parse_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def current_status(now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    seen = parse_json(STATE)
    dates = []
    for entry in seen.values():
        if not isinstance(entry, dict) or entry.get("digest_item") or entry.get("corrected_test"):
            continue
        stamp = entry.get("published_at")
        if not isinstance(stamp, str):
            continue
        try:
            parsed = datetime.fromisoformat(stamp).astimezone(timezone.utc)
        except ValueError:
            continue
        dates.append(parsed)
    last_post = max(dates) if dates else None
    age_hours = round((now - last_post).total_seconds() / 3600, 1) if last_post else None
    report = parse_json(REPORT)
    previous = parse_json(DEST)
    source_counts = {}
    for name, meta in report.get("sources", {}).items():
        if isinstance(meta, dict):
            source_counts[name] = {"count": int(meta.get("count", 0)),
                                   "status": meta.get("status", "unknown")}
    actual_collection = bool(report.get("sources")) or isinstance(report.get("candidate_count"), int)
    # Night-time jobs should not erase the latest useful live-source diagnosis.
    if actual_collection:
        last_collection = {
            "at": report.get("checked_at"),
            "outcome": report.get("outcome"),
            "candidate_count": report.get("candidate_count"),
            "shortlist_count": report.get("shortlist_count"),
            "sources": source_counts,
            "editor_stats": report.get("editor_stats", {}),
        }
    else:
        last_collection = previous.get("last_collection") or {}
    dest_ready = os.getenv("AFISHA_STATUS_DEST", "")
    publish_step = os.getenv("AFISHA_STATUS_PUBLISH", "")
    tests_step = os.getenv("AFISHA_STATUS_TESTS", "")
    editor_ready = os.getenv("AFISHA_STATUS_EDITOR", "")
    if tests_step == "failure":
        reason = "tests_failed"
    elif dest_ready == "false":
        reason = "telegram_destination_unconfigured"
    elif publish_step == "failure":
        reason = "publisher_failed"
    elif publish_step == "skipped":
        reason = "publisher_not_invoked"
    elif report and report.get("outcome") == "no_editorial_approval":
        reason = "no_editorial_approval"
    elif report.get("outcome") in ("telegram_send_failed", "telegram_delivery_unknown", "photo_unavailable"):
        reason = report["outcome"]
    elif report and report.get("outcome") == "no_candidates":
        reason = "no_candidates"
    elif age_hours is not None and age_hours >= 24:
        reason = "no_recent_published_events"
    elif report.get("outcome") in ("quiet_hours", "slot_already_used", "spacing",
                                    "outside_slot", "daily_cap"):
        reason = report["outcome"]
    else:
        reason = "ok_or_no_change"
    return {
        "checked_at_utc": now.isoformat(),
        "event": os.getenv("AFISHA_STATUS_EVENT", "unknown"),
        "tests": tests_step,
        "telegram_destination_configured": dest_ready == "true",
        "editor_credentials_configured": editor_ready == "true",
        "publisher_step": publish_step,
        "last_post_at_utc": last_post.isoformat() if last_post else None,
        "hours_since_last_post": age_hours,
        "source_counts": source_counts,
        "candidate_count": report.get("candidate_count"),
        "shortlist_count": report.get("shortlist_count"),
        "editorial_outcome": report.get("outcome"),
        "editor_stats": report.get("editor_stats") or {},
        "last_collection": last_collection,
        "reason": reason,
    }


def git(*args: str, check: bool = True):
    return subprocess.run(["git", *args], text=True, check=check,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def save_status(status: dict) -> None:
    # Preserve a meaningful recent status across backup jobs that run shortly
    # after the main one. Still overwrite it when a new slot/status is observed.
    git("config", "user.name", "github-actions[bot]")
    git("config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")
    for attempt in range(4):
        git("fetch", "origin", "main")
        git("reset", "--hard", "origin/main")
        current = parse_json(DEST)
        if (current.get("reason") == status["reason"]
                and current.get("publisher_step") == status["publisher_step"]
                and current.get("last_post_at_utc") == status["last_post_at_utc"]
                and current.get("candidate_count") == status["candidate_count"]
                and current.get("editorial_outcome") == status["editorial_outcome"]
                and current.get("editor_stats") == status["editor_stats"]
                and current.get("editor_credentials_configured") == status["editor_credentials_configured"]
                and current.get("telegram_destination_configured") == status["telegram_destination_configured"]):
            try:
                previous = datetime.fromisoformat(current["checked_at_utc"])
                if (datetime.fromisoformat(status["checked_at_utc"]) - previous).total_seconds() < 3600:
                    print("Afisha heartbeat unchanged within the last hour.")
                    return
            except (KeyError, ValueError, TypeError):
                pass
        DEST.parent.mkdir(parents=True, exist_ok=True)
        DEST.write_text(json.dumps(status, ensure_ascii=False, indent=2) + "\n", encoding="utf8")
        git("add", str(DEST))
        git("commit", "-m", "chore: record latest Afisha publishing health")
        pushed = git("push", "origin", "HEAD:main", check=False)
        if pushed.returncode == 0:
            print("Afisha health heartbeat persisted.")
            return
        print(f"Afisha health: git push conflict, retry {attempt+1}.")
        time.sleep(1 + attempt)
    raise RuntimeError("Afisha health heartbeat could not be persisted")


def main() -> None:
    status = current_status()
    print("Afisha publishing health:", json.dumps(status, ensure_ascii=False))
    if status["hours_since_last_post"] is not None and status["hours_since_last_post"] >= 24:
        print("::warning::Afisha has not recorded a publication in more than 24 hours.")
    save_status(status)


if __name__ == "__main__":
    main()
