"""Provider registry for bench arms. TOML holds env-var names, never secrets."""
from __future__ import annotations

import os
try:
    import tomllib
except ModuleNotFoundError:  # py3.10
    import tomli as tomllib
from pathlib import Path
from urllib.parse import urlparse

_GENERATION = {"model", "max_output_tokens", "thinking"}
_FIELDS = {"kind", "base_url", "path", "auth", "usage", "price", "egress",
           "inference_geo"} | _GENERATION
_AUTH = {"env", "header", "scheme"}
_USAGE = {"in", "out"}
_PRICE = {"in_per_mtok", "out_per_mtok", "source"}


# Mirrors backends.ANTHROPIC_BASE_URL; kept here so loading a registry imports no backend.
_ANTHROPIC_BASE = "https://api.anthropic.com"


class RegistryError(ValueError):
    pass


def registry_path(explicit: str | None = None) -> Path | None:
    """``--providers``, then ``$SWARPH_BENCH_PROVIDERS``, then the user config file."""
    if explicit:
        return Path(explicit)
    env = os.environ.get("SWARPH_BENCH_PROVIDERS")
    if env:
        return Path(env)
    home = Path.home() / ".config" / "swarph" / "bench_providers.toml"
    if home.is_file():
        return home
    return None


def _loopback(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    if host in {"localhost", "::1"}:
        return True
    if host.startswith("127."):
        return True
    return False


def egress_of_url(url: str) -> str:
    return "local" if _loopback(url) else "external"


def _check(name: str, entry: dict) -> dict:
    if not isinstance(entry, dict):
        raise RegistryError(f"{name}: entry must be a table")
    unknown = set(entry) - _FIELDS
    if unknown:
        raise RegistryError(f"{name}: unknown keys {sorted(unknown)}")
    kind = entry.get("kind")
    if kind not in {"typed", "semantic", "decisions"}:
        raise RegistryError(f"{name}: kind must be typed, semantic, or decisions")
    if kind != "semantic" and set(entry) & _GENERATION:
        raise RegistryError(f"{name}: generation settings require kind=semantic")
    if "model" in entry and (not isinstance(entry["model"], str) or not entry["model"]):
        raise RegistryError(f"{name}: model must be a non-empty string")
    cap = entry.get("max_output_tokens", 512)
    if type(cap) is not int or not 1 <= cap <= 393216:
        raise RegistryError(f"{name}: max_output_tokens must be an integer from 1 to 393216")
    if "thinking" in entry and type(entry["thinking"]) is not bool:
        raise RegistryError(f"{name}: thinking must be true or false")
    base = entry.get("base_url")
    if not isinstance(base, str) or not base.strip():
        raise RegistryError(f"{name}: base_url is required")
    path = entry.get("path")
    if path is None and kind == "semantic" and base.rstrip("/") == _ANTHROPIC_BASE:
        path = "/v1/messages"
    if path is None:
        path = {
            "typed": "/v1/systemone",
            "semantic": "/v1/chat/completions",
            "decisions": "/v1/decisions",
        }[kind]
    if "inference_geo" in entry:
        if kind != "semantic" or base.rstrip("/") != _ANTHROPIC_BASE:
            raise RegistryError(f"{name}: inference_geo applies only to Anthropic Messages")
        if entry["inference_geo"] != "global":
            raise RegistryError(
                f"{name}: inference_geo must be \"global\" (the arm always sends it). "
                "US-only routing is not supported by this arm yet: it is billed at 1.1x "
                "and would need a priced modifier")
    if not isinstance(path, str) or not path.startswith("/"):
        raise RegistryError(f"{name}: path must start with /")
    egress = entry.get("egress", "external")
    if egress not in {"external", "local"}:
        raise RegistryError(f"{name}: egress must be external or local")
    if egress == "local" and not _loopback(base):
        raise RegistryError(
            f"{name}: egress=local is only valid for a loopback base_url")
    auth = entry.get("auth")
    if auth is not None:
        if not isinstance(auth, dict) or set(auth) - _AUTH:
            raise RegistryError(f"{name}: auth has unknown or missing fields")
        if not auth.get("env") or not auth.get("header"):
            raise RegistryError(f"{name}: auth.env and auth.header are required")
    usage = entry.get("usage")
    if usage is not None and (not isinstance(usage, dict) or set(usage) - _USAGE):
        raise RegistryError(f"{name}: usage has unknown keys")
    price = entry.get("price")
    if price is not None:
        if not isinstance(price, dict) or set(price) - _PRICE:
            raise RegistryError(f"{name}: price has unknown keys")
        if "in_per_mtok" not in price or "out_per_mtok" not in price:
            raise RegistryError(f"{name}: price needs in_per_mtok and out_per_mtok")
    out = dict(entry)
    out["path"] = path
    out["egress"] = egress
    return out


def load_registry(path: str | Path | None) -> dict[str, dict]:
    if path is None:
        return {}
    raw = Path(path).read_text(encoding="utf-8")
    data = tomllib.loads(raw)
    return {name: _check(name, entry) for name, entry in data.items()}


def provider_arm(name: str, entry: dict, noul_threshold):
    """The registry arm for ``provider:<name>``.

    ``kind = "decisions"`` is the OpenAI Decisions translator. ``typed`` and
    ``semantic`` stay on :class:`~swarph_cli.bench.backends.HttpBackend`,
    which posts a typed pack body unchanged.
    """
    from .backends import DecisionsBackend, HttpBackend

    common = dict(
        name=name, base_url=entry["base_url"], path=entry["path"],
        auth=entry.get("auth"), usage=entry.get("usage"),
        price=entry.get("price"), egress=entry["egress"],
        noul_threshold=noul_threshold,
    )
    if entry["kind"] == "decisions":
        return DecisionsBackend(**common)
    arm = HttpBackend(kind=entry["kind"], **common,
                      **{k: entry[k] for k in _GENERATION if k in entry})
    if arm.is_anthropic():
        # Anthropic Messages (#2040): the key goes only in x-api-key, never as
        # a Bearer token, and the model is exact so it has a price row. The
        # price is read at preflight, not here.
        auth = entry.get("auth") or {}
        if str(auth.get("header") or "").lower() != "x-api-key" or auth.get("scheme"):
            raise RegistryError(f"{name}: Anthropic Messages needs auth = "
                                '{ env = "ANTHROPIC_API_KEY", header = "x-api-key" } with no scheme')
        if not entry.get("model"):
            raise RegistryError(f"{name}: Anthropic Messages needs an exact model")
        return arm
    if set(entry) & {"max_output_tokens", "thinking"} and not arm.supports_bounded_attempt(name):
        raise RegistryError(
            f"{name}: output and thinking controls require native DeepSeek or Anthropic Messages")
    return arm
