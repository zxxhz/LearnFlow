#!/bin/sh
# LearnFlow Server/Web 按发布清单部署脚本包装（POSIX shell）
# 用法：sh scripts/deploy.sh update --manifest updates/version.json
# 详细参数见 scripts/deploy_components.py --help 与 docs/LearnFlow-Web批次6-独立发布更新与回滚.md
set -eu
SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec python3 "$SCRIPT_DIR/deploy_components.py" "$@"
