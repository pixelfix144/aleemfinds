# Trial Reel posting machine

This project queues finished videos from Google Drive and requests Instagram **Trial Reels** through Meta's API. The 2 January 2027 Freezer Test V1 appeared on the owner's main page despite the API request. Publishing is paused until that discrepancy is resolved in Instagram. An API success response is not proof that the Reel remained a Trial Reel.

## What runs

- `poster.py enqueue` adds a Drive video ID, caption, and exact posting time to a **private queue file in Google Drive**.
- GitHub Actions requests a queue check every 15 minutes. Scheduled runs can be delayed or dropped by GitHub, so this is not a precise-to-the-minute scheduler. Publishing requires both repository variables `POSTING_ENABLED=true` and `TRIAL_POSTING_VERIFIED=true`; the latter is unset during investigation.
- At most one due video per run is published. The January 2 attempt combined `trial_params` with a resumable upload. Meta's documented standard Reel container includes `trial_params`, while its resumable example omits it. The poster now requires a direct HTTPS `video_url` and uses the documented standard container request. A Drive-only queue item is blocked before any Meta publish call. Temporary public media hosting is still required before another test can run. After publishing, status is `published_unverified` and the next upload is blocked until the Reel is confirmed as a Trial Reel in Instagram.
- Before each run, the workflow checks that its token resolves to **@akeemreps**. It stops if the connected Instagram account differs.
- After 24 hours, the job requests Reel insights. After 48 hours, it writes a review recommendation to a **private report file in Google Drive**. Metrics can lag by up to 48 hours, so the report is refreshed daily for up to seven days.
- After five measured trials, the audit compares interaction rate with your own median. Before that it asks for human review. It never graduates a Reel automatically.

This project came from the AkeemFinds production work. Its existing `finished-reels` Drive folder contains four completed MP4s. The separate `AkeemFinds Trial Poster State` folder holds the private queue and report. The public GitHub repo contains code only, never unpublished captions or queue state. The original `auto_post.py`, `posts.csv`, and `metadata.json` from the third-party repository are not part of this deployment.

## Connect the accounts

1. Use **@akeemreps** as a public professional account with Trial Reel access. Meta currently requires at least 200 followers for professional accounts and recommendation eligibility. The stated ~4,000 followers meets the count, but account eligibility and API permissions still need to be checked.
2. The existing **Akeem Finds** Meta app has a Unified Login configuration with `instagram_basic`, `instagram_content_publish`, and `instagram_manage_insights`. Sign in as **@akeemreps** and accept its pending Instagram Tester invitation in **Settings → App website permissions → Tester Invites**. The browser currently signs in as @akeemkun, which cannot accept an invitation for @akeemreps. Then generate a 60-day token for @akeemreps in the app's **API setup with Unified login** page. Obtain the Instagram user ID from that authenticated connection. Trial publishing and insights still need a real account test.
3. The Google Cloud project `project-de797d2c-d239-47fa-814` has the Drive API enabled and service account `akeem-trial-poster@project-de797d2c-d239-47fa-814.iam.gserviceaccount.com`. GitHub Actions uses Workload Identity Federation rather than a JSON key. Share the existing `finished-reels` Drive folder with that account as Viewer and the private queue and report files as Editor. Use the **file ID** of each finished video, not its filename.
4. This code is proposed in the `codex/trial-reel-machine` branch of `pixelfix144/aleemfinds`, with the workflow at `.github/workflows/trial-reels.yml`. In **Settings → Secrets and variables → Actions**, add these repository **secrets**:

   | Secret | Value |
   | --- | --- |
   | `INSTAGRAM_USER_ID` | Instagram professional account ID |
   | `ACCESS_TOKEN` | Meta access token |
   | `QUEUE_DRIVE_FILE_ID` | ID of the private Google Drive `queue.json` |
   | `REPORT_DRIVE_FILE_ID` | ID of the private Google Drive `trial_review.md` |

   Add repository variable `WIF_PROVIDER` with the full Workload Identity Provider resource name. The workflow requests GitHub OIDC tokens for this repository and impersonates the service account; no Google key is stored in GitHub.
5. Keep the repository variable `POSTING_ENABLED` unset until you have inspected the private queue, account settings, and a read-only connection check. Set it to `true` to enable live posting. The workflow is skipped otherwise.

Run `python poster.py doctor` with `INSTAGRAM_USER_ID` and `ACCESS_TOKEN` supplied locally and Google Application Default Credentials configured to check account and Drive API access without posting. This does not prove Trial Reel publishing permission; verify that with one approved test Reel.

## Queue a Reel

Use a timestamp with an explicit timezone. For example:

```powershell
python poster.py enqueue --title "Travel iron hook A" --drive-file-id "YOUR_DRIVE_FILE_ID" --video-url "https://temporary-media.example/reel.mp4" --caption "Your caption here" --at "2027-01-05T15:00:00-05:00" --duration-seconds 25
```

Set `QUEUE_DRIVE_FILE_ID` and Google Application Default Credentials locally before enqueueing. The command updates the private Drive queue; do not commit the local queue. The `video_url` must return the MP4 bytes directly to Meta at posting time. A normal Drive sharing URL does not meet that requirement. The scheduled workflow will pick up an item only after publishing is re-enabled. The report is stored in the private Drive state folder.

If a run stops while publishing, the job will **not** retry automatically because that could make a duplicate post. Check Instagram first. If it was published, record the verified media ID with `python poster.py reconcile --id QUEUE_ID --media-id INSTAGRAM_MEDIA_ID`; if it was not, inspect the failed run before manually resetting the item.

## Review and iterate

Read the report after 48 hours. A high early skip rate suggests testing a clearer first three seconds; weak interaction compared with your own trials suggests revising the payoff or call to action. Treat these as prompts to inspect the Reel, not as a promise of performance. To test a revision, export a distinct cut, upload it to Drive, and enqueue its new file ID. To graduate a winner, use **View insights → Share to everyone** in the Instagram app.

Meta documentation: [Content Publishing](https://developers.facebook.com/documentation/instagram-platform/content-publishing), [Media Insights](https://developers.facebook.com/documentation/instagram-platform/reference/instagram-media/insights), [Trial Reels eligibility and graduation](https://www.facebook.com/help/instagram/1013292530224018/).

