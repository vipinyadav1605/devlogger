import logging
from datetime import datetime, timedelta, timezone as dt_timezone

import requests
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import GitHubRepository, GitHubCommit, GitHubContribution, Profile

logger = logging.getLogger(__name__)


class GitHubAPIError(Exception):
    """Raised when the GitHub API cannot be reached or returns an error."""

    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


class GitHubRateLimitError(GitHubAPIError):
    """Raised when the GitHub API rate limit has been exhausted."""

    def __init__(self, message, reset_at=None):
        super().__init__(message, status_code=429)
        self.reset_at = reset_at


class GitHubService:
    BASE_URL = "https://api.github.com"
    PER_PAGE = 100
    # Safety cap on pages per endpoint. GitHub itself caps the search API at
    # 1000 results and the events API at 300 events.
    MAX_PAGES = 10

    def __init__(self, username, access_token=None, timeout=None):
        self.username = username
        self.timeout = timeout or getattr(settings, "GITHUB_API_TIMEOUT", 10)
        self.session = requests.Session()
        self.session.headers.update({
            'Accept': 'application/vnd.github+json',
            'X-GitHub-Api-Version': '2022-11-28',
        })
        if access_token:
            self.session.headers['Authorization'] = f'Bearer {access_token}'

    # ------------------------------------------------------------------ HTTP
    def _check_rate_limit(self, response):
        remaining = response.headers.get('X-RateLimit-Remaining')
        reset = response.headers.get('X-RateLimit-Reset')
        reset_at = None
        if reset and reset.isdigit():
            reset_at = datetime.fromtimestamp(int(reset), tz=dt_timezone.utc)

        is_rate_limited = response.status_code == 429 or (
            response.status_code == 403 and remaining == '0'
        )
        if is_rate_limited:
            when = reset_at.isoformat() if reset_at else 'later'
            logger.warning("GitHub rate limit exceeded for %s; resets at %s", self.username, when)
            raise GitHubRateLimitError(
                f"GitHub API rate limit exceeded. Try again after {when}.",
                reset_at=reset_at,
            )
        return remaining

    def _get(self, url, params=None):
        try:
            response = self.session.get(url, params=params, timeout=self.timeout)
        except requests.exceptions.Timeout as exc:
            logger.warning("GitHub request timed out: %s", url)
            raise GitHubAPIError("GitHub API request timed out.") from exc
        except requests.exceptions.RequestException as exc:
            logger.warning("GitHub request failed: %s (%s)", url, exc)
            raise GitHubAPIError("Could not reach the GitHub API.") from exc

        self._check_rate_limit(response)

        if response.status_code == 404:
            raise GitHubAPIError(f"GitHub user '{self.username}' was not found.", status_code=404)
        if response.status_code == 401:
            raise GitHubAPIError("GitHub rejected the access token (401). Update it in your profile.", status_code=401)
        if not response.ok:
            logger.warning("GitHub API error %s for %s", response.status_code, url)
            raise GitHubAPIError(
                f"GitHub API returned HTTP {response.status_code}.",
                status_code=response.status_code,
            )
        return response

    def _get_paginated(self, url, params=None, items_key=None):
        """Follow the `Link: rel="next"` header and collect every page."""
        params = dict(params or {})
        params.setdefault('per_page', self.PER_PAGE)
        results = []

        for _ in range(self.MAX_PAGES):
            response = self._get(url, params=params)
            data = response.json()
            page_items = data.get(items_key, []) if items_key else data
            results.extend(page_items)

            next_url = response.links.get('next', {}).get('url')
            if not next_url or not page_items:
                break
            remaining = response.headers.get('X-RateLimit-Remaining')
            if remaining is not None and remaining.isdigit() and int(remaining) <= 1:
                logger.warning("Stopping GitHub pagination early: rate limit almost exhausted")
                break
            # The next URL already contains every query parameter.
            url, params = next_url, None
        return results

    # ------------------------------------------------------------- endpoints
    def fetch_user_repos(self):
        """Fetch all of the user's public repositories (all pages)."""
        url = f"{self.BASE_URL}/users/{self.username}/repos"
        return self._get_paginated(url, {'sort': 'updated', 'type': 'all'})

    def fetch_user_commits(self, days=30):
        """Fetch commits authored in the last N days (search API, all pages)."""
        since = (timezone.now() - timedelta(days=days)).date().isoformat()
        url = f"{self.BASE_URL}/search/commits"
        params = {
            'q': f'author:{self.username} committer-date:>={since}',
            'sort': 'committer-date',
            'order': 'desc',
        }
        return self._get_paginated(url, params, items_key='items')

    def fetch_user_events(self):
        """Fetch recent public events (GitHub keeps at most 300 / 90 days)."""
        url = f"{self.BASE_URL}/users/{self.username}/events"
        return self._get_paginated(url)

    def get_contribution_calendar(self, days=365, events=None):
        """Return {iso_date: contribution_count} for the last `days` days (UTC)."""
        if events is None:
            events = self.fetch_user_events()

        end_date = timezone.now().date()
        start_date = end_date - timedelta(days=days)
        contributions = {}

        current_date = start_date
        while current_date <= end_date:
            contributions[current_date.isoformat()] = 0
            current_date += timedelta(days=1)

        for event in events:
            if event.get('type') not in ('PushEvent', 'CreateEvent', 'PullRequestEvent'):
                continue
            try:
                event_date = datetime.strptime(event['created_at'], '%Y-%m-%dT%H:%M:%SZ').date()
            except (KeyError, TypeError, ValueError):
                continue
            date_key = event_date.isoformat()
            if date_key in contributions:
                if event['type'] == 'PushEvent':
                    contributions[date_key] += event.get('payload', {}).get('size', 1) or 1
                else:
                    contributions[date_key] += 1

        return contributions

    def get_language_stats(self, repos):
        """Calculate language statistics from repositories"""
        languages = {}
        for repo in repos:
            lang = repo.get('language')
            if lang:
                languages[lang] = languages.get(lang, 0) + 1
        return languages


def sync_github_data(user, username, access_token=None):
    """Sync GitHub data for a user.

    Everything is fetched first; if any request fails a GitHubAPIError is
    raised and nothing in the database is changed (previously a failure
    silently overwrote the contribution graph with zeros).
    """
    service = GitHubService(username, access_token)

    repos_data = service.fetch_user_repos()
    commits_data = service.fetch_user_commits(days=90)
    contributions = service.get_contribution_calendar(days=365)

    repo_count = commit_count = contrib_count = 0

    with transaction.atomic():
        for repo_data in repos_data:
            try:
                GitHubRepository.objects.update_or_create(
                    user=user,
                    full_name=repo_data['full_name'],
                    defaults={
                        'name': repo_data['name'],
                        'description': repo_data.get('description') or '',
                        'html_url': repo_data['html_url'],
                        'language': repo_data.get('language'),
                        'stargazers_count': repo_data.get('stargazers_count', 0),
                        'forks_count': repo_data.get('forks_count', 0),
                        'open_issues_count': repo_data.get('open_issues_count', 0),
                        'created_at': repo_data['created_at'],
                        'updated_at': repo_data['updated_at'],
                        'pushed_at': repo_data.get('pushed_at'),
                        'size': repo_data.get('size', 0),
                        'is_private': repo_data.get('private', False),
                        'is_fork': repo_data.get('fork', False),
                    }
                )
                repo_count += 1
            except KeyError as exc:
                logger.warning("Skipping malformed repo payload %s: missing %s", repo_data.get('name'), exc)

        for commit_data in commits_data:
            sha = commit_data.get('sha')
            commit_info = commit_data.get('commit') or {}
            commit_date = (commit_info.get('author') or {}).get('date')
            if not sha or not commit_date:
                logger.warning("Skipping malformed commit payload: %s", sha)
                continue
            GitHubCommit.objects.update_or_create(
                user=user,
                sha=sha,
                defaults={
                    'message': commit_info.get('message', ''),
                    'repository': (commit_data.get('repository') or {}).get('full_name', 'Unknown'),
                    'commit_date': commit_date,
                    'total_changes': 0,  # Would need an extra API call per commit
                }
            )
            commit_count += 1

        for date_str, count in contributions.items():
            GitHubContribution.objects.update_or_create(
                user=user,
                date=datetime.strptime(date_str, '%Y-%m-%d').date(),
                defaults={'count': count}
            )
            contrib_count += 1

        Profile.objects.filter(user=user).update(last_github_sync=timezone.now())

    logger.info("GitHub sync for %s: %s repos, %s commits", username, repo_count, commit_count)
    return {
        'repos': repo_count,
        'commits': commit_count,
        'contributions': contrib_count,
        'language_stats': service.get_language_stats(repos_data),
    }
