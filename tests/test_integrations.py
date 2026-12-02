"""Tests for JiraClient and GitLabClient using httpx.MockTransport."""

import base64

import httpx

from bugfix_workflow.config import Settings
from bugfix_workflow.integrations.gitlab_client import GitLabClient
from bugfix_workflow.integrations.jira_client import JiraClient


def test_jira_list_and_issue_with_image_attachment() -> None:
    png_bytes = b"\x89PNG\r\n\x1a\nfake-png-data"
    seen_auth_headers: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth_headers.append(request.headers.get("Authorization", ""))
        if request.url.path == "/rest/agile/1.0/board/113/quickfilter/235":
            return httpx.Response(200, json={"id": 235, "query": "assignee = currentUser()"})
        if request.url.path == "/rest/api/2/search":
            return httpx.Response(
                200,
                json={
                    "issues": [
                        {
                            "key": "HAFACTORY-42",
                            "fields": {
                                "summary": "表格列宽异常",
                                "status": {"name": "待处理"},
                                "priority": {"name": "High"},
                                "assignee": {"displayName": "zlq"},
                                "issuetype": {"name": "缺陷"},
                                "updated": "2026-11-27T08:00:00",
                                "attachment": [{"mimeType": "image/png"}],
                            },
                        }
                    ]
                },
            )
        if request.url.path == "/rest/api/2/issue/HAFACTORY-42":
            return httpx.Response(
                200,
                json={
                    "key": "HAFACTORY-42",
                    "fields": {
                        "summary": "表格列宽异常",
                        "description": "如图，列宽被挤扁",
                        "labels": ["frontend"],
                        "comment": {
                            "comments": [{"author": {"displayName": "qa"}, "body": "必现"}]
                        },
                        "attachment": [
                            {
                                "filename": "bug.png",
                                "mimeType": "image/png",
                                "size": len(png_bytes),
                                "content": "http://jira.imeshcloud.com/secure/attachment/1001/bug.png",
                            }
                        ],
                    },
                },
            )
        if request.url.path == "/secure/attachment/1001/bug.png":
            return httpx.Response(200, content=png_bytes)
        if request.url.path == "/rest/api/2/issue/HAFACTORY-42/comment":
            return httpx.Response(201, json={"id": "999"})
        return httpx.Response(404)

    settings = Settings(jira_auth_type="pat", jira_token="secret-pat")
    transport = httpx.MockTransport(handler)

    with JiraClient(settings, transport=transport) as client:
        issues = client.list_my_issues()
        assert len(issues) == 1
        assert issues[0].key == "HAFACTORY-42"
        assert issues[0].image_count == 1

        bug = client.get_issue_as_bug_input("HAFACTORY-42")
        assert bug.issue_key == "HAFACTORY-42"
        assert len(bug.images) == 1
        assert base64.b64decode(bug.images[0].data_base64) == png_bytes

        client.add_comment("HAFACTORY-42", "MR 已提交")

    assert all(h == "Bearer secret-pat" for h in seen_auth_headers)


def test_gitlab_create_and_409_existing_mr() -> None:
    calls = {"post": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("PRIVATE-TOKEN") == "gl-token"
        if request.method == "POST":
            calls["post"] += 1
            if calls["post"] == 1:
                return httpx.Response(
                    201,
                    json={"iid": 15, "web_url": "http://172.16.252.110:8090/mr/15"},
                )
            return httpx.Response(409, json={"message": ["Another open merge request already exists"]})
        if request.method == "GET":
            return httpx.Response(
                200,
                json=[{"iid": 15, "web_url": "http://172.16.252.110:8090/mr/15"}],
            )
        return httpx.Response(404)

    settings = Settings(gitlab_private_token="gl-token")
    with GitLabClient(settings, transport=httpx.MockTransport(handler)) as gl:
        url1, iid1 = gl.create_or_update_merge_request("fix/a", "dev", "title", "desc")
        url2, iid2 = gl.create_or_update_merge_request("fix/a", "dev", "title", "desc")

    assert (url1, iid1) == ("http://172.16.252.110:8090/mr/15", 15)
    assert (url2, iid2) == ("http://172.16.252.110:8090/mr/15", 15)
