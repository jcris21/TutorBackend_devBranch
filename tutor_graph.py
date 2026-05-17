import asyncio
import json
import logging
import time
from typing import Optional, Tuple

from .redis_manager import redis_manager
from .session_manager import connection_manager as shared_connection_manager

HINT_DELAY_SECONDS: int = 30

logger = logging.getLogger(__name__)


class HintManager:
    """Schedules and sends hints when the user is stuck on a step."""

    def __init__(self):
        self._hint_tasks: dict[str, asyncio.Task] = {}
        self._connection_manager = shared_connection_manager

    async def on_step_entered(self, session_id: str) -> None:
        self._cancel_task(session_id)
        session = await redis_manager.get_session(session_id) or {}
        step_index = session.get("current_step", 0)

        await redis_manager.update_session(
            session_id,
            {
                "hint_step": step_index,
                "hint_shown_indices": [],
            },
        )

        self._schedule_hint(session_id)

    async def on_step_progress(self, session_id: str) -> None:
        self._cancel_task(session_id)
        self._schedule_hint(session_id)

    async def cancel(self, session_id: str) -> None:
        self._cancel_task(session_id)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _cancel_task(self, session_id: str) -> None:
        task = self._hint_tasks.pop(session_id, None)
        if task and not task.done():
            task.cancel()

    def _schedule_hint(self, session_id: str) -> None:
        existing = self._hint_tasks.get(session_id)
        if existing and not existing.done():
            return

        self._hint_tasks[session_id] = asyncio.create_task(
            self._delayed_hint_check(session_id),
            name=f"hint_check:{session_id}",
        )

    async def _delayed_hint_check(self, session_id: str) -> None:
        try:
            await asyncio.sleep(HINT_DELAY_SECONDS)

            session = await redis_manager.get_session(session_id) or {}

            if session.get("mode") != "exercise_active":
                return

            hint_step = session.get("hint_step")
            if hint_step is None:
                return

            if session.get("current_step") != hint_step:
                return

            idx, hint = self._pick_next_hint(session)
            if idx is None or not hint:
                return

            await self._connection_manager.send_message(
                session_id,
                {
                    "type": "tutor_hint",
                    "message": hint,
                    "timestamp": time.time(),
                },
            )

            shown = list(session.get("hint_shown_indices") or [])
            shown.append(idx)
            await redis_manager.update_session(
                session_id,
                {"hint_shown_indices": shown},
            )

        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Hint check failed for %s", session_id)
        finally:
            self._hint_tasks.pop(session_id, None)

    def _pick_next_hint(self, session: dict) -> Tuple[Optional[int], Optional[str]]:
        doc_raw = session.get("exercise_document")
        step_index = session.get("current_step", 0)
        if not doc_raw:
            return None, None

        try:
            doc = json.loads(doc_raw) if isinstance(doc_raw, str) else doc_raw
            steps = doc.get("steps", [])
            if step_index < 0 or step_index >= len(steps):
                return None, None
            hints = steps[step_index].get("hints") or []
        except Exception:
            return None, None

        shown = set(session.get("hint_shown_indices") or [])
        for i, hint in enumerate(hints):
            if i not in shown:
                return i, hint

        return None, None


hint_manager = HintManager()
