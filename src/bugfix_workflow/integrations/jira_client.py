"""Jira Server REST API v2 client with multimodal image attachment support."""

from __future__ import annotations

import base64
from typing import Any
from urllib.parse import urlparse

import httpx

from bugfix_workflow.config import Settings
from bugfix_workflow.models import BugInput, ImageInput, JiraIssueSummary

SUPPORTED_IMAGE_MIMES = {
    "image/png",
    "image/jpeg",
    "image/jpg",
    "image/webp",
    "image/gif",
}
MAX_IMAGE_BYTES = 5 * 1024 * 1024  # 5 MB
MAX_IMAGES = 5


class JiraClientError(RuntimeError):
    """Raised when a Jira API request fails."""


class JiraClient:
    """Synchronous client for self-hosted Jira Server / Data Center v2."""

    def __init__(
        self,
        settings: Settings,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 20.0,
    ) -> None:
        self.settings = settings
        self.base_url = settings.jira_base_url.rstrip("/")

        headers: dict[str, str] = {"Accept": "application/json"}
        auth: tuple[str, str] | None = None
        if settings.jira_auth_type == "pat":
            if settings.jira_token:
                headers["Authorization"] = f"Bearer {settings.jira_token}"
        elif settings.jira_username and settings.jira_password:
            auth = (settings.jira_username, settings.jira_password)

        self._client = httpx.Client(
            base_url=self.base_url,
            headers=headers,
            auth=auth,
            transport=transport,
            timeout=timeout,
            follow_redirects=True,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> JiraClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def test_connection(self) -> dict[str, str]:
        """Verify Jira credentials against /rest/api/2/myself."""
        try:
            resp = self._client.get("/rest/api/2/myself")
        except httpx.HTTPError as exc:
            raise JiraClientError(f"无法连接 Jira 服务: {exc}") from exc

        if resp.status_code in (401, 403):
            raise JiraClientError("认证失败（401/403），请检查 Jira 账号密码或 PAT Token")
        if resp.is_error:
            raise JiraClientError(f"Jira 连接失败 ({resp.status_code}): {resp.text[:300]}")

        data = resp.json()
        return {
            "name": str(data.get("name") or ""),
            "display_name": str(data.get("displayName") or data.get("name") or ""),
            "email": str(data.get("emailAddress") or ""),
        }

    def get_quick_filter_jql(self) -> str | None:
        """Fetch JQL of the configured Agile quick filter; return None if unavailable."""
        if self.settings.jira_board_id <= 0 or self.settings.jira_quick_filter_id <= 0:
            return None
        url = f"/rest/agile/1.0/board/{self.settings.jira_board_id}/quickfilter/{self.settings.jira_quick_filter_id}"
        try:
            resp = self._client.get(url)
        except httpx.HTTPError:
            return None
        if resp.status_code in (403, 404):
            return None
        if resp.is_error:
            return None
        data = resp.json()
        query = (data.get("query") or "").strip()
        return query or None

    def _build_my_issues_jql(self) -> str:
        clean_key = self.settings.jira_project_key.strip()
        if not clean_key:
            raise JiraClientError("未配置 Jira 项目 Key (JIRA_PROJECT_KEY)，无法查询问题列表")
        project_clause = f"project = {clean_key}"
        quick_jql = self.get_quick_filter_jql()
        if quick_jql:
            return f"({project_clause}) AND ({quick_jql}) ORDER BY updated DESC"
        return (
            f"{project_clause} AND assignee = currentUser() "
            "AND statusCategory != Done ORDER BY updated DESC"
        )

    def list_my_issues(self, max_results: int = 30) -> list[JiraIssueSummary]:
        """List open issues assigned to current user in the configured project."""
        jql = self._build_my_issues_jql()
        resp = self._client.get(
            "/rest/api/2/search",
            params={
                "jql": jql,
                "maxResults": max_results,
                "fields": "summary,status,priority,assignee,updated,issuetype,attachment",
            },
        )
        if resp.is_error:
            raise JiraClientError(f"Jira search failed ({resp.status_code}): {resp.text[:300]}")

        payload = resp.json()
        issues: list[JiraIssueSummary] = []
        for item in payload.get("issues", []):
            fields = item.get("fields") or {}
            attachments = fields.get("attachment") or []
            img_cnt = sum(
                1 for att in attachments if (att.get("mimeType") or "").lower() in SUPPORTED_IMAGE_MIMES
            )
            key = item["key"]
            issues.append(
                JiraIssueSummary(
                    key=key,
                    summary=fields.get("summary") or "",
                    status=(fields.get("status") or {}).get("name") or "",
                    priority=(fields.get("priority") or {}).get("name") or "",
                    assignee=((fields.get("assignee") or {}).get("displayName")) or "",
                    updated=fields.get("updated") or "",
                    issue_type=(fields.get("issuetype") or {}).get("name") or "",
                    url=f"{self.base_url}/browse/{key}",
                    image_count=img_cnt,
                )
            )
        return issues

    def _is_same_origin(self, url: str) -> bool:
        parsed_url = urlparse(url)
        if not parsed_url.netloc:
            return True
        parsed_base = urlparse(self.base_url)
        return (
            parsed_url.scheme.lower() == parsed_base.scheme.lower()
            and parsed_url.netloc.lower() == parsed_base.netloc.lower()
        )

    def _download_attachment(self, url: str) -> bytes | None:
        def _stream_read(client: httpx.Client) -> bytes | None:
            with client.stream("GET", url) as resp:
                if resp.is_error:
                    return None
                content_len = resp.headers.get("content-length")
                if content_len and content_len.isdigit() and int(content_len) > MAX_IMAGE_BYTES:
                    return None
                chunks: list[bytes] = []
                total = 0
                for chunk in resp.iter_bytes():
                    total += len(chunk)
                    if total > MAX_IMAGE_BYTES:
                        return None
                    chunks.append(chunk)
                return b"".join(chunks)

        try:
            if self._is_same_origin(url):
                return _stream_read(self._client)
            with httpx.Client(timeout=self._client.timeout, follow_redirects=False) as anon_client:
                return _stream_read(anon_client)
        except httpx.HTTPError:
            return None

    def get_issue_as_bug_input(self, issue_key: str) -> BugInput:
        """Fetch full Jira issue details, comments, and image attachments."""
        resp = self._client.get(
            f"/rest/api/2/issue/{issue_key}",
            params={"expand": "renderedFields"},
        )
        if resp.is_error:
            raise JiraClientError(
                f"Failed to fetch Jira issue {issue_key} ({resp.status_code}): {resp.text[:300]}"
            )

        data: dict[str, Any] = resp.json()
        fields = data.get("fields") or {}
        comments_raw = ((fields.get("comment") or {}).get("comments")) or []
        comments: list[str] = []
        for c in comments_raw[-10:]:
            author = ((c.get("author") or {}).get("displayName")) or "unknown"
            body = (c.get("body") or "").strip()
            if body:
                comments.append(f"[{author}]: {body}")

        images: list[ImageInput] = []
        for att in fields.get("attachment") or []:
            if len(images) >= MAX_IMAGES:
                break
            mime = (att.get("mimeType") or "").lower()
            if mime not in SUPPORTED_IMAGE_MIMES:
                continue
            size = att.get("size") or 0
            if size > MAX_IMAGE_BYTES:
                continue
            content_url = att.get("content")
            if not content_url:
                continue
            raw_bytes = self._download_attachment(content_url)
            if not raw_bytes:
                continue
            normalized_mime = "image/jpeg" if mime == "image/jpg" else mime
            images.append(
                ImageInput(
                    filename=att.get("filename") or f"attachment_{len(images) + 1}.png",
                    mime_type=normalized_mime,
                    data_base64=base64.b64encode(raw_bytes).decode("ascii"),
                )
            )

        return BugInput(
            source="jira",
            issue_key=data.get("key") or issue_key,
            title=fields.get("summary") or issue_key,
            description=(fields.get("description") or "").strip(),
            comments=comments,
            labels=list(fields.get("labels") or []),
            images=images,
            issue_url=f"{self.base_url}/browse/{data.get('key') or issue_key}",
        )

    def add_comment(self, issue_key: str, body: str) -> None:
        """Post a comment back to the Jira issue."""
        resp = self._client.post(
            f"/rest/api/2/issue/{issue_key}/comment",
            json={"body": body},
        )
        if resp.is_error:
            raise JiraClientError(
                f"Failed to comment on {issue_key} ({resp.status_code}): {resp.text[:300]}"
            )
