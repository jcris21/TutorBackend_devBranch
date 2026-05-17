"""
Drift Manager – encapsulates the drift state machine that decides when the
user has navigated away from the required Odoo module during an exercise
and triggers a delayed proactive check-in.

State machine (per session, persisted in Redis):

    exercise_active
     -> drift_detected
     -> drift_notified
     -> awaiting_resume_confirmation
     -> resume / pause / continue

Public API:

    drift_manager.handle_context_event(session_id, user_login, message) -> dict
        Decide whether the incoming context event is allowed, mark or clear
        drift, and return a ``context_ack`` payload for the WebSocket.

    drift_manager.mark_drift(session_id, current_model, required_module)
    drift_manager.clear_drift(session_id)
        Lower-level helpers that mutate the drift state directly.

WebSocket transport code should import the singleton ``drift_manager`` and
keep its own concerns (connection lifecycle, message routing) free of any
drift bookkeeping.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Optional

from ms_ai.app.learn_agent.i18n import t
from ms_ai.app.learn_agent.llm_services import normalize_model_name
from ms_ai.app.models import llm

from .redis_manager import redis_manager
from .session_manager import connection_manager as shared_connection_manager

# Modes during which a context change should be evaluated for drift.
DRIFT_ELIGIBLE_MODES: set[str] = {
    "exercise_active",
    "exercise_detour",
    "module_gate",
    "awaiting_resume_confirmation",
}

# Delay between detecting drift and sending the proactive check-in message.
DRIFT_NOTIFICATION_DELAY_SECONDS: int = 60


def _get_app_prefix(model: str) -> str:
    """Return the top-level app prefix from a dotted model name.

    Examples:
        'sale.order'          -> 'sale'
        'stock.picking.type'  -> 'stock'
        'res.partner'         -> 'res'
        'unknown'             -> 'unknown'
    """
    if not model or model == "unknown":
        return "unknown"
    return model.split(".")[0]


def _clean_route_label(value: object) -> str:
    if value is None:
        return ""

    text = str(value).strip()
    for marker in ("**", "*", "`", '"', "'"):
        text = text.replace(marker, "")
    text = text.strip(" .")

    if text.lower().startswith("the "):
        text = text[4:].strip()

    for suffix in (" module", " app", " menu", " view"):
        if text.lower().endswith(suffix):
            text = text[: -len(suffix)].strip()

    return text.title() if text.islower() else text


def _extract_route_hint_from_instruction(instruction: object) -> str:
    text = _clean_route_label(instruction)
    if not text:
        return ""

    lower = text.lower()
    match = re.search(
        r"\b(open|go to|navigate to|return to)\s+(.+)",
        lower,
    )
    if match:
        destination = text[match.start(2) :].strip()
        destination = destination.split(".", 1)[0]
        return _clean_route_label(destination)

    return ""


def _exercise_route_hint(session: dict) -> str:
    if session.get("mode") == "module_gate":
        return ""

    doc_raw = session.get("exercise_document")
    if not doc_raw:
        return ""

    try:
        doc = json.loads(doc_raw) if isinstance(doc_raw, str) else doc_raw
    except Exception:
        return ""

    steps = doc.get("steps", []) if isinstance(doc, dict) else []
    step_index = session.get("current_step", 0)
    if not isinstance(step_index, int):
        step_index = 0

    for index in range(min(step_index, len(steps) - 1), -1, -1):
        step = steps[index]
        if not isinstance(step, dict):
            continue

        route_hint = _extract_route_hint_from_instruction(step.get("instruction", ""))
        if route_hint:
            return route_hint

    return ""


def _route_hint_from_route(route: object) -> str:
    if not route or not isinstance(route, str):
        return ""

    if "#" not in route and "=" not in route:
        return _clean_route_label(route)

    try:
        fragment = route.split("#", 1)[1] if "#" in route else route
        params = {}
        for part in fragment.split("&"):
            if "=" in part:
                k, v = part.split("=", 1)
                params[k] = v
        return _clean_route_label(params.get("view") or params.get("view_type"))
    except Exception:
        return ""


def _format_required_route_phrase(
    *,
    required_label: str,
    route_hint: str,
) -> str:
    hint = _clean_route_label(route_hint)
    required = _clean_route_label(required_label)
    if not hint or not required:
        return ""

    hint_lower = hint.lower()
    required_lower = required.lower()
    if hint_lower == required_lower:
        return ""

    for separator in (" > ", " / ", " - ", ": "):
        prefix = f"{required}{separator}"
        if hint_lower.startswith(prefix.lower()):
            hint = hint[len(prefix) :].strip()
            break

    if not hint or hint.lower() == required_lower:
        return ""

    return f" > {hint}"


def is_context_allowed(
    current_model: str,
    required_module: str,
    session: dict,
) -> bool:
    """Check if the current Odoo model is acceptable for the active exercise."""
    if not current_model or current_model == "unknown":
        # FE failed to send a model. We allow it to avoid false-positive drift.
        return True

    if not required_module:
        return True

    if current_model == required_module:
        return True

    allowed_models = session.get("allowed_models") or []

    if current_model in allowed_models:
        return True

    required_module_prefix = _get_app_prefix(required_module)

    module_aliases = {
        "sale": {
            "sale.order",
            "sale.order.line",
            "res.partner",
            "product.template",
            "product.product",
        },
        "stock": {
            "stock.picking",
            "stock.move",
            "stock.move.line",
            "stock.quant",
            "stock.location",
            "stock.warehouse",
        },
        "purchase": {
            "purchase.order",
            "purchase.order.line",
            "res.partner",
            "product.template",
            "product.product",
        },
        "account": {
            "account.move",
            "account.move.line",
            "account.payment",
            "account.journal",
        },
    }

    return current_model in module_aliases.get(required_module_prefix, set())


class DriftManager:
    """Owns the drift state machine and proactive check-in scheduling."""

    def __init__(self):
        self._drift_tasks: dict[str, asyncio.Task] = {}
        self._connection_manager = shared_connection_manager

    # ------------------------------------------------------------------ #
    # High-level entry point
    # ------------------------------------------------------------------ #
    async def handle_context_event(
        self,
        session_id: str,
        user_login: Optional[str],
        message: dict,
    ) -> dict:
        """Process a ``context_update`` / ``live_context`` event.

        Returns the ``context_ack`` payload that the WebSocket layer should
        forward to the client.
        """

        session = await redis_manager.get_session(session_id) or {}

        context = message.get("context") or {}
        current_model = (
            message.get("context_model")
            or context.get("model")
            or context.get("active_model")
            or "unknown"
        )
        current_route = message.get("route") or context.get("route")

        mode = session.get("mode")
        required_module = session.get("required_module")

        stored_context = (
            session.get("context") if isinstance(session.get("context"), dict) else {}
        )
        context_payload = {**stored_context, "model": current_model}
        session_updates = {
            "context_model": current_model,
            "context": context_payload,
            "last_context_event_at": time.time(),
        }
        if current_route:
            context_payload["route"] = current_route
            session_updates["context_route"] = current_route

        await redis_manager.update_session(
            session_id,
            session_updates,
        )

        if mode == "awaiting_resume_confirmation":
            if is_context_allowed(
                current_model=current_model,
                required_module=required_module,
                session=session,
            ):
                await self.clear_drift(session_id)
                await redis_manager.update_session(
                    session_id,
                    {"mode": "exercise_active"},
                )
                return {
                    "type": "context_ack",
                    "status": "ok",
                    "mode": "exercise_active",
                    "drift_detected": False,
                    "drift_cleared": True,
                    "context_model": current_model,
                    "route": current_route,
                    "required_module": required_module,
                    "timestamp": time.time(),
                }
            return {
                "type": "context_ack",
                "status": "ignored",
                "reason": "awaiting_resume_confirmation",
                "mode": mode,
                "drift_detected": session.get("drift_detected", True),
                "context_model": current_model,
                "route": current_route,
                "required_module": required_module,
                "timestamp": time.time(),
            }

        if mode not in DRIFT_ELIGIBLE_MODES:
            return {
                "type": "context_ack",
                "status": "ignored",
                "reason": "mode_not_eligible",
                "mode": mode,
                "context_model": current_model,
                "route": current_route,
                "timestamp": time.time(),
            }

        if not required_module:
            return {
                "type": "context_ack",
                "status": "ignored",
                "reason": "missing_required_module",
                "mode": mode,
                "context_model": current_model,
                "route": current_route,
                "timestamp": time.time(),
            }

        was_drifting = session.get("drift_detected", False)
        if is_context_allowed(
            current_model=current_model,
            required_module=required_module,
            session=session,
        ):
            if current_route and mode != "module_gate":
                await redis_manager.update_session(
                    session_id,
                    {
                        "last_allowed_context_route": current_route,
                    },
                )
            await self.clear_drift(session_id)
            return {
                "type": "context_ack",
                "status": "ok",
                "mode": mode,
                "drift_detected": False,
                "drift_cleared": was_drifting,
                "context_model": current_model,
                "route": current_route,
                "required_module": required_module,
                "timestamp": time.time(),
            }

        await self.mark_drift(
            session_id=session_id,
            current_model=current_model,
            required_module=required_module,
        )

        return {
            "type": "context_ack",
            "status": "ok",
            "mode": mode,
            "drift_detected": True,
            "context_model": current_model,
            "route": current_route,
            "required_module": required_module,
            "timestamp": time.time(),
        }

    # ------------------------------------------------------------------ #
    # State mutations
    # ------------------------------------------------------------------ #
    async def mark_drift(
        self,
        session_id: str,
        current_model: str,
        required_module: str,
    ) -> None:
        """Mark a session as having drifted away from the required module."""
        session = await redis_manager.get_session(session_id) or {}

        if session.get("drift_detected"):
            await redis_manager.update_session(
                session_id,
                {
                    "context_model": current_model,
                    "required_module": required_module,
                },
            )
            return

        await redis_manager.update_session(
            session_id,
            {
                "drift_detected": True,
                "drift_notified": False,
                "drift_at": time.time(),
                "context_model": current_model,
                "required_module": required_module,
            },
        )

        await self.schedule_drift_check(session_id)

    async def clear_drift(self, session_id: str) -> None:
        """Reset drift flags for the session and cancel any pending check-in."""
        task = self._drift_tasks.pop(session_id, None)
        if task and not task.done():
            task.cancel()

        await redis_manager.update_session(
            session_id,
            {
                "drift_detected": False,
                "drift_notified": False,
                "drift_at": None,
            },
        )

    # ------------------------------------------------------------------ #
    # Delayed check-in scheduling
    # ------------------------------------------------------------------ #
    async def schedule_drift_check(self, session_id: str) -> None:
        """Schedule a delayed drift check-in if one is not already pending."""
        existing_task = self._drift_tasks.get(session_id)
        if existing_task and not existing_task.done():
            return

        self._drift_tasks[session_id] = asyncio.create_task(
            self.delayed_drift_check(session_id),
            name=f"drift_check:{session_id}",
        )

    async def delayed_drift_check(self, session_id: str) -> None:
        """Wait the configured delay, then send the check-in if still drifting."""
        try:
            await asyncio.sleep(DRIFT_NOTIFICATION_DELAY_SECONDS)

            session = await redis_manager.get_session(session_id) or {}

            if not session.get("drift_detected"):
                return
            if session.get("drift_notified"):
                return
            if session.get("mode") not in DRIFT_ELIGIBLE_MODES:
                return

            await self.send_drift_checkin(session_id, session)
        except asyncio.CancelledError:
            raise
        finally:
            self._drift_tasks.pop(session_id, None)

    async def send_drift_checkin(self, session_id: str, session: dict) -> None:
        """Send the proactive drift check-in push to the client."""
        try:
            lang = session.get("lang") or "en"
            required_module = session.get("required_module") or "the required app"
            current_model = session.get("context_model") or "unknown"

            # Human-friendly labels for apps/models
            required_label = (
                await normalize_model_name(llm=llm, model=required_module, lang=lang)
                or required_module
            )
            current_label = (
                await normalize_model_name(llm=llm, model=current_model, lang=lang)
                or current_model
            )

            # Figure out a short, user-facing route/view hint (if available).
            # Prefer the exercise's own route path. The live context route is
            # often the screen the user drifted to, so it must not be used as
            # the required destination.
            route_hint = _exercise_route_hint(session) or _route_hint_from_route(
                session.get("last_allowed_context_route")
            )

            # Build a short phrase that'll be interpolated into the template.
            required_route_phrase = _format_required_route_phrase(
                required_label=required_label,
                route_hint=route_hint,
            )

            response_text = t(
                "drift_checkin",
                lang,
                current_app=current_label,
                required_app=required_label,
                required_route_phrase=required_route_phrase,
            )

            await redis_manager.update_session(
                session_id,
                {
                    "drift_notified": True,
                    "mode": "awaiting_resume_confirmation",
                },
            )

            await self._connection_manager.send_message(
                session_id,
                {
                    "type": "tutor_push",
                    "response": response_text,
                    "is_drift_checkin": True,
                    "timestamp": time.time(),
                },
            )

            # Drift check-in notification sent
        except Exception:
            pass


# Global singleton used by the WebSocket transport layer.
drift_manager = DriftManager()
