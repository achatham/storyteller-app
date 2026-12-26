"""Disk-persisted sleep/wake Antigravity session manager keyed per `(book_id, scope)`."""
from __future__ import annotations

import asyncio
import os
import time
import uuid
from pathlib import Path
from typing import Any

from pipeline import costs
from pipeline.config import AGENT_MODEL, AGENT_SESSIONS_DIR

from .. import db, storage


class SessionManager:
    """Manages resumable `google.antigravity.Agent` sessions backed by `agent_sessions` table."""

    def __init__(self, book_id: int, scope: str, model: str = AGENT_MODEL):
        self.book_id = int(book_id)
        self.scope = str(scope)
        self.model = model
        self.save_dir = AGENT_SESSIONS_DIR / f"book_{self.book_id}"

    def _record_usage(self, agent: Any, kind: str = "agent"):
        try:
            u = getattr(getattr(agent, "conversation", None), "total_usage", None)
            if not u:
                return
            pin = int(getattr(u, "prompt_token_count", 0) or 0)
            pout = int(getattr(u, "candidates_token_count", 0) or 0)
            thought = int(getattr(u, "thoughts_token_count", 0) or 0)
            tot = int(getattr(u, "total_token_count", 0) or 0)
            if pin or pout or thought:
                costs.record(
                    self.model, kind, pin, pout, tot or (pin + pout + thought),
                    run=f"book:{self.book_id}", thought_tokens=thought,
                )
        except Exception:  # noqa: BLE001 -- accounting is best-effort
            pass

    async def run_turn_async(
        self,
        prompt: str,
        *,
        system_instruction: str,
        tools: list[Any],
        response_schema: Any = None,
        thinking_level: str = "medium",
        max_model_calls: int = 12,
        max_tool_calls: int = 18,
    ) -> dict[str, Any]:
        from google.antigravity import (
            Agent,
            BuiltinTools,
            CapabilitiesConfig,
            GeminiAPIEndpoint,
            GeminiModelOptions,
            LocalAgentConfig,
            ModelTarget,
            ThinkingLevel,
            policy,
            types,
        )

        api_key = os.environ.get("GEMINI_API_KEY") or ""
        if not api_key:
            raise RuntimeError("GEMINI_API_KEY is not configured")

        self.save_dir.mkdir(parents=True, exist_ok=True)
        gcs_prefix = storage.agent_session_prefix(self.book_id)
        if storage.is_gcs():
            try:
                storage.get_storage().sync_dir_from_storage(gcs_prefix, self.save_dir)
            except Exception:  # noqa: BLE001 -- fresh session fallback on sync miss
                pass

        existing = db.agent_session_get(self.book_id, self.scope)
        has_files = bool(existing and any(self.save_dir.glob(f"*{existing['session_id']}*")))
        if existing and has_files:
            conv_id = existing["session_id"]
            mode = types.SessionContinuationMode.RESUME
        else:
            conv_id = existing["session_id"] if existing else f"{self.scope.replace(':', '_')}_{uuid.uuid4().hex[:10]}"
            mode = types.SessionContinuationMode.CREATE_ONLY

        tl = getattr(ThinkingLevel, thinking_level.upper(), ThinkingLevel.MEDIUM)
        cfg = LocalAgentConfig(
            model=ModelTarget(
                name=self.model,
                endpoint=GeminiAPIEndpoint(
                    api_key=api_key,
                    options=GeminiModelOptions(thinking_level=tl),
                ),
            ),
            system_instruction=system_instruction,
            tools=tools,
            capabilities=CapabilitiesConfig(
                enable_subagents=False,
                enabled_tools=[BuiltinTools.FINISH],
            ),
            policies=[policy.allow_all()],
            response_schema=response_schema,
            save_dir=str(self.save_dir),
            conversation_id=conv_id,
            session_continuation_mode=mode,
            budget_config=types.BudgetConfig(
                max_model_calls=max_model_calls,
                max_tool_calls=max_tool_calls,
                max_total_tokens=260_000,
                scope=types.BudgetScope.FORWARD_LOOKING,
            ),
        )

        t0 = time.monotonic()
        try:
            async with Agent(cfg) as agent:
                resp = await agent.chat(prompt)
                structured = None
                if response_schema is not None:
                    try:
                        so = await resp.structured_output()
                        structured = so.model_dump() if hasattr(so, "model_dump") else so
                    except Exception:  # noqa: BLE001
                        structured = None
                text = await resp.text()
                self._record_usage(agent, kind=f"agent:{self.scope}")
        finally:
            if storage.is_gcs():
                try:
                    storage.get_storage().sync_dir_to_storage(self.save_dir, gcs_prefix)
                except Exception:  # noqa: BLE001 -- best-effort session upload
                    pass

        db.agent_session_upsert(
            self.book_id, self.scope, conv_id,
            {"last_turn_s": round(time.monotonic() - t0, 2), "resumed": mode == types.SessionContinuationMode.RESUME},
        )
        return {"session_id": conv_id, "text": text, "structured": structured}

    def run_turn(self, prompt: str, **kwargs) -> dict[str, Any]:
        """Synchronous wrapper executing `run_turn_async` cleanly from worker threads."""
        return asyncio.run(self.run_turn_async(prompt, **kwargs))
