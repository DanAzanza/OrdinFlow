# Third-Party Licenses – OrdinFlow

**Last Updated:** December 2026  
**Project Author / Rights Holder:** Daniel Azanza Hartmann  

---

## Overview of Used Open-Source Components

### Backend & AI Pipeline (Python / Native)

| Component | Version | License | Type / Purpose |
|-----------|---------|---------|----------------|
| Flask | Latest available (via requirements.txt) | BSD 3-Clause | Web Dashboard Framework |
| PyMuPDF (fitz) | Latest available (via requirements.txt) | GNU AGPL v3.0 | PDF Processing & Rendering |
| RapidOCR (rapidocr-onnxruntime) | Latest available (via requirements.txt) | Apache License 2.0 | Zero-Setup Local OCR |
| ONNX Runtime | Dependency of RapidOCR | MIT License | Inference Engine for OCR |
| Pillow (PIL) | Latest available (via requirements.txt) | HPND | Image Processing & Manipulation |
| llama-cpp-python | Latest available (via requirements.txt) | MIT License | Local Vision-LLM Inference (GGUF) |
| Qwen3-VL-4B | GGUF Quantization Q4_K_XL | Tongyi Qianwen / Apache 2.0 | Local Multimodal Vision Model |
| PyYAML | Latest available (via requirements.txt) | MIT License | YAML Configuration Parsing |
| opencv-python | Latest available (via requirements.txt) | Apache License 2.0 | Computer Vision & Preprocessing |
| numpy | Latest available (via requirements.txt) | BSD 3-Clause | Numerical Array Computing |
| pytest & pytest-mock | Latest available (via requirements.txt) | MIT License | Testing Framework & Mocking |

### Frontend UI Dependencies (Pre-built Air-Gapped Bundle in `static/app/assets/`)

| Component | Version (via `frontend/package-lock.json`) | License | Type / Purpose |
|-----------|--------------------------------------------|---------|----------------|
| React & React DOM | `19.x` | MIT License | UI Component Runtime |
| Radix UI Primitives (`@radix-ui/react-*`) | `1.x` / `2.x` | MIT License | Accessible Headless UI Primitives |
| Lucide Icons (`lucide-react`) | `0.511.x` | ISC License | Vector Iconography |
| Tailwind CSS (`tailwindcss`, `@tailwindcss/vite`) | `4.x` | MIT License | Utility-First Styling (Compiled CSS) |
| cmdk | `1.1.x` | MIT License | `Ctrl+K` Command Palette |
| Sonner | `2.0.x` | MIT License | Non-Blocking Toast Notifications |
| clsx & tailwind-merge | `2.1.x` / `3.7.x` | MIT License | Conditional Class Merging |
| class-variance-authority | `0.7.x` | Apache License 2.0 | Component Variant Styling |
| Floating UI & `react-remove-scroll` | Transitive runtime | MIT License | Popover Positioning & Scroll Locking |
| tslib | Transitive runtime | 0BSD | TypeScript Runtime Helpers |

---

## License Terms by Component

### 1. Flask – BSD 3-Clause License

**Purpose:** Web dashboard interface for OrdinFlow.  
**Summary:** Free to use, modify, and distribute. Requires copyright notice and license text retention.

The full license text is available in `licenses/FLASK_LICENSE.txt`.

### 2. PyMuPDF (fitz) – GNU Affero General Public License v3.0 (AGPL-3.0)

**Purpose:** Extraction and conversion of PDF pages to image tensors.  
**Summary:** AGPL v3.0 Open-Source License. Because OrdinFlow itself is open-sourced under the GNU AGPL v3.0 on GitHub, all copyleft requirements of PyMuPDF are fully satisfied.

The full license text is available in `licenses/GPL-AGPL-3.0.txt` and the root `LICENSE` file.

### 3. RapidOCR (rapidocr-onnxruntime) & ONNX Runtime – Apache License 2.0 / MIT License

**Purpose:** Zero-setup embedded OCR processing directly in Python without external binaries.  
**Summary:** Free to use, modify, and distribute.

The full license texts are available in `licenses/APACHE-2.0.txt` and `licenses/MIT_LICENSE.txt`.

### 4. Pillow – HPND License (Historic Permission Notice and Disclaimer)

**Purpose:** Image loading and color channel manipulation.  
**Summary:** Free to use without restrictions. Attribution recommended.

The full license text is available in `licenses/HPND.txt`.

### 5. llama-cpp-python – MIT License

**Purpose:** Local execution of Vision GGUF models (including Qwen3-VL) as a native Python binding.  
**Summary:** Permissive license. Free to use, modify, and distribute with attribution.

The full license text is available in `licenses/MIT_LICENSE.txt`.

### 6. Qwen3-VL-4B-Instruct – Tongyi Qianwen License & Apache 2.0

**Purpose:** Local multimodal AI model for document classification and schema extraction.  
**Summary:** Permitted for open-source research and application usage. Output data must not be used to train competing commercial base models.

The full license text is available in `licenses/TONGYI_QIANWEN_LICENSE.txt`.

### 7. PyYAML – MIT License

**Purpose:** Parsing configuration files (`config.yaml`).  
**Summary:** Permissive license. Free to use and modify.

The full license text is available in `licenses/MIT_PYYAML.txt` / `licenses/MIT_LICENSE.txt`.

### 8. opencv-python – Apache License 2.0

**Purpose:** Computer vision operations (image enhancement, cropping, edge detection).  
**Summary:** Permissive license. Free to use with attribution.

The full license text is available in `licenses/APACHE-2.0.txt`.

### 9. numpy – BSD 3-Clause License

**Purpose:** Numerical computation and array manipulations.  
**Summary:** Permissive license. Requires attribution notice.

The full license text is available in `licenses/BSD-3NUMPY.txt`.

### 10. pytest & pytest-mock – MIT License

**Purpose:** Automated test runner and mock library for development and CI.  
**Summary:** Permissive license. Free to use and distribute.

The full license text is available in `licenses/MIT_PYTEST.txt`.

### 11. Frontend UI Dependencies (Pre-built Air-Gapped Bundle) – MIT / Apache 2.0 / ISC / 0BSD

All browser dependencies are pre-compiled and bundled locally into `static/app/assets/` with zero runtime Node.js requirement or external CDN calls:

* **React & React DOM** (`react`, `react-dom`) – MIT License
* **Tailwind CSS** (`tailwindcss`, `@tailwindcss/vite`) – MIT License
* **Radix UI Primitives** (`@radix-ui/react-checkbox`, `@radix-ui/react-collapsible`, `@radix-ui/react-dialog`, `@radix-ui/react-popover`, `@radix-ui/react-scroll-area`, `@radix-ui/react-select`, `@radix-ui/react-separator`, `@radix-ui/react-slot`, `@radix-ui/react-switch`, `@radix-ui/react-tabs`, `@radix-ui/react-tooltip`) – MIT License
* **Lucide Icons** (`lucide-react`) – ISC License (`licenses/ISC_LICENSE.txt`)
* **cmdk**, **Sonner**, **clsx**, **tailwind-merge** – MIT License
* **class-variance-authority** – Apache License 2.0 (`licenses/APACHE-2.0.txt`)
* **Transitive Runtime Packages** (`@floating-ui/*`, `react-remove-scroll`, `aria-hidden`, `get-nonce`, `tslib`) – MIT / 0BSD
* **Vitest, Testing Library, TypeScript, Vite** (dev/CI build tooling only; excluded from runtime release bundles) – MIT / Apache 2.0

Complete copyright notices and full license texts for every bundled npm package are generated deterministically during the frontend build in `licenses/FRONTEND_THIRD_PARTY_NOTICES.txt` (alongside `licenses/MIT_LICENSE.txt`, `licenses/APACHE-2.0.txt`, and `licenses/ISC_LICENSE.txt`).

---

## Compliance Statement for GitHub Open-Source Release

All third-party dependencies are properly acknowledged, documented, and distributed under their respective open-source licenses. OrdinFlow is licensed under the **GNU AGPL v3.0**, ensuring full compatibility across the entire dependency graph.
