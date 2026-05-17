import logging
from typing import Optional

from ..exercise_repository import dumps_exercise_document, load_exercise_document
from ..vectordb import get_chroma_collection
from .embeddings import embed_text

logger = logging.getLogger(__name__)

_SWITCH_DISTANCE = 0.65


async def find_best_exercise_candidate(user_msg: str, lang: str) -> Optional[dict]:
    if not user_msg.strip():
        return None

    collection = get_chroma_collection("exercises_structured")
    user_embedding = await embed_text(user_msg)

    results = collection.query(
        query_embeddings=[user_embedding],
        n_results=3,
        include=["metadatas", "distances"],
    )

    ids = results.get("ids", [[]])[0]
    metadatas = results.get("metadatas", [[]])[0]
    distances = results.get("distances", [[]])[0]

    if not ids or not distances:
        return None

    ranked_indices = sorted(range(len(distances)), key=lambda i: distances[i])

    best_id = None
    best_meta = {}
    best_dist = None
    document = None

    for index in ranked_indices:
        if index >= len(ids):
            continue

        candidate_id = ids[index]
        candidate_meta = metadatas[index] if index < len(metadatas) else {}
        candidate_meta = candidate_meta or {}
        lookup_ids = [
            candidate_meta.get("exercise_id"),
            candidate_meta.get("import_exercise_id"),
            candidate_id,
        ]
        logger.debug(
            "Resolving Chroma exercise candidate through Postgres: chroma_id=%s lookup_ids=%s distance=%s metadata_keys=%s",
            candidate_id,
            [lookup_id for lookup_id in lookup_ids if lookup_id],
            distances[index],
            sorted(candidate_meta.keys()),
        )

        candidate_document = None
        for lookup_id in dict.fromkeys(
            lookup_id for lookup_id in lookup_ids if lookup_id
        ):
            candidate_document = await load_exercise_document(lookup_id, lang=lang)
            if candidate_document:
                break

        if candidate_document:
            best_id = candidate_id
            best_meta = candidate_meta
            best_dist = distances[index]
            document = candidate_document
            logger.debug(
                "Selected Postgres-backed exercise candidate: chroma_id=%s exercise_id=%s distance=%s",
                best_id,
                document.get("exercise_id"),
                best_dist,
            )
            break

        logger.info(
            "Chroma matched exercise %s, but Postgres document was missing",
            candidate_id,
        )

    if not document or best_id is None or best_dist is None:
        return None

    raw_goal = document.get("goal") or best_meta.get("goal")
    if isinstance(raw_goal, dict):
        goal = raw_goal.get(lang) or raw_goal.get("en") or "this exercise"
    elif isinstance(raw_goal, str):
        goal = raw_goal
    else:
        goal = "this exercise"

    first_step = (document.get("steps") or [{}])[0] or {}
    validation_steps = first_step.get("validation_steps") or {}
    required_module = validation_steps.get("required_module")

    return {
        "exercise_id": document.get("exercise_id") or best_id,
        "distance": float(best_dist),
        "required_module": required_module,
        "exercise_document": dumps_exercise_document(document),
        "goal": goal,
    }


def should_offer_switch(
    current_exercise_id: Optional[str], candidate: Optional[dict]
) -> bool:
    if not candidate:
        return False
    if not candidate.get("exercise_id"):
        return False
    if current_exercise_id and candidate["exercise_id"] == current_exercise_id:
        return False
    return candidate["distance"] <= _SWITCH_DISTANCE
