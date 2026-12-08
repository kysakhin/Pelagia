"""Local OpenAI-compatible shim that routes LLM calls to `claude -p`.

For local testing only: lets the API run on your Claude subscription instead
of paid inference credits. Every /v1/chat/completions request spawns one
headless `claude -p` process, sends the conversation on stdin and maps the
reply (text or tool calls) back to the OpenAI response shape.

Run:
    python dev/claude_shim.py            # listens on 127.0.0.1:8787

Then in .env:
    LLM_PROVIDER=opencode
    OPENCODE_BASE_URL=http://127.0.0.1:8787/v1
    OPENCODE_API_KEY=local            # any non-empty value
    LLM_MODEL=sonnet                  # or haiku / opus
    LLM_TIMEOUT_S=180                 # claude -p is slower than an API call

Env knobs: CLAUDE_SHIM_PORT, CLAUDE_BIN, CLAUDE_SHIM_LOG=1 (log prompts).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import time
import uuid

import uvicorn
from fastapi import FastAPI, HTTPException, Request

logger = logging.getLogger("claude_shim")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

CLAUDE_BIN = os.getenv("CLAUDE_BIN", "claude")
PORT = int(os.getenv("CLAUDE_SHIM_PORT", "8787"))
LOG_PROMPTS = os.getenv("CLAUDE_SHIM_LOG") == "1"
CALL_TIMEOUT_S = float(os.getenv("CLAUDE_SHIM_TIMEOUT_S", "300"))

# Run claude in an empty dir so no project CLAUDE.md / settings get pulled in.
_WORKDIR = tempfile.mkdtemp(prefix="claude-shim-")

app = FastAPI()


# ── Prompt construction ─────────────────────────────────────────────────────

def _text(content) -> str:
    """OpenAI message content can be a string or a list of parts."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    parts = []
    for part in content:
        if isinstance(part, dict) and part.get("type") in ("text", "input_text"):
            parts.append(part.get("text", ""))
    return "\n".join(parts)


def _tools_block(tools: list[dict]) -> str:
    lines = [
        "",
        "# Functions",
        "The caller can execute the functions below for you. You cannot run them",
        "yourself: to call one, put it in the `tool_calls` array of your output",
        "(with `content` null or a short note). The caller runs it and sends the",
        "result back as a <tool_result>, after which you continue. When you need",
        "no more calls, put your final answer in `content` and leave",
        "`tool_calls` empty. Arguments must match the function's JSON schema.",
        "",
    ]
    for tool in tools:
        fn = tool.get("function", tool)
        lines.append(f"## {fn['name']}")
        if fn.get("description"):
            lines.append(fn["description"])
        lines.append("Parameters JSON schema: " + json.dumps(fn.get("parameters", {})))
        lines.append("")
    return "\n".join(lines)


def _transcript(messages: list[dict]) -> str:
    out = []
    for msg in messages:
        role = msg.get("role")
        if role in ("system", "developer"):
            continue
        if role == "user":
            out.append(f"<user>\n{_text(msg.get('content'))}\n</user>")
        elif role == "assistant":
            body = _text(msg.get("content"))
            if body:
                out.append(f"<assistant>\n{body}\n</assistant>")
            for call in msg.get("tool_calls") or []:
                fn = call.get("function", {})
                out.append(
                    f'<assistant_tool_call id="{call.get("id")}" name="{fn.get("name")}">'
                    f"\n{fn.get('arguments', '{}')}\n</assistant_tool_call>"
                )
        elif role == "tool":
            out.append(
                f'<tool_result id="{msg.get("tool_call_id")}">'
                f"\n{_text(msg.get('content'))}\n</tool_result>"
            )
    # Without this, chat-tuned models tend to just answer the last user
    # message even when the system prompt asks for e.g. a single label.
    out.append(
        "Write the assistant's next turn. Follow the instructions in your "
        "system prompt exactly, including its required output format; the "
        "transcript above is input to those instructions, not a chat to "
        "continue on its own terms."
    )
    return "\n\n".join(out)


def _schema(tool_names: list[str]) -> dict:
    return {
        "type": "object",
        "properties": {
            "content": {"type": ["string", "null"]},
            "tool_calls": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "enum": tool_names},
                        "arguments": {"type": "object"},
                    },
                    "required": ["name", "arguments"],
                },
            },
        },
        "required": ["content", "tool_calls"],
    }


# ── claude -p invocation ────────────────────────────────────────────────────

async def _run_claude(model: str, system: str, prompt: str, schema: dict | None) -> dict:
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, dir=_WORKDIR) as f:
        f.write(system or "You are a helpful assistant.")
        system_file = f.name

    cmd = [
        CLAUDE_BIN, "-p",
        "--model", model,
        "--tools", "",
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--setting-sources", "",
        "--no-session-persistence",
        "--output-format", "json",
        "--system-prompt-file", system_file,
    ]
    if schema is not None:
        cmd += ["--json-schema", json.dumps(schema)]

    # Drop API keys so the CLI uses the logged-in subscription, not API billing.
    env = {k: v for k, v in os.environ.items()
           if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=_WORKDIR, env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(prompt.encode()), timeout=CALL_TIMEOUT_S
        )
    except asyncio.TimeoutError:
        proc.kill()
        raise HTTPException(504, "claude -p timed out")
    finally:
        os.unlink(system_file)

    try:
        result = json.loads(stdout.decode())
    except json.JSONDecodeError:
        raise HTTPException(
            502, f"claude -p failed (exit {proc.returncode}): "
                 f"{stderr.decode()[-2000:] or stdout.decode()[-2000:]}"
        )
    if result.get("is_error"):
        raise HTTPException(502, f"claude -p error: {result.get('result')}")
    return result


# ── OpenAI-compatible endpoints ─────────────────────────────────────────────

@app.get("/v1/models")
async def models():
    return {"object": "list", "data": [
        {"id": m, "object": "model", "owned_by": "claude-cli"}
        for m in ("haiku", "sonnet", "opus")
    ]}


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    body = await request.json()
    if body.get("stream"):
        raise HTTPException(400, "streaming is not supported by the claude shim")

    model = body.get("model") or "sonnet"
    messages = body.get("messages", [])
    tools = body.get("tools") or []
    if body.get("tool_choice") == "none":
        tools = []

    system = "\n\n".join(
        _text(m.get("content")) for m in messages if m.get("role") in ("system", "developer")
    )
    if tools:
        system += "\n" + _tools_block(tools)
    prompt = _transcript(messages)
    schema = _schema([t.get("function", t)["name"] for t in tools]) if tools else None

    if LOG_PROMPTS:
        logger.info("SYSTEM:\n%s\nPROMPT:\n%s", system, prompt)

    started = time.monotonic()
    result = await _run_claude(model, system, prompt, schema)
    logger.info("claude -p %s: %.1fs, tools=%d", model, time.monotonic() - started, len(tools))

    message: dict = {"role": "assistant", "content": None}
    finish_reason = "stop"
    if schema is not None:
        out = result.get("structured_output") or {}
        calls = out.get("tool_calls") or []
        message["content"] = out.get("content")
        if calls:
            # Drop "I'll call X" narration: agno would glue it onto the answer.
            message["content"] = None
            finish_reason = "tool_calls"
            message["tool_calls"] = [
                {
                    "id": f"call_{uuid.uuid4().hex[:24]}",
                    "type": "function",
                    "function": {
                        "name": c["name"],
                        "arguments": json.dumps(c.get("arguments") or {}),
                    },
                }
                for c in calls
            ]
    else:
        message["content"] = result.get("result", "")

    usage = result.get("usage") or {}
    prompt_tokens = (usage.get("input_tokens", 0)
                     + usage.get("cache_read_input_tokens", 0)
                     + usage.get("cache_creation_input_tokens", 0))
    completion_tokens = usage.get("output_tokens", 0)

    return {
        "id": f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=PORT)
