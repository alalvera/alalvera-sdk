"""Alalvera SDK for Python: sends each finished chatbot conversation to
Alalvera for an independent audit. Standard library only; never raises into
your code and never makes the bot wait."""

from ._client import SCHEMA, Alalvera, AlalveraError, ConversationRecorder
from ._redact import redact_text
from ._version import __version__

__all__ = ["Alalvera", "AlalveraError", "ConversationRecorder", "SCHEMA", "redact_text", "__version__"]
