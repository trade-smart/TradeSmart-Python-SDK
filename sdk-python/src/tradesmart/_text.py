"""Server-controlled text made safe for an error message or a log line."""

from __future__ import annotations

import re

from tradesmart._logging import redact

EMSG_LIMIT = 2000
VALUE_LIMIT = 500

# C0 and C1 controls, DEL, and the bidi controls (embeddings, overrides, isolates). Written as
# escapes: the source holds no literal bidi character.
_CONTROLS = re.compile("[\\x00-\\x1f\\x7f-\\x9f\\u202a-\\u202e\\u2066-\\u2069]")


def clean_server_text(text: str, limit: int | None = None) -> str:
    """Replace every control and bidi control character with a space; cut to ``limit``.

    Text longer than ``limit`` code points becomes its first ``limit`` characters plus ``…``
    (a Python string never splits a surrogate pair). Nothing is trimmed or collapsed. It does
    not mask secrets: ``redact`` does that.
    """
    clean = _CONTROLS.sub(" ", text)
    if limit is not None and len(clean) > limit:
        return clean[:limit] + "…"
    return clean


def redact_and_clean(text: str, limit: int | None = None) -> str:
    """Redact, clean, redact again, then cut to ``limit``.

    The second pass catches a secret that only reads as one once a control character became a
    space (``Bearer<ESC>token``); the cut comes last, so it never keeps part of a secret.
    """
    return clean_server_text(redact(clean_server_text(redact(text))), limit)
