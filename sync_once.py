"""Console run without the tray: one sync pass, or a dry run that only shows the plan.

    python sync_once.py --dry-run   # what would be downloaded, nothing is written
    python sync_once.py             # one real sync pass
"""

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from camsync.config import load_config, setup_logging  # noqa: E402
from camsync.engine import SyncEngine  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="only show what would be downloaded")
    args = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")

    setup_logging(console=not args.dry_run)
    cfg = load_config()
    print(f"{cfg.remote_path}  ->  {cfg.local_path}  (layout: {cfg.layout})")
    res = SyncEngine(cfg).run(progress=lambda s: print("\r  " + s[:90].ljust(90), end="", flush=True),
                              dry_run=args.dry_run)
    print()
    print(f"Файлов на Диске:            {res.remote_total}")
    print(f"Уже синхронизированы:       {res.already_synced}")
    print(f"Найдены на ПК (дубликаты):  {res.matched_local}")
    print(f"{'Будет перенесено по годам:' if args.dry_run else 'Перенесено по годам:':<28}{res.moved}")
    if args.dry_run:
        print(f"Будет скачано:              {len(res.pending)} файлов, {res.pending_bytes / 2**30:.2f} ГБ")
        for it in res.pending[:10]:
            print(f"   {it['name']}  {it.get('size', 0) / 2**20:.1f} МБ")
        if len(res.pending) > 10:
            print(f"   … и ещё {len(res.pending) - 10}")
    else:
        print(f"Скачано:                    {res.downloaded} ({res.bytes_downloaded / 2**20:.1f} МБ)")
        print(f"Ошибок:                     {res.failed}")
    return 1 if res.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
