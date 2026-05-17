import logging
import os
from typing import Optional

from langchain_core.messages import HumanMessage, SystemMessage

from ms_ai.app.models import llm

from .text_utils import _clean_label, _is_bad_label, detect_language
from .ui_context_repository import (
    lookup_context_label,
    save_deterministic_context_label,
    save_generated_context_label,
)

logger = logging.getLogger(__name__)

_MODEL_LABEL_CACHE: dict[str, str] = {}

_PREFIX_LABELS: dict[str, dict[str, str]] = {
    "en": {
        "account": "Accounting",
        "crm": "CRM",
        "hr": "Employees",
        "mrp": "Manufacturing",
        "project": "Project",
        "purchase": "Purchases",
        "res": "Settings",
        "sale": "Sales",
        "stock": "Inventory",
    },
    "es": {
        "account": "Contabilidad",
        "crm": "CRM",
        "hr": "Empleados",
        "mrp": "Fabricacion",
        "project": "Proyecto",
        "purchase": "Compras",
        "res": "Ajustes",
        "sale": "Ventas",
        "stock": "Inventario",
    },
}


def _env_flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _env_flag_is_disabled(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in {"0", "false", "no", "off"}


def _fallback_label_from_model(model: str, lang: str) -> str:
    prefix = model.split(".", 1)[0].strip().lower()
    if prefix in _PREFIX_LABELS.get(lang, {}):
        return _PREFIX_LABELS[lang][prefix]
    if prefix in _PREFIX_LABELS["en"]:
        return _PREFIX_LABELS["en"][prefix]

    if prefix == "x" or prefix.startswith("x_") or prefix.startswith("x-"):
        return "Esta pantalla" if lang == "es" else "This Screen"

    label = prefix.replace("_", " ").replace("-", " ").strip()
    if not label:
        return "Esta pantalla" if lang == "es" else "This Screen"
    return label.title()


async def normalize_model_name(
    *,
    llm,
    model: Optional[str],
    lang: str = "en",
    context_route: str | None = None,
    odoo_version: str = "19",
    use_cache: bool = True,
) -> Optional[str]:
    if not model:
        return None

    m = model.strip().lower()
    if not m:
        return None

    route_key = (context_route or "").strip().lower()
    cache_key = f"{m}:{route_key}:{lang}" if route_key else f"{m}:{lang}"

    if use_cache and cache_key in _MODEL_LABEL_CACHE:
        return _MODEL_LABEL_CACHE[cache_key]

    db_label = await lookup_context_label(
        technical_model=m,
        lang=lang,
        odoo_version=odoo_version,
    )
    if db_label:
        if use_cache:
            _MODEL_LABEL_CACHE[cache_key] = db_label
        return db_label

    if _env_flag_is_disabled("ENABLE_AI_CONTEXT_NORMALIZATION"):
        label = _fallback_label_from_model(m, lang)
        if use_cache:
            _MODEL_LABEL_CACHE[cache_key] = label

        await save_deterministic_context_label(
            technical_model=m,
            lang=lang,
            label=label,
            odoo_version=odoo_version,
        )
        return label

    system = (
        "You are a strict Odoo UI label app normalizer.\n"
        "You convert Odoo technical identifiers into short, user-facing UI app names.\n"
        "Input will be:\n"
        "- a technical model name (e.g., 'stock.picking')\n"
        "Output rules:\n"
        "- Output ONLY the label for the official app name in odoo, nothing else.\n"
        "- No explanations, no punctuation at the end.\n"
        "- Title Case.\n"
        "- Keep it short (1 word).\n"
        "- NEVER output any technical identifier like 'stock.picking' or 'sale.order'.\n"
        "- If you are unsure, output exactly: This Screen\n"
    )

    if lang == "es":
        system += (
            "\nThe user language is Spanish.\n"
            "Output the label in Spanish.\n"
            "If unsure, output exactly: Esta pantalla\n"
        )

    examples = (
        "Examples:\n"
        "stock.warehouse.orderpoint -> Inventory\n"
        "sale.order -> Sales\n"
        "purchase.order -> Purchases\n"
        "stock.picking -> Inventory\n"
        "account.move -> Accounting\n"
        "mrp.production -> Manufacturing\n"
        "mrp.bom -> Manufacturing\n"
        "\n"
        "Module examples:\n"
        "sale -> Sales\n"
        "stock -> Inventory\n"
        "purchase -> Purchases\n"
        "account -> Accounting\n"
        "mrp -> Manufacturing\n"
        "project -> Project\n"
        "crm -> CRM\n"
    )

    route_context = ""
    if context_route:
        route_context = f"\nCurrent frontend route/view context:\n{context_route}\n"

    user = f"{examples}{route_context}\nInput:\n{m}\nLabel:"

    resp = await llm.ainvoke(
        [SystemMessage(content=system), HumanMessage(content=user)]
    )

    label = _clean_label(getattr(resp, "content", "") or "")

    if _is_bad_label(label):
        label = "Esta pantalla" if lang == "es" else "This Screen"

    if use_cache:
        _MODEL_LABEL_CACHE[cache_key] = label

    await save_generated_context_label(
        technical_model=m,
        lang=lang,
        label=label,
        odoo_version=odoo_version,
    )

    return label


async def general_tutor_response(
    *,
    message: str,
    context_model: str | None,
    context_route: str | None = None,
) -> str:
    lang = detect_language(message)

    system_prompt = (
        "You are an expert Odoo tutor for Odoo version 19.\n"
        "Answer clearly and practically.\n"
        "If the user asks HOW to do something, explain it.\n"
        "If they ask WHAT something is, explain its purpose.\n"
        "Keep answers concise but helpful.\n"
    )

    if lang == "es":
        system_prompt += (
            "\nIMPORTANT: The user is speaking Spanish.\n"
            "Answer ONLY in clear, neutral Spanish.\n"
            "Do NOT mix languages.\n"
            "Do NOT use English technical jargon unless unavoidable.\n"
        )
    else:
        system_prompt += "\nIMPORTANT: Answer ONLY in English.\n"

    friendly_label = "This Screen"
    if context_model:
        friendly_label = (
            await normalize_model_name(
                llm=llm,
                model=context_model,
                lang=lang,
                context_route=context_route,
            )
            or friendly_label
        )

    route_label = (context_route or "").strip()

    system_prompt += f"\nCurrent app/module context: {friendly_label}\n"
    if route_label:
        system_prompt += f"Current frontend route/view context: {route_label}\n"

    system_prompt += (
        "IMPORTANT:\n"
        "- Never reveal technical model identifiers.\n"
        "- If asked about the model, answer using the user-facing screen name instead.\n"
        "- Make sure to mention a short explanation of the module not too long.\n"
        "- If the user asks what they can do here, in this screen, or in this view, use the current app/module and frontend route/view context to tailor the answer.\n"
        "- If the user asks which module, route, screen, or view they are in and the frontend route/view context is available, state it directly.\n"
        "- Never say you do not have route or screen information when a frontend route/view context is provided.\n"
        "- Use the frontend route/view context only when it helps answer the user's current-screen question; do not force it into unrelated answers.\n"
        "- Treat the frontend route/view context as user-facing navigation context, not a technical identifier.\n"
        "- Do not invent exact buttons or fields unless they are standard for that Odoo view or clearly implied by the frontend route/view context.\n"
        "- Only use user-facing screen names.\n"
        "- If unsure, say 'this screen'.\n"
    )

    messages = [
        SystemMessage(content=system_prompt),
        HumanMessage(content=message),
    ]

    response = await llm.ainvoke(messages)
    return response.content.strip()
