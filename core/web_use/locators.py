"""Pure semantic locator parser and Playwright locator resolver (Layer 0)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from core.web_use.models import WebLocatorSpec

MAX_FRAME_DEPTH = 5

_STRATEGY_ALIASES: dict[str, str] = {
    "role": "role",
    "label": "label",
    "placeholder": "placeholder",
    "text": "text",
    "test_id": "test_id",
    "testid": "test_id",
    "data-testid": "test_id",
    "css": "css",
    "selector": "css",
}


def _parse_frames(raw: Mapping[str, Any]) -> tuple[str, ...]:
    raw_frame = raw.get("frame") if "frame" in raw else raw.get("frames")
    if raw_frame is None:
        return ()
    if isinstance(raw_frame, str):
        items = [raw_frame.strip()] if raw_frame.strip() else []
    elif isinstance(raw_frame, (list, tuple)):
        items = [str(f).strip() for f in raw_frame if isinstance(f, str) and f.strip()]
    else:
        raise ValueError("Locator 'frame' must be a selector string or list of selector strings.")

    if len(items) > MAX_FRAME_DEPTH:
        raise ValueError(f"Locator frame chain exceeds maximum depth of {MAX_FRAME_DEPTH}.")
    return tuple(items)


def _extract_strategy_value(raw: Mapping[str, Any], strategy: str) -> str:
    candidates: list[Any] = [raw.get("value")]
    if strategy == "role":
        candidates.append(raw.get("role"))
    elif strategy == "css":
        candidates.extend([raw.get("selector"), raw.get("css")])
    elif strategy == "test_id":
        candidates.extend([raw.get("test_id"), raw.get("testid"), raw.get("data-testid")])
    else:
        candidates.append(raw.get(strategy))

    for cand in candidates:
        if isinstance(cand, str) and cand.strip():
            return cand.strip()
    return ""


def parse_locator(raw: Mapping[str, Any] | WebLocatorSpec) -> WebLocatorSpec:
    """Parses and validates a web locator dict into an immutable `WebLocatorSpec`."""
    if isinstance(raw, WebLocatorSpec):
        return raw
    if not isinstance(raw, Mapping) or not raw:
        raise ValueError("Web locator must be a non-empty mapping.")

    raw_strategy = str(raw.get("strategy") or raw.get("type") or "").strip().lower()
    if not raw_strategy:
        for key in ("role", "label", "placeholder", "text", "test_id", "testid", "data-testid", "css", "selector"):
            if isinstance(raw.get(key), str) and raw[key].strip():
                raw_strategy = key
                break

    strategy = _STRATEGY_ALIASES.get(raw_strategy)
    if not strategy:
        raise ValueError(
            f"Unsupported web locator strategy {raw_strategy!r}. "
            "Allowed: role, label, placeholder, text, test_id, css."
        )

    value = _extract_strategy_value(raw, strategy)
    if not value:
        raise ValueError(f"Web locator with strategy {strategy!r} requires a non-empty value.")

    raw_name = raw.get("name")
    name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None
    exact = bool(raw.get("exact", False))

    nth: int | None = None
    if raw.get("nth") is not None:
        raw_nth = raw["nth"]
        if isinstance(raw_nth, bool) or not isinstance(raw_nth, int) or raw_nth < 0:
            raise ValueError(f"Locator 'nth' must be a non-negative integer (got {raw_nth!r}).")
        nth = raw_nth

    frames = _parse_frames(raw)
    return WebLocatorSpec(strategy=strategy, value=value, name=name, exact=exact, nth=nth, frames=frames)


def resolve_playwright_locator(page: Any, spec: WebLocatorSpec) -> Any:
    """Resolves a `WebLocatorSpec` against a Playwright `Page` (supports nested iFrames)."""
    root: Any = page
    for frame_sel in spec.frames:
        root = root.frame_locator(frame_sel)

    if spec.strategy == "role":
        kwargs: dict[str, Any] = {"exact": spec.exact}
        if spec.name is not None:
            kwargs["name"] = spec.name
        locator = root.get_by_role(spec.value, **kwargs)
    elif spec.strategy == "label":
        locator = root.get_by_label(spec.value, exact=spec.exact)
    elif spec.strategy == "placeholder":
        locator = root.get_by_placeholder(spec.value, exact=spec.exact)
    elif spec.strategy == "text":
        locator = root.get_by_text(spec.value, exact=spec.exact)
    elif spec.strategy == "test_id":
        locator = root.get_by_test_id(spec.value)
    else:
        locator = root.locator(spec.value)

    if spec.nth is not None:
        locator = locator.nth(spec.nth)
    return locator
