from ..messages import MESSAGES


class _SafeDict(dict):
    def __missing__(self, key):
        return "this app"


def t(key: str, lang: str, **kwargs) -> str:
    lang = lang if lang in ("en", "es") else "en"
    template = MESSAGES.get(key, {}).get(lang) or MESSAGES.get(key, {}).get("en") or key
    return template.format_map(_SafeDict(**kwargs))
