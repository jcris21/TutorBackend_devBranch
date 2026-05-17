import json
import logging
from typing import Any, Dict, List, Optional

from .drift_manager import drift_manager
from .exercise_repository import dumps_exercise_document, load_exercise_document_sync
from .models import Exercise
from .redis_manager import redis_manager

logger = logging.getLogger(__name__)

collection_name = "exercises_structured"


def save_exercise(exercise: Exercise) -> str:
    logger.warning(
        "save_exercise is deprecated for the normalized Postgres exercise schema; "
        "write exercises through the canonical import pipeline instead."
    )
    return exercise.exercise_id


def get_step(state, step_index: int):
    doc_raw = state.get("exercise_document")

    if not doc_raw:
        return None

    try:
        doc = json.loads(doc_raw) if isinstance(doc_raw, str) else doc_raw
    except Exception:
        return None

    steps = doc.get("steps", [])

    if step_index < 0 or step_index >= len(steps):
        return None

    return steps[step_index]


class ExerciseManager:
    def get_exercise(self, exercise_id: str, lang: str = "en") -> Optional[dict]:
        return load_exercise_document_sync(exercise_id, lang=lang)

    def get_exercise_step(
        self,
        exercise_id: str,
        step_order: int,
        lang: str = "en",
    ) -> Optional[dict]:
        document = self.get_exercise(exercise_id, lang=lang)
        if not document:
            return None

        for step in document.get("steps", []):
            if step.get("step_order") == step_order:
                return step

        return None

    def get_exercise_document_json(
        self, exercise_id: str, lang: str = "en"
    ) -> str | None:
        document = self.get_exercise(exercise_id, lang=lang)
        return dumps_exercise_document(document) if document else None


exercise_manager = ExerciseManager()


def get_exercise(exercise_id: str, lang: str = "en") -> Optional[dict]:
    return exercise_manager.get_exercise(exercise_id, lang=lang)


def get_exercise_step(
    exercise_id: str,
    step_order: int,
    lang: str = "en",
) -> Optional[dict]:
    return exercise_manager.get_exercise_step(exercise_id, step_order, lang=lang)


def search_exercises(query: str, n_results: int = 5) -> List[Dict[str, Any]]:
    logger.warning("search_exercises is deprecated; use learn_agent.exercise_search")
    return []


# --------------------------------------------------------------------------- #
# Exercise-state lifecycle helper
# --------------------------------------------------------------------------- #
async def clear_active_exercise(session_id: str) -> None:
    """Wipe all exercise-related state for a session, but keep the session.

    This is the single source of truth for "stop the current exercise without
    discarding the chat session". Callers:

    * the WebSocket layer when the FE sends ``exercise_action: "cancel"``
    * graph nodes when the user types a natural-language cancel, completes
      the exercise, or hits an unrecoverable error mid-flow

    After this returns, the session in Redis still exists (chat language,
    interaction history, ``is_first_session`` flag, etc.) but ``mode`` is
    ``"idle"`` and every exercise/drift field is cleared so the next
    ``process_chat`` call starts from a clean slate.
    """
    # Cancel any pending delayed drift check-in and zero out drift flags.
    await drift_manager.clear_drift(session_id)

    await redis_manager.update_session(
        session_id,
        {
            "mode": "idle",
            "exercise_id": None,
            "exercise_document": None,
            "current_step": None,
            "step_id": None,
            "required_module": None,
            "allowed_models": [],
            "pending_exercise_id": None,
            "pending_required_module": None,
            "pending_exercise_document": None,
            "pending_goal": None,
            "pending_distance": None,
            "pending_user_msg": None,
            "paused": False,
            # drift_* are also written by clear_drift above; we repeat them
            # here so the helper has a single, self-contained contract.
            "drift_detected": False,
            "drift_notified": False,
            "drift_at": None,
        },
    )
