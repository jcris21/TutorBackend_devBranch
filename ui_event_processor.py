from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import uuid
from typing import Optional

logger = logging.getLogger(__name__)


def _database_url() -> str | None:
    return os.getenv("DATABASE_URL") or os.getenv("POSTGRES_DSN")


def build_context_hash(
    *,
    odoo_version: str,
    module_code: Optional[str] = None,
    technical_model: Optional[str] = None,
) -> str:
    use_module = not technical_model
    parts = [
        f"v={str(odoo_version or '').strip().lower()}",
        f"module={str(module_code or '').strip().lower() if use_module else ''}",
        f"model={str(technical_model or '').strip().lower()}",
    ]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def infer_context_type(
    *,
    technical_model: Optional[str] = None,
) -> str:
    if technical_model:
        return "model"
    return "module"


def _load_psycopg():
    try:
        import psycopg
        from psycopg.rows import dict_row
    except ImportError:
        return None, None
    return psycopg, dict_row


def _lookup_label_sync(
    *,
    dsn: str,
    context_hash: str,
    technical_model: str,
    lang: str,
) -> str | None:
    psycopg, dict_row = _load_psycopg()
    if psycopg is None:
        return None

    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT translation.label
                FROM odoo_ui_contexts context
                JOIN odoo_ui_context_translations translation
                  ON translation.context_id = context.id
                WHERE context.context_hash = %(context_hash)s
                  AND translation.lang = %(lang)s
                LIMIT 1
                """,
                {"context_hash": context_hash, "lang": lang},
            )
            row = cur.fetchone()
            if row:
                return row["label"]

            cur.execute(
                """
                SELECT translation.label
                FROM odoo_ui_contexts context
                JOIN odoo_ui_context_translations translation
                  ON translation.context_id = context.id
                WHERE context.technical_model = %(technical_model)s
                  AND translation.lang = %(lang)s
                ORDER BY
                    CASE context.review_status
                        WHEN 'approved' THEN 0
                        WHEN 'pending' THEN 1
                        ELSE 2
                    END,
                    context.updated_at DESC
                LIMIT 1
                """,
                {"technical_model": technical_model, "lang": lang},
            )
            row = cur.fetchone()
            return row["label"] if row else None


async def lookup_context_label(
    *,
    technical_model: str,
    lang: str,
    odoo_version: str = "19",
) -> str | None:
    dsn = _database_url()
    if not dsn:
        return None

    context_hash = build_context_hash(
        odoo_version=odoo_version,
        technical_model=technical_model,
    )
    try:
        return await asyncio.to_thread(
            _lookup_label_sync,
            dsn=dsn,
            context_hash=context_hash,
            technical_model=technical_model,
            lang=lang,
        )
    except Exception as exc:
        logger.debug("Could not read Odoo UI context label: %s", exc)
        return None


def _save_label_sync(
    *,
    dsn: str,
    technical_model: str,
    lang: str,
    label: str,
    odoo_version: str,
    source: str,
    review_status: str,
    confidence: float | None,
) -> None:
    psycopg, dict_row = _load_psycopg()
    if psycopg is None:
        return

    context_hash = build_context_hash(
        odoo_version=odoo_version,
        technical_model=technical_model,
    )
    context_type = infer_context_type(technical_model=technical_model)
    context_id = uuid.uuid4()

    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO odoo_ui_contexts (
                        id,
                        odoo_version,
                        technical_model,
                        context_type,
                        context_hash,
                        source,
                        review_status,
                        confidence,
                        created_at,
                        updated_at
                    )
                    VALUES (
                        %(id)s,
                        %(odoo_version)s,
                        %(technical_model)s,
                        %(context_type)s,
                        %(context_hash)s,
                        %(source)s,
                        %(review_status)s,
                        %(confidence)s,
                        NOW(),
                        NOW()
                    )
                    ON CONFLICT (context_hash) DO UPDATE SET
                        technical_model = EXCLUDED.technical_model,
                        source = EXCLUDED.source,
                        review_status = EXCLUDED.review_status,
                        confidence = EXCLUDED.confidence,
                        updated_at = NOW()
                    RETURNING id
                    """,
                    {
                        "id": context_id,
                        "odoo_version": odoo_version,
                        "technical_model": technical_model,
                        "context_type": context_type,
                        "context_hash": context_hash,
                        "source": source,
                        "review_status": review_status,
                        "confidence": confidence,
                    },
                )
                row = cur.fetchone()
                saved_context_id = row["id"]
                cur.execute(
                    """
                    INSERT INTO odoo_ui_context_translations (
                        id,
                        context_id,
                        lang,
                        label,
                        created_at,
                        updated_at
                    )
                    VALUES (
                        %(id)s,
                        %(context_id)s,
                        %(lang)s,
                        %(label)s,
                        NOW(),
                        NOW()
                    )
                    ON CONFLICT (context_id, lang) DO UPDATE SET
                        label = EXCLUDED.label,
                        updated_at = NOW()
                    """,
                    {
                        "id": uuid.uuid4(),
                        "context_id": saved_context_id,
                        "lang": lang,
                        "label": label,
                    },
                )


async def save_generated_context_label(
    *,
    technical_model: str,
    lang: str,
    label: str,
    odoo_version: str = "19",
) -> None:
    dsn = _database_url()
    if not dsn:
        return

    try:
        await asyncio.to_thread(
            _save_label_sync,
            dsn=dsn,
            technical_model=technical_model,
            lang=lang,
            label=label,
            odoo_version=odoo_version,
            source="ai",
            review_status="pending",
            confidence=None,
        )
    except Exception as exc:
        logger.debug("Could not save generated Odoo UI context label: %s", exc)


async def save_deterministic_context_label(
    *,
    technical_model: str,
    lang: str,
    label: str,
    odoo_version: str = "19",
) -> None:
    dsn = _database_url()
    if not dsn:
        return

    try:
        await asyncio.to_thread(
            _save_label_sync,
            dsn=dsn,
            technical_model=technical_model,
            lang=lang,
            label=label,
            odoo_version=odoo_version,
            source="deterministic",
            review_status="pending",
            confidence=0.5,
        )
    except Exception as exc:
        logger.debug("Could not save deterministic Odoo UI context label: %s", exc)
