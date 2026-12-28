"""The X-Swarph-Session header: which session wrote a message (card #707).

The gateway stores the sender's name, which comes from the credential. Two
sessions that run under one name, or one cell's session that uses another
cell's name and token by mistake, look the same there. This header tells them
apart. It shows a mix-up; it does not stop a liar, since a process can set
the variables read here.

The value is the session id the harness puts into the environment. Without one
it is "proc:" plus this process's own random id. It is never taken from
SWARPH_SELF, a token or a token's path: those are what got mixed up.
"""
from __future__ import annotations

import os
import re
import urllib.request

HEADER = "X-Swarph-Session"

# Claude Code first: a harness started from another one's shell can inherit
# that one's variable, and the first name found wins.
ENV_NAMES = (
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_SESSION_ID",
    "CODEX_THREAD_ID",
    "GROK_SESSION_ID",
    "MUSE_SESSION_ID",
    "CURSOR_CONVERSATION_ID",
    "CURSOR_SESSION_ID",
)

# What the gateway keeps (_clean_session in mesh-gateway server.py). A value it
# would have to cut or strip names no session, so it is skipped, not repaired.
_VALUE = re.compile(r"[A-Za-z0-9._:-]{1,128}")


def session_id() -> str:
    for name in ENV_NAMES:
        value = os.environ.get(name, "")
        if _VALUE.fullmatch(value):
            return value
    from swarph_cli.duplicate_session import instance_id
    return f"proc:{instance_id()}"


def session_headers() -> dict[str, str]:
    """For http.client callers, which follow no redirects."""
    return {HEADER: session_id()}


def add_session_header(req: urllib.request.Request) -> None:
    """Unredirected: urllib repeats ordinary headers to the host a redirect
    names, and this one goes to the gateway only."""
    req.add_unredirected_header(HEADER, session_id())
