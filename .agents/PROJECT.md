# OrdinFlow Project Architecture & Operational Knowledge Base

> **Rule**: Authoritative project memory for **architecture, operational contracts, verification commands, commit scopes, security boundaries, and domain invariants**.

---

## 1. Quality Gate & Commit Scopes
* **CI Verification**: `python scripts/verify_ci.py` (Ruff, Pyright across `core/` and `routes/`, full pytest suite).
* **Commit Scopes**: `[Core]`, `[Vision]`, `[RPA]`, `[Skills]`, `[API]`, `[UI]`, `[CI]`, `[Docs]`.
* **Subagent Roles**: `plan_critic` (Architecture sparring), `pre_commit_auditor` (Pre-commit diff audit).

---

## 2. Extraction & Vision Pipeline Invariants

### 📄 Single-Customer-Per-PDF Field Pooling Invariant
* In OrdinFlow, a single input PDF ALWAYS belongs to a single customer/patient/case, even when it contains multiple document types (e.g. Page 1 is `Arztbrief` and Page 2 is `Rezept` or `Laborbefund`).
* All extracted metadata fields across all pages of that PDF MUST be pooled and voted on together into a single shared PDF-wide consensus pool (via `ExtractionPipeline` / `_evaluate_round`), while only the `Document` type (`doc_type`) remains specific to each split document group when routing and saving sub-PDFs.
* Field schemas are unioned across all detected document types in the PDF so every relevant field is extracted and pooled across all non-empty pages, ensuring all split sub-documents inherit complete customer metadata (such as `Nachname`, `Vorname`, `Geburtsdatum`) and route into the exact same case folder.
* Do not isolate field voting per document type within the same PDF: cross-page pooling significantly improves statistical consensus and prevents split sub-documents from routing into separate or incomplete folders. Sub-document signature checks (`Signed`) remain isolated per split group.

### 📄 Empty-Page Multi-Document Split & Pre-Flight Coverage Trap
* **Strikter Pre-Flight Page Coverage Check**: `FileService.split_multi_page_pdf` erzwingt vor dem Zerschneiden eines PDFs, dass *alle* physischen Seiten des Eingabedokuments in `page_results` abgedeckt sind (`uncovered_pages = total_doc_pages - covered_pages`), um Datenverlust zu verhindern.
* **LEER-Seiten-Accounting**: Auch wenn `save_empty_pages=False` konfiguriert ist, müssen leere Seiten in `page_results` als `{"Document": "LEER", "pages": [...]}` aufgeführt bleiben. `split_multi_page_pdf` verwirft sie beim Erzeugen der Teil-PDFs automatisch. Fehlen sie jedoch in `page_results`, schlägt der Pre-Flight-Check fehl und das Dokument landet fälschlicherweise in der manuellen Prüfung.
* **Entkopplung von Split-Entscheidung und Filterung**: Der Multi-Document-Split darf erst ab mindestens zwei **nicht-leeren** Dokumentgruppen auslösen (`len([pr for pr in page_results if pr.get("Document") not in ("LEER", "BLANK")]) > 1`). Bei einem Einzeldokument mit zwischengehefteter Leerseite (z. B. Seite 1 `Vertrag`, Seite 2 `LEER`, Seite 3 `Vertrag`) verhindert dies das versehentliche Zerschneiden in zwei separate Verträge und leitet das PDF stattdessen an `save_filtered_pdf` weiter, um die Leerseite sauber zu entfernen.

### 📄 Case Metadata (`.case.json`) vs. Inbox Sidecar (`.meta`) Lifecycle
* **`Inbox/` (per-file `<file>.pdf.meta`)**: Unchanged. Used strictly for quarantine/manual review (`status: "review"`), retained processed sources (`keep_inbox_files=True`, `status: "processed"`), and inheritance tracking (`inherited_fields`, `inherited_from`).
* **`Cases/` (single per-case `<case_folder>/.case.json`, `schema_version: 1`)**: Clean routed documents do **not** create per-file `<file>.pdf.meta` files. Instead, consensus-validated fields (raw, pre-path-sanitization) and per-document routing/export state (`documents.<filename>.{document_type, fields, routed_at, executed_skills, skill_execution_history}`) are atomically persisted and merged into `<case_folder>/.case.json` via `core/case_metadata.py`.
  * **Merge Invariant**: Existing valid values in `.case.json` must never be overwritten by missing placeholders (`----`, `[MISSING]`, empty string); valid `False`/`0` values are preserved.
  * **Folder Consolidation**: Renaming or consolidating incomplete/orphan case folders merges both `.case.json` files (remapping deduplicated filenames and unioning `executed_skills`) instead of overwriting or deduplicating `.case.json`.
  * **Cross-Patient Isolation & Recompute-on-Remove**: Moving or splitting a document out of a multi-document case folder (`move_case_document`, `split_api._load_prior_split_context`) never copies case-level `fields` from other documents—only single-document source folders inherit `case.fields`. Removing a document (`remove_case_document`) recomputes `payload["fields"]` chronologically by `routed_at` from the remaining documents so misrouted data cannot linger.
  * **Legacy Coexistence & Export Context Priority**: Export readers (`case_router`, `ExportEngine`, `loop_runner`, `GDTEngine`, `cases_api`) read `.case.json` first with per-file fallback to legacy `<file>.pdf.meta` (unpacking `meta["extracted"]`). Context resolution strictly follows `folder_meta < case.fields < doc.fields < explicit task.context` (case-insensitive).
  * **Skill Execution Tracking**: `mark_file_skill_executed` updates `.case.json` atomically when present in the folder (no new `.pdf.meta` created) and falls back to `<file>.pdf.meta` only for legacy folders without `.case.json`.

### ⏱️ Dependent Document Context Boundary (`last_context`)
* When routing multi-page or dependent medical records (e.g. lab annexes following a primary doctor letter), `last_context` inheritance is strictly bounded:
  1. Maximum age limit: **60 seconds** (1 minute).
  2. Spatial scope: Same parent directory.
* Context must never leak across separate folders, patient batches, or restart boundaries.
* Inherited fields are transparently tracked in `.meta` (`inherited_fields`, `inherited_from`). Config option `review_on_inheritance: true` routes documents to human review if fields were inherited.

---

## 3. Computer-Use Architecture (`core/computer_use/`)
* **3-Layer Clean-Slate Package** (replaces legacy `grounder`, `uia_locator`, `window_manager`, `shield`, `action_executor`, `skill_recorder` with zero shims):
  * **Layer 0 (pure, zero OS imports)**: `models.py`, `diff.py` (exact full-res CRC32 fingerprint, 3×3 morphological `OPEN` before dilation to ignore 2px blinking cursors, direct 28px-aligned `prepare_vlm_crop`), `vlm_grounding.py` (flat GBNF-safe JSON schemas, Qwen3-VL native `[0, 1000]` parser, max 1 image/call, coarse-to-fine 448×448 zoom refinement, diff-only `evaluate_diff_with_vlm`).
  * **Layer 1 (Win32-guarded)**: `window.py`, `capture.py` (32-bit top-down `GetDIBits`, modal-rect union, `ScreenSession` LRU-8 exact OCR cache), `uia.py` (`IUIAutomation2` 1500ms timeouts, auto-skip RDP, `ControlViewWalker` budget + Win32 fallback; `comtypes` optional on Windows), `input.py` (40-byte Win64 `INPUT`, unsigned wheel delta, clipboard-history exclusion, `input_shield` + `atexit`).
  * **Layer 2 (orchestration)**: `grounding.py` (4-tier `UnifiedGrounder`: UIA → diff-first cached RapidOCR → Qwen3-VL `[0, 1000]` with diff-crop gated on `area >= 10_000` → `rel_pos`), `session.py` (`ComputerUseSession`: `focus_window`, `click` with `verify_change`, `scroll`, `type_text`, `type_file_path`, `hotkey`, `wait_for_element`, `wait_for_change`, `wait_for_stable`, `verify_screen`, `extract_ui_text`), `recorder.py` (`SkillRecorder`, `build_recorded_locator`).
* **Removed by Design (Clinical Safety & Process Lifecycle)**: `auto_dismiss_popups` and `check_hung_app_and_recover` (`taskkill /F`) are permanently removed. Never auto-dismiss clinical warnings or blindly terminate target apps.

---

## 4. Browser Automation Architecture (`core/web_use/`)
* **Optional Air-Gap Dependency**: `playwright` (`playwright>=1.50.0,<2.0.0`, Apache-2.0) is declared strictly as an optional extra (`pip install -e ".[web]"`). All Playwright imports are lazy; OrdinFlow starts and runs normally without it, failing with an actionable `SkillActionError` only when executing a `WEB_*` action. Windows defaults to system-installed `msedge` with fallback to `chrome` (no forced Chromium download).
* **2-Layer Package (integrated into `ExportEngine`, no separate `SkillType`)**:
  * **Layer 0 (pure, zero Playwright/OS runtime imports)**: `models.py`, `security.py` (URL/host allowlist, loopback CDP guard, log URL redaction, upload file confinement, `draft_only` submit guard, user-isolated profile path resolution), `locators.py` (semantic `role`/`label`/`placeholder`/`text`/`test_id`/`css` + `nth` + nested `frame` chains).
  * **Layer 1 (Playwright orchestration)**: `session.py` (`WebUseSession` with `mode="persistent"` user-isolated profile default + per-profile lock and `mode="cdp"` loopback-only attach without closing user browser windows), `dispatcher.py` (8 `WEB_*` actions shared across `ExportEngine`, `FOR_EACH_DOCUMENT`, and `CALL_SKILL` via re-entrant lifecycle scope).
* **Security & Clinical Safety Invariants**:
  * **Strict Host & Redirect Confinement**: Only `https://` and loopback `http://` are allowed; `page.url` is re-validated against `allowed_hosts` after navigation and before every mutating or extracting action.
  * **Draft-Only Default (`draft_only=True`)**: `WEB_CLICK` inspects element and ancestor interactive controls against configurable forbidden submit terms before clicking, and `WEB_FILL` blocks `press_enter=True` while `draft_only` is active. Security blocks (`WebSecurityError`) are never suppressible via `on_error: CONTINUE`.
  * **Fail-Closed Dialogs & Uploads**: Browser dialogs (`alert`/`confirm`/`prompt`/`beforeunload`) are automatically dismissed (never auto-accepted). `WEB_UPLOAD_FILE` enforces `allowed_roots` (`allow_desktop=False`), rejects symlinks and sidecar metadata files (`.case.json`, `*.meta`), and `SkillManager.save_skill` recursively rejects traversal paths, non-loopback `cdp_url`, and `{placeholders}` in security-boundary fields.
  * **PII Redaction (§ 203 StGB)**: Logs strip URL userinfo/query/fragment; `WEB_FILL` values and `WEB_EXTRACT_TEXT` contents are never logged at `INFO` (`is_secret=True` masked at all log levels).

---

## 5. Security, Multi-User & Compliance Contracts

### 🔒 Windows Terminal Server / Citrix Threat Model & Bootstrap Nonce Protocol
* OrdinFlow target deployments include medical practices and legal offices on shared Windows Terminal Server / Citrix RDS hosts.
* On shared terminal servers, all concurrently logged-in users share `localhost` (`127.0.0.1`). Unauthenticated endpoints or fail-open token logic allow other local OS users to read patient files or inject skills.
* **Bootstrap Nonce & Session Cookie Handshake**: To prevent token leakage in HTML `<meta>` tags or DOM source, browser launches supply a single-use ephemeral nonce with a 60-second monotonic TTL (`GET /auth/bootstrap?nonce=...`). The server validates the nonce, exchanges it for an `HttpOnly; SameSite=Strict` `ordinflow_session` cookie, and redirects to `/`. Unauthenticated requests to `/` or `/api/*` (except `/api/health` and `/api/auth/bootstrap_nonce`) fail closed with `403 Forbidden`.
* **Multi-User Port Isolation & Per-User Runtime State**: OrdinFlow binds to an ephemeral port (`find_free_port()`, defaulting to 8080 with automatic fallback to free ports) to prevent cross-session port collision. Runtime state files are strictly partitioned per OS user (`%LOCALAPPDATA%/OrdinFlow/runtime_session_<user_hash>.json`), and stale process cleanup is strictly scoped to verified PIDs belonging to the current user.
* **Security Headers & Cache Privacy**: Production responses enforce strict security headers (CSP, `X-Frame-Options: SAMEORIGIN`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: strict-origin-when-cross-origin`). Medical documents, thumbnails, and preview endpoints enforce `Cache-Control: private, no-store` to prevent caching sensitive patient images on shared local disks.
* Every mutating endpoint and SSE event stream (`/api/events`) requires authentication via cookie or `X-OrdinFlow-Token`. Query parameter token authentication (`?token=...`) is strictly rejected with `403 Forbidden` to prevent session token leakage in browser history, proxy access logs, and process inspection. Test bypass headers (`X-OrdinFlow-Test-Bypass`) or `TESTING` mode security bypasses are strictly forbidden in production routes.

### 🌐 Server URL Loopback Restriction & Credential Masking
* `ConfigUpdateSchema` enforces `validate_local_server_url`: `server_url` can only be set to local loopback addresses (`127.0.0.1`, `localhost`, `::1`). Configuring external/remote endpoints is blocked to prevent accidental or malicious document exfiltration to unauthorized remote servers.
* `GET /api/config` masks `server_api_key` (`"********"`) to prevent exposure of sensitive credentials via browser inspection or status queries.

### 🛡️ Condition Evaluator AST Variable Isolation
* `core/skills/condition_evaluator.py` dynamically resolves extracted document variables (`{var}`).
* String substitution into Python expressions before AST parsing is strictly forbidden (AST injection vulnerability).
* The evaluator replaces placeholder patterns with synthetic AST identifiers (`__ordinflow_var_N`) and resolves their actual values via a custom AST `NodeVisitor` (`visit_Name`), guaranteeing that untrusted OCR/VLM text cannot break out of literals or alter expression semantics.

### 🛡️ Medical PII Logging Policy (§ 203 StGB, DSGVO / GDPR)
* Medical documentation requires strict minimization. `core/processor.py` and downstream routers must NEVER log raw extracted JSON payloads (patient names, dates of birth, diagnoses) at `INFO` level.
* Production logs at `INFO` or above are restricted to operational metadata (document IDs, classification labels, latency, destination folder). Raw extracted fields are only permissible in local developer `DEBUG` logs.

### 📜 PowerShell Skill Execution Contract
* `core/skills/script_runner.py` passes extracted document values to PowerShell.
* Document values (names, case IDs) originate from untrusted OCR/VLM output and must NEVER be interpolated into command strings via string formatting/replace or blocklist escaping.
* Values are injected strictly via `$env:ORDINFLOW_<KEY>` process environment variables (or `$ORDINFLOW_<KEY>` on POSIX), bounded at 8192 characters. Execution via `cmd.exe` / `.bat` is strictly prohibited due to variable expansion vulnerabilities. PowerShell scripts consume `$env:ORDINFLOW_*` directly.

### 🛡️ Allowed Roots Security Boundary in File Exports
* `export_case_to_gdt` and export actions enforce `is_within_allowed_roots(path)` to prevent rogue file writes across the filesystem.
* Allowed roots strictly comprise system temp (`tempfile.gettempdir()`), configured data roots (`watch_dir`, `target_base_dir`, absolute non-default `base_dir`), and optionally desktop (`allow_desktop=True`). The application installation root (`os.getcwd()`) is strictly excluded. Arbitrary paths fail closed with permission errors.

### 🌐 Iframe Auth & Cookie Confinement
* Endpoints like `/api/file/...` and `/api/preview/...` enforce strict token/cookie validation.
* In browser iframes and media previews, authentication relies strictly on the `HttpOnly; SameSite=Strict` `ordinflow_session` cookie automatically transmitted on same-origin requests. Query parameter tokens are omitted to protect browser history.
* Frontend helper `withAuthToken(url)` serves as a transparent pass-through helper returning `url` directly without leaking credentials in query strings.
* Backend authentication uses `secrets.compare_digest` with explicit `isinstance(token, str)` checking to prevent timing attacks and type confusion.

### 🗂️ Flask `<path:folder>` vs `<folder>` in Nested Case Routes
* Case directories can be organized into hierarchical subfolders (e.g. `2026/Dr_Mueller_Hans`).
* REST routes targeting cases (e.g. `/api/file/meta/cases/<path:folder>/<filename>`) must use Flask's `<path:folder>` converter rather than default `<folder>`, which breaks on `/` and causes silent 404s. Directory containment security is strictly enforced downstream via `_resolve_and_guard`.

---

## 6. Repository & Testing Conventions

### 🌐 German Domain & Terminology Exemption
* In OrdinFlow, German medical terms (Arztbriefe, Befunde, patient metadata) and runtime YAML configuration values in `settings/` (`"Privat"`, `"Kasse"`, `"Abgerechnet"`) are strictly exempt from English-only naming. Never translate domain concepts.

### 🧪 Test Isolation on Gitignored Local Skills
* `settings/skills/*.yaml` (except `*.example.yaml`) are gitignored practice configs. Automated tests in `tests/` must NEVER assert local disk skills; use in-memory fixtures or `temp_skills_dir`.

### 📄 0-Page Dummy PDF Trap in Test Fixtures
* `wait_until_unlocked` in `core/utils.py` checks `len(doc) > 0` and retries up to 6 times with 0.5s delay when `len(doc) == 0`. Dummy PDF test fixtures must always contain $\ge 1$ page (`MINIMAL_1PAGE_PDF_BYTES`) to avoid 2.5s CI delays per test.
