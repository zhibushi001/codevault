# -*- coding: utf-8 -*-
"""
CodeVault - 多平台代码仓库管理助手
本地后端服务：仅用 Python 标准库，无任何第三方依赖。
token 从环境变量读取，绝不明文写入配置文件或返回给前端。
"""

import os
import re
import json
import uuid
import webbrowser
import threading
import urllib.request
import urllib.error
import urllib.parse
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse

_TOKEN_PATTERN = re.compile(r"(access_token=)[^&\s\"']+", re.I)


def _scrub(text):
    """脱敏 URL 查询参数中的 token，避免随错误信息泄漏到前端或日志。"""
    return _TOKEN_PATTERN.sub(r"\1***", str(text)) if text else text

import paths
BASE_DIR = paths.APP_DIR
CONFIG_FILE = paths.CONFIG_FILE
INDEX_FILE = paths.INDEX_FILE
PORT = 8765

import backup as bk
import sync as sy

PLATFORMS = ["github", "gitee", "gitlab", "bitbucket"]

# 兼容旧数据：账号若无 groupId，用 company 归一化为分组
def _norm_groups(cfg):
    groups = cfg.get("groups")
    if not isinstance(groups, list):
        groups = []
    seen = {g.get("id") for g in groups if isinstance(g, dict)}
    for a in cfg.get("accounts", []):
        gid = a.get("groupId")
        if not gid:
            gid = "g_" + bk._safe_name(a.get("company") or a.get("platform") or "default")
            a["groupId"] = gid
        if gid not in seen:
            groups.append({"id": gid, "name": a.get("company") or gid})
            seen.add(gid)
    cfg["groups"] = groups
    return cfg

# -------------------- 工具函数 --------------------

def load_config():
    if not os.path.exists(CONFIG_FILE):
        return {"accounts": []}
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"accounts": []}


def save_config(cfg):
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


def ensure_seed_account():
    """首次运行时预置已验证的账号。网页版与桌面版共用，避免两处逻辑不一致。
    桌面版/网页版都调用它，保证 groupId/owner 等字段齐全。"""
    cfg = load_config()
    if not cfg.get("accounts"):
        cfg["groups"] = [{"id": "g_chiyou", "name": "驰佑"}]
        cfg["accounts"] = [{
            "id": uuid.uuid4().hex[:10],
            "groupId": "g_chiyou",
            "company": "驰佑",
            "platform": "github",
            "envVar": "COMPANY1_GITHUB_TOKEN",
            "label": "zhibushi001",
            "owner": "zhibushi001",
            "baseUrl": "",
        }]
        save_config(cfg)
    return cfg


def get_token(env_var):
    return os.environ.get(env_var, "").strip()


def mask_token(token):
    if not token:
        return "（环境变量未设置）"
    if len(token) <= 12:
        return token[:2] + "***" + token[-2:] + "（%d 位）" % len(token)
    return token[:8] + "..." + token[-4:] + "（%d 位）" % len(token)


def http_get(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    req.add_header("User-Agent", "CodeVault/1.0")
    req.add_header("Accept", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            raw = resp.read().decode("utf-8", "replace")
            data = json.loads(raw) if raw.strip() else {}
            return {
                "ok": True,
                "status": resp.status,
                "data": data,
                "scopes": resp.headers.get("X-OAuth-Scopes", ""),
            }
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            data = json.loads(raw)
        except Exception:
            data = {"message": raw[:300]}
        if isinstance(data, dict) and "message" in data:
            data["message"] = _scrub(data["message"])
        return {"ok": False, "status": e.code, "data": data, "scopes": ""}
    except Exception as e:
        return {"ok": False, "status": 0, "data": {"message": _scrub(str(e))}, "scopes": ""}


def http_get_pages(url, headers=None, per_page=100, max_pages=20, list_key=None):
    """分页拉取列表直到不足一页或达到上限。返回 (合并列表, 最后一次响应)。
    list_key: 响应为 dict 时列表所在的键（如 Bitbucket 的 values）。"""
    items = []
    last = {"ok": False, "status": 0, "data": {"message": "未发起请求"}, "scopes": ""}
    for page in range(1, max_pages + 1):
        sep = "&" if "?" in url else "?"
        r = http_get(url + sep + "page=%d" % page, headers)
        last = r
        if not r["ok"]:
            return items, r
        data = r["data"]
        if isinstance(data, list):
            batch = data
        elif isinstance(data, dict) and list_key:
            batch = data.get(list_key, [])
        else:
            batch = []
        items.extend(batch)
        if len(batch) < per_page:
            break
    return items, last


# -------------------- 各平台 API --------------------

def platform_call(platform, action, token, base_url=""):
    """统一入口：返回 (ok, username, repos_or_error, scopes)"""
    p = platform.lower()
    if p == "github":
        h = {"Authorization": "Bearer " + token}
        if action == "verify":
            r = http_get("https://api.github.com/user", h)
            return r["ok"], r["data"].get("login"), None, r
        else:
            items, r = http_get_pages(
                "https://api.github.com/user/repos?per_page=100&type=all&sort=updated", h)
            repos = []
            for x in items:
                repos.append(normalize_repo({
                    "name": x.get("name"),
                    "full_name": x.get("full_name"),
                    "private": bool(x.get("private")),
                    "language": x.get("language"),
                    "updated": (x.get("updated_at") or "")[:10],
                    "url": x.get("html_url"),
                    "description": x.get("description"),
                }))
            return r["ok"], None, repos, r

    elif p == "gitee":
        base = "https://gitee.com/api/v5"
        if action == "verify":
            r = http_get(base + "/user", {"Authorization": "token " + token})
            if not r["ok"]:
                r = http_get(base + "/user?access_token=" + urllib.parse.quote(token))
            return r["ok"], r["data"].get("login"), None, r
        else:
            # Gitee 支持把 access_token 放在 header，避免 token 出现在 URL 里
            q = "?per_page=100&visibility=all"
            h = {"Authorization": "token " + token}
            items, r = http_get_pages(base + "/user/repos" + q, h)
            if not r["ok"]:
                # header 方式不被支持时回退到 query 参数（错误信息已脱敏）
                q = "?access_token=%s&per_page=100&visibility=all" % urllib.parse.quote(token)
                items, r = http_get_pages(base + "/user/repos" + q)
            repos = []
            for x in items:
                repos.append(normalize_repo({
                    "name": x.get("name"),
                    "full_name": x.get("full_name"),
                    "private": bool(x.get("private")),
                    "language": x.get("language"),
                    "updated": (x.get("updated_at") or x.get("pushed_at") or "")[:10],
                    "url": x.get("html_url"),
                    "description": x.get("description"),
                }))
            return r["ok"], None, repos, r

    elif p == "gitlab":
        root = (base_url or "https://gitlab.com").rstrip("/")
        h = {"PRIVATE-TOKEN": token}
        if action == "verify":
            r = http_get(root + "/api/v4/user", h)
            return r["ok"], r["data"].get("username"), None, r
        else:
            items, r = http_get_pages(
                root + "/api/v4/projects?membership=true&per_page=100&order_by=updated_at", h)
            repos = []
            for x in items:
                vis = x.get("visibility", "public")
                repos.append(normalize_repo({
                    "name": x.get("name"),
                    "full_name": x.get("path_with_namespace"),
                    "private": vis == "private",
                    "language": None,
                    "updated": (x.get("last_activity_at") or x.get("updated_at") or "")[:10],
                    "url": x.get("web_url"),
                    "description": x.get("description"),
                }))
            return r["ok"], None, repos, r

    elif p == "bitbucket":
        h = {"Authorization": "Bearer " + token}
        if action == "verify":
            r = http_get("https://api.bitbucket.org/2.0/user", h)
            return r["ok"], r["data"].get("username") or r["data"].get("nickname"), None, r
        else:
            items, r = http_get_pages(
                "https://api.bitbucket.org/2.0/repositories?role=member&pagelen=100&sort=-updated_on",
                h, per_page=100, list_key="values")
            repos = []
            for x in items:
                link = (x.get("links", {}).get("html", {}) or {}).get("href")
                repos.append(normalize_repo({
                    "name": x.get("name"),
                    "full_name": x.get("full_name"),
                    "private": bool(x.get("is_private")),
                    "language": x.get("language"),
                    "updated": (x.get("updated_on") or "")[:10],
                    "url": link,
                    "description": x.get("description"),
                }))
            return r["ok"], None, repos, r

    return False, None, None, {"ok": False, "data": {"message": "不支持的平台: " + str(platform)}}


def normalize_repo(d):
    return {
        "name": d.get("name") or "",
        "full_name": d.get("full_name") or d.get("name") or "",
        "private": bool(d.get("private")),
        "language": d.get("language") or "—",
        "updated": d.get("updated") or "—",
        "url": d.get("url") or "",
        "description": d.get("description") or "",
    }


# -------------------- HTTP 服务 --------------------

_status_cache = {}  # id -> {"state": valid/invalid, "user": ..., "time": ...}


class Handler(BaseHTTPRequestHandler):

    def log_message(self, fmt, *args):
        pass  # 静默日志

    def _send(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self):
        with open(INDEX_FILE, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length).decode("utf-8", "replace") if length else "{}"
        try:
            return json.loads(raw)
        except Exception:
            return {}

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            return self._send_html()

        cfg = _norm_groups(load_config())
        if path == "/api/accounts":
            out = []
            for a in cfg["accounts"]:
                token = get_token(a.get("envVar", ""))
                st = _status_cache.get(a["id"], {})
                out.append({
                    "id": a["id"],
                    "groupId": a.get("groupId", ""),
                    "company": a.get("company", ""),
                    "platform": a.get("platform", ""),
                    "envVar": a.get("envVar", ""),
                    "label": a.get("label", ""),
                    "owner": a.get("owner", ""),
                    "baseUrl": a.get("baseUrl", ""),
                    "tokenSet": bool(token),
                    "masked": mask_token(token),
                    "status": st.get("state", "unknown"),
                    "user": st.get("user", ""),
                })
            return self._send({"ok": True, "accounts": out, "groups": cfg.get("groups", [])})

        if path == "/api/groups":
            return self._send({"ok": True, "groups": cfg.get("groups", [])})

        if path == "/api/platforms":
            return self._send({"ok": True, "platforms": PLATFORMS})

        # ---- 备份相关 GET ----
        if path == "/api/backup/jobs":
            return self._send({"ok": True, "jobs": bk.list_jobs()})
        if path == "/api/backup/history":
            return self._send({"ok": True, "history": bk.get_history()})
        if path == "/api/backup/stats":
            return self._send({"ok": True, **bk.backup_stats()})
        if path == "/api/backup/metadata":
            return self._send({"ok": True, "items": bk.list_metadata()})

        # ---- 同步相关 GET ----
        if path == "/api/sync/jobs":
            return self._send({"ok": True, "jobs": sy.list_jobs()})
        if path == "/api/sync/history":
            return self._send({"ok": True, "history": sy.get_history()})
        if path == "/api/sync/stats":
            return self._send({"ok": True, **sy.sync_stats()})

        return self._send({"ok": False, "message": "not found"}, 404)

    def do_POST(self):
        path = urlparse(self.path).path
        data = self._body()
        cfg = _norm_groups(load_config())

        if path == "/api/accounts/add":
            env_var = data.get("envVar", "").strip()
            if not env_var:
                return self._send({"ok": False, "message": "环境变量名不能为空"})
            company = data.get("company", "").strip()
            gid = data.get("groupId", "").strip() or ("g_" + bk._safe_name(company or "default"))
            acct = {
                "id": uuid.uuid4().hex[:10],
                "groupId": gid,
                "company": company,
                "platform": data.get("platform", "github").strip().lower(),
                "envVar": env_var,
                "label": data.get("label", "").strip(),
                "owner": data.get("owner", "").strip(),
                "baseUrl": data.get("baseUrl", "").strip(),
            }
            if not any(g.get("id") == gid for g in cfg["groups"]):
                cfg["groups"].append({"id": gid, "name": company or gid})
            cfg["accounts"].append(acct)
            save_config(cfg)
            return self._send({"ok": True, "account": acct})

        if path == "/api/groups/add":
            name = data.get("name", "").strip()
            if not name:
                return self._send({"ok": False, "message": "分组名称不能为空"})
            gid = "g_" + bk._safe_name(name)
            if any(g.get("id") == gid for g in cfg["groups"]):
                return self._send({"ok": False, "message": "该分组已存在"})
            cfg["groups"].append({"id": gid, "name": name})
            save_config(cfg)
            return self._send({"ok": True, "group": {"id": gid, "name": name}})

        if path == "/api/accounts/delete":
            aid = data.get("id", "")
            cfg["accounts"] = [a for a in cfg["accounts"] if a["id"] != aid]
            save_config(cfg)
            _status_cache.pop(aid, None)
            return self._send({"ok": True})

        # ---- 备份相关 POST ----
        if path == "/api/backup/start":
            aid = data.get("id", "")
            acct = next((a for a in cfg["accounts"] if a["id"] == aid), None)
            if not acct:
                return self._send({"ok": False, "message": "账号不存在"})
            token = get_token(acct.get("envVar", ""))
            if not token:
                return self._send({
                    "ok": False,
                    "message": "环境变量 %s 未设置或为空" % acct.get("envVar"),
                })
            # 先拉取该账号的仓库清单（公开 + 私密）
            ok, _user, repos, raw = platform_call(
                acct.get("platform", "github"), "repos", token, acct.get("baseUrl", "")
            )
            if not ok or not repos:
                msg = (raw.get("data") or {}).get("message") or "无法读取仓库清单"
                return self._send({"ok": False, "message": "读取仓库失败：%s" % msg})
            options = {
                "scope": data.get("scope", "all"),
                "keyword": data.get("keyword", ""),
                "exclude": data.get("exclude", ""),
                "concurrency": data.get("concurrency", 4),
                "metadata": bool(data.get("metadata", False)),
                "verify": bool(data.get("verify", True)),
                "mode": data.get("mode", "auto"),
            }
            jid = bk.start_job(acct, repos, token, options)
            return self._send({"ok": True, "jobId": jid, "selected": len(bk.filter_repos(
                repos, options["scope"], options["keyword"], options["exclude"]))})

        if path == "/api/backup/job":
            jid = data.get("jobId", "")
            job = bk.get_job(jid)
            if not job:
                return self._send({"ok": False, "message": "任务不存在"})
            return self._send({"ok": True, "job": job})

        if path == "/api/backup/verify":
            # 对某个已备份仓库做恢复演练（fsck + refs 计数）
            name = data.get("repo", "")
            company = data.get("company", "")
            platform = data.get("platform", "github")
            acct = {"company": company, "platform": platform}
            # 从元数据或仓库名重建 dest 路径
            if "/" in name:
                repo = {"full_name": name, "name": name.split("/")[-1]}
            else:
                repo = {"full_name": name, "name": name}
            dest = bk._dest_path(acct, repo)
            good, detail = bk.fsck(dest)
            return self._send({
                "ok": good,
                "message": detail,
                "refs": bk.count_refs(dest),
                "dest": os.path.relpath(dest, BASE_DIR),
            })

        # ---- 同步相关 POST ----
        if path == "/api/sync/start":
            sid = data.get("sourceId", "")
            tid = data.get("targetId", "")
            src = next((a for a in cfg["accounts"] if a["id"] == sid), None)
            dst = next((a for a in cfg["accounts"] if a["id"] == tid), None)
            # 服务端强制分组校验：防止前端绕过
            okpair, msg = sy.check_pair(src, dst)
            if not okpair:
                return self._send({"ok": False, "message": msg})
            src_token = get_token(src.get("envVar", ""))
            dst_token = get_token(dst.get("envVar", ""))
            if not src_token:
                return self._send({"ok": False,
                    "message": "源环境变量 %s 未设置" % src.get("envVar")})
            if not dst_token:
                return self._send({"ok": False,
                    "message": "目标环境变量 %s 未设置" % dst.get("envVar")})
            okv, _u, repos, raw = platform_call(
                src.get("platform", "github"), "repos", src_token, src.get("baseUrl", ""))
            if not okv or not repos:
                m = (raw.get("data") or {}).get("message") or "无法读取源仓库清单"
                return self._send({"ok": False, "message": "读取源仓库失败：%s" % m})
            options = {
                "scope": data.get("scope", "all"),
                "keyword": data.get("keyword", ""),
                "exclude": data.get("exclude", ""),
                "concurrency": data.get("concurrency", 3),
                "verify": bool(data.get("verify", True)),
                "mode": data.get("mode", "auto"),
            }
            jid = sy.start_job(src, dst, repos, src_token, dst_token, options)
            selected = len(bk.filter_repos(repos, options["scope"], options["keyword"], options["exclude"]))
            return self._send({"ok": True, "jobId": jid, "selected": selected,
                               "group": sy.group_of(src)})

        if path == "/api/sync/job":
            jid = data.get("jobId", "")
            job = sy.get_job(jid)
            if not job:
                return self._send({"ok": False, "message": "任务不存在"})
            return self._send({"ok": True, "job": job})

        if path in ("/api/verify", "/api/repos"):
            aid = data.get("id", "")
            acct = next((a for a in cfg["accounts"] if a["id"] == aid), None)
            if not acct:
                return self._send({"ok": False, "message": "账号不存在"})
            token = get_token(acct.get("envVar", ""))
            if not token:
                return self._send({
                    "ok": False,
                    "message": "环境变量 %s 未设置或为空，请先在系统中配置并重启本程序" % acct.get("envVar"),
                })

            action = "verify" if path == "/api/verify" else "repos"
            ok, user, repos, raw = platform_call(
                acct.get("platform", "github"), action, token, acct.get("baseUrl", "")
            )

            if action == "verify":
                if ok:
                    _status_cache[aid] = {"state": "valid", "user": user or ""}
                    return self._send({
                        "ok": True,
                        "user": user,
                        "message": "连接成功",
                        "scopes": raw.get("scopes", ""),
                    })
                else:
                    _status_cache[aid] = {"state": "invalid", "user": ""}
                    msg = (raw.get("data") or {}).get("message") or "验证失败"
                    return self._send({"ok": False, "message": "HTTP %s - %s" % (raw.get("status"), msg)})
            else:
                if ok:
                    total = len(repos)
                    priv = sum(1 for r in repos if r["private"])
                    return self._send({
                        "ok": True,
                        "repos": repos,
                        "company": acct.get("company", ""),
                        "platform": acct.get("platform", ""),
                        "total": total,
                        "private": priv,
                    })
                else:
                    msg = (raw.get("data") or {}).get("message") or "读取失败"
                    return self._send({"ok": False, "message": "HTTP %s - %s" % (raw.get("status"), msg)})

        return self._send({"ok": False, "message": "not found"}, 404)


def main():
    ensure_seed_account()

    try:
        server = HTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        print("端口 %d 已被占用，服务可能已在运行。" % PORT)
        print("如果桌面窗口已打开，直接用它即可；或关闭占用该端口的程序后重试。")
        return
    url = "http://127.0.0.1:%d/" % PORT
    print("CodeVault 已启动: " + url)
    print("按 Ctrl+C 关闭")
    threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已关闭")
        server.shutdown()


if __name__ == "__main__":
    main()
