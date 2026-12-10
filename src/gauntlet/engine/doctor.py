"""``gauntlet doctor`` — environment validation (FR-1.3, FR-1.5).

Validates that a clone is ready to run a pipeline: the agent CLIs are installed
(and their versions match what the pin file verified), the judge is startable,
the hook wiring is in place, and an ApiAdapter credential is present in the
environment (never in repo config — FR-1.4). Each check yields an actionable
:class:`CheckResult`; the CLI prints them and exits non-zero if any FAILs.

The checks take their environment through an injectable :class:`DoctorProbes`
so the unit suite can simulate broken environments (missing CLI, stale version,
absent hooks, missing key) without touching the real machine — the live CLI
probes only run when the real default probes are used.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from gauntlet import __version__
from gauntlet.adapters.process import resolve_argv0
from gauntlet.engine.init import HOOK_COMMAND
from gauntlet.pins import PinFile, load_pins, pin_file_path

OK = "ok"
WARN = "warn"
FAIL = "fail"

# The two agent CLIs doctor checks for and pins.
AGENT_CLIS = ("claude", "codex")

# model-name prefix -> the env var that must carry its key (FR-1.4). Matched
# case-insensitively against the start of the configured model name.
_KEY_BY_PREFIX = {
    "gpt": "OPENAI_API_KEY",
    "o1": "OPENAI_API_KEY",
    "o3": "OPENAI_API_KEY",
    "o4": "OPENAI_API_KEY",
    "openai/": "OPENAI_API_KEY",
    "claude": "ANTHROPIC_API_KEY",
    "anthropic/": "ANTHROPIC_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "google/": "GEMINI_API_KEY",
}

# Credential literals that must never appear in committed repo config (FR-1.4).
_SECRET_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9_-]{16,}"),       # OpenAI / Anthropic style keys
    re.compile(r"AKIA[0-9A-Z]{16}"),            # AWS access key id
    re.compile(r"AIza[0-9A-Za-z_-]{20,}"),      # Google API key
)


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: str          # OK | WARN | FAIL
    detail: str
    remedy: str | None = None


def _no_auth_probe(_name: str) -> bool | None:
    """Default auth probe: 'could not determine' (used by offline unit tests)."""
    return None


@dataclass(frozen=True)
class ProbeResult:
    """Outcome of a per-profile probe (FR-6.4): a status + human detail."""

    status: str  # OK | WARN | FAIL
    detail: str
    remedy: str | None = None


# The CLI name each CLI-adapter drives, for auth-gating a live per-profile probe.
_CLI_BY_ADAPTER = {"claude-code": "claude", "codex": "codex"}


def _effort_detail(profile) -> str:
    effort = getattr(profile, "effort", None)
    return f", effort {effort}" if effort else ""


# How ``ApiAdapter`` renders a provider that refused the *credential* (see
# ``AgentFailedError`` in adapters/api.py: "api call failed: <ExceptionClass>: …").
# Matched on the class name the adapter wrote, never on provider prose.
_API_CREDENTIAL_FAILURE_RE = re.compile(
    r"api call failed: (?:AuthenticationError|PermissionDeniedError)\b"
)


def _api_credential_failure(model: str, text: str) -> ProbeResult | None:
    """A FAIL row for a provider that rejected the API key, else ``None``.

    A rejected key is not a rejected model or effort: reporting it as one sends
    the operator to change a model that was never evaluated. The provider's own
    message is not echoed — it quotes a fragment of the key.
    """
    if not _API_CREDENTIAL_FAILURE_RE.search(text):
        return None
    key = _required_key(model)
    named = f" ({key})" if key else ""
    return ProbeResult(
        FAIL,
        f"the provider rejected the API key{named} used for model {model!r}; "
        "the model and effort were not evaluated",
        remedy=f"set a valid {key or 'provider API key'} in the environment the "
        "run starts from, then rerun `gauntlet doctor`",
    )


def _real_profile_model_probe(name: str, profile) -> ProbeResult:
    """FR-6.4: verify a profile's model id resolves and its effort flag is accepted.

    Every configured profile gets a minimal live round trip with the profile's
    *own* model and (mapped) effort, so a bad alias — or a ``reasoning_effort``
    the provider/model rejects — is caught before any run step (FR-6.4). ``api``
    profiles first do the no-network LiteLLM resolvability check, then a bounded
    live completion carrying the mapped effort; CLI profiles do the tool-less CLI
    round trip. The caller auth-gates the CLI path, so this is only invoked for an
    authenticated CLI (or for ``api``, which needs no CLI auth).
    """
    from gauntlet.adapters.api import model_provider_error

    adapter = getattr(profile, "adapter", None)
    model = getattr(profile, "model", None)
    if adapter == "api":
        if not model:
            return ProbeResult(WARN, f"api profile {name!r} has no model configured")
        err = model_provider_error(model)
        if err:
            return ProbeResult(
                FAIL, f"model {model!r} is not resolvable by LiteLLM: {err}",
                remedy="use a valid LiteLLM model id; an unresolvable model fails "
                "every call closed (FR-6.4)",
            )
        # The judge gets a specialized probe through its exact classifier
        # construction + schema path. A generic "ping" would miss a runtime-only
        # classifier parameter mismatch (issue #83).
        if name == "judge_llm":
            return _judge_classifier_round_trip(profile)
        # A model can RESOLVE offline yet REJECT the configured reasoning_effort at
        # call time (not every provider/model accepts the param). FR-6.4 requires a
        # live round trip per profile that verifies effort acceptance, so probe it
        # live rather than reporting OK on the offline lookup alone (review F-002).
        return _api_profile_round_trip(name, profile)
    if adapter in _CLI_BY_ADAPTER:
        return _cli_profile_round_trip(name, profile)
    return ProbeResult(WARN, f"no model probe for adapter {adapter!r}")


def _judge_classifier_round_trip(profile) -> ProbeResult:
    """Exercise the real judge classifier path with its effective effort (#83).

    A valid ALLOW *or* DENY answer proves the classifier evaluated the request;
    ``source=fail-closed`` means the judge could not evaluate it (provider,
    parameter, timeout, or schema failure) and must fail doctor loudly.
    """
    from gauntlet.judge.runner import (
        JUDGE_LLM_REASONING_EFFORT,
        build_classifier,
    )

    model = profile.model
    effort = getattr(profile, "effort", None) or JUDGE_LLM_REASONING_EFFORT
    try:
        decision = build_classifier(
            judge_model=model, judge_effort=getattr(profile, "effort", None)
        ).classify("Read", {"file_path": ".gauntlet/config.yaml"})
    except Exception as exc:
        first = str(exc).splitlines()[0] if str(exc) else exc.__class__.__name__
        return ProbeResult(
            FAIL,
            f"judge classifier could not be constructed for model {model!r}, "
            f"effort {effort!r}: {first[:200]}",
            remedy="set judge_llm.effort to a canonical tier the model accepts",
        )
    if decision.source == "fail-closed":
        credential = _api_credential_failure(model, decision.rationale)
        if credential is not None:
            return credential
        return ProbeResult(
            FAIL,
            f"judge classifier cannot evaluate with model {model!r}, effort "
            f"{effort!r}: {decision.rationale[:240]}",
            remedy="set judge_llm.effort to a model-compatible canonical tier "
            "(for example `low` when the model rejects `minimal`), then rerun "
            "`gauntlet doctor`",
        )
    return ProbeResult(
        OK,
        f"classifier evaluated a live probe with model {model!r}, effort "
        f"{effort!r} (verdict: {decision.decision})",
    )


# Output-token cap for the api profile probe. The cap counts the model's
# reasoning tokens as well as its answer, and a model that runs out answers with
# an error, not a truncated reply: at 16, gpt-6-luna at its default effort spent
# 16-29 tokens on "ping" and failed about one probe in three as "rejected by the
# provider". 256 leaves roughly ten times the largest measured need.
API_PROBE_MAX_TOKENS = 256


def _api_profile_round_trip(name: str, profile) -> ProbeResult:
    """A bounded live LiteLLM completion with the profile's model + mapped effort
    (FR-6.4, review F-002).

    Verifies not just that the model id resolves (the caller already did the
    offline lookup) but that the configured ``reasoning_effort`` is actually
    accepted by the provider/model — a param a resolvable model can still reject,
    failing every real call closed later. A terminal provider/model/parameter
    rejection is a FAIL; a transient (rate-limit/overload) or unexpected error is a
    WARN, never a false FAIL (best-effort, mirroring the CLI probe)."""
    from gauntlet.adapters.api import ApiAdapter
    from gauntlet.adapters.base import AdapterError, AgentFailedError
    from gauntlet.engine.config import map_effort

    model = profile.model
    effort = getattr(profile, "effort", None)
    reasoning_effort: str | None = None
    if effort is not None:
        try:
            _kwarg, reasoning_effort, _warning = map_effort("api", effort)
        except ValueError as exc:  # unmappable effort (should be caught at load)
            return ProbeResult(WARN, f"could not construct probe for {name!r}: {exc}")
    # Bounded: a short timeout + a small token cap keep the probe cheap.
    adapter = ApiAdapter(
        model=model, reasoning_effort=reasoning_effort, timeout_s=30.0,
        max_tokens=API_PROBE_MAX_TOKENS,
    )
    try:
        adapter.run("ping")
    except AgentFailedError as exc:
        info = exc.failure_info
        if info is not None and info.is_transient:
            return ProbeResult(
                WARN, f"could not verify api profile {name!r} live "
                f"(transient: {info.kind}); retry `gauntlet doctor`",
            )
        credential = _api_credential_failure(model, str(exc))
        if credential is not None:
            return credential
        first = str(exc).splitlines()[0] if str(exc) else exc.__class__.__name__
        return ProbeResult(
            FAIL, f"model {model!r}{_effort_detail(profile)} rejected by the "
            f"provider: {first[:200]}",
            remedy="use a model/effort the provider accepts; a resolvable model "
            "that rejects the configured reasoning_effort fails every call closed "
            "(FR-6.4)",
        )
    except (AdapterError, OSError) as exc:
        return ProbeResult(WARN, f"could not run the api model probe for {name!r}: {exc}")
    return ProbeResult(OK, f"model {model!r} resolved live{_effort_detail(profile)}")


def _cli_profile_round_trip(name: str, profile) -> ProbeResult:
    """A minimal tool-less live call with the profile's model + effort (FR-6.4).

    Exit 0 → the model alias resolved and any effort flag was accepted; nonzero →
    the alias/effort was rejected (e.g. claude's long `claude-opus-latest` 404s,
    pins.yaml). Best-effort: an OS error or an unmappable effort is a WARN, never
    a false FAIL."""
    from gauntlet.engine.config import map_effort

    adapter = profile.adapter
    cli = _CLI_BY_ADAPTER[adapter]
    model = getattr(profile, "model", None)
    if not model:
        return ProbeResult(WARN, f"{cli} profile {name!r} has no model configured")
    effort = getattr(profile, "effort", None)
    try:
        if adapter == "claude-code":
            argv = ["claude", "-p", "--output-format", "json",
                    "--model", model, "--tools", ""]
            if effort is not None:
                argv += ["--effort", map_effort(adapter, effort)[1]]
        else:  # codex
            argv = ["codex", "exec", "--json", "-s", "read-only", "--model", model]
            if effort is not None:
                argv += ["-c", f'model_reasoning_effort="{map_effort(adapter, effort)[1]}"']
            argv.append("-")
    except ValueError as exc:  # unmappable effort (should be caught at load)
        return ProbeResult(WARN, f"could not construct probe for {name!r}: {exc}")
    try:
        proc = subprocess.run(
            resolve_argv0(argv), input="ping", capture_output=True, text=True, timeout=90,
        )
    except (OSError, subprocess.SubprocessError):
        return ProbeResult(WARN, f"could not run the {cli} model probe for {name!r}")
    if proc.returncode == 0:
        return ProbeResult(OK, f"model {model!r} resolved{_effort_detail(profile)}")
    tail = (proc.stdout or proc.stderr or "").strip().splitlines()
    hint = tail[-1][:200] if tail else f"exit {proc.returncode}"
    return ProbeResult(
        FAIL, f"model {model!r}{_effort_detail(profile)} rejected by {cli}: {hint}",
        remedy="use a model alias/effort the CLI accepts (see .gauntlet/pins.yaml); "
        "a bad alias 404s at the first step (FR-6.4)",
    )


def _real_profile_read_probe(name: str, profile, repo_root: Path) -> ProbeResult:
    """FR-1.3/FR-6.4: verify a reference-capable profile's sandbox can read a repo
    file — under the profile's OWN adapter configuration.

    Writes a transient sentinel under the repo root, asks the agent to echo its
    contents, and checks the marker came back. The probe is driven through the
    profile's real adapter (``profile.build_adapter()`` → ``adapter.run``), so it
    reflects the profile's actual tool/sandbox settings — ``allowed_tools``,
    ``tools``, ``permission_mode``, ``base_flags``, the codex ``sandbox`` — rather
    than a fixed ``--allowedTools Read`` / ``-s read-only`` command that would pass
    a profile whose real invocation cannot read (review F-003). Best-effort: a
    transient/OS/construction fault is a WARN, never a false FAIL; a terminal
    inability to produce the marker under the real config is a FAIL. The caller
    only invokes this for a profile a shipped pipeline uses in reference/`phase`
    mode, after auth-gating a CLI profile."""
    from gauntlet.adapters.base import AdapterError, AgentFailedError, AgentTimeoutError

    adapter_name = getattr(profile, "adapter", None)
    if _CLI_BY_ADAPTER.get(adapter_name) is None:
        # A non-reading adapter (api) should never reach here — load already fails
        # a reference/phase input bound to it (FR-1.3). Fail closed if it does.
        return ProbeResult(
            FAIL, f"profile {name!r} (adapter {adapter_name!r}) cannot read the repo",
            remedy="bind reference/phase inputs to a repo-reading profile (FR-1.3)",
        )
    try:
        adapter = profile.build_adapter()
    except Exception as exc:  # banned flag / bad config → surface, don't crash
        return ProbeResult(
            WARN, f"could not construct profile {name!r} for the read probe: {exc}"
        )
    # Bound the probe: never the adapter's long default run timeout (600s).
    if hasattr(adapter, "timeout_s"):
        adapter.timeout_s = min(getattr(adapter, "timeout_s", None) or 120.0, 120.0)
    import uuid

    marker = f"GAUNTLET-READ-{uuid.uuid4().hex[:12]}"
    sentinel = repo_root / f".gauntlet-doctor-read-{uuid.uuid4().hex[:8]}.txt"
    prompt = (
        f"Read the file {sentinel.name} in the current directory and output ONLY "
        "its exact contents, nothing else."
    )
    try:
        sentinel.write_text(marker + "\n")
    except OSError as exc:
        return ProbeResult(WARN, f"could not stage the read probe for {name!r}: {exc}")
    try:
        result = adapter.run(prompt, cwd=repo_root)
    except AgentTimeoutError:
        return ProbeResult(WARN, f"the read probe for {name!r} timed out; retry doctor")
    except AgentFailedError as exc:
        info = getattr(exc, "failure_info", None)
        if info is not None and info.is_transient:
            return ProbeResult(
                WARN, f"could not run the read probe for {name!r} "
                f"(transient: {info.kind}); retry `gauntlet doctor`",
            )
        return _read_probe_fail(name)  # the real config could not complete the read
    except (AdapterError, OSError) as exc:
        return ProbeResult(WARN, f"could not run the read probe for {name!r}: {exc}")
    finally:
        try:
            sentinel.unlink()
        except OSError:
            pass
    if marker in (result.text or ""):
        return ProbeResult(OK, "sandbox read a repo file (reference/phase capable)")
    return _read_probe_fail(name)


def _read_probe_fail(name: str) -> ProbeResult:
    return ProbeResult(
        FAIL, f"profile {name!r} declares reads_repo but its sandbox could not read "
        "a repo file under its own configuration",
        remedy="the profile's sandbox/tool config withholds repo access; a "
        "reference/phase input would inject an unreadable path (FR-1.3/FR-6.4)",
    )


def _real_tracker_auth_probe(config, env: Mapping[str, str]) -> str | None:
    """None if the configured tracker authenticates, else a short error (FR-10.1).

    Builds the provider via the entry-point registry, resolves the token by
    env-var name, and runs the cheap ``verify_auth`` probe under the configured
    per-call timeout (FR-6.4). Injected so the tracker check runs offline in the
    unit suite."""
    from gauntlet.trackers import get_tracker
    from gauntlet.trackers.base import IssueTrackerError

    try:
        tracker = get_tracker(config, env=env)
        tracker.verify_auth()
    except IssueTrackerError as exc:
        return str(exc)
    return None


def _real_judge_model_resolvable(model: str) -> str | None:
    """None if LiteLLM can resolve a provider for ``model``, else a short error.
    Delegates to the shared :func:`model_provider_error` so doctor and the judge
    startup path agree on what "resolvable" means (PR #13 review)."""
    from gauntlet.adapters.api import model_provider_error

    return model_provider_error(model)


@dataclass(frozen=True)
class DoctorProbes:
    """Injectable environment access so checks are testable offline."""

    # name -> version string (e.g. "2.1.172"), or None if the CLI is absent.
    cli_version: Callable[[str], str | None]
    env: Mapping[str, str]
    # name -> True (authenticated) / False (logged out or broken) / None
    # (could not determine). FR-1.3: a logged-out CLI must FAIL doctor.
    cli_authenticated: Callable[[str], bool | None] = _no_auth_probe
    # PATH lookup for the hook console script (injected so tests are
    # deterministic regardless of the runner's PATH).
    which: Callable[[str], str | None] = shutil.which
    # judge_llm model id -> None if LiteLLM resolves a provider, else a short
    # error string. Injected so the classifier check runs offline/deterministic.
    judge_model_resolvable: Callable[[str], str | None] = _real_judge_model_resolvable
    # issue_tracker config + env -> None if verify_auth succeeds, else a short
    # error string (FR-10.1). Injected so the tracker check runs offline.
    tracker_auth_probe: Callable[[object, Mapping[str, str]], str | None] = (
        _real_tracker_auth_probe
    )
    # FR-6.4 per-profile probes, injected so the profile checks run offline in the
    # unit suite. model probe: (name, profile) -> ProbeResult (model id resolves +
    # effort flag accepted). read probe: (name, profile, repo_root) -> ProbeResult
    # (the profile's sandbox can read a repo file — for reference/phase profiles).
    profile_model_probe: Callable[[str, object], ProbeResult] = _real_profile_model_probe
    profile_read_probe: Callable[[str, object, Path], ProbeResult] = (
        _real_profile_read_probe
    )


def _real_cli_version(name: str) -> str | None:
    """Best-effort `<cli> --version`; None if the binary is not on PATH."""
    if shutil.which(name) is None:
        return None
    try:
        out = subprocess.run(
            resolve_argv0([name, "--version"]),
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    text = (out.stdout or out.stderr or "").strip()
    return text or None


def _real_cli_authenticated(name: str) -> bool | None:
    """Best-effort, non-interactive auth probe (FR-1.3).

    Runs the cheapest pin-verified, tool-less invocation each CLI supports and
    reads the exit code. A logged-out / unauthorized CLI exits non-zero (claude
    surfaces an in-band ``is_error`` result with exit 1; ``codex exec`` exits
    non-zero), which we treat as NOT authenticated so doctor fails closed
    *before* the first real agent step rather than after it. ``None`` means the
    probe could not run at all (binary absent, or it timed out / errored
    ambiguously); the caller then WARNs rather than asserting a state it could
    not observe.

    The invocations use exactly the flags ``.gauntlet/pins.yaml`` verified
    (claude: ``-p`` / ``--output-format json`` / ``--model haiku`` / ``--tools ""``;
    codex: ``exec --json -s read-only``). They make a minimal live model call;
    the P6 second-environment integration run confirms them end-to-end.
    """
    if shutil.which(name) is None:
        return None
    try:
        if name == "claude":
            proc = subprocess.run(
                resolve_argv0(["claude", "-p", "--output-format", "json",
                 "--model", "haiku", "--tools", ""]),
                input="ping", capture_output=True, text=True, timeout=90,
            )
        elif name == "codex":
            proc = subprocess.run(
                resolve_argv0(["codex", "exec", "--json", "-s", "read-only", "-"]),
                input="ping", capture_output=True, text=True, timeout=90,
            )
        else:
            return None
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.returncode == 0


def real_probes() -> DoctorProbes:
    return DoctorProbes(
        cli_version=_real_cli_version,
        env=os.environ,
        cli_authenticated=_real_cli_authenticated,
        which=shutil.which,
        judge_model_resolvable=_real_judge_model_resolvable,
        tracker_auth_probe=_real_tracker_auth_probe,
        profile_model_probe=_real_profile_model_probe,
        profile_read_probe=_real_profile_read_probe,
    )


def _extract_version(text: str | None) -> str | None:
    """Pull a dotted version out of a `--version` line (`codex-cli 0.139.0`)."""
    if not text:
        return None
    m = re.search(r"\d+\.\d+(?:\.\d+)?", text)
    return m.group(0) if m else text


def _pin_version(pins: PinFile | None, cli: str) -> str | None:
    if pins is None or cli not in pins.clis:
        return None
    return _extract_version(pins.clis[cli].version)


# ---- individual checks ------------------------------------------------------

def _codex_cache_path(env: Mapping[str, str]) -> Path | None:
    """Resolve the shared codex models cache without consulting global state.

    ``CODEX_HOME`` wins when explicitly configured; otherwise codex and the
    ChatGPT desktop app conventionally share ``$HOME/.codex``. Reading the path
    from the injected doctor environment keeps the probe deterministic in tests.
    """
    codex_home = env.get("CODEX_HOME")
    if codex_home:
        return Path(codex_home) / "models_cache.json"
    home = env.get("HOME")
    if home:
        return Path(home) / ".codex" / "models_cache.json"
    return None


def _check_codex_cache(probes: DoctorProbes, pins: PinFile | None) -> CheckResult:
    """Warn on the shared-cache schema/version hazard captured by issue #119.

    The check reads only cache metadata and model-entry KEY NAMES; no cached
    instruction/message values are surfaced. A missing cache is healthy. An
    unreadable/partially-written cache and a cache written by a different codex
    version are warnings because the live CLI probe remains the authoritative
    pass/fail check — the cache may be atomically refreshed between the two.
    """
    path = _codex_cache_path(probes.env)
    if path is None:
        return CheckResult(
            "codex-cache",
            WARN,
            "could not locate models_cache.json (HOME and CODEX_HOME are unset)",
            remedy="set HOME or CODEX_HOME so doctor can inspect the shared codex cache",
        )
    try:
        if not path.exists():
            return CheckResult("codex-cache", OK, f"not present at {path}")
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        # A concurrent writer may replace/remove the cache between exists/read.
        return CheckResult("codex-cache", OK, f"not present at {path}")
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return CheckResult(
            "codex-cache",
            WARN,
            f"{path} is unreadable or mid-rewrite: {type(exc).__name__}: {exc}",
            remedy=(
                "retry doctor after the current Codex/Desktop write completes; "
                "if it persists, isolate Gauntlet with CODEX_HOME or move the "
                "cache aside so the PATH codex can rebuild it"
            ),
        )

    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
        return CheckResult(
            "codex-cache",
            WARN,
            f"{path} has an unrecognized top-level schema",
            remedy=(
                "isolate Gauntlet with CODEX_HOME or move the cache aside so the "
                "PATH codex can rebuild it"
            ),
        )

    models = data["models"]
    entries = [model for model in models if isinstance(model, dict)]
    invalid_entries = len(models) - len(entries)
    base_count = sum("base_instructions" in model for model in entries)
    messages_count = sum("model_messages" in model for model in entries)
    cache_raw = data.get("client_version")
    # Unlike CLI/pin output, the cache is mutable external input. Extract only
    # the bounded semantic-version token so an unexpected metadata value can
    # never echo arbitrary cache content through doctor output.
    cache_match = re.search(r"\d+\.\d+(?:\.\d+)?", str(cache_raw or ""))
    cache_version = cache_match.group(0) if cache_match else None
    installed_version = _extract_version(probes.cli_version("codex"))
    pinned_version = _pin_version(pins, "codex")

    version_detail = (
        f"cache writer {cache_version or 'unknown'}, "
        f"PATH codex {installed_version or 'unknown'}, "
        f"pin {pinned_version or 'none'}"
    )
    schema_detail = (
        f"{len(models)} model entries; instruction keys "
        f"base_instructions={base_count}, model_messages={messages_count}"
    )
    hazards: list[str] = []
    if invalid_entries:
        hazards.append(f"{invalid_entries} non-object model entries")
    if cache_version is None:
        hazards.append("missing/invalid client_version")
    if (
        cache_version is not None
        and installed_version is not None
        and cache_version != installed_version
    ):
        hazards.append(
            f"cache writer {cache_version} differs from PATH codex {installed_version}"
        )
        # This is the precise incompatible key-family shape from issue #119.
        if entries and messages_count == len(entries) and base_count == 0:
            hazards.append("model_messages schema omits base_instructions")
    if entries and base_count == 0 and messages_count == 0:
        hazards.append("unrecognized model instruction schema")

    detail = f"{path}: {version_detail}; {schema_detail}"
    if hazards:
        return CheckResult(
            "codex-cache",
            WARN,
            detail + "; " + "; ".join(hazards),
            remedy=(
                "align the PATH codex with .gauntlet/pins.yaml and the cache writer, "
                "or give Gauntlet a separate CODEX_HOME; retry doctor after any "
                "concurrent ChatGPT Desktop refresh completes"
            ),
        )
    return CheckResult("codex-cache", OK, detail)


def _check_version() -> CheckResult:
    return CheckResult("gauntlet", OK, f"version {__version__}")


def _check_keep_awake(config, *, platform: str = sys.platform) -> CheckResult:
    """FR-5.4 / #134: host sleep was measured as a leading source of park
    latency, so `keep_awake` defaults on. Warn (never fail) when an operator has
    opted out on darwin, or when the `caffeinate` binary is missing so the
    assertion silently cannot be taken."""
    if platform != "darwin":
        return CheckResult("keep-awake", OK, f"n/a off darwin ({platform})")
    if not config.keep_awake:
        return CheckResult(
            "keep-awake", WARN,
            "keep_awake: false — the host may sleep mid-run; every suspension "
            "is park latency (#134)",
            remedy="remove `keep_awake: false` from .gauntlet/config.yaml (the "
                   "default wraps the driver in `caffeinate -i -w <pid>`)",
        )
    if shutil.which("caffeinate") is None:
        return CheckResult(
            "keep-awake", WARN,
            "keep_awake is on but `caffeinate` is not on PATH; the run proceeds "
            "without the sleep assertion",
            remedy="restore /usr/bin/caffeinate to PATH",
        )
    return CheckResult("keep-awake", OK, "caffeinate -i -w <driver pid> for the run's life")


def _check_cli(cli: str, probes: DoctorProbes, pins: PinFile | None) -> CheckResult:
    raw = probes.cli_version(cli)
    if raw is None:
        return CheckResult(
            cli, FAIL, "not found on PATH",
            remedy=f"install the {cli!r} CLI and authenticate it",
        )
    found = _extract_version(raw)
    pinned = _pin_version(pins, cli)
    detail = f"{raw}"
    if pinned and found and found != pinned:
        return CheckResult(
            cli, WARN,
            f"installed {found} != pin-verified {pinned}",
            remedy=(
                f"hook/flag behavior was verified against {cli} {pinned}; "
                "re-run the contract suite and update .gauntlet/pins.yaml if it "
                "still passes (FR-1.5)"
            ),
        )
    return CheckResult(cli, OK, detail + (f" (matches pin {pinned})" if pinned else ""))


def _check_cli_auth(cli: str, probes: DoctorProbes) -> CheckResult | None:
    """FR-1.3: a logged-out CLI must FAIL, not pass and break at the first step.

    Returns ``None`` (no row) when the CLI is absent — its FAIL is already owned
    by :func:`_check_cli`, so we do not double-report.
    """
    if probes.cli_version(cli) is None:
        return None
    name = f"{cli}-auth"
    authed = probes.cli_authenticated(cli)
    if authed is True:
        return CheckResult(name, OK, "authenticated")
    if authed is False:
        return CheckResult(
            name, FAIL, "not authenticated (or the CLI errored)",
            remedy=(
                f"log in to the {cli!r} CLI; a logged-out CLI passes a version "
                "check but fails at the first agent step (FR-1.3)"
            ),
        )
    return CheckResult(
        name, WARN, "could not verify authentication (no probe result)",
        remedy=f"confirm `{cli}` is logged in before starting a run",
    )


def _parse_json(path: Path) -> tuple[object | None, str | None]:
    """(value, error). error is a human string when the file is unreadable JSON."""
    try:
        return json.loads(path.read_text() or "null"), None
    except json.JSONDecodeError as exc:
        return None, str(exc)


def _gauntlet_pretooluse_entries(settings: dict) -> list[dict]:
    """PreToolUse entries that route to the gauntlet judge hook.

    Matches on HOOK_COMMAND as a substring, not equality, so it recognises both
    the bare console script and the install-tolerant launcher that `gauntlet init`
    now wires (which calls the script via `command -v … && exec …`).
    """
    entries = []
    for entry in settings.get("hooks", {}).get("PreToolUse", []) or []:
        if not isinstance(entry, dict):
            continue
        for hook in entry.get("hooks", []) or []:
            if isinstance(hook, dict) and HOOK_COMMAND in (hook.get("command") or ""):
                entries.append((entry, hook))
                break
    return entries


def _check_claude_hook(repo_root: Path, probes: DoctorProbes) -> CheckResult:
    """FR-1.3/FR-7.3: structurally verify the PreToolUse judge wiring (review F-005).

    Parse the file (a malformed settings.json is a FAIL, not a pass), verify a
    PreToolUse entry routes every tool (matcher ``*``) to the hook command as a
    ``command`` hook, and confirm the hook console script is actually on PATH.
    """
    path = repo_root / ".claude" / "settings.json"
    rel = ".claude/settings.json"
    if not path.exists():
        return CheckResult(
            "claude-hook", FAIL, f"{rel} missing",
            remedy="run `gauntlet init` to wire the PreToolUse judge hook",
        )
    settings, err = _parse_json(path)
    if err is not None or not isinstance(settings, dict):
        return CheckResult(
            "claude-hook", FAIL,
            f"{rel} is not a JSON object" + (f": {err}" if err else ""),
            remedy="fix the JSON; an unparseable settings file leaves the agent ungated",
        )
    matched = _gauntlet_pretooluse_entries(settings)
    if not matched:
        return CheckResult(
            "claude-hook", FAIL, f"{rel} has no PreToolUse entry wiring {HOOK_COMMAND}",
            remedy="run `gauntlet init` to add the PreToolUse judge hook",
        )
    # The judge must see every tool call; a narrower matcher silently leaves
    # tools ungated (FR-7.3 "100% blocked pre-execution").
    if not any(entry.get("matcher") == "*" for entry, _ in matched):
        scopes = ", ".join(sorted({str(e.get("matcher")) for e, _ in matched}))
        return CheckResult(
            "claude-hook", FAIL,
            f"{HOOK_COMMAND} wired only for matcher(s) {scopes}, not all tools (*)",
            remedy="set the PreToolUse matcher to `*` so every tool call is judged (FR-7.3)",
        )
    # The wired command must resolve to an executable, or the hook never runs.
    if probes.which(HOOK_COMMAND) is None:
        return CheckResult(
            "claude-hook", FAIL, f"{HOOK_COMMAND} wired but not found on PATH",
            remedy="reinstall gauntlet (`uv tool install` / `pipx install`) so the "
            "hook console script is on PATH (FR-1.1)",
        )
    _, hook = matched[0]
    if hook.get("type") != "command" or not hook.get("timeout"):
        return CheckResult(
            "claude-hook", WARN,
            f"PreToolUse → {HOOK_COMMAND} present but missing type=command/timeout",
            remedy="run `gauntlet init` to rewrite the canonical hook entry",
        )
    return CheckResult("claude-hook", OK, f"PreToolUse(*) → {HOOK_COMMAND}")


def _check_codex_hook(repo_root: Path, pins: PinFile | None) -> CheckResult:
    """Validate the codex hook config structurally (review F-005).

    Codex exec does not fire PreToolUse hooks on the pinned build (BOOTSTRAP-
    NOTES #10): its pre-execution control is the sandbox, so a missing or
    inert-but-wired config is not run-blocking — hence WARN, never FAIL. But we
    still parse it and verify it actually wires the hook command, rather than
    reporting OK for any file that merely exists.
    """
    path = repo_root / ".codex" / "hooks.json"
    rel = ".codex/hooks.json"
    if not path.exists():
        return CheckResult(
            "codex-hook", WARN, f"{rel} missing",
            remedy="run `gauntlet init` to write the (forward-looking) codex hooks config",
        )
    settings, err = _parse_json(path)
    if err is not None or not isinstance(settings, dict):
        return CheckResult(
            "codex-hook", WARN, f"{rel} is not a JSON object" + (f": {err}" if err else ""),
            remedy="run `gauntlet init` to rewrite the codex hooks config",
        )
    if not _gauntlet_pretooluse_entries(settings):
        return CheckResult(
            "codex-hook", WARN, f"{rel} does not wire {HOOK_COMMAND}",
            remedy="run `gauntlet init` to rewrite the codex hooks config",
        )
    # Sandbox-primary on the pinned build: a present-but-inert config is healthy
    # (BOOTSTRAP-NOTES #10). Report the firing status from the pin.
    note = f"PreToolUse → {HOOK_COMMAND}"
    if pins and "codex" in pins.clis:
        joined = " ".join(pins.clis["codex"].notes).lower()
        if "never fire" in joined or "does not fire" in joined:
            note += " (inert on pinned codex; sandbox-primary control — FR-7.3)"
    return CheckResult("codex-hook", OK, note)


def _has_symlinked_component(repo_root: Path, rel: str) -> bool:
    """True if ``rel`` or any component below ``repo_root`` is a symlink.

    ``Path.is_symlink()`` does not dereference, so this never follows a link out
    of the repository (review F-003). ``repo_root`` itself is excluded — a repo
    legitimately rooted on a symlinked path is not our concern, mirroring
    ``init._guard_regular_destination``.
    """
    current = repo_root
    for part in Path(rel).parts:
        current = current / part
        if current.is_symlink():
            return True
    return False


# Each registry skill maps to a stable doctor check name. prd-author keeps its
# historical "prd-skill" name so existing diagnostics/tests are unchanged.
_SKILL_CHECK_NAMES = {
    "gauntlet-prd-author": "prd-skill",
    "gauntlet-operator": "operator-skill",
}


def _skill_check_name(spec) -> str:
    return _SKILL_CHECK_NAMES.get(spec.name, f"{spec.name}-skill")


def _playbook_check_name(spec) -> str:
    return f"{_skill_check_name(spec)}-playbook"


def _check_skill(repo_root: Path, spec, asset_root: str = ".") -> CheckResult:
    """FR-1.5 / FR-6.5: warn-only presence + format check for a registry skill.

    A committable skill gates nothing (it only routes a session to its playbook),
    so a problem here is **never** a FAIL — at worst a WARN. We surface a missing
    skill, a frontmatter block that does not parse against the normative schema
    (FR-1.5 / §6), or provenance that looks stale (a customized, provenance-bearing
    skill whose rendered playbook path no longer matches this repo's ``asset_root``
    — §4.5). A well-formed skill is OK. Malformed or unreadable skill state never
    hard-fails doctor (FR-1.5). Generalized over the skill registry so the operator
    skill is validated at the same severity as prd-author (FR-6.5, FR-7.1).
    """
    from gauntlet.engine import skill as S

    name = _skill_check_name(spec)
    rel = spec.skill_rel
    path = repo_root / rel
    remedy = f"run `gauntlet init` to (re)install the {spec.name} skill"
    # F-003: `Path.is_file()` / `read_text()` follow symlinks, so a skill path
    # pointed — directly or via a symlinked parent — at a file outside the repo
    # would be read and its contents surfaced in diagnostics. Refuse to
    # dereference; WARN without reading the target.
    if _has_symlinked_component(repo_root, rel):
        return CheckResult(
            name, WARN,
            f"{rel} is a symlink (or has a symlinked parent); not dereferenced",
            remedy=remedy,
        )
    if not path.exists():
        return CheckResult(
            name, WARN, f"{rel} missing ({spec.name} skill not installed)",
            remedy=remedy,
        )
    if not path.is_file():
        return CheckResult(
            name, WARN, f"{rel} is not a regular file", remedy=remedy,
        )
    # F-002: an unreadable or non-UTF-8 SKILL.md must not crash the warn-only
    # check (FR-1.5). UnicodeDecodeError is a ValueError; PermissionError an
    # OSError — both become a WARN, never an escaping exception.
    try:
        text = path.read_text()
    except (OSError, ValueError) as exc:
        return CheckResult(
            name, WARN, f"{rel} could not be read: {exc}", remedy=remedy,
        )
    violations = S.validate_skill_frontmatter(text)
    if violations:
        return CheckResult(
            name, WARN,
            f"{rel} frontmatter does not match the pinned schema: {violations[0]}",
            remedy=remedy,
        )
    # F-003: the schema only pins `name` to *some* kebab-case id, so an otherwise
    # valid SKILL.md whose frontmatter names a *different* skill would pass schema
    # validation and (with its playbook ref intact) classify as a customization —
    # leaving doctor reporting OK while the skill's discovery surface is broken.
    # The installed file at this spec's path must declare this spec's name.
    meta = S.parse_frontmatter(text)
    declared = meta.get("name") if meta else None
    if declared != spec.name:
        return CheckResult(
            name, WARN,
            f"{rel} frontmatter name {declared!r} does not match expected "
            f"{spec.name!r}",
            remedy=remedy,
        )
    if (
        spec.classify(text) == "customization"
        and spec.looks_stale(text, asset_root)
    ):
        return CheckResult(
            name, WARN,
            f"{rel} provenance looks stale: playbook ref "
            f"{spec.playbook_ref(asset_root)!r} not found (asset_root may have changed)",
            remedy="re-render the skill (`gauntlet init`) or update its playbook "
            "reference; init never modifies a customized skill",
        )
    return CheckResult(name, OK, f"{rel} present and well-formed")


def _check_playbook(repo_root: Path, spec, asset_root: str = ".") -> CheckResult:
    """FR-6.5: warn-only presence check for a skill's playbook (the file it points
    at). A skill that resolves to an absent playbook routes a session to nothing,
    so surface it — but, like the skill itself, it gates no run, so it is never a
    FAIL. Symlinks are not dereferenced (F-003)."""
    name = _playbook_check_name(spec)
    rel = spec.playbook_ref(asset_root)
    path = repo_root / rel
    remedy = f"run `gauntlet init` to (re)install the {spec.name} playbook"
    if _has_symlinked_component(repo_root, rel):
        return CheckResult(
            name, WARN,
            f"{rel} is a symlink (or has a symlinked parent); not dereferenced",
            remedy=remedy,
        )
    if not path.exists():
        return CheckResult(
            name, WARN, f"{rel} missing ({spec.name} playbook the skill points at)",
            remedy=remedy,
        )
    if not path.is_file():
        return CheckResult(name, WARN, f"{rel} is not a regular file", remedy=remedy)
    return CheckResult(name, OK, f"{rel} present")


def _check_judge(repo_root: Path, asset_root: str = ".") -> CheckResult:
    policy = repo_root / asset_root / "policy.yaml"
    if not policy.exists():
        return CheckResult(
            "judge", FAIL, "policy.yaml missing",
            remedy="run `gauntlet init` to scaffold the judge fast-path policy",
        )
    try:
        from gauntlet.judge.policy import Policy

        Policy.load(policy)
    except Exception as exc:  # parse / schema fault
        return CheckResult(
            "judge", FAIL, f"policy.yaml does not load: {exc}",
            remedy="fix the YAML / regex in policy.yaml (FR-7.6)",
        )
    return CheckResult("judge", OK, "policy.yaml loads; judge startable")


def _check_judge_classifier(config, probes: DoctorProbes) -> CheckResult:
    """FR-7.2: the judge's LLM classifier rung. With no resolvable ``judge_llm``
    model, every command the policy fast-path does not match (and every ``ask``
    rule) fails closed — a silent footgun surfaced HERE, before a run, rather
    than left for the operator to infer from a later wall of deny errors. (The
    key itself is covered by ``api-keys``; this check is about whether a
    classifier is configured, uses the ``api`` adapter the engine actually runs
    it as, and has a resolvable model id.)"""
    profile = config.agents.get("judge_llm")
    model = getattr(profile, "model", None) if profile is not None else None
    if not model:
        return CheckResult(
            "judge-classifier", WARN,
            "no `judge_llm` profile: LLM classifier disabled — commands the "
            "policy.yaml fast-path does not match will fail closed",
            remedy="add a `judge_llm` agent profile (e.g. api / gpt-6-luna) to "
            "enable classification, or accept fail-closed-only operation",
        )
    # The engine's _with_judge() ALWAYS builds an ApiAdapter from judge_llm.model
    # (the classifier is a non-agentic LiteLLM call by design), ignoring the
    # configured adapter — and _check_api_keys() only validates keys for `api`
    # profiles. So a non-`api` judge_llm would pass doctor yet fail closed at
    # runtime with no key checked (PR #13 review). FAIL: enforce the config
    # contract matches how the classifier is actually run.
    adapter = getattr(profile, "adapter", None)
    if adapter != "api":
        return CheckResult(
            "judge-classifier", FAIL,
            f"judge_llm uses adapter {adapter!r}, but the engine always runs the "
            "classifier as an `api` (LiteLLM) call — the configured adapter is "
            "ignored and its key is not validated",
            remedy="set judge_llm.adapter: api so doctor checks the key and the "
            "config matches how the classifier actually runs",
        )
    err = probes.judge_model_resolvable(model)
    if err:
        return CheckResult(
            "judge-classifier", WARN,
            f"judge_llm model {model!r} is not resolvable by LiteLLM: {err}",
            remedy="use a valid LiteLLM model id (e.g. `gpt-6-luna` or "
            "`anthropic/claude-haiku-5-5`); an unresolvable model fails every "
            "classifier call closed",
        )
    # A provider lookup is necessary but not sufficient: a resolvable model can
    # reject the classifier's reasoning_effort only at call time. Drive the same
    # bounded adapter + schema path the judge uses, through the injectable
    # profile probe so unit tests remain offline (issue #83).
    probe = probes.profile_model_probe("judge_llm", profile)
    return CheckResult(
        "judge-classifier",
        probe.status,
        f"LLM classifier model {model!r}: {probe.detail}",
        remedy=probe.remedy,
    )


def _check_tracker(config, probes: DoctorProbes) -> CheckResult | None:
    """FR-10.1: validate the `gauntlet review` issue-tracker when configured.

    Only emitted when an ``issue_tracker`` block is present (and not disabled via
    ``provider: none``). Checks provider is supported (config load already
    enforces this), the named auth env var is set, and a cheap ``verify_auth``
    probe succeeds — each failing closed with an actionable remedy."""
    tracker = getattr(config, "issue_tracker", None)
    if tracker is None or not tracker.enabled:
        return None
    env_name = tracker.api_key_env
    if not probes.env.get(env_name):
        return CheckResult(
            "issue-tracker", FAIL,
            f"issue_tracker provider {tracker.provider!r} configured but "
            f"{env_name} is not set",
            remedy=f"export {env_name} with a {tracker.provider} API token "
            "(the token lives in the environment, never in repo config)",
        )
    err = probes.tracker_auth_probe(tracker, probes.env)
    if err:
        return CheckResult(
            "issue-tracker", FAIL,
            f"issue_tracker {tracker.provider!r} auth probe failed: {err}",
            remedy=f"check that {env_name} holds a valid {tracker.provider} token "
            "and the API is reachable (a review with --issue will fail closed "
            "otherwise)",
        )
    return CheckResult(
        "issue-tracker", OK,
        f"{tracker.provider} authenticated (env {env_name})",
    )


def _check_test_command(config) -> CheckResult:
    """Issue #18: a config left with the un-configured placeholder would fail
    every phase's test gate. Surface it as a WARN here, before a run, rather than
    leaving the operator to decode a failed shell step mid-pipeline."""
    from gauntlet.engine.detect import is_placeholder_command

    command = getattr(config, "test_command", None)
    remedy = (
        "set test_command in .gauntlet/config.yaml to the command that runs this "
        "project's tests (must exit non-zero on failure)"
    )
    # An empty / whitespace-only command runs nothing under shell=True yet exits 0,
    # so the test gate would silently pass — a fail-open. WARN it like the
    # placeholder rather than reporting OK.
    if not command or not str(command).strip():
        return CheckResult(
            "test-command", WARN,
            "test_command is empty — the test gate would run nothing and pass",
            remedy=remedy,
        )
    if is_placeholder_command(command):
        return CheckResult(
            "test-command", WARN,
            "test_command is the un-configured placeholder (gauntlet init could "
            "not auto-detect one)",
            remedy=remedy,
        )
    return CheckResult("test-command", OK, f"test_command: {command!r}")


def _required_key(model: str) -> str | None:
    low = model.lower()
    for prefix, var in _KEY_BY_PREFIX.items():
        if low.startswith(prefix):
            return var
    return None


# Step keys that reference a named agent profile (FR-2.1). `agents` (list) is the
# retrospective step's form.
_AGENT_REF_KEYS = ("agent", "reviewer", "triager", "fixer", "escalation_agent",
                   "fix_contract_agent", "message_agent", "disposition_agent")


def _referenced_agents(repo_root: Path, asset_root: str = ".") -> set[str] | None:
    """Agent profile names the default pipeline references, or None if it cannot
    be loaded (the caller then treats every configured api profile as required —
    fail closed)."""
    pipeline_path = repo_root / asset_root / "pipelines" / "standard.yaml"
    if not pipeline_path.exists():
        return None
    try:
        from gauntlet.engine.pipeline import load_pipeline

        pipeline, _ = load_pipeline(pipeline_path)
    except Exception:
        return None
    names: set[str] = set()
    for step in pipeline.all_steps():
        for key in _AGENT_REF_KEYS:
            val = step.get(key)
            if isinstance(val, str):
                names.add(val)
        agents = step.get("agents")
        if isinstance(agents, list):
            names.update(a for a in agents if isinstance(a, str))
        # Ensemble review panel members (pipeline-effectiveness FR-1.1): each is a
        # referenced reviewer profile, so its api key requirement is a FAIL (not a
        # WARN) and doctor covers the panel member up front (P1-A5 / review F-005).
        reviewers = step.get("reviewers")
        if isinstance(reviewers, list):
            for member in reviewers:
                if isinstance(member, str):
                    names.add(member)
                elif isinstance(member, dict):
                    profile = member.get("profile") or member.get("reviewer")
                    if isinstance(profile, str):
                        names.add(profile)
    return names


def _reference_mode_profiles(repo_root: Path, asset_root: str = ".") -> set[str]:
    """Agent profiles a shipped pipeline binds to a reference/`phase` input (FR-1.3).

    These are the profiles whose sandbox must actually read the repo, so `doctor`
    runs a read probe on them (FR-6.4). Empty if the pipeline can't be loaded —
    the model probe still covers every profile; only the read probe is skipped."""
    from gauntlet.engine.pipeline import INPUT_MODE_INLINE, iter_inputs, load_pipeline

    pipeline_path = repo_root / asset_root / "pipelines" / "standard.yaml"
    if not pipeline_path.exists():
        return set()
    try:
        pipeline, _ = load_pipeline(pipeline_path)
    except Exception:
        return set()
    names: set[str] = set()
    for step in pipeline.all_steps():
        agent = step.get("agent")
        if not agent:
            continue
        try:
            refs = iter_inputs(step)
        except ValueError:
            continue
        if any(ref.mode != INPUT_MODE_INLINE for ref in refs):
            names.add(agent)
    return names


def _check_profile_model(name: str, profile, probes: DoctorProbes) -> CheckResult:
    """FR-6.4: probe one profile's model resolution + effort acceptance.

    A CLI profile is auth-gated: an unauthenticated/undeterminable CLI is a WARN
    (skipped), never a silent PASS and never a false FAIL (its auth FAIL is owned
    by `_check_cli_auth`). An `api` profile resolves offline, so it is probed
    unconditionally."""
    check = f"profile:{name}"
    adapter = getattr(profile, "adapter", None)
    cli = _CLI_BY_ADAPTER.get(adapter)
    if cli is not None:
        authed = probes.cli_authenticated(cli)
        if authed is not True:
            reason = ("not authenticated" if authed is False
                      else "authentication could not be verified")
            return CheckResult(
                check, WARN, f"model probe skipped — {cli} {reason}",
                remedy=f"log in to {cli!r}; a profile's model/effort is probed live "
                "(FR-6.4)",
            )
    res = probes.profile_model_probe(name, profile)
    return CheckResult(check, res.status, res.detail, remedy=res.remedy)


def _check_profile_read(
    name: str, profile, probes: DoctorProbes, repo_root: Path
) -> CheckResult:
    """FR-1.3/FR-6.4: probe that a reference/`phase`-mode profile can read a repo
    file. Auth-gated like the model probe (unauthenticated CLI → WARN)."""
    check = f"profile:{name}-read"
    cli = _CLI_BY_ADAPTER.get(getattr(profile, "adapter", None))
    if cli is not None:
        authed = probes.cli_authenticated(cli)
        if authed is not True:
            reason = ("not authenticated" if authed is False
                      else "authentication could not be verified")
            return CheckResult(
                check, WARN, f"repo-read probe skipped — {cli} {reason}",
                remedy=f"log in to {cli!r}; reference/phase profiles are read-probed "
                "(FR-6.4)",
            )
    res = probes.profile_read_probe(name, profile, repo_root)
    return CheckResult(check, res.status, res.detail, remedy=res.remedy)


def _check_profiles(
    config, probes: DoctorProbes, repo_root: Path, reference_profiles: set[str]
) -> list[CheckResult]:
    """FR-6.4: one model probe per configured profile, plus a repo-read probe for
    each profile a shipped pipeline uses in reference/`phase` mode. The
    ``judge_llm`` profile is omitted here because ``judge-classifier`` already
    performs its one live probe through the more exact classifier path (#83)."""
    results: list[CheckResult] = []
    for name in sorted(config.agents):
        if name == "judge_llm":
            continue
        profile = config.agents[name]
        results.append(_check_profile_model(name, profile, probes))
        if name in reference_profiles:
            results.append(_check_profile_read(name, profile, probes, repo_root))
    return results


def _check_api_keys(
    config, probes: DoctorProbes, referenced: set[str] | None
) -> CheckResult:
    """FR-1.3/FR-1.4: every api profile the run needs must have its key in the
    environment. A referenced profile missing its credential is a FAIL — not a
    WARN that lets doctor exit zero for an unusable pipeline (review F-006)."""
    api_profiles = {
        name: p.model
        for name, p in config.agents.items()
        if p.adapter == "api" and p.model
    }
    if not api_profiles:
        return CheckResult("api-keys", WARN, "no `api` adapter profiles configured")

    # referenced=None means we could not resolve the pipeline; require every
    # configured profile (fail closed).
    def required_profile(name: str) -> bool:
        return referenced is None or name in referenced

    required: dict[str, set[str]] = {}        # env var -> referenced profiles
    optional_missing: dict[str, set[str]] = {}  # env var -> unused profiles
    unknown: list[str] = []
    for name, model in api_profiles.items():
        var = _required_key(model)
        if var is None:
            unknown.append(f"{name}={model}")
            continue
        if required_profile(name):
            required.setdefault(var, set()).add(name)
        elif not probes.env.get(var):
            optional_missing.setdefault(var, set()).add(name)

    have = sorted(v for v in required if probes.env.get(v))
    missing = sorted(set(required) - set(have))
    if missing:
        needed = ", ".join(sorted(n for v in missing for n in required[v]))
        return CheckResult(
            "api-keys", FAIL,
            f"missing {', '.join(missing)} required by profile(s): {needed}",
            remedy="export the key(s) in your shell / keychain, never in repo config (FR-1.4)",
        )
    detail = f"present: {', '.join(have)}" if have else "none required"
    warn_bits: list[str] = []
    if optional_missing:
        om = ", ".join(
            f"{v} ({', '.join(sorted(optional_missing[v]))})"
            for v in sorted(optional_missing)
        )
        warn_bits.append(f"unused profile(s) missing {om}")
    if unknown:
        warn_bits.append(f"could not infer the key var for: {', '.join(unknown)}")
    if warn_bits:
        return CheckResult("api-keys", WARN, f"{detail}; " + "; ".join(warn_bits))
    return CheckResult("api-keys", OK, detail)


def _check_repo_secrets(repo_root: Path, asset_root: str = ".") -> CheckResult:
    """FR-1.4: no credential literal may live in committed repo config."""
    offenders: list[str] = []
    for rel in (".gauntlet/config.yaml",
                (Path(asset_root) / "policy.yaml").as_posix(),
                (Path(asset_root) / "pipelines" / "standard.yaml").as_posix()):
        path = repo_root / rel
        if not path.exists():
            continue
        text = path.read_text()
        if any(p.search(text) for p in _SECRET_PATTERNS):
            offenders.append(rel)
    if offenders:
        return CheckResult(
            "repo-secrets", FAIL,
            f"credential-shaped literal found in {', '.join(offenders)}",
            remedy="remove the secret; keys live in env/keychain only (FR-1.4)",
        )
    return CheckResult("repo-secrets", OK, "no credential literals in repo config")


def _check_asset_drift(repo_root: Path, asset_root: str = ".") -> CheckResult:
    """Warn when a scaffolded asset no longer matches the running version's.

    ``gauntlet init`` writes ``prompts/``, ``schemas/``, ``pipelines/`` and
    ``policy.yaml`` once and then skips them forever ("exists; left unchanged")
    — only skills are refreshed (§4.5). So a project scaffolded on an older
    Gauntlet keeps those assets verbatim while the engine that reads them moves
    on, and nothing anywhere says so. That gap is silent and consequential: the
    engine and its prompts form one contract, and half of it can be years old.
    The FR-6.1 carried-remainder path is the worked example — ``cycle.py`` hands
    the confirmer a strict output schema requiring ``carried_from`` while a
    pre-FR-6.1 ``cycle-confirm.md`` never explains the field, so the model emits
    ``null``, ``_carry_remainders`` skips every entry, and the mechanism no-ops
    with no error, no warning, and a green doctor.

    Warn-only, never a FAIL, for the same reason ``_check_skill`` is: a project
    may legitimately customize any of these, and drift gates no run. Because
    provenance is not recorded for assets (unlike skills' ``x-gauntlet-*``
    frontmatter), this check cannot tell a deliberate customization from a stale
    copy — so it reports the difference and points at the scaffold to diff
    against, and never claims the file is wrong. Reporting the ambiguous truth
    beats today's silence.

    Per-project-by-design assets (``config.yaml``, ``pins.yaml``) are excluded at
    the taxonomy level (``init._PER_PROJECT_ASSETS``); including them would warn
    on every healthy repo.
    """
    from gauntlet.engine.init import SCAFFOLD_DIR, content_contract_assets

    name = "asset-drift"
    remedy = (
        f"diff each against {SCAFFOLD_DIR}/<asset> and re-apply your local "
        "changes onto the current version; `gauntlet init` will not update an "
        "existing asset for you (#19)"
    )
    drifted: list[str] = []
    missing: list[str] = []
    unreadable: list[str] = []
    total = 0

    for src, asset_rel in content_contract_assets():
        rel = (Path(asset_root) / asset_rel).as_posix()
        total += 1
        # Never dereference a symlinked asset (or a symlinked parent): reading
        # through it would pull content from outside the repo into diagnostics,
        # the same hazard `_check_skill` refuses (F-003). Report, do not read.
        if _has_symlinked_component(repo_root, rel):
            unreadable.append(f"{rel} (symlink; not dereferenced)")
            continue
        path = repo_root / rel
        if not path.exists():
            missing.append(rel)
            continue
        if not path.is_file():
            unreadable.append(f"{rel} (not a regular file)")
            continue
        # Bytes, not text: a scaffold asset is compared for identity, and an
        # unreadable/undecodable file must warn rather than crash a warn-only
        # check (the `_check_skill` F-002 posture).
        try:
            if path.read_bytes() != src.read_bytes():
                drifted.append(rel)
        except OSError as exc:
            unreadable.append(f"{rel} ({exc.strerror or exc})")

    problems = drifted + missing + unreadable
    if not problems:
        return CheckResult(
            name, OK,
            f"all {total} scaffolded assets match gauntlet {__version__}",
        )

    parts = []
    if drifted:
        parts.append(f"{len(drifted)} differ")
    if missing:
        parts.append(f"{len(missing)} missing")
    if unreadable:
        parts.append(f"{len(unreadable)} unreadable")
    # The set is bounded by the packaged scaffold (29 assets today), and every
    # path is needed to act on the warning. Do not elide results: doing so sends
    # an operator back to manually comparing the full tree to discover the
    # hidden files — the exact work this check exists to remove (#154).
    shown = ", ".join(problems)
    return CheckResult(
        name, WARN,
        f"{' / '.join(parts)} of {total} scaffolded assets vs gauntlet "
        f"{__version__} (customized or stale — init never updates one): {shown}",
        remedy=remedy,
    )


def _check_pin_file(repo_root: Path, pins: PinFile | None) -> CheckResult:
    if pins is None:
        return CheckResult(
            "pin-file", WARN, f"{pin_file_path(repo_root)} missing or unreadable",
            remedy="run the contract suite to regenerate .gauntlet/pins.yaml (FR-1.5)",
        )
    return CheckResult(
        "pin-file", OK,
        f"verified {pins.verified_date}; clis: {', '.join(sorted(pins.clis))}",
    )


# ---- aggregation ------------------------------------------------------------

def run_doctor(
    repo_root: Path, *, probes: DoctorProbes | None = None
) -> list[CheckResult]:
    """Run every environment check; returns results in display order."""
    probes = probes or real_probes()

    try:
        pins = load_pins(pin_file_path(repo_root))
    except Exception:
        pins = None

    results = [_check_version()]
    for cli in AGENT_CLIS:
        results.append(_check_cli(cli, probes, pins))
        auth = _check_cli_auth(cli, probes)
        if auth is not None:
            results.append(auth)
    results.append(_check_codex_cache(probes, pins))
    # Load the run config once up front: its `asset_root` tells the judge /
    # secrets / pipeline checks where assets live (default "." = repo root). A
    # missing/unloadable config is itself surfaced as a FAIL below.
    try:
        from gauntlet.engine.config import RunConfig

        config = RunConfig.load(repo_root / ".gauntlet" / "config.yaml")
        config_error: Exception | None = None
    except Exception as exc:
        config, config_error = None, exc
    asset_root = config.asset_root if config is not None else "."

    results.append(_check_claude_hook(repo_root, probes))
    results.append(_check_codex_hook(repo_root, pins))
    # Validate every committable skill (prd-author + operator) and its playbook at
    # the same warn-only severity (FR-6.5, FR-7.1). Imported here to avoid a
    # module-load cycle and to keep doctor's import surface lazy.
    from gauntlet.engine import skill as S

    for spec in S.SKILL_REGISTRY:
        results.append(_check_skill(repo_root, spec, asset_root))
        results.append(_check_playbook(repo_root, spec, asset_root))
    results.append(_check_judge(repo_root, asset_root))
    results.append(_check_repo_secrets(repo_root, asset_root))
    results.append(_check_asset_drift(repo_root, asset_root))

    if config is None:
        results.append(CheckResult(
            "config", FAIL, f".gauntlet/config.yaml not loadable: {config_error}",
            remedy="run `gauntlet init` to scaffold a config",
        ))
    else:
        referenced = _referenced_agents(repo_root, asset_root)
        # The engine-managed judge always consumes the `judge_llm` profile when
        # configured, even though no pipeline step names it (FR-7.1) — count it
        # as referenced so its key is required, not treated as unused.
        if referenced is not None and "judge_llm" in config.agents:
            referenced = referenced | {"judge_llm"}
        results.append(_check_api_keys(config, probes, referenced))
        results.append(_check_judge_classifier(config, probes))
        # FR-6.4: probe every profile's model/effort, and the sandbox repo-read of
        # any profile a shipped pipeline uses in reference/`phase` mode (FR-1.3).
        reference_profiles = _reference_mode_profiles(repo_root, asset_root)
        results.extend(
            _check_profiles(config, probes, repo_root, reference_profiles)
        )
        results.append(_check_test_command(config))
        results.append(_check_keep_awake(config))
        tracker_check = _check_tracker(config, probes)
        if tracker_check is not None:
            results.append(tracker_check)
    results.append(_check_pin_file(repo_root, pins))
    return results


def has_failure(results: list[CheckResult]) -> bool:
    return any(r.status == FAIL for r in results)


def check_writability(repo_root: Path) -> list[CheckResult]:
    """Probe each adapter's ability to write under the run-worktree root (P7f).

    **Opt-in, and deliberately not part of `run_doctor`.** Every other check
    here is offline and near-instant; this one spends a real agent turn per
    write mechanism per adapter, because reading the *post-tool* outcome is the
    only way to see a refusal at all (`proposals/P7d-gate-blocker.md` §2.4 — the
    judge is a PreToolUse hook, so the audit records `allow` for writes that
    never happened). Wiring that into the default `gauntlet doctor` would turn a
    diagnostic an operator runs reflexively into one that costs tokens and
    minutes, so it lives behind `gauntlet doctor --writability`.

    Probes directly under the derived worktrees root rather than creating a run
    worktree: the guard measured at P7d keys on the PATH (a literal `.git`
    segment), so the root's prefix is what determines the answer, and probing it
    needs no run, no branch and no lock.
    """
    from gauntlet.engine import gitops
    from gauntlet.engine import worktree as WT
    from gauntlet.engine import writability as W
    from gauntlet.engine.config import RunConfig

    try:
        config = RunConfig.load(repo_root / ".gauntlet" / "config.yaml")
    except Exception as exc:
        return [CheckResult("writability", FAIL, f"config not loadable: {exc}",
                            remedy="run `gauntlet init` to scaffold a config")]
    try:
        root = WT.worktrees_root(gitops.main_worktree_root(repo_root))
    except Exception as exc:
        return [CheckResult("writability", FAIL, f"cannot derive the run-worktree "
                            f"root: {exc}")]

    probe_root = root / ".doctor-probe"
    # The third site of post-review F-001's class, and the same answer: the
    # derived root is only contained if every segment of it is a real
    # directory. `mkdir(exist_ok=True)` would otherwise create this probe —
    # and the seed bytes the writability probe puts in it — through a symlink,
    # outside the repository, on a read-only diagnostic command.
    try:
        WT.require_contained(gitops.main_worktree_root(repo_root), probe_root)
    except WT.WorktreeUnavailable as exc:
        return [CheckResult(
            "writability", FAIL, str(exc),
            remedy="replace the symlinked segment with a real directory",
        )]
    results: list[CheckResult] = []
    seen: set[str] = set()
    try:
        probe_root.mkdir(parents=True, exist_ok=True)
        WT.ensure_root_marker(gitops.main_worktree_root(repo_root))
        for name, profile in (config.agents or {}).items():
            kind = getattr(profile, "adapter", None)
            if not kind or kind in seen:
                continue
            seen.add(kind)
            try:
                adapter = profile.build_adapter()
            except Exception as exc:
                results.append(CheckResult(
                    f"writability[{kind}]", WARN,
                    f"adapter {kind!r} could not be built: {exc}",
                ))
                continue
            if not W.should_probe(adapter):
                continue
            report = W.probe(adapter, probe_root, adapter_name=kind)
            if report.ok:
                results.append(CheckResult(
                    f"writability[{kind}]", OK, report.summary()))
            elif report.refused:
                results.append(CheckResult(
                    f"writability[{kind}]", FAIL,
                    f"{report.summary()} under {root}",
                    remedy=(
                        "the run worktree root is not writable by this agent "
                        "CLI; a `.git` segment in the path is the known cause "
                        "(proposals/P7d-gate-blocker.md §2)"
                    ),
                ))
            else:
                results.append(CheckResult(
                    f"writability[{kind}]", WARN, report.summary(),
                    remedy="the adapter could not run; check its CLI and auth",
                ))
    finally:
        import shutil

        shutil.rmtree(probe_root, ignore_errors=True)
    if not results:
        results.append(CheckResult(
            "writability", WARN,
            "no configured adapter declares a real CLI permission layer to probe",
        ))
    return results
