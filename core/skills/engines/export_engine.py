"""Robotic Process Automation (RPA) Export Skill Engine powered by `core.computer_use`."""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from typing import Any

from core.case_metadata import build_export_context
from core.computer_use.session import ComputerUseSession, resolve_failure_policy
from core.computer_use.uia import UIALocator
from core.computer_use.window import find_window_hwnd, save_failure_screenshot
from core.skills.base import BaseSkill
from core.skills.case_router import (
    collect_case_fields,
    extract_all_skill_document_types as _extract_all_skill_document_types_fn,
    extract_folder_metadata,
    filter_matching_files as _filter_matching_files_fn,
    find_pending_cases as _find_pending_cases_fn,
    mark_file_skill_executed as _mark_file_skill_executed_fn,
)
from core.skills.condition_evaluator import evaluate_condition
from core.skills.error_handler import handle_action_error
from core.skills.exceptions import SkillActionError
from core.skills.loop_runner import (
    execute_for_each_collection,
    execute_for_each_document,
    execute_while_loop,
    has_for_each_document,
)
from core.skills.models import SkillTask, SkillType, TaskProgress, TaskResult
from core.skills.script_runner import execute_script_step
from core.skills.text_helpers import substitute_placeholders as _substitute_placeholders_fn
from core.web_use.dispatcher import WebSessionHolder, dispatch_web_action

logger = logging.getLogger(__name__)

_DRY_RUN_SKIP_ACTIONS: frozenset[str] = frozenset(
    {
        "CLICK",
        "DOUBLE_CLICK",
        "RIGHT_CLICK",
        "SCROLL",
        "TYPE_TEXT",
        "TYPE_FILE_PATH",
        "PASTE_CLIPBOARD",
        "HOTKEY",
        "PRESS_ENTER",
        "PRESS_TAB",
        "PRESS_KEY",
        "RUN_SCRIPT",
        "POWERSHELL",
        "EXECUTE_COMMAND",
        "SCRIPT",
        "MOUSE_CLICK",
    }
)


class ExportEngine(BaseSkill):
    """Executes step-by-step RPA desktop UI, RDP, script, and GDT export workflows."""

    def __init__(
        self,
        definition: dict[str, Any] | None = None,
        skill_manager: Any = None,
        vision_extractor: Any = None,
        web_session_holder: WebSessionHolder | None = None,
    ) -> None:
        if definition is None:
            definition = {"id": "export_engine", "name": "Export Engine", "type": "export"}

        super().__init__(definition)
        self.skill_manager = skill_manager
        self.vision_extractor = vision_extractor
        raw_tasks = definition.get("tasks")
        raw_steps = definition.get("steps")
        raw_actions = definition.get("actions")

        if isinstance(raw_tasks, list) and raw_tasks:
            actions = [a for t in raw_tasks if isinstance(t, dict) for a in t.get("actions", []) if isinstance(a, dict)]
        elif isinstance(raw_steps, list):
            actions = [s for s in raw_steps if isinstance(s, dict)]
        elif isinstance(raw_actions, list):
            actions = [a for a in raw_actions if isinstance(a, dict)]
        else:
            actions = []

        self.steps = self.actions = actions
        self.tasks: list[dict[str, Any]] = (
            [t for t in raw_tasks if isinstance(t, dict)] if isinstance(raw_tasks, list) else []
        )
        self.target_window = definition.get("target_window")
        if not self.target_window:
            for s in self.steps:
                if s.get("action_type") == "FOCUS_WINDOW" and s.get("window_title"):
                    self.target_window = s.get("window_title")
                    break
        self.rdp_prefix = definition.get("rdp_path_prefix", "")
        self.launch_skill_id = definition.get("launch_skill_id", "")
        self.executable_path = definition.get("executable_path", "")
        self.maximize_window = bool(definition.get("maximize_window", False))
        self._active_explicit_context: dict[str, Any] | None = None
        self._cu_session: ComputerUseSession = ComputerUseSession(vision_extractor=vision_extractor)
        self._web_session_holder: WebSessionHolder = (
            web_session_holder if web_session_holder is not None else WebSessionHolder()
        )

    @contextmanager
    def _web_session_scope(self):
        """Re-entrant scope ensuring only the outermost entry point closes the Playwright session."""
        self._web_session_holder.scope_depth += 1
        try:
            yield
        finally:
            self._web_session_holder.scope_depth -= 1
            if self._web_session_holder.scope_depth <= 0:
                self._web_session_holder.scope_depth = 0
                self._web_session_holder.close()

    def _substitute_placeholders(self, text: str, context: Mapping[str, Any]) -> str:
        return _substitute_placeholders_fn(text, context)

    def _save_failure_screenshot(self, step_id: str, desc: str = "", window_title: str | None = None) -> str | None:
        return save_failure_screenshot(step_id, desc, window_title)

    def _check_window(self, pattern: str) -> bool:
        return find_window_hwnd(pattern, require_visible=True) is not None

    def _check_element(self, loc: Mapping[str, Any], win: str) -> bool:
        if UIALocator.is_element_visible(loc, win, timeout_s=0.3):
            return True
        return self._cu_session.grounder.locate(loc, window_title=win) is not None

    def _raise_or_continue(self, step: Mapping[str, Any], step_id: str, action_type: str, error_msg: str) -> bool:
        policy = resolve_failure_policy(step)
        if policy == "continue":
            logger.warning("[ExportEngine] Step '%s' failed (continuing): %s", step_id, error_msg)
            return True
        if policy == "stop":
            raise SkillActionError(step_id, error_msg, action_type)
        return False

    def execute_actions(
        self,
        context: dict[str, Any],
        reporter: Callable[[TaskProgress], None] | None = None,
        depth: int = 0,
        dry_run: bool = False,
        actions: list[dict[str, Any]] | None = None,
    ) -> bool:
        """Executes actions sharing one `ComputerUseSession` across the entire top-level run."""
        effective_actions = actions if actions is not None else self.actions
        if not effective_actions:
            logger.info("[!] Skill '%s' has no actions configured. Completed as no-op.", self.id)
            return True

        with self._web_session_scope():
            return self._execute_actions_inner(
                effective_actions=effective_actions,
                context=context,
                reporter=reporter,
                depth=depth,
                dry_run=dry_run,
            )

    def _execute_actions_inner(
        self,
        effective_actions: list[dict[str, Any]],
        context: dict[str, Any],
        reporter: Callable[[TaskProgress], None] | None,
        depth: int,
        dry_run: bool,
    ) -> bool:
        # Keep one ScreenSession + OCR cache alive across nested loops/branches/sub-steps
        if depth == 0:
            self._cu_session = ComputerUseSession(vision_extractor=self.vision_extractor)
        else:
            self._cu_session.vision_extractor = self.vision_extractor

        total_actions = len(effective_actions)
        step_map = {str(s.get("id")): idx for idx, s in enumerate(effective_actions) if s.get("id")}
        act_idx = 0

        while act_idx < total_actions:
            if not self.wait_for_queue(reporter, "Skill paused..."):
                logger.info("[*] Skill execution stopped by queue.")
                return False

            step = effective_actions[act_idx]
            action_type = str(step.get("action_type") or step.get("type", "")).upper()
            step_id = str(step.get("id") or f"act_{act_idx + 1}")
            desc = str(step.get("description") or action_type)
            prefix = f"[Sub-Skill L{depth}] " if depth > 0 else ""

            if reporter:
                reporter(
                    TaskProgress(
                        current=act_idx + 1,
                        total=total_actions,
                        message=f"{prefix}Action {act_idx + 1}/{total_actions}: {desc}",
                        percent=int(((act_idx + 1) / total_actions) * 100),
                    )
                )

            logger.info("  [Action %d/%d] %s%s: %s", act_idx + 1, total_actions, prefix, step_id, desc)

            if dry_run and action_type in _DRY_RUN_SKIP_ACTIONS:
                logger.info("  [DRY RUN] Simulated input action: %s", action_type)
                act_idx += 1
                continue

            next_idx = self._dispatch_single_step(
                step=step,
                step_id=step_id,
                action_type=action_type,
                act_idx=act_idx,
                step_map=step_map,
                context=context,
                reporter=reporter,
                depth=depth,
                dry_run=dry_run,
            )
            if next_idx is None:
                return False
            if next_idx == -1:
                return True

            delay_ms = int(step.get("delay_ms", 300))
            if delay_ms > 0 and not self.interruptible_sleep(
                delay_ms / 1000.0, reporter=reporter, paused_msg="Skill paused..."
            ):
                return False
            act_idx = next_idx

        if reporter and depth == 0:
            reporter(
                TaskProgress(
                    current=total_actions,
                    total=total_actions,
                    message=f"Completed {self.name}",
                    percent=100.0,
                )
            )
        return True

    def _dispatch_single_step(
        self,
        *,
        step: dict[str, Any],
        step_id: str,
        action_type: str,
        act_idx: int,
        step_map: dict[str, int],
        context: dict[str, Any],
        reporter: Callable[[TaskProgress], None] | None,
        depth: int,
        dry_run: bool,
    ) -> int | None:
        """Executes one action step. Returns next index, `-1` for early success, or `None` on failure."""
        cu = self._cu_session
        sub_exec = lambda acts, ctx, d: self._execute_nested_actions(acts, ctx, d, dry_run, reporter)  # noqa: E731
        wait_q = lambda: self.wait_for_queue(reporter, "Skill paused...")  # noqa: E731
        sleep_fn = lambda s: self.interruptible_sleep(s, reporter=reporter, paused_msg="Skill paused...")  # noqa: E731

        if action_type.startswith("WEB_"):
            return dispatch_web_action(
                action_type=action_type,
                step=step,
                step_id=step_id,
                act_idx=act_idx,
                holder=self._web_session_holder,
                context=context,
                substitute_fn=self._substitute_placeholders,
                wait_for_queue_fn=wait_q,
                dry_run=dry_run,
            )

        if action_type == "FOCUS_WINDOW":
            ready = cu.focus_window(
                step=step,
                context=context,
                default_target_window=self.target_window,
                launch_skill_id=self.launch_skill_id,
                executable_path=self.executable_path,
                default_maximize=self.maximize_window,
                substitute_fn=self._substitute_placeholders,
                execute_skill_fn=self.execute_skill,
                is_cancelled_fn=lambda: not self.wait_for_queue(),
            )
            if not ready and step.get("window_title"):
                logger.warning("[ExportEngine] Window '%s' could not be readied in step '%s'.", step.get("window_title"), step_id)
            return act_idx + 1

        if action_type in ("CLICK", "DOUBLE_CLICK", "RIGHT_CLICK"):
            out = cu.click(
                step, step_id, action_type, context, self.target_window, self._substitute_placeholders, wait_q, sleep_fn
            )
            if not out.success and not self._raise_or_continue(step, step_id, action_type, out.error):
                return None
            return act_idx + 1

        if action_type == "SCROLL":
            out = cu.scroll(step, context, self.target_window, self._substitute_placeholders)
            if not out.success and not self._raise_or_continue(step, step_id, action_type, out.error):
                return None
            return act_idx + 1

        if action_type in ("TYPE_TEXT", "PASTE_CLIPBOARD"):
            out = cu.type_text(step, step_id, action_type, context, self.target_window, self._substitute_placeholders)
            if not out.success and not self._raise_or_continue(step, step_id, action_type, out.error):
                return None
            return act_idx + 1

        if action_type == "TYPE_FILE_PATH":
            out = cu.type_file_path(
                step, step_id, context, self.target_window, self.rdp_prefix, self._substitute_placeholders
            )
            if not out.success and not self._raise_or_continue(step, step_id, action_type, out.error):
                return None
            return act_idx + 1

        if action_type == "HOTKEY":
            out = cu.hotkey(step, context, self.target_window, self._substitute_placeholders)
            if not out.success and not self._raise_or_continue(step, step_id, action_type, out.error):
                return None
            return act_idx + 1

        if action_type == "WAIT_FOR_ELEMENT":
            if not cu.wait_for_element(step, context, self.target_window, self._substitute_placeholders, wait_q, sleep_fn):
                if not self.wait_for_queue():
                    return None
                if resolve_failure_policy(step) == "stop":
                    win = self._substitute_placeholders(str(step.get("window_title") or self.target_window or ""), context)
                    self._save_failure_screenshot(step_id, f"Wait Timeout: {step.get('locator')}", win)
                    return None
            return act_idx + 1

        if action_type == "WAIT_FOR_CHANGE":
            out = cu.wait_for_change(step, context, self.target_window, self._substitute_placeholders, wait_q, sleep_fn)
            if not out.success and resolve_failure_policy(step) != "continue":
                return None
            return act_idx + 1

        if action_type == "WAIT_FOR_STABLE":
            out = cu.wait_for_stable(step, context, self.target_window, self._substitute_placeholders, wait_q, sleep_fn)
            if not out.success and resolve_failure_policy(step) != "continue":
                return None
            return act_idx + 1

        if action_type == "VERIFY_SCREEN":
            return self._handle_verify_screen(step, step_id, act_idx, step_map, context, depth, wait_q, sleep_fn)

        if action_type == "CALL_SKILL":
            sub_id = str(step.get("skill_id") or "")
            if sub_id and not self.execute_skill(sub_id, context, depth=depth + 1, dry_run=dry_run):
                return None
            return act_idx + 1

        if action_type in ("SLEEP", "DELAY", "WAIT"):
            duration_s = float(step.get("duration_s", step.get("delay_ms", 1000) / 1000.0))
            return act_idx + 1 if sleep_fn(duration_s) else None

        if action_type in ("RUN_SCRIPT", "POWERSHELL", "EXECUTE_COMMAND", "SCRIPT"):
            ok = execute_script_step(step, context, self._substitute_placeholders, self.wait_for_queue, reporter)
            if not ok and resolve_failure_policy(step) == "stop":
                return None
            return act_idx + 1

        if action_type in ("BRANCH", "IF_CONDITION"):
            is_true = evaluate_condition(step.get("condition"), context, self._check_window, self._check_element)
            branch_actions = step.get("then_actions", []) if is_true else step.get("else_actions", [])
            if branch_actions and not sub_exec(branch_actions, context, depth + 1):
                return None
            return act_idx + 1

        if action_type == "FOR_EACH_DOCUMENT":
            ok = execute_for_each_document(
                step=step,
                skill_id=self.id,
                context=context,
                sub_executor_fn=sub_exec,
                depth=depth,
                dry_run=dry_run,
                reporter=reporter,
                wait_for_queue_fn=self.wait_for_queue,
                explicit_context=self._active_explicit_context,
            )
            return act_idx + 1 if ok else None

        if action_type == "FOR_EACH":
            ok = execute_for_each_collection(step, context, sub_exec, depth, reporter, self.wait_for_queue)
            return act_idx + 1 if ok else None

        if action_type == "WHILE_LOOP":
            ok = execute_while_loop(
                step, context, sub_exec, self._check_window, self._check_element, depth, reporter, self.wait_for_queue
            )
            return act_idx + 1 if ok else None

        if action_type == "EXTRACT_UI_TEXT":
            var_name, text, win = cu.extract_ui_text(step, context, self.target_window, self._substitute_placeholders)
            if not text and step.get("required", False):
                err_msg = f"Failed to extract UI text in step {step_id}"
                if not handle_action_error(
                    step, step_id, err_msg, context,
                    save_screenshot_fn=lambda sid, msg, target_win=win: self._save_failure_screenshot(sid, msg, target_win),
                ):
                    return None
            context[var_name] = text.strip()
            logger.info("  [Action %s] EXTRACT_UI_TEXT: Stored %d chars -> {%s}", step_id, len(text), var_name)
            return act_idx + 1

        if action_type == "VALIDATE_UI_STATE":
            cond = step.get("condition") or step
            if not evaluate_condition(cond, context, self._check_window, self._check_element):
                win = self._substitute_placeholders(str(step.get("window_title") or self.target_window or ""), context)
                err_msg = f"UI State Validation failed in step {step_id}: {cond}"
                if not handle_action_error(
                    step, step_id, err_msg, context,
                    save_screenshot_fn=lambda sid, msg, target_win=win: self._save_failure_screenshot(sid, msg, target_win),
                ):
                    return None
            return act_idx + 1

        if action_type == "SET_VARIABLE":
            raw_var = str(step.get("variable") or step.get("var") or step.get("name") or "")
            var_name = self._substitute_placeholders(raw_var, context).strip().strip("{}")
            if var_name:
                context[var_name] = self._substitute_placeholders(str(step.get("value") or step.get("val") or ""), context)
            return act_idx + 1

        if action_type == "EXPORT_GDT":
            return self._handle_export_gdt(step, step_id, act_idx, context)

        return act_idx + 1

    def _handle_verify_screen(
        self,
        step: dict[str, Any],
        step_id: str,
        act_idx: int,
        step_map: dict[str, int],
        context: dict[str, Any],
        depth: int,
        wait_q: Callable[[], bool],
        sleep_fn: Callable[[float], bool],
    ) -> int | None:
        max_retries = max(1, int(step.get("max_retries", 1)))
        retry_delay_s = float(step.get("retry_delay_s", 1.0))
        success = False
        for attempt in range(1, max_retries + 1):
            if not wait_q():
                return None
            success, _ = self._cu_session.verify_screen(step, context, self.target_window, self._substitute_placeholders)
            if success:
                break
            if attempt < max_retries and not sleep_fn(retry_delay_s):
                return None

        if not self.wait_for_queue():
            return None

        if success:
            on_succ = str(step.get("on_success") or "continue")
            if on_succ == "stop_success":
                return -1
            return step_map.get(on_succ, act_idx + 1)

        on_fail = str(step.get("on_failure") or "stop")
        on_fail_action = step.get("on_failure_action")
        if on_fail_action == "run_skill" or on_fail == "run_skill":
            sub_skill = str(step.get("on_failure_skill") or "")
            if sub_skill and not self.execute_skill(sub_skill, context, depth=depth + 1):
                return None
            return act_idx + 1
        if on_fail == "stop" and not on_fail_action:
            return None
        if on_fail == "continue" or on_fail_action == "continue":
            return act_idx + 1
        return step_map.get(on_fail, act_idx + 1)

    def _handle_export_gdt(self, step: dict[str, Any], step_id: str, act_idx: int, context: dict[str, Any]) -> int | None:
        from core.skills.engines.gdt_engine import export_case_to_gdt

        target_dir = self._substitute_placeholders(
            str(step.get("target_dir") or step.get("export_dir") or "./PVS_Transfer"), context
        )
        try:
            gdt_path = export_case_to_gdt(
                data=dict(context),
                target_dir=target_dir,
                codepage=str(step.get("codepage") or "cp437"),
                sender_id=str(step.get("sender_id") or "ORDINFLOW"),
                receiver_id=str(step.get("receiver_id") or "PVS"),
                write_semaphore=bool(step.get("write_semaphore", False)),
            )
            context["last_gdt_file"] = gdt_path
            logger.info("  [Action %s] EXPORT_GDT exported: %s", step_id, gdt_path)
            return act_idx + 1
        except Exception as e:
            err_msg = f"EXPORT_GDT failed in step {step_id}: {e}"
            if not handle_action_error(
                step, step_id, err_msg, context,
                save_screenshot_fn=lambda sid, msg: self._save_failure_screenshot(sid, msg, None),
            ):
                return None
            return act_idx + 1

    execute_steps = execute_actions

    def execute(self, task: SkillTask, reporter: Callable[[TaskProgress], None] | None = None) -> TaskResult:
        context = dict(task.context or {})
        folder_name = context.get("folder_name")
        folder_path = context.get("folder_path")

        from core.state import DashboardState

        target_base = DashboardState.config.target_base_dir if DashboardState.config else "./Cases"
        try:
            with self._web_session_scope():
                if folder_path or folder_name:
                    resolved_folder = (
                        str(folder_path) if folder_path else os.path.abspath(os.path.join(target_base, str(folder_name)))
                    )
                    success = self.execute_skill_for_folder(resolved_folder, context, reporter)
                    return TaskResult(
                        success=success,
                        error=None if success else f"Execution failed for folder: {os.path.basename(resolved_folder)}",
                        data={"folder_path": resolved_folder, "status": "completed" if success else "failed"},
                    )

                pending = self.find_pending_cases(target_base)
                if not pending:
                    if reporter:
                        reporter(TaskProgress(current=0, total=0, message="No pending approved cases found.", percent=100.0))
                    return TaskResult(success=True, data={"pending_count": 0, "message": "No pending cases"})

                for c in pending:
                    if not self.wait_for_queue(reporter, "Skill paused..."):
                        return TaskResult(success=False, error="Batch execution stopped by queue.")
                    c_ctx = dict(context)
                    c_ctx["folder_name"] = c["folder_name"]
                    c_ctx["folder_path"] = c["folder_path"]
                    if not self.execute_skill_for_folder(c["folder_path"], c_ctx, reporter):
                        return TaskResult(
                            success=False,
                            error=f"Batch execution failed at case: {c.get('folder_name', 'Unknown')}",
                            data={"total_cases": len(pending), "status": "stopped_or_failed"},
                        )
                return TaskResult(success=True, data={"total_cases": len(pending), "status": "completed"})
        except SkillActionError as sae:
            logger.error("[ExportEngine] Step execution failed: %s", sae)
            return TaskResult(
                success=False,
                error=str(sae),
                data={"status": "failed", "step_id": sae.step_id, "action_type": sae.action_type},
            )
        except Exception as e:
            logger.error("[ExportEngine] Execution error: %s", e, exc_info=True)
            return TaskResult(success=False, error=str(e), data={"status": "failed"})

    def _execute_nested_actions(
        self,
        actions: list[dict[str, Any]],
        context: dict[str, Any],
        depth: int,
        dry_run: bool,
        reporter: Callable[[TaskProgress], None] | None,
    ) -> bool:
        return self.execute_actions(context=context, reporter=reporter, depth=depth, dry_run=dry_run, actions=actions)

    def get_target_document_types(self) -> list[str]:
        return _extract_all_skill_document_types_fn(self.definition)

    def filter_matching_files(self, folder_path: str, allowed_types: list[str] | None = None) -> list[dict[str, Any]]:
        _, delimiter = self._get_folder_config()
        return _filter_matching_files_fn(folder_path, allowed_types or self.get_target_document_types(), delimiter=delimiter)

    def _get_folder_config(self) -> tuple[Any, str]:
        from core.state import DashboardState

        if DashboardState.config:
            return DashboardState.config.folder_structure, DashboardState.config.folder_delimiter or "__"
        cfg = getattr(self.skill_manager, "config", None)
        return getattr(cfg, "folder_structure", None), "__"

    def find_pending_cases(self, target_base_dir: str) -> list[dict[str, Any]]:
        if not self.enabled:
            return []
        folder_struct, delimiter = self._get_folder_config()
        return _find_pending_cases_fn(
            target_base_dir, self.id, self.get_target_document_types(), folder_structure=folder_struct, delimiter=delimiter
        )

    def execute_skill_for_folder(
        self,
        folder_path: str,
        context: dict[str, Any] | None = None,
        reporter: Callable[[TaskProgress], None] | None = None,
    ) -> bool:
        all_matching = self.filter_matching_files(folder_path, self.get_target_document_types())
        matching_files = [f for f in all_matching if self.id not in f.get("executed_skills", [])]
        if not matching_files:
            return True

        folder_struct, delimiter = self._get_folder_config()
        folder_meta = extract_folder_metadata(folder_path, folder_structure=folder_struct, delimiter=delimiter)
        case_fields = collect_case_fields(folder_path, all_matching)
        match_paths = [mf["fullpath"] for mf in matching_files]

        with self._web_session_scope():
            if has_for_each_document(self.definition):
                case_ctx = build_export_context(folder_meta, case_fields=case_fields, explicit_context=context)
                case_ctx["folder_path"] = folder_path
                case_ctx["matching_files"] = match_paths
                case_ctx.setdefault("document_fullpath", matching_files[0]["fullpath"])
                case_ctx.setdefault("filename", matching_files[0]["filename"])
                case_ctx.setdefault("document_type", matching_files[0]["document_type"])
                prev_explicit = self._active_explicit_context
                self._active_explicit_context = context
                try:
                    return self.execute_steps(case_ctx, reporter=reporter)
                finally:
                    self._active_explicit_context = prev_explicit

            for f in matching_files:
                if not self.wait_for_queue(reporter, "Skill paused..."):
                    return False
                file_ctx = build_export_context(
                    folder_meta, case_fields=case_fields, doc_fields=f.get("fields"), explicit_context=context
                )
                file_ctx["folder_path"] = folder_path
                file_ctx["matching_files"] = match_paths
                file_ctx["document_fullpath"] = f["fullpath"]
                file_ctx["document_type"] = f["document_type"]
                file_ctx["filename"] = f["filename"]
                if not self.execute_steps(file_ctx, reporter=reporter):
                    return False
                self.mark_file_executed(f["fullpath"])
            return True

    def mark_file_executed(self, filepath: str) -> bool:
        return _mark_file_skill_executed_fn(filepath, self.id)

    def mark_file_skill_executed(self, filepath: str, skill_id: str) -> bool:
        return _mark_file_skill_executed_fn(filepath, skill_id)

    def execute_skill(
        self,
        skill_id: str,
        context: dict[str, Any] | None = None,
        depth: int = 0,
        dry_run: bool = False,
    ) -> bool:
        if depth > 5 or not self.skill_manager:
            return False
        skill_def = self.skill_manager.get_skill(skill_id) if hasattr(self.skill_manager, "get_skill") else None
        engine: BaseSkill | None = None
        if isinstance(skill_def, dict):
            if not skill_def.get("enabled", True):
                return False
            if skill_def.get("type") == "import":
                from core.skills.engines.import_engine import ImportEngine

                engine = ImportEngine(skill_def)
            else:
                engine = ExportEngine(
                    skill_def,
                    skill_manager=self.skill_manager,
                    vision_extractor=self.vision_extractor,
                    web_session_holder=self._web_session_holder,
                )
        elif hasattr(self.skill_manager, "get_skill_engine"):
            engine = self.skill_manager.get_skill_engine(skill_id, vision_extractor=self.vision_extractor)
            if isinstance(engine, ExportEngine):
                engine._web_session_holder = self._web_session_holder
        if not engine or not engine.enabled:
            return False

        exec_ctx = context if context is not None else {}
        try:
            if isinstance(engine, ExportEngine):
                return engine.execute_actions(exec_ctx, depth=depth, dry_run=dry_run)
            task = SkillTask(
                id=f"{skill_id}_{int(time.time() * 1000)}",
                skill_id=skill_id,
                skill_name=engine.name,
                skill_type=getattr(engine, "skill_type", SkillType.EXPORT),
                context=exec_ctx,
            )
            return bool(engine.execute(task).success)
        except SkillActionError:
            if depth > 0:
                raise
            return False
        except Exception as e:
            logger.error("[ExportEngine] execute_skill '%s' error: %s", skill_id, e, exc_info=True)
            if depth > 0:
                raise
            return False

    def find_pending_cases_for_skill(self, skill_id: str, target_base_dir: str) -> list[dict[str, Any]]:
        if self.id == skill_id:
            return self.find_pending_cases(target_base_dir)
        if self.skill_manager:
            engine = self.skill_manager.get_skill_engine(skill_id, self.vision_extractor)
            if isinstance(engine, ExportEngine):
                return engine.find_pending_cases(target_base_dir)
        return []
