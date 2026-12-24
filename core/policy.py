"""Local command policy, shared by voice, typed input and Android."""
import re

_AMBIGUOUS = re.compile(r"(?:please )?close (?:it|this)(?: please)?[.?!]*", re.I)
_RELATIVE = re.compile(
    r"\b(lower|decrease|reduce|turn down|raise|increase|turn up)\s+(?:the )?"
    r"(?:system )?(?:volume|sound)(?: by)?\s+(\d{1,3})(?:\s*%| percent)?[.!]?", re.I
)


def ambiguous_close(text: str) -> bool:
    return bool(_AMBIGUOUS.fullmatch(" ".join(text.replace("_", " ").split())))


def volume_delta(text: str) -> int | None:
    match = _RELATIVE.fullmatch(" ".join(text.split()))
    if match is None:
        return None
    sign = -1 if match[1].lower() in {"lower", "decrease", "reduce", "turn down"} else 1
    return sign * min(int(match[2]), 100)


def remote_permitted(name: str, action: str) -> bool:
    """Optional restrictions can only narrow the daemon's normal remote permissions."""
    import os
    deny = set(os.environ.get("KUREK_REMOTE_DENY", "").lower().replace(",", " ").split())
    return "*" not in deny and name not in deny and f"{name}.{action.strip().lower()}" not in deny


def source_hint(prompt: str) -> str:
    text = prompt.casefold()
    if re.search(r"\b(installed version|version (?:do i have|is installed)|on my (?:computer|machine|workstation))\b", text):
        return "Verify local state with a local inspection tool. A public release alone cannot establish what is installed."
    if re.search(r"\b(where (?:did we leave|were we)|what (?:did we decide|changed (?:on|in))|why did we (?:choose|pick)|resume (?:work|the project))\b", text):
        return ("Use manage_memory recall for the named or active project. Use view=project for current state, "
                "view=timeline for revisions and reasons. Check commitments and vault_knowledge for project status. "
                "Ask which project if ambiguous. Do not infer completion from tool activity.")
    if re.search(r"\b(what is left|what's unfinished|where did we leave|what are you monitoring|did it finish)\b", text):
        return "Check commitments and recorded outcomes. Verify the current job before claiming success. Use vault_knowledge for project status."
    return ""


def load_settings():
    """Only these settings may come from the optional owner file. Environment wins."""
    import os
    from pathlib import Path
    import tomllib
    path = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "kurek/proactive.toml"
    settings = {"enabled": "KUREK_PROACTIVE", "phone_events": "KUREK_PHONE_EVENTS",
                "semantic": "KUREK_SEMANTIC", "nightly_brief": "KUREK_NIGHTLY_BRIEF",
                "project_returns": "KUREK_PROJECT_RETURNS"}
    try:
        values = tomllib.loads(path.read_text(encoding="utf-8"))
        if set(values) - settings.keys() - {"remote_deny"}:
            raise ValueError("unrecognized setting")
        denied = values.get("remote_deny", [])
        if not isinstance(denied, list) or not all(isinstance(s, str) for s in denied):
            raise ValueError("remote_deny must be a list of strings")
        if any(type(values[k]) is not bool for k in settings if k in values):
            raise ValueError("expected boolean settings")
    except FileNotFoundError:
        return
    except (OSError, ValueError) as exc:
        print(f"[Kurek policy] Cannot load {path}: {exc}. Disabling optional features and remote tools.")
        os.environ.update(KUREK_PROACTIVE="0", KUREK_NIGHTLY_BRIEF="0", KUREK_PROJECT_RETURNS="0",
                          KUREK_SEMANTIC="0", KUREK_PHONE_EVENTS="0", KUREK_REMOTE_DENY="*")
        return
    for key, env in settings.items():
        if key in values:
            os.environ.setdefault(env, str(int(values[key])))
    if denied:
        os.environ["KUREK_REMOTE_DENY"] = " ".join([os.getenv("KUREK_REMOTE_DENY", ""), *denied])
