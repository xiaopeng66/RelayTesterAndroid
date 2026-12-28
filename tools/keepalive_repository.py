#!/usr/bin/env python3
"""Keep the repository active so GitHub does not disable the scheduled workflows.

GitHub switches scheduled workflows off in a public repository after 60 days without
repository activity. Successful runs, release uploads and issue comments do not count:
only commits do. So the daily publish workflow checks the age of the default branch's
newest commit and, once it reaches --max-age-days (default 30), pushes a single empty
commit to the default branch.

Why 30 days: it leaves a full 30-day margin against dropped or delayed scheduled runs.
Why an empty commit: it changes no file and no build input, while still being a real
commit on the default branch. It is pushed with the run's own short-lived GITHUB_TOKEN;
pushes made with that token do not trigger `verify-app.yml`, so keeping the schedule
alive costs no Android CI. No stored PAT and no third-party action is involved.

A human push that lands while this runs makes the push non-fast-forward. Every attempt
re-fetches the branch tip and re-decides, so the next attempt is normally a no-op (the
new tip is fresh), or commits on top of the new tip if it is still stale.

Usage:
    python tools/keepalive_repository.py --dry-run
    python tools/keepalive_repository.py --branch main --max-age-days 30

Token: GITHUB_TOKEN, or the first line of E:/AI/Zcode/tmp/.ghtoken for HTTPS GitHub
remotes (see publish_bank.read_token). Local/test remotes need no token.
"""

import argparse
import datetime
import os
import subprocess
import sys
import time
import urllib.parse

COMMIT_NAME = "github-actions[bot]"
COMMIT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"
COMMIT_SUBJECT = "chore: keep scheduled workflows active"
COMMIT_BODY = (
    "GitHub disables scheduled workflows in a public repository after 60 days without\n"
    "repository activity. This empty commit keeps the detection-package update\n"
    "schedule alive until the next real change."
)
DEFAULT_BRANCH = "main"
DEFAULT_MAX_AGE_DAYS = 30
DEFAULT_ATTEMPTS = 3


class GitError(RuntimeError):
    """A git command failed; the message is its stderr, already shown to the caller."""


def git(arguments, cwd=None):
    """Run git, returning stdout. Raises GitError with git's own message on failure."""
    env = dict(os.environ)
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    result = subprocess.run(
        ["git", *arguments], cwd=cwd, env=env,
        text=True, encoding="utf-8", errors="replace", capture_output=True,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"
        raise GitError(detail)
    return result.stdout


def branch_tip_epoch(cwd, remote, branch):
    """Fetch the tip of [branch] and return its committer Unix timestamp."""
    ref = f"refs/heads/{branch}"
    git(["-C", cwd, "fetch", "--quiet", "--depth", "1", remote, ref])
    output = git(["-C", cwd, "log", "-1", "--format=%ct", "FETCH_HEAD"]).strip()
    return int(output)


def should_keepalive(last_epoch, now_epoch, max_age_days):
    """True when the newest commit is at least max_age_days old (clock skew is fresh)."""
    return now_epoch - last_epoch >= max_age_days * 86400


def authenticated_url(url, token):
    """Put the token into an HTTP(S) remote URL; leave local/file remotes untouched.

    GitHub's git smart HTTP accepts any username with a token as password; the standard
    x-access-token form works for GITHUB_TOKEN, installation tokens and PATs alike.
    """
    if not token:
        return url
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return url
    userinfo = "x-access-token:" + urllib.parse.quote(token, safe="")
    host = parts.hostname if parts.port is None else f"{parts.hostname}:{parts.port}"
    return urllib.parse.urlunsplit(
        (parts.scheme, f"{userinfo}@{host}", parts.path, parts.query, parts.fragment)
    )


def redact(text, token):
    """Never echo the token if git puts the push URL into its error message."""
    if not token:
        return text
    for secret in {token, urllib.parse.quote(token, safe="")}:
        text = text.replace(secret, "***")
    return text


def create_keepalive_commit(cwd):
    """Check out the fetched tip and add one empty commit on top; return its sha."""
    git(["-C", cwd, "checkout", "--quiet", "--detach", "FETCH_HEAD"])
    message = f"{COMMIT_SUBJECT}\n\n{COMMIT_BODY}\n"
    git([
        "-C", cwd,
        "-c", f"user.name={COMMIT_NAME}",
        "-c", f"user.email={COMMIT_EMAIL}",
        "-c", "commit.gpgSign=false",
        "commit", "--quiet", "--allow-empty", "--no-verify", "-m", message,
    ])
    return git(["-C", cwd, "rev-parse", "HEAD"]).strip()


def push_keepalive(cwd, remote, branch, token):
    """Fast-forward push HEAD to [remote]'s [branch], authenticating when a token is set."""
    url = git(["-C", cwd, "remote", "get-url", remote]).strip()
    target = authenticated_url(url, token)
    try:
        git(["-C", cwd, "push", "--quiet", target, f"HEAD:refs/heads/{branch}"])
    except GitError as error:
        raise GitError(redact(str(error), token)) from None


def read_token():
    """The workflow's GITHUB_TOKEN via publish_bank; None when no token is available."""
    try:
        import publish_bank
    except ImportError:
        return os.environ.get("GITHUB_TOKEN")
    try:
        return publish_bank.read_token()
    except SystemExit:
        return None


def keepalive(cwd, branch=DEFAULT_BRANCH, max_age_days=DEFAULT_MAX_AGE_DAYS,
              attempts=DEFAULT_ATTEMPTS, dry_run=False, token=None,
              remote="origin", now=None):
    """Keep [branch] fresh; returns (acted, one-line summary)."""
    last_error = None
    for attempt in range(1, attempts + 1):
        try:
            last_epoch = branch_tip_epoch(cwd, remote, branch)
        except GitError as error:
            last_error = error
            print(f"读取 {branch} 最新提交失败（第 {attempt}/{attempts} 次）：{error}")
            if attempt < attempts:
                time.sleep(attempt * 5)
            continue
        current = int(now if now is not None else
                      datetime.datetime.now(datetime.timezone.utc).timestamp())
        age_days = (current - last_epoch) / 86400.0
        if not should_keepalive(last_epoch, current, max_age_days):
            summary = f"无需保活：{branch} 最新提交在 {age_days:.1f} 天前（阈值 {max_age_days} 天）"
            print(summary)
            return False, summary
        if dry_run:
            summary = (f"[dry-run] {branch} 最新提交在 {age_days:.1f} 天前，"
                       f"达到 {max_age_days} 天阈值，将推送一个空提交")
            print(summary)
            return True, summary
        try:
            sha = create_keepalive_commit(cwd)
            push_keepalive(cwd, remote, branch, token)
        except GitError as error:
            last_error = error
            print(f"保活提交或推送失败（第 {attempt}/{attempts} 次）：{error}")
            if attempt < attempts:
                time.sleep(attempt * 5)
            continue
        summary = (f"已向 {branch} 推送保活提交 `{sha[:12]}`"
                   f"（此前最新提交在 {age_days:.1f} 天前）")
        print(summary)
        return True, summary
    raise SystemExit(f"保活失败（重试 {attempts} 次）：{last_error}")


def main():
    parser = argparse.ArgumentParser(description="推送空提交，避免 GitHub 因 60 天无活动停用定时工作流")
    parser.add_argument("--branch", default=os.environ.get("GITHUB_DEFAULT_BRANCH", DEFAULT_BRANCH),
                        help=f"默认分支名（默认 {DEFAULT_BRANCH}）")
    parser.add_argument("--max-age-days", type=float, default=DEFAULT_MAX_AGE_DAYS,
                        help=f"最新提交超过这个天数就保活（默认 {DEFAULT_MAX_AGE_DAYS}）")
    parser.add_argument("--attempts", type=int, default=DEFAULT_ATTEMPTS,
                        help=f"最多尝试次数（默认 {DEFAULT_ATTEMPTS}）")
    parser.add_argument("--remote", default="origin", help="git remote 名（默认 origin）")
    parser.add_argument("--cwd", default=".", help="git 工作副本目录（默认当前目录）")
    parser.add_argument("--dry-run", action="store_true", help="只打印是否该保活，不提交不推送")
    args = parser.parse_args()

    token = None if args.dry_run else read_token()
    _, summary = keepalive(
        args.cwd, branch=args.branch, max_age_days=args.max_age_days,
        attempts=args.attempts, dry_run=args.dry_run, token=token, remote=args.remote,
    )
    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        with open(step_summary, "a", encoding="utf-8") as handle:
            handle.write("## 仓库保活（防定时工作流被停用）\n\n")
            handle.write(f"- {summary}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
