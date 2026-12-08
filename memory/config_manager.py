import json
import sys
from pathlib import Path
from typing import Any, cast

from memory.atomic_io import atomic_write_text

def get_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent

BASE_DIR    = get_base_dir()
CONFIG_DIR  = BASE_DIR / "config"
CONFIG_FILE = CONFIG_DIR / "api_keys.json"

def ensure_config_dir() -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)

def config_exists() -> bool:
    return CONFIG_FILE.exists()

def save_api_keys(gemini_api_key: str) -> None:
    ensure_config_dir()

    data: dict[str, Any] = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}

    data["gemini_api_key"] = gemini_api_key.strip()

    atomic_write_text(CONFIG_FILE, json.dumps(data, indent=2))

def _load_env_file() -> dict[str, Any]:
    env_vars = {}
    env_file = BASE_DIR / ".env"
    if env_file.exists():
        try:
            for line in env_file.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    env_vars[k.strip()] = v.strip().strip("'\"")
        except Exception:
            pass
    return env_vars

def load_api_keys() -> dict[str, Any]:
    data = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"❌ Failed to load api_keys.json: {e}")
    # Merge .env file and os.environ
    env_data = _load_env_file()
    import os
    for k, v in env_data.items():
        data[k] = v
        data[k.lower()] = v
        if k == "TYPESAFE_API_KEY" and k not in os.environ:
            os.environ[k] = v
    for k in [
        "DEEPSEEK_API_KEY",
        "DEEPGRAM_API_KEY",
        "GEMINI_API_KEY",
        "OPENROUTER_API_KEY",
        "TYPESAFE_API_KEY",
        "KUREK_USER_NAME",
        "USER_DISPLAY_NAME",
        "HERMES_PROFILE",
        "HERMES_MEMORIES_DIR",
        "INPUT_DEVICE",
        "KUREK_PROJECT_DIR",
    ]:
        if k in os.environ and os.environ[k]:
            data[k] = os.environ[k]
            data[k.lower()] = os.environ[k]
    return data

def get_gemini_key() -> str:
    import os
    env_key = os.environ.get("GEMINI_API_KEY")
    if env_key:
        return env_key.strip()
    keys = load_api_keys()
    val = keys.get("GEMINI_API_KEY") or keys.get("gemini_api_key") or ""
    return str(val).strip() if val else ""

def get_deepseek_key() -> str | None:
    import os
    keys = load_api_keys()
    return keys.get("DEEPSEEK_API_KEY") or keys.get("deepseek_api_key") or os.environ.get("DEEPSEEK_API_KEY")

def get_deepgram_key() -> str | None:
    import os
    keys = load_api_keys()
    return keys.get("DEEPGRAM_API_KEY") or keys.get("deepgram_api_key") or os.environ.get("DEEPGRAM_API_KEY")

def get_typesafe_key() -> str | None:
    import os
    keys = load_api_keys()
    return keys.get("TYPESAFE_API_KEY") or keys.get("typesafe_api_key") or os.environ.get("TYPESAFE_API_KEY")


def typesafe_client() -> Any:
    """The client for Jev triage, or None when no key is set.

    When TYPESAFE_BASE_URL points at api.liquid.ai the server wants its own key (LIQUID_API_KEY)
    and its own model names: a TypeSafe key gets 401 there and the SDK's default model 404."""
    import os
    load_api_keys()
    on_liquid = "liquid.ai" in (os.environ.get("TYPESAFE_BASE_URL") or "")
    key = (os.environ.get("LIQUID_API_KEY") if on_liquid else None) or os.environ.get("TYPESAFE_API_KEY")
    if not key:
        return None
    from typesafe_sdk import TypeSafeClient
    # The SDK only reads TYPESAFE_DEFAULT_MODEL; TYPESAFE_MODEL is the name other tools set.
    model = os.environ.get("TYPESAFE_DEFAULT_MODEL") or os.environ.get("TYPESAFE_MODEL")
    return TypeSafeClient(api_key=key, model=model) if model else TypeSafeClient(api_key=key)

def get_openrouter_api_key() -> str | None:
    """OpenRouter key for STT and the Jev / Decision-1 decision layer (env or api_keys.json)."""
    import os
    keys = load_api_keys()
    key = (
        keys.get("OPENROUTER_API_KEY")
        or keys.get("openrouter_api_key")
        or os.environ.get("OPENROUTER_API_KEY")
    )
    if key is None:
        return None
    key = str(key).strip()
    return key or None

def get_remote_token() -> str | None:
    import os
    # Prefer process environment so systemd/unit overrides and tests win over .env.
    env_tok = (os.environ.get("KUREK_REMOTE_TOKEN") or "").strip()
    if env_tok:
        return env_tok
    keys = load_api_keys()
    token = keys.get("KUREK_REMOTE_TOKEN") or keys.get("kurek_remote_token")
    if token is None:
        return None
    token = str(token).strip()
    return token or None

def is_configured() -> bool:
    return bool(get_deepseek_key() or get_gemini_key())

def get_wake_word() -> str:
    """Return wake phrase, defaulting to 'Hey Kurek'."""
    return cast(str, load_api_keys().get("wake_word", "Hey Kurek"))

def get_assistant_name() -> str:
    """Return configured assistant name, defaulting to 'Kurek'."""
    return load_api_keys().get("assistant_name", "Kurek") or "Kurek"


def get_user_name() -> str:
    """Return the configured user name for addressing (neutral default: empty)."""
    import os
    keys = load_api_keys()
    return (
        keys.get("KUREK_USER_NAME")
        or keys.get("USER_DISPLAY_NAME")
        or keys.get("user_name")
        or keys.get("user_display_name")
        or os.environ.get("KUREK_USER_NAME")
        or os.environ.get("USER_DISPLAY_NAME")
        or ""
    )


def get_hermes_profile() -> str:
    """Optional Hermes profile name under ~/.hermes/profiles/<name>/memories."""
    import os
    keys = load_api_keys()
    return (
        (keys.get("HERMES_PROFILE") or keys.get("hermes_profile")
         or os.environ.get("HERMES_PROFILE") or "")
    ).strip()


def get_hermes_memories_dir() -> str:
    """Optional absolute/tilde path override for Hermes memories directory."""
    import os
    keys = load_api_keys()
    return (
        (keys.get("HERMES_MEMORIES_DIR") or keys.get("hermes_memories_dir")
         or os.environ.get("HERMES_MEMORIES_DIR") or "")
    ).strip()


def resolve_hermes_memory_dirs() -> list[Path]:
    """Candidate Hermes memory directories, most specific first. No machine-specific defaults."""
    dirs: list[Path] = []
    explicit = get_hermes_memories_dir()
    if explicit:
        dirs.append(Path(explicit).expanduser())
    profile = get_hermes_profile()
    if profile:
        dirs.append(Path.home() / ".hermes" / "profiles" / profile / "memories")
    dirs.append(Path.home() / ".hermes" / "memories")
    # Deduplicate while preserving order
    seen: set[str] = set()
    out: list[Path] = []
    for d in dirs:
        key = str(d)
        if key not in seen:
            seen.add(key)
            out.append(d)
    return out


def save_assistant_config(assistant_name: str, user_name: str) -> None:
    """Persist assistant name and user name to config."""
    ensure_config_dir()
    data: dict[str, Any] = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    data["assistant_name"] = assistant_name.strip() or "Kurek"
    data["user_name"] = user_name.strip()
    atomic_write_text(CONFIG_FILE, json.dumps(data, indent=4))


# ── Assistant voice ──────────────────────────────────────────────────────────
# Gemini Live prebuilt voices. Names are proper nouns — identical in every
# language, so this list is safe to show verbatim in any locale.
AVAILABLE_VOICES = ["Charon", "Puck", "Kore", "Fenrir", "Aoede"]
DEFAULT_VOICE    = "Charon"


def get_voice() -> str:
    """Return the configured Live voice, falling back to the default if unset
    or if the stored value is not a voice we recognise."""
    v = load_api_keys().get("voice_name", DEFAULT_VOICE) or DEFAULT_VOICE
    return v if v in AVAILABLE_VOICES else DEFAULT_VOICE


def save_voice(voice_name: str) -> None:
    """Persist the chosen Live voice. Unknown names collapse to the default so a
    bad value can never reach the API and break the session."""
    ensure_config_dir()
    data: dict[str, Any] = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    v = (voice_name or "").strip()
    data["voice_name"] = v if v in AVAILABLE_VOICES else DEFAULT_VOICE
    atomic_write_text(CONFIG_FILE, json.dumps(data, indent=4))


def get_wake_word_enabled() -> bool:
    """Whether local wake-word gating is on (assistant sleeps until 'Hey Jarvis')."""
    return cast(bool, load_api_keys().get("wake_word_enabled", False))


def save_wake_word_enabled(enabled: bool) -> None:
    ensure_config_dir()
    data: dict[str, Any] = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    data["wake_word_enabled"] = bool(enabled)
    atomic_write_text(CONFIG_FILE, json.dumps(data, indent=4))


def get_brief_enabled() -> bool:
    return cast(bool, load_api_keys().get("morning_brief_enabled", True))


def save_brief_enabled(enabled: bool) -> None:
    ensure_config_dir()
    data: dict[str, Any] = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    data["morning_brief_enabled"] = enabled
    atomic_write_text(CONFIG_FILE, json.dumps(data, indent=4))


# ── Audio devices ────────────────────────────────────────────────────────────
# Stored as device NAMES, not sounddevice indices. Indices shift every time a
# USB device is plugged in or removed, so a saved index silently starts pointing
# at a different microphone. The empty string means "system default", which is
# both the factory setting and what an unresolvable saved device falls back to —
# so unplugging a headset degrades to the built-in speakers instead of crashing.

def _patch_config(**fields: Any) -> None:
    """Read-modify-write one or more keys in api_keys.json.

    Every setter in this file open-coded this. Collapsing it here means a new
    setting is one line, and there is one place where a corrupt config file is
    handled instead of nine."""
    ensure_config_dir()
    data: dict[str, Any] = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    data.update(fields)
    atomic_write_text(CONFIG_FILE, json.dumps(data, indent=4))


def get_input_device() -> str:
    """Microphone device name substring, or '' for the system default."""
    import os
    keys = load_api_keys()
    return (
        keys.get("INPUT_DEVICE")
        or keys.get("input_device")
        or os.environ.get("INPUT_DEVICE")
        or ""
    ).strip()


def save_input_device(name: str) -> None:
    _patch_config(input_device=(name or "").strip())


def get_output_device() -> str:
    """Speaker device name, or '' for the system default."""
    return (load_api_keys().get("output_device", "") or "").strip()


def save_output_device(name: str) -> None:
    _patch_config(output_device=(name or "").strip())


def get_openrouter_key() -> str:
    """Return configured OpenRouter API key or empty string."""
    return (load_api_keys().get("openrouter_api_key", "") or "").strip()


def save_openrouter_key(key: str) -> None:
    _patch_config(openrouter_api_key=(key or "").strip())


def get_openrouter_model() -> str:
    """Return preferred OpenRouter model (default deepseek/deepseek-chat)."""
    return (load_api_keys().get("openrouter_model", "") or "deepseek/deepseek-chat").strip()


def save_openrouter_model(model: str) -> None:
    _patch_config(openrouter_model=(model or "").strip())


def get_plugin_enabled(plugin_name: str) -> bool:
    """Plugins are enabled by default the moment they're discovered (opt-out model)."""
    return cast(bool, load_api_keys().get("plugins_enabled", {}).get(plugin_name, True))


# ── Per-plugin settings ("tokens" / connection details) ───────────────────────
# Generic store so a plugin can declare its own config fields (PLUGIN_SETTINGS)
# and the settings UI renders + persists them WITHOUT any core edit — keeping the
# drop-in model intact. Values live under plugin_config[<namespace>][<key>].
# A namespace defaults to the plugin name, but a suite of plugins (e.g. the
# printer control/watchdog/autoeject trio) can share ONE namespace.
def get_plugin_config(namespace: str) -> dict[str, Any]:
    """All stored values for a namespace (empty dict if none set yet)."""
    cfg = load_api_keys().get("plugin_config")
    val = cfg.get(namespace) if isinstance(cfg, dict) else None
    return dict(val) if isinstance(val, dict) else {}


def get_plugin_setting(namespace: str, key: str, default: Any = None) -> Any:
    """A single value from a namespace, or `default` if unset."""
    return get_plugin_config(namespace).get(key, default)


def save_plugin_config(namespace: str, values: dict[str, Any]) -> None:
    """Merge `values` into a namespace's stored config (read-modify-write, like
    every other helper here). Only the provided keys are touched."""
    ensure_config_dir()
    data: dict[str, Any] = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    pc = data.get("plugin_config")
    if not isinstance(pc, dict):
        pc = {}
    cur = pc.get(namespace)
    if not isinstance(cur, dict):
        cur = {}
    cur.update(values)
    pc[namespace] = cur
    data["plugin_config"] = pc
    atomic_write_text(CONFIG_FILE, json.dumps(data, indent=4))


def save_plugin_enabled(plugin_name: str, enabled: bool) -> None:
    ensure_config_dir()
    data: dict[str, Any] = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    plugins_cfg = data.get("plugins_enabled")
    if not isinstance(plugins_cfg, dict):
        plugins_cfg = {}
    plugins_cfg[plugin_name] = enabled
    data["plugins_enabled"] = plugins_cfg
    atomic_write_text(CONFIG_FILE, json.dumps(data, indent=4))
