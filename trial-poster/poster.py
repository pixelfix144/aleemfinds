"""Queue, publish, and review Instagram Trial Reels from Google Drive."""

from __future__ import annotations

import argparse
import io
import json
import os
import statistics
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests


ROOT = Path(__file__).resolve().parent
QUEUE = ROOT / "queue.json"
REPORT = ROOT / "reports" / "trial_review.md"
CORE_METRICS = ("views", "reach", "likes", "comments", "shares", "saved")
OPTIONAL_METRICS = ("reels_skip_rate",)
API_VERSION = os.getenv("META_API_VERSION", "v27.0")


def now_utc():
    return datetime.now(timezone.utc)


def iso(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_time(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Use a timezone offset, for example 2027-01-05T15:00:00-05:00")
    return parsed.astimezone(timezone.utc)


def load_queue(path=QUEUE):
    if isinstance(path, DriveQueueStore):
        return path.load()
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("queue.json must contain a JSON list")
    return data


def save_queue(items, path=QUEUE):
    if isinstance(path, DriveQueueStore):
        path.save(items)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent,
                                     suffix=".tmp", delete=False) as handle:
        json.dump(items, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        temp_path = Path(handle.name)
    temp_path.replace(path)


def require_live():
    if os.getenv("POSTING_ENABLED", "").lower() != "true":
        raise RuntimeError("Posting is disabled. Set POSTING_ENABLED=true after checking the queue.")
    for key in ("INSTAGRAM_USER_ID", "ACCESS_TOKEN"):
        if not os.getenv(key):
            raise RuntimeError(f"Missing {key}")
    if os.getenv("GITHUB_ACTIONS") == "true" and not os.getenv("QUEUE_DRIVE_FILE_ID"):
        raise RuntimeError("Missing private QUEUE_DRIVE_FILE_ID")
    if os.getenv("GITHUB_ACTIONS") == "true" and not os.getenv("REPORT_DRIVE_FILE_ID"):
        raise RuntimeError("Missing private REPORT_DRIVE_FILE_ID")


class DriveQueueStore:
    """Keep unpublished plans and publish checkpoints out of a public GitHub repo."""

    def __init__(self, file_id):
        import google.auth
        from googleapiclient.discovery import build
        credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/drive"])
        self.service = build("drive", "v3", credentials=credentials, cache_discovery=False)
        self.file_id = file_id

    def load(self):
        data = self.service.files().get_media(fileId=self.file_id).execute()
        items = json.loads(data)
        if not isinstance(items, list):
            raise ValueError("Private queue must contain a JSON list")
        return items

    def save(self, items):
        payload = json.dumps(items, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
        self.write_bytes(payload, "application/json")

    def write_bytes(self, payload, mimetype):
        from googleapiclient.http import MediaIoBaseUpload

        media = MediaIoBaseUpload(io.BytesIO(payload), mimetype=mimetype, resumable=False)
        self.service.files().update(fileId=self.file_id, media_body=media).execute()


def queue_target():
    file_id = os.getenv("QUEUE_DRIVE_FILE_ID")
    if os.getenv("GITHUB_ACTIONS") == "true" and not file_id:
        raise RuntimeError("Missing private QUEUE_DRIVE_FILE_ID")
    return DriveQueueStore(file_id) if file_id else QUEUE


class MetaClient:
    def __init__(self, user_id=None, token=None, session=None):
        self.user_id = user_id or os.environ["INSTAGRAM_USER_ID"]
        self.token = token or os.environ["ACCESS_TOKEN"]
        self.session = session or requests.Session()
        self.base = f"https://graph.facebook.com/{API_VERSION}"

    def _request(self, method, url, **kwargs):
        headers = {"Authorization": f"Bearer {self.token}"}
        headers.update(kwargs.pop("headers", {}))
        response = self.session.request(method, url, headers=headers, timeout=(20, 120), **kwargs)
        try:
            data = response.json()
        except ValueError as exc:
            raise RuntimeError(f"Meta returned HTTP {response.status_code} without JSON") from exc
        if not response.ok or "error" in data:
            error = data.get("error", {})
            raise RuntimeError(f"Meta HTTP {response.status_code}: {error.get('message', 'request failed')}"
                               f" (code {error.get('code', 'unknown')})")
        return data

    def create_trial_container(self, caption, video_url):
        if not video_url.startswith("https://"):
            raise ValueError("Trial Reel requires a direct HTTPS video URL")
        return self._request("POST", f"{self.base}/{self.user_id}/media", json={
            "media_type": "REELS", "video_url": video_url, "caption": caption,
            "share_to_feed": False,
            "trial_params": {"graduation_strategy": "MANUAL"},
        })["id"]

    def upload(self, container_id, video_path):
        size = video_path.stat().st_size
        if not 0 < size <= 300_000_000:
            raise ValueError("Reel must be nonempty and at most 300 MB")
        url = f"https://rupload.facebook.com/ig-api-upload/{API_VERSION}/{container_id}"
        with video_path.open("rb") as video:
            response = self.session.post(url, headers={
                "Authorization": f"OAuth {self.token}", "offset": "0", "file_size": str(size)
            }, data=video, timeout=(20, 600))
        try:
            data = response.json()
        except ValueError as exc:
            raise RuntimeError(f"Upload returned HTTP {response.status_code} without JSON") from exc
        if not response.ok or data.get("success") is not True:
            error = data.get("error") or {}
            message = str(error.get("message") or data.get("message") or "Upload rejected")[:500]
            code = error.get("code", "unknown")
            subcode = error.get("error_subcode", "unknown")
            raise RuntimeError(
                f"Meta upload failed (HTTP {response.status_code}, code {code}, "
                f"subcode {subcode}): {message}"
            )

    def container_status(self, container_id):
        return self._request("GET", f"{self.base}/{container_id}",
                             params={"fields": "status_code"})["status_code"]

    def publish(self, container_id):
        return self._request("POST", f"{self.base}/{self.user_id}/media_publish",
                             data={"creation_id": container_id})["id"]

    def insights(self, media_id):
        result = {}
        for metric_list in (CORE_METRICS, *( (metric,) for metric in OPTIONAL_METRICS )):
            try:
                data = self._request("GET", f"{self.base}/{media_id}/insights",
                                     params={"metric": ",".join(metric_list), "period": "lifetime"})
            except RuntimeError:
                if metric_list == CORE_METRICS:
                    raise
                continue  # Optional metrics can be unavailable for a given Reel.
            for row in data.get("data", []):
                values = row.get("values", [])
                if values:
                    result[row["name"]] = values[-1].get("value")
                elif "total_value" in row:
                    result[row["name"]] = row["total_value"].get("value")
        return result

    def account(self):
        return self._request("GET", f"{self.base}/{self.user_id}",
                             params={"fields": "username,followers_count"})

    def media_info(self, media_id):
        return self._request("GET", f"{self.base}/{media_id}",
                             params={"fields": "permalink,media_product_type"})


def download_drive(file_id, destination):
    import google.auth
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaIoBaseDownload

    credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/drive.readonly"])
    service = build("drive", "v3", credentials=credentials, cache_discovery=False)
    metadata = service.files().get(fileId=file_id, fields="id,name,mimeType,size").execute()
    if metadata.get("mimeType") not in ("video/mp4", "video/quicktime"):
        raise ValueError("Drive file must be an MP4 or MOV video")
    if int(metadata.get("size", 0)) > 300_000_000:
        raise ValueError("Drive video exceeds Meta's 300 MB Reel limit")
    request = service.files().get_media(fileId=file_id)
    with destination.open("wb") as output:
        downloader = MediaIoBaseDownload(output, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()


def check_drive():
    import google.auth
    from googleapiclient.discovery import build

    credentials, project_id = google.auth.default(scopes=["https://www.googleapis.com/auth/drive"])
    service = build("drive", "v3", credentials=credentials, cache_discovery=False)
    service.files().list(pageSize=1, fields="files(id)").execute()
    if os.getenv("QUEUE_DRIVE_FILE_ID"):
        editor = service.files().get(fileId=os.environ["QUEUE_DRIVE_FILE_ID"],
                                     fields="capabilities(canEdit)").execute()
        if not editor.get("capabilities", {}).get("canEdit"):
            raise RuntimeError("Service account cannot edit the private Drive queue")
    if os.getenv("REPORT_DRIVE_FILE_ID"):
        report_file = service.files().get(fileId=os.environ["REPORT_DRIVE_FILE_ID"],
                                          fields="capabilities(canEdit)").execute()
        if not report_file.get("capabilities", {}).get("canEdit"):
            raise RuntimeError("Service account cannot edit the private Drive report")
    return project_id or "authenticated"


def make_audit(item, peers):
    metrics = item.get("metrics", {})
    views = metrics.get("views")
    reach = metrics.get("reach")
    if not isinstance(views, (int, float)) or not isinstance(reach, (int, float)) or reach <= 0:
        return "insufficient_data", ["Views or reach is unavailable; check Instagram insights in the app."]
    interactions = sum(metrics.get(key) or 0 for key in ("likes", "comments", "shares", "saved"))
    rate = interactions / reach
    notes = [f"{views:,} views; {reach:,} reached; {rate:.1%} interactions per reached account."]
    skip = metrics.get("reels_skip_rate")
    if isinstance(skip, (int, float)):
        notes.append(f"First-three-second skip rate: {skip:.1%}." if skip <= 1 else
                     f"First-three-second skip rate: {skip:.1f}%.")
    if isinstance(skip, (int, float)) and (skip > 0.5 if skip <= 1 else skip > 50):
        notes.append("More than half of initial views skip in the first three seconds; test a clearer opening shot or first line.")
    peer_rates = []
    for peer in peers:
        if peer["id"] == item["id"]:
            continue
        m = peer.get("metrics", {})
        if isinstance(m.get("reach"), (int, float)) and m["reach"] > 0:
            peer_rates.append(sum(m.get(k) or 0 for k in ("likes", "comments", "shares", "saved")) / m["reach"])
    if len(peer_rates) >= 5:
        median = statistics.median(peer_rates)
        notes.append(f"Your trial median: {median:.1%} interactions per reached account.")
        if rate < median:
            notes.append("Consider revising the opening or payoff and testing a distinct new cut.")
            return "revise_and_retest", notes
        notes.append("This beats your trial median; review it in Instagram for sharing to everyone.")
        return "review_for_feed", notes
    notes.append("Fewer than five comparable trials exist, so there is no reliable account baseline yet.")
    return "needs_human_review", notes


def advance_publish(item, items, meta, queue_path=QUEUE, downloader=download_drive, clock=now_utc):
    state = item["status"]
    if state in ("queued", "container_created"):
        if state == "queued":
            video_url = item.get("video_url", "")
            if not video_url.startswith("https://"):
                item["status"] = "blocked_video_url"
                item["error"] = "Standard Trial upload needs a direct HTTPS video URL; Drive links are not sufficient"
                save_queue(items, queue_path)
                return
            item["container_id"] = meta.create_trial_container(item["caption"], video_url)
            item["status"] = "container_created"
            save_queue(items, queue_path)
        item["status"] = "processing"
        save_queue(items, queue_path)
    if item["status"] == "processing":
        for _ in range(20):
            status = meta.container_status(item["container_id"])
            if status == "FINISHED":
                break
            if status in ("ERROR", "EXPIRED"):
                item["status"] = "failed"
                item["error"] = f"Meta container status: {status}"
                save_queue(items, queue_path)
                return
            time.sleep(15)
        else:
            return  # Keep processing; the next scheduled run will poll again.
        item["status"] = "publishing"
        save_queue(items, queue_path)
        item["media_id"] = meta.publish(item["container_id"])
        item["published_at"] = iso(clock())
        item["status"] = "published_unverified"
        save_queue(items, queue_path)


def collect_insights(item, items, meta, queue_path=QUEUE, clock=now_utc, review_hours=48):
    published = parse_time(item["published_at"])
    if clock() < published + timedelta(hours=24) or clock() > published + timedelta(days=7):
        return
    last = item.get("last_checked_at")
    if last and clock() < parse_time(last) + timedelta(hours=24):
        return
    item["metrics"] = meta.insights(item["media_id"])
    item["last_checked_at"] = iso(clock())
    if clock() >= published + timedelta(hours=review_hours):
        item["recommendation"], item["audit"] = make_audit(item, items)
        item["status"] = "review_ready"
    save_queue(items, queue_path)


def run(queue_path=QUEUE, meta=None, downloader=download_drive, clock=now_utc):
    require_live()
    items = load_queue(queue_path)
    meta = meta or MetaClient()
    expected = os.getenv("EXPECTED_INSTAGRAM_USERNAME", "akeemreps").lstrip("@").lower()
    actual = meta.account().get("username", "").lower()
    if actual != expected:
        raise RuntimeError(f"Instagram account mismatch: expected @{expected}, got @{actual or 'unknown'}")
    for item in items:
        if item["status"] in ("trial", "review_ready") and item.get("trial_verified_at"):
            try:
                collect_insights(item, items, meta, queue_path, clock)
                if item.pop("last_insights_error", None):
                    save_queue(items, queue_path)
            except RuntimeError as exc:
                item["last_insights_error"] = str(exc)
                save_queue(items, queue_path)
                print(f"{item['id']}: insights unavailable; will retry later.")
    uncertain = next((i for i in items if i["status"] in ("publishing", "published_unverified")
                      or (i["status"] in ("trial", "review_ready") and
                          (not i.get("trial_verified_at") or
                           (i.get("hide_like_count") and not i.get("likes_hidden"))))), None)
    if uncertain:
        print(f"{uncertain['id']}: Instagram Trial status needs confirmation; no new post started.")
        return items
    active = next((i for i in items if i["status"] in ("container_created", "processing")), None)
    if active is None:
        active = next((i for i in items if i["status"] == "queued"
                       and parse_time(i["scheduled_at"]) <= clock()), None)
    if active:
        advance_publish(active, items, meta, queue_path, downloader, clock)
        print(f"{active['id']}: {active['status']}")
    else:
        print("No due trial reels. Publishing states require manual reconciliation.")
    return items


def report(items, path=REPORT):
    lines = ["# Reel review", "",
             "API publishing does not confirm Trial status. Verify each Reel in Instagram before continuing.", ""]
    for item in items:
        lines.extend([f"## {item['title']} ({item['status']})", "",
                      f"- ID: `{item['id']}`", f"- Scheduled: {item['scheduled_at']}"])
        if item.get("published_at"):
            lines.append(f"- Published: {item['published_at']} (Trial status requires confirmation)")
        if item.get("media_id"):
            lines.append(f"- Instagram media ID: `{item['media_id']}`")
        if item.get("metrics"):
            lines.append("- Metrics: " + ", ".join(f"{k}={v}" for k, v in item["metrics"].items()))
        if item.get("recommendation"):
            lines.append(f"- Recommendation: **{item['recommendation']}**")
        if item.get("last_insights_error"):
            lines.append(f"- Insights error: {item['last_insights_error']}")
        for note in item.get("audit", []):
            lines.append(f"- {note}")
        if item["status"] == "publishing":
            lines.append("- Action: verify the post in Instagram before reconciling; automatic retry is blocked to prevent duplicates.")
        lines.append("")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    add = sub.add_parser("enqueue", help="Queue a Google Drive video as a manual-graduation Trial Reel")
    add.add_argument("--title", required=True)
    add.add_argument("--drive-file-id", required=True)
    add.add_argument("--video-url", help="Direct HTTPS MP4 URL reachable by Meta at posting time")
    add.add_argument("--caption", required=True)
    add.add_argument("--at", required=True, help="ISO 8601 date and time with timezone")
    add.add_argument("--duration-seconds", type=float, help="Video duration for watch-time review")
    sub.add_parser("run", help="Publish one due trial and refresh available insights")
    sub.add_parser("report", help="Regenerate the review report")
    sub.add_parser("doctor", help="Read-only check of Instagram account and required configuration")
    reconcile = sub.add_parser("reconcile", help="Record a verified Instagram media ID after an interrupted publish")
    reconcile.add_argument("--id", required=True)
    reconcile.add_argument("--media-id", required=True)
    verify = sub.add_parser("verify-trial", help="Confirm in Instagram that a published Reel is a Trial Reel")
    verify.add_argument("--id", required=True)
    args = parser.parse_args()
    if args.command in ("enqueue", "reconcile", "verify-trial") and not os.getenv("QUEUE_DRIVE_FILE_ID"):
        parser.error("Set QUEUE_DRIVE_FILE_ID to update the private Drive queue")
    target = queue_target()
    items = load_queue(target)
    if args.command == "enqueue":
        if not args.title.strip() or not args.caption.strip() or not args.drive_file_id.strip():
            parser.error("Title, caption, and Drive file ID must be nonempty")
        if args.duration_seconds is not None and args.duration_seconds <= 0:
            parser.error("Duration must be positive")
        item = {"id": str(uuid.uuid4()), "title": args.title.strip(),
                "drive_file_id": args.drive_file_id.strip(), "caption": args.caption.strip(),
                "scheduled_at": iso(parse_time(args.at)), "status": "queued"}
        if args.video_url:
            if not args.video_url.startswith("https://"):
                parser.error("Video URL must be HTTPS")
            item["video_url"] = args.video_url
        if args.duration_seconds is not None:
            item["duration_seconds"] = args.duration_seconds
        items.append(item)
        save_queue(items, target)
        print(f"Queued {item['id']} for {item['scheduled_at']}")
    elif args.command == "run":
        items = run(queue_path=target)
    elif args.command == "doctor":
        for key in ("INSTAGRAM_USER_ID", "ACCESS_TOKEN"):
            if not os.getenv(key):
                parser.error(f"Missing {key}")
        account = MetaClient().account()
        if account.get("username", "").lower() != "akeemreps":
            raise RuntimeError("Instagram account does not match @akeemreps")
        limit = MetaClient()._request("GET", f"{MetaClient().base}/{os.environ['INSTAGRAM_USER_ID']}/content_publishing_limit")
        if "data" not in limit:
            raise RuntimeError("Meta did not return publishing limit data")
        email = check_drive()
        print(f"Instagram: @{account.get('username', 'unknown')} ("
              f"{account.get('followers_count', 'unknown')} followers)")
        print(f"Google Drive service account: {email}")
        print("Read-only connection check passed. Trial publishing and insights are still unverified.")
        for item in items:
            if item.get("media_id") and item.get("status") in ("published_unverified", "trial"):
                info = MetaClient().media_info(item["media_id"])
                print(f"Media {item['id']}: {info.get('permalink', 'permalink unavailable')} "
                      f"({info.get('media_product_type', 'type unavailable')})")
    elif args.command == "reconcile":
        item = next((x for x in items if x["id"] == args.id), None)
        if not item or item["status"] != "publishing":
            parser.error("ID must identify a publishing item")
        item["media_id"] = args.media_id
        item["published_at"] = iso(now_utc())
        item["status"] = "published_unverified"
        save_queue(items, target)
    elif args.command == "verify-trial":
        item = next((x for x in items if x["id"] == args.id), None)
        if not item or item["status"] not in ("published_unverified", "trial", "review_ready"):
            parser.error("ID must identify a published Reel")
        item["trial_verified_at"] = iso(now_utc())
        item["status"] = "trial"
        save_queue(items, target)
    if args.command != "doctor":
        report(items)
        if os.getenv("REPORT_DRIVE_FILE_ID"):
            DriveQueueStore(os.environ["REPORT_DRIVE_FILE_ID"]).write_bytes(
                REPORT.read_bytes(), "text/markdown")


if __name__ == "__main__":
    main()


