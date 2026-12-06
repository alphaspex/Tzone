"""Custom-Reasoning Multimodal MCP Agent Engine for Tzone.

Implements three selectable reasoning modes over `nvidia/nemotron-3.5-super-vl-120b-a12b`
with STRICT ZERO NATIVE REASONING (`reasoning_effort="none"`, `enable_thinking=False`)
and on-demand multimodal perception exclusively through `inspect_media` backed by
`nvidia/nemotron-3-nano-omni-30b-a3b-reasoning` (`enable_thinking=False`, `reasoning_budget=-1`):

1. `fast`: 2-call chain
   - Call 1: Tactical Plan + Tool Calls -> execute tools (`inspect_media`, MCP, Custom HTTP)
   - Call 2: Streamed Final Answer (100+ TPS SSE)

2. `thinking`: 4-stage multi-call chain
   - Stage 1: Planner
   - Stage 2: Executor (tool & `inspect_media` loop)
   - Stage 3: Critic / Verifier (with max 1 `REVISE` pass)
   - Stage 4: Final Synthesizer (100+ TPS SSE)

3. `ultra`: Reserved empty placeholder for future custom reasoning architecture.
"""
from __future__ import annotations

import json
import re
import time
from typing import Any, Callable, Iterator

from custom_tools import execute_custom_http_tool
from db import TzoneDatabase, new_id
from mcp_client import RemoteMCPClient, build_llm_mcp_tool_name
from media_store import INSPECT_MEDIA_TOOL_SPEC, MediaStore
from nvidia_nemotron import (
    SUPER_VL_MAX_TOKENS_LIMIT,
    SUPER_VL_MODEL,
    call_nemotron_35_super_vl_120b_a12b,
    consume_nemotron_stream,
    sanitize_tool_call_arguments,
)

REASONING_MODES = ("fast", "thinking", "ultra")
MAX_EXECUTOR_ROUNDS = 4

BASE_AGENT_IDENTITY = (
    "You are Tzone, a high-precision multimodal AI engineering & research agent. "
    "IMPORTANT PERCEPTION RULE: Raw image, audio (wav/mp3), and video (mp4) files are never "
    "inlined into your prompt; whenever any media asset is attached or returned by a tool, "
    "you MUST call `inspect_media(media_id_or_url, prompt, modality)` to perceive its contents "
    "before answering questions about it."
)


class ToolRegistry:
    """Builds OpenAI-compatible tool definitions and dispatches `inspect_media`, MCP, and Custom HTTP tools."""

    def __init__(
        self,
        db: TzoneDatabase,
        media_store: MediaStore,
        mcp_client: RemoteMCPClient,
        *,
        _allow_loopback_test: bool = False,
    ) -> None:
        self.db = db
        self.media_store = media_store
        self.mcp_client = mcp_client
        self._allow_loopback_test = _allow_loopback_test
        self._mcp_dispatch_map: dict[str, tuple[dict[str, Any], str]] = {}
        self._custom_dispatch_map: dict[str, dict[str, Any]] = {}
        self.llm_tools: list[dict[str, Any]] = []
        self._refresh()

    def _refresh(self) -> None:
        tools: list[dict[str, Any]] = [INSPECT_MEDIA_TOOL_SPEC]
        self._mcp_dispatch_map.clear()
        self._custom_dispatch_map.clear()

        # 1. Remote MCP servers
        for srv in self.db.list_mcp_servers(include_raw_secrets=True):
            if not srv.get("enabled"):
                continue
            cached_tools = srv.get("tools") or []
            if not cached_tools:
                # Best-effort lazy discovery if server has never been probed
                try:
                    disc = self.mcp_client.discover_tools(
                        url=srv["url"],
                        headers=srv.get("headers") or {},
                        transport=srv.get("transport") or "auto",
                        _allow_loopback_test=self._allow_loopback_test,
                    )
                    cached_tools = disc.get("tools") or []
                    self.db.update_mcp_discovery(
                        srv["id"],
                        detected_transport=disc.get("detected_transport"),
                        protocol_version=disc.get("protocol_version"),
                        tools=cached_tools,
                        status="ok",
                    )
                    srv["detected_transport"] = disc.get("detected_transport")
                except Exception as exc:
                    self.db.update_mcp_discovery(
                        srv["id"],
                        detected_transport=srv.get("detected_transport"),
                        protocol_version=srv.get("protocol_version"),
                        tools=None,
                        status="error",
                        error=str(exc),
                    )
                    continue

            for mcp_tool in cached_tools:
                orig_name = str(mcp_tool.get("name") or "").strip()
                if not orig_name:
                    continue
                llm_name = build_llm_mcp_tool_name(srv["id"], srv["name"], orig_name)
                schema = mcp_tool.get("inputSchema")
                if not isinstance(schema, dict):
                    schema = {"type": "object", "properties": {}}
                if "properties" not in schema or not isinstance(schema.get("properties"), dict):
                    schema = {**schema, "type": "object", "properties": {}}
                desc = f"[MCP {srv['name']}] {mcp_tool.get('description') or orig_name}".strip()
                tools.append(
                    {
                        "type": "function",
                        "function": {
                            "name": llm_name,
                            "description": desc[:1024],
                            "parameters": schema,
                        },
                    }
                )
                self._mcp_dispatch_map[llm_name] = (srv, orig_name)

        # 2. Custom HTTP / Webhook tools
        for ctool in self.db.list_custom_tools(include_raw_secrets=True):
            if not ctool.get("enabled"):
                continue
            cname = str(ctool.get("name") or "").strip()
            if not cname or cname == "inspect_media" or cname in self._mcp_dispatch_map:
                continue
            schema = ctool.get("parameters_schema")
            if not isinstance(schema, dict):
                schema = {"type": "object", "properties": {}}
            if "properties" not in schema or not isinstance(schema.get("properties"), dict):
                schema = {**schema, "type": "object", "properties": {}}
            tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": cname,
                        "description": (ctool.get("description") or f"Custom HTTP {ctool.get('method')} webhook tool")[:1024],
                        "parameters": schema,
                    },
                }
            )
            self._custom_dispatch_map[cname] = ctool

        self.llm_tools = tools

    def describe_tool(self, llm_tool_name: str) -> tuple[str, str]:
        """Return `(display_name, source_kind)` for UI telemetry."""
        if llm_tool_name == "inspect_media":
            return "inspect_media (Nano Omni 30B)", "media"
        if llm_tool_name in self._mcp_dispatch_map:
            srv, orig = self._mcp_dispatch_map[llm_tool_name]
            return f"{srv['name']} / {orig}", "mcp"
        if llm_tool_name in self._custom_dispatch_map:
            return llm_tool_name, "custom"
        return llm_tool_name, "unknown"

    def execute(
        self,
        llm_tool_name: str,
        raw_arguments: Any,
        *,
        conversation_id: str | None = None,
        api_key: str | None = None,
        on_pace_wait: Callable[[float], None] | None = None,
        on_retry: Callable[[int, int, float], None] | None = None,
    ) -> dict[str, Any]:
        args = sanitize_tool_call_arguments(llm_tool_name, raw_arguments, self.llm_tools)
        started = time.perf_counter()

        try:
            if llm_tool_name == "inspect_media":
                res = self.media_store.inspect_media(
                    media_id_or_url=str(args.get("media_id_or_url") or ""),
                    prompt=str(args.get("prompt") or "Describe and transcribe all content in this media."),
                    modality=str(args.get("modality") or "auto"),
                    api_key=api_key,
                    on_pace_wait=on_pace_wait,
                    on_retry=on_retry,
                    _allow_loopback_test=self._allow_loopback_test,
                )
                return {
                    "ok": True,
                    "source": "media",
                    "arguments": args,
                    "duration_ms": res.get("duration_ms") or round((time.perf_counter() - started) * 1000, 1),
                    "output": json.dumps(res, ensure_ascii=False),
                    "preview": str(res.get("analysis") or "")[:500],
                    "media_id": res.get("media_id"),
                    "created_media": [],
                }

            if llm_tool_name in self._mcp_dispatch_map:
                srv, orig_name = self._mcp_dispatch_map[llm_tool_name]
                effective_transport = srv.get("transport") or "auto"
                if effective_transport == "auto" and srv.get("detected_transport") in ("streamable_http", "sse"):
                    effective_transport = srv["detected_transport"]
                res = self.mcp_client.call_tool(
                    url=srv["url"],
                    headers=srv.get("headers") or {},
                    transport=effective_transport,
                    tool_name=orig_name,
                    arguments=args,
                    conversation_id=conversation_id,
                    _allow_loopback_test=self._allow_loopback_test,
                )
                return {
                    "ok": bool(res.get("ok")),
                    "source": "mcp",
                    "arguments": args,
                    "duration_ms": res.get("duration_ms", 0.0),
                    "output": str(res.get("output") or ""),
                    "preview": str(res.get("output") or "")[:500],
                    "media_id": (res.get("media_assets") or [{}])[0].get("id") if res.get("media_assets") else None,
                    "created_media": res.get("media_assets") or [],
                }

            if llm_tool_name in self._custom_dispatch_map:
                ctool = self._custom_dispatch_map[llm_tool_name]
                res = execute_custom_http_tool(
                    ctool,
                    args,
                    media_store=self.media_store,
                    conversation_id=conversation_id,
                    _allow_loopback_test=self._allow_loopback_test,
                )
                return {
                    "ok": bool(res.get("ok")),
                    "source": "custom",
                    "arguments": args,
                    "duration_ms": res.get("duration_ms", 0.0),
                    "output": str(res.get("output") or ""),
                    "preview": str(res.get("output") or "")[:500],
                    "media_id": (res.get("media_assets") or [{}])[0].get("id") if res.get("media_assets") else None,
                    "created_media": res.get("media_assets") or [],
                }

            return {
                "ok": False,
                "source": "unknown",
                "arguments": args,
                "duration_ms": 0.0,
                "output": json.dumps({"error": f"Unknown tool '{llm_tool_name}'."}),
                "preview": f"Unknown tool '{llm_tool_name}'.",
                "media_id": None,
                "created_media": [],
            }
        except Exception as exc:
            return {
                "ok": False,
                "source": "error",
                "arguments": args,
                "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                "output": json.dumps({"error": str(exc)}),
                "preview": f"Error: {exc}",
                "media_id": None,
                "created_media": [],
            }


def _build_media_manifest_text(assets: list[dict[str, Any]]) -> str:
    if not assets:
        return ""
    lines = ["\n\n[Attached Media Manifest — call `inspect_media` to perceive contents:]"]
    for a in assets:
        lines.append(
            f"- media_id=\"{a['id']}\" | modality=\"{a['modality']}\" | mime=\"{a['mime_type']}\" "
            f"| filename=\"{a.get('filename') or 'asset'}\" | size={a.get('size_bytes', 0)}B "
            f"| uri=\"{a.get('storage_uri')}\""
        )
    return "\n".join(lines)


def format_history_for_120b(
    db: TzoneDatabase,
    history_messages: list[dict[str, Any]],
    *,
    custom_system_prompt: str = "",
) -> list[dict[str, Any]]:
    """Build clean text + media-manifest messages for `nemotron-3.5-super-vl-120b-a12b`."""
    sys_content = BASE_AGENT_IDENTITY
    if custom_system_prompt and custom_system_prompt.strip():
        sys_content += "\n\n[User System Instructions]\n" + custom_system_prompt.strip()

    formatted: list[dict[str, Any]] = [{"role": "system", "content": sys_content}]

    for msg in history_messages[-40:]:
        role = msg.get("role")
        if role not in ("user", "assistant", "system"):
            continue
        if role == "system":
            formatted.append({"role": "system", "content": str(msg.get("content") or "")[:16000]})
            continue
        text = str(msg.get("content") or "")[:32000]
        media_ids = msg.get("media_ids") or []
        if role == "user" and media_ids:
            assets = db.get_media_assets_by_ids(media_ids)
            text = (text + _build_media_manifest_text(assets)).strip()
        formatted.append({"role": role, "content": text or "(media message)"})

    return formatted


_VERDICT_REVISE_RE = re.compile(r"\bVERDICT\s*:\s*REVISE\b", flags=re.IGNORECASE)


def _critic_requests_revision(critique_text: str) -> bool:
    if not critique_text:
        return False
    if _VERDICT_REVISE_RE.search(critique_text):
        return True
    tail = critique_text[-240:].upper()
    return "REVISE" in tail and "PASS" not in tail


def run_ultra_mode(
    *,
    conversation_id: str,
    emit: Callable[[str, dict[str, Any]], None],
) -> dict[str, Any]:
    """Empty placeholder for `ultra` custom reasoning mode (reserved to be defined later)."""
    # TODO: Define custom Ultra reasoning multi-agent / tree-search architecture here.
    stage_id = new_id("stg")
    placeholder_note = (
        "Ultra mode is currently an empty placeholder reserved for your upcoming custom reasoning "
        "pipeline (`run_ultra_mode` in `backend/agent_engine.py`). Switch to **Fast** or **Thinking** "
        "mode to run live responses right now."
    )
    emit(
        "stage_start",
        {
            "stage_id": stage_id,
            "stage": "ultra_placeholder",
            "label": "Ultra · Placeholder (Reserved)",
            "call_index": 0,
        },
    )
    emit("stage_delta", {"stage_id": stage_id, "delta": "Placeholder stub — no LLM calls executed."})
    emit(
        "stage_end",
        {
            "stage_id": stage_id,
            "stage": "ultra_placeholder",
            "duration_ms": 0.0,
            "tps": 0.0,
        },
    )
    emit("answer_delta", {"delta": placeholder_note})
    return {
        "reply": placeholder_note,
        "reasoning_trace": [
            {
                "stage_id": stage_id,
                "stage": "ultra_placeholder",
                "label": "Ultra · Placeholder (Reserved)",
                "content": "Placeholder stub — no LLM calls executed.",
                "tool_executions": [],
                "duration_ms": 0.0,
                "tps": 0.0,
            }
        ],
        "tool_calls_log": [],
        "created_media_ids": [],
        "usage": {
            "mode": "ultra",
            "calls": 0,
            "total_duration_ms": 0.0,
            "answer_tps": 0.0,
        },
    }


class AgentEngine:
    """Executes `fast`, `thinking`, and `ultra` custom-reasoning chains with live SSE telemetry."""

    def __init__(
        self,
        db: TzoneDatabase,
        media_store: MediaStore,
        mcp_client: RemoteMCPClient,
        *,
        _allow_loopback_test: bool = False,
    ) -> None:
        self.db = db
        self.media_store = media_store
        self.mcp_client = mcp_client
        self._allow_loopback_test = _allow_loopback_test

    def run_turn(
        self,
        *,
        conversation_id: str,
        history_messages: list[dict[str, Any]],
        mode: str = "fast",
        max_tokens: int = 16384,
        temperature: float = 0.6,
        system_prompt: str = "",
        api_key: str | None = None,
        emit: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        selected_mode = mode if mode in REASONING_MODES else "fast"
        clamped_max_tokens = max(256, min(int(max_tokens or 16384), SUPER_VL_MAX_TOKENS_LIMIT))
        clamped_temp = max(0.0, min(float(temperature if temperature is not None else 0.6), 2.0))

        def _emit(event_name: str, data: dict[str, Any]) -> None:
            if emit is not None:
                emit(event_name, data)

        if selected_mode == "ultra":
            return run_ultra_mode(conversation_id=conversation_id, emit=_emit)

        registry = ToolRegistry(
            self.db,
            self.media_store,
            self.mcp_client,
            _allow_loopback_test=self._allow_loopback_test,
        )
        base_messages = format_history_for_120b(
            self.db,
            history_messages,
            custom_system_prompt=system_prompt,
        )

        def _on_pace(wait_s: float) -> None:
            _emit("pace", {"reason": "rpm_window", "wait_seconds": round(wait_s, 2)})

        def _on_retry(attempt: int, status_code: int, wait_s: float) -> None:
            _emit(
                "pace",
                {
                    "reason": "retry_backoff",
                    "attempt": attempt,
                    "status_code": status_code,
                    "wait_seconds": round(wait_s, 2),
                },
            )

        if selected_mode == "fast":
            return self._run_fast_chain(
                conversation_id=conversation_id,
                base_messages=base_messages,
                registry=registry,
                max_tokens=clamped_max_tokens,
                temperature=clamped_temp,
                api_key=api_key,
                emit=_emit,
                on_pace=_on_pace,
                on_retry=_on_retry,
            )

        return self._run_thinking_chain(
            conversation_id=conversation_id,
            base_messages=base_messages,
            registry=registry,
            max_tokens=clamped_max_tokens,
            temperature=clamped_temp,
            api_key=api_key,
            emit=_emit,
            on_pace=_on_pace,
            on_retry=_on_retry,
        )

    def _execute_tool_calls(
        self,
        *,
        tool_calls: list[dict[str, Any]],
        registry: ToolRegistry,
        conversation_id: str,
        api_key: str | None,
        emit: Callable[[str, dict[str, Any]], None],
        on_pace: Callable[[float], None],
        on_retry: Callable[[int, int, float], None],
        tool_calls_log: list[dict[str, Any]],
        created_media_ids: list[str],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Run a batch of tool calls, emitting `tool_start`/`tool_end` and returning `(tool_messages, trace_items)`."""
        tool_msgs: list[dict[str, Any]] = []
        trace_items: list[dict[str, Any]] = []

        for tc in tool_calls:
            call_id = str(tc.get("id") or new_id("call"))
            fn_name = str((tc.get("function") or {}).get("name") or "")
            raw_args = tc.get("parsed_arguments")
            if raw_args is None:
                raw_args = (tc.get("function") or {}).get("arguments")
            display_name, source_kind = registry.describe_tool(fn_name)
            safe_args = sanitize_tool_call_arguments(fn_name, raw_args, registry.llm_tools)

            emit(
                "tool_start",
                {
                    "call_id": call_id,
                    "tool": fn_name,
                    "display_name": display_name,
                    "source": source_kind,
                    "arguments": safe_args,
                },
            )

            exec_res = registry.execute(
                fn_name,
                safe_args,
                conversation_id=conversation_id,
                api_key=api_key,
                on_pace_wait=on_pace,
                on_retry=on_retry,
            )

            for m_asset in exec_res.get("created_media") or []:
                if m_asset.get("id"):
                    created_media_ids.append(m_asset["id"])

            trace_entry = {
                "call_id": call_id,
                "tool": fn_name,
                "display_name": display_name,
                "source": exec_res["source"],
                "arguments": exec_res["arguments"],
                "ok": exec_res["ok"],
                "duration_ms": exec_res["duration_ms"],
                "preview": exec_res["preview"],
                "media_id": exec_res.get("media_id"),
            }
            trace_items.append(trace_entry)
            tool_calls_log.append(trace_entry)

            emit("tool_end", trace_entry)

            tool_msgs.append(
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "name": fn_name,
                    "content": str(exec_res["output"])[:24000],
                }
            )

        return tool_msgs, trace_items

    # ------------------------------------------------------------------
    # Mode 1: FAST (2-Call Chain: Call 1 Tactical Plan + Tools -> Call 2 Streamed Final Answer)
    # ------------------------------------------------------------------
    def _run_fast_chain(
        self,
        *,
        conversation_id: str,
        base_messages: list[dict[str, Any]],
        registry: ToolRegistry,
        max_tokens: int,
        temperature: float,
        api_key: str | None,
        emit: Callable[[str, dict[str, Any]], None],
        on_pace: Callable[[float], None],
        on_retry: Callable[[int, int, float], None],
    ) -> dict[str, Any]:
        overall_start = time.perf_counter()
        reasoning_trace: list[dict[str, Any]] = []
        tool_calls_log: list[dict[str, Any]] = []
        created_media_ids: list[str] = []
        call_count = 0

        # ---- Call 1: Tactical Plan + Tool Calls ----
        stage1_id = new_id("stg")
        emit(
            "stage_start",
            {
                "stage_id": stage1_id,
                "stage": "tactical_plan",
                "label": "Call 1 · Tactical Plan & Tool Selection",
                "call_index": 1,
            },
        )

        call1_instruction = {
            "role": "system",
            "content": (
                "[FAST MODE — CALL 1 OF 2: TACTICAL PLAN + TOOL DISPATCH]\n"
                "Do NOT write the final user-facing answer yet. Instead:\n"
                "1. Write a concise **Tactical Plan** (2–4 short bullet points covering user intent, "
                "key facts/constraints, and response structure).\n"
                "2. If any attached media (`media_...` or URL) needs perception or any MCP / Custom HTTP "
                "tool is needed, emit the appropriate `tool_calls` right now (`inspect_media` for images, "
                "wav/mp3 audio, or mp4 video; external tools for live data/actions)."
            ),
        }
        call1_messages = [*base_messages, call1_instruction]
        call_count += 1
        stream1 = call_nemotron_35_super_vl_120b_a12b(
            messages=call1_messages,
            tools=registry.llm_tools,
            tool_choice="auto",
            max_tokens=min(4096, max_tokens),
            temperature=min(0.4, temperature),
            reasoning_effort="none",
            chat_template_kwargs={"enable_thinking": False},
            stream=True,
            api_key=api_key,
            on_pace_wait=on_pace,
            on_retry=on_retry,
        )
        res1 = consume_nemotron_stream(
            stream1,
            tools=registry.llm_tools,
            on_content_delta=lambda d: emit("stage_delta", {"stage_id": stage1_id, "delta": d}),
        )

        tactical_plan = (res1["content"] or "").strip()
        if not tactical_plan and res1["tool_calls"]:
            names = ", ".join(tc["function"]["name"] for tc in res1["tool_calls"])
            tactical_plan = f"Dispatching tool call(s): {names}"
            emit("stage_delta", {"stage_id": stage1_id, "delta": tactical_plan})

        tool_msgs: list[dict[str, Any]] = []
        stage1_tools: list[dict[str, Any]] = []
        if res1["tool_calls"]:
            tool_msgs, stage1_tools = self._execute_tool_calls(
                tool_calls=res1["tool_calls"],
                registry=registry,
                conversation_id=conversation_id,
                api_key=api_key,
                emit=emit,
                on_pace=on_pace,
                on_retry=on_retry,
                tool_calls_log=tool_calls_log,
                created_media_ids=created_media_ids,
            )

        emit(
            "stage_end",
            {
                "stage_id": stage1_id,
                "stage": "tactical_plan",
                "duration_ms": res1["duration_ms"],
                "tps": res1["tps"],
                "tool_count": len(stage1_tools),
            },
        )
        reasoning_trace.append(
            {
                "stage_id": stage1_id,
                "stage": "tactical_plan",
                "label": "Call 1 · Tactical Plan & Tool Selection",
                "content": tactical_plan,
                "tool_executions": stage1_tools,
                "duration_ms": res1["duration_ms"],
                "tps": res1["tps"],
            }
        )

        # ---- Call 2: Streamed Final Answer ----
        stage2_id = new_id("stg")
        emit(
            "stage_start",
            {
                "stage_id": stage2_id,
                "stage": "final_answer",
                "label": "Call 2 · Streamed Final Answer",
                "call_index": 2,
            },
        )

        call2_messages = list(base_messages)
        assistant_step1: dict[str, Any] = {"role": "assistant", "content": tactical_plan or None}
        if res1["tool_calls"]:
            assistant_step1["tool_calls"] = [
                {"id": tc["id"], "type": "function", "function": tc["function"]}
                for tc in res1["tool_calls"]
            ]
        call2_messages.append(assistant_step1)
        call2_messages.extend(tool_msgs)
        call2_messages.append(
            {
                "role": "system",
                "content": (
                    "[FAST MODE — CALL 2 OF 2: FINAL ANSWER]\n"
                    "Using your tactical plan and any tool/media results above, deliver the complete, "
                    "clear, well-structured final response to the user now. Do not repeat internal meta-headers."
                ),
            }
        )

        call_count += 1
        stream2 = call_nemotron_35_super_vl_120b_a12b(
            messages=call2_messages,
            max_tokens=max_tokens,
            temperature=temperature,
            reasoning_effort="none",
            chat_template_kwargs={"enable_thinking": False},
            stream=True,
            api_key=api_key,
            on_pace_wait=on_pace,
            on_retry=on_retry,
        )
        res2 = consume_nemotron_stream(
            stream2,
            on_content_delta=lambda d: emit("answer_delta", {"delta": d}),
        )
        emit(
            "stage_end",
            {
                "stage_id": stage2_id,
                "stage": "final_answer",
                "duration_ms": res2["duration_ms"],
                "tps": res2["tps"],
            },
        )

        final_reply = (res2["content"] or "").strip() or tactical_plan or "(No response generated.)"
        total_ms = round((time.perf_counter() - overall_start) * 1000, 1)
        return {
            "reply": final_reply,
            "reasoning_trace": reasoning_trace,
            "tool_calls_log": tool_calls_log,
            "created_media_ids": created_media_ids,
            "usage": {
                "mode": "fast",
                "calls": call_count,
                "total_duration_ms": total_ms,
                "answer_tps": res2["tps"],
            },
        }

    # ------------------------------------------------------------------
    # Mode 2: THINKING (4-Stage Chain: Planner -> Executor -> Critic [max 1 REVISE] -> Synthesizer)
    # ------------------------------------------------------------------
    def _run_thinking_chain(
        self,
        *,
        conversation_id: str,
        base_messages: list[dict[str, Any]],
        registry: ToolRegistry,
        max_tokens: int,
        temperature: float,
        api_key: str | None,
        emit: Callable[[str, dict[str, Any]], None],
        on_pace: Callable[[float], None],
        on_retry: Callable[[int, int, float], None],
    ) -> dict[str, Any]:
        overall_start = time.perf_counter()
        reasoning_trace: list[dict[str, Any]] = []
        tool_calls_log: list[dict[str, Any]] = []
        created_media_ids: list[str] = []
        call_count = 0

        avail_tool_names = [t["function"]["name"] for t in registry.llm_tools]

        # ---- Stage 1: Planner ----
        planner_id = new_id("stg")
        call_count += 1
        emit(
            "stage_start",
            {
                "stage_id": planner_id,
                "stage": "planner",
                "label": "Stage 1 · Planner",
                "call_index": call_count,
            },
        )
        planner_messages = [
            *base_messages,
            {
                "role": "system",
                "content": (
                    "[THINKING MODE — STAGE 1/4: PLANNER]\n"
                    f"Available tools for Stage 2 Executor: {', '.join(avail_tool_names)}.\n"
                    "Produce a rigorous, structured execution plan with:\n"
                    "- **Objective & Constraints**: Exact requirements and subtle edge cases.\n"
                    "- **Tool & Media Perception Plan**: Exact `inspect_media` prompts or MCP/webhook calls needed.\n"
                    "- **Verification Checklist**: Concrete criteria Stage 3 Critic must verify."
                ),
            },
        ]
        planner_stream = call_nemotron_35_super_vl_120b_a12b(
            messages=planner_messages,
            max_tokens=min(4096, max_tokens),
            temperature=0.3,
            reasoning_effort="none",
            chat_template_kwargs={"enable_thinking": False},
            stream=True,
            api_key=api_key,
            on_pace_wait=on_pace,
            on_retry=on_retry,
        )
        planner_res = consume_nemotron_stream(
            planner_stream,
            on_content_delta=lambda d: emit("stage_delta", {"stage_id": planner_id, "delta": d}),
        )
        plan_text = (planner_res["content"] or "").strip()
        emit(
            "stage_end",
            {
                "stage_id": planner_id,
                "stage": "planner",
                "duration_ms": planner_res["duration_ms"],
                "tps": planner_res["tps"],
            },
        )
        reasoning_trace.append(
            {
                "stage_id": planner_id,
                "stage": "planner",
                "label": "Stage 1 · Planner",
                "content": plan_text,
                "tool_executions": [],
                "duration_ms": planner_res["duration_ms"],
                "tps": planner_res["tps"],
            }
        )

        # ---- Stage 2: Executor (Tool & Media Loop) ----
        exec_id = new_id("stg")
        emit(
            "stage_start",
            {
                "stage_id": exec_id,
                "stage": "executor",
                "label": "Stage 2 · Executor (Tool & Media Loop)",
                "call_index": call_count + 1,
            },
        )
        exec_messages: list[dict[str, Any]] = [
            *base_messages,
            {
                "role": "system",
                "content": (
                    f"[THINKING MODE — STAGE 2/4: EXECUTOR]\nPlanner Blueprint:\n{plan_text}\n\n"
                    "Execute the plan step-by-step. Invoke `inspect_media` for any attached or discovered "
                    "media and call any needed MCP or Custom HTTP tools. Once all evidence is gathered, "
                    "write comprehensive **Executor Findings & Draft Solution**."
                ),
            },
        ]
        exec_notes_parts: list[str] = []
        exec_stage_tools: list[dict[str, Any]] = []
        exec_duration_ms = 0.0
        exec_last_tps = 0.0

        for round_idx in range(MAX_EXECUTOR_ROUNDS):
            call_count += 1
            exec_stream = call_nemotron_35_super_vl_120b_a12b(
                messages=exec_messages,
                tools=registry.llm_tools,
                tool_choice="auto",
                max_tokens=min(8192, max_tokens),
                temperature=0.4,
                reasoning_effort="none",
                chat_template_kwargs={"enable_thinking": False},
                stream=True,
                api_key=api_key,
                on_pace_wait=on_pace,
                on_retry=on_retry,
            )
            step_res = consume_nemotron_stream(
                exec_stream,
                tools=registry.llm_tools,
                on_content_delta=lambda d: emit("stage_delta", {"stage_id": exec_id, "delta": d}),
            )
            exec_duration_ms += step_res["duration_ms"]
            exec_last_tps = step_res["tps"] or exec_last_tps

            step_text = (step_res["content"] or "").strip()
            if step_text:
                exec_notes_parts.append(step_text)

            if not step_res["tool_calls"]:
                break

            assistant_msg: dict[str, Any] = {
                "role": "assistant",
                "content": step_text or None,
                "tool_calls": [
                    {"id": tc["id"], "type": "function", "function": tc["function"]}
                    for tc in step_res["tool_calls"]
                ],
            }
            exec_messages.append(assistant_msg)
            t_msgs, t_trace = self._execute_tool_calls(
                tool_calls=step_res["tool_calls"],
                registry=registry,
                conversation_id=conversation_id,
                api_key=api_key,
                emit=emit,
                on_pace=on_pace,
                on_retry=on_retry,
                tool_calls_log=tool_calls_log,
                created_media_ids=created_media_ids,
            )
            exec_stage_tools.extend(t_trace)
            exec_messages.extend(t_msgs)
            if round_idx + 1 < MAX_EXECUTOR_ROUNDS:
                emit("stage_delta", {"stage_id": exec_id, "delta": "\n\n"})

        executor_findings = "\n\n".join(exec_notes_parts).strip()
        emit(
            "stage_end",
            {
                "stage_id": exec_id,
                "stage": "executor",
                "duration_ms": round(exec_duration_ms, 1),
                "tps": exec_last_tps,
                "tool_count": len(exec_stage_tools),
            },
        )
        reasoning_trace.append(
            {
                "stage_id": exec_id,
                "stage": "executor",
                "label": "Stage 2 · Executor (Tool & Media Loop)",
                "content": executor_findings or "(Completed via tool execution.)",
                "tool_executions": exec_stage_tools,
                "duration_ms": round(exec_duration_ms, 1),
                "tps": exec_last_tps,
            }
        )

        # ---- Stage 3: Critic / Verifier (with max 1 REVISE pass) ----
        critic_id = new_id("stg")
        call_count += 1
        emit(
            "stage_start",
            {
                "stage_id": critic_id,
                "stage": "critic",
                "label": "Stage 3 · Critic / Verifier",
                "call_index": call_count,
            },
        )
        tool_digest = json.dumps(
            [
                {
                    "tool": t["display_name"],
                    "arguments": t["arguments"],
                    "ok": t["ok"],
                    "preview": t["preview"],
                }
                for t in tool_calls_log
            ],
            ensure_ascii=False,
        )
        critic_messages = [
            *base_messages,
            {
                "role": "system",
                "content": (
                    "[THINKING MODE — STAGE 3/4: CRITIC / VERIFIER]\n"
                    f"Planner Blueprint:\n{plan_text}\n\n"
                    f"Executed Tools Summary:\n{tool_digest}\n\n"
                    f"Executor Findings & Draft:\n{executor_findings}\n\n"
                    "Audit the Executor's work critically for factual errors, logic/math bugs, "
                    "uninspected media attachments, or missing requirements.\n"
                    "Conclude on the final line with EXACTLY one of:\n"
                    "- `VERDICT: PASS` (if complete, accurate, and ready to synthesize)\n"
                    "- `VERDICT: REVISE` (ONLY if a concrete error, missing tool/media inspection, or major omission must be fixed first)"
                ),
            },
        ]
        critic_stream = call_nemotron_35_super_vl_120b_a12b(
            messages=critic_messages,
            max_tokens=min(4096, max_tokens),
            temperature=0.2,
            reasoning_effort="none",
            chat_template_kwargs={"enable_thinking": False},
            stream=True,
            api_key=api_key,
            on_pace_wait=on_pace,
            on_retry=on_retry,
        )
        critic_res = consume_nemotron_stream(
            critic_stream,
            on_content_delta=lambda d: emit("stage_delta", {"stage_id": critic_id, "delta": d}),
        )
        critique_text = (critic_res["content"] or "").strip()
        needs_revision = _critic_requests_revision(critique_text)
        verdict = "REVISE" if needs_revision else "PASS"
        emit(
            "stage_end",
            {
                "stage_id": critic_id,
                "stage": "critic",
                "verdict": verdict,
                "duration_ms": critic_res["duration_ms"],
                "tps": critic_res["tps"],
            },
        )
        reasoning_trace.append(
            {
                "stage_id": critic_id,
                "stage": "critic",
                "label": f"Stage 3 · Critic / Verifier ({verdict})",
                "verdict": verdict,
                "content": critique_text,
                "tool_executions": [],
                "duration_ms": critic_res["duration_ms"],
                "tps": critic_res["tps"],
            }
        )

        # Optional max 1 REVISE pass if Critic returned VERDICT: REVISE
        revision_findings = ""
        if needs_revision:
            rev_id = new_id("stg")
            call_count += 1
            emit(
                "stage_start",
                {
                    "stage_id": rev_id,
                    "stage": "reviser",
                    "label": "Stage 3b · Revision Pass (1/1)",
                    "call_index": call_count,
                },
            )
            rev_messages: list[dict[str, Any]] = [
                *exec_messages,
                {
                    "role": "assistant",
                    "content": executor_findings or "Initial execution pass complete.",
                },
                {
                    "role": "system",
                    "content": (
                        f"[CRITIC REQUESTED REVISION (1/1 MAX)]\n{critique_text}\n\n"
                        "Address every issue raised by the Critic now. You may invoke `inspect_media` "
                        "or tools if needed, then provide the corrected findings."
                    ),
                },
            ]
            rev_stream = call_nemotron_35_super_vl_120b_a12b(
                messages=rev_messages,
                tools=registry.llm_tools,
                tool_choice="auto",
                max_tokens=min(6144, max_tokens),
                temperature=0.3,
                reasoning_effort="none",
                chat_template_kwargs={"enable_thinking": False},
                stream=True,
                api_key=api_key,
                on_pace_wait=on_pace,
                on_retry=on_retry,
            )
            rev_res = consume_nemotron_stream(
                rev_stream,
                tools=registry.llm_tools,
                on_content_delta=lambda d: emit("stage_delta", {"stage_id": rev_id, "delta": d}),
            )
            rev_tools: list[dict[str, Any]] = []
            rev_parts = [rev_res["content"].strip()] if rev_res["content"].strip() else []
            rev_dur = rev_res["duration_ms"]

            if rev_res["tool_calls"]:
                t_msgs, rev_tools = self._execute_tool_calls(
                    tool_calls=rev_res["tool_calls"],
                    registry=registry,
                    conversation_id=conversation_id,
                    api_key=api_key,
                    emit=emit,
                    on_pace=on_pace,
                    on_retry=on_retry,
                    tool_calls_log=tool_calls_log,
                    created_media_ids=created_media_ids,
                )
                rev_messages.append(
                    {
                        "role": "assistant",
                        "content": rev_res["content"] or None,
                        "tool_calls": [
                            {"id": tc["id"], "type": "function", "function": tc["function"]}
                            for tc in rev_res["tool_calls"]
                        ],
                    }
                )
                rev_messages.extend(t_msgs)
                call_count += 1
                rev_followup = call_nemotron_35_super_vl_120b_a12b(
                    messages=rev_messages,
                    max_tokens=min(4096, max_tokens),
                    temperature=0.3,
                    reasoning_effort="none",
                    chat_template_kwargs={"enable_thinking": False},
                    stream=True,
                    api_key=api_key,
                    on_pace_wait=on_pace,
                    on_retry=on_retry,
                )
                rev_res2 = consume_nemotron_stream(
                    rev_followup,
                    on_content_delta=lambda d: emit("stage_delta", {"stage_id": rev_id, "delta": d}),
                )
                rev_dur += rev_res2["duration_ms"]
                if rev_res2["content"].strip():
                    rev_parts.append(rev_res2["content"].strip())

            revision_findings = "\n\n".join(rev_parts).strip()
            emit(
                "stage_end",
                {
                    "stage_id": rev_id,
                    "stage": "reviser",
                    "duration_ms": round(rev_dur, 1),
                    "tps": rev_res["tps"],
                    "tool_count": len(rev_tools),
                },
            )
            reasoning_trace.append(
                {
                    "stage_id": rev_id,
                    "stage": "reviser",
                    "label": "Stage 3b · Revision Pass (1/1)",
                    "content": revision_findings or "(Revision tools executed.)",
                    "tool_executions": rev_tools,
                    "duration_ms": round(rev_dur, 1),
                    "tps": rev_res["tps"],
                }
            )

        # ---- Stage 4: Final Synthesizer ----
        synth_id = new_id("stg")
        call_count += 1
        emit(
            "stage_start",
            {
                "stage_id": synth_id,
                "stage": "synthesizer",
                "label": "Stage 4 · Final Synthesizer",
                "call_index": call_count,
            },
        )
        synth_context_parts = [
            f"### Planner Blueprint\n{plan_text}",
            f"### Executor Findings\n{executor_findings}",
            f"### Critic Audit ({verdict})\n{critique_text}",
        ]
        if revision_findings:
            synth_context_parts.append(f"### Post-Critique Revision\n{revision_findings}")

        synth_messages = [
            *exec_messages,
            {
                "role": "system",
                "content": (
                    "[THINKING MODE — STAGE 4/4: FINAL SYNTHESIZER]\n"
                    + "\n\n".join(synth_context_parts)
                    + "\n\nSynthesize the verified, authoritative, clearly formatted final answer for the user now. "
                    "Do not expose internal stage markers unless asked."
                ),
            },
        ]
        synth_stream = call_nemotron_35_super_vl_120b_a12b(
            messages=synth_messages,
            max_tokens=max_tokens,
            temperature=temperature,
            reasoning_effort="none",
            chat_template_kwargs={"enable_thinking": False},
            stream=True,
            api_key=api_key,
            on_pace_wait=on_pace,
            on_retry=on_retry,
        )
        synth_res = consume_nemotron_stream(
            synth_stream,
            on_content_delta=lambda d: emit("answer_delta", {"delta": d}),
        )
        emit(
            "stage_end",
            {
                "stage_id": synth_id,
                "stage": "synthesizer",
                "duration_ms": synth_res["duration_ms"],
                "tps": synth_res["tps"],
            },
        )

        final_reply = (
            (synth_res["content"] or "").strip()
            or revision_findings
            or executor_findings
            or "(No response generated.)"
        )
        total_ms = round((time.perf_counter() - overall_start) * 1000, 1)
        return {
            "reply": final_reply,
            "reasoning_trace": reasoning_trace,
            "tool_calls_log": tool_calls_log,
            "created_media_ids": created_media_ids,
            "usage": {
                "mode": "thinking",
                "calls": call_count,
                "verdict": verdict,
                "revised": needs_revision,
                "total_duration_ms": total_ms,
                "answer_tps": synth_res["tps"],
            },
        }
