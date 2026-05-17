import asyncio
import json
import logging
import time
from typing import Optional
from uuid import uuid4

from fastapi import WebSocket

from ms_ai.app.reinforce_agent.ui_event_processor import process_ui_event

from .drift_manager import drift_manager
from .exercise_manager import clear_active_exercise, get_exercise, get_step
from .fedback_agent.user_interactions import user_interaction_manager
from .hint_manager import hint_manager
from .learn_agent.chat_service import process_chat
from .learn_agent.i18n import t
from .redis_manager import redis_manager
from .session_manager import connection_manager as shared_connection_manager

logger = logging.getLogger(__name__)


class WebSocketHandler:
    """Handles WebSocket message processing and routing"""

    def __init__(self):
        self.connection_manager = shared_connection_manager

    async def initialize(self):
        """Ensure Redis is connected"""
        if not redis_manager.client:
            await redis_manager.connect()

    async def handle_connection(
        self,
        websocket: WebSocket,
        session_id: Optional[str] = None,
        user_login: Optional[str] = None,
        db: Optional[str] = None,
    ):
        """
        Handles new WebSocket connection.

        Args:
            websocket: WebSocket connection object
            session_id: Optional session ID (generated if not provided)
            user_login: Odoo username (IMPORTANT for user segmentation)
            db: Database name
        """
        await self.initialize()
        session_id = await self.connection_manager.connect(websocket, session_id)

        try:
            # Preserve any existing session state on reconnect, and mark
            # truly new sessions as first-time sessions.
            existing_session = await redis_manager.get_session(session_id)
            session_updates = {
                "user_login": user_login,
                "db": db,
                "connected_at": time.time(),
            }
            if existing_session is None:
                session_updates["is_first_session"] = True

            await redis_manager.update_session(session_id, session_updates)

            # Send connection confirmation
            await websocket.send_json(
                {
                    "type": "connection_established",
                    "session_id": session_id,
                    "user_login": user_login,
                    "timestamp": time.time(),
                }
            )

            # Send welcome automatically on new WebSocket connect.
            try:
                chat_response = await process_chat(
                    session_id=session_id,
                    message="",
                    context_model="unknown",
                )

                await websocket.send_json(
                    {
                        "type": "tutor_push",
                        "response": chat_response.response,
                        "exercise_id": chat_response.exercise_id,
                        "current_step": chat_response.current_step,
                        "interaction_id": None,
                        "timestamp": time.time(),
                        "is_welcome": True,
                    }
                )
                if chat_response.exercise_id:
                    await hint_manager.on_step_entered(session_id)
                logger.info(f"Sent welcome push for session={session_id}")
            except Exception as e:
                logger.error(
                    f"Failed to send initial welcome for session={session_id}: {e}",
                    exc_info=True,
                )

            # Message processing loop
            while True:
                raw = None
                try:
                    raw = await websocket.receive_text()

                    if not raw or raw.strip() == "":
                        continue

                    try:
                        message = json.loads(raw)
                    except json.JSONDecodeError:
                        await websocket.send_json(
                            {
                                "type": "error",
                                "message": "Invalid JSON format",
                                "timestamp": time.time(),
                            }
                        )
                        continue

                    msg_type = message.get("type")

                    #  Log structured payload after parsing
                    if msg_type in ("context_update", "live_context"):
                        logger.info(
                            f"[CTX RAW] session={session_id} "
                            f"context_model={message.get('context_model')} | "
                            f"context.model={message.get('context', {}).get('model')} | "
                            f"route={message.get('route') or message.get('context', {}).get('route')} | "
                            f"full_keys={list(message.keys())}"
                        )
                    else:
                        logger.info(
                            f"[WS IN] session={session_id} type={msg_type} keys={list(message.keys())}"
                        )

                    response = None

                    if msg_type == "chat":
                        response = await self.handle_chat_message(
                            session_id, user_login, message
                        )

                    elif msg_type == "feedback_event":
                        response = await self.handle_feedback_event(
                            session_id, user_login, message
                        )

                    elif msg_type == "ui_event":
                        response = await self.handle_ui_event(
                            session_id, user_login, message
                        )

                    elif msg_type in ("context_update", "live_context"):
                        response = await self.handle_context_event(
                            session_id, user_login, message
                        )

                    else:
                        response = {
                            "type": "error",
                            "message": "Unknown message type",
                            "timestamp": time.time(),
                        }

                    if isinstance(response, list):
                        for item in response:
                            if item is not None:
                                await websocket.send_json(item)
                    elif response is not None:
                        await websocket.send_json(response)

                except json.JSONDecodeError:
                    try:
                        await websocket.send_json(
                            {
                                "type": "error",
                                "message": "Invalid JSON format",
                                "timestamp": time.time(),
                            }
                        )
                    except Exception as e:
                        logger.error(f"Failed to send error response: {e}")

                except Exception as e:
                    logger.error(
                        f"Unexpected error in message loop: {str(e)}", exc_info=True
                    )
                    try:
                        await websocket.send_json(
                            {
                                "type": "error",
                                "message": "Server error processing message",
                                "timestamp": time.time(),
                            }
                        )
                    except Exception:
                        break

        except Exception as e:
            logger.error(f"WebSocket error: {str(e)}")
        finally:
            await hint_manager.cancel(session_id)
            await self.connection_manager.disconnect(session_id)

    async def handle_chat_message(
        self, session_id: str, user_login: str, message: dict
    ) -> dict:
        """
        Handle chat message and generate response using chat_service.
        Supports:
        - Regular chat messages
        - Empty messages (triggers welcome/welcome_back via tutor_push)
        """
        try:
            message_text = message.get("message", "")
            context = message.get("context", {})
            context_model = (
                message.get("context_model")
                or message.get("model")
                or message.get("context", {}).get("model")
                or "unknown"
            )
            context_route = message.get("route") or context.get("route")
            exercise_action = message.get("exercise_action")

            # ---------------------------------------------------------------- #
            # Explicit FE-driven exercise actions short-circuit the graph.
            # The FE sends e.g. ``{"exercise_action": "cancel", ...}`` when the
            # user clicks a Cancel button. We must NOT route this through
            # ``process_chat`` because the natural-language meaning of the
            # accompanying ``message`` (e.g. "No") depends on the current mode
            # and would be misinterpreted. Instead we wipe exercise state and
            # respond directly.
            # ---------------------------------------------------------------- #
            if exercise_action == "cancel":
                logger.info(
                    f"Explicit exercise cancel from {user_login}: "
                    f"exercise_id={message.get('exercise_id') or context.get('exercise_id')}"
                )

                session = await redis_manager.get_session(session_id) or {}
                lang = session.get("lang") or "en"

                await hint_manager.cancel(session_id)
                await clear_active_exercise(session_id)

                interaction_id = None
                try:
                    interaction_id = user_interaction_manager.save_user_interaction(
                        user_login=user_login,
                        session_id=session_id,
                        interaction_type="chat",
                        event_data={
                            "context": context,
                            "exercise_action": "cancel",
                            "exercise_id": (
                                message.get("exercise_id") or context.get("exercise_id")
                            ),
                        },
                        message_text=message_text or "[exercise_cancel]",
                    )
                except Exception as e:
                    logger.error(f"Failed to save exercise cancel interaction: {e}")

                return {
                    "type": "chat_response_complete",
                    "response": t("exercise_cancelled", lang),
                    "exercise_id": None,
                    "current_step": None,
                    "fallback": False,
                    "interaction_id": interaction_id,
                    "timestamp": time.time(),
                    "status": "complete",
                    "exercise_cancelled": True,
                }

            # Validate empty message (must come AFTER the exercise_action check
            # so the FE can send ``{"exercise_action": "cancel", "message": ""}``).
            if not message_text or not message_text.strip():
                return {
                    "type": "error",
                    "message": "Message cannot be empty",
                    "timestamp": time.time(),
                }

            logger.info(f"Chat message from {user_login}: {message_text[:50]}...")

            # Natural-language drift resume/pause/cancel answers are handled by
            # awaiting_resume_confirmation_node inside the tutor graph;
            # we no longer intercept chat messages here.

            # Process chat using chat_service (works with empty or non-empty messages)
            chat_response = await process_chat(
                session_id=session_id,
                message=message_text,
                context_model=context_model,
                context_route=context_route,
            )

            # Generate interaction_id (even for welcome messages)
            interaction_id = None
            try:
                interaction_id = user_interaction_manager.save_user_interaction(
                    user_login=user_login,
                    session_id=session_id,
                    interaction_type="chat",
                    event_data={"context": context},
                    message_text=(
                        message_text if message_text.strip() else "[welcome_trigger]"
                    ),
                )
            except Exception as e:
                logger.error(f"Failed to save interaction: {e}")

            # Detect if response is welcome/welcome_back message
            is_welcome_message = chat_response.response and (
                "Odoo Tutor" in chat_response.response
                or "Welcome back" in chat_response.response
                or "Hola" in chat_response.response
                or "Bienvenido" in chat_response.response
            )

            # Use tutor_push type for welcome messages, chat_response_complete for others
            if is_welcome_message:
                response = {
                    "type": "tutor_push",
                    "response": chat_response.response,
                    "exercise_id": chat_response.exercise_id,
                    "current_step": chat_response.current_step,
                    "interaction_id": interaction_id,
                    "timestamp": time.time(),
                    "is_welcome": True,
                }
                if chat_response.exercise_id:
                    await hint_manager.on_step_entered(session_id)
                logger.info(
                    f"Welcome message prepared via tutor_push: interaction_id={interaction_id}"
                )
            else:
                response = {
                    "type": "chat_response_complete",
                    "response": chat_response.response,
                    "exercise_id": chat_response.exercise_id,
                    "current_step": chat_response.current_step,
                    "fallback": chat_response.fallback,
                    "interaction_id": interaction_id,
                    "timestamp": time.time(),
                    "status": chat_response.status or "complete",
                }
                logger.info(
                    f"Chat response prepared: exercise_id={chat_response.exercise_id}, current_step={chat_response.current_step}"
                )

            return response

        except Exception as e:
            logger.error(f"Error handling chat message: {e}", exc_info=True)
            return {
                "type": "error",
                "message": f"Error processing chat: {str(e)}",
                "timestamp": time.time(),
            }

    async def _process_chat_in_background(
        self,
        session_id: str,
        user_message: str,
        interaction_id: str,
        message: dict,
    ):
        """Process the chat in background and send result when ready"""
        try:
            # Extract context model properly
            context_model = (
                message.get("context_model")
                or message.get("model")
                or message.get("context", {}).get("model")
                or "unknown"
            )
            context = message.get("context", {})
            context_route = message.get("route") or context.get("route")

            response = await process_chat(
                session_id=session_id,
                message=user_message,
                context_model=context_model,
                context_route=context_route,
            )

            await self.connection_manager.send_message(
                session_id,
                {
                    "type": "chat_response_complete",
                    "response": response.response,
                    "exercise_id": response.exercise_id,
                    "fallback": response.fallback,
                    "interaction_id": interaction_id,
                    "timestamp": time.time(),
                    "status": "complete",
                },
            )

            logger.info(
                f"Chat processing completed: session={session_id}, interaction_id={interaction_id}"
            )

        except Exception as e:
            logger.error(f"Error in background chat processing: {str(e)}")
            await self.connection_manager.send_message(
                session_id,
                {
                    "type": "error",
                    "message": "Failed to process chat message",
                    "interaction_id": interaction_id,
                    "timestamp": time.time(),
                },
            )

    async def handle_feedback_event(
        self, session_id: str, user_login: str, message: dict
    ) -> dict:
        """
        Process feedback events from users.
        Always generates interaction_id.
        interaction_type must be "feedback_event".
        Finds and prepares the instruction for modification.
        """
        try:
            event_name = message.get("event_name")
            event_data = message.get("event_data", {})
            message_text = event_data.get("message_body_text", "")

            # 1. Get current exercise and step from session
            session = await redis_manager.get_session(session_id) or {}
            exercise_id = session.get("exercise_id")
            current_step = session.get("current_step", 0)

            logger.info(
                f"Feedback Event - Exercise: {exercise_id}, Step: {current_step}, Type: {event_name}"
            )

            #  Save feedback to ChromaDB
            interaction_id = None
            try:
                interaction_id = user_interaction_manager.save_user_interaction(
                    user_login=user_login,
                    session_id=session_id,
                    interaction_type="feedback_event",
                    event_data=message,
                    message_text=message_text,
                )
                logger.info(
                    f"Feedback interaction saved: user={user_login}, id={interaction_id}"
                )
            except Exception as e:
                logger.error(f"Failed to save feedback interaction: {e}")
                return {
                    "type": "error",
                    "message": "Failed to save feedback",
                    "error": str(e),
                    "timestamp": time.time(),
                }

            if not interaction_id:
                logger.error("interaction_id was not generated for feedback event")
                return {
                    "type": "error",
                    "message": "Failed to generate interaction ID",
                    "timestamp": time.time(),
                }

            # Store in Redis
            await redis_manager.push_message(
                session_id,
                {
                    "type": "feedback_event",
                    "event_name": event_name,
                    "timestamp": time.time(),
                    "interaction_id": interaction_id,
                },
            )

            # Find the instruction that needs modification
            instruction_context = None
            instruction_found = False

            if (
                exercise_id
                and current_step > 0
                and event_name
                in [
                    "ai_feedback_unclear",
                    "ai_feedback_technical_issue",
                ]
            ):
                logger.info(
                    f"Searching for instruction: exercise={exercise_id}, step={current_step}"
                )

                try:
                    step = get_exercise(exercise_id)

                    if step:
                        step_id = step.step_id
                        logger.info(f"Found step_id: {step_id}")

                        # Get instruction context using instruction_service
                        from .fedback_agent.instruction_service import (
                            instruction_service,
                        )

                        instruction_context = (
                            instruction_service.get_instruction_context(
                                exercise_id=exercise_id,
                                step_id=step_id,
                            )
                        )

                        if instruction_context:
                            instruction_found = True
                            logger.info(
                                f"Found instruction for feedback: step={step_id}, "
                                f"event={event_name}"
                            )

                            # Send to background processing for AI modification
                            asyncio.create_task(
                                self._process_feedback_modification(
                                    session_id=session_id,
                                    exercise_id=exercise_id,
                                    interaction_id=interaction_id,
                                    event_name=event_name,
                                    feedback_text=message_text,
                                    instruction_context=instruction_context,
                                )
                            )

                except Exception as e:
                    logger.error(f"Error finding instruction: {e}", exc_info=True)

            return {
                "type": "feedback_acknowledged",
                "event_name": event_name,
                "interaction_id": interaction_id,
                "instruction_found": instruction_found,
                "timestamp": time.time(),
            }

        except Exception as e:
            logger.error(f"Error processing feedback: {str(e)}", exc_info=True)
            return {
                "type": "error",
                "message": "Failed to save feedback",
                "timestamp": time.time(),
            }

    async def _process_feedback_modification(
        self,
        session_id: str,
        exercise_id: str,
        interaction_id: str,
        event_name: str,
        feedback_text: str,
        instruction_context: dict,
    ):
        """
        Background processing: Find instruction and prepare for modification
        (Actual modification will be done in next phase)
        """
        try:
            current_step_info = instruction_context.get("current_step", {})

            logger.info(
                f"Processing feedback modification:\n"
                f"  Exercise: {exercise_id}\n"
                f"  Step ID: {current_step_info.get('step_id')}\n"
                f"  Feedback Type: {event_name}\n"
                f"  Comment: {feedback_text}"
            )

            # Send response to client indicating instruction was found
            await self.connection_manager.send_message(
                session_id,
                {
                    "type": "instruction_modification_initiated",
                    "interaction_id": interaction_id,
                    "step_id": current_step_info.get("step_id"),
                    "status": "processing",
                    "message": f"Processing {event_name}. Your feedback will be used to improve this instruction.",
                    "timestamp": time.time(),
                },
            )

            logger.info(
                f"Feedback modification pipeline initiated: interaction_id={interaction_id}"
            )

        except Exception as e:
            logger.error(
                f"Error in feedback modification pipeline: {str(e)}", exc_info=True
            )
            await self.connection_manager.send_message(
                session_id,
                {
                    "type": "error",
                    "message": "Failed to process instruction modification",
                    "interaction_id": interaction_id,
                    "timestamp": time.time(),
                },
            )

    async def handle_ui_event(
        self, session_id: str, user_login: str, message: dict
    ) -> dict:
        try:
            event_name = message.get("event_name")
            raw_event = message.get("event_data", {})

            def normalize_value(value):
                if value is None:
                    return None
                try:
                    num = float(value)
                    if num.is_integer():
                        return str(int(num))
                    return str(num)
                except Exception:
                    return str(value)

            normalized_event = {
                "type": raw_event.get("type"),
                "label": raw_event.get("label"),
                "field": raw_event.get("field"),
                "value": normalize_value(raw_event.get("value")),
                "meta": raw_event.get("meta"),
                "event_name": event_name,
            }

            interaction_id = None
            try:
                interaction_id = user_interaction_manager.save_user_interaction(
                    user_login=user_login,
                    session_id=session_id,
                    interaction_type="ui_event",
                    event_data=message,
                )
                logger.info(
                    f"UI event interaction saved: user={user_login}, id={interaction_id}, type=ui_event"
                )
            except Exception as e:
                logger.error(f"Failed to save UI event interaction: {e}")
                return {
                    "type": "error",
                    "message": "Failed to save UI event",
                    "error": str(e),
                    "timestamp": time.time(),
                }

            if not interaction_id:
                # Do not block tutor flow if interaction persistence fails.
                interaction_id = str(uuid4())
                logger.warning(
                    "UI event interaction ID missing after save; using fallback ID",
                    extra={"session_id": session_id, "user_login": user_login},
                )

            await redis_manager.push_message(
                session_id,
                {
                    "type": "ui_event",
                    "event_name": event_name,
                    "event_data": normalized_event,
                    "timestamp": time.time(),
                    "interaction_id": interaction_id,
                },
            )

            ui_result = await process_ui_event(
                session_id=session_id,
                event=normalized_event,
            )

            if ui_result and ui_result.get("response"):
                await hint_manager.on_step_entered(session_id)
                return {
                    "type": "tutor_push",
                    "response": ui_result["response"],
                    "exercise_id": ui_result.get("exercise_id"),
                    "current_step": ui_result.get("current_step"),
                    "interaction_id": interaction_id,
                    "timestamp": time.time(),
                }

            return {
                "type": "ui_event_acknowledged",
                "event_name": event_name,
                "interaction_id": interaction_id,
                "timestamp": time.time(),
            }

        except Exception as e:
            logger.error(f"Error processing UI event: {str(e)}", exc_info=True)
            return {
                "type": "error",
                "message": "Failed to process UI event",
                "timestamp": time.time(),
            }

    async def handle_context_event(
        self, session_id: str, user_login: str, message: dict
    ) -> Optional[dict]:
        """Handle context changes and advance module-gated exercises."""
        ack = await drift_manager.handle_context_event(
            session_id=session_id,
            user_login=user_login,
            message=message,
        )

        if (
            ack
            and ack.get("type") == "context_ack"
            and ack.get("status") == "ok"
            and ack.get("drift_detected") is False
        ):
            session = await redis_manager.get_session(session_id) or {}
            current_model = ack.get("context_model")

            # module_gate -> advance via tutor graph
            if session.get("mode") == "module_gate" and current_model not in (
                None,
                "",
                "unknown",
            ):
                chat_response = await process_chat(
                    session_id=session_id,
                    message="",
                    context_model=current_model,
                    context_route=ack.get("route") or session.get("context_route"),
                )

                if chat_response.response:
                    await hint_manager.on_step_entered(session_id)
                    return [
                        ack,
                        {
                            "type": "tutor_push",
                            "response": chat_response.response,
                            "exercise_id": chat_response.exercise_id,
                            "current_step": chat_response.current_step,
                            "interaction_id": None,
                            "timestamp": time.time(),
                        },
                    ]

                return ack

            # Drift just cleared -> push the current step instruction
            if ack.get("drift_cleared") and session.get("exercise_document"):
                step = get_step(session, session.get("current_step", 0))
                if step and step.get("instruction"):
                    await hint_manager.on_step_progress(session_id)
                    return [
                        ack,
                        {
                            "type": "tutor_push",
                            "response": step["instruction"],
                            "exercise_id": session.get("exercise_id"),
                            "current_step": session.get("current_step"),
                            "interaction_id": None,
                            "timestamp": time.time(),
                        },
                    ]

        return ack


# Global instances
websocket_handler = WebSocketHandler()
