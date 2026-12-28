#!/usr/bin/env bash
# Đóng gói sẵn các thư viện Python pure/wheel cho container không mạng ở Vòng 2.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT_DIR="${1:-${ROOT_DIR}/src/vendor_lib}"
PYTHON_BIN="${PYTHON_BIN:-python3}"

rm -rf "${OUT_DIR}"
mkdir -p "${OUT_DIR}"

"${PYTHON_BIN}" -m pip install \
  --target "${OUT_DIR}" \
  --upgrade \
  --only-binary=:all: \
  --no-compile \
  --disable-pip-version-check \
  openpyxl requests beautifulsoup4 pypdf

PYTHONPATH="${OUT_DIR}" "${PYTHON_BIN}" -BS -c "import openpyxl, requests, bs4, pypdf; print('vendor_lib OK:', '${OUT_DIR}')"
