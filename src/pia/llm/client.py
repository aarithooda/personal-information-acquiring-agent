"""The model-client surface the rest of the app imports.

The `LLM` protocol and the error types live in `pia.llm.errors`; the OpenAI-compatible adapter (which `GroqClient`
is an alias of) lives in `pia.llm.openai_compat`. Everything is re-exported here so existing imports keep working.
"""

from pia.llm.errors import LLM, LLMBadOutput, LLMError, LLMMisconfigured, LLMUnavailable
from pia.llm.openai_compat import BASE_URL, GroqClient

__all__ = ["BASE_URL", "GroqClient", "LLM", "LLMBadOutput", "LLMError", "LLMMisconfigured", "LLMUnavailable"]
