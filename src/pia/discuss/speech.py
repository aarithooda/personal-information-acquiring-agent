"""Spoken replies on the server (SPEC 5.11, 7): which voices exist, what one request may ask for, and the two dev/operator switches.

The audio itself comes from `GroqClient.speak` through `Meter.speak`; this module holds only the rules around it, so the endpoint stays short.

Two switches, both read when a request arrives and both inert unless set:
  * `PIA_SPEECH_FAULT` = `fail` | `slow` | `terms`. Development only (SPEC 9.1 asks for it): makes the endpoint behave as if Groq's voice
    failed, was too slow, or needed its terms accepted, WITHOUT calling Groq, so the browser fallback can be exercised. Never set in normal runs.
  * `[discuss] groq_voice = false` in config/models.toml, or `PIA_GROQ_VOICE=off` in the environment: never call Groq's voice at all. The endpoint
    answers 503 `speech_disabled` at once and the browser's voice reads the replies.
"""

import os
import time

# Groq's documented English voices for the Orpheus model (docs, 2026-11-19). UNVERIFIED: the live speech probe has not run, because the model's
# terms have not been accepted, so no voice has been heard and the list could differ.
VOICES = ("autumn", "diana", "hannah", "austin", "daniel", "troy")
VOICES_VERIFIED = False
BROWSER_VOICE = "browser"  # the settings value that means "use the browser's own voice, never Groq's"
DEFAULT_VOICE = "hannah"

FAULT_ENV = "PIA_SPEECH_FAULT"
FAULTS = ("fail", "slow", "terms")
GROQ_VOICE_ENV = "PIA_GROQ_VOICE"

# What a client is told for each way a spoken piece can be refused. The client keys off `code`, never the wording.
CODE_CAP = "speech_cap"                 # 429: the day's allowance is spent
CODE_TERMS = "speech_terms_required"    # 503: Groq's voice needs its terms accepted in the Groq console
CODE_DISABLED = "speech_disabled"       # 503: switched off in config or environment
CODE_NO_KEY = "speech_no_key"           # 503: no Groq key
CODE_FAILED = "speech_failed"           # 502: Groq failed or was too slow; the next reply may try again
CODE_TOO_LONG = "speech_too_long"       # 422

MESSAGES = {
    CODE_CAP: "PIA's daily voice allowance is used up. Your browser's voice will read the rest of today.",
    CODE_TERMS: "Groq's voice needs its terms accepted in the Groq console before PIA can use it. Your browser's voice reads for now.",
    CODE_DISABLED: "Groq's voice is switched off, so your browser's voice reads.",
    CODE_NO_KEY: "No Groq key is configured, so your browser's voice reads.",
    CODE_FAILED: "PIA's voice is unavailable just now.",
}

sleep = time.sleep  # replaced in tests so a simulated slow voice does not make them slow


def fault(environ=None) -> str | None:
    """The dev-only simulated failure asked for in the environment, or None (always None in a normal run)."""
    value = (environ if environ is not None else os.environ).get(FAULT_ENV, "").strip().lower()
    return value if value in FAULTS else None


def groq_voice_enabled(config, environ=None) -> bool:
    """Whether Groq's voice may be called at all: `[discuss] groq_voice` (default true), unless PIA_GROQ_VOICE says off."""
    env = (environ if environ is not None else os.environ).get(GROQ_VOICE_ENV, "").strip().lower()
    if env in ("off", "0", "false", "no"):
        return False
    return config.discuss.get("groq_voice", True) is not False


def clean_text(text: str) -> str:
    """The text as it will be spoken: whitespace collapsed (a request is one short line)."""
    return " ".join(str(text or "").split())
