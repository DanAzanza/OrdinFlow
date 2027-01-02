"""Clean-slate layered Browser Automation package (`core.web_use`) for OrdinFlow."""

from core.web_use.dispatcher import WebSessionHolder, dispatch_web_action
from core.web_use.locators import MAX_FRAME_DEPTH, parse_locator, resolve_playwright_locator
from core.web_use.models import (
    DEFAULT_FORBIDDEN_SUBMIT_TERMS,
    WebActionResult,
    WebDependencyError,
    WebLocatorSpec,
    WebSecurityError,
    WebSessionConfig,
    WebUseError,
)
from core.web_use.security import (
    check_draft_only_guard,
    host_matches_allowlist,
    resolve_browser_profile_dir,
    sanitize_url_for_log,
    validate_loopback_cdp_url,
    validate_profile_name,
    validate_upload_files,
    validate_url,
)
from core.web_use.session import WebUseSession, save_web_failure_screenshot

__all__ = [
    "DEFAULT_FORBIDDEN_SUBMIT_TERMS",
    "MAX_FRAME_DEPTH",
    "WebActionResult",
    "WebDependencyError",
    "WebLocatorSpec",
    "WebSecurityError",
    "WebSessionConfig",
    "WebSessionHolder",
    "WebUseError",
    "WebUseSession",
    "check_draft_only_guard",
    "dispatch_web_action",
    "host_matches_allowlist",
    "parse_locator",
    "resolve_browser_profile_dir",
    "resolve_playwright_locator",
    "sanitize_url_for_log",
    "save_web_failure_screenshot",
    "validate_loopback_cdp_url",
    "validate_profile_name",
    "validate_upload_files",
    "validate_url",
]
