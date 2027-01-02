"""Pure immutable domain models and exceptions for OrdinFlow Web-Use (Layer 0)."""

from __future__ import annotations

from dataclasses import dataclass


class WebUseError(RuntimeError):
    """Base exception for browser automation errors."""


class WebDependencyError(WebUseError):
    """Raised when the optional `playwright` extra is not installed."""


class WebSecurityError(WebUseError):
    """Raised on security-boundary violations; never suppressible via `on_error: CONTINUE`."""


DEFAULT_FORBIDDEN_SUBMIT_TERMS: tuple[str, ...] = (
    "einreichen",
    "absenden",
    "verbindlich",
    "übermitteln",
    "uebermitteln",
    "kostenpflichtig",
    "abschicken",
    "submit",
    "send",
)


@dataclass(frozen=True, slots=True)
class WebSessionConfig:
    """Configuration for a Playwright-backed `WebUseSession`."""

    mode: str = "persistent"
    channel: str | None = None
    cdp_url: str = ""
    profile_name: str = "default"
    headless: bool = False
    allowed_hosts: tuple[str, ...] = ()
    draft_only: bool = True
    forbidden_submit_terms: tuple[str, ...] = DEFAULT_FORBIDDEN_SUBMIT_TERMS
    url_contains: str = ""
    timeout_ms: int = 15_000
    create_tab_if_missing: bool = False


@dataclass(frozen=True, slots=True)
class WebLocatorSpec:
    """Normalized semantic web locator specification with optional nested iFrame chain."""

    strategy: str
    value: str
    name: str | None = None
    exact: bool = False
    nth: int | None = None
    frames: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class WebActionResult:
    """Structured outcome returned by `WebUseSession` actions."""

    success: bool
    value: str = ""
    url: str = ""
    error: str = ""
    blocked_by_guard: bool = False
