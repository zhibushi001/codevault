# -*- coding: utf-8 -*-
"""
CodeVault 备份镜像模块

安全设计：
- token 绝不出现在 git 命令行参数、clone URL 或任何日志/历史文件中。
- 通过临时 git credential helper 从环境变量读取 token，仅当前进程可见。

能力：
- git clone --mirror 完整镜像 + 增量 fetch --prune
- 仓库筛选（公开/私密/全部、名称关键词、排除列表）
- 元数据快照（issue / PR / 标签，JSON）
- 恢复演练（git fsck + refs 计数 + 与目标对比）
- 任务状态、进度、历史记录
"""

import os
import re
import json
import time
import uuid
import shutil
import tempfile
import subprocess
import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

import paths
BASE_DIR = paths.APP_DIR
BACKUP_ROOT = paths.BACKUP_ROOT
HISTORY_FILE = paths.BACKUP_HISTORY
META_ROOT = paths.META_ROOT

# 任务状态（内存），历史落盘
_jobs = {}
_jobs_lock = threading.Lock()
_history = []

# 平台对应的 clone host 与凭据用户名
PLATFORM_HOST = {
    "github": "github.com",
    "gitee": "gitee.com",
    "gitlab": "gitlab.com",
    "bitbucket": "bitbucket.org",
}
PLATFORM_USER = {
    "github": "x-access-token",
    "gitee": "oauth2",
    "gitlab": "oauth2",
    "bitbucket": "x-token-auth",
}


# -------------------- 初始化 --------------------

def init():
    os.makedirs(BACKUP_ROOT, exist_ok=True)
    os.makedirs(META_ROOT, exist_ok=True)
    global _history
    if os.path.exists(HISTORY_FILE):
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                _history = json.load(f)
        except Exception:
            _history = []
    return True


def _load_history():
    global _history
    if os.path.exists(HISTORY_FILE):
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                _history = json.load(f)
        except Exception:
            pass
    return _history


def _save_history():
    try:
        with open(HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump(_history[-200:], f, ensure_ascii=False, indent=2)
    except Exception:
        pass


# -------------------- token 安全的 git 凭据助手 --------------------

_HELPER_TMP = None


def _credential_helper_script():
    """创建一次性的 git credential helper 脚本，返回 (helper_name, env_extra)。
    脚本本身不含 token，token 只从进程环境变量 CV_GIT_TOKEN 读取。"""
    global _HELPER_TMP
    if _HELPER_TMP and os.path.isdir(_HELPER_TMP):
        return _HELPER_TMP
    d = tempfile.mkdtemp(prefix="codevault_cred_")
    helper = os.path.join(d, "git-credential-codevault")
    # username/password 由 git 通过 stdin 请求时输出；token 来自环境变量
    script = (
        "#!/bin/sh\n"
        "if [ \"$1\" = \"get\" ]; then\n"
        "  printf 'username=%s\\npassword=%s\\n' \"$CV_GIT_USER\" \"$CV_GIT_TOKEN\"\n"
        "fi\n"
    )
    with open(helper, "w", encoding="utf-8", newline="\n") as f:
        f.write(script)
    try:
        os.chmod(helper, 0o700)
    except Exception:
        pass
    _HELPER_TMP = d
    return d


def _git_env(token, platform):
    """构造 git 子进程环境：token 仅存在于环境变量，通过 helper 提供给 git。"""
    env = os.environ.copy()
    helper_dir = _credential_helper_script()
    env["CV_GIT_TOKEN"] = token
    env["CV_GIT_USER"] = PLATFORM_USER.get(platform, "oauth2")
    env["PATH"] = helper_dir + os.pathsep + env.get("PATH", "")
    # 让 git 用我们的 helper；GIT_CONFIG_* 不进入进程参数列表
    env["GIT_CONFIG_COUNT"] = "1"
    env["GIT_CONFIG_KEY_0"] = "credential.helper"
    env["GIT_CONFIG_VALUE_0"] = "codevault"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = ""
    env["LC_ALL"] = "C"
    return env


def _clone_url(platform, full_name, base_url=""):
    """构造不含 token 的 HTTPS clone 地址。认证完全交给 credential helper。"""
    p = (platform or "").lower()
    if p == "gitlab" and base_url:
        host = base_url.rstrip("/").replace("https://", "").replace("http://", "")
    else:
        host = PLATFORM_HOST.get(p, "github.com")
    return "https://%s/%s.git" % (host, full_name.strip("/"))


def _safe_name(s):
    # 保留中文、字母、数字、点、下划线、连字符；其余替换为下划线
    name = re.sub(r"[^\w.\-]+", "_", s or "repo", flags=re.UNICODE)
    return name.strip("._") or "repo"


def _dest_path(account, repo):
    owner = _safe_name((account.get("company") or account.get("label") or account.get("platform") or "acct"))
    platform = _safe_name(account.get("platform", "github"))
    name = _safe_name(repo.get("full_name") or repo.get("name") or "repo")
    return os.path.join(BACKUP_ROOT, owner, platform, name + ".git")


# -------------------- git 操作 --------------------

def _run_git(args, env, cwd=None, timeout=1800):
    cmd = ["git"] + args
    try:
        proc = subprocess.run(
            cmd, cwd=cwd, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            timeout=timeout,
        )
        out = proc.stdout.decode("utf-8", "replace")
        return proc.returncode, out
    except subprocess.TimeoutExpired:
        return -1, "超时（>%ds）" % timeout
    except FileNotFoundError:
        return -1, "未找到 git，请确认已安装并加入 PATH"
    except Exception as e:
        return -1, str(e)


def _is_mirror(dest):
    return os.path.isdir(os.path.join(dest, "objects")) and os.path.isfile(os.path.join(dest, "HEAD"))


def mirror_one(account, repo, token, mode="auto", dest_override=None):
    """镜像单个仓库。mode: auto/clone/fetch。返回 (ok, action, detail)。
    dest_override: 可选，指定镜像落地路径（同步模块用独立 staging 目录）。"""
    dest = dest_override or _dest_path(account, repo)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    env = _git_env(token, account.get("platform", "github"))
    url = _clone_url(account.get("platform"), repo.get("full_name"), account.get("baseUrl", ""))

    need_clone = not _is_mirror(dest)
    if mode == "clone" and not need_clone:
        # 强制全新 clone：先挪走旧目录
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        os.rename(dest, dest + ".old_" + stamp)
        need_clone = True

    if need_clone:
        code, out = _run_git(["clone", "--mirror", url, dest], env)
        if code != 0:
            # 清理失败的半成品
            if os.path.isdir(dest) and not _is_mirror(dest):
                shutil.rmtree(dest, ignore_errors=True)
            return False, "clone", _last_line(out)
        return True, "clone", "新建镜像"

    # 增量 fetch：mirror 克隆的 refspec 是 +refs/*:refs/*，--prune 同步删除
    code, out = _run_git(["--git-dir=" + dest, "fetch", "--prune", "origin"], env)
    if code != 0:
        return False, "fetch", _last_line(out)
    return True, "fetch", "增量更新"


def _last_line(text):
    lines = [l.strip() for l in (text or "").splitlines() if l.strip()]
    return lines[-1][:300] if lines else "无输出"


def count_refs(dest):
    if not _is_mirror(dest):
        return 0
    env = os.environ.copy()
    code, out = _run_git(["--git-dir=" + dest, "for-each-ref", "--format=%(refname)"], env)
    if code != 0:
        return 0
    return len([l for l in out.splitlines() if l.strip()])


def fsck(dest):
    if not _is_mirror(dest):
        return False, "镜像不存在"
    env = os.environ.copy()
    code, out = _run_git(["--git-dir=" + dest, "fsck", "--no-dangling"], env)
    if code != 0:
        return False, _last_line(out)
    return True, "对象完整"


# -------------------- 元数据快照 --------------------

def metadata_snapshot(account, repo, token):
    """用平台 API 拉取 issue/PR/标签等元数据，存成 JSON（不含 token）。"""
    import urllib.request
    import urllib.error

    p = (account.get("platform") or "github").lower()
    full = repo.get("full_name") or ""
    meta = {"repo": full, "platform": p, "captured": datetime.now().isoformat(timespec="seconds")}

    def fetch(url, headers):
        req = urllib.request.Request(url, headers=headers or {})
        req.add_header("User-Agent", "CodeVault-Backup/1.0")
        req.add_header("Accept", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8", "replace")
                return json.loads(raw) if raw.strip() else None
        except urllib.error.HTTPError as e:
            # 读响应体供调用方判断是否回退；不记录带 token 的 URL
            try:
                return json.loads(e.read().decode("utf-8", "replace"))
            except Exception:
                return None
        except Exception:
            return None

    if p == "github":
        h = {"Authorization": "Bearer " + token}
        base = "https://api.github.com/repos/" + full
        issues = fetch(base + "/issues?state=all&per_page=100", h)
        prs = fetch(base + "/pulls?state=all&per_page=100", h)
        labels = fetch(base + "/labels?per_page=100", h)
        meta["issues"] = issues if isinstance(issues, list) else []
        meta["pulls"] = prs if isinstance(prs, list) else []
        meta["labels"] = labels if isinstance(labels, list) else []
    elif p == "gitee":
        base = "https://gitee.com/api/v5/repos/" + full + "/issues"
        issues = fetch(base + "?state=all&per_page=100", {"Authorization": "token " + token})
        if not isinstance(issues, list):
            issues = fetch(base + "?access_token=" + urllib.parse.quote(token)
                           + "&state=all&per_page=100", None)
        meta["issues"] = issues if isinstance(issues, list) else []
    elif p == "gitlab":
        root = (account.get("baseUrl") or "https://gitlab.com").rstrip("/")
        h = {"PRIVATE-TOKEN": token}
        iid = urllib.parse.quote(full, safe="")
        issues = fetch(root + "/api/v4/projects/" + iid + "/issues?state=all&per_page=100", h)
        meta["issues"] = issues if isinstance(issues, list) else []
    else:
        meta["note"] = "该平台暂不做元数据快照"

    dest_dir = os.path.join(META_ROOT, _safe_name(account.get("company") or p), _safe_name(full))
    os.makedirs(dest_dir, exist_ok=True)
    out_file = os.path.join(dest_dir, "metadata.json")
    with open(out_file, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    return out_file


def list_metadata():
    """列出已保存的元数据快照文件。"""
    out = []
    for root, _dirs, files in os.walk(META_ROOT):
        for fn in files:
            if fn == "metadata.json":
                path = os.path.join(root, fn)
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        d = json.load(f)
                    out.append({
                        "repo": d.get("repo", ""),
                        "platform": d.get("platform", ""),
                        "captured": d.get("captured", ""),
                        "issues": len(d.get("issues", [])) if isinstance(d.get("issues"), list) else 0,
                        "pulls": len(d.get("pulls", [])) if isinstance(d.get("pulls"), list) else 0,
                        "labels": len(d.get("labels", [])) if isinstance(d.get("labels"), list) else 0,
                        "path": os.path.relpath(path, BASE_DIR),
                    })
                except Exception:
                    pass
    return sorted(out, key=lambda x: x.get("captured", ""), reverse=True)


# -------------------- 筛选 --------------------

def filter_repos(repos, scope="all", keyword="", exclude=""):
    """scope: all / public / private。keyword、exclude 按逗号分隔。"""
    kws = [k.strip().lower() for k in keyword.split(",") if k.strip()]
    exs = [e.strip().lower() for e in exclude.split(",") if e.strip()]
    out = []
    for r in repos or []:
        name = (r.get("full_name") or r.get("name") or "").lower()
        if scope == "public" and r.get("private"):
            continue
        if scope == "private" and not r.get("private"):
            continue
        if kws and not any(k in name for k in kws):
            continue
        if any(e in name for e in exs):
            continue
        out.append(r)
    return out


# -------------------- 任务管理 --------------------

def get_job(jid):
    with _jobs_lock:
        j = _jobs.get(jid)
        return dict(j) if j else None


def list_jobs():
    with _jobs_lock:
        return [dict(j) for j in _jobs.values()]


def _log(job, level, msg):
    with _jobs_lock:
        job["log"].append({
            "t": datetime.now().strftime("%H:%M:%S"),
            "level": level,
            "msg": str(msg)[:400],
        })
        if len(job["log"]) > 300:
            job["log"] = job["log"][-300:]


def start_job(account, repos, token, options=None):
    """启动一个备份任务，返回 job_id。options: scope/keyword/exclude/concurrency/metadata/verify/mode"""
    options = options or {}
    jid = uuid.uuid4().hex[:10]
    selected = filter_repos(
        repos,
        scope=options.get("scope", "all"),
        keyword=options.get("keyword", ""),
        exclude=options.get("exclude", ""),
    )
    job = {
        "id": jid,
        "state": "running",
        "account": account.get("company") or account.get("platform") or "",
        "platform": account.get("platform", ""),
        "total": len(selected),
        "done": 0,
        "ok": 0,
        "failed": 0,
        "created": datetime.now().isoformat(timespec="seconds"),
        "finished": "",
        "results": [],
        "log": [],
        "options": {k: v for k, v in options.items() if k != "token"},
    }
    with _jobs_lock:
        _jobs[jid] = job
        if len(_jobs) > 50:
            oldest = sorted(_jobs.values(), key=lambda x: x.get("created", ""))[0]
            _jobs.pop(oldest.get("id"), None)

    t = threading.Thread(
        target=_run_job,
        args=(jid, account, selected, token, options),
        daemon=True,
    )
    t.start()
    return jid


def _run_job(jid, account, repos, token, options):
    job = _jobs[jid]
    concurrency = max(1, min(16, int(options.get("concurrency", 4) or 4)))
    do_meta = bool(options.get("metadata", False))
    do_verify = bool(options.get("verify", False))
    mode = options.get("mode", "auto")

    _log(job, "info", "开始备份 %d 个仓库（并发 %d）" % (len(repos), concurrency))

    lock = threading.Lock()

    def one(repo):
        name = repo.get("full_name") or repo.get("name") or "?"
        try:
            ok, action, detail = mirror_one(account, repo, token, mode=mode)
            item = {"repo": name, "ok": ok, "action": action, "detail": detail}
            if ok and do_meta:
                try:
                    mf = metadata_snapshot(account, repo, token)
                    item["meta"] = os.path.basename(mf)
                except Exception as e:
                    item["meta_err"] = str(e)[:120]
            if ok and do_verify:
                dest = _dest_path(account, repo)
                good, vdetail = fsck(dest)
                item["fsck"] = "通过" if good else vdetail
                item["refs"] = count_refs(dest)
            return item
        except Exception as e:
            return {"repo": name, "ok": False, "action": "error", "detail": str(e)[:200]}

    with ThreadPoolExecutor(max_workers=concurrency) as ex:
        futures = {ex.submit(one, r): r for r in repos}
        for fut in as_completed(futures):
            item = fut.result()
            with lock:
                job["done"] += 1
                if item.get("ok"):
                    job["ok"] += 1
                else:
                    job["failed"] += 1
                job["results"].append(item)
                _log(job, "ok" if item.get("ok") else "err",
                     "%s · %s · %s" % (item["repo"], item.get("action"), item.get("detail")))

    job["state"] = "done"
    job["finished"] = datetime.now().isoformat(timespec="seconds")
    summary = {
        "id": jid,
        "at": job["finished"],
        "account": job["account"],
        "platform": job["platform"],
        "total": job["total"],
        "ok": job["ok"],
        "failed": job["failed"],
        "options": job["options"],
    }
    with _jobs_lock:
        _history.append(summary)
        _save_history()
    _log(job, "info", "完成：成功 %d，失败 %d" % (job["ok"], job["failed"]))


def get_history():
    return list(reversed(_history))


def backup_stats():
    total_dirs = 0
    total_refs = 0
    for root, dirs, _files in os.walk(BACKUP_ROOT):
        for d in dirs:
            p = os.path.join(root, d)
            if d.endswith(".git") and _is_mirror(p):
                total_dirs += 1
                total_refs += count_refs(p)
    return {"mirrors": total_dirs, "refs": total_refs, "root": BACKUP_ROOT}


init()
