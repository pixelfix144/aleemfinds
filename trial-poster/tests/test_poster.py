import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import poster


NOW = datetime(2027, 1, 5, 12, tzinfo=timezone.utc)


class FakeMeta:
    def __init__(self, publish_fails=False):
        self.created = []
        self.uploaded = []
        self.published = []
        self.publish_fails = publish_fails

    def create_trial_container(self, caption, video_url):
        self.created.append((caption, video_url))
        return "container-1"

    def upload(self, container_id, path):
        self.uploaded.append((container_id, path.read_bytes()))

    def container_status(self, container_id):
        return "FINISHED"

    def publish(self, container_id):
        self.published.append(container_id)
        if self.publish_fails:
            raise RuntimeError("network failed after publish attempt")
        return "media-1"

    def insights(self, media_id):
        return {"views": 600, "reach": 500, "likes": 30, "comments": 4,
                "shares": 6, "saved": 10, "reels_skip_rate": 0.3}

    def account(self):
        return {"username": "akeemreps", "account_type": "BUSINESS", "followers_count": 4000}


def make_item(status="queued", scheduled=None):
    return {"id": "test-1", "title": "Hook A", "drive_file_id": "drive-1",
            "video_url": "https://media.example.test/reel.mp4",
            "caption": "Test caption", "scheduled_at": poster.iso(scheduled or NOW),
            "status": status}


class PosterTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.queue = Path(self.directory.name) / "queue.json"
        self.fake = FakeMeta()
        self.env = patch.dict(os.environ, {
            "POSTING_ENABLED": "true", "INSTAGRAM_USER_ID": "123",
            "ACCESS_TOKEN": "fake", "GOOGLE_DRIVE_CREDENTIALS_BASE64": "fake"})
        self.env.start()
        self.addCleanup(self.env.stop)

    @staticmethod
    def download(file_id, destination):
        destination.write_bytes(b"fake video")

    def test_due_trial_is_uploaded_and_published_once(self):
        poster.save_queue([make_item()], self.queue)
        poster.run(self.queue, self.fake, self.download, lambda: NOW)
        item = poster.load_queue(self.queue)[0]
        self.assertEqual((item["status"], item["media_id"]), ("published_unverified", "media-1"))
        self.assertEqual(self.fake.created, [("Test caption", "https://media.example.test/reel.mp4")])
        poster.run(self.queue, self.fake, self.download, lambda: NOW)
        self.assertEqual(self.fake.published, ["container-1"])

    def test_unverified_publish_blocks_next_due_reel(self):
        poster.save_queue([make_item(), {**make_item(), "id": "test-2"}], self.queue)
        poster.run(self.queue, self.fake, self.download, lambda: NOW)
        poster.run(self.queue, self.fake, self.download, lambda: NOW)
        self.assertEqual(self.fake.published, ["container-1"])
        self.assertEqual(poster.load_queue(self.queue)[1]["status"], "queued")

    def test_drive_only_item_is_blocked_before_meta_publish(self):
        item = make_item()
        item.pop("video_url")
        poster.save_queue([item], self.queue)
        poster.run(self.queue, self.fake, self.download, lambda: NOW)
        self.assertEqual(poster.load_queue(self.queue)[0]["status"], "blocked_video_url")
        self.assertFalse(self.fake.created)

    def test_verified_trial_with_visible_likes_blocks_next_post(self):
        first = make_item("trial")
        first.update({"trial_verified_at": poster.iso(NOW), "hide_like_count": True,
                      "likes_hidden": False, "media_id": "media-1", "published_at": poster.iso(NOW)})
        second = {**make_item(), "id": "test-2"}
        poster.save_queue([first, second], self.queue)
        poster.run(self.queue, self.fake, self.download, lambda: NOW)
        self.assertFalse(self.fake.created)
        self.assertEqual(poster.load_queue(self.queue)[1]["status"], "queued")

    def test_future_item_waits_and_posting_defaults_off(self):
        poster.save_queue([make_item(scheduled=NOW + timedelta(hours=1))], self.queue)
        poster.run(self.queue, self.fake, self.download, lambda: NOW)
        self.assertFalse(self.fake.created)
        with patch.dict(os.environ, {"POSTING_ENABLED": "false"}):
            with self.assertRaisesRegex(RuntimeError, "disabled"):
                poster.run(self.queue, self.fake, self.download, lambda: NOW)

    def test_wrong_instagram_account_is_blocked(self):
        poster.save_queue([make_item()], self.queue)
        with patch.object(self.fake, "account", return_value={"username": "different_account"}):
            with self.assertRaisesRegex(RuntimeError, "account mismatch"):
                poster.run(self.queue, self.fake, self.download, lambda: NOW)
        self.assertFalse(self.fake.created)

    def test_uncertain_publish_is_never_retried(self):
        self.fake.publish_fails = True
        poster.save_queue([make_item()], self.queue)
        with self.assertRaisesRegex(RuntimeError, "network failed"):
            poster.run(self.queue, self.fake, self.download, lambda: NOW)
        self.assertEqual(poster.load_queue(self.queue)[0]["status"], "publishing")
        poster.run(self.queue, self.fake, self.download, lambda: NOW)
        self.assertEqual(self.fake.published, ["container-1"])

    def test_metrics_wait_and_review(self):
        item = make_item("trial")
        item.update({"media_id": "media-1", "published_at": poster.iso(NOW),
                     "trial_verified_at": poster.iso(NOW)})
        poster.save_queue([item], self.queue)
        poster.run(self.queue, self.fake, self.download, lambda: NOW + timedelta(hours=23))
        self.assertNotIn("metrics", poster.load_queue(self.queue)[0])
        poster.run(self.queue, self.fake, self.download, lambda: NOW + timedelta(hours=49))
        reviewed = poster.load_queue(self.queue)[0]
        self.assertEqual(reviewed["status"], "review_ready")
        self.assertEqual(reviewed["recommendation"], "needs_human_review")
        self.assertEqual(reviewed["metrics"]["views"], 600)

    def test_naive_schedule_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "timezone"):
            poster.parse_time("2027-01-05T12:00:00")

    def test_report_does_not_change_without_new_data(self):
        path = Path(self.directory.name) / "review.md"
        poster.report([make_item()], path)
        first = path.read_bytes()
        poster.report([make_item()], path)
        self.assertEqual(first, path.read_bytes())

    def test_meta_request_contains_manual_trial_parameters(self):
        class Response:
            ok = True
            status_code = 200

            @staticmethod
            def json():
                return {"id": "container-1"}

        class Session:
            def __init__(self):
                self.call = None

            def request(self, method, url, **kwargs):
                self.call = (method, url, kwargs)
                return Response()

        session = Session()
        meta = poster.MetaClient("123", "secret", session)
        self.assertEqual(meta.create_trial_container("Caption", "https://media.example.test/reel.mp4"), "container-1")
        method, url, kwargs = session.call
        self.assertEqual(method, "POST")
        self.assertTrue(url.endswith("/123/media"))
        self.assertEqual(kwargs["json"]["media_type"], "REELS")
        self.assertEqual(kwargs["json"]["video_url"], "https://media.example.test/reel.mp4")
        self.assertFalse(kwargs["json"]["share_to_feed"])
        self.assertEqual(kwargs["json"]["trial_params"], {"graduation_strategy": "MANUAL"})


if __name__ == "__main__":
    unittest.main()

