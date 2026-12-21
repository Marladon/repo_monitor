"""
monitor_core.py
===============
Общая логика для repo_monitor.py, repo_monitorBot.py и t-branches_check.py.

Совместимо с Python 3.6+ (repo_monitor.bat запускается системным Python 3.6).
"""

import io
import json
import os
import re
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
LAST_CHECK_FILE = BASE_DIR / "last_check.txt"
EXCEPTIONS_FILE = BASE_DIR / "exceptions.json"
REPORTS_DIR = BASE_DIR / "reports"
STATE_FILE = REPORTS_DIR / "state.json"

TS_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


# ── Конфиг ────────────────────────────────────────────────

def load_env():
    env_file = BASE_DIR / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if "=" in line and not line.startswith("#"):
            key, val = line.split("=", 1)
            os.environ[key.strip()] = val.strip()


load_env()


def env(name, required=True):
    value = os.environ.get(name, "").strip()
    if required and not value:
        sys.exit("Не задана переменная %s (в .env или в окружении)" % name)
    return value


# Проверка сертификатов включена. INSECURE_SSL=1 в .env отключает её,
# если какой-то хост начнёт отдавать самоподписанный сертификат.
if os.environ.get("INSECURE_SSL") == "1":
    SSL_CTX = ssl._create_unverified_context()
else:
    SSL_CTX = ssl.create_default_context()

GITLAB_HOST = "gitlab.ximc.ru"

REQUEST_TIMEOUT = 15     # сек. без данных от сервера
REQUEST_DEADLINE = 60    # сек. на весь ответ (защита от «капающего» ответа)
RETRIES = 3
WORKERS = 8


# ── HTTP ──────────────────────────────────────────────────

class ApiError(Exception):
    """Ошибка запроса с короткой причиной для вывода (HTTP 404, timeout...)."""

    def __init__(self, reason, code=None):
        Exception.__init__(self, reason)
        self.reason = reason
        self.code = code


def http_get(url, headers=None):
    """GET с таймаутом на весь ответ и повторами. Возвращает (bytes, headers)."""
    last = None
    for attempt in range(RETRIES):
        try:
            req = urllib.request.Request(url, headers=headers or {})
            deadline = time.monotonic() + REQUEST_DEADLINE
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT, context=SSL_CTX) as resp:
                chunks = []
                while True:
                    if time.monotonic() > deadline:
                        raise socket.timeout("deadline")
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
                return b"".join(chunks), resp.headers
        except urllib.error.HTTPError as e:
            last = ApiError("HTTP %d" % e.code, e.code)
            if e.code not in (429, 500, 502, 503, 504):
                raise last
        except (socket.timeout, TimeoutError):
            last = ApiError("timeout")
        except (urllib.error.URLError, OSError) as e:
            last = ApiError(type(getattr(e, "reason", e)).__name__)
        if attempt < RETRIES - 1:
            time.sleep(2 * (attempt + 1))
    raise last


def api_json(url, headers=None):
    body, _ = http_get(url, headers)
    return json.loads(body.decode("utf-8"))


def _next_page_url(url, resp_headers):
    link = resp_headers.get("Link") or ""
    m = re.search(r'<([^>]+)>;\s*rel="next"', link)
    if m:
        return m.group(1)
    nxt = resp_headers.get("X-Next-Page")
    if nxt:
        parts = urllib.parse.urlsplit(url)
        query = dict(urllib.parse.parse_qsl(parts.query))
        query["page"] = nxt
        return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))
    return None


def api_json_all(url, headers=None, max_pages=50):
    """Все страницы списка (GitHub: Link, GitLab: X-Next-Page)."""
    items = []
    for _ in range(max_pages):
        body, resp_headers = http_get(url, headers)
        page = json.loads(body.decode("utf-8"))
        items.extend(page)
        url = _next_page_url(url, resp_headers)
        if not url:
            break
    return items


# ── Репозитории ───────────────────────────────────────────

class Repo(object):
    def __init__(self, name, url):
        self.name = name
        self.url = url
        parts = urllib.parse.urlsplit(url.strip())
        self.host = parts.netloc.lower()
        path = parts.path.strip("/")
        if path.endswith(".git"):
            path = path[:-4]
        if "/-/" in path:  # ссылки GitLab вида group/repo/-/tree/dev-1.0
            path = path.split("/-/", 1)[0]
        if self.host == "github.com":
            self.kind = "github"
            path = "/".join(path.split("/")[:2])
        elif self.host == GITLAB_HOST:
            self.kind = "gitlab"  # путь целиком: поддерживаются вложенные группы
        else:
            self.kind = None
        self.path = path

    # API

    def _headers(self):
        if self.kind == "github":
            return {"Authorization": "token %s" % env("GITHUB_TOKEN"),
                    "Accept": "application/vnd.github.v3+json"}
        return {"PRIVATE-TOKEN": env("GITLAB_TOKEN")}

    def _gl(self):
        return "https://%s/api/v4/projects/%s" % (GITLAB_HOST, urllib.parse.quote(self.path, safe=""))

    def _gh(self):
        return "https://api.github.com/repos/%s" % self.path

    def branches(self):
        if self.kind is None:
            raise ApiError("неизвестный хост %s" % self.host)
        if self.kind == "github":
            data = api_json_all(self._gh() + "/branches?per_page=100", self._headers())
        else:
            data = api_json_all(self._gl() + "/repository/branches?per_page=100", self._headers())
        return [b["name"] for b in data]

    def has_commits_since(self, branch, since_dt):
        since = since_dt.strftime(TS_FORMAT)
        b = urllib.parse.quote(branch, safe="")
        if self.kind == "github":
            url = self._gh() + "/commits?sha=%s&since=%s&per_page=1" % (b, since)
        else:
            url = self._gl() + "/repository/commits?ref_name=%s&since=%s&per_page=1" % (b, since)
        return bool(api_json(url, self._headers()))

    def unmerged_commits(self, from_branch, to_branch):
        """Коммиты из from_branch, которых нет в to_branch.
        Возвращает (список коммитов, общее число). Коммит: dict(sha, title, author, date)."""
        if self.kind == "github":
            url = self._gh() + "/compare/%s...%s" % (urllib.parse.quote(to_branch),
                                                     urllib.parse.quote(from_branch))
            data = api_json(url, self._headers())
            commits = [{
                "sha": c["sha"][:8],
                "title": (c["commit"]["message"] or "").strip().split("\n")[0],
                "author": c["commit"]["author"]["name"],
                "date": (c["commit"]["committer"]["date"] or "")[:10],
            } for c in data.get("commits", [])]
            return commits, max(data.get("ahead_by", len(commits)), len(commits))
        url = self._gl() + "/repository/compare?from=%s&to=%s" % (
            urllib.parse.quote(to_branch, safe=""), urllib.parse.quote(from_branch, safe=""))
        data = api_json(url, self._headers())
        commits = [{
            "sha": c.get("short_id") or c["id"][:8],
            "title": (c.get("title") or c.get("message") or "").strip().split("\n")[0],
            "author": c.get("author_name", ""),
            "date": (c.get("committed_date") or c.get("created_at") or "")[:10],
        } for c in data.get("commits", [])]
        return commits, len(commits)


def load_sheet_repos():
    """Список Repo из Google-таблицы + имена строк без гиперссылки."""
    from openpyxl import load_workbook
    url = "https://docs.google.com/spreadsheets/d/%s/export?format=xlsx" % env("SHEET_ID")
    body, _ = http_get(url, {"User-Agent": "Mozilla/5.0"})
    ws = load_workbook(io.BytesIO(body)).active
    repos, no_link = [], []
    for row in ws.iter_rows(min_row=2):
        cell = row[0]
        if not cell.value:
            continue
        name = str(cell.value).strip()
        if cell.hyperlink and cell.hyperlink.target:
            repos.append(Repo(name, cell.hyperlink.target))
        else:
            no_link.append(name)
    return repos, no_link


def parallel_map(func, items, progress=None, workers=None):
    """func(item) в несколько потоков; результаты в исходном порядке.
    Исключение из func возвращается как значение (не роняет весь прогон)."""
    items = list(items)
    results = [None] * len(items)

    def wrap(i):
        try:
            return i, func(items[i])
        except Exception as e:  # noqa: B902 — ошибка конкретного элемента
            return i, e

    done = 0
    with ThreadPoolExecutor(max_workers=workers or WORKERS) as pool:
        futures = [pool.submit(wrap, i) for i in range(len(items))]
        for fut in as_completed(futures):
            i, res = fut.result()
            results[i] = res
            done += 1
            if progress:
                progress(done, len(items), items[i])
    return results


def error_reason(e):
    return e.reason if isinstance(e, ApiError) else type(e).__name__


# ── Правила из wiki «Методология ведения репозиториев» ────

DEV_RE = re.compile(r'^dev-((?:[1-9][0-9]*?)|0)(?:\.((?:[1-9][0-9]*?)|0))(-[A-Za-z0-9_]+?)?$')
T_RE = re.compile(r'^t-((?:[0-9]+?))(-[A-Za-z0-9_]+?)?$')
FORBIDDEN_IN_MATURE = ("master", "main", "default")


def get_dev_branches(branches):
    return [b for b in branches if b.startswith("dev-") or b == "dev"]


def sort_dev_branches(dev_branches):
    """По версии major.minor; суффикс в ключ не входит, нестандартные имена в конец."""
    def key(name):
        m = re.match(r'dev-(\d+)\.(\d+)', name)
        if m:
            return (int(m.group(1)), int(m.group(2)), name)
        return (10 ** 9, 0, name)
    return sorted(dev_branches, key=key)


def naming_issues(branches):
    """Нарушения именования веток по правилам wiki."""
    issues = []
    dev = [b for b in branches if b.lower().startswith("dev")]
    bad_dev = [b for b in dev if not DEV_RE.match(b)]
    bad_t = [b for b in branches if b.startswith("t-") and not T_RE.match(b)]
    if bad_dev:
        issues.append("dev-ветки не по шаблону: " + ", ".join(sorted(bad_dev)))
    if bad_t:
        issues.append("t-ветки не по шаблону: " + ", ".join(sorted(bad_t)))
    if any(DEV_RE.match(b) for b in dev):
        forbidden = [b for b in branches if b in FORBIDDEN_IN_MATURE]
        if forbidden:
            issues.append("есть dev-ветки и " + ", ".join(forbidden))
    return issues


# Служебные коммиты, из-за которых ветка формально «не влита», но подливать не нужно
IGNORED_COMMIT_PREFIXES = ("version increment", "empty commit for version tag")


def is_service_commit(title):
    return (title or "").strip().lower().startswith(IGNORED_COMMIT_PREFIXES)


# ── Исключения ────────────────────────────────────────────

def load_exceptions():
    """exceptions.json: {repo: [запись, ...]}.
    Запись: ["from", "to"] или {"from": ..., "to": ..., "reason": ..., "ticket": ...}.
    "*" — любая ветка."""
    if not EXCEPTIONS_FILE.exists():
        return {}
    raw = json.loads(EXCEPTIONS_FILE.read_text(encoding="utf-8"))
    result = {}
    for repo, entries in raw.items():
        norm = []
        for e in entries:
            if isinstance(e, dict):
                norm.append({"from": e.get("from", "*"), "to": e.get("to", "*"),
                             "reason": e.get("reason", ""), "ticket": e.get("ticket", "")})
            else:
                norm.append({"from": e[0], "to": e[1], "reason": "", "ticket": ""})
        result[repo] = norm
    return result


def find_exception(exceptions, repo_name, from_b, to_b):
    for e in exceptions.get(repo_name, []):
        if e["from"] in ("*", from_b) and e["to"] in ("*", to_b):
            return e
    return None


def stale_exceptions(exceptions, branches_by_repo, sheet_names):
    """Исключения на несуществующие репозитории или ветки."""
    out = []
    for repo_name, entries in exceptions.items():
        if repo_name not in sheet_names:
            out.append("%s: репозитория нет в таблице" % repo_name)
            continue
        branches = branches_by_repo.get(repo_name)
        if branches is None:
            continue  # ветки не получены — не можем судить
        for e in entries:
            for b in (e["from"], e["to"]):
                if b != "*" and b not in branches:
                    out.append("%s: ветки %s больше нет (исключение %s -> %s)"
                               % (repo_name, b, e["from"], e["to"]))
    return out


def describe_exception(e):
    extra = ", ".join(x for x in (e.get("reason", ""), e.get("ticket", "")) if x)
    return "исключено" + (" (%s)" % extra if extra else "")


# ── last_check и состояние между запусками ────────────────

def load_last_check():
    if LAST_CHECK_FILE.exists():
        ts = LAST_CHECK_FILE.read_text(encoding="utf-8").strip()
        if ts:
            return datetime.strptime(ts, TS_FORMAT).replace(tzinfo=timezone.utc)
    return None


def save_last_check(dt):
    LAST_CHECK_FILE.write_text(dt.strftime(TS_FORMAT), encoding="utf-8")


def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return None


def save_state(state):
    REPORTS_DIR.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True),
                          encoding="utf-8")


def save_report(text, now):
    REPORTS_DIR.mkdir(exist_ok=True)
    path = REPORTS_DIR / (now.strftime("%Y-%m-%d") + ".txt")
    path.write_text(text, encoding="utf-8")
    return path


def pair_key(repo, from_b, to_b):
    return "%s|%s|%s" % (repo, from_b, to_b)


# ── Основная проверка ─────────────────────────────────────

def run_check(progress=None, dry_run=False):
    """Полная проверка. Возвращает dict с результатами (см. render_text).
    dry_run=True — ничего не записывать (last_check, state, отчёт)."""
    now = datetime.now(timezone.utc)
    last_check = load_last_check()
    exceptions = load_exceptions()
    prev_state = load_state()

    def step(msg):
        if progress:
            progress(msg)

    step("Загружаю таблицу...")
    repos, no_link = load_sheet_repos()

    # Блок 1: ветки всех репозиториев
    def p1(done, total, repo):
        step("  [%d/%d] %s" % (done, total, repo.name))
    branch_results = parallel_map(lambda r: r.branches(), repos, p1)

    errors1 = {}
    branches_by_repo = {}
    multi_dev = []
    naming = []
    for repo, res in zip(repos, branch_results):
        if isinstance(res, Exception):
            errors1[repo.name] = error_reason(res)
            continue
        branches_by_repo[repo.name] = res
        issues = naming_issues(res)
        if issues:
            naming.append((repo.name, issues))
        dev = get_dev_branches(res)
        if len(dev) > 1:
            multi_dev.append((repo, sort_dev_branches(dev)))

    stale = stale_exceptions(exceptions, branches_by_repo, set(r.name for r in repos))

    # Блок 2: новые коммиты и слияния в репозиториях с несколькими dev-ветками
    def check_repo(item):
        repo, dev = item
        changed = []
        if last_check is not None:
            changed = [b for b in dev if repo.has_commits_since(b, last_check)]
        pairs = []
        for from_b, to_b in zip(dev, dev[1:]):
            pair = {"from": from_b, "to": to_b}
            exc = find_exception(exceptions, repo.name, from_b, to_b)
            if exc:
                pair.update(status="excluded", note=describe_exception(exc))
                pairs.append(pair)
                continue
            try:
                commits, total = repo.unmerged_commits(from_b, to_b)
            except Exception as e:  # noqa: B902
                pair.update(status="error", note=error_reason(e))
                pairs.append(pair)
                continue
            real = [c for c in commits if not is_service_commit(c["title"])]
            service = len(commits) - len(real)
            truncated = total > len(commits)  # GitHub отдаёт не больше 250 коммитов
            if not real and not truncated:
                pair.update(status="merged", service=service)
            else:
                pair.update(status="unmerged", commits=real, total=total,
                            service=service, truncated=truncated)
            pairs.append(pair)
        return {"name": repo.name, "changed": changed, "pairs": pairs}

    def p2(done, total, item):
        step("  [%d/%d] %s" % (done, total, item[0].name))
    step("Проверяю слияния...")
    repo_results = parallel_map(check_repo, multi_dev, p2)

    repos2, errors2 = [], {}
    for (repo, _), res in zip(multi_dev, repo_results):
        if isinstance(res, Exception):
            errors2[repo.name] = error_reason(res)
            continue
        for p in res["pairs"]:
            if p["status"] == "error":
                errors2.setdefault(repo.name, p["note"])
        repos2.append(res)

    # Сравнение с прошлым запуском
    today = now.strftime("%Y-%m-%d")
    prev_unmerged = (prev_state or {}).get("unmerged", {})
    cur_unmerged = {}
    for r in repos2:
        for p in r["pairs"]:
            if p["status"] == "unmerged":
                k = pair_key(r["name"], p["from"], p["to"])
                first = prev_unmerged.get(k, {}).get("first_seen", today)
                cur_unmerged[k] = {"first_seen": first, "last_seen": today}
                p["first_seen"] = first
                p["is_new"] = prev_state is not None and k not in prev_unmerged
    checked = set(r["name"] for r in repos2) - set(errors2)
    resolved = sorted(k for k in prev_unmerged
                      if k not in cur_unmerged and k.split("|", 1)[0] in checked)
    # пары репозиториев, которые не удалось проверить, переносим как есть
    for k, v in prev_unmerged.items():
        if k not in cur_unmerged and k.split("|", 1)[0] not in checked:
            cur_unmerged[k] = v

    result = {
        "now": now, "last_check": last_check, "dry_run": dry_run,
        "total_repos": len(repos), "no_link": no_link,
        "errors1": errors1, "multi_dev": [(r.name, d) for r, d in multi_dev],
        "naming": naming, "stale": stale,
        "repos2": repos2, "errors2": errors2,
        "has_prev_state": prev_state is not None, "resolved": resolved,
    }
    result["text"] = render_text(result)

    if not dry_run:
        # Репозитории с ошибкой в любом блоке не проверены — время не сдвигаем,
        # иначе их изменения за этот период потеряются
        if not errors1 and not errors2:
            save_last_check(now)
        save_state({"last_run": now.strftime(TS_FORMAT), "unmerged": cur_unmerged})
        result["report_path"] = save_report(result["text"], now)
    return result


# ── Вывод ─────────────────────────────────────────────────

def _weeks_since(date_str, now):
    try:
        d = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return 0
    return (now - d).days // 7


def render_text(r):
    """Текстовый отчёт: консоль, файл в reports/ и Telegram."""
    now = r["now"]
    out = []
    line = "=" * 50

    out.append("Репозиториев в таблице: %d" % r["total_repos"])
    if r["no_link"]:
        out.append("Строки без ссылки, не проверяются (%d): %s"
                   % (len(r["no_link"]), ", ".join(r["no_link"])))

    out += ["", line, "БЛОК 1 — Репозитории с несколькими dev-ветками", line]
    if r["multi_dev"]:
        for name, dev in r["multi_dev"]:
            out.append("  MULTIPLE  %s — %d dev ветки: %s" % (name, len(dev), ", ".join(dev)))
    else:
        out.append("  Репозиториев с несколькими dev-ветками не найдено")
    if r["errors1"]:
        out.append("")
        out.append("  Ошибки API (%d): %s" % (len(r["errors1"]), ", ".join(
            "%s (%s)" % (n, why) for n, why in sorted(r["errors1"].items()))))
    out.append("")
    out.append("Анализ завершён. Репозиториев с dev-ветками > 1: %d" % len(r["multi_dev"]))

    out += ["", line, "БЛОК 2 — Слияния dev-веток", line]
    if r["last_check"]:
        out.append("  Последняя проверка: %s" % r["last_check"].strftime("%Y-%m-%d %H:%M UTC"))
    else:
        out.append("  Первый запуск — новые коммиты не отмечаются, только состояние слияний")
    out.append("")

    redmine = []
    shown = 0
    for repo in r["repos2"]:
        problems = [p for p in repo["pairs"] if p["status"] in ("unmerged", "error")]
        if not repo["changed"] and not problems:
            continue
        shown += 1
        if repo["changed"]:
            out.append("  %s — изменения в: %s" % (repo["name"], ", ".join(repo["changed"])))
        else:
            out.append("  %s — новых коммитов в dev-ветках нет" % repo["name"])
        for p in repo["pairs"]:
            if p["status"] == "merged":
                continue
            if p["status"] == "excluded":
                out.append("      В репозитории %s ветка %s -> %s: %s"
                           % (repo["name"], p["from"], p["to"], p["note"]))
            elif p["status"] == "error":
                out.append("      В репозитории %s ветка %s -> %s: ошибка проверки (%s)"
                           % (repo["name"], p["from"], p["to"], p["note"]))
            else:
                text = "В репозитории %s ветка %s не влита в %s" % (repo["name"], p["from"], p["to"])
                redmine.append(text)
                mark = "  [НОВОЕ]" if p.get("is_new") else ""
                weeks = _weeks_since(p.get("first_seen", ""), now)
                if not p.get("is_new") and r["has_prev_state"] and weeks >= 1:
                    mark = "  [висит с %s, %d нед.]" % (p["first_seen"], weeks)
                out.append("      " + text + mark)
                commits = p["commits"]
                info = "не влито коммитов: %d" % (p["total"] - p["service"])
                if p["service"]:
                    info += " (служебных пропущено: %d)" % p["service"]
                if p["truncated"]:
                    info += ", показаны не все"
                if commits:
                    authors = sorted(set(c["author"] for c in commits if c["author"]))
                    info += "; последний %s; авторы: %s" % (
                        max(c["date"] for c in commits), ", ".join(authors))
                out.append("          " + info)
                for c in commits[-3:]:
                    out.append("          %s %s %s | %s" % (c["sha"], c["date"], c["author"], c["title"][:70]))
        out.append("")
    if not shown:
        out.append("  Изменений и не влитых веток не найдено")
        out.append("")

    if r["has_prev_state"] and r["resolved"]:
        out.append("  Слито с прошлого отчёта:")
        for k in r["resolved"]:
            repo, f, t = k.split("|")
            out.append("      %s: %s -> %s" % (repo, f, t))
        out.append("")
    elif not r["has_prev_state"]:
        out.append("  Прошлого отчёта нет — сравнение появится со следующего запуска")
        out.append("")

    if r["errors2"]:
        out.append("  Ошибки API (%d): %s" % (len(r["errors2"]), ", ".join(
            "%s (%s)" % (n, why) for n, why in sorted(r["errors2"].items()))))
        out.append("")
    if r["errors1"] or r["errors2"]:
        out.append("  Время последней проверки НЕ обновлено: не все репозитории проверены "
                   "(см. «Ошибки API»). Исправьте ошибки и запустите снова.")
        out.append("")

    if redmine:
        out += [line, "Для комментария в Redmine (допишите пояснения после « - »)", line]
        out += [t + " - " for t in redmine]
        out.append("")

    if r["naming"]:
        out += [line, "Нарушения именования веток (wiki, «Классификация ветвей»)", line]
        for name, issues in r["naming"]:
            out.append("  %s: %s" % (name, "; ".join(issues)))
        out.append("")

    if r["stale"]:
        out += [line, "Устаревшие исключения в exceptions.json", line]
        out += ["  " + s for s in r["stale"]]
        out.append("")

    stamp = now.strftime("%Y-%m-%d %H:%M UTC")
    if r["dry_run"]:
        out.append("Пробный запуск (--dry-run): ничего не сохранено. %s" % stamp)
    elif r["errors1"] or r["errors2"]:
        out.append("Проверка завершена с ошибками. %s" % stamp)
    else:
        out.append("Проверка завершена. %s сохранено как время последней проверки." % stamp)
    return "\n".join(out)
