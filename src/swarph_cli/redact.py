from __future__ import annotations

import contextvars
import json
import math
import os
import re
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from swarph_cli.console_safe import print_safe

# Stated false-positive budget constant: 0.0% false positives permitted on the reference corpus
FALSE_POSITIVE_BUDGET: float = 0.0

# Audit / Opt-out event tracking
OPT_OUT_EVENTS: list[dict] = []

# ContextVar for propagating opt-out through call chains into HTTP choke points
_OPT_OUT_CTX: contextvars.ContextVar[bool] = contextvars.ContextVar("_OPT_OUT_CTX", default=False)


class redact_opt_out_context:
    """Context manager to propagate opt-out status through the call chain to HTTP choke points."""

    def __init__(self, opt_out: bool = True):
        self.opt_out = opt_out
        self.token = None

    def __enter__(self):
        if self.opt_out:
            self.token = _OPT_OUT_CTX.set(True)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self.token is not None:
            _OPT_OUT_CTX.reset(self.token)


def get_opt_out_events() -> list[dict]:
    """Return a copy of all recorded opt-out audit events."""
    return list(OPT_OUT_EVENTS)


def clear_opt_out_events() -> None:
    """Clear the in-memory opt-out audit log."""
    OPT_OUT_EVENTS.clear()


def shannon_entropy(s: str) -> float:
    """Calculate Shannon entropy of a string in bits per character."""
    if not s:
        return 0.0
    counts = Counter(s)
    length = len(s)
    return -sum((c / length) * math.log2(c / length) for c in counts.values())


# ── Character classification and entropy helpers ──────────────────────────────

def _char_class(c: str) -> int:
    if "a" <= c <= "z":
        return 1
    if "A" <= c <= "Z":
        return 2
    if "0" <= c <= "9":
        return 3
    return 4  # symbol (+, /, =, -, _, etc.)


_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")

_SAFE_PLACEHOLDERS = {
    "dummy", "placeholder", "example", "test", "change_me", "your_token_here",
    "redacted", "none", "null", "undefined", "true", "false",
}


def _is_standalone_secret(tok: str) -> bool:
    if len(tok) < 24:
        return False
    core = tok.rstrip("=")
    # Exclude pure hex (git commits 40 chars, sha256 64 chars, md5 32 chars) in any case
    if _HEX_RE.fullmatch(core):
        return False
    # Exclude UUIDs
    if len(core) == 36 and _UUID_RE.fullmatch(core):
        return False
    # Exclude tokens with a prefix followed by a hex digest of length >= 16 (e.g. branch-40hex)
    for sep in ("-", "_"):
        if sep in core:
            suffix = core.rsplit(sep, 1)[-1]
            if len(suffix) >= 16 and _HEX_RE.fullmatch(suffix):
                return False
    # Exclude tokens containing __ or more than 2 underscores/hyphens
    if "__" in tok or (tok.count("_") + tok.count("-")) > 2:
        return False
    # Require upper, lower, and digits all present, with at least 4 digits
    has_upper = any("A" <= c <= "Z" for c in tok)
    has_lower = any("a" <= c <= "z" for c in tok)
    digit_count = sum(1 for c in tok if "0" <= c <= "9")
    if not (has_upper and has_lower and digit_count >= 4):
        return False
    # Shannon entropy >= 4.25
    if shannon_entropy(tok) < 4.25:
        return False
    # High character-class transitions (at least 40% of adjacent character pairs change class)
    transitions = sum(
        1 for i in range(len(tok) - 1) if _char_class(tok[i]) != _char_class(tok[i + 1])
    )
    if (transitions / (len(tok) - 1)) < 0.40:
        return False
    return True


# ── Markers ───────────────────────────────────────────────────────────────────

# Every class this module writes. A custom rule adds CUSTOM:<NAME>.
CLASS_NAMES = (
    "ANTHROPIC_KEY", "API_KEY", "AWS_KEY", "AWS_SECRET", "BEARER_TOKEN", "CLI_PASSWORD",
    "DSN_CREDENTIAL", "GCP_API_KEY", "GITHUB_TOKEN", "HIGH_ENTROPY", "JWT", "PEM_PRIVATE_KEY",
    "SLACK_TOKEN", "URI_CREDENTIAL",
)
_MARKERS = {name: f"[REDACTED:{name}]" for name in CLASS_NAMES}

# A finished marker (card #2213): a class from above and its bracket right behind it, or the
# plain "[REDACTED]" of other tools, which has nothing inside. The sender writes the text, so
# an open marker or one with another name protects nothing. A custom name is short, so that no
# usual random value fits in, and must not hide a key.
_AWS_IN_NAME = r"[A-Z0-9_]*A[KS]IA[0-9A-Z]{16}"
_AFTER_BRACKET = (  # (?-i: ...) because some rules ignore case and a class name does not
    "(?-i:REDACTED(?::(?:" + "|".join(CLASS_NAMES)
    + rf"|CUSTOM:(?!{_AWS_IN_NAME})[A-Z0-9_]{{1,32}}))?\])"
)
_FINISHED = rf"(?:\[{_AFTER_BRACKET})"
FINISHED_MARKER_RE = re.compile(_FINISHED)
# In front of a value: either no finished marker, or finished markers with more behind them.
# Then only the rest is cut. Up to three closing signs at the end of the word are no rest.
_BEFORE_VALUE = (
    rf"(?:{_FINISHED}+(?!{_FINISHED})(?![.,;:!?)\]}}'\"`>*]{{0,3}}(?:\s|$))|(?!{_FINISHED}))"
)


# ── Patterns ──────────────────────────────────────────────────────────────────

_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL,
)
_PEM_END_RE = re.compile(r"-----END [A-Z0-9 ]*PRIVATE KEY-----")

# Known secret patterns
_GITHUB_RE = re.compile(r"\b(?:gh[opusr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")
_ANTHROPIC_RE = re.compile(r"\bsk-ant-[A-Za-z0-9\-_]{8,}\b")
_OPENAI_RE = re.compile(r"\bsk-(?!ant-)(?:proj-|svcacct-)?[A-Za-z0-9\-_]{16,}\b")
_XAI_RE = re.compile(r"\bxai-[A-Za-z0-9\-_]{16,}\b")
_GCP_RE = re.compile(r"\bAIza[0-9A-Za-z\-_]{35}\b")
_GCP_FINAL_RE = re.compile(
    r"(?:\bAIza[0-9A-Za-z\-_]{34}(?:-|[0-9A-Za-z_](?![0-9A-Za-z_]))"
    r"|(?<=[0-9A-Za-z_])AIza[0-9A-Za-z\-_]{34}[0-9A-Za-z_](?![0-9A-Za-z_])"
    r"|(?<=\w)AIza[0-9A-Za-z\-_]{34}-)"
)
_SLACK_RE = re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{8,}\b")
_AWS_KEY_RE = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")
_AWS_SECRET_RE = re.compile(
    r"(?i)\b(aws_secret_access_key|aws_session_token)\b(\s*[:=]\s*)(['\"]?)[A-Za-z0-9/+=]{20,}\3"
)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_\-]{4,}\.eyJ[A-Za-z0-9_\-]{4,}(?:\.[A-Za-z0-9_\-]{4,})?\b")
_JWT_LONG_DASH_RE = re.compile(r"-eyJ[A-Za-z0-9_\-]{36,}")
_JWT_ONCE_RE = re.compile(
    r"(?<![A-Za-z0-9_\-])(?=([A-Za-z0-9_\-]*?)\beyJ)\1"
    r"eyJ[A-Za-z0-9_\-]{4,}\.eyJ[A-Za-z0-9_\-]{4,}(?:\.[A-Za-z0-9_\-]{4,})?\b"
)
# A JWT after a written-out \n, \r or \t. Each start needs a backslash, which no JWT
# contains, so no character is scanned from two starts.
_JWT_AFTER_ESCAPE_RE = re.compile(
    r"eyJ(?<=\\[nrt]eyJ)[A-Za-z0-9_\-]{4,}\.eyJ[A-Za-z0-9_\-]{4,}(?:\.[A-Za-z0-9_\-]{4,})?"
)
# A JWT after "_", as in an id. One attempt per run, as in _JWT_ONCE_RE.
_JWT_AFTER_UNDERSCORE_RE = re.compile(
    r"(?<![A-Za-z0-9_\-])(?=([A-Za-z0-9_\-]*?_)eyJ)\1"
    r"eyJ[A-Za-z0-9_\-]{4,}\.eyJ[A-Za-z0-9_\-]{4,}(?:\.[A-Za-z0-9_\-]{4,})?"
)
# Such a JWT after "key=": the value ends at the first dot, so only the head is cut there. This
# replaces a marker, so it belongs to that rule and not to the added passes.
_JWT_REST_RE = re.compile(
    r"\[REDACTED:HIGH_ENTROPY\](\.eyJ[A-Za-z0-9_\-]{4,}(?:\.[A-Za-z0-9_\-]{4,})?)"
)
_BEARER_RE = re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9\-._~+/]{12,}=*")

# URI & DSN credentials
_URI_SCHEME_RE = re.compile(
    r"\b([a-zA-Z][a-zA-Z0-9+.\-]*://[^/\s:@]+:" + _BEFORE_VALUE + r")([^@\s/]+)(@[^\s/]+)"
)
_URI_SCHEME_LONG_RUN_RE = re.compile(r"(?<![a-zA-Z0-9+.\-])[a-zA-Z0-9+.\-]{128,}")
_URI_SCHEME_START_RE = re.compile(r"\b[a-zA-Z]")
_URI_SCHEME_MASK_TRANS = str.maketrans("+.-", "000")
_URI_SCHEMELESS_RE = re.compile(
    # Not the name inside a finished marker.
    rf"(?<![a-zA-Z0-9/._\-:])(?!(?<=\[){_AFTER_BRACKET})([a-zA-Z0-9._\-]+:" + _BEFORE_VALUE
    + r")([^@\s:/]{2,})(@(?:localhost|(?:[a-zA-Z0-9\-]+\.)+[a-zA-Z]{2,}|\d{1,3}(?:\.\d{1,3}){3})(?::\d+)?)\b"
)
_DSN_KEY_VALUE_RE = re.compile(
    r"(?i)(?<![a-zA-Z0-9_])(?<!--)(password|passwd|pwd|api[_-]?key|auth[_-]?token|access[_-]?token|mesh_gateway_token|pgpassword|rediscli_auth|client_secret|secret)\b(\s*[:=]\s*)(['\"]?)(" + _BEFORE_VALUE + r")([^\s'\"&;,)]+)\3"
)

# A bare key name with its separator, glued to a -p value: "-pPASSWORD=".
# Card #2222: the command-line layer runs before the assignment layer, so it
# cuts only "PASSWORD=" and the value behind it stays when nothing recognises
# it without the name. The keywords mirror _SECRET_ASSIGN_RE on purpose: the
# DSN layer would cut any word behind an unglued key (even "shop"), but here
# the key is already gone, so only a secret-looking value may follow.
_BARE_KEY_WORDS = ("token", "secret", "key", "pass", "cred", "auth", "private")
_BARE_KEY_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_")
# What may stand between a glued key name and its value on the same line. The
# value must end at a blank or at the end of the text: leaving a `;` or `|`
# glued to the new marker would let a second run cut it as a value.
_AFTER_KEY_RE = re.compile(r"[ \t\r]+([^\s;|]+)(?=\s|$)")

# CLI passwords: program -> (its name, its flag up to the value and the value). A quoted value
# may hold blanks. The limit of 200 keeps a stray quote from taking the rest of a long line.
# The marks of _CLI_MARKS do not count.
_M = r"[\x1c-\x1f]*"
_CLI_VALUE = (
    rf"((?:'{_M}(?:[^'\n\x1c-\x1f]{_M}){{0,200}}'"
    rf'|"{_M}(?:(?:\\.|[^"\\\n\x1c-\x1f]){_M}){{0,200}}")\S*|\S+)'
)
_CLI_PROGRAMS = {
    "mysql": (r"mysql(?:dump|admin)?", rf"(?:-p|--password(?:=|\s+)){_BEFORE_VALUE}{_CLI_VALUE}"),
    "docker": (r"docker\s+login", rf"(?:-p|--password)(?:=|\s+)(?!-){_BEFORE_VALUE}{_CLI_VALUE}"),
    "sshpass": (r"sshpass", rf"-p\s*{_BEFORE_VALUE}{_CLI_VALUE}"),
    # Here the quote stands before the user: -u 'user:pass word'
    "curl": (r"curl", r"(?:-u|--user)\s+(?:(?P<q>['\"])(?=\S))?"
             # The user up to the colon, or up to a finished marker with more behind it.
             + rf"(?:(?:{_FINISHED}|(?!{_FINISHED})[^:\s])+:|(?:(?!{_FINISHED})[^:\s])*(?={_FINISHED}(?!{_FINISHED}*:)))"
             + _BEFORE_VALUE
             + rf"((?(q){_M}(?:[^\n\x1c-\x1f]{_M}){{0,200}}?(?P=q)\S*|(?!))|\S+)"),
}
# Other layers may cut the name of a program with a value: secret=$(mysql -p..., or a key glued to
# it. So before them a mark of control characters goes behind each name. They count as blanks, so
# no value takes them in. A mark right behind a marker stands for a name that was cut.
_CLI_MARK_OF = {"mysql": "\x1c", "docker": "\x1d", "sshpass": "\x1e\x1c", "curl": "\x1e\x1d"}
_CLI_MARKS = {mark: name for name, mark in _CLI_MARK_OF.items()}
_CLI_MARK = "(?:" + "|".join(_CLI_MARKS) + ")"
# The same four characters in the sent text stand behind \x1f, spelled with usual blanks.
_ESCAPES = {ord(own): "\x1f" + blank for own, blank in zip("\x1c\x1d\x1e\x1f", "\t\v\f\r")}
_UNESCAPED = {escape: chr(own) for own, escape in _ESCAPES.items()}
_MARK_OR_ESCAPE_RE = re.compile(rf"{_CLI_MARK}|\x1f[\t\v\f\r]")
_CLI_NAME_RE = re.compile(
    "(?:" + "|".join(f"(?P<{name}>{command})" for name, (command, _) in _CLI_PROGRAMS.items()) + r")(?=\s)"
)
_CLI_EVENT_RE = re.compile(  # no \b in front: a key or a word may be glued to the name
    r"(?:" + "|".join(f"(?P<{name}>{command})" for name, (command, _) in _CLI_PROGRAMS.items())
    + r")(?=\s)|(?<=\s)(?P<flag>--password|--user|-p|-u)|(?P<end>[\n;|])"
    + rf"|(?<=\])(?P<marks>{_CLI_MARK}+|\s+login{_CLI_MARK_OF['docker']})"
)
_CLI_FLAG_RES = {name: re.compile(flag) for name, (_, flag) in _CLI_PROGRAMS.items()}
_SPACE_RE = re.compile(r"\s*")

# Shannon entropy secret-assignment
_SECRET_ASSIGN_RE = re.compile(
    # The lookahead takes the whole name once; "\1" cannot give a part of it back.
    r"(?i)\b(?=[a-z0-9_]*(?:token|secret|key|pass|cred|auth|private))(?=([a-z0-9_]+))\1\b(\s*[:=]\s*)(['\"]?)([A-Za-z0-9/+=\-_]{16,})\3"
)

# Standalone high-entropy secret token candidates: '=' only at trailing padding
_STANDALONE_CANDIDATE_RE = re.compile(
    r"(?<![A-Za-z0-9/+\-_/.])([A-Za-z0-9/+\-_]{24,}=*)(?![A-Za-z0-9/+\-_/.])"
)

# A 43-character url-safe value with up to 20 characters glued to it. Longer runs and
# "+", "/" or "=" are base64 data, "SHA256:" is an SSH fingerprint, "_Z" a C++ symbol.
_URLSAFE_RUN_RE = re.compile(
    r"(?<![A-Za-z0-9/+\-_/.])(?<!SHA256:)(?!_Z)([A-Za-z0-9_-]{43,63})"
    r"(?:(?![A-Za-z0-9/+\-_/.=])|(?==[A-Za-z0-9/+\-_])"
    # A full stop that ends a sentence, not a dot in a path, host name or file name.
    r"|(?=\.(?:\s|\Z|[\"'`”’»)\]}>]|\\+[nr\"'])))"
)
# The pieces of a run: a hex id, a word, capitals or a number, with the separators before it.
_RUN_PIECE_RE = re.compile(r"([-_]*)(?:[0-9a-fA-F]{7,}|[A-Z]?[a-z]+|[A-Z]+|[0-9]+)")

# A new start follows a word character. Check the left context after the
# literal prefix so the regex can skip to a possible prefix first.
_GLUED_PROVIDER_RE = re.compile(
    _FINISHED +
    r"|g(?:(?<=\wg)ithub_pat_|h(?:(?<=\wgh)(?<![a-zA-Z]gh)|(?<=\\[nrt]gh))[opusr]_)"
    r"(?P<GITHUB_TOKEN>[A-Za-z0-9_]{20,})"
    r"|sk-(?<=\wsk-)(?:"
    r"ant-(?:(?=(?:api03|admin01|sid01)-)|(?<![a-zA-Z]sk-ant-)|(?<=\\[nrt]sk-ant-))"
    r"(?P<ANTHROPIC_KEY>[A-Za-z0-9_-]{8,})"
    r"|(?:(?:proj-|svcacct-)|(?<![a-zA-Z0-9]sk-)|(?<=\\[nrt]sk-))(?!ant-)(?P<API_KEY>[A-Za-z0-9_-]{16,}))"
    r"|xai-(?:(?<=\wxai-)(?<![a-zA-Z]xai-)|(?<=\\[nrt]xai-))(?P<XAI_KEY>[A-Za-z0-9_-]{16,})"
    r"|AIza(?<=\wAIza)(?P<GCP_API_KEY>[A-Za-z0-9_-]{35})"
    r"|xox(?:(?<=\wxox)(?<![a-zA-Z]xox)|(?<=\\[nrt]xox))[baprs]-(?P<SLACK_TOKEN>[A-Za-z0-9-]{8,})"
    r"|A[KS]IA(?:(?<=\wA[KS]IA)(?<![a-zA-Z]A[KS]IA)|(?<=\\[nrt]A[KS]IA))(?P<AWS_KEY>[A-Z0-9]{16})"
)
# Every versioned form named in Anthropic's documentation or in its Claude Code client.
# A pattern of its own: in the one above, its body could take in a key that is cut today.
_GLUED_ANTHROPIC_RE = re.compile(
    _FINISHED +
    r"|sk-(?<=\wsk-)ant-(?=(?:api|admin|sid|oat|ort|apst)[0-9]{2}-)(?P<ANTHROPIC_KEY>[A-Za-z0-9_-]{8,})"
)
_GLUED_PROVIDER_PREFIXES = (
    "sk-", "ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_", "xai-", "AIza", "xox", "AKIA", "ASIA",
)


def _replace_glued_provider_keys(text: str, pattern=_GLUED_PROVIDER_RE) -> str:
    if not any(prefix in text for prefix in _GLUED_PROVIDER_PREFIXES):
        return text

    parts: list[str] = []
    copied_until = 0
    for match in pattern.finditer(text):
        label = match.lastgroup
        if label is None:  # An existing marker, not a key.
            continue
        start, end = match.span()
        # Consume a variable-length body once even if the right edge disqualifies
        # it. A boundary inside the regex can retry every start in a long run.
        if end < len(text) and (text[end].isalnum() or text[end] == "_"):
            continue
        if label == "XAI_KEY":
            label = "API_KEY"
        parts.extend((text[copied_until:start], _MARKERS[label]))
        copied_until = end
    if not parts:
        return text
    parts.append(text[copied_until:])
    return "".join(parts)


def _marker_for(run: str, otherwise: str = _MARKERS["HIGH_ENTROPY"]) -> str:
    """The marker for a run that is cut whole: the class of each known key inside it, if any.

    secret_guard lets an id pass if HIGH_ENTROPY is all it finds, so no known key may get it.
    """
    named = _replace_glued_provider_keys(_replace_glued_provider_keys(run), _GLUED_ANTHROPIC_RE)
    return "".join(re.findall(r"\[REDACTED:\w+\]", named)) or otherwise


def _custom_name(name) -> str:
    safe_name = re.sub(r"[^A-Za-z0-9]", "_", str(name)).upper()[:32]
    if re.match(_AWS_IN_NAME, safe_name):
        return "UNNAMED"  # no error: a caller that fails open would let the text through
    return safe_name


def _normalize_custom_rules(custom_rules) -> list[tuple[str, re.Pattern]]:
    rules: list[tuple[str, re.Pattern]] = []
    if custom_rules:
        if not isinstance(custom_rules, (list, tuple)):
            raise ValueError(f"custom_rules must be a list or tuple, got {type(custom_rules).__name__}")
        for item in custom_rules:
            if isinstance(item, (list, tuple)) and len(item) == 2:
                name, pat = item[0], item[1]
            elif isinstance(item, dict) and "name" in item and "pattern" in item:
                name, pat = item["name"], item["pattern"]
            else:
                raise ValueError(f"Invalid custom redaction rule: {item!r}")
            if not str(name).strip():
                raise ValueError(f"Custom rule name cannot be empty: {item!r}")
            safe_name = _custom_name(name)
            if isinstance(pat, str):
                pat = re.compile(pat)
            rules.append((safe_name, pat))

    env_rules = os.environ.get("SWARPH_REDACT_CUSTOM_RULES")
    if env_rules:
        parsed = json.loads(env_rules)
        if not isinstance(parsed, list):
            raise ValueError("SWARPH_REDACT_CUSTOM_RULES must be a JSON list")
        for item in parsed:
            if isinstance(item, (list, tuple)) and len(item) == 2:
                name, pat = item[0], item[1]
            elif isinstance(item, dict) and "name" in item and "pattern" in item:
                name, pat = item["name"], item["pattern"]
            else:
                raise ValueError(f"Invalid custom redaction rule in SWARPH_REDACT_CUSTOM_RULES: {item!r}")
            if not str(name).strip():
                raise ValueError(f"Custom rule name cannot be empty: {item!r}")
            safe_name = _custom_name(name)
            if isinstance(pat, str):
                pat = re.compile(pat)
            rules.append((safe_name, pat))
    return rules


def _replace_secret_assignment(m: re.Match) -> str:
    key = m.group(1)
    sep = m.group(2)
    quote = m.group(3)
    val = m.group(4)
    val_lower = val.lower()
    if any(p in val_lower for p in _SAFE_PLACEHOLDERS):
        return m.group(0)
    # Exempt ANY pure hex value of length >= 16 (in lower, upper, or mixed case) and UUIDs
    if len(val) >= 16 and _HEX_RE.fullmatch(val):
        return m.group(0)
    if len(val) == 36 and _UUID_RE.fullmatch(val):
        return m.group(0)
    if shannon_entropy(val) >= 3.6:
        return f"{key}{sep}{quote}{_marker_for(val)}{quote}"
    return m.group(0)


def _is_secret_like(key: str, tok: str) -> bool:
    """True if the assignment layer would cut `key= tok` (card #2222).

    Only the assignment gates are reused, never the DSN ones: behind an
    unglued key the DSN layer cuts any word (even a database name), but here
    the key is already gone, so a plain word must stay. A `user:secret` token
    is judged by its secret part, for `curl --user bob:<secret>`.
    """
    cands = {tok}
    if ":" in tok:
        cands.add(tok.rsplit(":", 1)[-1])
    cands.discard("")
    for cand in cands:
        m = _SECRET_ASSIGN_RE.match(f"{key}= {cand}")
        if m is not None and _replace_secret_assignment(m) != m.group(0):
            return True
    return False


def _needs_cli_rescue(key: str, tok: str) -> bool:
    """True if `tok` behind a glued key name needs the command line to cut it.

    The value is rescued only when nothing later recognises it without the
    name: when a standalone or urlsafe pass would cut it on its own, that pass
    keeps doing so, so classes and idempotence do not change there.
    """
    cands = {tok}
    if ":" in tok:
        cands.add(tok.rsplit(":", 1)[-1])
    cands.discard("")
    if any(_is_standalone_secret(cand) or _holds_urlsafe_token(cand) for cand in cands):
        return False
    return _is_secret_like(key, tok)


def _extend_over_glued_key(text: str, start: int, end: int) -> int:
    """Lengthen a -p value over the secret behind a glued key name, if any.

    In `mysql -pPASSWORD= <secret>` the -p value is only `PASSWORD=`; the
    secret behind it is cut here when it looks like a secret and would
    otherwise stay. Tokens starting with `[` (a marker the earlier layers cut
    or shield) or `-` (a flag the walker still needs) are left alone, as is a
    quoted key name. A second run changes nothing: the value is one marker.
    """
    value = text[start:end]
    if not value.endswith("="):
        return end
    name = value[:-1]
    # Shorter than any keyword, or longer than any plausible key name: the
    # length bound only skips what the old code kept anyway.
    if len(name) < 3 or len(name) > 64:
        return end
    if not all(c in _BARE_KEY_CHARS for c in name):
        return end
    if not any(word in name.lower() for word in _BARE_KEY_WORDS):
        return end
    m = _AFTER_KEY_RE.match(text, end)
    if m is None:
        return end
    tok = m.group(1)
    if tok[0] in "[-":
        return end
    if not _needs_cli_rescue(name, tok):
        return end
    return m.end(1)


# Exact flag tokens the key=value layer must not eat (card #2222): behind
# them may stand the value the command-line layer would cut, as in
# `mysql --password=PASSWORD= --password <secret>`. Short flags are only
# spared where a blank behind them takes a value: `mysql -p` prompts instead,
# so only docker and sshpass count for `-p`; `-u` needs its `user:` form.
_DSN_KEPT_FLAGS = {
    "--password": ("mysql", "docker"),
    "--user": ("curl",),
    "-p": ("docker", "sshpass"),
    "-u": ("curl",),
}
_PROGRAM_TAIL_RE = re.compile(r"[\n;|]")
_PROGRAM_NAME_RE = re.compile(r"mysql(?:dump|admin)?|docker\s+login|sshpass|curl")


def _dsn_flag_is_live(text: str, m: re.Match) -> bool:
    """True if a key=value match ate a live command-line flag (card #2222)."""
    value = m.group(5)
    programs = _DSN_KEPT_FLAGS.get(value)
    if programs is None:
        return False
    tail = _PROGRAM_TAIL_RE.split(text[: m.start()])[-1]
    found = _PROGRAM_NAME_RE.findall(tail)
    if not found:
        return False
    prog = found[-1]
    program = "mysql" if prog.startswith("mysql") else ("docker" if prog.startswith("docker") else prog)
    if program not in programs:
        return False
    tail_blanks = _AFTER_KEY_RE.match(text, m.end())
    if tail_blanks is None:
        return False
    tok = tail_blanks.group(1)
    if value == "-u" and ":" not in tok:
        return False
    return _needs_cli_rescue(m.group(1), tok)


def _replace_dsn_key_value(text: str) -> str:
    """Cut key=value pairs, but spare a live command-line flag (card #2222).

    The key=value layer runs before the command-line layer, so in
    `KEY= --password <secret>` it eats the second flag and the secret behind
    it stays. A bare flag is spared only when a program before it can use it
    and a secret-looking value stands behind it; otherwise the old behaviour
    (eating the flag) is kept, so no new text stays that an old one cut.
    """
    if "-p" not in text and "-u" not in text:
        return _DSN_KEY_VALUE_RE.sub(rf"\1\2\4{_MARKERS['DSN_CREDENTIAL']}", text)

    def _one(match: re.Match) -> str:
        if _dsn_flag_is_live(text, match):
            return match.group(0)
        return match.expand(rf"\1\2\4{_MARKERS['DSN_CREDENTIAL']}")

    return _DSN_KEY_VALUE_RE.sub(_one, text)


_SCHEMELESS_HOST = (
    r"@(?:localhost|(?:[A-Za-z0-9\-]+\.)+[A-Za-z]{2,}|\d{1,3}(?:\.\d{1,3}){3})(?::\d+)?"
)
_SCHEMELESS_USER = rf"[A-Za-z0-9._\-]+:{_BEFORE_VALUE}"


def _make_pair_pattern(u2: str, h2: str) -> "re.Pattern[str]":
    # Two schemeless addresses glued together, without a separator (card
    # #2222). The single pass cannot cut both: a greedy host swallows the
    # second user (`@db.examplebob`), or the second user swallows the first
    # host (`localhostbob:`), and the lookbehind blocks the neighbour in the
    # same run. A backreference pins the intended split: with the second user
    # (or host) fixed to the first, the greedy host must shrink to it.
    return re.compile(
        # The second address is consumed, not looked at: sub() replaces only
        # what the match spans, so a lookahead would leave the original
        # second address behind the new markers.
        # No pair starts right behind a marker or any other bracket: the
        # inside of `[REDACTED:HUNTER]` is no user, and a finished marker
        # needs no pair. The single pass still cuts what it always cut.
        rf"(?<![A-Za-z0-9/._\-:])(?<!\[)(?!(?<=\[){_AFTER_BRACKET})"
        rf"(?P<u1>{_SCHEMELESS_USER})(?P<p1>[^@\s:/]{{2,}})(?P<h1>{_SCHEMELESS_HOST})"
        rf"(?P<u2>{u2})(?P<p2>[^@\s:/]{{2,}})(?P<h2>{h2})\b"
    )


_GLUED_SCHEMELESS_PAIR_RES = (
    # Same user twice, then same host twice, then any glued pair at all.
    _make_pair_pattern(r"(?P=u1)", _SCHEMELESS_HOST),
    _make_pair_pattern(_SCHEMELESS_USER, r"(?P=h1)"),
    _make_pair_pattern(_SCHEMELESS_USER, _SCHEMELESS_HOST),
)
# A glued pair needs `@host` directly followed by the next user and colon.
# One cheap scan rejects the common texts before the three patterns run.
_PAIR_HINT_RE = re.compile(r"@[^@\s:]+:")


def _replace_schemeless_pair(text: str) -> str:
    def _one(m: re.Match) -> str:
        return (
            f"{m['u1']}{_MARKERS['URI_CREDENTIAL']}{m['h1']}"
            f"{m['u2']}{_MARKERS['URI_CREDENTIAL']}{m['h2']}"
        )

    for pattern in _GLUED_SCHEMELESS_PAIR_RES:
        text = pattern.sub(_one, text)
    return text


def _replace_schemeless(text: str) -> str:
    """Cut schemeless address passwords, pairs of glued ones included.

    Three or more glued addresses are out of scope: after the first pair the
    third user starts inside a word character, which no pass distinguishes
    from a single longer user, so it waits for a second run like before.
    """
    if text.count("@") >= 2 and _PAIR_HINT_RE.search(text) is not None:
        text = _replace_schemeless_pair(text)
    return _URI_SCHEMELESS_RE.sub(rf"\1{_MARKERS['URI_CREDENTIAL']}\3", text)


# Two AWS keys glued together, without a separator (card #2222). A single key
# needs word boundaries on both sides, so of `AKIA....AKIA....` the first
# misses its end and the second misses its start. When the second half starts
# with AKIA or ASIA and ends at a boundary, cutting both as keys is as safe as
# cutting one: a lone key glued to other capitals still stays, as before.
_GLUED_AWS_PAIR_RE = re.compile(
    r"\b((?:AKIA|ASIA)[0-9A-Z]{16}(?:(?:AKIA|ASIA)[0-9A-Z]{16})+)\b"
)


# Urlsafe-run characters for the pair preemption check below.
_RUN_URLSAFE_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"
)
def _pair_in_urlsafe_run(text: str, start: int, end: int) -> bool:
    """True if a glued pair sits in a run the urlsafe pass cuts (card #2222)."""
    s, e = start, end
    while s > 0 and text[s - 1] in _RUN_URLSAFE_CHARS:
        s -= 1
    while e < len(text) and text[e] in _RUN_URLSAFE_CHARS:
        e += 1
    return 43 <= e - s <= 63 and _holds_urlsafe_token(text[s:e])


# A 43 to 63 character urlsafe run directly before a glued AWS pair,
# glued with `=`: `run=AKIA....AKIA....`. The urlsafe pass cuts the run
# through the `=A`, but only while the pair still stands behind the `=`.
# The provider pass cuts the second key first (so the single pass cuts the
# first), and then the `=` stands before a marker and the run is stranded.
# The run is cut here, before the provider pass, exactly as the urlsafe
# pass would cut it: same length bounds, same left edge, same holds check,
# same marker. A shorter run, or one that holds no token, still waits for
# the later passes like before.
_LEFT_RUN_BEFORE_PAIR_RE = re.compile(
    r"(?<![A-Za-z0-9/+\-_/.])([A-Za-z0-9_-]{43,63})="
    r"(?=(?:AKIA|ASIA)[0-9A-Z]{16}(?:(?:AKIA|ASIA)[0-9A-Z]{16})+\b)"
)


def _cut_runs_before_pairs(text: str) -> str:
    if "AKIA" not in text and "ASIA" not in text:
        return text
    parts: list[str] = []
    copied_until = 0
    for m in _LEFT_RUN_BEFORE_PAIR_RE.finditer(text):
        if not _holds_urlsafe_token(m.group(1)):
            continue
        parts.extend((text[copied_until:m.start(1)], _marker_for(m.group(1)) + "="))
        copied_until = m.end(1) + 1
    if not parts:
        return text
    parts.append(text[copied_until:])
    return "".join(parts)


def _left_secret_tail(text: str, start: int, floor: int) -> tuple[int, str] | None:
    """A secrety tail glued to the left of a pair, if any.

    A tail the standalone or urlsafe pass would cut once the pair is gone
    (``[`` behind it instead of a letter) is cut here, in the same run:
    otherwise the second run cuts it and the filter is not idempotent.
    Only what the later passes would cut on their own is taken, so no new
    text is cut that a second run would keep. The tail never reaches back
    into an earlier cut (``floor``).
    """
    # The span starts at `floor`, so it can never reach back into an
    # earlier cut; left of `floor` the later passes see a fresh marker,
    # whose `]` satisfies the lookbehind exactly like the string start.
    tail = text[floor:start] + "]"
    for pattern, holds in (
        (_STANDALONE_CANDIDATE_RE, _is_standalone_secret),
        (_URLSAFE_RUN_RE, _holds_urlsafe_token),
    ):
        for m in pattern.finditer(tail):
            if m.end(1) != len(tail) - 1:
                continue
            if holds(m.group(1)):
                return floor + m.start(1), _marker_for(m.group(1))
            break
    return None


def _right_secret_tail(text: str, end: int, stop: int) -> tuple[int, str] | None:
    """A secrety tail glued to the right of a pair, if any.

    A tail the standalone or urlsafe pass would cut once the pair is gone
    (``]`` behind it instead of a letter) is cut here, in the same run:
    otherwise the second run cuts it and the filter is not idempotent.
    Only what the later passes would cut on their own is taken, so no new
    text is cut that a second run would keep. The tail never reaches into
    the next pair (``stop``).
    """
    truncated = stop < len(text)
    tail = "]" + text[end:stop]
    for pattern, holds in (
        (_STANDALONE_CANDIDATE_RE, _is_standalone_secret),
        (_URLSAFE_RUN_RE, _holds_urlsafe_token),
    ):
        # The `]` stands for the fresh marker: the later passes scan the
        # same tail behind the same boundary, so their leftmost match is
        # this one. (`match` cannot be used: group 1 starts behind `]`.)
        m = next(pattern.finditer(tail), None)
        if m is None or m.start(1) != 1:
            continue
        if truncated and m.end(1) - 1 == len(tail) - 1:
            # The candidate runs up to `stop`: it may continue behind it,
            # so the right edge the later passes would see is unknown.
            return None
        if holds(m.group(1)):
            return end + m.end(1) - 1, _marker_for(m.group(1))
    return None


def _replace_glued_keys(text: str) -> str:
    """Cut glued provider keys, then glued AWS pairs (card #2222).

    The pair pass runs right after the provider pass, so a pair an earlier
    layer already cut (a key=value slot, a command-line flag, a standalone
    run) is gone before this sees it. Only a pair inside a longer run the
    urlsafe pass cuts is left to it: relabeling there would preempt its
    HIGH_ENTROPY cut, so that cut stays exactly as before. The single-key
    pass runs again last: behind a cut neighbour a leftover key gains the
    boundary it missed, so glued triples finish in one run as well.

    Cutting the pair frees both neighbours' boundaries, so a secrety run
    glued to either side is cut with it (on its own merits, exactly as the
    later passes would cut it). A run before the pair joined with ``=`` is
    cut even earlier, before the provider pass, because only the still
    standing pair lets the urlsafe pass see it.
    """
    text = _cut_runs_before_pairs(text)
    text = _replace_glued_provider_keys(text)
    if "AKIA" in text or "ASIA" in text:
        matches = list(_GLUED_AWS_PAIR_RE.finditer(text))
        parts: list[str] = []
        copied_until = 0
        for i, m in enumerate(matches):
            if m.start(1) < copied_until:
                continue
            if _pair_in_urlsafe_run(text, m.start(1), m.end(1)):
                continue
            start, end = m.start(1), m.end(1)
            prefix = ""
            left = _left_secret_tail(text, start, copied_until)
            if left is not None:
                start, prefix = left
            suffix = ""
            stop = matches[i + 1].start(1) if i + 1 < len(matches) else len(text)
            right = _right_secret_tail(text, end, stop)
            if right is not None:
                end, suffix = right
            parts.extend((
                text[copied_until:start],
                prefix + _MARKERS["AWS_KEY"] * (len(m.group(1)) // 20) + suffix,
            ))
            copied_until = end
        if parts:
            parts.append(text[copied_until:])
            text = "".join(parts)
        text = _AWS_KEY_RE.sub(_MARKERS["AWS_KEY"], text)
    return text


def _replace_private_keys(text: str) -> str:
    """Look only up to the last END: behind it every BEGIN would search the whole rest."""
    last = 0
    for end in _PEM_END_RE.finditer(text):
        last = end.end()
    return _PEM_RE.sub(_MARKERS["PEM_PRIVATE_KEY"], text[:last]) + text[last:]


def _replace_custom(text: str, rules) -> tuple[str, list[tuple[int, str]]]:
    """Apply the custom rules. Also return where in the new text the names of programs end.

    A custom pattern may ask for anything, so it sees the text as it was sent, without marks. If
    it cuts the name of a program, the place is behind its marker.
    """
    names = [(m.end(), m.lastgroup) for m in _CLI_NAME_RE.finditer(text)]
    for safe_name, pat in rules:
        marker = f"[REDACTED:CUSTOM:{safe_name}]"
        parts: list[str] = []
        moved: list[tuple[int, str]] = []
        copied_until = length = done = 0
        for m in pat.finditer(text):
            while done < len(names) and names[done][0] < m.start():
                moved.append((names[done][0] - copied_until + length, names[done][1]))
                done += 1
            parts.extend((text[copied_until:m.start()], marker))
            length += m.start() - copied_until + len(marker)
            copied_until = m.end()
            while done < len(names) and names[done][0] <= m.end():
                moved.append((length, names[done][1]))
                done += 1
        if parts:
            names = moved + [(pos - copied_until + length, name) for pos, name in names[done:]]
            text = "".join(parts) + text[copied_until:]
    return text, names


def _set_marks(text: str, names: list[tuple[int, str]]) -> str:
    parts: list[str] = []
    copied_until = 0
    for pos, name in names:
        # A custom rule may have cut the blank behind the name. A mark there would part a word.
        if text[pos:pos + 1].isspace() or text.startswith("-", pos):
            parts.extend((text[copied_until:pos].translate(_ESCAPES), _CLI_MARK_OF[name]))
            copied_until = pos
    return "".join(parts) + text[copied_until:].translate(_ESCAPES)


def _remove_marks(text: str) -> str:
    return _MARK_OR_ESCAPE_RE.sub(lambda m: _UNESCAPED.get(m[0], ""), text)


def _replace_cli_passwords(text: str) -> str:
    """Cut every password on a command line, in one walk from left to right.

    A flag belongs to a program if between them stands no newline, ";" or "|", but for a
    newline right after the program or right before the flag. A sign inside a value that is
    cut does not end the command.
    """
    if not any(word in text for word in (*_CLI_PROGRAMS, *_CLI_MARKS)):
        return text
    first: dict[str, int] = {}  # open command -> where its first word starts
    last_flag: dict[str, int] = {}  # command that ended at a newline -> the one flag it still has
    cuts: list[tuple[int, int]] = []
    cut_until = 0
    for event in _CLI_EVENT_RE.finditer(text):
        kind, pos = event.lastgroup, event.start()
        if kind == "end":
            if pos < cut_until:
                continue
            for name, word in list(first.items()):
                if pos >= word:
                    del first[name]
                    if text[pos] == "\n":
                        last_flag[name] = _SPACE_RE.match(text, pos).end()
        elif kind == "marks":
            for mark in re.findall(_CLI_MARK, event["marks"]):
                first[_CLI_MARKS[mark]] = _SPACE_RE.match(text, event.end()).end()
        elif kind != "flag":
            first[kind] = _SPACE_RE.match(text, event.end()).end()
        else:
            for name, flag_re in _CLI_FLAG_RES.items():
                if last_flag.get(name) == pos:
                    first[name] = pos
                if name not in first or name == "sshpass" and first[name] != pos:
                    continue
                m = flag_re.match(text, pos)
                if m is not None:
                    start, end = m.span(m.lastindex)
                    end = _extend_over_glued_key(text, start, end)
                    cuts.append((start, end))
                    cut_until = max(cut_until, end)
    parts: list[str] = []
    copied_until = 0
    for start, end in sorted(cuts):
        if start >= copied_until:
            parts.extend((text[copied_until:start], _MARKERS["CLI_PASSWORD"]))
        copied_until = max(copied_until, end)
    return "".join(parts) + text[copied_until:]


def _replace_jwts(text: str) -> str:
    # Every regex pass receives at most 1 * len(text) characters: either text
    # directly or `masked`, where each 4-char "-eyJ" -> "-eYJ" substitution is
    # strictly length-preserving (len(masked) == len(text)). Sparse multi-"-eyJ"
    # inputs mask 2nd+ "-eyJ" inside [start + 4 : end] and slice output directly
    # from the original `text` using `_JWT_RE.finditer(masked)` spans, so
    # pre-existing "eYJ" and Unicode backtracks need no tag search or restore.
    # Dense multi-"-eyJ" inputs (>50% of text in long multi-"-eyJ" runs)
    # delegate directly to `_JWT_ONCE_RE` (one attempt per maximal base64url
    # run, zero full-string copy, exact 1 * len(text) input).
    if ".eyJ" not in text:
        return text
    if "-eyJ" not in text:
        return _JWT_RE.sub(_MARKERS["JWT"], text)
    runs: list[tuple[int, int]] = []
    append_run = runs.append
    find = text.find
    masked_chars = 0
    dense_limit = len(text) >> 1
    for m in _JWT_LONG_DASH_RE.finditer(text):
        start = m.start()
        end = m.end()
        if find("-eyJ", start + 4, end) == -1:
            continue
        masked_chars += end - start
        if masked_chars > dense_limit:
            return _JWT_ONCE_RE.sub(lambda match: match[1] + _MARKERS["JWT"], text)
        append_run((start, end))
    if not runs:
        return _JWT_RE.sub(_MARKERS["JWT"], text)
    parts: list[str] = []
    append = parts.append
    copied_until = 0
    for start, end in runs:
        append(text[copied_until:start + 4])
        append(text[start + 4:end].replace("-eyJ", "-eYJ"))
        copied_until = end
    append(text[copied_until:])
    masked = "".join(parts)
    out_parts: list[str] = []
    out_append = out_parts.append
    out_pos = 0
    for m in _JWT_RE.finditer(masked):
        out_append(text[out_pos:m.start()])
        out_append(_MARKERS["JWT"])
        out_pos = m.end()
    out_append(text[out_pos:])
    return "".join(out_parts)


def _replace_scheme_credentials(text: str) -> str:
    """Redact URI userinfo passwords in linear time on multi-start scheme runs.

    Scans maximal ``[a-zA-Z0-9+.\\-]`` runs of length >= 128 anchored by a
    negative lookbehind so shorter runs never re-scan. Any run with a separator
    (``+``, ``.``, ``-``) in ``[rstart, rend - 1)`` is checked with a
    run-bounded ``\\b[a-zA-Z]`` search; when another separator lies in
    ``[first_start + 1, rend - 1)``, translating ``+.-`` to ``0`` across
    ``[first_start + 1, rend - 1)`` leaves exactly one ``\\b[a-zA-Z]`` start in
    the maximal run (strictly ``O(N)`` with identical leftmost-first matches,
    identical group spans, and ``len(masked) == len(text)``) and slices output
    segments from the original ``text``.
    """
    if "://" not in text or "@" not in text:
        return text
    if "-" not in text and "." not in text and "+" not in text:
        return _URI_SCHEME_RE.sub(rf"\1{_MARKERS['URI_CREDENTIAL']}\3", text)
    runs: list[tuple[int, int]] = []
    append_run = runs.append
    find = text.find
    search_start = _URI_SCHEME_START_RE.search
    for m in _URI_SCHEME_LONG_RUN_RE.finditer(text):
        rstart = m.start()
        rend = m.end()
        lim = rend - 1
        if (
            find("-", rstart, lim) == -1
            and find(".", rstart, lim) == -1
            and find("+", rstart, lim) == -1
        ):
            continue
        sm = search_start(text, rstart, rend)
        if sm is None:
            continue
        s = sm.start() + 1
        if (
            find("-", s, lim) == -1
            and find(".", s, lim) == -1
            and find("+", s, lim) == -1
        ):
            continue
        append_run((s, lim))
    if not runs:
        return _URI_SCHEME_RE.sub(rf"\1{_MARKERS['URI_CREDENTIAL']}\3", text)
    parts: list[str] = []
    append = parts.append
    copied_until = 0
    for s, e in runs:
        append(text[copied_until:s])
        append(text[s:e].translate(_URI_SCHEME_MASK_TRANS))
        copied_until = e
    append(text[copied_until:])
    masked = "".join(parts)
    out_parts: list[str] = []
    out_append = out_parts.append
    out_pos = 0
    for m in _URI_SCHEME_RE.finditer(masked):
        out_append(text[out_pos : m.start(1)])
        out_append(text[m.start(1) : m.end(1)])
        out_append(_MARKERS["URI_CREDENTIAL"])
        out_append(text[m.start(3) : m.end(3)])
        out_pos = m.end()
    out_append(text[out_pos:])
    return "".join(out_parts)


def _holds_urlsafe_token(run: str) -> bool:
    """True if run holds a bare 43-character secrets.token_urlsafe(32) value.

    :func:`_is_standalone_secret` refuses about 21% of these values: 14% have more
    than two ``-``/``_`` and 8% fewer than four digits (its entropy limit refuses
    almost none). Names need those two limits, so this counts pieces instead: a name
    is made of whole words, while a random value changes between lower case, capitals
    and digits about every two characters.

    About 0.4% of the values have fewer than 14 pieces and stay. Asking for 13 would
    leave 0.15%, but ordinary names reach 13, for example
    ``TestIPv6WriteMsgUDPAddrPortTargetAddrIPVersion``.
    """
    if run in (run.lower(), run.upper()):
        return False
    # A piece after a separator is ordinary in a slug, so only the others count.
    starts = [p.start() for p in _RUN_PIECE_RE.finditer(run) if not p.group(1)]
    return any(last - first < 43 for first, last in zip(starts, starts[13:]))


def _replace_standalone_tokens(
    text: str, candidates=_STANDALONE_CANDIDATE_RE, is_secret=_is_standalone_secret
) -> str:
    # No marker needs protection here: a finished one holds no lower case, and both checks
    # ask for it. An open one must not hide what stands behind it (card #2213).
    parts = []
    copied_until = 0
    for m in candidates.finditer(text):
        if is_secret(m.group(1)):
            parts.extend((text[copied_until:m.start(1)], _marker_for(m.group(1))))
            copied_until = m.end(1)
    if not parts:
        return text
    parts.append(text[copied_until:])
    return "".join(parts)


def _handle_opt_out(text: str, caller: str, opt_out_reason: str) -> None:
    ts = datetime.now(timezone.utc).isoformat()
    reason = opt_out_reason or "env_or_flag"
    event = {
        "ts": ts,
        "caller": caller,
        "reason": reason,
        "chars": len(text),
    }
    OPT_OUT_EVENTS.append(event)
    print_safe(
        f"[swarph-redact] OPT-OUT caller={caller} reason={reason} ts={ts} chars={len(text)}",
        file=sys.stderr,
    )
    audit_path = os.environ.get("SWARPH_REDACT_AUDIT_LOG")
    if audit_path:
        try:
            Path(audit_path).parent.mkdir(parents=True, exist_ok=True)
            with open(audit_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(event) + "\n")
        except Exception:
            pass


def _known_secrets(pattern: re.Pattern, replacement: str):
    return lambda text: pattern.sub(replacement, text)


def _apply_redaction_layers(text: str, *, custom_rules=None) -> str:
    """Apply all redaction layers unconditionally to a non-None string."""
    rules = _normalize_custom_rules(custom_rules)
    out = _set_marks(*_replace_custom(text, rules))
    for _, layer in _LAYERS:
        out = layer(out)
    return _remove_marks(_apply_added_passes(out))


def _replace_jwts_after_underscore(text: str) -> str:
    if ".eyJ" not in text:
        return text
    return _JWT_AFTER_UNDERSCORE_RE.sub(rf"\1{_MARKERS['JWT']}", text)


def _apply_added_passes(text: str) -> str:
    for _, layer in _ADDED_LAYERS:
        text = layer(text)
    return text


# Every layer behind the custom rules, in order. test_2216 reads these two lists: a new layer
# needs an example there, which is tried with every command line.
_LAYERS = (
    ("private key", _replace_private_keys),
    ("github", _known_secrets(_GITHUB_RE, _MARKERS["GITHUB_TOKEN"])),
    ("anthropic", _known_secrets(_ANTHROPIC_RE, _MARKERS["ANTHROPIC_KEY"])),
    ("openai", _known_secrets(_OPENAI_RE, _MARKERS["API_KEY"])),
    ("xai", _known_secrets(_XAI_RE, _MARKERS["API_KEY"])),
    ("gcp", _known_secrets(_GCP_RE, _MARKERS["GCP_API_KEY"])),
    ("slack", _known_secrets(_SLACK_RE, _MARKERS["SLACK_TOKEN"])),
    ("aws key", _known_secrets(_AWS_KEY_RE, _MARKERS["AWS_KEY"])),
    ("aws secret", _known_secrets(_AWS_SECRET_RE, rf"\1\2{_MARKERS['AWS_SECRET']}")),
    ("jwt", _replace_jwts),
    ("bearer", _known_secrets(_BEARER_RE, rf"\1{_MARKERS['BEARER_TOKEN']}")),
    ("address", _replace_scheme_credentials),
    ("address without scheme", _replace_schemeless),
    ("key=value", _replace_dsn_key_value),
    ("command line", _replace_cli_passwords),
    ("assignment", _known_secrets(_SECRET_ASSIGN_RE, _replace_secret_assignment)),
    ("rest of a jwt", _known_secrets(_JWT_REST_RE, lambda m: _marker_for(m.group(1), _MARKERS["JWT"]))),
    ("long random value", _replace_standalone_tokens),
    ("gcp at an edge", _known_secrets(_GCP_FINAL_RE, _MARKERS["GCP_API_KEY"])),
    # From here on only what stands between the markers of the layers above is replaced. That
    # cannot preempt, overlap or relabel an earlier replacement.
    ("glued key", _replace_glued_keys),
)
# Card #1690. A new pattern goes here, not into one of those above, so that nothing they cut is
# kept and no class is lost. Callers may decide by the class, not only by the text: secret_guard
# lets an id pass if HIGH_ENTROPY is all it finds. So the check that gives this class comes last.
_ADDED_LAYERS = (
    ("glued anthropic", lambda text: _replace_glued_provider_keys(text, _GLUED_ANTHROPIC_RE)),
    ("jwt after an escape", _known_secrets(_JWT_AFTER_ESCAPE_RE, _MARKERS["JWT"])),
    ("jwt after an underscore", _replace_jwts_after_underscore),
    ("glued random value", lambda text: _replace_standalone_tokens(text, _URLSAFE_RUN_RE, _holds_urlsafe_token)),
)


def redact_text_forced(
    text: str | None,
    *,
    custom_rules=None,
    caller: str = "unknown",
) -> str | None:
    """Redact secret shapes from text unconditionally.

    Unlike :func:`redact_text`, this ignores both ``SWARPH_REDACT_OPTOUT``
    and ``_OPT_OUT_CTX`` and exposes no opt-out parameter.
    """
    _ = caller
    if text is None:
        return None
    if not isinstance(text, str):
        return text
    return _apply_redaction_layers(text, custom_rules=custom_rules)


def redact_text(
    text: str | None,
    *,
    custom_rules=None,
    opt_out: bool = False,
    caller: str = "unknown",
    opt_out_reason: str = "",
) -> str | None:
    """Redact secret shapes from text, replacing them with typed markers.

    Known limits for a random value that has no provider prefix, "Bearer" or key name
    before it:

    - 0.4% to 0.5% of secrets.token_urlsafe(32) values stay, because they look like
      ordinary names (see :func:`_holds_urlsafe_token`);
    - after a "/", and in a run that is not 43 to 63 characters long, only the older
      check looks: 21% or more stay, and all of them in front of a full stop. With a
      padding "=" behind the value, as in a base64 checksum, 21% stay;
    - every value stays in the path of a URL with a dotted host name, and before a "."
      that is followed by anything but white space, the end of the text, a closing
      quote or bracket, or an escaped newline ("X.json", "X...", "**X.**").

    A JWT stays when a letter or digit stands directly before it; a written-out
    ``\\n``, ``\\r`` or ``\\t`` before it is fine. A known key can stay, whole or in part,
    when a letter outside ASCII, such as "é", stands directly behind it.

    Glued text (card #2222): two glued schemeless addresses and two glued AWS
    keys are both cut in one run; three or more glued addresses still need a
    second run. A key name glued to a command-line password (`-pPASSWORD=
    <secret>`) is cut together with the secret behind it, unless the key name
    is quoted, the next token starts with a dash, or a `;` or `|` stands right
    behind the secret. `mysql -p` followed by a blank prompts for the password
    instead of taking one, so nothing behind it is cut.

    Returns the redacted string, or None if text is None.
    If opt_out is True or SWARPH_REDACT_OPTOUT is set, records an audit event and returns text unchanged.
    """
    if text is None:
        return None
    if not isinstance(text, str):
        return text

    is_ctx_optout = _OPT_OUT_CTX.get()
    is_env_optout = os.environ.get("SWARPH_REDACT_OPTOUT", "").strip().lower() in ("1", "true", "yes")
    if opt_out or is_env_optout or is_ctx_optout:
        if not is_ctx_optout or opt_out:
            _handle_opt_out(text, caller, opt_out_reason)
        return text

    return _apply_redaction_layers(text, custom_rules=custom_rules)


def redact_value(
    value: Any,
    *,
    custom_rules=None,
    opt_out: bool = False,
    caller: str = "unknown",
    opt_out_reason: str = "",
) -> Any:
    """Recursively redact values in strings, dicts, lists, and tuples."""
    if isinstance(value, str):
        return redact_text(
            value,
            custom_rules=custom_rules,
            opt_out=opt_out,
            caller=caller,
            opt_out_reason=opt_out_reason,
        )
    if isinstance(value, dict):
        return {
            k: redact_value(
                v,
                custom_rules=custom_rules,
                opt_out=opt_out,
                caller=caller,
                opt_out_reason=opt_out_reason,
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [
            redact_value(
                item,
                custom_rules=custom_rules,
                opt_out=opt_out,
                caller=caller,
                opt_out_reason=opt_out_reason,
            )
            for item in value
        ]
    if isinstance(value, tuple):
        return tuple(
            redact_value(
                item,
                custom_rules=custom_rules,
                opt_out=opt_out,
                caller=caller,
                opt_out_reason=opt_out_reason,
            )
            for item in value
        )
    return value


def encode_outbound_json(
    body: Any,
    *,
    custom_rules=None,
    opt_out: bool = False,
    caller: str = "http",
    opt_out_reason: str = "",
    already_logged_opt_out: bool = False,
) -> bytes:
    """Single outbound JSON choke point: redacts ``body`` via :func:`redact_value`
    and returns UTF-8 JSON bytes ready for HTTP transport."""
    is_ctx_optout = _OPT_OUT_CTX.get()
    is_env_optout = os.environ.get("SWARPH_REDACT_OPTOUT", "").strip().lower() in ("1", "true", "yes")
    if opt_out or is_env_optout or is_ctx_optout:
        raw_str = json.dumps(body)
        if not already_logged_opt_out and not is_ctx_optout:
            _handle_opt_out(raw_str, caller, opt_out_reason)
        return raw_str.encode("utf-8")
    redacted = redact_value(
        body,
        custom_rules=custom_rules,
        opt_out=False,
        caller=caller,
        opt_out_reason=opt_out_reason,
    )
    return json.dumps(redacted).encode("utf-8")
