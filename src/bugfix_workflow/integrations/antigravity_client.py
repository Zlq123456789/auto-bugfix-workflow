"""Client for Antigravity's local ConversationService over Connect HTTP+JSON."""

from __future__ import annotations

import os

import httpx


class AntigravityClientError(RuntimeError):
    """Raised when a ConversationService request fails."""


class AntigravityConversationNotFoundError(AntigravityClientError):
    """Raised when the target Antigravity conversation no longer exists."""


class AntigravityClient:
    """Dispatches tasks directly to a new Antigravity conversation without an external API key."""

    def __init__(
        self,
        ls_address: str | None = None,
        csrf_token: str | None = None,
        project_id: str | None = None,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 15.0,
    ) -> None:
        self.ls_address = (ls_address if ls_address is not None else os.environ.get("ANTIGRAVITY_LS_ADDRESS", "")).strip()
        self.csrf_token = (csrf_token if csrf_token is not None else os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "")).strip()
        raw_proj = (project_id if project_id is not None else os.environ.get("ANTIGRAVITY_PROJECT_ID", "")).strip()
        self.project_id = "" if raw_proj in ("", "outside-of-project") else raw_proj
        self._transport = transport
        self._timeout = timeout

    @property
    def is_available(self) -> bool:
        return bool(self.ls_address and self.csrf_token)

    def _post(self, method: str, body: dict[str, object]) -> dict[str, object]:
        if not self.is_available:
            raise AntigravityClientError("Antigravity ConversationService 环境变量未就绪")

        url = f"http://{self.ls_address}/product.v1.ConversationService/{method}"
        headers = {
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": self.csrf_token,
        }
        try:
            with httpx.Client(transport=self._transport, timeout=self._timeout) as client:
                resp = client.post(url, headers=headers, json=body)
        except httpx.HTTPError as exc:
            raise AntigravityClientError(f"调用 Antigravity ConversationService 失败: {exc}") from exc

        if resp.is_error:
            err_msg = f"Antigravity {method} 返回错误 ({resp.status_code}): {resp.text[:300]}"
            is_not_found = False
            try:
                err_body = resp.json()
                if isinstance(err_body, dict) and err_body.get("code") == "not_found":
                    is_not_found = True
            except ValueError:
                pass
            if is_not_found or "not_found" in resp.text:
                raise AntigravityConversationNotFoundError(err_msg)
            raise AntigravityClientError(err_msg)
        return resp.json()

    def create_conversation(
        self,
        title: str,
        prompt_text: str,
        tags: list[str] | None = None,
        model: str | None = "pro",
        project_id: str | None = None,
    ) -> str:
        """Create an Antigravity conversation and immediately send the initial prompt."""
        payload: dict[str, object] = {
            "title": title,
            "tags": tags or ["auto-bugfix"],
            "prompt": [{"text": prompt_text}],
        }
        clean_model = (model or "").strip()
        if clean_model and clean_model != "client_default":
            payload["model"] = clean_model
        effective_project_id = (project_id if project_id is not None else self.project_id).strip()
        if effective_project_id and effective_project_id != "outside-of-project":
            payload["projectId"] = effective_project_id

        data = self._post("CreateConversation", payload)
        conv = data.get("conversation")
        if not isinstance(conv, dict) or not conv.get("id"):
            raise AntigravityClientError("CreateConversation 响应中缺少 conversation.id")
        return str(conv["id"])

    def get_conversation_run_state(self, conversation_id: str) -> str:
        """Fetch current runState (e.g., RUN_STATE_RUNNING, RUN_STATE_IDLE) for a conversation."""
        data = self._post("GetConversation", {"conversationId": conversation_id})
        conv = data.get("conversation") or {}
        if isinstance(conv, dict):
            state = conv.get("state") or {}
            if isinstance(state, dict):
                return str(state.get("runState") or "")
        return ""
