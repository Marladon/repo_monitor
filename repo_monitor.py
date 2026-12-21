"""
repo_monitor.py — консольная проверка слияния dev-веток (задача #143209).

Запуск:
    python repo_monitor.py            обычная проверка
    python repo_monitor.py --dry-run  ничего не сохранять (last_check, отчёт, state)
    python repo_monitor.py --workers 4

Логика — в monitor_core.py. Отчёт сохраняется в reports/ГГГГ-ММ-ДД.txt.
"""

import argparse
import sys

import monitor_core as core


def main():
    ap = argparse.ArgumentParser(description="Проверка слияния dev-веток")
    ap.add_argument("--dry-run", action="store_true",
                    help="ничего не сохранять (last_check.txt, reports/)")
    ap.add_argument("--workers", type=int, default=core.WORKERS,
                    help="число параллельных запросов (по умолчанию %d)" % core.WORKERS)
    args = ap.parse_args()
    core.WORKERS = max(1, args.workers)

    def progress(msg):
        if msg.startswith("  ["):
            sys.stdout.write("\r" + msg[:78].ljust(78))
            sys.stdout.flush()
        else:
            sys.stdout.write("\r" + " " * 78 + "\r" + msg + "\n")
            sys.stdout.flush()

    result = core.run_check(progress=progress, dry_run=args.dry_run)
    sys.stdout.write("\r" + " " * 78 + "\r")
    print(result["text"])
    if result.get("report_path"):
        print("Отчёт: %s" % result["report_path"])


if __name__ == "__main__":
    main()
