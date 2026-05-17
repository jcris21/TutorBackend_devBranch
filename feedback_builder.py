import re
from typing import Optional

_TECH_ID_PATTERN = re.compile(r"\b[a-z_]+(?:\.[a-z0-9_]+){1,}\b", re.IGNORECASE)

_QUESTION_WORDS = {
    "how",
    "what",
    "why",
    "when",
    "where",
    "who",
    "can",
    "could",
    "would",
    "explain",
    "tell",
    "cómo",
    "qué",
    "por",
    "cuándo",
    "dónde",
    "quién",
    "puedes",
    "podrías",
}


def detect_language(text: str) -> str:
    t = (text or "").strip().lower()
    if not t:
        return "en"

    if "¿" in t or "¡" in t or "ñ" in t:
        return "es"

    tokens = set(re.findall(r"[a-záéíóúüñ]+", t))

    spanish_tokens = {
        "que",
        "como",
        "donde",
        "por",
        "qué",
        "porque",
        "para",
        "puedes",
        "ayuda",
        "ventas",
        "inventario",
        "factura",
        "presupuesto",
        "modulo",
        "módulo",
        "encuentro",
        "indicar",
        "crear",
        "regla",
    }

    if tokens & spanish_tokens:
        return "es"

    return "en"


def is_yes(message: str) -> bool:
    return message.strip().lower() in {
        "yes",
        "y",
        "yeah",
        "yep",
        "sí",
        "si",
        "s",
        "sure",
    }


def is_next(message: str) -> bool:
    msg = (message or "").strip().lower()
    return msg in {
        "next",
        "n",
        "continue",
        "go on",
        "done",
        "proceed",
        "siguiente",
        "sig",
        "continuar",
        "continua",
        "listo",
        "hecho",
        "dale",
    }


def is_cancel(message: str) -> bool:
    msg = (message or "").strip().lower()
    if not msg:
        return False
    patterns = [
        r"\bcancel\b",
        r"\bquit\b",
        r"\bexit\b",
        r"\bend exercise\b",
        r"\bcancel exercise\b",
        r"\bstop exercise\b",
        r"\bcancelar\b",
        r"\bsalir\b",
        r"\bterminar\b",
        r"\bcancelar ejercicio\b",
        r"\bsalir del ejercicio\b",
        r"\bterminar ejercicio\b",
    ]
    return any(re.search(p, msg) for p in patterns)


def is_no_or_pause(message: str) -> bool:
    msg = (message or "").strip().lower()
    if not msg:
        return False
    patterns = [
        r"\bnot now\b",
        r"\blater\b",
        r"\bstop for now\b",
        r"\bpause\b",
        r"\bahora no\b",
        r"\bmás tarde\b",
        r"\bmas tarde\b",
        r"\bluego\b",
        r"\bdespués\b",
        r"\bdespues\b",
        r"\bpausa\b",
    ]
    return any(re.search(p, msg) for p in patterns)


def is_switch(message: str) -> bool:
    return message.strip().lower() in {
        "switch",
        "change",
        "start new",
        "new one",
        "cambiar",
    }


def is_continue_current(message: str) -> bool:
    return (message or "").strip().lower() in {"continue", "keep", "no", "n", "stay"}


def normalize_required(required: Optional[str]) -> Optional[str]:
    if required is None:
        return None
    required = required.strip()
    return required or None


def _clean_label(s: str) -> str:
    s = (s or "").strip().strip('"').strip("'")
    s = re.sub(r"\s+", " ", s).strip()
    s = re.sub(r"[.!,;:]+$", "", s).strip()
    return s


def _is_bad_label(s: str) -> bool:
    if not s:
        return True
    if len(s) > 40:
        return True
    if _TECH_ID_PATTERN.search(s):
        return True
    if any(ch in s for ch in ["\n", "→"]) or len(s.split()) > 4:
        return True
    return False


def _is_value_intent(msg: str) -> bool:
    """True when a message looks like a typed value rather than a question or command."""
    msg = msg.strip().rstrip(".")
    if msg.endswith("?"):
        return False
    tokens = msg.lower().split()
    if not tokens or len(tokens) > 8:
        return False
    return not any(w in _QUESTION_WORDS for w in tokens[:3])
