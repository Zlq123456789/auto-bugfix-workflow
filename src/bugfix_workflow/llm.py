"""Gemini LLM factory, multimodal message builder, and bounded tool-calling loop."""

from __future__ import annotations

import json
import re
from typing import Any, Callable, TypeVar

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import BaseTool
from langchain_google_genai import ChatGoogleGenerativeAI
from pydantic import BaseModel

from bugfix_workflow.config import Settings
from bugfix_workflow.models import ImageInput

T = TypeVar("T", bound=BaseModel)


def create_gemini_llm(
    settings: Settings,
    fast: bool = False,
    temperature: float = 0.1,
) -> ChatGoogleGenerativeAI:
    """Create a configured ChatGoogleGenerativeAI client."""
    model_name = settings.gemini_fast_model if fast else settings.gemini_model
    return ChatGoogleGenerativeAI(
        model=model_name,
        google_api_key=settings.gemini_api_key,
        temperature=temperature,
    )


def build_multimodal_message(text: str, images: list[ImageInput] | None = None) -> HumanMessage:
    """Build a LangChain HumanMessage containing text and optional base64 images."""
    if not images:
        return HumanMessage(content=text)

    content: list[dict[str, Any]] = [{"type": "text", "text": text}]
    for img in images:
        content.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:{img.mime_type};base64,{img.data_base64}"},
            }
        )
    return HumanMessage(content=content)


def invoke_structured(
    llm: Any,
    schema: type[T],
    messages: list[BaseMessage],
) -> T:
    """Invoke an LLM with structured output, falling back to JSON extraction if needed."""
    structured = llm.with_structured_output(schema)
    result = structured.invoke(messages)
    if isinstance(result, schema):
        return result
    if isinstance(result, dict):
        return schema.model_validate(result)

    raw_text = str(getattr(result, "content", result))
    match = re.search(r"\{.*\}", raw_text, flags=re.DOTALL)
    if match:
        return schema.model_validate(json.loads(match.group(0)))
    raise ValueError(f"Could not parse structured output for {schema.__name__}: {raw_text[:300]}")


def _extract_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
        return "\n".join(parts)
    return str(content)


def run_react_tool_loop(
    llm: Any,
    tools: list[BaseTool],
    system_prompt: str,
    user_message: HumanMessage,
    max_steps: int = 25,
    on_step: Callable[[str], None] | None = None,
) -> str:
    """Execute a bounded tool-calling ReAct loop and return the final text response."""
    tool_map = {t.name: t for t in tools}
    bound_llm = llm.bind_tools(tools)
    messages: list[BaseMessage] = [SystemMessage(content=system_prompt), user_message]

    final_text = ""
    for step in range(1, max_steps + 1):
        response: AIMessage = bound_llm.invoke(messages)
        messages.append(response)

        tool_calls = getattr(response, "tool_calls", None) or []
        if not tool_calls:
            final_text = _extract_text(response.content)
            break

        for tc in tool_calls:
            name = tc.get("name", "")
            args = tc.get("args") or {}
            tc_id = tc.get("id") or f"call_{step}_{name}"
            if on_step:
                on_step(f"Step {step}/{max_steps}: {name}({list(args.keys())})")

            tool_obj = tool_map.get(name)
            if tool_obj is None:
                output = f"Unknown tool: {name}"
            else:
                try:
                    output = str(tool_obj.invoke(args))
                except Exception as exc:  # noqa: BLE001
                    output = f"Tool {name} error: {exc}"

            messages.append(ToolMessage(content=output, tool_call_id=tc_id))
    else:
        final_text = _extract_text(messages[-1].content) if messages else "Reached max agent steps."

    return final_text
