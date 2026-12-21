"""
Multi-harness drivers and model/harness registry for claudegram.

Drives non-Claude coding-agent CLIs alongside the existing Claude Agent SDK
controller (`claude_driver.ClaudeController`) and translates their native NDJSON
streams into the exact SDK message types that `bot.py`'s `SegmentRenderer`
already consumes (SystemMessage, StreamEvent, AssistantMessage, UserMessage,
ResultMessage). That way streaming, status boards, voiceback, firewall checks,
NO MORE WORK detection, anti-stall, boink, watchdogs, and multiplexing all work
identically across every harness:

  - claude  — Claude Code (Claude Agent SDK via ClaudeController)
  - codex   — OpenAI Codex CLI (`codex exec --json` / `codex exec resume --json`)
  - agy     — Antigravity CLI (`agy --no-server --input-format stream-json --output-format stream-json`)
  - dsk     — DeepSeek Harness (`dsh --profile headless --json`)
"""

import asyncio
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    StreamEvent,
    SystemMessage,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

import claude_driver
from claude_driver import (
    ClaudeController,
    DEFAULT_EFFORT,
    VALID_EFFORTS,
    ambient_default_model,
    default_model_guard,
    sigkill_subtree,
)

log = logging.getLogger("claudegram")


# ---------------------------------------------------------------------------
# Harness metadata, binary discovery, and environment helpers
# ---------------------------------------------------------------------------

HARNESS_META = {
    "agy": {"display": "Agy", "provider": "Google", "cli": "agy"},
    "claude": {"display": "Claude", "provider": "Anthropic", "cli": "claude"},
    "codex": {"display": "Codex", "provider": "OpenAI", "cli": "codex"},
    "dsk": {"display": "DeepSeek", "provider": "DeepSeek", "cli": "dsh"},
}

# Default provider/harness precedence when resolving provider-agnostic metamodel
# tiers or picking an unpinned install's default harness:
#   Google (agy) -> Anthropic (claude) -> OpenAI (codex) -> DeepSeek (dsk).
DEFAULT_HARNESS_PRECEDENCE: tuple[str, ...] = ("agy", "claude", "codex", "dsk")

HARNESS_ALIASES = {
    "agy": "agy",
    "antigravity": "agy",
    "google": "agy",
    "gemini": "agy",
    "claude": "claude",
    "anthropic": "claude",
    "codex": "codex",
    "openai": "codex",
    "dsk": "dsk",
    "dsh": "dsk",
    "deepseek": "dsk",
}

# Provider-agnostic metamodel capability tiers. Personas and users can request
# `heavy`, `mid`, or `fast` (or a natural synonym) without pinning a provider;
# claudegram maps the tier to the highest-precedence available harness on this
# machine that offers it.
METAMODEL_TIERS: tuple[str, ...] = ("heavy", "mid", "fast")

METAMODEL_TIER_ALIASES: dict[str, str] = {
    "heavy": "heavy",
    "flagship": "heavy",
    "large": "heavy",
    "frontier": "heavy",
    "best": "heavy",
    "smart": "heavy",
    "top": "heavy",
    "mid": "mid",
    "balanced": "mid",
    "standard": "mid",
    "workhorse": "mid",
    "fast": "fast",
    "light": "fast",
    "small": "fast",
    "mini": "fast",
    "quick": "fast",
    "cheap": "fast",
}

# Default effort used when resolving effort-suffixed models (Agy) for a tier
# without an explicit per-bot effort setting.
METAMODEL_DEFAULT_EFFORT: dict[str, str] = {
    "heavy": "xhigh",
    "mid": "high",
    "fast": "low",
}

# Nominal (tier -> family/model) per harness. Effort-suffixed harnesses (Agy)
# align the family with the bot's effort or METAMODEL_DEFAULT_EFFORT[tier];
# Codex resolves families dynamically to the latest slug in models_cache.json.
_TIER_HARNESS_FAMILIES: dict[str, dict[str, str]] = {
    "agy": {"heavy": "neon", "mid": "carbon", "fast": "hydrogen"},
    "claude": {"heavy": "opus", "mid": "sonnet", "fast": "haiku"},
    "codex": {"heavy": "astra", "mid": "sol", "fast": "luna"},
    "dsk": {"heavy": "deepseek-v4-pro", "mid": "deepseek-v4-pro", "fast": "deepseek-flash"},
}

CODEX_VALID_EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra", "persistent")
AGY_VALID_EFFORTS = ("low", "medium", "high", "xhigh", "max")
DSK_VALID_EFFORTS = ("low", "medium", "high", "xhigh", "max")

# Environment variables stripped when spawning `agy` so a bridge launched inside
# an Antigravity session never leaks parent trajectory/conversation bindings.
_AGY_STRIP_ENV = (
    "ANTIGRAVITY_CONVERSATION_ID",
    "ANTIGRAVITY_TRAJECTORY_ID",
    "ANTIGRAVITY_SOURCE_METADATA",
)

# Model-list reset keywords (revert to default model/harness).
MODEL_RESET = {"default", "none", "reset", "auto"}

# Claude family aliases (kept identical to bot.py's original VALID_MODELS).
CLAUDE_MODELS = {"opus", "sonnet", "haiku", "opusplan", "fable"}

# Codex short family aliases (resolved dynamically to the latest visible slug).
CODEX_FAMILY_ALIASES = ("astra", "sol", "terra", "luna")
_CODEX_FALLBACK_FAMILIES = {
    "astra": "gpt-6.3-astra",
    "sol": "gpt-6.2-sol",
    "terra": "gpt-6.1-terra",
    "luna": "gpt-6-luna",
}

# Agy effort-suffixed family aliases (resolved & aligned dynamically at runtime).
AGY_EFFORT_FAMILIES = ("neon", "carbon", "helium", "hydrogen")
_AGY_STATIC_ALIASES = {
    "orchestrator": "gemini-pro-orchestrator-neon",
    "orch": "gemini-pro-orchestrator-neon",
    "orchestrator-neon": "gemini-pro-orchestrator-neon",
    "orchestrator-carbon": "gemini-pro-orchestrator",
}
_AGY_FALLBACK_MODELS: list[tuple[str, str]] = [
    ("gemini-4-neon-high", "Gemini Neon (High)"),
    ("gemini-4-neon-xhigh", "Gemini Neon (XHigh)"),
    ("gemini-4-neon-medium", "Gemini Neon (Medium)"),
    ("gemini-4-neon-low", "Gemini Neon (Low)"),
    ("gemini-4-carbon-high", "Gemini Carbon (High)"),
    ("gemini-4-carbon-medium", "Gemini Carbon (Medium)"),
    ("gemini-4-carbon-low", "Gemini Carbon (Low)"),
    ("gemini-helium-high", "Gemini Helium (High)"),
    ("gemini-helium-xhigh", "Gemini Helium (XHigh)"),
    ("gemini-helium-medium", "Gemini Helium (Medium)"),
    ("gemini-helium-low", "Gemini Helium (Low)"),
    ("gemini-4-hydrogen-high", "Gemini Hydrogen (High)"),
    ("gemini-4-hydrogen-xhigh", "Gemini Hydrogen (XHigh)"),
    ("gemini-4-hydrogen-medium", "Gemini Hydrogen (Medium)"),
    ("gemini-4-hydrogen-low", "Gemini Hydrogen (Low)"),
    ("gemini-pro-orchestrator-neon", "Orchestrator (Neon)"),
    ("gemini-pro-orchestrator", "Orchestrator (Carbon)"),
    ("claude-opus-5-5-high", "Claude Opus 5.5 (High)"),
    ("claude-opus-5-5-medium", "Claude Opus 5.5 (Medium)"),
    ("claude-opus-5-5-low", "Claude Opus 5.5 (Low)"),
    ("claude-sonnet-5-5-high", "Claude Sonnet 5.5 (High)"),
    ("claude-sonnet-5-5-medium", "Claude Sonnet 5.5 (Medium)"),
    ("claude-sonnet-5-5-low", "Claude Sonnet 5.5 (Low)"),
]

# DeepSeek official models (dsh built-in catalog + api.deepseek.com/models).
DSK_DEFAULT_MODEL = "deepseek-flash"
DSK_MODELS: list[tuple[str, str]] = [
    ("deepseek-flash", "DeepSeek-V4.1-Flash"),
    ("deepseek-v4-pro", "DeepSeek-V4-Pro"),
]
_DSK_ALIASES = {
    "deepseek-flash": "deepseek-flash",
    "dsk-flash": "deepseek-flash",
    "dsh-flash": "deepseek-flash",
    "deepseek-v4-pro": "deepseek-v4-pro",
    "deepseek-pro": "deepseek-v4-pro",
    "dsk-pro": "deepseek-v4-pro",
    "dsh-pro": "deepseek-v4-pro",
    "v4-pro": "deepseek-v4-pro",
    "pro": "deepseek-v4-pro",      # used only under explicit dsk: prefix
    "flash": "deepseek-flash",     # used only under explicit dsk: prefix
}

# After a terminal event (`turn.completed` / `result` / `final`) arrives, drain
# stdout for at most this long before finishing — prevents a 900s false-stuck
# hang if a tool spawned a background grandchild that inherited stdout.
POST_RESULT_DRAIN_SECS = 2.0


def harness_display(harness: str) -> str:
    return HARNESS_META.get(harness, {}).get("display", harness.capitalize())


def harness_provider(harness: str) -> str:
    return HARNESS_META.get(harness, {}).get("provider", harness.capitalize())


def harness_cli(harness: str) -> str | None:
    return HARNESS_META.get(harness, {}).get("cli")


def canonical_harness(name: str | None) -> str | None:
    if not name:
        return None
    return HARNESS_ALIASES.get(name.strip().lower())


def _semver_key(path: Path) -> tuple:
    nums = [int(x) for x in re.findall(r"\d+", path.name)]
    return tuple(nums)


def resolve_binary(name: str) -> str | None:
    """Locate a CLI executable even when launched from GNOME autostart without
    ~/.bashrc PATH additions (~/.local/bin, ~/.nvm/versions/node/*/bin)."""
    found = shutil.which(name)
    if found:
        return found
    home = Path.home()
    candidates: list[Path] = [home / ".local" / "bin" / name]
    nvm_root = home / ".nvm" / "versions" / "node"
    try:
        if nvm_root.is_dir():
            versions = sorted(nvm_root.iterdir(), key=_semver_key, reverse=True)
            for v in versions:
                candidates.append(v / "bin" / name)
    except OSError:
        pass
    candidates.extend([Path("/usr/local/bin") / name, Path("/usr/bin") / name])
    for c in candidates:
        try:
            if c.is_file() and os.access(c, os.X_OK):
                return str(c)
        except OSError:
            pass
    return None


def subprocess_env_for_binary(
    bin_path: str | None,
    *,
    extra_env: dict[str, str] | None = None,
    strip_vars: tuple[str, ...] = (),
) -> dict[str, str]:
    """Build a child env ensuring the binary's directory (e.g. nvm's node bin)
    and ~/.local/bin are on PATH so `#!/usr/bin/env node` and helpers work even
    under GNOME autostart."""
    env = dict(os.environ)
    for k in strip_vars:
        env.pop(k, None)
    prefixes: list[str] = []
    if bin_path:
        bdir = str(Path(bin_path).parent)
        if bdir:
            prefixes.append(bdir)
    local_bin = str(Path.home() / ".local" / "bin")
    if local_bin not in prefixes:
        prefixes.append(local_bin)
    cur_path = env.get("PATH", "")
    parts = [p for p in cur_path.split(os.pathsep) if p]
    for d in reversed(prefixes):
        if d not in parts:
            parts.insert(0, d)
    env["PATH"] = os.pathsep.join(parts)
    if extra_env:
        env.update(extra_env)
    return env


# ---------------------------------------------------------------------------
# Model discovery (local/cached — offline-safe and fast)
# ---------------------------------------------------------------------------

_codex_cache: dict = {"key": None, "models": []}
_agy_cache: dict = {"models": None, "ts": 0.0}
AGY_CACHE_TTL = 1800.0  # 30 min
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\r")


def discover_codex_models() -> list[dict]:
    """Read Codex models from ~/.codex/models_cache.json (local file read, cached
    by size+mtime). Returns a list of model metadata dicts sorted by priority."""
    path = Path.home() / ".codex" / "models_cache.json"
    try:
        st = path.stat()
        key = (st.st_size, st.st_mtime_ns)
    except OSError:
        return []
    if _codex_cache["key"] == key:
        return _codex_cache["models"]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        models = [m for m in data.get("models", []) if isinstance(m, dict) and m.get("slug")]
        models.sort(key=lambda m: (m.get("priority", 999), m.get("slug", "")))
    except Exception:
        models = []
    _codex_cache["key"] = key
    _codex_cache["models"] = models
    return models


def codex_visible_slugs() -> list[str]:
    return [m["slug"] for m in discover_codex_models() if m.get("visibility") == "list"]


def codex_all_slugs() -> set[str]:
    return {m["slug"] for m in discover_codex_models()}


def codex_family_latest(family: str) -> str:
    """Resolve a short Codex family word ('astra', 'sol', 'terra', 'luna') to the
    highest-priority visible model slug of that family in models_cache.json."""
    fam = family.strip().lower()
    suffix = f"-{fam}"
    for m in discover_codex_models():
        slug = m.get("slug", "").lower()
        if m.get("visibility") == "list" and slug.endswith(suffix):
            return m["slug"]
    for m in discover_codex_models():
        slug = m.get("slug", "").lower()
        if slug.endswith(suffix):
            return m["slug"]
    return _CODEX_FALLBACK_FAMILIES.get(fam, fam)


def ambient_codex_model() -> str | None:
    """Read the top-level `model = "..."` setting from ~/.codex/config.toml."""
    path = Path.home() / ".codex" / "config.toml"
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            if s.startswith("["):
                break  # entered a [section]; top-level settings are done
            m = re.match(r'^model\s*=\s*["\']([^"\']+)["\']', s)
            if m:
                return m.group(1).strip()
    except OSError:
        pass
    return None


def codex_clamp_effort(model: str | None, effort: str | None) -> str:
    """Clamp an effort level to the closest level the selected Codex model supports."""
    eff = (effort or DEFAULT_EFFORT).strip().lower()
    slug = (model or ambient_codex_model() or "").lower()
    supported: list[str] | None = None
    for m in discover_codex_models():
        if m.get("slug", "").lower() == slug:
            levels = [
                e.get("effort", "").lower()
                for e in (m.get("supported_reasoning_levels") or [])
                if isinstance(e, dict) and e.get("effort")
            ]
            if levels:
                supported = levels
            break
    if supported and eff not in supported:
        # Walk downward first (avoid escalating cost unexpectedly); if below the
        # model's minimum, walk upward to the nearest supported floor.
        order = ("low", "medium", "high", "xhigh", "max", "ultra", "persistent")
        if eff in order:
            idx = order.index(eff)
            for cand in reversed(order[:idx]):
                if cand in supported:
                    return cand
            for cand in order[idx + 1:]:
                if cand in supported:
                    return cand
        return supported[0]
    return eff


def parse_agy_models_output(raw: str) -> list[tuple[str, str]]:
    """Parse `agy models` stdout into [(model_id, display_name), ...]."""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    cleaned = _ANSI_RE.sub("\n", raw or "")
    for line in cleaned.splitlines():
        s = line.strip()
        if not s or "fetching available models" in s.lower():
            continue
        m = re.match(r"^([a-z0-9][a-z0-9._-]{2,})\s{2,}(.+)$", s)
        if not m:
            continue
        mid, label = m.group(1), m.group(2).strip()
        if mid not in seen:
            seen.add(mid)
            out.append((mid, label))
    return out


def agy_cache_stale() -> bool:
    """True when the cached `agy models` list is older than AGY_CACHE_TTL."""
    ts = float(_agy_cache.get("ts") or 0.0)
    return ts == 0.0 or (time.monotonic() - ts) > AGY_CACHE_TTL


def refresh_agy_models(timeout: float = 15.0) -> list[tuple[str, str]]:
    """Run `agy models` (blocking — call via asyncio.to_thread from async code)
    and update the in-memory cache. Never raises."""
    bin_path = resolve_binary("agy")
    if not bin_path:
        return discover_agy_models()
    try:
        env = subprocess_env_for_binary(bin_path, strip_vars=_AGY_STRIP_ENV)
        done = subprocess.run(
            [bin_path, "models"],
            capture_output=True, text=True, timeout=timeout, env=env,
        )
        parsed = parse_agy_models_output(done.stdout)
        if parsed:
            _agy_cache["models"] = parsed
            _agy_cache["ts"] = time.monotonic()
            log.info("agy models refreshed: %d model(s)", len(parsed))
            return parsed
    except Exception as e:
        log.debug("agy models refresh skipped/failed: %r", e)
    return discover_agy_models()


def discover_agy_models() -> list[tuple[str, str]]:
    """Cached `agy models` list, falling back to the built-in catalog when cold."""
    cached = _agy_cache.get("models")
    return list(cached) if cached else list(_AGY_FALLBACK_MODELS)


def agy_model_ids() -> set[str]:
    return {mid for mid, _ in discover_agy_models()}


_EFFORT_SUFFIXES = ("-xhigh", "-high", "-medium", "-low")


def _split_agy_effort_suffix(model_id: str) -> tuple[str, str | None]:
    m = (model_id or "").lower()
    for suf in _EFFORT_SUFFIXES:
        if m.endswith(suf):
            return m[:-len(suf)], suf[1:]
    return m, None


def agy_align_model_effort(
    model: str | None,
    effort: str | None,
    *,
    prefer_model_suffix: bool = False,
    known_ids: set[str] | None = None,
) -> tuple[str | None, str]:
    """Resolve an Agy model alias or id and align its effort suffix with --effort
    so the CLI never rejects a conflicting (model, --effort) pair."""
    known = known_ids if known_ids is not None else agy_model_ids()
    eff = (effort or DEFAULT_EFFORT).strip().lower()
    if eff in ("max", "ultra", "persistent"):
        eff = "xhigh"
    if eff not in ("low", "medium", "high", "xhigh"):
        eff = "high"

    if not model:
        return None, eff

    raw = model.strip().lower()
    if raw in _AGY_STATIC_ALIASES:
        return _AGY_STATIC_ALIASES[raw], eff

    base: str | None = None
    explicit_suf: str | None = None
    if raw in AGY_EFFORT_FAMILIES:
        bases: set[str] = set()
        for mid in known:
            b, s = _split_agy_effort_suffix(mid)
            if s and (b.endswith(f"-{raw}") or b == raw):
                bases.add(b)
        if bases:
            base = sorted(
                bases,
                key=lambda b: (tuple(int(n) for n in re.findall(r"\d+", b)), b),
                reverse=True,
            )[0]
        else:
            base = f"gemini-{raw}" if raw == "helium" else f"gemini-4-{raw}"
    else:
        b, s = _split_agy_effort_suffix(raw)
        if s is not None:
            base, explicit_suf = b, s
        else:
            return raw, eff

    avail = {
        s for mid in known
        for b2, s in (_split_agy_effort_suffix(mid),)
        if b2 == base and s is not None
    }
    target_eff = explicit_suf if (prefer_model_suffix and explicit_suf) else eff
    if avail and target_eff not in avail:
        fallback_order = {
            "xhigh": ("xhigh", "high", "medium", "low"),
            "high": ("high", "medium", "low", "xhigh"),
            "medium": ("medium", "high", "low", "xhigh"),
            "low": ("low", "medium", "high", "xhigh"),
        }
        for cand in fallback_order.get(target_eff, ("high", "medium", "low")):
            if cand in avail:
                target_eff = cand
                break
    return f"{base}-{target_eff}", target_eff


def discover_dsk_models() -> list[tuple[str, str]]:
    return list(DSK_MODELS)


def dsk_clamp_effort(effort: str | None) -> str:
    """Map claudegram effort levels onto DeepSeek Harness's supported set
    (off | low | high | max)."""
    e = (effort or DEFAULT_EFFORT).strip().lower()
    if e in ("off", "none"):
        return "off"
    if e == "low":
        return "low"
    if e in ("medium", "high"):
        return "high"
    return "max"


# ---------------------------------------------------------------------------
# Provider availability, precedence, and metamodel tier resolution
# ---------------------------------------------------------------------------

def normalize_harness_precedence(raw=None) -> tuple[str, ...]:
    """Canonicalize an optional precedence list/string (e.g. from instance.json
    `harness_precedence`) into an ordered tuple covering every known harness."""
    items: list[str] = []
    if isinstance(raw, str):
        tokens = [t.strip() for t in re.split(r"[,>\s]+", raw) if t.strip()]
    elif isinstance(raw, (list, tuple)):
        tokens = [str(t).strip() for t in raw if str(t).strip()]
    else:
        tokens = []
    for tok in tokens:
        h = canonical_harness(tok)
        if h and h not in items:
            items.append(h)
    for h in DEFAULT_HARNESS_PRECEDENCE:
        if h not in items:
            items.append(h)
    return tuple(items)


def _bundled_claude_exists() -> bool:
    """True if claude_agent_sdk ships an executable bundled `claude` binary."""
    try:
        import claude_agent_sdk
        bundled = Path(claude_agent_sdk.__file__).resolve().parent / "_bundled" / "claude"
        return bundled.is_file() and os.access(bundled, os.X_OK)
    except Exception:
        return False


def _claude_has_oauth_creds() -> bool:
    """True when Claude Code OAuth subscription credentials are present on disk.
    (claudegram strips ANTHROPIC_API_KEY and enforces OAuth subscription auth.)"""
    cfg_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude"))
    if (cfg_dir / ".credentials.json").is_file():
        return True
    claude_json = Path.home() / ".claude.json"
    try:
        if claude_json.is_file():
            data = json.loads(claude_json.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("oauthAccount"):
                return True
    except Exception:
        pass
    return False


def harness_available(harness: str) -> bool:
    """Fast, offline local probe: True when a harness CLI is installed AND has
    local login/credential state on this machine (no subprocesses spawned)."""
    h = canonical_harness(harness)
    if not h:
        return False
    home = Path.home()
    if h == "agy":
        if resolve_binary("agy") is None:
            return False
        return bool(
            (home / ".gemini" / "antigravity-cli").is_dir()
            or (home / ".gemini" / "config" / "config.json").is_file()
            or os.environ.get("GEMINI_API_KEY")
            or os.environ.get("GOOGLE_API_KEY")
        )
    if h == "claude":
        if resolve_binary("claude") is None and not _bundled_claude_exists():
            return False
        return _claude_has_oauth_creds()
    if h == "codex":
        if resolve_binary("codex") is None:
            return False
        codex_home = Path(os.environ.get("CODEX_HOME") or (home / ".codex"))
        return bool(
            (codex_home / "auth.json").is_file()
            or os.environ.get("OPENAI_API_KEY")
            or os.environ.get("CODEX_API_KEY")
        )
    if h == "dsk":
        if resolve_binary("dsh") is None:
            return False
        return bool(
            (home / ".dsh" / ".credentials.yaml").is_file()
            or os.environ.get("DEEPSEEK_API_KEY")
        )
    return False


def available_harnesses(precedence=None) -> list[str]:
    """Installed & configured harnesses on this machine, in precedence order."""
    return [h for h in normalize_harness_precedence(precedence) if harness_available(h)]


def preferred_harness(precedence=None, *, available: list[str] | tuple[str, ...] | None = None) -> str:
    """Highest-precedence harness available on this machine (falls back to the
    first harness in `precedence` when none are detected)."""
    prec = normalize_harness_precedence(precedence)
    if available is not None:
        avail_set = {canonical_harness(a) for a in available if canonical_harness(a)}
        for h in prec:
            if h in avail_set:
                return h
        return prec[0]
    for h in prec:
        if harness_available(h):
            return h
    return prec[0]


def canonical_tier(name: str | None) -> str | None:
    """Normalize a metamodel tier name or synonym (e.g. `heavy`, `flagship`,
    `tier:mid`, `fast`, `light`) to `heavy` | `mid` | `fast`, or `None`."""
    if not name:
        return None
    low = name.strip().strip(" .!?,;:").lower()
    if low.startswith("tier:"):
        low = low[5:].strip()
    elif low.startswith("tier "):
        low = low[5:].strip()
    return METAMODEL_TIER_ALIASES.get(low)


def _agy_live_has_family(family: str) -> bool:
    """True when the cached live `agy models` list contains at least one model
    for `family` (e.g. `neon`, `carbon`, `hydrogen`). Returns True while cold so
    startup never blocks or wrongly skips Agy before `agy models` runs."""
    cached = _agy_cache.get("models")
    if not cached:
        return True
    fam = family.strip().lower()
    for mid, _ in cached:
        base, suf = _split_agy_effort_suffix(mid)
        if suf and (base.endswith(f"-{fam}") or base == fam):
            return True
    return False


def _codex_cache_has_family(family: str) -> bool:
    """True when ~/.codex/models_cache.json is cold or contains a model of `family`."""
    models = discover_codex_models()
    if not models:
        return True
    suffix = f"-{family.strip().lower()}"
    return any(m.get("slug", "").lower().endswith(suffix) for m in models)


def tier_model_for_harness(
    tier: str,
    harness: str,
    *,
    effort: str | None = None,
    require_in_catalog: bool = False,
) -> str | None:
    """Map `(tier, harness, effort)` to a concrete model id for `harness`.
    When `require_in_catalog=True`, returns `None` if a populated live/local
    catalog proves this harness/account does not offer that tier's family (e.g.
    a free-tier Agy account that only lists Hydrogen, not Neon/Carbon)."""
    t = canonical_tier(tier)
    h = canonical_harness(harness)
    if not t or not h:
        return None
    fam = _TIER_HARNESS_FAMILIES.get(h, {}).get(t)
    if not fam:
        return None
    if h == "agy":
        if require_in_catalog and not _agy_live_has_family(fam):
            return None
        eff = effort or METAMODEL_DEFAULT_EFFORT[t]
        aligned, _ = agy_align_model_effort(fam, eff, prefer_model_suffix=False)
        return aligned or fam
    if h == "claude":
        return fam
    if h == "codex":
        if require_in_catalog and not _codex_cache_has_family(fam):
            return None
        return codex_family_latest(fam)
    if h == "dsk":
        return fam
    return fam


def resolve_metamodel(
    tier: str,
    *,
    precedence=None,
    available: list[str] | tuple[str, ...] | None = None,
    tier_map: dict | None = None,
    effort: str | None = None,
) -> tuple[str, str | None]:
    """Resolve a provider-agnostic metamodel tier (`heavy` | `mid` | `fast`) to
    `(harness, concrete_model)` for THIS machine using provider precedence
    (default: Google -> Anthropic -> OpenAI -> DeepSeek) and live availability.

    Optional `tier_map` (from `instance.json`) can pin individual tiers to a
    concrete model or `<harness>:<model|tier>` (e.g. `{"fast": "dsk:flash"}`).
    """
    t = canonical_tier(tier)
    if not t:
        raise ValueError(f"Unknown metamodel tier: {tier!r}")

    # Optional per-install explicit tier override (reject bare-tier cycles).
    if isinstance(tier_map, dict):
        override = tier_map.get(t)
        if isinstance(override, str) and override.strip():
            if canonical_tier(override) is None:
                parsed = resolve_model_spec(
                    override,
                    precedence=precedence,
                    available=available,
                    effort=effort,
                    _allow_tier_map=False,
                )
                if parsed is not None:
                    return parsed

    prec = normalize_harness_precedence(precedence)
    if available is not None:
        avail_set = {canonical_harness(a) for a in available if canonical_harness(a)}
        candidates = [h for h in prec if h in avail_set]
    else:
        candidates = [h for h in prec if harness_available(h)]
    if not candidates:
        candidates = [prec[0]]

    # Pass 1: honor live catalog availability (e.g. free Agy account with only
    # Hydrogen falls through to Claude/Codex for `heavy`/`mid`, keeps Agy for `fast`).
    for h in candidates:
        m = tier_model_for_harness(t, h, effort=effort, require_in_catalog=True)
        if m is not None:
            return h, m

    # Pass 2: nominal fallback on top available harness.
    h0 = candidates[0]
    return h0, tier_model_for_harness(t, h0, effort=effort, require_in_catalog=False)


def format_metamodel_section(
    *,
    precedence=None,
    available: list[str] | tuple[str, ...] | None = None,
    tier_map: dict | None = None,
) -> list[str]:
    """Compact Telegram-friendly summary of metamodel tier routing on this machine."""
    prec = normalize_harness_precedence(precedence)
    if available is not None:
        avail_set = {canonical_harness(a) for a in available if canonical_harness(a)}
    else:
        avail_set = {h for h in prec if harness_available(h)}
    chain = " > ".join(f"{h} {'✓' if h in avail_set else '✗'}" for h in prec)
    lines = [
        f"• Metamodel tiers ({chain}):",
    ]
    for t in METAMODEL_TIERS:
        h, m = resolve_metamodel(
            t, precedence=prec, available=list(avail_set), tier_map=tier_map
        )
        lines.append(f"  {t} → {harness_display(h)} / {m or 'default'}")
    lines.append("  aliases: heavy (flagship/large/best), mid (balanced/standard), fast (light/small/quick)")
    lines.append("  per-harness: <harness>:heavy|mid|fast")
    return lines


# ---------------------------------------------------------------------------
# Unified model/harness specification parser
# ---------------------------------------------------------------------------

def resolve_model_spec(
    raw: str,
    *,
    default_harness: str | None = None,
    claude_ids: set[str] | None = None,
    precedence=None,
    available: list[str] | tuple[str, ...] | None = None,
    tier_map: dict | None = None,
    effort: str | None = None,
    _allow_tier_map: bool = True,
) -> tuple[str, str | None] | None:
    """Resolve a user or config model string into `(harness, model)` — where
    `model=None` means "use that harness's default model" — or `None` if unknown.

    Accepts metamodel tiers (`heavy`, `mid`, `fast`, `tier:heavy`, `codex:fast`),
    bare harness names (`agy`, `claude`, `codex`, `dsk`), `<harness>:<model>`,
    and concrete model aliases/IDs across all four harnesses.
    """
    s = (raw or "").strip().strip(" .!?,;:")
    if not s:
        return None
    low = s.lower()

    if low in MODEL_RESET:
        target_h = canonical_harness(default_harness) if default_harness else preferred_harness(
            precedence, available=available
        )
        return target_h or "claude", None

    # 1. Explicit "tier:<tier>" / "tier <tier>"
    if low.startswith(("tier:", "tier ")):
        t = canonical_tier(low)
        if t is not None:
            return resolve_metamodel(
                t,
                precedence=precedence,
                available=available,
                tier_map=(tier_map if _allow_tier_map else None),
                effort=effort,
            )
        return None

    # 2. Explicit "<harness>:<model|tier>" or "<harness> <model|tier>"
    m_pref = re.match(r"^([a-z0-9_-]+)\s*[:\s]\s*(.+)$", low)
    if m_pref:
        h = canonical_harness(m_pref.group(1))
        if h is not None:
            sub = m_pref.group(2).strip()
            if not sub or sub in MODEL_RESET:
                return h, None
            return _resolve_within_harness(h, sub, effort=effort)

    # 3. Bare harness name -> switch to that harness's default model
    bare_h = canonical_harness(low)
    if bare_h is not None:
        return bare_h, None

    # 4. Bare metamodel tier (`heavy`, `mid`, `fast`, and synonyms)
    bare_tier = canonical_tier(low)
    if bare_tier is not None:
        return resolve_metamodel(
            bare_tier,
            precedence=precedence,
            available=available,
            tier_map=(tier_map if _allow_tier_map else None),
            effort=effort,
        )

    # 5. Claude aliases
    if low in CLAUDE_MODELS:
        return "claude", low

    # 6. Agy aliases & exact ids (suffixed claude-*-high from `agy models` routes to agy)
    agy_ids = agy_model_ids()
    if low in AGY_EFFORT_FAMILIES:
        return "agy", low
    if low in _AGY_STATIC_ALIASES:
        return "agy", _AGY_STATIC_ALIASES[low]
    if low in agy_ids:
        if (
            not low.startswith("claude-")
            or (claude_ids is not None and low not in claude_ids)
            or _split_agy_effort_suffix(low)[1] is not None
        ):
            return "agy", low
    if low.startswith("gemini-"):
        return "agy", low

    # 7. Claude concrete ids
    if low.startswith("claude-"):
        return "claude", low

    # 8. Codex aliases & concrete ids
    if low in CODEX_FAMILY_ALIASES:
        return "codex", codex_family_latest(low)
    if low in codex_all_slugs() or re.match(r"^(?:gpt-|o[134](?:-|$)|codex-)", low):
        return "codex", low

    # 9. DeepSeek aliases & concrete ids
    if low in ("deepseek-flash", "dsk-flash", "dsh-flash"):
        return "dsk", "deepseek-flash"
    if low in ("deepseek-v4-pro", "deepseek-pro", "dsk-pro", "dsh-pro", "v4-pro"):
        return "dsk", "deepseek-v4-pro"
    if low.startswith("deepseek-"):
        return "dsk", low

    return None


def _resolve_within_harness(
    harness: str,
    sub: str,
    *,
    effort: str | None = None,
) -> tuple[str, str | None] | None:
    """Resolve `<model|tier>` when the user explicitly prefixed `<harness>:` or `<harness> `."""
    sub = sub.strip().lower()
    if sub in MODEL_RESET:
        return harness, None
    t = canonical_tier(sub)
    if t is not None:
        return harness, tier_model_for_harness(t, harness, effort=effort)
    if harness == "claude":
        if sub in CLAUDE_MODELS or sub.startswith("claude-"):
            return "claude", sub
        return None
    if harness == "codex":
        if sub in CODEX_FAMILY_ALIASES:
            return "codex", codex_family_latest(sub)
        if re.match(r"^[a-z0-9][a-z0-9._-]*$", sub):
            return "codex", sub
        return None
    if harness == "agy":
        if sub in AGY_EFFORT_FAMILIES:
            return "agy", sub
        if sub in _AGY_STATIC_ALIASES:
            return "agy", _AGY_STATIC_ALIASES[sub]
        if re.match(r"^[a-z0-9][a-z0-9._-]*$", sub):
            return "agy", sub
        return None
    if harness == "dsk":
        if sub in _DSK_ALIASES:
            return "dsk", _DSK_ALIASES[sub]
        if re.match(r"^[a-z0-9][a-z0-9._/-]*$", sub):
            return "dsk", sub
        return None
    return None


def format_non_claude_model_sections() -> list[str]:
    """Compact Telegram-friendly sections for Codex, Agy, and DeepSeek models
    (appended to Claude's section in `bot list models`). Local/offline only."""
    lines: list[str] = []

    codex_ok = resolve_binary("codex") is not None
    codex_hdr = "Codex (codex)" + ("" if codex_ok else " [not installed]")
    codex_slugs = codex_visible_slugs()
    lines += [
        "",
        f"• {codex_hdr}:",
        "  aliases: codex (default), " + ", ".join(CODEX_FAMILY_ALIASES),
    ]
    if codex_slugs:
        lines.append("  models: " + ", ".join(codex_slugs))

    agy_ok = resolve_binary("agy") is not None
    agy_hdr = "Antigravity (agy)" + ("" if agy_ok else " [not installed]")
    lines += [
        "",
        f"• {agy_hdr}:",
        "  aliases: agy (default), " + ", ".join(AGY_EFFORT_FAMILIES) + ", orchestrator",
    ]
    agy_grouped = _group_agy_models(discover_agy_models())
    if agy_grouped:
        lines.append("  models: " + ", ".join(agy_grouped))

    dsh_ok = resolve_binary("dsh") is not None
    dsh_hdr = "DeepSeek (dsk / dsh)" + ("" if dsh_ok else " [not installed]")
    lines += [
        "",
        f"• {dsh_hdr}:",
        "  aliases: dsk (default), deepseek, deepseek-flash, deepseek-pro",
        "  models: " + ", ".join(mid for mid, _ in discover_dsk_models()),
    ]
    return lines


def _group_agy_models(models: list[tuple[str, str]]) -> list[str]:
    """Collapse effort-suffixed Agy ids into compact forms for Telegram readability."""
    order: list[str] = []
    groups: dict[str, list[str]] = {}
    singles: list[str] = []
    effort_rank = {"low": 0, "medium": 1, "high": 2, "xhigh": 3}
    for mid, _ in models:
        base, suf = _split_agy_effort_suffix(mid)
        if suf is not None:
            if base not in groups:
                order.append(base)
                groups[base] = []
            if suf not in groups[base]:
                groups[base].append(suf)
        else:
            if mid not in singles:
                singles.append(mid)
    out: list[str] = []
    for base in order:
        sufs = sorted(groups[base], key=lambda s: effort_rank.get(s, 9))
        prefix = "agy:" if base.startswith("claude-") else ""
        if len(sufs) == 1:
            out.append(f"{prefix}{base}-{sufs[0]}")
        else:
            out.append(f"{prefix}{base}-{{{','.join(sufs)}}}")
    out.extend(singles)
    return out


# ---------------------------------------------------------------------------
# Subprocess streaming controller base class (Codex, Agy, DeepSeek)
# ---------------------------------------------------------------------------

def _mk_stream_text(delta: str, session_id: str | None = None) -> StreamEvent:
    return StreamEvent(
        uuid=uuid.uuid4().hex,
        session_id=session_id or "",
        event={"type": "content_block_delta", "delta": {"type": "text_delta", "text": delta}},
    )


def _mk_stream_thinking(session_id: str | None = None) -> StreamEvent:
    return StreamEvent(
        uuid=uuid.uuid4().hex,
        session_id=session_id or "",
        event={"type": "content_block_start", "content_block": {"type": "thinking"}},
    )


def _signal_proc_group(pid: int | None, sig: int) -> bool:
    """Send `sig` to the turn's dedicated process group (`start_new_session=True`),
    so grandchildren (tool shells, embedded servers) receive it even if an
    intermediate wrapper exits. Safe no-op when pid is None or already gone."""
    if not pid or pid <= 0 or pid == os.getpid():
        return False
    try:
        os.killpg(pid, sig)
        return True
    except OSError:
        return False


def _kill_turn_process_tree(pid: int | None) -> list[int]:
    """SIGKILL both the turn's process group and its /proc descendant subtree."""
    if not pid:
        return []
    killed = sigkill_subtree(pid)
    _signal_proc_group(pid, signal.SIGKILL)
    return killed


class _SubprocessHarnessController:
    """Shared controller base for turn-based NDJSON subprocess harnesses.

    Exposes the exact same public contract as `ClaudeController`:
      - properties: harness, busy, session_id, cwd, model, forced_model, effort,
                    shells, in_segment, last_activity
      - methods:    ask, interrupt, interrupt_turn, stop, kill, reset,
                    set_model, set_effort, set_cwd, get_cwd, get_effort,
                    context_usage, status, set_spontaneous_handler,
                    consume_interrupt_flag, consume_stuck_flag, valid_efforts
    """

    harness: str = ""
    resets_session_on_cwd_change: bool = True
    default_context_window: int = 200_000

    def __init__(
        self,
        cwd: str,
        session_file: str,
        cwd_file: str | None = None,
        model: str | None = None,
        max_budget_usd: float | None = None,
        effort: str | None = None,
    ) -> None:
        self.session_file = Path(session_file)
        self.cwd_file = Path(cwd_file) if cwd_file else None
        self.cwd = self._load_cwd() or str(cwd)
        self.session_id = self._load_session()
        valid = self.valid_efforts()
        self.effort = (effort if effort in valid else None) or DEFAULT_EFFORT
        self.forced_model = model or None
        self.max_budget_usd = max_budget_usd
        self._budget_warned = False
        self.model: str | None = None  # resolved model from runtime events
        self._proc: asyncio.subprocess.Process | None = None
        self._child_pid: int | None = None
        self._interrupted = False
        self._stuck_release = False
        self._lock = asyncio.Lock()
        self.in_segment = False
        self._seg_started_ts = 0.0
        self.last_activity = 0.0
        self.shells: dict[str, dict] = {}
        self._last_usage: dict | None = None

    def valid_efforts(self) -> tuple[str, ...]:
        return VALID_EFFORTS

    @property
    def busy(self) -> bool:
        return self.in_segment

    # --- session & cwd persistence -------------------------------------------
    def _load_session(self) -> str | None:
        try:
            sid = self.session_file.read_text(encoding="utf-8").strip()
            return sid or None
        except OSError:
            return None

    def _save_session(self) -> None:
        try:
            if self.session_id:
                self.session_file.parent.mkdir(parents=True, exist_ok=True)
                self.session_file.write_text(self.session_id, encoding="utf-8")
            elif self.session_file.exists():
                self.session_file.unlink()
        except OSError:
            pass

    def _load_cwd(self) -> str | None:
        if not self.cwd_file:
            return None
        try:
            v = self.cwd_file.read_text(encoding="utf-8").strip()
            return v or None
        except OSError:
            return None

    def _save_cwd(self) -> None:
        if not self.cwd_file:
            return
        try:
            self.cwd_file.write_text(self.cwd, encoding="utf-8")
        except OSError:
            pass

    def get_cwd(self) -> str:
        return self.cwd

    def get_effort(self) -> str | None:
        return self.effort

    async def set_cwd(self, path: str) -> bool:
        p = Path(path).expanduser()
        if not p.is_absolute():
            p = Path(self.cwd).expanduser() / p
        p = p.resolve()
        try:
            p.mkdir(parents=True, exist_ok=True)
        except OSError:
            return False
        async with self._lock:
            old_cwd, new_cwd = self.cwd, str(p)
            self.cwd = new_cwd
            self._save_cwd()
            if self.resets_session_on_cwd_change and self.session_id and new_cwd != old_cwd:
                log.info(
                    "%s: cwd changed (%s -> %s); starting fresh session in new dir",
                    self.harness, old_cwd, new_cwd,
                )
                self.session_id = None
                self._save_session()
                self._last_usage = None
        return True

    async def set_effort(self, level: str) -> bool:
        level = (level or "").strip().lower()
        if level not in self.valid_efforts():
            return False
        async with self._lock:
            self.effort = level
        return True

    async def set_model(self, model: str | None) -> bool:
        async with self._lock:
            self.forced_model = model or None
            self.model = None  # clear stale resolved id from prior turns
        return True

    def set_spontaneous_handler(self, handler) -> None:
        # Turn-based subprocess harnesses do not emit unprompted background turns.
        return

    def status(self) -> dict:
        now = asyncio.get_event_loop().time()
        return {
            "active": self.in_segment,
            "segment_secs": (now - self._seg_started_ts) if self.in_segment else 0,
            "shells": [dict(v) for v in self.shells.values()],
            "idle_secs": now - self.last_activity if self.last_activity else 0,
            "connected": self._proc is not None or self.session_id is not None,
        }

    async def context_usage(self):
        return dict(self._last_usage) if self._last_usage else None

    def _record_usage(self, total_tokens: int, max_tokens: int | None = None) -> None:
        if total_tokens <= 0:
            return
        mx = max_tokens or self.default_context_window
        pct = min(100.0, (total_tokens / mx) * 100.0) if mx > 0 else 0.0
        self._last_usage = {
            "totalTokens": total_tokens,
            "maxTokens": mx,
            "percentage": pct,
        }

    # --- hooks for concrete harness subclasses -------------------------------
    def _prepare_turn(
        self, prompt: str, *, resume_id: str | None
    ) -> tuple[list[str], bytes | None, dict[str, str], list[str]]:
        """Return (argv, stdin_bytes, env, temp_files_to_cleanup)."""
        raise NotImplementedError

    def _new_turn_state(self) -> dict:
        return {
            "started_ts": time.monotonic(),
            "turns": 0,
            "got_result": False,
            "got_progress": False,
            "answer_parts": [],
            "error_text": "",
            "resume_failed": False,
        }

    async def _handle_json_event(self, ev: dict, state: dict, on_event) -> None:
        raise NotImplementedError

    def _looks_like_resume_error(self, err_text: str) -> bool:
        low = (err_text or "").lower()
        return any(
            pat in low
            for pat in (
                "session not found",
                "conversation not found",
                "thread not found",
                "no such session",
                "unknown session",
                "was recorded in",
                "cannot be adopted",
                "failed to resume",
            )
        )

    # --- turn execution ------------------------------------------------------
    async def ask(self, prompt: str, on_event, on_system=None) -> None:
        async with self._lock:
            self._interrupted = False
            self._stuck_release = False
            if self.max_budget_usd is not None:
                if self.max_budget_usd <= 0:
                    msg = f"{self.harness}: max_budget_usd={self.max_budget_usd} — refusing turn"
                    log.warning(msg)
                    if on_event is not None:
                        await on_event(ResultMessage(
                            subtype="error", duration_ms=0, duration_api_ms=0,
                            is_error=True, num_turns=0,
                            session_id=self.session_id or "", result=msg,
                        ))
                    return
                if not self._budget_warned:
                    self._budget_warned = True
                    log.warning(
                        "%s: max_budget_usd=%s is configured, but this CLI does not enforce USD caps",
                        self.harness, self.max_budget_usd,
                    )
            try:
                os.makedirs(self.cwd, exist_ok=True)
            except OSError:
                pass
            if on_system is not None:
                try:
                    await on_system("session_started", {"id": self.session_id, "cwd": self.cwd})
                except Exception:
                    pass
            resumed_id = self.session_id
            state = await self._run_turn_once(prompt, on_event, resume_id=resumed_id)
            if (
                resumed_id
                and not self._interrupted
                and not self._stuck_release
                and not state["got_progress"]
                and state["resume_failed"]
            ):
                log.warning(
                    "%s: resume of session %s failed (%s) — starting fresh; prior history may be unavailable.",
                    self.harness, resumed_id, state["error_text"][:200],
                )
                self.session_id = None
                self._save_session()
                self._last_usage = None
                if on_system is not None:
                    try:
                        await on_system("session_started", {"id": None, "cwd": self.cwd})
                    except Exception:
                        pass
                await self._run_turn_once(prompt, on_event, resume_id=None)

    async def _run_turn_once(self, prompt: str, on_event, *, resume_id: str | None) -> dict:
        state = self._new_turn_state()
        temp_files: list[str] = []
        loop = asyncio.get_event_loop()
        self.in_segment = True
        self._seg_started_ts = loop.time()
        self.last_activity = loop.time()
        stderr_chunks: list[str] = []
        stderr_task = None
        stdin_task = None
        proc = None

        try:
            argv, stdin_bytes, env, temp_files = self._prepare_turn(prompt, resume_id=resume_id)
            if self._interrupted:
                return state
            real_cwd = os.path.realpath(self.cwd)
            log.info(
                "%s: spawning turn (session=%s cwd=%s model=%s effort=%s)",
                self.harness, (resume_id or "new")[:16], real_cwd,
                self.forced_model or "default", self.effort,
            )
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE if stdin_bytes is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=real_cwd,
                env=env,
                start_new_session=True,  # dedicated process group for clean subtree teardown
                limit=8 * 1024 * 1024,   # 8 MB line limit (large tool outputs / final JSON)
            )
            self._proc = proc
            self._child_pid = proc.pid
            if self._interrupted:
                _kill_turn_process_tree(proc.pid)
                return state

            async def _feed_stdin():
                if stdin_bytes is None or proc.stdin is None:
                    return
                try:
                    proc.stdin.write(stdin_bytes)
                    await proc.stdin.drain()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    try:
                        proc.stdin.close()
                    except Exception:
                        pass

            async def _drain_stderr():
                if proc.stderr is None:
                    return
                total = 0
                while True:
                    chunk = await proc.stderr.read(4096)
                    if not chunk:
                        break
                    text = chunk.decode("utf-8", "replace")
                    if total < 16384:
                        stderr_chunks.append(text)
                        total += len(text)
                    for ln in text.splitlines():
                        s = ln.strip()
                        if s:
                            log.debug("%s stderr: %s", self.harness, s[:400])

            # Start stdin writer and stderr drain concurrently BEFORE reading stdout
            # so >64KB prompts can never deadlock on OS pipe buffers.
            stdin_task = asyncio.create_task(_feed_stdin())
            stderr_task = asyncio.create_task(_drain_stderr())

            # Read NDJSON lines with STUCK_SECS silence safety net + short post-result grace.
            while proc.stdout is not None:
                wait_s = POST_RESULT_DRAIN_SECS if state["got_result"] else claude_driver.STUCK_POLL_SECS
                try:
                    raw_line = await asyncio.wait_for(proc.stdout.readline(), wait_s)
                except asyncio.TimeoutError:
                    if state["got_result"]:
                        # Turn already completed; a grandchild likely inherited stdout.
                        log.info("%s: turn finished; stopping stdout drain after %.1fs grace",
                                 self.harness, POST_RESULT_DRAIN_SECS)
                        break
                    idle = loop.time() - self.last_activity
                    if idle >= claude_driver.STUCK_SECS:
                        log.warning(
                            "%s ask: no stream activity for %.0fs — releasing turn (stuck)",
                            self.harness, idle,
                        )
                        self._stuck_release = True
                        _kill_turn_process_tree(self._child_pid)
                        break
                    continue
                except ValueError as e:
                    # Single NDJSON line exceeded StreamReader's 8 MB limit.
                    log.warning("%s: skipping oversized stdout line (%s)", self.harness, e)
                    continue
                if not raw_line:
                    break
                self.last_activity = loop.time()
                line = raw_line.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    log.debug("%s non-json stdout: %s", self.harness, line[:300])
                    continue
                if isinstance(ev, dict):
                    await self._handle_json_event(ev, state, on_event)

            if state["got_result"]:
                try:
                    rc = await asyncio.wait_for(proc.wait(), POST_RESULT_DRAIN_SECS)
                except asyncio.TimeoutError:
                    rc = 0
            else:
                rc = await proc.wait()

            for t in (stdin_task, stderr_task):
                if t is not None and not t.done():
                    try:
                        await asyncio.wait_for(t, 2.0)
                    except Exception:
                        t.cancel()

            stderr_text = "".join(stderr_chunks).strip()
            if self._interrupted or self._stuck_release:
                return state

            if not state["got_result"]:
                err_msg = state["error_text"] or stderr_text or f"{self.harness} exited with code {rc}"
                if resume_id and not state["got_progress"] and self._looks_like_resume_error(err_msg):
                    state["error_text"] = err_msg
                    state["resume_failed"] = True
                    return state
                elapsed_ms = int((time.monotonic() - state["started_ts"]) * 1000)
                if rc == 0 and state["answer_parts"]:
                    if on_event is not None:
                        await on_event(ResultMessage(
                            subtype="success",
                            duration_ms=elapsed_ms,
                            duration_api_ms=elapsed_ms,
                            is_error=False,
                            num_turns=max(1, state["turns"]),
                            session_id=self.session_id or "",
                            result="\n\n".join(state["answer_parts"]).strip(),
                        ))
                else:
                    if on_event is not None:
                        await on_event(ResultMessage(
                            subtype="error",
                            duration_ms=elapsed_ms,
                            duration_api_ms=elapsed_ms,
                            is_error=True,
                            num_turns=max(1, state["turns"]),
                            session_id=self.session_id or "",
                            result=err_msg[-1500:],
                        ))

            return state
        finally:
            for t in (stdin_task, stderr_task):
                if t is not None and not t.done():
                    t.cancel()
            # Guarantee no untracked autonomous subprocess outlives cancellation or error.
            if proc is not None and proc.returncode is None:
                _signal_proc_group(proc.pid, signal.SIGTERM)
                try:
                    await asyncio.wait_for(proc.wait(), 2.0)
                except BaseException:
                    _kill_turn_process_tree(proc.pid)
                    try:
                        await asyncio.wait_for(proc.wait(), 2.0)
                    except BaseException:
                        pass
            self.in_segment = False
            self._proc = None
            self._child_pid = None
            for tf in temp_files:
                try:
                    os.unlink(tf)
                except OSError:
                    pass

    # --- teardown & interrupt flags ------------------------------------------
    async def interrupt(self) -> None:
        proc = self._proc
        if proc is not None and proc.returncode is None:
            if not _signal_proc_group(proc.pid, signal.SIGINT):
                try:
                    proc.send_signal(signal.SIGINT)
                except ProcessLookupError:
                    pass

    async def interrupt_turn(self, settle: float = 10.0) -> bool:
        proc = self._proc
        if proc is None and not self.in_segment:
            return False
        self._interrupted = True
        if proc is not None and proc.returncode is None:
            pid = proc.pid
            if not _signal_proc_group(pid, signal.SIGINT):
                try:
                    proc.send_signal(signal.SIGINT)
                except ProcessLookupError:
                    return True
            try:
                await asyncio.wait_for(proc.wait(), min(settle, 4.0))
                _signal_proc_group(pid, signal.SIGTERM)  # sweep any lingering grandchildren
                return True
            except asyncio.TimeoutError:
                pass
            if not _signal_proc_group(pid, signal.SIGTERM):
                try:
                    proc.terminate()
                except ProcessLookupError:
                    return True
            try:
                await asyncio.wait_for(proc.wait(), max(1.0, settle - 4.0))
                return True
            except asyncio.TimeoutError:
                _kill_turn_process_tree(pid)
        return True

    def consume_interrupt_flag(self) -> bool:
        was = self._interrupted
        self._interrupted = False
        return was

    def consume_stuck_flag(self) -> bool:
        was = self._stuck_release
        self._stuck_release = False
        return was

    async def stop(self) -> None:
        proc = self._proc
        self._interrupted = True
        if proc is not None and proc.returncode is None:
            pid = proc.pid
            if not _signal_proc_group(pid, signal.SIGTERM):
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
            try:
                await asyncio.wait_for(proc.wait(), 3.0)
            except asyncio.TimeoutError:
                _kill_turn_process_tree(pid)
            else:
                _signal_proc_group(pid, signal.SIGKILL)  # ensure no orphaned grandchildren
        self.in_segment = False
        self.shells.clear()

    async def kill(self) -> list[int]:
        pid = self._child_pid
        self._interrupted = True
        killed = _kill_turn_process_tree(pid)
        self.in_segment = False
        self.shells.clear()
        self._proc = None
        self._child_pid = None
        return killed

    async def reset(self) -> None:
        if self.busy:
            await self.stop()
        async with self._lock:
            self.session_id = None
            self._save_session()
            self._last_usage = None
            self.model = None


# ---------------------------------------------------------------------------
# 1. Codex Controller (`codex exec --json` / `codex exec resume --json`)
# ---------------------------------------------------------------------------

_IMAGE_PATH_RE = re.compile(
    r"saved at ([^\]\n]+?\.(?:jpg|jpeg|png|webp|gif|bmp))(?=[.,\s\]])",
    re.I,
)


class CodexController(_SubprocessHarnessController):
    """Drives OpenAI Codex CLI in full-autonomy JSONL mode with session resume."""

    harness = "codex"
    resets_session_on_cwd_change = True
    default_context_window = 272_000

    def valid_efforts(self) -> tuple[str, ...]:
        return CODEX_VALID_EFFORTS

    def _new_turn_state(self) -> dict:
        s = super()._new_turn_state()
        s["last_was_text"] = False
        return s

    def _effective_model(self) -> str | None:
        m = self.forced_model
        if m and m.lower() in CODEX_FAMILY_ALIASES:
            return codex_family_latest(m)
        return m

    def _prepare_turn(
        self, prompt: str, *, resume_id: str | None
    ) -> tuple[list[str], bytes | None, dict[str, str], list[str]]:
        bin_path = resolve_binary("codex")
        if not bin_path:
            raise RuntimeError("codex CLI not found in PATH or ~/.nvm")
        eff_model = self._effective_model()
        eff_level = codex_clamp_effort(eff_model, self.effort)
        # codex exec JSONL doesn't echo the model slug in thread.started.
        self.model = eff_model or ambient_codex_model() or self.model

        # Attach incoming Telegram images natively via -i (deduplicated).
        image_args: list[str] = []
        seen_imgs: set[str] = set()
        for match in _IMAGE_PATH_RE.findall(prompt):
            p = match.strip()
            if p not in seen_imgs and os.path.isfile(p):
                seen_imgs.add(p)
                image_args += ["-i", p]

        common = [
            "--json",
            "--dangerously-bypass-approvals-and-sandbox",
            "--skip-git-repo-check",
        ]
        if eff_model:
            common += ["-m", eff_model]
        if eff_level:
            common += ["-c", f'model_reasoning_effort="{eff_level}"']
        common += image_args

        if resume_id:
            argv = [bin_path, "exec", "resume", *common, resume_id, "-"]
        else:
            argv = [bin_path, "exec", *common, "-C", os.path.realpath(self.cwd), "-"]

        env = subprocess_env_for_binary(bin_path)
        return argv, prompt.encode("utf-8"), env, []

    async def _handle_json_event(self, ev: dict, state: dict, on_event) -> None:
        etype = ev.get("type", "")

        if etype == "thread.started":
            tid = ev.get("thread_id")
            if tid and tid != self.session_id:
                self.session_id = tid
                self._save_session()
            if on_event is not None:
                await on_event(SystemMessage(
                    subtype="init",
                    data={"session_id": self.session_id, "model": self.model or ""},
                ))
            return

        if etype == "turn.started":
            state["turns"] += 1
            return

        if etype == "item.started":
            item = ev.get("item") or {}
            itype = item.get("type", "")
            iid = item.get("id") or uuid.uuid4().hex
            if itype == "command_execution":
                state["got_progress"] = True
                state["last_was_text"] = False
                cmd = item.get("command", "")
                if on_event is not None:
                    await on_event(AssistantMessage(
                        content=[ToolUseBlock(id=iid, name="Bash", input={"command": cmd})],
                        model=self.model or "codex",
                    ))
            elif itype == "mcp_tool_call":
                state["got_progress"] = True
                state["last_was_text"] = False
                server = item.get("server") or ""
                tool = item.get("tool") or "mcp"
                name = f"{server}:{tool}" if server else tool
                if on_event is not None:
                    await on_event(AssistantMessage(
                        content=[ToolUseBlock(id=iid, name=name, input=item.get("arguments") or {})],
                        model=self.model or "codex",
                    ))
            elif itype == "web_search":
                state["got_progress"] = True
                state["last_was_text"] = False
                if on_event is not None:
                    await on_event(AssistantMessage(
                        content=[ToolUseBlock(id=iid, name="WebSearch", input={"query": item.get("query", "")})],
                        model=self.model or "codex",
                    ))
            elif itype == "reasoning":
                state["last_was_text"] = False
                if on_event is not None:
                    await on_event(_mk_stream_thinking(self.session_id))
            return

        if etype == "item.completed":
            item = ev.get("item") or {}
            itype = item.get("type", "")
            iid = item.get("id") or uuid.uuid4().hex

            if itype == "error":
                # Codex emits non-fatal deprecation notices as item.type=="error" before turns.
                msg = item.get("message", "")
                log.info("codex notice: %s", msg[:300])
                return

            if itype == "command_execution":
                state["got_progress"] = True
                out = item.get("aggregated_output", "")
                rc = item.get("exit_code")
                is_err = (rc not in (None, 0)) or (item.get("status") == "failed")
                if on_event is not None:
                    await on_event(UserMessage(
                        content=[ToolResultBlock(tool_use_id=iid, content=out, is_error=is_err)]
                    ))
                return

            if itype == "file_change":
                state["got_progress"] = True
                state["last_was_text"] = False
                changes = item.get("changes") or []
                paths = ", ".join(c.get("path", "") for c in changes if isinstance(c, dict) and c.get("path"))
                is_err = item.get("status") == "failed"
                if on_event is not None:
                    await on_event(AssistantMessage(
                        content=[ToolUseBlock(id=iid, name="Edit", input={"file_path": paths or "(files)"})],
                        model=self.model or "codex",
                    ))
                    await on_event(UserMessage(
                        content=[ToolResultBlock(tool_use_id=iid, content=item.get("status", "ok"), is_error=is_err)]
                    ))
                return

            if itype == "mcp_tool_call":
                state["got_progress"] = True
                err = item.get("error")
                res = item.get("result")
                content = str(err if err else (res if res is not None else ""))
                if on_event is not None:
                    await on_event(UserMessage(
                        content=[ToolResultBlock(
                            tool_use_id=iid,
                            content=content,
                            is_error=bool(err) or item.get("status") == "failed",
                        )]
                    ))
                return

            if itype == "reasoning":
                state["last_was_text"] = False
                txt = item.get("text", "")
                if txt and on_event is not None:
                    await on_event(AssistantMessage(
                        content=[ThinkingBlock(thinking=txt, signature="")],
                        model=self.model or "codex",
                    ))
                return

            if itype == "todo_list":
                state["last_was_text"] = False
                if on_event is not None:
                    await on_event(AssistantMessage(
                        content=[ToolUseBlock(id=iid, name="TodoWrite", input={})],
                        model=self.model or "codex",
                    ))
                return

            if itype == "agent_message":
                txt = item.get("text", "")
                if txt:
                    state["got_progress"] = True
                    # Separate consecutive agent_message items without an intervening tool
                    # so streamed text matches turn.completed's `\n\n`-joined result.
                    delta = ("\n\n" + txt) if (state["last_was_text"] and not txt.startswith("\n")) else txt
                    state["answer_parts"].append(txt)
                    state["last_was_text"] = True
                    if on_event is not None:
                        await on_event(_mk_stream_text(delta, self.session_id))
                        await on_event(AssistantMessage(
                            content=[TextBlock(text=txt)],
                            model=self.model or "codex",
                        ))
                return
            return

        if etype == "turn.completed":
            usage = ev.get("usage") or {}
            total = int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0)
            self._record_usage(total)
            state["got_result"] = True
            elapsed_ms = int((time.monotonic() - state["started_ts"]) * 1000)
            if on_event is not None:
                await on_event(ResultMessage(
                    subtype="success",
                    duration_ms=elapsed_ms,
                    duration_api_ms=elapsed_ms,
                    is_error=False,
                    num_turns=max(1, state["turns"]),
                    session_id=self.session_id or "",
                    result="\n\n".join(state["answer_parts"]).strip(),
                ))
            return

        if etype in ("turn.failed", "error"):
            err = ev.get("error")
            if isinstance(err, dict):
                msg = err.get("message") or json.dumps(err)
            else:
                msg = str(err or ev.get("message") or "codex turn failed")
            if state["resume_failed"]:
                return  # already marked for fresh retry; suppress trailing error event
            state["error_text"] = msg
            if self._looks_like_resume_error(msg) and not state["got_progress"]:
                state["resume_failed"] = True
                return
            if etype == "error":
                # Keep recording error text; wait for turn.failed / process exit so a
                # non-fatal error event before turn.completed does not prematurely close.
                log.warning("codex error event: %s", msg[:300])
                return
            state["got_result"] = True
            elapsed_ms = int((time.monotonic() - state["started_ts"]) * 1000)
            if on_event is not None:
                await on_event(ResultMessage(
                    subtype="error",
                    duration_ms=elapsed_ms,
                    duration_api_ms=elapsed_ms,
                    is_error=True,
                    num_turns=max(1, state["turns"]),
                    session_id=self.session_id or "",
                    result=msg,
                ))
            return


# ---------------------------------------------------------------------------
# 2. Antigravity Controller (`agy --no-server --input-format stream-json --output-format stream-json`)
# ---------------------------------------------------------------------------

class AgyController(_SubprocessHarnessController):
    """Drives Antigravity CLI (`agy`) in full-autonomy stream-json mode with
    embedded language server (`--no-server`, so kill/lock always tears down the
    whole turn), conversation persistence/resume, and model/effort suffix alignment."""

    harness = "agy"
    resets_session_on_cwd_change = False
    default_context_window = 1_000_000

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        _, suf = _split_agy_effort_suffix(self.forced_model or "")
        self._prefer_model_suffix = suf is not None
        # Keep self.effort in sync with an explicitly suffixed model id so `bot status`
        # matches the `--effort` flag passed to `agy`.
        if suf is not None:
            self.effort = suf

    def valid_efforts(self) -> tuple[str, ...]:
        return AGY_VALID_EFFORTS

    async def set_model(self, model: str | None) -> bool:
        async with self._lock:
            self.forced_model = model or None
            self.model = None
            _, suf = _split_agy_effort_suffix(self.forced_model or "")
            self._prefer_model_suffix = suf is not None
            if suf is not None:
                self.effort = suf
        return True

    async def set_effort(self, level: str) -> bool:
        level = (level or "").strip().lower()
        if level not in self.valid_efforts():
            return False
        async with self._lock:
            self.effort = level
            self.model = None
            self._prefer_model_suffix = False
            if self.forced_model and _split_agy_effort_suffix(self.forced_model)[1] is not None:
                aligned, aligned_eff = agy_align_model_effort(
                    self.forced_model, level, prefer_model_suffix=False
                )
                if aligned:
                    self.forced_model = aligned
                    self.effort = aligned_eff
        return True

    def _new_turn_state(self) -> dict:
        s = super()._new_turn_state()
        s["seen_tools"] = set()
        s["done_tools"] = set()
        s["step_texts"] = {}  # step_key -> accumulated text for sentinel checks
        s["anon_step"] = 0
        return s

    def _prepare_turn(
        self, prompt: str, *, resume_id: str | None
    ) -> tuple[list[str], bytes | None, dict[str, str], list[str]]:
        bin_path = resolve_binary("agy")
        if not bin_path:
            raise RuntimeError("agy CLI not found in PATH or ~/.local/bin")

        aligned_model, aligned_effort = agy_align_model_effort(
            self.forced_model,
            self.effort,
            prefer_model_suffix=self._prefer_model_suffix,
        )

        # Slash commands like /compact are answered by the CLI itself and are
        # unavailable under --input-format stream-json — use --print=/compact.
        is_slash = prompt.strip().startswith("/") and "\n" not in prompt.strip()
        argv = [bin_path, "--no-server", "--dangerously-skip-permissions"]
        if resume_id:
            argv += ["--resume", resume_id]
        if aligned_model:
            argv += ["--model", aligned_model]
        if aligned_effort:
            argv += ["--effort", aligned_effort]

        if is_slash:
            argv += ["--output-format", "stream-json", f"--print={prompt.strip()}"]
            stdin_bytes = None
        else:
            argv += [
                "--disable-slash-commands",
                "--input-format", "stream-json",
                "--output-format", "stream-json",
                "--print=",
            ]
            payload = json.dumps(
                {"event": "user", "message": {"role": "user", "content": prompt}},
                ensure_ascii=False,
            ) + "\n"
            stdin_bytes = payload.encode("utf-8")

        env = subprocess_env_for_binary(bin_path, strip_vars=_AGY_STRIP_ENV)
        return argv, stdin_bytes, env, []

    async def _handle_json_event(self, ev: dict, state: dict, on_event) -> None:
        kind = ev.get("event", "")
        cid = ev.get("conversation_id")
        if cid and cid != self.session_id:
            self.session_id = cid
            self._save_session()

        if kind == "init":
            init_data = ev.get("init") or {}
            mdl = init_data.get("model")
            if mdl:
                self.model = mdl
            if on_event is not None:
                await on_event(SystemMessage(
                    subtype="init",
                    data={"session_id": self.session_id, "model": self.model or ""},
                ))
            return

        if kind == "step_update":
            su = ev.get("step_update") or {}
            stype = su.get("step_type", "")
            sstate = su.get("state", "")
            idx = su.get("step_index")
            if idx is None:
                state["anon_step"] += 1
                idx = f"anon-{state['anon_step']}"
            tid = f"agy-step-{idx}"

            if stype == "tool":
                tinfo = su.get("tool_info") or {}
                tname = su.get("tool_name") or tinfo.get("name") or "tool"
                params = tinfo.get("parameters") if isinstance(tinfo.get("parameters"), dict) else {}
                if idx not in state["seen_tools"]:
                    state["seen_tools"].add(idx)
                    state["got_progress"] = True
                    if on_event is not None:
                        await on_event(AssistantMessage(
                            content=[ToolUseBlock(id=tid, name=tname, input=params)],
                            model=self.model or "agy",
                        ))
                if sstate in ("DONE", "ERROR", "FAILED", "CANCELLED") and idx not in state["done_tools"]:
                    state["done_tools"].add(idx)
                    out = tinfo.get("output") or tinfo.get("error") or ""
                    is_err = sstate in ("ERROR", "FAILED") or bool(tinfo.get("error"))
                    if on_event is not None:
                        await on_event(UserMessage(
                            content=[ToolResultBlock(tool_use_id=tid, content=str(out), is_error=is_err)]
                        ))
                return

            if stype == "agent_response":
                usage = su.get("usage") or {}
                if usage.get("total_tokens"):
                    self._record_usage(int(usage["total_tokens"]))
                elif usage.get("input_tokens"):
                    self._record_usage(int(usage["input_tokens"]) + int(usage.get("output_tokens") or 0))
                thinking = su.get("thinking_delta") or su.get("thought_delta") or su.get("thinking")
                if thinking and on_event is not None:
                    await on_event(_mk_stream_thinking(self.session_id))
                delta = su.get("text_delta") or ""
                if delta:
                    state["got_progress"] = True
                    state["answer_parts"].append(delta)
                    state["step_texts"][idx] = state["step_texts"].get(idx, "") + delta
                    if on_event is not None:
                        await on_event(_mk_stream_text(delta, self.session_id))
                if sstate == "DONE":
                    step_txt = state["step_texts"].get(idx, "")
                    if step_txt and on_event is not None:
                        await on_event(AssistantMessage(
                            content=[TextBlock(text=step_txt)],
                            model=self.model or "agy",
                        ))
                return
            return

        if kind == "result":
            res = ev.get("result") or {}
            rcid = res.get("conversation_id")
            if rcid and rcid != self.session_id:
                self.session_id = rcid
                self._save_session()
            usage = res.get("usage") or {}
            if usage.get("total_tokens"):
                self._record_usage(int(usage["total_tokens"]))
            status = str(res.get("status") or "").upper()
            is_err = status != "SUCCESS"
            err_msg = str(res.get("error") or "")
            if is_err and not err_msg:
                # Let _run_turn_once surface stderr diagnostics instead of an empty error.
                return
            if is_err and self._looks_like_resume_error(err_msg) and not state["got_progress"]:
                state["error_text"] = err_msg
                state["resume_failed"] = True
                return
            state["got_result"] = True
            dur_ms = int(float(res.get("duration_seconds") or 0) * 1000)
            num_turns = int(res.get("num_turns") or 1)
            text = err_msg if is_err else (res.get("response") or "".join(state["answer_parts"]))
            if on_event is not None:
                await on_event(ResultMessage(
                    subtype="success" if not is_err else (res.get("finished_reason") or "error"),
                    duration_ms=dur_ms,
                    duration_api_ms=dur_ms,
                    is_error=is_err,
                    num_turns=max(1, num_turns),
                    session_id=self.session_id or "",
                    result=str(text).strip(),
                ))
            return


# ---------------------------------------------------------------------------
# 3. DeepSeek Harness Controller (`dsh --profile headless --json`)
# ---------------------------------------------------------------------------

class DshController(_SubprocessHarnessController):
    """Drives DeepSeek Harness (`dsh --profile headless --json`) in full-autonomy
    mode with session resume and per-turn model/effort/credentials patch overlay."""

    harness = "dsk"
    resets_session_on_cwd_change = True
    default_context_window = 1_048_576

    def valid_efforts(self) -> tuple[str, ...]:
        return DSK_VALID_EFFORTS

    def _new_turn_state(self) -> dict:
        s = super()._new_turn_state()
        s["step_text"] = ""
        return s

    def _effective_model(self) -> str:
        m = (self.forced_model or "").strip().lower()
        if not m:
            return DSK_DEFAULT_MODEL
        return _DSK_ALIASES.get(m, m)

    def _build_patch_yaml(self, model_id: str, dsk_effort: str) -> str:
        # Enable `credentials` so ~/.dsh/.credentials.yaml works even under GNOME
        # autostart where ~/.bashrc's DEEPSEEK_API_KEY export is absent, and set
        # `agent-default-model` for the requested model & reasoningEffort.
        return (
            "- id: credentials\n"
            "  disabled: false\n"
            "- id: agent-default-model\n"
            "  config:\n"
            "    provider: deepseek-official\n"
            f"    model: {json.dumps(model_id)}\n"
            f"    reasoningEffort: {json.dumps(dsk_effort)}\n"
        )

    def _prepare_turn(
        self, prompt: str, *, resume_id: str | None
    ) -> tuple[list[str], bytes | None, dict[str, str], list[str]]:
        bin_path = resolve_binary("dsh")
        if not bin_path:
            raise RuntimeError("dsh CLI not found in PATH or ~/.nvm")
        model_id = self._effective_model()
        dsk_effort = dsk_clamp_effort(self.effort)
        self.model = model_id

        fd, patch_path = tempfile.mkstemp(prefix="cg-dsh-patch-", suffix=".yml")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(self._build_patch_yaml(model_id, dsk_effort))
        except Exception:
            try:
                os.unlink(patch_path)
            except OSError:
                pass
            raise

        argv = [
            bin_path,
            "--profile", "headless",
            "--patch", patch_path,
            "--json",
            "--permission-mode", "danger-full-access",
            "--approval-policy", "never",
        ]
        if resume_id:
            argv += ["--session-id", resume_id]
        argv.append("-")

        env = subprocess_env_for_binary(
            bin_path,
            extra_env={"DSH_PERMISSION_MODE": "danger-full-access"},
        )
        return argv, prompt.encode("utf-8"), env, [patch_path]

    async def _handle_json_event(self, ev: dict, state: dict, on_event) -> None:
        etype = ev.get("type", "")

        if etype == "session":
            sid = ev.get("sessionId")
            if sid and sid != self.session_id:
                self.session_id = sid
                self._save_session()
            if on_event is not None:
                await on_event(SystemMessage(
                    subtype="init",
                    data={"session_id": self.session_id, "model": self.model or DSK_DEFAULT_MODEL},
                ))
            return

        if etype == "status":
            phase = ev.get("phase", "")
            if phase == "step_start":
                state["turns"] += 1
                state["step_text"] = ""
            elif phase == "step_end":
                usage = ev.get("usage") or {}
                total = int(usage.get("totalTokens") or 0)
                if not total:
                    total = int(usage.get("inputTokens") or 0) + int(usage.get("outputTokens") or 0)
                self._record_usage(total)
            return

        if etype == "thinking":
            txt = ev.get("text", "")
            if txt and on_event is not None:
                await on_event(AssistantMessage(
                    content=[ThinkingBlock(thinking=txt, signature="")],
                    model=self.model or DSK_DEFAULT_MODEL,
                ))
            return

        if etype == "tool_call":
            state["got_progress"] = True
            cid = ev.get("callId") or uuid.uuid4().hex
            tool = ev.get("tool") or "tool"
            inp = ev.get("input")
            if not isinstance(inp, dict):
                inp = {"input": inp} if inp is not None else {}
            if on_event is not None:
                await on_event(AssistantMessage(
                    content=[ToolUseBlock(id=cid, name=tool, input=inp)],
                    model=self.model or DSK_DEFAULT_MODEL,
                ))
            return

        if etype == "tool_result":
            state["got_progress"] = True
            cid = ev.get("callId") or ""
            status = ev.get("status", "completed")
            err = ev.get("error")
            is_err = (status == "error") or bool(err)
            res_text = ev.get("result", "")
            if not res_text and err:
                res_text = err.get("message", str(err)) if isinstance(err, dict) else str(err)
            if on_event is not None:
                await on_event(UserMessage(
                    content=[ToolResultBlock(tool_use_id=cid, content=str(res_text), is_error=is_err)]
                ))
            return

        if etype == "text":
            txt = ev.get("text", "")
            if txt:
                state["got_progress"] = True
                state["answer_parts"].append(txt)
                state["step_text"] += txt
                if on_event is not None:
                    await on_event(_mk_stream_text(txt, self.session_id))
                    # Feed accumulated step_text so chunked deltas cannot split SENTINEL.
                    await on_event(AssistantMessage(
                        content=[TextBlock(text=state["step_text"])],
                        model=self.model or DSK_DEFAULT_MODEL,
                    ))
            return

        if etype == "final":
            sid = ev.get("sessionId")
            if sid and sid != self.session_id:
                self.session_id = sid
                self._save_session()
            if state["resume_failed"]:
                return
            reason = ev.get("reason")
            if isinstance(reason, dict):
                kind = reason.get("kind")
                err_obj = reason.get("error")
            elif isinstance(reason, str):
                kind = reason
                err_obj = None
            else:
                kind = None
                err_obj = None
            final_text = ev.get("text") or "".join(state["answer_parts"])
            is_err = (kind != "completed") if kind is not None else (not bool(str(final_text).strip()))
            if isinstance(err_obj, dict):
                err_msg = err_obj.get("message") or err_obj.get("code") or json.dumps(err_obj)
            else:
                err_msg = str(err_obj or kind or "dsh error")
            if is_err and self._looks_like_resume_error(err_msg) and not state["got_progress"]:
                state["error_text"] = err_msg
                state["resume_failed"] = True
                return
            state["got_result"] = True
            elapsed_ms = int((time.monotonic() - state["started_ts"]) * 1000)
            text = err_msg if is_err else final_text
            if on_event is not None:
                await on_event(ResultMessage(
                    subtype="success" if not is_err else (kind or "error"),
                    duration_ms=elapsed_ms,
                    duration_api_ms=elapsed_ms,
                    is_error=is_err,
                    num_turns=max(1, state["turns"]),
                    session_id=self.session_id or "",
                    result=str(text).strip(),
                ))
            return

        if etype == "error":
            err = ev.get("error")
            msg = err.get("message", str(err)) if isinstance(err, dict) else str(err or ev.get("message") or "dsh error")
            if state["resume_failed"]:
                return
            state["error_text"] = msg
            if self._looks_like_resume_error(msg) and not state["got_progress"]:
                state["resume_failed"] = True
                return
            state["got_result"] = True
            elapsed_ms = int((time.monotonic() - state["started_ts"]) * 1000)
            if on_event is not None:
                await on_event(ResultMessage(
                    subtype="error",
                    duration_ms=elapsed_ms,
                    duration_api_ms=elapsed_ms,
                    is_error=True,
                    num_turns=max(1, state["turns"]),
                    session_id=self.session_id or "",
                    result=msg,
                ))
            return


# ---------------------------------------------------------------------------
# 4. MultiHarnessController — one stable controller per Session
# ---------------------------------------------------------------------------

_DRIVER_CLASSES = {
    "claude": ClaudeController,
    "codex": CodexController,
    "agy": AgyController,
    "dsk": DshController,
}


def session_file_for_harness(base_session_file: str, bot_name: str, harness: str) -> str:
    """Per-(bot, harness) session file path.

    For `claude`, keeps the exact legacy path (`session.id` for the default bot,
    `session.<bot>.id` for named bots) so existing installs resume untouched.
    For other harnesses, namespaces cleanly as `session.<bot>.<harness>.id` in
    the same directory — zero collisions even if a bot is named `codex` or `agy`.
    """
    if harness == "claude":
        return base_session_file
    base = Path(base_session_file)
    return str(base.parent / f"session.{bot_name}.{harness}.id")


class MultiHarnessController:
    """Stable per-Session controller that transparently switches between harnesses
    (`claude`, `codex`, `agy`, `dsk`) when `bot model` (or `config.json`) selects a
    model on another backend.

    Each (session, harness) pair keeps its own persisted session ID file, so
    switching Claude -> Codex -> Claude preserves BOTH conversations. The object
    identity of `session.controller` (and `bot.controller`) never changes across
    switches.
    """

    def __init__(
        self,
        cwd: str,
        session_file: str,
        cwd_file: str | None = None,
        *,
        bot_name: str = "claude",
        harness: str = "claude",
        model: str | None = None,
        default_harness: str | None = None,
        default_model: str | None = None,
        max_budget_usd: float | None = None,
        effort: str | None = None,
    ) -> None:
        self._bot_name = bot_name
        self._base_cwd = str(cwd)
        self._base_session_file = str(session_file)
        self._cwd_file = str(cwd_file) if cwd_file else None
        self.max_budget_usd = max_budget_usd
        self._init_effort = effort
        self.harness = canonical_harness(harness) or "claude"
        self.default_harness = canonical_harness(default_harness) or self.harness
        self.default_model = default_model
        self._switch_lock = asyncio.Lock()
        self._spontaneous_sink = None
        self._drivers: dict[str, object] = {}
        self._get_or_create_driver(self.harness, model=model, effort=effort)

    def _get_or_create_driver(
        self,
        harness: str,
        *,
        model: str | None = None,
        effort: str | None = None,
        cwd: str | None = None,
    ):
        drv = self._drivers.get(harness)
        if drv is not None:
            return drv
        cls = _DRIVER_CLASSES.get(harness, ClaudeController)
        sf = session_file_for_harness(self._base_session_file, self._bot_name, harness)
        cur_cwd = (
            cwd
            if cwd is not None
            else (self._drivers[self.harness].cwd if self.harness in self._drivers else self._base_cwd)
        )
        cur_effort = (
            effort
            if effort is not None
            else (self._drivers[self.harness].effort if self.harness in self._drivers else self._init_effort)
        )
        drv = cls(
            cur_cwd,
            sf,
            self._cwd_file,
            model=model,
            max_budget_usd=self.max_budget_usd,
            effort=cur_effort,
        )
        if self._spontaneous_sink is not None:
            drv.set_spontaneous_handler(self._spontaneous_sink)
        self._drivers[harness] = drv
        return drv

    @property
    def active(self):
        return self._drivers[self.harness]

    async def acquire_active(self):
        """Snapshot the active driver cleanly (synchronized against in-progress
        `set_model` switches so a queued turn never sees a half-configured driver)."""
        async with self._switch_lock:
            return self.active

    # --- proxied state properties (drop-in compatibility with ClaudeController)
    @property
    def busy(self) -> bool:
        return bool(self.active.busy)

    @property
    def session_id(self) -> str | None:
        return self.active.session_id

    @session_id.setter
    def session_id(self, value: str | None) -> None:
        self.active.session_id = value

    @property
    def forced_model(self) -> str | None:
        return self.active.forced_model

    @forced_model.setter
    def forced_model(self, value: str | None) -> None:
        self.active.forced_model = value

    @property
    def model(self) -> str | None:
        return self.active.model

    @model.setter
    def model(self, value: str | None) -> None:
        self.active.model = value

    @property
    def effort(self) -> str | None:
        return self.active.effort

    @effort.setter
    def effort(self, value: str | None) -> None:
        self.active.effort = value

    @property
    def cwd(self) -> str:
        return self.active.cwd

    @cwd.setter
    def cwd(self, value: str) -> None:
        for drv in self._drivers.values():
            drv.cwd = value

    @property
    def shells(self) -> dict:
        return self.active.shells

    def valid_efforts(self) -> tuple[str, ...]:
        fn = getattr(self.active, "valid_efforts", None)
        return fn() if callable(fn) else VALID_EFFORTS

    def get_cwd(self) -> str:
        return self.active.get_cwd()

    def get_effort(self) -> str | None:
        return self.active.get_effort()

    def set_spontaneous_handler(self, handler) -> None:
        self._spontaneous_sink = handler
        for drv in self._drivers.values():
            drv.set_spontaneous_handler(handler)

    def status(self) -> dict:
        return self.active.status()

    async def context_usage(self):
        return await self.active.context_usage()

    async def set_cwd(self, path: str) -> bool:
        """Switch cwd across every harness cleanly: cached Claude sessions migrate
        their transcripts, cached cwd-bound drivers (Codex/DSH) reset their session
        id, and stale on-disk session files for uninstantiated cwd-bound harnesses
        are removed so they cannot silently resume in the old directory."""
        async with self._switch_lock:
            old_cwd = self.active.get_cwd()
            ok = await self.active.set_cwd(path)
            if not ok:
                return False
            new_cwd = self.active.get_cwd()
            for h, drv in list(self._drivers.items()):
                if h != self.harness:
                    await drv.set_cwd(new_cwd)
            if new_cwd != old_cwd:
                for h, cls in _DRIVER_CLASSES.items():
                    if h not in self._drivers and getattr(cls, "resets_session_on_cwd_change", False):
                        sf = Path(session_file_for_harness(self._base_session_file, self._bot_name, h))
                        try:
                            if sf.exists():
                                sf.unlink()
                                log.info("%s: cleared stale %s session file after cwd change", self._bot_name, h)
                        except OSError:
                            pass
            return True

    async def set_effort(self, level: str) -> bool:
        return await self.active.set_effort(level)

    async def set_model(self, model: str | None, harness: str | None = None) -> bool:
        """Set model (and optionally switch harness) for subsequent turns.
        When `harness` is None and `model` is None, reverts to `default_harness`
        and `default_model` (per-install default from instance.json, or None)."""
        async with self._switch_lock:
            if harness is None and model is None:
                target_h = self.default_harness
                model = self.default_model
            elif harness is None:
                target_h = self.harness
            else:
                target_h = canonical_harness(harness) or self.harness

            if target_h == self.harness:
                return await self.active.set_model(model)

            # Switching harnesses: wait for any in-flight user turn on old_drv so we
            # never swap mid-turn, then disconnect any persistent Claude SDK client
            # unconditionally (so spontaneous turns cannot leak after switching away).
            old_drv = self.active
            old_lock = getattr(old_drv, "_lock", None)
            if old_lock is not None:
                async with old_lock:
                    if getattr(old_drv, "_client", None) is not None:
                        try:
                            await old_drv.stop()
                        except Exception:
                            pass
            elif getattr(old_drv, "_client", None) is not None:
                try:
                    await old_drv.stop()
                except Exception:
                    pass

            cur_cwd = old_drv.get_cwd()
            cur_effort = old_drv.get_effort()
            # Configure target driver COMPLETELY before publishing `self.harness = target_h`.
            new_drv = self._get_or_create_driver(
                target_h, model=model, effort=cur_effort, cwd=cur_cwd
            )
            valid_fn = getattr(new_drv, "valid_efforts", None)
            new_valid = valid_fn() if callable(valid_fn) else VALID_EFFORTS
            if cur_effort and cur_effort in new_valid:
                await new_drv.set_effort(cur_effort)
            await new_drv.set_model(model)
            self.harness = target_h
            log.info(
                "session[%s]: switched harness -> %s (model=%s, session=%s)",
                self._bot_name, target_h, model or "default", (new_drv.session_id or "new")[:16],
            )
            return True

    async def ask(self, prompt: str, on_event, on_system=None) -> None:
        drv = await self.acquire_active()
        await drv.ask(prompt, on_event, on_system=on_system)

    async def interrupt(self) -> None:
        await self.active.interrupt()

    async def interrupt_turn(self, settle: float = 10.0) -> bool:
        return await self.active.interrupt_turn(settle=settle)

    def consume_interrupt_flag(self) -> bool:
        return self.active.consume_interrupt_flag()

    def consume_stuck_flag(self) -> bool:
        return self.active.consume_stuck_flag()

    async def stop(self) -> None:
        await self.active.stop()

    async def kill(self) -> list[int]:
        killed: list[int] = []
        for drv in list(self._drivers.values()):
            killed.extend(await drv.kill())
        return killed

    async def reset(self) -> None:
        await self.active.reset()


def default_model_for_harness(harness: str) -> str | None:
    """Effective default model for an unforced session on `harness`."""
    if harness == "claude":
        return default_model_guard() or ambient_default_model()
    if harness == "codex":
        return ambient_codex_model()
    if harness == "dsk":
        return DSK_DEFAULT_MODEL
    if harness == "agy":
        return None  # agy picks its configured default; resolved on init
    return None
