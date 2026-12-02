"""GitLab REST API v4 client for creating Merge Requests."""

from __future__ import annotations

import httpx

from bugfix_workflow.config import Settings


class GitLabClientError(RuntimeError):
    """Raised when a GitLab API request fails."""


class GitLabClient:
    """Synchronous client for self-hosted GitLab v4 API."""

    def __init__(
        self,
        settings: Settings,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 20.0,
    ) -> None:
        self.settings = settings
        self.base_url = settings.gitlab_base_url.rstrip("/")
        self.project_encoded = settings.gitlab_project_encoded

        headers: dict[str, str] = {"Accept": "application/json"}
        if settings.gitlab_private_token:
            headers["PRIVATE-TOKEN"] = settings.gitlab_private_token

        self._client = httpx.Client(
            base_url=self.base_url,
            headers=headers,
            transport=transport,
            timeout=timeout,
            follow_redirects=True,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> GitLabClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def create_or_update_merge_request(
        self,
        source_branch: str,
        target_branch: str,
        title: str,
        description: str,
        remove_source_branch: bool = True,
    ) -> tuple[str, int]:
        """Create an MR, or return the existing open MR if one already exists for source_branch."""
        endpoint = f"/api/v4/projects/{self.project_encoded}/merge_requests"
        resp = self._client.post(
            endpoint,
            json={
                "source_branch": source_branch,
                "target_branch": target_branch,
                "title": title,
                "description": description,
                "remove_source_branch": remove_source_branch,
            },
        )
        if resp.status_code == 409:
            existing = self._client.get(
                endpoint,
                params={"source_branch": source_branch, "state": "opened"},
            )
            if existing.is_error:
                raise GitLabClientError(
                    f"GitLab MR conflict lookup failed ({existing.status_code}): {existing.text[:300]}"
                )
            items = existing.json()
            if items:
                first = items[0]
                return first["web_url"], int(first["iid"])
            raise GitLabClientError(f"GitLab returned 409 conflict but no open MR found for {source_branch}")

        if resp.is_error:
            raise GitLabClientError(
                f"GitLab MR creation failed ({resp.status_code}): {resp.text[:300]}"
            )
        data = resp.json()
        return data["web_url"], int(data["iid"])
