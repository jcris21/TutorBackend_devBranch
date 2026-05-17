from langgraph.graph import END, StateGraph

from ..models import TutorState
from .graph_nodes import (
    awaiting_confirmation_node,
    awaiting_exercise_switch_node,
    awaiting_resume_confirmation_node,
    exercise_active_node,
    exercise_detour_node,
    idle_node,
    load_session,
    module_gate_node,
    paused_exercise_node,
)

graph = StateGraph(TutorState)

graph.add_node("load_session", load_session)
graph.add_node("idle", idle_node)
graph.add_node("awaiting_confirmation", awaiting_confirmation_node)
graph.add_node("module_gate", module_gate_node)
graph.add_node("exercise_active", exercise_active_node)
graph.add_node("paused_exercise", paused_exercise_node)
graph.add_node("exercise_detour", exercise_detour_node)
graph.add_node("awaiting_resume_confirmation", awaiting_resume_confirmation_node)
graph.add_node("awaiting_exercise_switch", awaiting_exercise_switch_node)

graph.set_entry_point("load_session")


def _route(state):
    return state.get("mode", "idle")


graph.add_conditional_edges(
    "load_session",
    _route,
    {
        "idle": "idle",
        "awaiting_confirmation": "awaiting_confirmation",
        "module_gate": "module_gate",
        "exercise_active": "exercise_active",
        "paused_exercise": "paused_exercise",
        "exercise_detour": "exercise_detour",
        "awaiting_resume_confirmation": "awaiting_resume_confirmation",
        "awaiting_exercise_switch": "awaiting_exercise_switch",
    },
)

graph.add_edge("idle", END)
graph.add_edge("exercise_detour", END)
graph.add_edge("awaiting_exercise_switch", END)

graph.add_conditional_edges(
    "awaiting_confirmation",
    _route,
    {
        "module_gate": "module_gate",
        "idle": "idle",
        "awaiting_exercise_switch": "awaiting_exercise_switch",
    },
)

graph.add_conditional_edges(
    "awaiting_resume_confirmation",
    _route,
    {
        "exercise_active": "exercise_active",
        "paused_exercise": "paused_exercise",
        # Self-loop removed: unrecognized input routes to END so the graph
        # terminates; the session retains mode="awaiting_resume_confirmation"
        # and the next process_chat() call re-enters this node correctly.
        "awaiting_resume_confirmation": END,
        "awaiting_exercise_switch": "awaiting_exercise_switch",
        "idle": "idle",
    },
)

graph.add_conditional_edges(
    "module_gate",
    _route,
    {
        "module_gate": END,
        "exercise_active": END,
        "idle": "idle",
    },
)

graph.add_conditional_edges(
    "paused_exercise",
    _route,
    {
        "idle": "idle",
        "exercise_active": "exercise_active",
        # module_gate reached when user resumes but is in the wrong module
        "module_gate": "module_gate",
        # awaiting_exercise_switch reached when user picks a different exercise while paused
        "awaiting_exercise_switch": "awaiting_exercise_switch",
        # unrecognized input: terminate graph; session retains mode="paused_exercise"
        "paused_exercise": END,
    },
)

graph.add_conditional_edges(
    "exercise_active",
    _route,
    {
        "exercise_active": END,
        "exercise_detour": "exercise_detour",
        "paused_exercise": END,
        "awaiting_exercise_switch": "awaiting_exercise_switch",
        "idle": END,
    },
)

tutor_graph = graph.compile()
