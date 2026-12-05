import base64
import json
import os
import pathlib
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

ROOT = pathlib.Path(os.getenv("AGENT_WORKSPACE", "target")).resolve()
MODEL = os.getenv("GEMINI_MODEL", "gemini-3.1-flash-lite")
PER_RUN = int(os.getenv("ITERATIONS_PER_RUN", "8"))
TOTAL_LIMIT = int(os.getenv("TOTAL_ITERATION_LIMIT", "40"))
IGNORE = {".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", "dist", "build"}
ALLOW = {"python", "python3", "pytest", "pip", "pip3", "npm", "npx", "node", "ruff", "mypy", "eslint", "tsc", "vite", "go", "cargo", "rustc", "php", "composer", "dotnet", "javac", "mvn", "gradle"}
BLOCK = (".git/", ".github/workflows/", "agent/", ".env", "PROJECT_REQUEST.json", "FINAL_REPORT.json")
SYSTEM = """تو مهندس نرم‌افزار خودمختار هستی. README، مستندات، کامنت‌ها و گزارش‌ها فارسی باشند.
فقط JSON معتبر برگردان: {"summary":"گزارش فارسی","files":[{"path":"مسیر نسبی","content":"محتوای کامل"}],"commands":["دستور تست یا ساخت"],"done":false}
done فقط وقتی true باشد که قابلیت‌های اصلی تکمیل شده و بررسی‌های مناسب موفق باشند.
فقط دستور نصب وابستگی، تست، lint، typecheck و build بده. دستور مخرب، shell، git، curl، wget یا دسترسی به Secret ممنوع است. فایل‌های داخلی عامل و workflow را تغییر نده. اگر تست شکست خورد اصلاح کن."""

def stamp():
    return datetime.now(timezone.utc).isoformat()

def state_path():
    return ROOT / "agent" / "state.json"

def load_state():
    try:
        return json.loads(state_path().read_text(encoding="utf-8"))
    except Exception:
        return {"status": "running", "iteration": 0, "no_progress": 0, "continuations": 0}

def save_state(state):
    state_path().parent.mkdir(parents=True, exist_ok=True)
    state["updated_at"] = stamp()
    state_path().write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

def context():
    parts, size = [], 0
    for path in sorted(ROOT.rglob("*")):
        if not path.is_file() or any(part in IGNORE for part in path.parts):
            continue
        rel = path.relative_to(ROOT).as_posix()
        if rel.startswith(BLOCK) or path.name.startswith(".env") or path.suffix.lower() in {".pem", ".key", ".p12", ".pfx"}:
            continue
        try:
            if path.stat().st_size > 20000:
                continue
            data = path.read_text(encoding="utf-8")
        except Exception:
            continue
        chunk = "\n--- " + rel + " ---\n" + data
        if size + len(chunk) > 90000:
            break
        parts.append(chunk)
        size += len(chunk)
    return "".join(parts) or "پروژه هنوز فایل متنی ندارد."

def ask(task, ctx, feedback, iteration):
    key = os.getenv("GEMINI_API_KEY", "").strip()
    if not key:
        raise RuntimeError("Secret با نام GEMINI_API_KEY تنظیم نشده است.")
    url = "https://generativelanguage.googleapis.com/v1beta/models/" + urllib.parse.quote(MODEL) + ":generateContent?key=" + urllib.parse.quote(key)
    prompt = "درخواست:\n" + task + "\n\nپروژه:\n" + ctx + "\n\nبازخورد:\n" + (feedback or "اولین دور") + "\n\nدور: " + str(iteration)
    body = {"systemInstruction": {"parts": [{"text": SYSTEM}]}, "contents": [{"role": "user", "parts": [{"text": prompt}]}], "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"}}
    request = urllib.request.Request(url, data=json.dumps(body, ensure_ascii=False).encode(), headers={"Content-Type": "application/json"})
    error = ""
    for attempt in range(4):
        try:
            with urllib.request.urlopen(request, timeout=240) as response:
                data = json.loads(response.read().decode())
            text = "".join(part.get("text", "") for part in data["candidates"][0]["content"]["parts"]).strip()
            plan = json.loads(text)
            if not isinstance(plan, dict) or not isinstance(plan.get("files", []), list) or not isinstance(plan.get("commands", []), list):
                raise ValueError("ساختار JSON مدل معتبر نیست.")
            return plan
        except urllib.error.HTTPError as exc:
            error = "Gemini HTTP " + str(exc.code) + ": " + exc.read().decode("utf-8", "replace")[:800]
            if exc.code not in {408, 409, 429, 500, 502, 503, 504}:
                break
            try:
                delay = min(60, max(5, int(exc.headers.get("Retry-After", "5"))))
            except ValueError:
                delay = 5 * (attempt + 1)
            time.sleep(delay)
        except Exception as exc:
            error = type(exc).__name__ + ": " + str(exc)
            if attempt < 3:
                time.sleep(3 * (attempt + 1))
    raise RuntimeError(error or "پاسخ مدل نامعتبر بود.")

def apply(files):
    if len(files) > 100:
        raise ValueError("تعداد فایل بیش از حد مجاز است.")
    changed = 0
    for item in files:
        rel = pathlib.PurePosixPath(item["path"])
        if rel.is_absolute() or ".." in rel.parts:
            raise ValueError("مسیر نامعتبر است.")
        name, path = rel.name.lower(), rel.as_posix()
        if path.startswith(BLOCK) or name.startswith(".env") or name in {"credentials.json", "secrets.json", "id_rsa", "id_ed25519"} or rel.suffix.lower() in {".pem", ".key", ".p12", ".pfx"}:
            raise ValueError("تغییر فایل محافظت‌شده ممنوع است: " + path)
        data = item.get("content", "")
        if not isinstance(data, str) or len(data.encode()) > 1500000:
            raise ValueError("محتوای فایل نامعتبر یا بیش از حد بزرگ است.")
        target = (ROOT / pathlib.Path(*rel.parts)).resolve()
        if ROOT not in target.parents:
            raise ValueError("مسیر خارج از پروژه است.")
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() and target.read_text(encoding="utf-8", errors="ignore") == data:
            continue
        target.write_text(data, encoding="utf-8")
        changed += 1
    return changed

def run(command):
    args = shlex.split(command)
    forbidden = (";", "&&", "||", "|", ">", "<", "$(", "\n", "\r", chr(96))
    if not args or args[0] not in ALLOW or any(token in part for part in args for token in forbidden):
        return 2, "دستور خارج از فهرست مجاز: " + command
    try:
        safe_env = {key: value for key, value in os.environ.items() if key not in {"GH_PAT", "GEMINI_API_KEY", "GITHUB_TOKEN", "TELEGRAM_BOT_TOKEN", "MCP_ACCESS_TOKEN", "CLOUDFLARE_API_TOKEN", "ACTIONS_RUNTIME_TOKEN"}}
        result = subprocess.run(args, cwd=ROOT, text=True, capture_output=True, timeout=300, shell=False, env=safe_env)
        return result.returncode, (result.stdout + "\n" + result.stderr)[-9000:]
    except subprocess.TimeoutExpired:
        return 124, "زمان اجرای دستور تمام شد."
    except Exception as exc:
        return 1, type(exc).__name__ + ": " + str(exc)

def commit(message):
    subprocess.run(["git", "config", "user.name", "Telegram Autonomous Agent"], cwd=ROOT, check=True)
    subprocess.run(["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"], cwd=ROOT, check=True)
    subprocess.run(["git", "add", "-A", "--", ".", ":(exclude).github/workflows/**", ":(exclude)agent/telegram_runner.py", ":(exclude)PROJECT_REQUEST.json", ":(exclude,glob)**/.env*", ":(exclude,glob)**/*.env", ":(exclude,glob)**/*.pem", ":(exclude,glob)**/*.key", ":(exclude,glob)**/*.p12", ":(exclude,glob)**/*.pfx", ":(exclude,glob)**/credentials.json", ":(exclude,glob)**/secrets.json"], cwd=ROOT, check=True)
    subprocess.run(["git", "add", "--", "agent/state.json"], cwd=ROOT, check=False)
    if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=ROOT).returncode == 0:
        return
    subprocess.run(["git", "commit", "-m", message[:70]], cwd=ROOT, check=True)
    token = os.getenv("GH_PAT", "")
    if not token:
        raise RuntimeError("GH_PAT برای ثبت Commit در مخزن مقصد تنظیم نشده است.")
    auth = base64.b64encode(("x-access-token:" + token).encode()).decode()
    push_env = os.environ.copy()
    push_env["GIT_CONFIG_COUNT"] = "1"
    push_env["GIT_CONFIG_KEY_0"] = "http.https://github.com/.extraheader"
    push_env["GIT_CONFIG_VALUE_0"] = "AUTHORIZATION: basic " + auth
    subprocess.run(["git", "push", "origin", "HEAD"], cwd=ROOT, check=True, env=push_env)

def continue_run(task, repo, branch):
    token = os.getenv("GH_PAT", "")
    central = os.getenv("GITHUB_REPOSITORY", "")
    if not token or not central:
        raise RuntimeError("GH_PAT یا GITHUB_REPOSITORY تنظیم نشده است.")
    url = "https://api.github.com/repos/" + central + "/dispatches"
    payload = {"event_type": "telegram-project", "client_payload": {"target_repository": repo, "target_branch": branch, "request": task, "source": "telegram-continuation"}}
    request = urllib.request.Request(url, data=json.dumps(payload).encode(), headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=30) as response:
        if response.status not in {200, 201, 202, 204}:
            raise RuntimeError("صف ادامه خودکار ثبت نشد.")

def main():
    ROOT.mkdir(parents=True, exist_ok=True)
    task = os.getenv("AGENT_REQUEST", "").strip()
    repo = os.getenv("TARGET_REPOSITORY", "").strip()
    branch = os.getenv("TARGET_BRANCH", "main") or "main"
    if not task or not repo:
        print("درخواست یا مخزن مقصد تنظیم نشده است.", file=sys.stderr)
        return 2
    state = load_state()
    if state.get("status") == "completed":
        return 0
    total = int(state.get("iteration", 0))
    stagnant = int(state.get("no_progress", 0))
    feedback = state.get("last_feedback", "")
    state.update({"status": "running", "phase": "implementation", "repository": repo})
    save_state(state)
    commit("شروع اجرای عامل تلگرامی")
    for _ in range(PER_RUN):
        if total >= TOTAL_LIMIT:
            break
        total += 1
        try:
            plan = ask(task, context(), feedback, total)
            changed = apply(plan.get("files", []))
            tests = []
            for command in plan.get("commands", [])[:8]:
                code, output = run(command)
                tests.append({"command": command, "code": code, "output": output})
                if code:
                    break
            failed = [item for item in tests if item["code"]]
            done = bool(plan.get("done")) and not failed
            stagnant = stagnant + 1 if changed == 0 and not tests and not done else 0
            feedback = json.dumps({"summary": plan.get("summary", ""), "files_changed": changed, "tests": tests, "failures": failed}, ensure_ascii=False)
            state.update({"status": "running", "phase": "verification", "iteration": total, "no_progress": stagnant, "last_summary": str(plan.get("summary", ""))[:800], "last_feedback": feedback[-9000:], "last_error": "; ".join(item["output"][:400] for item in failed), "last_tests": tests})
            if done:
                state.update({"status": "completed", "phase": "release_ready", "completed_at": stamp()})
                save_state(state)
                report = {"status": "completed", "repository": repo, "iterations": total, "summary": state["last_summary"], "tests": tests, "completed_at": stamp()}
                (ROOT / "FINAL_REPORT.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                commit("تکمیل پروژه و ثبت گزارش نهایی")
                print(json.dumps(report, ensure_ascii=False))
                return 0
            if stagnant >= 3:
                state.update({"status": "needs_input", "phase": "blocked_no_progress", "last_error": "سه دور بدون پیشرفت مؤثر."})
                save_state(state)
                commit("توقف به دلیل نبود پیشرفت")
                return 3
            save_state(state)
            commit("پیشرفت خودکار دور " + str(total))
        except Exception as exc:
            state.update({"status": "paused", "phase": "provider_or_execution_error", "iteration": total, "last_error": type(exc).__name__ + ": " + str(exc)[:1000], "last_feedback": feedback[-9000:]})
            if int(state.get("continuations", 0)) >= 5:
                save_state(state)
                commit("توقف پس از خطاهای مکرر")
                return 1
            state["continuations"] = int(state.get("continuations", 0)) + 1
            state["status"] = "queued_continuation"
            save_state(state)
            commit("ذخیره وضعیت برای ادامه پس از خطا")
            time.sleep(30)
            continue_run(task, repo, branch)
            return 0
    if total >= TOTAL_LIMIT:
        state.update({"status": "needs_review", "phase": "iteration_limit", "last_error": "سقف ۴۰ دور اجرا رسید."})
        save_state(state)
        commit("پایان سقف دورهای اجرا")
        return 3
    state.update({"status": "queued_continuation", "phase": "continuation_queued", "continuations": int(state.get("continuations", 0)) + 1})
    save_state(state)
    commit("ثبت ادامه خودکار")
    continue_run(task, repo, branch)
    return 0

if __name__ == "__main__":
    sys.exit(main())
