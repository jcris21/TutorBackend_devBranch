import logging
from typing import Any, Dict, Optional

from ms_ai.app.exercise_manager import get_step
from ms_ai.app.hint_manager import hint_manager
from ms_ai.app.learn_agent.i18n import t
from ms_ai.app.redis_manager import redis_manager

from .reinforce import evaluate_reinforce

logger = logging.getLogger(__name__)


def _praise_response(text: str, lang: str) -> str:
    prefix = t("reinforce_success_prefix", lang)
    text = (text or "").strip()
    return f"{prefix} {text}".strip()


async def process_ui_event(
    *,
    session_id: str,
    event: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    session = await redis_manager.get_session(session_id) or {}

    mode = session.get("mode")
    if mode != "exercise_active":
        return None

    state = {
        **session,
        "session_id": session_id,
        "event": event,
    }

    result = await evaluate_reinforce(state, event)
    status = result.get("status")

    # Recoverable / blocking -> immediate tutor feedback
    if status in ("recoverable_error", "blocking_error"):
        if result.get("failure_reason") in (
            "wrong_event_type",
            "wrong_label",
            "wrong_field_and_value",
        ):
            return None

        await redis_manager.update_session(
            session_id,
            {"reinforce_feedback_shown": True},
        )

        return {
            "kind": "feedback",
            "response": result.get("feedback_message") or "",
            "current_step": result.get("current_step"),
            "exercise_id": session.get("exercise_id"),
        }

    # Success -> persist step and push next instruction
    if status == "success":
        previous_step = session.get("current_step", 0)
        new_step = result["current_step"]
        new_step_progress = result.get("step_progress", 0)
        lang = session.get("lang") or "en"
        should_praise = session.get("reinforce_feedback_shown", False)

        await redis_manager.update_session(
            session_id,
            {
                "current_step": new_step,
                "step_progress": new_step_progress,
                "mode": "exercise_active",
            },
        )

        # Step sequence still in progress; no tutor push yet.
        if new_step == previous_step:
            return None

        next_step = get_step(
            {
                **session,
                "current_step": new_step,
            },
            new_step,
        )

        update_data: Dict[str, Any] = {"reinforce_feedback_shown": False}

        if not next_step:
            await hint_manager.cancel(session_id)
            update_data["mode"] = "idle"
            update_data["step_progress"] = 0
            await redis_manager.update_session(session_id, update_data)
            response = t("exercise_completed", lang)
            if should_praise:
                response = _praise_response(response, lang)
            return {
                "kind": "feedback",
                "response": response,
                "current_step": new_step,
                "exercise_id": session.get("exercise_id"),
            }

        required_module = next_step.get("validation_steps", {}).get("required_module")
        update_data["required_module"] = required_module
        await redis_manager.update_session(session_id, update_data)

        instruction = next_step.get("instruction") or ""
        if should_praise:
            response = _praise_response(instruction, lang)
        else:
            response = instruction

        return {
            "kind": "success",
            "response": response,
            "current_step": new_step,
            "exercise_id": session.get("exercise_id"),
        }

    return None
