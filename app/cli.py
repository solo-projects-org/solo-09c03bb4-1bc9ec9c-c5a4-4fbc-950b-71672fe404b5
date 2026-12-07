"""命令行入口：``python -m app.cli bootstrap`` 初始化库并播种样例。"""

from __future__ import annotations

import sys

from . import db
from .services import bootstrap_seed, ensure_demo_batches


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    cmd = args[0] if args else "bootstrap"
    if cmd == "bootstrap":
        db.init_schema()
        active = bootstrap_seed()
        if active is None:
            print("bootstrap: 完成（无生效批次？）")
        else:
            print(f"bootstrap: 生效批次 {active['batch_no']} "
                  f"({active['n_recipes']} 套配方, {active['n_materials']} 种材料, "
                  f"{active['n_references']} 条参考) @ {db.DB_PATH}")
        try:
            ensured = ensure_demo_batches()
            for s in ensured:
                print(f"bootstrap: 已归档旧批核对演示 {s['batch_no']}（不切换生效批次）")
        except Exception as exc:  # 演示数据失败不影响主样例启动
            print(f"bootstrap: 旧批演示数据归档跳过：{exc}", file=sys.stderr)
        return 0
    if cmd == "list":
        for b in db.list_batches():
            flag = "*" if b["is_active"] else " "
            print(f"{flag} {b['batch_no']}  {b['created_at']}  "
                  f"recipes={b['n_recipes']} refs={b['n_references']}  {b['name']}")
        return 0
    print(f"未知命令：{cmd}（支持 bootstrap / list）", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
