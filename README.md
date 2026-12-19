# CodeVault · 多平台代码仓库管理助手

一个**纯本地运行**的桌面工具，把分散在 GitHub、Gitee、GitLab、Bitbucket 等多个平台的仓库，收拢到一个界面里管理。

支持按公司分组隔离账号、一键查看全部仓库（含私密）、完整镜像备份、以及组内单向同步。数据只留在你自己的电脑上，token 全程从环境变量读取，不写进任何文件。

---

## 它能做什么

界面采用**图标式主界面**：一个首页用卡片图标汇总所有功能入口，点击即可进入对应模块，顶部导航可随时切换。

| 模块 | 说明 |
|------|------|
| **主界面** | 总览统计（账号/分组/镜像/备份次数）+ 8 个功能图标入口 |
| **多平台账号管理** | 一个界面管理多个平台、多家公司的账号，按公司分组，互不干扰 |
| **仓库总览** | 列出账号下全部仓库（公开 + 私密），支持筛选和搜索 |
| **镜像备份** | `git clone --mirror` 完整备份，第二次自动转增量；带 `git fsck` 完整性校验 |
| **组内同步** | 内容从某公司的主平台，单向 `push --mirror` 到同公司其他平台；严格禁止跨组 |
| **工具箱** | 恢复演练、元数据快照、备份/同步历史、分组管理 |
| **安全令牌策略** | token 从环境变量读取，不进命令行、不进 URL、不写日志，界面只显示脱敏值 |

---

## 为什么做这个

市面上的同类工具（Gitdeck、ghorg、gickup 等）要么只支持国际平台、不支持 Gitee；要么偏重备份运维、缺少多账号分组。CodeVault 的定位是：

- **极轻量**：后端纯 Python 标准库，零第三方依赖（桌面窗口用 pywebview）
- **国内平台友好**：Gitee、自建 GitLab、Gitea 都能纳入
- **多租户**：账号按公司分组，同步严格限定在组内，防止串组
- **隐私优先**：所有数据留在本机，不联网上传

---

## 快速开始

### 方式一：直接运行 exe（推荐）

1. 从 [Releases](https://github.com/zhibushi001/codevault/releases/latest) 下载 `CodeVault.exe`，放到任意文件夹
2. 双击运行，弹出独立桌面窗口
3. 首次运行会在 exe 旁边生成 `CodeVaultData` 文件夹，用于存放配置和备份

> 需要 Windows 10+ 和 Edge WebView2 运行时（Win10 1803+ 通常已自带）。

### 方式二：源码运行

需要 Python 3.8+ 和 [pywebview](https://github.com/r0x1a/pywebview)：

```bash
pip install pywebview
python 桌面版.py        # 桌面窗口
# 或
python server.py        # 浏览器版，访问 http://127.0.0.1:8765
```

---

## 配置 token（关键）

token **不要**填在界面里，也不要写进任何文件。请设置成 Windows 用户级环境变量：

```bash
setx COMPANY1_GITHUB_TOKEN "你的token"
```

命名规则建议 `公司_平台_TOKEN`，一家公司一个平台一个变量：

| 变量名 | 对应 |
|--------|------|
| `COMPANY1_GITHUB_TOKEN` | A 公司 GitHub |
| `COMPANY1_GITEE_TOKEN` | A 公司 Gitee |
| `COMPANY2_GITHUB_TOKEN` | B 公司 GitHub |

设置后**重启程序**。在界面里添加账号时，填对应的环境变量名即可。

各平台如何生成 token：

- **GitHub**：Settings → Developer settings → Personal access tokens → 勾 `repo`（读私密仓库必须）
- **Gitee**：设置 → 私人令牌 → 生成
- **GitLab**：User Settings → Access Tokens → 勾 `read_repository`
- **Bitbucket**：Settings → App passwords → 生成

---

## 使用流程

1. **添加账号**：填公司名、选平台、填环境变量名。同名公司自动归到一组。
2. **验证**：点卡片上的「验证」，确认 token 有效。
3. **查看仓库**：点「查看仓库」，列出该账号全部仓库。
4. **镜像备份**：切到「备份与镜像」标签，选账号、筛选范围、点开始。
5. **组内同步**：切到「组内同步」标签，选源账号 → 目标账号（自动限定同组）→ 开始。

> 注意：`push --mirror` 是强制覆盖，目标平台需预先存在同名仓库，且目标仓库里不要直接改代码。同步严格单向（主 → 从），不做双向。

---

## 安全说明

- token 从环境变量读取，通过临时 Git credential helper 传给 git，**不进命令行参数、不进 clone URL**
- 所有错误信息统一脱敏，`access_token=xxx` 会被屏蔽成 `access_token=***`
- 界面只显示脱敏后的 token（如 `ghp_****...****（40位）`）
- `accounts.json`、`backup_history.json` 等运行数据含账号信息，已加入 `.gitignore`，不会上传

---

## 项目结构

```
codevault/
├── 桌面版.py          # 桌面窗口启动器（pywebview）
├── server.py          # 本地 HTTP 服务 + 四平台 API 适配
├── backup.py          # 镜像备份核心
├── sync.py            # 组内同步核心
├── paths.py           # 统一路径管理（区分资源/数据目录）
├── index.html         # 前端界面
├── accounts.example.json  # 账号配置示例
├── 启动桌面版.bat      # Windows 一键启动（源码模式）
└── CodeVaultData/     # 运行时生成：账号配置、备份、历史、日志
```

---

## 许可

MIT License
