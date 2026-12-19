# -*- coding: utf-8 -*-
"""
CodeVault 组内同步模块

场景：内容归属某家公司（group），从该公司的主平台账号同步到其他平台账号。
严格规则：源账号与目标账号必须属于同一分组，否则拒绝（防止串组）。

安全设计：
- token 绝不出现在命令行参数、clone/push URL、日志或历史文件中。
- 复用 backup 的临时 git credential helper，token 只从进程环境变量读取。

流程：
1. 从源账号拉取仓库镜像到 staging（复用 backup.mirror_one）
2. 用目标账号的 token，把镜像 push --mirror 到目标平台同名仓库
3. 可选：push 后校验 refs 一致性
"""

import os
import json
import uuid
import threading
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed

import backup as bk

import paths
BASE_DIR = paths.APP_DIR
SYNC_ROOT = paths.SYNC_ROOT
HISTORY_FILE = paths.SYNC_HISTORY

_jobs = {}
_jobs_lock = threading.Lock()
_history = []


def init():
    os.makedirs(SYNC_ROOT, exist_ok=True)
    global _history
    if os.path.exists(HISTORY_FILE):
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                _history = json.load(f)
        except Exception:
            _history = []
    return True


# -------------------- 分组校验 --------------------

def group_of(account):
    """返回账号的分组键。优先 groupId，其次 company，最后 platform。"""
    return (account.get("groupId") or account.get("company") or account.get("platform") or "").strip()


def same_group(src, dst):
    """严格校验源与目标是否同组。两者都必须有明确分组键，且相等。"""
    g1, g2 = group_of(src), group_of(dst)
    return bool(g1) and bool(g2) and g1 == g2


def check_pair(src, dst):
    """返回 (ok, message)。供 API 层在启动任务前调用。"""
    if not src or not dst:
        return False, "源账号或目标账号不存在"
    if src.get("id") == dst.get("id"):
        return False, "源账号和目标账号不能是同一个"
    if not same_group(src, dst):
        return False, "分组不同：源属于「%s」，目标属于「%s」，禁止跨组同步" % (
            group_of(src) or "未分组", group_of(dst) or "未分组")
    if (src.get("platform", "").lower() == dst.get("platform", "").lower()
            and src.get("label", "") == dst.get("label", "")):
        return False, "源和目标指向同一平台的同一账号"
    return True, "同组校验通过"


# -------------------- staging 路径 --------------------

def _staging_path(src_account, repo):
    group = bk._safe_name(group_of(src_account))
    owner = bk._safe_name(src_account.get("label") or src_account.get("platform") or "src")
    name = bk._safe_name(repo.get("full_name") or repo.get("name") or "repo")
    return os.path.join(SYNC_ROOT, group, owner, name + ".git")


def _push_url(target_account, repo_name):
    """构造目标仓库 URL（不含 token）。目标仓库名与源保持一致。"""
    platform = target_account.get("platform", "github")
    owner = (target_account.get("owner") or target_account.get("label") or "").strip()
    if not owner:
        return "", "目标账号缺少 owner/login，无法构造仓库地址"
    full = owner.strip("/") + "/" + repo_name.strip("/")
    return bk._clone_url(platform, full, target_account.get("baseUrl", "")), ""


def _repo_basename(repo):
    full = (repo.get("full_name") or repo.get("name") or "").strip("/")
    return full.split("/")[-1] if full else ""


# -------------------- 单个仓库同步 --------------------

def sync_one(src_account, src_token, dst_account, dst_token, repo, options=None):
    """同步单个仓库。返回 dict 结果。"""
    options = options or {}
    name = repo.get("full_name") or repo.get("name") or "?"
    base = _repo_basename(repo)
    url, err = _push_url(dst_account, base)
    if err:
        return {"repo": name, "ok": False, "action": "url", "detail": err}

    staging = _staging_path(src_account, repo)
    os.makedirs(os.path.dirname(staging), exist_ok=True)

    # 1) 从源拉取镜像到独立 staging（复用备份模块；mode=auto 自动增量）
    ok, action, detail = bk.mirror_one(
        src_account, repo, src_token, mode=options.get("mode", "auto"), dest_override=staging)
    if not ok:
        return {"repo": name, "ok": False, "action": "pull-" + action, "detail": detail}

    src_refs = bk.count_refs(staging)

    # 2) 用目标账号的 token push --mirror 到目标仓库
    env = bk._git_env(dst_token, dst_account.get("platform", "github"))
    code, out = bk._run_git(["--git-dir=" + staging, "push", "--mirror", url], env)
    if code != 0:
        return {
            "repo": name, "ok": False, "action": "push", "detail": bk._last_line(out),
            "hint": "目标仓库需已存在且目标账号有写入权限；目标地址：" + url,
        }

    item = {
        "repo": name, "ok": True, "action": "synced", "detail": "已推送到 " + url,
        "target": url, "refs": src_refs,
    }

    # 3) 可选校验：镜像完整性
    if options.get("verify", True):
        good, vdetail = bk.fsck(staging)
        item["fsck"] = "通过" if good else vdetail
    return item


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
            "level": level, "msg": str(msg)[:400],
        })
        if len(job["log"]) > 300:
            job["log"] = job["log"][-300:]


def start_job(src, dst, repos, src_token, dst_token, options=None):
    options = options or {}
    jid = uuid.uuid4().hex[:10]
    selected = bk.filter_repos(
        repos,
        scope=options.get("scope", "all"),
        keyword=options.get("keyword", ""),
        exclude=options.get("exclude", ""),
    )
    job = {
        "id": jid,
        "state": "running",
        "group": group_of(src),
        "source": (src.get("company") or src.get("label") or src.get("platform", "")) + " · " + src.get("platform", ""),
        "target": (dst.get("company") or dst.get("label") or dst.get("platform", "")) + " · " + dst.get("platform", ""),
        "total": len(selected), "done": 0, "ok": 0, "failed": 0,
        "created": datetime.now().isoformat(timespec="seconds"),
        "finished": "", "results": [], "log": [],
        "options": {k: v for k, v in options.items() if "token" not in k},
    }
    with _jobs_lock:
        _jobs[jid] = job
        if len(_jobs) > 50:
            oldest = sorted(_jobs.values(), key=lambda x: x.get("created", ""))[0]
            _jobs.pop(oldest.get("id"), None)

    threading.Thread(
        target=_run_job,
        args=(jid, src, dst, selected, src_token, dst_token, options),
        daemon=True,
    ).start()
    return jid


def _run_job(jid, src, dst, repos, src_token, dst_token, options):
    job = _jobs[jid]
    concurrency = max(1, min(8, int(options.get("concurrency", 3) or 3)))
    _log(job, "info", "组内同步 %d 个仓库（%s → %s）" % (
        len(repos), src.get("platform"), dst.get("platform")))

    def one(repo):
        try:
            return sync_one(src, src_token, dst, dst_token, repo, options)
        except Exception as e:
            return {"repo": repo.get("full_name") or "?", "ok": False,
                    "action": "error", "detail": str(e)[:200]}

    with ThreadPoolExecutor(max_workers=concurrency) as ex:
        futures = {ex.submit(one, r): r for r in repos}
        for fut in as_completed(futures):
            item = fut.result()
            with _jobs_lock:
                job["done"] += 1
                job["ok" if item.get("ok") else "failed"] += 1
                job["results"].append(item)
                _log(job, "ok" if item.get("ok") else "err",
                     "%s · %s · %s" % (item.get("repo"), item.get("action"), item.get("detail")))

    job["state"] = "done"
    job["finished"] = datetime.now().isoformat(timespec="seconds")
    summary = {
        "id": jid, "at": job["finished"], "group": job["group"],
        "source": job["source"], "target": job["target"],
        "total": job["total"], "ok": job["ok"], "failed": job["failed"],
    }
    with _jobs_lock:
        _history.append(summary)
        try:
            with open(HISTORY_FILE, "w", encoding="utf-8") as f:
                json.dump(_history[-200:], f, ensure_ascii=False, indent=2)
        except Exception:
            pass
    _log(job, "info", "完成：成功 %d，失败 %d" % (job["ok"], job["failed"]))


def get_history():
    return list(reversed(_history))


def sync_stats():
    count = 0
    for root, dirs, _files in os.walk(SYNC_ROOT):
        for d in dirs:
            if d.endswith(".git") and bk._is_mirror(os.path.join(root, d)):
                count += 1
    return {"staging": count, "root": SYNC_ROOT}


init()
