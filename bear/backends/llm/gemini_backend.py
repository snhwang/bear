"""Google Gemini LLM backend."""

from __future__ import annotations

import base64
import logging
import os
from typing import Any

from bear.backends.llm.base import (
    GenerateRequest,
    GenerateResponse,
    LLMBackendBase,
    ToolCall,
    image_data,
    structured_output,
)

logger = logging.getLogger(__name__)


class GeminiBackend(LLMBackendBase):
    """Google Gemini API backend. Requires GOOGLE_API_KEY or GEMINI_API_KEY."""

    def __init__(self, model: str = "gemini-2.0-flash", api_key: str | None = None):
        self.model = model
        self.api_key = api_key or os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY")

    async def generate(self, request: GenerateRequest) -> GenerateResponse:
        try:
            from google import genai
            from google.genai import types
        except ImportError:
            raise ImportError(
                "Gemini backend requires the google-genai package. "
                "Install with: pip install google-genai"
            )

        # Build contents from history + current user message
        contents: list[Any] = []
        for msg in request.history:
            role = "user" if msg.role == "user" else "model"
            contents.append(types.Content(role=role, parts=[types.Part(text=msg.content)]))
        if request.user or request.images:
            parts = [types.Part(text=request.user)] if request.user else []
            # Each picture as inline data, after the text.
            for url in request.images:
                media_type, data = image_data(url, "Gemini")
                parts.append(types.Part.from_bytes(data=base64.b64decode(data), mime_type=media_type))
            contents.append(types.Content(role="user", parts=parts))

        config_kwargs: dict[str, Any] = {
            "temperature": request.temperature,
        }
        if request.top_p is not None:
            config_kwargs["top_p"] = request.top_p
        if request.top_k is not None:
            config_kwargs["top_k"] = request.top_k
        if request.max_tokens:
            config_kwargs["max_output_tokens"] = request.max_tokens
        if request.system:
            config_kwargs["system_instruction"] = request.system
        if request.tools:
            declarations = []
            for tool in request.tools:
                function = tool.get("function", {})
                if tool.get("type") != "function" or not function.get("name"):
                    raise ValueError("Gemini tools must be OpenAI function declarations with a name")
                declarations.append(types.FunctionDeclaration(
                    name=function["name"],
                    description=function.get("description", ""),
                    parameters_json_schema=function.get("parameters", {
                        "type": "object", "properties": {}}),
                ))
            config_kwargs["tools"] = [types.Tool(function_declarations=declarations)]
            # BEAR's host owns execution and must apply its tool-call gate.
            config_kwargs["automatic_function_calling"] = types.AutomaticFunctionCallingConfig(disable=True)
        # Structured output: JSON, and the schema when one is given.
        wanted = structured_output(request, "Gemini")
        if wanted is not None:
            config_kwargs["response_mime_type"] = "application/json"
            if wanted[0] == "schema":
                config_kwargs["response_json_schema"] = wanted[1]

        logger.info(f"Gemini config: model={self.model}, max_tokens={config_kwargs.get('max_output_tokens', 'NOT SET')}, temp={config_kwargs.get('temperature')}")
        config = types.GenerateContentConfig(**config_kwargs)

        client = genai.Client(api_key=self.api_key)
        try:
            response = await client.aio.models.generate_content(
                model=self.model,
                contents=contents,
                config=config,
            )
        finally:
            close = getattr(client.aio, "aclose", None)
            if close is not None:
                await close()

        content = response.text or ""
        tool_calls = [ToolCall(name=call.name, arguments=dict(call.args or {}),
                               id=getattr(call, "id", None) or "")
                      for call in (getattr(response, "function_calls", None) or [])]
        usage = getattr(response, "usage_metadata", None)

        return GenerateResponse(
            content=content,
            model=self.model,
            tool_calls=tool_calls,
            usage=({"input_tokens": getattr(usage, "prompt_token_count", 0) or 0,
                    "output_tokens": getattr(usage, "candidates_token_count", 0) or 0}
                   if usage is not None else None),
        )

    def is_available(self) -> bool:
        return bool(self.api_key)
