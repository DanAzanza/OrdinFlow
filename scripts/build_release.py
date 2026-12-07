"""
OrdinFlow Release Packaging Script.

Packages a clean, self-contained, sanitized release archive (ZIP) and SHA256 checksums
for GitHub Releases and on-premise deployments.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import yaml

# Root directory of the repository
ROOT_DIR = Path(__file__).resolve().parent.parent


def get_pyproject_version() -> str:
    """Reads the current project version from pyproject.toml."""
    pyproject_path = ROOT_DIR / "pyproject.toml"
    if not pyproject_path.is_file():
        raise FileNotFoundError(f"pyproject.toml not found at {pyproject_path}")

    content = pyproject_path.read_text(encoding="utf-8")
    match = re.search(r'version\s*=\s*["\']([^"\']+)["\']', content)
    if not match:
        raise ValueError("Could not parse version from pyproject.toml")
    return match.group(1).strip()


def sanitize_config_yaml(src_path: Path) -> bytes:
    """Cleanses config.yaml by clearing developer-specific watch and target directories."""
    if not src_path.is_file():
        return b""

    with open(src_path, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}

    # Ensure empty string defaults so AppConfig.setup_paths() creates ./Inbox and ./Cases locally
    data["watch_dir"] = ""
    data["target_base_dir"] = ""

    cleaned_str = yaml.dump(data, default_flow_style=False, sort_keys=False, allow_unicode=True)
    return cleaned_str.encode("utf-8")


def normalize_crlf(content: bytes) -> bytes:
    """Normalizes line endings to Windows CRLF (\r\n) for batch scripts."""
    # Replace \r\n with \n first, then \n with \r\n
    text = content.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    return text.replace(b"\n", b"\r\n")


def is_excluded_path(rel_path: str) -> bool:
    """Determines whether a relative path inside the repo should be excluded from release."""
    posix_path = rel_path.replace("\\", "/")
    parts = posix_path.split("/")

    # Excluded directories anywhere in tree
    denied_dir_names = {
        ".git",
        ".github",
        ".pytest_cache",
        ".ruff_cache",
        "__pycache__",
        "venv",
        ".venv",
        "scratch",
        "tests",
        ".vscode",
        ".idea",
        "htmlcov",
        "build",
        "node_modules",
        "frontend",
        ".vite",
        "coverage",
    }
    if any(p in denied_dir_names for p in parts[:-1]):
        return True
    if parts[0] == "dist" or posix_path.startswith("frontend/dist/"):
        return True

    # Excluded filenames and patterns
    filename = parts[-1].lower()
    if filename.startswith(".git") or filename.startswith(".coverage"):
        return True

    # Deny log files, temporary, debug, and frontend source map files
    if filename.endswith((".log", ".tmp", ".flag", ".bak", ".map")):
        return True

    # Deny compiled bytecode
    if filename.endswith(".pyc") or filename.endswith(".pyo") or filename.endswith(".pyd"):
        return True

    # Deny active queue state or developer cursor/IDE rules
    if filename in {"queue_state.json", ".cursorrules", "crash.log", "main.log"}:
        return True

    # Deny binary model weights in models/ directory (must be downloaded via download_models.py)
    if "models/" in posix_path:
        if filename.endswith((".gguf", ".bin", ".pt", ".safetensors", ".part")):
            return True

    return False


def _assert_frontend_bundle_present(root_dir: Path) -> None:
    """Fails fast if the pre-built air-gapped React SPA assets are missing."""
    required = [
        root_dir / "templates" / "index.html",
        root_dir / "static" / "app" / "assets" / "ordinflow.js",
        root_dir / "static" / "app" / "assets" / "ordinflow.css",
    ]
    missing = [str(p.relative_to(root_dir).as_posix()) for p in required if not p.is_file()]
    if missing:
        raise FileNotFoundError(
            f"Pre-built frontend assets missing ({', '.join(missing)}). "
            "Run 'python scripts/build_frontend.py --build' (or 'cd frontend && npm ci && npm run build') first."
        )


def build_release_archive(
    version: str,
    output_dir: Path,
    root_dir: Path = ROOT_DIR,
    allow_version_mismatch: bool = False,
) -> tuple[Path, Path]:
    """Builds the release zip archive and companion SHA256 checksum file."""
    # 1. Version validation
    normalized_version = version.lstrip("v")
    toml_version = get_pyproject_version()

    def versions_match(v1: str, v2: str) -> bool:
        if v1 == v2:
            return True
        p1 = [int(x) for x in v1.split(".") if x.isdigit()]
        p2 = [int(x) for x in v2.split(".") if x.isdigit()]
        while len(p1) < 3:
            p1.append(0)
        while len(p2) < 3:
            p2.append(0)
        return p1 == p2

    if not versions_match(normalized_version, toml_version) and not allow_version_mismatch:
        raise ValueError(
            f"Version mismatch: Specified version is '{version}' (normalized '{normalized_version}') "
            f"but pyproject.toml defines version '{toml_version}'. "
            f"Please update pyproject.toml or use the correct version tag."
        )

    _assert_frontend_bundle_present(root_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    zip_filename = f"OrdinFlow-v{normalized_version}.zip"
    zip_path = output_dir / zip_filename
    checksum_filename = f"OrdinFlow-v{normalized_version}-checksums.sha256"
    checksum_path = output_dir / checksum_filename

    bundle_prefix = f"OrdinFlow-v{normalized_version}"
    print(f"[*] Packaging release bundle: {zip_filename}")
    print(f"[*] Root bundle directory: {bundle_prefix}/")

    # 2. Collect files to include
    files_to_pack: list[tuple[Path, str]] = []

    # Mandatory root files
    root_files = [
        "main.py",
        "dashboard.py",
        "Install_OrdinFlow.bat",
        "Start_OrdinFlow.bat",
        "requirements.txt",
        "pyproject.toml",
        "LICENSE",
        "README.md",
        "THIRD_PARTY_LICENSES.md",
        "CODE_OF_CONDUCT.md",
        "CONTRIBUTING.md",
        "SECURITY.md",
    ]
    for rf in root_files:
        p = root_dir / rf
        if p.is_file():
            files_to_pack.append((p, f"{bundle_prefix}/{rf}"))

    # Directories to pack recursively
    include_dirs = [
        "core",
        "routes",
        "scripts",
        "sample_data",
        "settings",
        "static",
        "templates",
        "docs",
        "licenses",
    ]
    for d in include_dirs:
        dir_path = root_dir / d
        if not dir_path.is_dir():
            continue
        for child in dir_path.rglob("*"):
            if not child.is_file():
                continue
            rel_to_root = child.relative_to(root_dir).as_posix()
            if is_excluded_path(rel_to_root):
                continue
            arc_name = f"{bundle_prefix}/{rel_to_root}"
            files_to_pack.append((child, arc_name))

    # Add placeholder and guide for models directory
    models_readme = (
        "OrdinFlow Models Directory\n"
        "=========================\n\n"
        "Quantized Vision-LLM models are not bundled directly inside the release zip.\n"
        "Run 'Install_OrdinFlow.bat' (Windows) or 'python scripts/download_models.py' (Linux/macOS)\n"
        "to automatically download and verify the official models from HuggingFace.\n"
    ).encode("utf-8")

    # 3. Write ZIP archive
    if zip_path.exists():
        zip_path.unlink()

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        # Write models/.gitkeep and models/README.txt
        zf.writestr(f"{bundle_prefix}/models/.gitkeep", b"")
        zf.writestr(f"{bundle_prefix}/models/README.txt", models_readme)

        # Write collected files
        for src_path, arc_name in files_to_pack:
            rel_path = src_path.relative_to(root_dir).as_posix()

            # Special handling: Sanitize settings/config.yaml
            if rel_path == "settings/config.yaml":
                cleansed_bytes = sanitize_config_yaml(src_path)
                zf.writestr(arc_name, cleansed_bytes)
                continue

            # Special handling: Enforce CRLF on .bat files
            if src_path.suffix.lower() == ".bat":
                raw_bytes = src_path.read_bytes()
                crlf_bytes = normalize_crlf(raw_bytes)
                zf.writestr(arc_name, crlf_bytes)
                continue

            # Default: stream file into zip
            zf.write(src_path, arcname=arc_name)

    # 4. Generate SHA256 Checksum
    hasher = hashlib.sha256()
    with open(zip_path, "rb") as f:
        while chunk := f.read(65536):
            hasher.update(chunk)
    sha256_hex = hasher.hexdigest()

    checksum_line = f"{sha256_hex}  {zip_filename}\n"
    checksum_path.write_text(checksum_line, encoding="utf-8")

    size_mb = zip_path.stat().st_size / (1024 * 1024)
    print(f"[OK] Release archive created: {zip_path} ({size_mb:.2f} MB)")
    print(f"[OK] Checksum created: {checksum_path} (SHA256: {sha256_hex})")

    return zip_path, checksum_path


def find_iscc_compiler() -> Path | None:
    """Discovers Inno Setup 6 compiler (iscc.exe) via PATH or standard Windows directories."""
    # 1. PATH lookup
    iscc_path = shutil.which("iscc")
    if iscc_path:
        return Path(iscc_path)

    # 2. Standard Windows installation directories
    system_drive = os.environ.get("SystemDrive", "C:")
    program_files_x86 = os.environ.get("ProgramFiles(x86)", f"{system_drive}\\Program Files (x86)")
    program_files = os.environ.get("ProgramFiles", f"{system_drive}\\Program Files")
    local_app_data = os.environ.get("LOCALAPPDATA", "")

    candidates = [
        Path(program_files_x86) / "Inno Setup 6" / "ISCC.exe",
        Path(program_files) / "Inno Setup 6" / "ISCC.exe",
    ]
    if local_app_data:
        candidates.append(Path(local_app_data) / "Programs" / "Inno Setup 6" / "ISCC.exe")

    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def build_inno_installer(
    version: str,
    output_dir: Path,
    root_dir: Path = ROOT_DIR,
    allow_version_mismatch: bool = False,
) -> tuple[Path, Path]:
    """Builds Inno Setup installer executable and companion SHA256 checksum file."""
    normalized_version = version.lstrip("v")
    toml_version = get_pyproject_version()

    def versions_match(v1: str, v2: str) -> bool:
        if v1 == v2:
            return True
        p1 = [int(x) for x in v1.split(".") if x.isdigit()]
        p2 = [int(x) for x in v2.split(".") if x.isdigit()]
        while len(p1) < 3:
            p1.append(0)
        while len(p2) < 3:
            p2.append(0)
        return p1 == p2

    if not versions_match(normalized_version, toml_version) and not allow_version_mismatch:
        raise ValueError(
            f"Version mismatch: Specified version is '{version}' (normalized '{normalized_version}') "
            f"but pyproject.toml defines version '{toml_version}'. "
            f"Please update pyproject.toml or use the correct version tag."
        )

    iscc = find_iscc_compiler()
    if not iscc:
        raise FileNotFoundError(
            "Inno Setup 6 compiler (iscc.exe) was not found on PATH or in standard program directories. "
            "Please install Inno Setup 6 from https://jrsoftware.org/isdl.php or via 'winget install JRSoftware.InnoSetup'."
        )

    iss_file = root_dir / "installer" / "ordinflow.iss"
    if not iss_file.is_file():
        raise FileNotFoundError(f"Inno Setup script not found at {iss_file}")

    _assert_frontend_bundle_present(root_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    exe_filename = f"OrdinFlow-Setup-v{normalized_version}.exe"
    exe_path = output_dir / exe_filename
    checksum_filename = f"OrdinFlow-Setup-v{normalized_version}-checksums.sha256"
    checksum_path = output_dir / checksum_filename

    print(f"[*] Compiling Inno Setup installer with {iscc}...")
    print(f"[*] Target executable: {exe_path}")

    cmd = [
        str(iscc),
        f"/DMyAppVersion={normalized_version}",
        f"/O{output_dir}",
        f"/FOrdinFlow-Setup-v{normalized_version}",
        str(iss_file),
    ]

    res = subprocess.run(cmd, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"Inno Setup compiler exited with return code {res.returncode}")

    if not exe_path.is_file():
        raise FileNotFoundError(f"Expected installer executable was not created: {exe_path}")

    # Generate SHA256 Checksum
    hasher = hashlib.sha256()
    with open(exe_path, "rb") as f:
        while chunk := f.read(65536):
            hasher.update(chunk)
    sha256_hex = hasher.hexdigest()

    checksum_line = f"{sha256_hex}  {exe_filename}\n"
    checksum_path.write_text(checksum_line, encoding="utf-8")

    size_mb = exe_path.stat().st_size / (1024 * 1024)
    print(f"[OK] Inno Setup installer created: {exe_path} ({size_mb:.2f} MB)")
    print(f"[OK] Checksum created: {checksum_path} (SHA256: {sha256_hex})")

    return exe_path, checksum_path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build OrdinFlow Release Package (Installer & Archive)")
    parser.add_argument(
        "--version",
        default="",
        help="Release version tag (e.g. 'v1.0.0' or '1.0.0'). Defaults to version in pyproject.toml.",
    )
    parser.add_argument(
        "--output-dir",
        default="dist",
        help="Output directory for the generated release packages and checksum files.",
    )
    parser.add_argument(
        "--installer",
        action="store_true",
        help="Explicitly build the Windows Inno Setup installer executable.",
    )
    parser.add_argument(
        "--zip",
        action="store_true",
        help="Explicitly build the ZIP release archive.",
    )
    parser.add_argument(
        "--allow-version-mismatch",
        action="store_true",
        help="Allow building even if version does not match pyproject.toml (for dev testing).",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    version = args.version or get_pyproject_version()
    output_dir = Path(args.output_dir).resolve()

    try:
        build_inst = args.installer
        build_zip = args.zip

        # If neither explicitly requested, prefer installer if ISCC is found, otherwise fallback to ZIP
        if not build_inst and not build_zip:
            if find_iscc_compiler():
                build_inst = True
            else:
                build_zip = True

        if build_inst:
            build_inno_installer(
                version=version,
                output_dir=output_dir,
                allow_version_mismatch=args.allow_version_mismatch,
            )

        if build_zip:
            build_release_archive(
                version=version,
                output_dir=output_dir,
                allow_version_mismatch=args.allow_version_mismatch,
            )
        return 0
    except Exception as e:
        print(f"\n[ERROR] Failed to build release: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
