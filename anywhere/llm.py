"""Zero-dependency multi-protocol LLM client (OpenAI-compatible + native Anthropic Messages API)."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any


def mcp_tools_to_openai(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for t in tools:
        out.append(
            {
                "type": "function",
                "function": {
                    "name": str(t["name"]),
                    "description": str(t.get("description", ""))[:1024],
                    "parameters": t.get("inputSchema") or {"type": "object", "properties": {}},
                },
            }
        )
    return out


def mcp_tools_to_anthropic(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for t in tools:
        out.append(
            {
                "name": str(t["name"]),
                "description": str(t.get("description", ""))[:1024],
                "input_schema": t.get("inputSchema") or {"type": "object", "properties": {}},
            }
        )
    return out


def _post_json(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json", **headers}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read(4096).decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"LLM HTTP {exc.code}: {body or exc.reason}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"LLM request failed: {exc.reason}") from exc


def _to_anthropic_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert normalized OpenAI-style internal conversation history into Anthropic Messages blocks."""
    out: list[dict[str, Any]] = []
    for msg in messages:
        role = msg.get("role")
        if role == "user":
            content = str(msg.get("content") or "")
            out.append({"role": "user", "content": content})
        elif role == "assistant":
            blocks: list[dict[str, Any]] = []
            if msg.get("content"):
                blocks.append({"type": "text", "text": str(msg["content"])})
            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function") or {}
                raw_args = fn.get("arguments") or "{}"
                try:
                    parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                except json.JSONDecodeError:
                    parsed_args = {}
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": str(tc.get("id") or "call_0"),
                        "name": str(fn.get("name") or ""),
                        "input": parsed_args,
                    }
                )
            if blocks:
                out.append({"role": "assistant", "content": blocks})
        elif role == "tool":
            res_block = {
                "type": "tool_result",
                "tool_use_id": str(msg.get("tool_call_id") or "call_0"),
                "content": str(msg.get("content") or ""),
            }
            if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list):
                out[-1]["content"].append(res_block)
            else:
                out.append({"role": "user", "content": [res_block]})
    return out


def chat_with_tools(
    *,
    protocol: str,
    base_url: str,
    model: str,
    api_key: str | None,
    system_prompt: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    timeout: float = 120.0,
    max_tokens: int = 4096,
) -> dict[str, Any]:
    """Send a normalized tool-calling request over OpenAI-compatible or native Anthropic API."""
    proto = (protocol or "openai").strip().lower()
    base = base_url.rstrip("/")

    if proto == "openai":
        endpoint = base + "/chat/completions"
        full_msgs = [{"role": "system", "content": system_prompt}, *messages] if system_prompt else list(messages)
        payload: dict[str, Any] = {"model": model, "messages": full_msgs}
        if tools:
            payload["tools"] = mcp_tools_to_openai(tools)
        headers: dict[str, str] = {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        raw = _post_json(endpoint, payload, headers, timeout)
        choices = raw.get("choices") or []
        if not choices:
            return {"text": "", "tool_calls": [], "raw_message": {"role": "assistant", "content": ""}, "usage": raw.get("usage") or {}}
        msg = choices[0].get("message") or {"role": "assistant", "content": ""}
        tcs: list[dict[str, Any]] = []
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            raw_args = fn.get("arguments") or "{}"
            try:
                args_dict = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            except json.JSONDecodeError:
                args_dict = {}
            tcs.append(
                {
                    "id": str(tc.get("id") or f"call_{len(tcs)}"),
                    "name": str(fn.get("name") or ""),
                    "arguments": args_dict,
                }
            )
        return {
            "text": str(msg.get("content") or "").strip(),
            "tool_calls": tcs,
            "raw_message": msg,
            "usage": raw.get("usage") or {},
        }

    if proto == "anthropic":
        endpoint = base + "/messages"
        payload = {
            "model": model,
            "max_tokens": int(max_tokens),
            "system": system_prompt,
            "messages": _to_anthropic_messages(messages),
        }
        if tools:
            payload["tools"] = mcp_tools_to_anthropic(tools)
        headers = {"anthropic-version": "2023-06-01"}
        if api_key:
            headers["x-api-key"] = api_key
        raw = _post_json(endpoint, payload, headers, timeout)
        text_parts: list[str] = []
        tcs = []
        raw_tcs: list[dict[str, Any]] = []
        for block in raw.get("content") or []:
            btype = block.get("type")
            if btype == "text":
                text_parts.append(str(block.get("text") or ""))
            elif btype == "tool_use":
                tid = str(block.get("id") or f"toolu_{len(tcs)}")
                name = str(block.get("name") or "")
                inp = block.get("input") if isinstance(block.get("input"), dict) else {}
                tcs.append({"id": tid, "name": name, "arguments": inp})
                raw_tcs.append(
                    {
                        "id": tid,
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(inp)},
                    }
                )
        joined_text = "\n".join(text_parts).strip()
        raw_msg: dict[str, Any] = {"role": "assistant", "content": joined_text or None}
        if raw_tcs:
            raw_msg["tool_calls"] = raw_tcs
        return {
            "text": joined_text,
            "tool_calls": tcs,
            "raw_message": raw_msg,
            "usage": raw.get("usage") or {},
        }

    raise ValueError(f"Unsupported LLM protocol: {proto!r}. Expected 'openai' or 'anthropic'.")
