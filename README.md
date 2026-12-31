# Schoolutionary auto-poster (GitHub Actions)

This repository runs the scheduled poster for:

- Facebook Page: **Schoolutionary** (ID 1440305545831335)
- Instagram: **@schoolutionary** (ID 17841444016038570)

It runs completely in GitHub Actions; it does **not** need any Mac to be on.

## How it works

- `.github/workflows/poster-scheduler.yml` is triggered **only at the exact
  scheduled times of approved posts** (plus a manual "Run workflow" button).
  There is no recurring 5-minute polling.
- A cron entry is added for each queued post's date/time, converted from
  `Asia/Karachi` (UTC+5) to UTC. GitHub's cron has no year field, so an old
  date-specific entry can fire again the following year; it simply finds
  nothing due and publishes nothing (and is removed when the schedule is
  refreshed).
- It runs `python poster.py due`.
- Due posts are published to the Page and Instagram.
- Images are committed to `social-media/images/` and served from
  `raw.githubusercontent.com` (public, no login).
- Per-post results are saved in `.state/*.json` and committed back by the workflow,
  so a post is never published twice.
- A monthly keepalive workflow makes a small commit so GitHub does not disable
  scheduled workflows after 60 days of repository inactivity. It does not
  publish anything.

## Required GitHub secret

Only one secret is needed, in **Settings → Secrets and variables → Actions**:

- **Name:** `PAGE_ACCESS_TOKEN`
- **Value:** the Meta Page access token from the local setup.

Everything else (Page ID, Instagram ID, repo name, timezone) is configured in the
workflow file. The workflow uses the automatic `GITHUB_TOKEN` to save state and
commit media; the workflow's `permissions: contents: write` grants it access.

## Adding a post

Create a folder under `posts/`:

```text
posts/my-post/
├── schedule.txt   # YYYY-MM-DD HH:MM in Asia/Karachi time
├── caption.txt    # caption / hashtags
├── targets.txt    # optional: fb, ig (default: both)
├── type.txt       # optional for Instagram videos: reel (default) or video
└── photo.jpg      # or video.mp4 / video.mov
```

Commit and push to `main`. The scheduler will publish it when due. You can also
run the workflow manually: **Actions → Auto-poster scheduler → Run workflow**.

For images, use JPEG under 8 MB (square 1080×1080 or portrait 1080×1350 recommended).
Videos: `.mp4` or `.mov`.

## Important notes

- This is a **public** repository, so the scheduler code and any queued future posts
  are visible in this repo. Published posts are public anyway.
- GitHub Actions schedules can be delayed by GitHub (often 5–15 minutes). The poster
  waits up to 2 hours (`LATE_WINDOW_MINUTES=120`) to catch a delayed run.
- Never commit a `.env` file, Page token, App Secret, or GitHub token to this repo.
  Secrets belong in repository secrets.
- Media is stored in this repo; GitHub recommends keeping a repo under ~1 GB.
