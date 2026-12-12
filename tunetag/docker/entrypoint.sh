#!/bin/sh
# 启动前处理数据库迁移，然后 exec 主进程（保证信号能正确传递）。
#
# 两种启动场景：
#   1. 全新 /data：main.py 的 lifespan 会用 create_all 建表，但不会写
#      alembic_version。这里先跑 upgrade，让 Alembic 真正建库并记录版本。
#   2. 已有 /data（从旧版本升级）：正常 upgrade head 增量迁移。
#   3. 已有库但没有 alembic_version（早期版本用 create_all 建的）：
#      upgrade 会撞"表已存在"，此时 stamp head 打基线再退出迁移。
set -e

echo "[tunetag] 检查数据库迁移…"

DB_FILE="${TUNETAG_DATA_DIR:-/data}/tunetag.db"

if [ -f "$DB_FILE" ]; then
    # 表在、版本表不在 → 老库，打基线
    if ! python -c "
import sqlite3, sys
c = sqlite3.connect('$DB_FILE')
try:
    c.execute('SELECT version_num FROM alembic_version LIMIT 1').fetchone()
except sqlite3.OperationalError:
    sys.exit(1)
finally:
    c.close()
" 2>/dev/null; then
        echo "[tunetag] 未发现迁移版本表，按现有结构打基线 (stamp head)"
        alembic stamp head
    fi
fi

alembic upgrade head
echo "[tunetag] 迁移完成，启动服务…"

exec "$@"
