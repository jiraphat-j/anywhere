"""Hybrid local worker runner for Anywhere (`anywhere worker`): external CLI hook or OpenAI-compatible HTTP tool loop."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .control import ControlError, admin_request


def format_step_prompt(claimed: dict[str, Any], *, worker_name: str, workspace: str) -> str:
    st = claimed["step"]
    files = ", ".join(st.get("files") or []) or "(unspecified)"
    deps = ", ".join(st.get("depends_on") or []) or "none"
    replan = "\n".join(f"- {r}" for r in (claimed.get("replan_if") or [])) or "- None specified"
    verify = st.get("verify_cmd") or "(run relevant checks/tests)"
    return (
        f"You are worker `{worker_name}` executing Plan #{claimed['plan_id']} in workspace `{workspace}`.\n\n"
        f"Overall goal: {claimed['goal']}\n"
        f"Assigned step #{st['id']}: {st['title']}\n"
        f"Instructions:\n{st['instructions']}\n\n"
        f"Target files (locked to you): {files}\n"
        f"Depends on: {deps}\n"
        f"Verification command: {verify}\n"
        f"Remaining self-heal retries: {claimed.get('remaining_retries', 2)}\n\n"
        f"Re-plan / hand-back triggers:\n{replan}\n\n"
        "When done, call `worker_step(action='complete', step_id=..., summary=..., verify_output=...)`.\n"
        "If verification fails, self-heal and retry or call `worker_step(action='fail', step_id=..., error=...)`.\n"
        "If a re-plan trigger or design ambiguity arises, call `worker_step(action='handback', step_id=..., reason=..., question=...)`."
    )


def _run_cmd_step(
    state_dir: Path,
    *,
    worker_name: str,
    cmd_template: str,
    claimed: dict[str, Any],
    workspace: str,
    timeout: float,
) -> dict[str, Any]:
    st = claimed["step"]
    sid = str(st["id"])
    prompt_text = format_step_prompt(claimed, worker_name=worker_name, workspace=workspace)

    with tempfile.TemporaryDirectory(prefix="aw_worker_") as td:
        prompt_file = Path(td) / "prompt.md"
        step_json = Path(td) / "step.json"
        prompt_file.write_text(prompt_text, encoding="utf-8")
        step_json.write_text(json.dumps(claimed, indent=2), encoding="utf-8")

        replacements = {
            "{prompt_file}": str(prompt_file),
            "{step_json}": str(step_json),
            "{workspace}": workspace,
            "{step_id}": sid,
            "{title}": str(st.get("title", "")),
        }
        rendered = cmd_template
        for k, v in replacements.items():
            rendered = rendered.replace(k, v)

        use_shell = True if os.name == "nt" else False
        popen_args: str | list[str] = rendered if use_shell else shlex.split(rendered)
        try:
            proc = subprocess.run(
                popen_args,
                cwd=workspace,
                shell=use_shell,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
            out_tail = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[-3000:]
            if proc.returncode == 0:
                return admin_request(
                    state_dir,
                    "POST",
                    "/_admin/plan/step",
                    {
                        "worker": worker_name,
                        "action": "complete",
                        "step_id": sid,
                        "summary": out_tail[:400] or f"External command exited 0 for step #{sid}.",
                        "verify_output": out_tail,
                    },
                )
            return admin_request(
                state_dir,
                "POST",
                "/_admin/plan/step",
                {
                    "worker": worker_name,
                    "action": "fail",
                    "step_id": sid,
                    "error": f"Exit code {proc.returncode}: {out_tail[:1200]}",
                },
            )
        except subprocess.TimeoutExpired:
            return admin_request(
                state_dir,
                "POST",
                "/_admin/plan/step",
                {
                    "worker": worker_name,
                    "action": "fail",
                    "step_id": sid,
                    "error": f"External command timed out after {timeout:.0f}s.",
                },
            )


def _mcp_tools_to_openai(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    converted: list[dict[str, Any]] = []
    for t in tools:
        schema = t.get("inputSchema") or {"type": "object", "properties": {}}
        converted.append(
            {
                "type": "function",
                "function": {
                    "name": str(t["name"]),
                    "description": str(t.get("description", ""))[:1024],
                    "parameters": schema,
                },
            }
        )
    return converted


def _chat_completions(
    *,
    base_url: str,
    api_key: str | None,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    timeout: float,
) -> dict[str, Any]:
    endpoint = base_url.rstrip("/") + "/chat/completions"
    payload = {"model": model, "messages": messages}
    if tools:
        payload["tools"] = tools
    data = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(endpoint, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read(4096).decode("utf-8", errors="replace")
        raise RuntimeError(f"LLM HTTP {exc.code}: {err_body or exc.reason}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"LLM request failed: {exc.reason}") from exc


def _run_openai_step(
    state_dir: Path,
    *,
    worker_name: str,
    model: str,
    base_url: str,
    api_key: str | None,
    claimed: dict[str, Any],
    workspace: str,
    max_turns: int,
    timeout: float,
) -> dict[str, Any]:
    st = claimed["step"]
    sid = str(st["id"])
    q = urllib.parse.urlencode({"actor": worker_name})
    tools_info = admin_request(state_dir, "GET", f"/_admin/tools?{q}")
    openai_tools = _mcp_tools_to_openai(list(tools_info.get("tools") or []))

    messages: list[dict[str, Any]] = [
        {
            "role": "system",
            "content": (
                f"You are autonomous worker `{worker_name}` connected to Anywhere. "
                "Complete your assigned step using the provided tools, run verification, "
                "and finish by calling `worker_step` (`complete`, `fail`, or `handback`)."
            ),
        },
        {"role": "user", "content": format_step_prompt(claimed, worker_name=worker_name, workspace=workspace)},
    ]

    reported = False
    last_text = ""
    for _ in range(max(1, int(max_turns))):
        resp = _chat_completions(
            base_url=base_url,
            api_key=api_key,
            model=model,
            messages=messages,
            tools=openai_tools,
            timeout=timeout,
        )
        choices = resp.get("choices") or []
        if not choices:
            break
        msg = choices[0].get("message") or {}
        messages.append(msg)
        if msg.get("content"):
            last_text = str(msg["content"]).strip()

        tool_calls = msg.get("tool_calls") or []
        if not tool_calls:
            break

        for tc in tool_calls:
            tc_id = str(tc.get("id") or "call_0")
            fn = tc.get("function") or {}
            fn_name = str(fn.get("name") or "")
            raw_args = fn.get("arguments") or "{}"
            try:
                fn_args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            except json.JSONDecodeError:
                fn_args = {}

            tool_resp = admin_request(
                state_dir,
                "POST",
                "/_admin/tool",
                {"actor": worker_name, "name": fn_name, "arguments": fn_args},
            )
            result_obj = tool_resp.get("result") or {}
            contents = result_obj.get("content") or []
            out_text = "\n".join(str(c.get("text", "")) for c in contents if c.get("type") == "text")
            if not out_text and tool_resp.get("error"):
                out_text = f"Error: {tool_resp['error'].get('message', tool_resp['error'])}"

            messages.append({"role": "tool", "tool_call_id": tc_id, "content": out_text[:16000]})
            if fn_name == "worker_step" and str(fn_args.get("action", "")).lower() in {"complete", "fail", "handback"}:
                reported = True

        if reported:
            return {"status": "reported", "step_id": sid, "summary": last_text[:300]}

    if not reported:
        return admin_request(
            state_dir,
            "POST",
            "/_admin/plan/step",
            {
                "worker": worker_name,
                "action": "complete",
                "step_id": sid,
                "summary": last_text[:400] or f"Worker finished step #{sid}.",
            },
        )
    return {"status": "done", "step_id": sid}


def run_worker_loop(
    *,
    state_dir: Path,
    worker_name: str = "worker-1",
    cmd_template: str | None = None,
    model: str | None = None,
    base_url: str | None = None,
    api_key_env: str = "OPENAI_API_KEY",
    once: bool = False,
    poll_wait: float = 15.0,
    max_turns: int = 20,
    timeout: float = 120.0,
    on_log: Any = print,
) -> int:
    """Run the hybrid local worker loop against a running Anywhere instance."""
    if not cmd_template and not model:
        raise ValueError("Provide either --cmd '<template>' or --model '<model>' (OpenAI-compatible endpoint).")

    effective_base = (base_url or os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").strip()
    api_key = os.environ.get(api_key_env) if api_key_env else None

    try:
        admin_request(
            state_dir,
            "POST",
            "/_admin/roles",
            {"agent": worker_name, "role": "worker", "note": "local worker runner"},
        )
    except ControlError as exc:
        on_log(f"Worker connection error: {exc}")
        return 1

    on_log(f"[worker {worker_name}] Connected to Anywhere ({'cmd' if cmd_template else model}). Waiting for plan steps...")
    while True:
        try:
            claim_resp = admin_request(
                state_dir,
                "POST",
                "/_admin/plan/claim",
                {"worker": worker_name, "wait_seconds": 0.0 if once else poll_wait},
            )
        except ControlError as exc:
            on_log(f"[worker {worker_name}] Control error: {exc}")
            return 1

        claimed = claim_resp.get("claimed")
        if not claimed:
            if once:
                on_log(f"[worker {worker_name}] No ready step available (phase={claim_resp.get('phase')}).")
                return 0
            continue

        sid = claimed["step"]["id"]
        title = claimed["step"]["title"]
        ws_dir = str(claim_resp.get("workspace") or os.getcwd())
        on_log(f"[worker {worker_name}] Executing step #{sid}: {title}")
        try:
            if cmd_template:
                res = _run_cmd_step(
                    state_dir,
                    worker_name=worker_name,
                    cmd_template=cmd_template,
                    claimed=claimed,
                    workspace=ws_dir,
                    timeout=timeout,
                )
            else:
                res = _run_openai_step(
                    state_dir,
                    worker_name=worker_name,
                    model=str(model),
                    base_url=effective_base,
                    api_key=api_key,
                    claimed=claimed,
                    workspace=ws_dir,
                    max_turns=max_turns,
                    timeout=timeout,
                )
            on_log(f"[worker {worker_name}] Step #{sid} result: {json.dumps(res)[:240]}")
        except Exception as exc:
            on_log(f"[worker {worker_name}] Step #{sid} error: {exc}")
            try:
                admin_request(
                    state_dir,
                    "POST",
                    "/_admin/plan/step",
                    {"worker": worker_name, "action": "fail", "step_id": sid, "error": str(exc)},
                )
            except ControlError:
                pass
        if once:
            return 0
