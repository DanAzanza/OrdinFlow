# OrdinFlow Platform, Runtime & Hardware Knowledge Base

> **Rule**: Persistent memory strictly for **non-obvious runtime quirks, hardware/model constraints, operating system behaviors, and third-party protocol traps** that cannot be inferred from code, function signatures, or directory trees alone.

---

## 1. Hardware & VLM Constraints

### 🎯 Qwen Vision Model 28px Patch Alignment & Single-Image Grounding
* Vision transformers (Qwen2.5-VL / Qwen3-VL) use a $14\times14$ patch grid with $2\times2$ spatial pooling $\rightarrow$ unit size **$28\times28$ px**.
* Crops and bounding boxes in `core/computer_use/diff.py` and `vlm_grounding.py` are aligned to multiples of **28 px** with direct resize (no letterbox padding) capped at `max_dim=1120`.
* Grounding uses Qwen3-VL native `[0, 1000]` coordinates with flat GBNF-safe JSON schemas (no `anyOf`/nullable arrays, because `llama-cpp-python` rejects them) and sends **at most 1 image per VLM call** (a single 1120×1120 image consumes ~1600 vision tokens inside the 4096 `n_ctx` budget). Small elements (`< 12%` of width & height when downscaled below `0.85`) trigger a second 448×448 coarse-to-fine zoom call.
* Dirty-region diffing uses exact full-resolution grayscale **CRC32** fingerprints (avoiding lossy hash collisions on small text changes like `"OK"` → `"Fehler"`) and a 3×3 morphological `OPEN` *before* dilation to suppress blinking 2px text carets.

### ⚡ 4096 VRAM Budget on ~4GB APUs/GPUs
* Total prompt + vision token budget must stay $\le 4096$ to prevent `VK_ERROR_OUT_OF_DEVICE_MEMORY`.
* Vision scales in $+224\text{ px}$ steps. Layer offloading steps down `[-1, 20, 10, 5, 0]` to preserve $\approx 1\text{ GB}$ VRAM headroom for `mmproj`.

---

## 2. Windows OS, Win32 & Desktop Automation Quirks

### 🖥️ Windows Sandbox Subshell Isolation vs. Physical Desktop
* Subshells execute in an isolated window station (`exebox-...`), not the interactive user desktop (`WinSta0\Default`).
* Native OS GUI automation (`pynput`, `pyautogui`, `BitBlt`) in subshells targets the sandbox desktop and cannot touch the physical user screen. Use Chrome DevTools MCP for live browser inspection.

### 📐 Multi-Monitor Virtual Coordinate Space & DPI
* Secondary monitors left/above primary display have negative origins ($x_v < 0, y_v < 0$). Bounds require `SM_XVIRTUALSCREEN` (76) / `SM_YVIRTUALSCREEN` (77) offsets.
* Set Per-Monitor V2 DPI awareness (`-4`) before GDI `BitBlt` captures.

### 📋 Win64 Ctypes Pointer Truncation, 40-Byte `INPUT` Struct & Clipboard Yield Delay
* 64-bit Python defaults `ctypes` returns to 32-bit `c_int` (causes access violation `0xc0000005`). All memory handles must declare `restype = ctypes.c_void_p`.
* `SendInput`'s `INPUT` union struct MUST be **40 bytes** on 64-bit Windows (containing `_MOUSEINPUT`, `_KEYBDINPUT`, `_HARDWAREINPUT` with `_ULONG_PTR` `dwExtraInfo`), and negative wheel deltas must be masked `& 0xFFFFFFFF` as unsigned DWORDs.
* Pasting via `Ctrl+V` requires an **80ms yield delay** (`time.sleep(0.08)`) for target message pumps before restoring clipboard data; set `CanIncludeInClipboardHistory = 0` and `ExcludeClipboardContentFromMonitorProcessing = 0` to keep PII out of Windows Clipboard History (`Win+V`).

### 🪟 Win32 GDI 10,000 Handle Quota & 16/24bpp RDP Capture Safety
* Hard Windows quota: 10,000 GDI handles per process.
* Device Contexts and Bitmaps (`DeleteDC`, `ReleaseDC`, `DeleteObject`) must be deterministically released in `finally` blocks immediately after `BitBlt`. Leaks cause silent `ERROR_NO_MORE_USER_HANDLES`.
* Use **`GetDIBits` with a 32-bit top-down `BITMAPINFOHEADER`** (`biHeight = -h`, `biBitCount = 32`), never `GetBitmapBits`, which crashes/corrupts on 16bpp/24bpp RDP/Citrix sessions.

### 🪟 Windows COM `IUIAutomation` MTA Threading & 64-bit HWND
* UIA COM requires Multi-Threaded Apartment (`CoInitializeEx(0, 0x0)`).
* Window handles passed to COM methods must be explicitly wrapped in `ctypes.c_void_p(hwnd)`.

### 📂 Transient File Lock Resilience (.meta Sidecars & Renames)
* Windows Explorer, Defender, Google Drive, and OneDrive hold transient read/write locks (`PermissionError` [WinError 5 / 32]).
* File moves require exponential backoff retries. `.meta` updates must write to a unique temp file, flush, and atomically swap via `os.replace()`.

### 🪟 Windows 8.3 Short Path Trap (`RUNNER~1` vs. `runneradmin`)
* On Windows environments with usernames > 8 chars (e.g. GitHub Actions `runneradmin`), `tempfile.mkdtemp()` returns 8.3 short paths (`RUNNER~1`), whereas `Path(...).resolve()` expands to canonical long paths (`runneradmin`).
* Raw string comparisons (`p in set` or `p in list`) fail across short/long paths. Test fixtures must normalize tempdirs with `Path(tempfile.mkdtemp(...)).resolve()`, and path membership checks should resolve via `Path(p).resolve()`.

### 🛡️ Win32 RPA Focus Guard, Modal Hierarchies & Lock Screens
* **Modal Child Hierarchy (`GA_ROOTOWNER`)**: Strict window title matching fails when target apps open modal file dialogs ("Speichern unter..."). The focus guard must inspect `GetAncestor(hwnd, GA_ROOTOWNER)` and match the target PID (`GetWindowThreadProcessId`) to permit legitimate modal child dialogs while blocking focus theft by unrelated foreground apps.
* **Detached Desktop / Lock Screen**: When Windows is locked (`LockApp.exe`, `LogonUI.exe`) or screen saver is active, `GetForegroundWindow()` returns 0 or the lock screen handle. Keystroke simulation must fail-closed immediately to avoid typing sensitive data into login screens or failing silently.
* **PII Clipboard Sanitization**: Pasting patient metadata via clipboard requires explicitly clearing the Win32 clipboard (`EmptyClipboard()`) in `finally` blocks to prevent sensitive patient data from leaking into Windows Clipboard History (`Win+V`).

### 🌐 WSGI Socket Binding Before Browser Launch Race
* On multi-user Terminal Server / RDS environments, spawning the browser (`webbrowser.open()`) before the WSGI server (`make_server(...)`) successfully binds the socket creates a severe security race: if port binding fails (e.g. port collision or permission denied), the browser opens anyway and connects to the existing instance of another user on that port, displaying their session.
* Always construct and bind the WSGI server (`server = make_server(host, port, app)`) first; only launch the browser and the serving thread after the socket handle is demonstrably acquired.

---

## 3. Medical PVS & RPA Integration Quirks

### 🏥 German PVS GDT 2.1 Parser Quirks & Watcher Races
* **Strict 3-Digit Byte Length Prefix (`LLL`)**: Standard GDT 2.1 lines follow `LLLFFFFDDDD...\r\n`. `LLL` is a 3-digit ASCII length (`len(data_bytes) + 9`), bounded at 999 bytes max. In CP437/ISO-8859-1 byte count equals char count, but byte measurements must always occur *after* encoding to prevent buffer overflows in legacy PVS.
* **Deterministic Tag 8100 (5-Digit File Length)**: Tag 8100 (total file length in bytes) is formatted as fixed 14 bytes (`0148100%05d\r\n`).
* **Satzart 6310 (Untersuchungsdaten übermitteln)**: OrdinFlow exports findings to PVS using Satzart 6310. Tag 8315 is Receiver (PVS), Tag 8316 is Sender (ORDINFLOW, max 8 chars), Tag 9206 is Character Set (2 = CP437, 3 = ISO-8859-1).
* **Fail-Fast Integrity**: Tag 3000 (Patienten-ID) is strictly required; missing patient IDs fail fast with `ValueError` rather than guessing generic IDs. Tag 3103 (Geburtsdatum) must be omitted if unparseable or absent—never synthesize current date into patient master data.
* **70-Character Line Limit**: Legacy DOS/Windows PVS parsers (Medistar, TurboMed, Albis) truncate or crash if Tag 6220 (Befund) exceeds 70 characters. Free text must be word-wrapped into consecutive 6220 tags.
* **Directory Watcher Ingestion Race**: PVS directory watchers scan folders continuously and ingest incomplete files if written directly. Exports must write to `.gdt.tmp`, call `os.fsync()`, and atomically swap via `os.replace()`. Optional semaphore trigger files (`.sem` / `.ok`) must be written strictly *after* the `.gdt` rename.

### 🔒 CodeQL & Security Scanning Traps in Medical Desktop Contexts
* **GDT Plaintext Cleartext Storage (CWE-312 / CWE-359)**: CodeQL's `py/clear-text-storage-sensitive-data` flags `f.write(payload)` in `gdt_engine.py` because patient metadata (`pat_id`, `birth_date`) is written unencrypted. This is a systemic *false positive*: The German GDT standard (QMS Satzart 6310) strictly mandates unencrypted CP437 encoding for PVS file interfaces.
* **In-App File Picker vs. Path Injection (CWE-022)**: CodeQL's `py/path-injection` flags `/api/system/fs_list` on `os.scandir(target_dir)`. In local desktop applications, this is an authenticated, intended directory browser for configuring local application paths (Inbox/Cases/Models).
* **Dependabot Semver-Capping Trap**: Dependabot cannot automatically apply security updates and reports *"Dependabot cannot update to the required version"* if a rigid upper bound (e.g. `<13.0.0`) in `pyproject.toml` excludes the patched release. The upper bound in `pyproject.toml` must be manually raised to the next major version.

