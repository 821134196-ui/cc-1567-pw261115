#!/usr/bin/env bash
# 零依赖：仅使用 Python 标准库（unittest）。
set -euo pipefail
cd "$(dirname "$0")"
export PYTHONPATH="$PWD${PYTHONPATH:+:$PYTHONPATH}"
python3 -m unittest discover -s tests -v
