import logging

from ..models import ChatResponse
from ..redis_manager import redis_manager
from .text_utils import detect_language
from .tutor_graph import tutor_graph

logger = logging.getLogger(__name__)


async def process_chat(
    *,
    session_id: str,
    message: str,
    context_model: str = "unknown",
    context_route: str | None = None,
) -> ChatResponse:
    try:
        logger.info(
            f"[PROCESS_CHAT] session={session_id} "
            f"message='{message}' context_model={context_model} "
            f"context_route={context_route}"
        )

        stored_session = await redis_manager.get_session(session_id)
        session = stored_session or {}
        if stored_session is None:
            session["is_first_session"] = True
        else:
            session.setdefault("is_first_session", False)

        stored_context_model = session.get("context_model")
        if stored_context_model in (None, "", "unknown") and isinstance(
            session.get("context"), dict
        ):
            stored_context_model = session["context"].get("model")

        effective_context_model = (
            stored_context_model
            if context_model in (None, "", "unknown") and stored_context_model
            else context_model
        )

        session_context = (
            dict(session.get("context"))
            if isinstance(session.get("context"), dict)
            else {}
        )

        stored_context_route = session.get("context_route") or session_context.get(
            "route"
        )
        effective_context_route = context_route or stored_context_route

        session_context["model"] = effective_context_model
        if effective_context_route:
            session_context["route"] = effective_context_route

        if "context" in session and isinstance(session["context"], dict):
            session["context"] = session_context

        initial_state = {
            **session,
            "session_id": session_id,
            "message": message,
            "context_model": effective_context_model,
            "context_route": effective_context_route,
            "context": session_context,
        }

        if message.strip():
            initial_state["lang"] = detect_language(message)

        result = await tutor_graph.ainvoke(initial_state)

        result_context_model = result.get("context_model", effective_context_model)
        result_context_route = result.get("context_route", effective_context_route)
        session_context["model"] = result_context_model
        if result_context_route:
            session_context["route"] = result_context_route

        await redis_manager.update_session(
            session_id,
            {
                "context_model": result_context_model,
                "context_route": result_context_route,
                "context": session_context,
                **{
                    k: result[k]
                    for k in (
                        "mode",
                        "exercise_id",
                        "required_module",
                        "current_step",
                        "paused",
                        "last_known_module",
                        "lang",
                        "exercise_document",
                        "pending_exercise_id",
                        "pending_required_module",
                        "pending_exercise_document",
                        "pending_goal",
                        "pending_distance",
                        "pending_user_msg",
                        "is_first_session",
                    )
                    if k in result
                },
            },
        )

        response_text = result.get("response") or ""

        return ChatResponse(
            response=response_text,
            exercise_id=result.get("exercise_id"),
            current_step=result.get("current_step"),
        )

    except Exception:
        logger.error("Error in process_chat", exc_info=True)
        return ChatResponse(
            response="I encountered an error processing your message.",
            exercise_id=None,
            current_step=None,
            fallback=True,
        )
