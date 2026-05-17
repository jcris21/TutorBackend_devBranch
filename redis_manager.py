import json
import logging

from langchain_core.messages import HumanMessage, SystemMessage

from ms_ai.app.models import TutorState, llm

from ..drift_manager import drift_manager
from ..exercise_manager import clear_active_exercise, get_step
from ..redis_manager import redis_manager
from .exercise_search import find_best_exercise_candidate, should_offer_switch
from .i18n import t
from .llm_services import general_tutor_response, normalize_model_name
from .text_utils import (
    _is_value_intent,
    detect_language,
    is_cancel,
    is_continue_current,
    is_next,
    is_no_or_pause,
    is_switch,
    is_yes,
    normalize_required,
)

logger = logging.getLogger(__name__)


def _get_context_route(state: TutorState) -> str | None:
    route = state.get("context_route")
    if route:
        return route

    context = state.get("context")
    if isinstance(context, dict):
        return context.get("route")

    return None


async def load_session(state: TutorState):
    session = await redis_manager.get_session(state["session_id"]) or {}

    if "context" in session and not state.get("context_model"):
        ctx = session.get("context")
        if isinstance(ctx, dict):
            state["context_model"] = ctx.get("model")

    if session.get("lang") and not state.get("lang"):
        state["lang"] = session["lang"]
    elif state.get("lang_hint") and not state.get("lang"):
        state["lang"] = state["lang_hint"]
    elif not state.get("lang"):
        state["lang"] = detect_language(state.get("message", ""))

    return {**session, **state}


async def idle_node(state: TutorState):
    user_msg = (state.get("message") or "").strip()
    lang = state.get("lang") or "en"
    is_first_session = state.get("is_first_session", False)

    if not user_msg:
        if is_first_session:
            return {
                "mode": "idle",
                "response": t("welcome_first_session", lang),
                "is_first_session": False,
            }
        return {
            "mode": "idle",
            "response": t("welcome_back", lang),
        }

    candidate = await find_best_exercise_candidate(user_msg, lang)

    MAX_DISTANCE = 0.80

    if not candidate or candidate["distance"] > MAX_DISTANCE:
        response = await general_tutor_response(
            message=user_msg,
            context_model=state.get("context_model"),
            context_route=_get_context_route(state),
        )
        return {"mode": "idle", "response": response.strip()}

    return {
        "mode": "awaiting_confirmation",
        "exercise_id": candidate["exercise_id"],
        "required_module": candidate["required_module"],
        "exercise_document": candidate["exercise_document"],
        "response": t("confirm_step_by_step", lang, goal=candidate["goal"]),
    }


async def awaiting_confirmation_node(state: TutorState):
    msg = (state.get("message") or "").strip()
    lang = state["lang"]

    if is_cancel(msg):
        await clear_active_exercise(state["session_id"])
        return {
            "mode": "idle",
            "exercise_id": None,
            "current_step": None,
            "response": t("exercise_cancelled", lang),
        }

    if is_yes(msg):
        return {"mode": "module_gate"}

    candidate = await find_best_exercise_candidate(msg, lang)
    if should_offer_switch(state.get("exercise_id"), candidate):
        return {
            "mode": "awaiting_exercise_switch",
            "pending_exercise_id": candidate["exercise_id"],
            "pending_required_module": candidate["required_module"],
            "pending_exercise_document": candidate["exercise_document"],
            "pending_goal": candidate["goal"],
            "pending_distance": candidate["distance"],
            "pending_user_msg": msg,
            "response": (
                f"It looks like you're asking for a different exercise: {candidate['goal']}.\n"
                "Do you want to switch? (switch / continue / cancel)"
                if lang == "en"
                else f"Parece que estás pidiendo otro ejercicio: {candidate['goal']}.\n"
                "¿Quieres cambiar? (cambiar / continuar / cancelar)"
            ),
        }

    # No matching exercise candidate and the user didn't confirm: abandon the
    # offer but keep the session so they can ask for another exercise.
    await clear_active_exercise(state["session_id"])
    return {
        "mode": "idle",
        "exercise_id": None,
        "current_step": None,
        "response": t("exercise_cancelled", lang),
    }


async def module_gate_node(state: TutorState):
    lang = state["lang"]
    current_model = normalize_required(state.get("context_model"))
    if current_model == "unknown":
        current_model = None
    if not current_model and isinstance(state.get("context"), dict):
        current_model = normalize_required(state["context"].get("model"))
    step_index = state.get("current_step") or 0

    step = get_step(state, step_index)

    if not step:
        return {"mode": "idle", "response": "Exercise not found."}

    required = normalize_required(
        step.get("validation_steps", {}).get("required_module")
    )

    if required and current_model != required:
        app_label = await normalize_model_name(
            llm=llm,
            model=required,
            lang=lang,
        ) or ("This screen" if lang == "en" else "Esta pantalla")

        return {
            "mode": "module_gate",
            "current_step": step_index,
            "required_module": required,
            "response": t("please_open_app", lang, app=app_label),
        }

    validation_steps = step.get("validation_steps") or {}
    return {
        "mode": "exercise_active",
        "current_step": step_index,
        "required_module": required,
        "allowed_models": validation_steps.get("allowed_models", []),
        "response": step.get("instruction"),
    }


async def exercise_active_node(state: TutorState):
    msg = (state.get("message") or "").strip()
    lang = state["lang"]

    if state.get("drift_detected"):
        required_label = await normalize_model_name(
            llm=llm, model=state.get("required_module"), lang=lang
        ) or (
            state.get("required_module")
            or ("the required app" if lang == "en" else "la app requerida")
        )

        # User said yes / go back / continue → give redirect instructions
        if is_yes(msg) or is_next(msg) or is_continue_current(msg):
            return {
                "mode": "exercise_active",
                "response": t("drift_redirect", lang, required_app=required_label),
            }

        # User said cancel → abort exercise
        if is_cancel(msg):
            await clear_active_exercise(state["session_id"])
            return {
                "mode": "idle",
                "exercise_id": None,
                "current_step": None,
                "response": t("exercise_cancelled", lang),
            }

        # the full check-in (monitor already notified or will notify)
        if msg and state.get("drift_notified"):
            current_label = await normalize_model_name(
                llm=llm, model=state.get("context_model"), lang=lang
            ) or (
                state.get("context_model")
                or ("This screen" if lang == "en" else "Esta pantalla")
            )
            return {
                "mode": "exercise_active",
                "response": t(
                    "module_drift_detected",
                    lang,
                    current_app=current_label,
                    required_app=required_label,
                ),
            }

        # Drift detected but check-in not yet sent (still within delay window):

    if is_cancel(msg):
        await clear_active_exercise(state["session_id"])
        return {
            "mode": "idle",
            "exercise_id": None,
            "current_step": None,
            "response": t("exercise_cancelled", lang),
        }

    if is_next(msg) or is_yes(msg):
        current_step_index = state.get("current_step", 0)
        current_step_def = get_step(state, current_step_index)
        has_ui_validation = bool((current_step_def or {}).get("validation_steps"))

        if has_ui_validation:
            return {
                "mode": "exercise_active",
                "response": t("please_perform_action", lang),
            }

        next_step = current_step_index + 1
        step = get_step(state, next_step)

        if not step:
            # Exercise finished: clear exercise state but keep the session so
            # the user can ask for another exercise without reconnecting.
            await clear_active_exercise(state["session_id"])
            return {
                "mode": "idle",
                "exercise_id": None,
                "current_step": None,
                "response": t("exercise_completed", lang),
            }

        validation_steps = step.get("validation_steps") or {}
        required_module = validation_steps.get("required_module")
        return {
            "mode": "exercise_active",
            "current_step": next_step,
            "required_module": normalize_required(required_module),
            "allowed_models": validation_steps.get("allowed_models", []),
            "response": step.get("instruction"),
        }

    # Typed value intent: student typed what they want to enter in the UI
    current_step_def = get_step(state, state.get("current_step", 0))
    expected_action = (current_step_def or {}).get("validation_steps") or {}

    if _is_value_intent(msg) and expected_action.get("label"):
        field_label = expected_action.get("label", "the field")
        return {
            "mode": "exercise_active",
            "response": t("enter_value_in_field", lang, value=msg, field=field_label),
        }

    # Switch offer
    candidate = await find_best_exercise_candidate(msg, lang)
    if should_offer_switch(state.get("exercise_id"), candidate):
        return {
            "mode": "awaiting_exercise_switch",
            "pending_exercise_id": candidate["exercise_id"],
            "pending_required_module": candidate["required_module"],
            "pending_exercise_document": candidate["exercise_document"],
            "pending_goal": candidate["goal"],
            "pending_distance": candidate["distance"],
            "pending_user_msg": msg,
            "response": (
                f"You're currently doing an exercise. I think you're asking for a different one: {candidate['goal']}.\n"
                "Do you want to switch? (switch / continue / cancel)"
                if lang == "en"
                else f"Estás haciendo un ejercicio. Creo que estás pidiendo otro: {candidate['goal']}.\n"
                "¿Quieres cambiar? (cambiar / continuar / cancelar)"
            ),
        }

    await redis_manager.update_session(
        state["session_id"],
        {
            "mode": "exercise_detour",
            "detour_question": msg,
        },
    )
    return {"mode": "exercise_detour", "detour_question": msg}


async def paused_exercise_node(state: TutorState):
    msg = (state.get("message") or "").strip()
    lang = state["lang"]

    if is_cancel(msg):
        await clear_active_exercise(state["session_id"])
        return {
            "mode": "idle",
            "exercise_id": None,
            "current_step": None,
            "response": t("exercise_cancelled", lang),
        }

    candidate = await find_best_exercise_candidate(msg, lang)
    if should_offer_switch(state.get("exercise_id"), candidate):
        return {
            "mode": "awaiting_exercise_switch",
            "pending_exercise_id": candidate["exercise_id"],
            "pending_required_module": candidate["required_module"],
            "pending_exercise_document": candidate["exercise_document"],
            "pending_goal": candidate["goal"],
            "pending_distance": candidate["distance"],
            "pending_user_msg": msg,
            "response": (
                f"You're in the middle of an exercise. I found another one: {candidate['goal']}.\n"
                "Do you want to switch? (switch / continue / cancel)"
                if lang == "en"
                else f"Estás en medio de un ejercicio. Encontré otro: {candidate['goal']}.\n"
                "¿Quieres cambiar? (cambiar / continuar / cancelar)"
            ),
        }

    if is_yes(msg) or is_next(msg):
        step_index = state.get("current_step") or 0
        step = get_step(state, step_index)

        if not step:
            # Step data missing: bail out cleanly without nuking the chat.
            await clear_active_exercise(state["session_id"])
            return {
                "mode": "idle",
                "exercise_id": None,
                "current_step": None,
                "response": "Exercise not found.",
            }

        validation_steps = step.get("validation_steps") or {}
        required = normalize_required(validation_steps.get("required_module"))
        current = normalize_required(state.get("context_model"))

        if required and current != required:
            return {
                "mode": "module_gate",
                "paused": True,
                "current_step": step_index,
                "required_module": required,
                "response": t("please_return_app", lang),
            }

        return {
            "mode": "exercise_active",
            "paused": False,
            "current_step": step_index,
            "required_module": required,
            "allowed_models": validation_steps.get("allowed_models", []),
            "response": step.get("instruction"),
        }

    return {
        "mode": "paused_exercise",
        "paused": True,
        "response": (
            "Exercise is paused. Say “continue” to resume or “cancel” to end it."
            if lang == "en"
            else "El ejercicio está en pausa. Di “continuar” para retomarlo o “cancelar” para terminarlo."
        ),
    }


async def exercise_detour_node(state: TutorState):
    question = state.get("detour_question") or ""
    current_step = state.get("current_step") or 0
    lang = state.get("lang") or "en"
    raw_doc = state.get("exercise_document")

    goal = ""
    step_text = ""
    validation_steps = {}
    current_label = await normalize_model_name(
        llm=llm,
        model=state.get("context_model") or state.get("required_module"),
        lang=lang,
    ) or ("This screen" if lang == "en" else "Esta pantalla")
    context_route = _get_context_route(state)

    if raw_doc:
        try:
            parsed = json.loads(raw_doc)
            raw_goal = parsed.get("goal")
            if isinstance(raw_goal, dict):
                goal = raw_goal.get(lang) or raw_goal.get("en") or ""
            elif isinstance(raw_goal, str):
                goal = raw_goal

            steps = parsed.get("steps", [])
            if 0 <= current_step < len(steps):
                current_step_def = steps[current_step]
                step_text = current_step_def.get("instruction", "")
                validation_steps = current_step_def.get("validation_steps") or {}
        except Exception as e:
            logger.error(f"[DETOUR_PARSE_ERROR] {e}")

    system_prompt = f"""
You are helping the user during an Odoo exercise.

Exercise goal:
{goal}

Current module:
{state.get("required_module")}

Current live screen:
{current_label}

Current frontend route/view:
{context_route or "Unknown"}

Current step:
{step_text}

The user asked:
"{question}"

If the question is related to this exercise or step, answer in that specific context.
If the user asks what they can do here or in this view, use the current live screen and frontend route/view context.
Do NOT give generic Odoo explanations if the question clearly refers to this step.
Do NOT reveal technical model identifiers.
Keep it concise and practical.

Answer the question clearly. Do NOT ask any follow-up questions.
"""

    messages = [
        SystemMessage(content=system_prompt.strip()),
        HumanMessage(content=question),
    ]

    response = await llm.ainvoke(messages)
    answer = response.content.strip()

    response_text = answer

    return {
        "mode": "exercise_active",
        "paused": False,
        "current_step": current_step,
        "required_module": normalize_required(
            validation_steps.get("required_module") or state.get("required_module")
        ),
        "allowed_models": validation_steps.get("allowed_models", []),
        "response": response_text,
    }


async def awaiting_resume_confirmation_node(state: TutorState):
    msg = (state.get("message") or "").strip()
    lang = state["lang"]

    if is_cancel(msg):
        # User aborted from the drift check-in. Clear exercise + drift state
        # but preserve the chat session.
        await clear_active_exercise(state["session_id"])
        return {
            "mode": "idle",
            "exercise_id": None,
            "current_step": None,
            "response": t("exercise_cancelled", lang),
        }

    candidate = await find_best_exercise_candidate(msg, lang)
    if should_offer_switch(state.get("exercise_id"), candidate):
        # User is asking for a different exercise. The pending drift becomes
        # irrelevant once they switch; clear it so no stale check-in fires.
        await drift_manager.clear_drift(state["session_id"])
        return {
            "mode": "awaiting_exercise_switch",
            "pending_exercise_id": candidate["exercise_id"],
            "pending_required_module": candidate["required_module"],
            "pending_exercise_document": candidate["exercise_document"],
            "pending_goal": candidate["goal"],
            "pending_distance": candidate["distance"],
            "pending_user_msg": msg,
            "response": (
                f"I found another exercise: {candidate['goal']}.\n"
                "Do you want to switch? (switch / continue / cancel)"
                if lang == "en"
                else f"Encontré otro ejercicio: {candidate['goal']}.\n"
                "¿Quieres cambiar? (cambiar / continuar / cancelar)"
            ),
        }

    if is_yes(msg) or is_next(msg):
        step_index = state.get("current_step") or 0
        step = get_step(state, step_index)

        if not step:
            return {"mode": "idle", "response": "Exercise step not found."}

        # User confirmed they want to resume. Drift is over; clear flags and
        # cancel any still-pending delayed check-in.
        await drift_manager.clear_drift(state["session_id"])

        validation_steps = step.get("validation_steps") or {}
        return {
            "mode": "exercise_active",
            "paused": False,
            "response": step.get("instruction"),
            "required_module": validation_steps.get("required_module"),
            "allowed_models": validation_steps.get("allowed_models", []),
            "step_id": step.get("step_id"),
        }

    if is_no_or_pause(msg):
        # User wants to pause. Drift is no longer pending; clear flags.
        await drift_manager.clear_drift(state["session_id"])
        return {
            "mode": "paused_exercise",
            "paused": True,
            "response": (
                "Okay, I’ll pause the exercise. Say “continue” when you want to resume."
                if lang == "en"
                else "Perfecto, pauso el ejercicio. Di “continuar” cuando quieras retomarlo."
            ),
        }

    # Unrecognized → re-prompt but route to END (session preserves mode for next message)
    return {
        "mode": "awaiting_resume_confirmation",
        "response": t("resume_confirmation_prompt", lang),
    }


async def awaiting_exercise_switch_node(state: TutorState):
    msg = (state.get("message") or "").strip()
    lang = state["lang"]

    if is_cancel(msg):
        await clear_active_exercise(state["session_id"])
        return {
            "mode": "idle",
            "exercise_id": None,
            "current_step": None,
            "response": t("exercise_cancelled", lang),
        }

    if is_switch(msg):
        if not state.get("pending_exercise_id"):
            # Defensive: pending_exercise_id was lost between turns. Clear
            # exercise state and let the user start over without losing chat.
            await clear_active_exercise(state["session_id"])
            return {
                "mode": "idle",
                "response": (
                    "Something went wrong. Please ask for the exercise again."
                    if lang == "en"
                    else "Algo salió mal. Por favor pide el ejercicio nuevamente."
                ),
            }

        return {
            "mode": "module_gate",
            "exercise_id": state.get("pending_exercise_id"),
            "required_module": state.get("pending_required_module"),
            "exercise_document": state.get("pending_exercise_document"),
            "current_step": 0,
            "paused": False,
            "pending_exercise_id": None,
            "pending_required_module": None,
            "pending_exercise_document": None,
            "pending_goal": None,
            "pending_distance": None,
            "pending_user_msg": None,
        }

    if is_continue_current(msg):
        return {
            "mode": "exercise_active",
            "pending_exercise_id": None,
            "pending_required_module": None,
            "pending_exercise_document": None,
            "pending_goal": None,
            "pending_distance": None,
            "pending_user_msg": None,
            "response": (
                "Okay—continuing the current exercise. If you want, say “switch” to start the other exercise."
                if lang == "en"
                else "Perfecto—seguimos con el ejercicio actual. Si quieres, di “cambiar” para iniciar el otro."
            ),
        }

    goal = state.get("pending_goal") or "that exercise"
    return {
        "mode": "awaiting_exercise_switch",
        "response": (
            f"You're in the middle of an exercise. I found another exercise about: {goal}.\n"
            "Do you want to switch? (switch / continue / cancel)"
            if lang == "en"
            else f"Estás en medio de un ejercicio. Encontré otro ejercicio sobre: {goal}.\n"
            "¿Quieres cambiar? (cambiar / continuar / cancelar)"
        ),
    }
