"""
t-branches_check.py — t-ветки во всех репозиториях из таблицы.

Если задан REDMINE_API_KEY (в .env или в окружении), для каждой t-ветки
проверяется статус задачи в Redmine: ветки по закрытым задачам — кандидаты
на слияние или удаление (по wiki t-ветки сливаются по завершении задачи).
"""

import re
import sys

import monitor_core as core

REDMINE_URL = "https://ximc.ru"


def redmine_headers(key):
    return {"X-Redmine-API-Key": key}


def load_closed_statuses(key):
    data = core.api_json(REDMINE_URL + "/issue_statuses.json", redmine_headers(key))
    return set(s["id"] for s in data["issue_statuses"] if s.get("is_closed"))


def fetch_issue(issue_id, key):
    try:
        data = core.api_json("%s/issues/%s.json" % (REDMINE_URL, issue_id), redmine_headers(key))
        return data["issue"]
    except core.ApiError as e:
        if e.code in (403, 404):
            return None
        raise


def main():
    def progress(done, total, repo):
        sys.stdout.write("\r" + ("  [%d/%d] %s" % (done, total, repo.name))[:78].ljust(78))
        sys.stdout.flush()

    print("Загружаю таблицу...")
    repos, _ = core.load_sheet_repos()
    results = core.parallel_map(lambda r: r.branches(), repos, progress)
    sys.stdout.write("\r" + " " * 78 + "\r")

    found, errors = [], []
    for repo, res in zip(repos, results):
        if isinstance(res, Exception):
            errors.append("%s (%s)" % (repo.name, core.error_reason(res)))
            continue
        t = sorted(b for b in res if b.startswith("t-"))
        if t:
            found.append((repo.name, t))

    key = core.env("REDMINE_API_KEY", required=False)
    issues = {}
    closed = set()
    if key and found:
        ids = sorted(set(int(m.group(1)) for _, ts in found for b in ts
                         for m in [core.T_RE.match(b)] if m))
        print("Проверяю задачи в Redmine: %d..." % len(ids))
        closed = load_closed_statuses(key)
        for issue_id, issue in zip(ids, core.parallel_map(lambda i: fetch_issue(i, key), ids)):
            issues[issue_id] = issue

    def describe(branch):
        m = core.T_RE.match(branch)
        if not m:
            return "", "  имя не по шаблону wiki, номер задачи не определён"
        bad = ""
        if not key:
            return "", bad
        issue = issues.get(int(m.group(1)))
        if isinstance(issue, Exception):
            return "ошибка Redmine: %s" % core.error_reason(issue), bad
        if issue is None:
            return "задача не найдена или нет доступа", bad
        status = issue["status"]["name"]
        prefix = "ЗАКРЫТА" if issue["status"]["id"] in closed else "открыта"
        return "%s (%s) — %s" % (prefix, status, issue["subject"][:60]), bad

    print("=" * 50)
    print("Репозитории с t-ветками")
    print("=" * 50)
    closed_list = []
    for name, branches in found:
        print("%s:" % name)
        for b in branches:
            status, bad = describe(b)
            print("  - %s%s%s" % (b, "  " + status if status else "", bad))
            if status.startswith("ЗАКРЫТА"):
                closed_list.append("%s: %s" % (name, b))
        print()
    if not found:
        print("Репозиториев с t-ветками не найдено")

    if not key:
        print("REDMINE_API_KEY не задан — статусы задач не проверялись.")
    elif closed_list:
        print("=" * 50)
        print("t-ветки по закрытым задачам (%d) — слить или удалить" % len(closed_list))
        print("=" * 50)
        for x in closed_list:
            print("  " + x)

    if errors:
        print("\nОшибки API (%d): %s" % (len(errors), ", ".join(errors)))


if __name__ == "__main__":
    main()
