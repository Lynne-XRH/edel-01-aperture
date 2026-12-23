#!/bin/zsh
set -eu
cd -- "${0:A:h}"
if [[ ! -x .venv/bin/python ]]; then
  print "请先按 README_zh.md 安装本地环境。"
  read "?按回车退出 "
  exit 1
fi
export PYTHONPATH="$PWD/src"
exec .venv/bin/python -m regulator.lab "$@"
