from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import date, datetime
from decimal import Decimal
from typing import Any

logger = logging.getLogger(__name__)


def _database_url() -> str | None:
    return os.getenv("DATABASE_URL") or os.getenv("POSTGRES_DSN")


def _load_psycopg():
    try:
        import psycopg
        from psycopg.rows import dict_row
    except ImportError:
        return None, None
    return psycopg, dict_row


def _json_value(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return default
    return value


def _json_object(value: Any) -> dict[str, Any]:
    parsed = _json_value(value, {})
    return parsed if isinstance(parsed, dict) else {}


def _json_array(value: Any) -> list[Any]:
    parsed = _json_value(value, [])
    return parsed if isinstance(parsed, list) else []


def _json_default(value: Any) -> str:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return str(value)


def _public_exercise_id(row: dict[str, Any], requested_id: str) -> str:
    return (
        row.get("import_exercise_id")
        or row.get("exercise_code")
        or str(row.get("exercise_uuid") or requested_id)
    )


def _public_step_id(row: dict[str, Any]) -> str:
    return row.get("import_step_id") or row.get("step_code") or str(row["step_id"])


def _build_validation_steps(row: dict[str, Any]) -> dict[str, Any]:
    raw_validation = _json_object(row.get("raw_validation_json"))
    ui_constraints = _json_object(row.get("ui_event_constraints_json"))

    required_module = (
        row.get("validation_model")
        or raw_validation.get("required_module")
        or raw_validation.get("required_model")
    )

    sequence = _json_array(row.get("sequence_json"))
    if not sequence:
        sequence = _json_array(ui_constraints.get("sequence"))

    sequence_any = _json_array(row.get("sequence_any_json"))
    if not sequence_any:
        sequence_any = _json_array(ui_constraints.get("sequence_any"))

    validation_steps: dict[str, Any] = {}
    if required_module:
        validation_steps["required_module"] = required_module
    if sequence:
        validation_steps["sequence"] = sequence
    if sequence_any:
        validation_steps["sequence_any"] = sequence_any

    allowed_models = raw_validation.get("allowed_models") or ui_constraints.get(
        "allowed_models"
    )
    if allowed_models:
        validation_steps["allowed_models"] = allowed_models

    return validation_steps


def _assemble_document(
    *,
    requested_id: str,
    rows: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if not rows:
        return None

    first = rows[0]
    steps_by_id: dict[str, dict[str, Any]] = {}

    for row in rows:
        if not row.get("step_id"):
            continue

        step_key = str(row["step_id"])
        if step_key not in steps_by_id:
            step = {
                "step_order": row.get("step_order"),
                "instruction": row.get("instruction") or row.get("step_code") or "",
                "validation_steps": {},
                "hints": _json_array(row.get("hints_json")),
                "step_id": _public_step_id(row),
            }
            steps_by_id[step_key] = step

        validation_steps = _build_validation_steps(row)
        if validation_steps:
            steps_by_id[step_key]["validation_steps"] = validation_steps

    steps = sorted(
        steps_by_id.values(),
        key=lambda step: (
            step.get("step_order") if step.get("step_order") is not None else 0
        ),
    )

    document: dict[str, Any] = {
        "exercise_id": _public_exercise_id(first, requested_id),
        "module": first.get("module") or "",
        "goal": first.get("goal") or first.get("exercise_code") or "this exercise",
        "odoo_version": str(first.get("odoo_version") or ""),
        "steps": steps,
    }

    success_criteria = _json_array(first.get("success_criteria_json"))
    if success_criteria:
        document["success_criteria"] = success_criteria

    return document


def load_exercise_document_sync(
    exercise_id: str,
    *,
    lang: str = "en",
    dsn: str | None = None,
) -> dict[str, Any] | None:
    dsn = dsn or _database_url()
    if not dsn:
        logger.debug("Skipping exercise document lookup: DATABASE_URL is not set")
        return None

    psycopg, dict_row = _load_psycopg()
    if psycopg is None:
        logger.debug("Skipping exercise document lookup: psycopg is unavailable")
        return None

    query = """
        WITH matched_exercise AS (
            SELECT e.*
            FROM exercises e
            WHERE e.import_exercise_id = %(exercise_id)s
               OR e.id::text = %(exercise_id)s
               OR e.exercise_code = %(exercise_id)s
            ORDER BY
                CASE
                    WHEN e.import_exercise_id = %(exercise_id)s THEN 0
                    WHEN e.id::text = %(exercise_id)s THEN 1
                    WHEN e.exercise_code = %(exercise_id)s THEN 2
                    ELSE 3
                END
            LIMIT 1
        )
        SELECT
            e.id AS exercise_uuid,
            e.exercise_code,
            e.import_exercise_id,
            e.module,
            e.odoo_version,
            et.goal,
            et.success_criteria_json,
            s.id AS step_id,
            s.step_order,
            s.step_code,
            s.import_step_id,
            st.instruction,
            st.hints_json,
            v.model AS validation_model,
            v.ui_event_constraints_json,
            v.sequence_json,
            v.sequence_any_json,
            v.raw_validation_json
        FROM matched_exercise e
        LEFT JOIN LATERAL (
            SELECT goal, success_criteria_json
            FROM exercise_translations
            WHERE exercise_id = e.id
              AND lang IN (%(lang)s, 'en')
            ORDER BY
                CASE
                    WHEN lang = %(lang)s THEN 0
                    WHEN lang = 'en' THEN 1
                    ELSE 2
                END
            LIMIT 1
        ) et ON TRUE
        LEFT JOIN exercise_steps s
          ON s.exercise_id = e.id
        LEFT JOIN LATERAL (
            SELECT instruction, hints_json
            FROM exercise_step_translations
            WHERE step_id = s.id
              AND lang IN (%(lang)s, 'en')
            ORDER BY
                CASE
                    WHEN lang = %(lang)s THEN 0
                    WHEN lang = 'en' THEN 1
                    ELSE 2
                END
            LIMIT 1
        ) st ON TRUE
        LEFT JOIN step_validations v
          ON v.step_id = s.id
        ORDER BY s.step_order ASC NULLS LAST
    """

    try:
        logger.debug(
            "Loading exercise document from Postgres: exercise_id=%s lang=%s",
            exercise_id,
            lang,
        )
        with psycopg.connect(dsn, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                cur.execute(query, {"exercise_id": exercise_id, "lang": lang or "en"})
                rows = cur.fetchall()
    except Exception as exc:
        logger.debug("Could not load exercise document from Postgres: %s", exc)
        return None

    logger.debug(
        "Postgres exercise lookup returned %s row(s): exercise_id=%s lang=%s",
        len(rows),
        exercise_id,
        lang,
    )
    document = _assemble_document(requested_id=exercise_id, rows=list(rows))
    if not document:
        logger.debug("No exercise document assembled: exercise_id=%s", exercise_id)
        return None

    logger.debug(
        "Assembled exercise document: exercise_id=%s steps=%s",
        document.get("exercise_id"),
        len(document.get("steps") or []),
    )
    return document


async def load_exercise_document(
    exercise_id: str,
    *,
    lang: str = "en",
) -> dict[str, Any] | None:
    return await asyncio.to_thread(
        load_exercise_document_sync,
        exercise_id,
        lang=lang,
    )


def dumps_exercise_document(document: dict[str, Any]) -> str:
    return json.dumps(document, default=_json_default)


def get_step_from_document(
    document: dict[str, Any], step_index: int
) -> dict[str, Any] | None:
    steps = document.get("steps", [])
    if not isinstance(steps, list) or step_index < 0 or step_index >= len(steps):
        return None
    step = steps[step_index]
    return step if isinstance(step, dict) else None
