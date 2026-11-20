"""Discussions: conversations that start from something the owner found (docs/discussions/SPEC.md).

Provider-specific code lives only in `pia.llm`; everything here depends on the small `ChatModel` protocol.
Discussions never changes an item's read state (`items.read_at`, `opened_at`): learning "read" and "discussed" are
their own evidence, kept in their own tables.
"""
