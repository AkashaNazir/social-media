from __future__ import annotations

import getpass
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import ConfigError, load_config, update_env_file
from .github_host import GitHubHost
from .meta import PostingError, graph_call

REQUIRED_PERMISSIONS = [
    "pages_show_list",
    "pages_read_engagement",
    "pages_manage_posts",
    "instagram_basic",
    "instagram_content_publish",
]


def _pick_page(pages: List[Dict[str, Any]], hint: Optional[str]) -> Dict[str, Any]:
    if hint:
        for page in pages:
            if str(page.get("id")) == hint:
                return page
        raise ConfigError(f"No Page with ID {hint} was returned for this user.")
    if len(pages) == 1:
        return pages[0]
    print("Facebook Pages you manage:")
    for index, page in enumerate(pages, start=1):
        ig = page.get("instagram_business_account") or {}
        ig_text = f" -> IG @{ig.get('username')}" if ig.get("username") else ""
        print(f"  {index}. {page.get('name')} (ID {page.get('id')}){ig_text}")
    while True:
        raw = input("Choose a Page by number: ").strip()
        if raw.isdigit() and 1 <= int(raw) <= len(pages):
            return pages[int(raw) - 1]
        print("Enter one of the numbers shown.")


def _print_header() -> None:
    print(
        """
Connect your Facebook Page + Instagram account
----------------------------------------------
You need a short-lived User Access Token from Meta's Graph API Explorer.

Before generating it:
  1. Open https://developers.facebook.com/tools/explorer
  2. Select your Meta app.
  3. Choose "User Token" and add these permissions:
       pages_show_list, pages_read_engagement, pages_manage_posts,
       instagram_basic, instagram_content_publish
     (add business_management, and if needed ads_read, when the Page belongs
      to a Business Manager portfolio)
  4. Click "Generate Access Token", log in as a Page admin, and copy the token.

Keep the app in Development mode. Your own accounts do not need App Review.
The token and app secret are not printed and are not saved.
""".strip()
    )
    print()


CLOUDINARY_INSTRUCTIONS = """
Cloudinary setup (free tier)
----------------------------
1. Create an account at https://cloudinary.com and open the Console.
2. Copy your "Cloud name" from the dashboard.
3. Go to Settings -> Upload -> Upload presets -> Add upload preset.
   Name it (for example) autoposter and set Signing Mode to "Unsigned".
   Leave formats unrestricted so videos can be uploaded as a fallback.
4. Paste the cloud name and preset name below.
""".strip()


def _prompt_and_save_cloudinary(cfg: Any) -> int:
    print(CLOUDINARY_INSTRUCTIONS)
    print()
    cloud_name = input("Cloudinary cloud name: ").strip()
    preset = input("Cloudinary unsigned upload preset name: ").strip()
    if not cloud_name or not preset:
        print("Cloud name and preset are both required.", file=sys.stderr)
        return 1
    update_env_file(
        cfg.env_path,
        {
            "MEDIA_HOST": "cloudinary",
            "CLOUDINARY_CLOUD_NAME": cloud_name,
            "CLOUDINARY_UPLOAD_PRESET": preset,
        },
    )
    print("Saved Cloudinary settings.")
    return 0


def configure_cloudinary_interactively(root: Optional[Path] = None) -> int:
    cfg = load_config(root)
    if cfg.cloudinary_cloud_name and (
        cfg.cloudinary_upload_preset
        or (cfg.cloudinary_api_key and cfg.cloudinary_api_secret)
    ):
        if cfg.media_host != "cloudinary":
            update_env_file(cfg.env_path, {"MEDIA_HOST": "cloudinary"})
            print("Cloudinary is already configured; media host switched to Cloudinary.")
        else:
            print("Cloudinary is already configured.")
        return 0
    if not sys.stdin.isatty():
        print(
            "Cloudinary setup needs an interactive terminal "
            "(run ./ap setup-cloudinary).",
            file=sys.stderr,
        )
        return 1
    return _prompt_and_save_cloudinary(cfg)


GITHUB_INSTRUCTIONS = """
GitHub media hosting setup (free)
---------------------------------
1. Sign in at https://github.com (create a free account if needed).
2. Create a new repository for post media, for example "social-media".
   - Set it to PUBLIC. Meta's servers must be able to fetch the media without
     logging in, and private repos cannot be used for this.
   - Tick "Add a README file" so the repository has an initial commit.
3. Create a fine-grained access token:
   GitHub avatar -> Settings -> Developer settings ->
   Personal access tokens -> Fine-grained tokens -> Generate new token.
   - Repository access: Only select repositories -> choose your media repo.
   - Repository permissions -> Contents: Read and write.
   - Set an expiry you are comfortable with; you can rerun this setup later.
   - Generate and copy the token (starts with github_pat_...).
4. Enter the repository and paste the token below.

The token is stored only in .env (mode 600), never printed, and used only to
commit media to this repository. Keep the repo public; posts are public anyway.
""".strip()


def _normalize_repo(value: str) -> str:
    repo = value.strip()
    for prefix in (
        "https://github.com/",
        "http://github.com/",
        "https://www.github.com/",
        "github.com/",
    ):
        if repo.lower().startswith(prefix):
            repo = repo[len(prefix):]
            break
    repo = repo.strip("/")
    if repo.lower().endswith(".git"):
        repo = repo[:-4]
    return repo


def _prompt_and_save_github(cfg: Any) -> int:
    print(GITHUB_INSTRUCTIONS)
    print()
    repo = _normalize_repo(input("GitHub repository (owner/repo): "))
    token = getpass.getpass("GitHub fine-grained token (hidden): ").strip()
    if not repo or not token:
        print("Repository and token are both required.", file=sys.stderr)
        return 1
    media_dir = cfg.github_media_dir or "social-media"
    test_cfg = replace(
        cfg,
        media_host="github",
        github_token=token,
        github_repo=repo,
        github_branch="",
        github_media_dir=media_dir,
    )
    print("Checking the repository and token...")
    try:
        host = GitHubHost(test_cfg)
        info = host.check()
        host.check_write()
    except (PostingError, ConfigError) as exc:
        print(f"GitHub check failed: {exc}", file=sys.stderr)
        return 1
    branch = str(info.get("branch") or "")
    update_env_file(
        cfg.env_path,
        {
            "MEDIA_HOST": "github",
            "GITHUB_TOKEN": token,
            "GITHUB_REPO": f"{info.get('owner')}/{info.get('repo')}",
            "GITHUB_BRANCH": branch,
            "GITHUB_MEDIA_DIR": media_dir,
        },
    )
    print(
        f"Saved GitHub hosting: {info.get('owner')}/{info.get('repo')} "
        f"(public, branch {branch}, folder {media_dir}/)."
    )
    print("Next: ./ap host-test ~/path/to/a/photo.jpg")
    return 0


def configure_github_interactively(root: Optional[Path] = None) -> int:
    cfg = load_config(root)
    if not sys.stdin.isatty():
        print(
            "GitHub setup needs an interactive terminal "
            "(run ./ap setup-github).",
            file=sys.stderr,
        )
        return 1
    if not cfg.github_errors():
        if cfg.media_host != "github":
            update_env_file(cfg.env_path, {"MEDIA_HOST": "github"})
            print("GitHub is already configured; media host switched to GitHub.")
            return 0
        answer = input(
            f"GitHub is already configured ({cfg.github_repo}). "
            "Replace the repo/token? [y/N] "
        ).strip().lower()
        if answer not in {"y", "yes"}:
            return 0
    return _prompt_and_save_github(cfg)


def run_setup(root: Optional[Path] = None, page_id_hint: Optional[str] = None) -> int:
    cfg = load_config(root)
    if not sys.stdin.isatty():
        print("Setup needs an interactive terminal (run ./ap setup).", file=sys.stderr)
        return 1
    _print_header()
    app_id = input("Meta App ID: ").strip()
    app_secret = getpass.getpass("Meta App Secret (hidden): ").strip()
    short_token = getpass.getpass("Short-lived User Access Token (hidden): ").strip()
    if not app_id or not app_secret or not short_token:
        print("App ID, App Secret, and token are all required.", file=sys.stderr)
        return 1

    print("Exchanging the short-lived token for a long-lived user token...")
    try:
        exchanged = graph_call(
            cfg.api_version,
            "GET",
            "/oauth/access_token",
            {
                "grant_type": "fb_exchange_token",
                "client_id": app_id,
                "client_secret": app_secret,
                "fb_exchange_token": short_token,
            },
            timeout=60,
        )
    except PostingError as exc:
        print(f"Token exchange failed: {exc}", file=sys.stderr)
        return 1
    long_user_token = exchanged.get("access_token")
    if not long_user_token:
        print(
            "Meta did not return a long-lived user token. Check the App ID, "
            "App Secret, and that the token is a valid User token.",
            file=sys.stderr,
        )
        return 1

    try:
        permissions = graph_call(
            cfg.api_version,
            "GET",
            "/me/permissions",
            token=long_user_token,
        )
        granted = {
            str(item.get("permission"))
            for item in permissions.get("data", [])
            if item.get("status") == "granted"
        }
        missing = [name for name in REQUIRED_PERMISSIONS if name not in granted]
        if missing:
            print(
                "Warning: these permissions were not granted: "
                + ", ".join(missing)
                + ". Regenerate the token with them to avoid publishing errors."
            )
    except PostingError as exc:
        print(f"Warning: could not verify permissions: {exc}")

    print("Looking up your Pages...")
    try:
        accounts = graph_call(
            cfg.api_version,
            "GET",
            "/me/accounts",
            {
                "fields": (
                    "id,name,access_token,"
                    "instagram_business_account{id,username}"
                ),
                "limit": "100",
            },
            token=long_user_token,
        )
    except PostingError as exc:
        print(f"Could not list your Pages: {exc}", file=sys.stderr)
        return 1
    pages = accounts.get("data") or []
    if not pages:
        print(
            "No Facebook Pages were returned. Check that pages_show_list was "
            "granted and that you are an admin of the Page.",
            file=sys.stderr,
        )
        return 1

    page = _pick_page(pages, page_id_hint)
    page_token = page.get("access_token")
    if not page_token:
        print(
            "The selected Page did not return a Page access token. Re-generate "
            "the token with pages_show_list and try again.",
            file=sys.stderr,
        )
        return 1
    ig = page.get("instagram_business_account") or {}
    ig_id = str(ig.get("id") or "")
    updates = {
        "FB_PAGE_ID": str(page.get("id") or ""),
        "PAGE_ACCESS_TOKEN": str(page_token),
        "IG_USER_ID": ig_id,
    }
    update_env_file(cfg.env_path, updates)
    print(f"\nSaved Page: {page.get('name')} (ID {updates['FB_PAGE_ID']})")
    if ig_id:
        print(f"Linked Instagram: @{ig.get('username')} (ID {ig_id})")
    else:
        print(
            "Warning: this Page has no linked Instagram professional account. "
            "Instagram posts will fail until you link one and run setup again."
        )

    # Offer the selected media host setup if it is still missing.
    try:
        refreshed = load_config(root)
        print()
        if refreshed.media_host == "github":
            if refreshed.github_errors():
                print(
                    "Instagram image posts need a public URL. GitHub hosting "
                    "is selected for this."
                )
                answer = input("Configure GitHub hosting now? [Y/n] ").strip().lower()
                if answer in {"", "y", "yes"}:
                    _prompt_and_save_github(refreshed)
                else:
                    print("Skipped. Run ./ap setup-github later.")
            else:
                print(f"GitHub hosting is configured ({refreshed.github_repo}).")
        elif refreshed.cloudinary_errors():
            print(
                "Instagram image posts need a public URL. Cloudinary's free tier "
                "handles this."
            )
            answer = input("Configure Cloudinary now? [Y/n] ").strip().lower()
            if answer in {"", "y", "yes"}:
                _prompt_and_save_cloudinary(refreshed)
            else:
                print("Skipped. Run ./ap setup-cloudinary later when you have the values.")
    except ConfigError as exc:
        print(f"Warning: {exc}")

    print(
        """
Next steps:
  ./ap doctor                         # verify the connection
  ./ap setup-github                   # media hosting, if not configured yet
  ./ap host-test IMAGE                # test a media upload
  ./ap new --help                     # create a post folder
  ./ap list                           # see scheduled posts

Scheduler: this project is moving to GitHub Actions (cloud), so it can run
without this Mac. Do not install the old Mac launchd scheduler; see
cloud/README.md in the project folder.
""".rstrip()
    )
    return 0
