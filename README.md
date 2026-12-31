# md-reader

一个面向个人 Markdown 知识库和按需登记的项目文档的只读网页阅读器（Python 服务，零前端构建依赖）。采用 Apple Human Interface Guidelines（macOS Split View / Safari Reader）风格设计，支持跨设备同步已读/星标/阅读进度、四层标签检索、双语文章视图切换与随机学习模式。

## 核心特性

- **Apple HIG 风格界面**：
  - 浅色 / 护眼 / 深色三套语义色主题，毛玻璃单层顶栏与原生分段控制器；
  - 桌面端 macOS Split View（左侧固定/可折叠导航栏 + 右侧圆角分组卡片），移动端单行自适应与筛选抽屉；
  - 鲜明的已读 / 未读视觉区隔、整卡点击下钻（支持 `Cmd`/`Ctrl`/中键新标签打开）、卡片标签一键直滤。
- **随机学习模式（`/random`）**：
  - 自动继承当前首页视角、主题、标签或关键词范围，从未读文章中均匀随机抽取；
  - 阅读页顶栏「下一篇」（快捷键 `N`）与文末「标为已读，随机下一篇 / 跳过，换一篇」闭环。
- **大知识库检索与四层标签体系**：
  - 支持 `00-收件箱` + 多主题一级目录、增量文件索引缓存、空格分词 `AND` 全文检索与高亮；
  - 支持体裁（`genre`）、核心议题（`tags`）、高频实体（`entities`）与项目合集聚合筛选，无 120 篇截断限制。
- **长文与双语阅读体验**：
  - 右侧悬浮目录（桌面端）与目录抽屉（移动端）、原图灯箱与缩略图懒加载、代码块一键复制；
  - 双语文章支持「双语（中文置顶） / 仅看中文 / 仅看原文」三段切换，目录与灯箱同步联动。
- **跨设备阅读态同步与只读安全**：
  - 文章目录严格只读，通过 `GET/POST /api/state`（LWW 合并）跨设备同步已读、星标与滚动进度；
  - 令牌认证 + 1 年 HttpOnly Cookie + 登录失败限流，内置自定义 SVG / ICO / Apple Touch Icon。

## 设计边界（Non-Goals）

本项目定位为轻量只读阅读器，刻意保持克制：
- 不做通用网盘浏览器或多书架动态挂载；
- 不做在线编辑、删文或写回云端（内容维护交由上游工具链完成）。

## 按需登记项目文档

在任意项目终端里运行。以下别名仅在当前 shell 生效；也可以用 `python3 ~/Vibecoding/md-reader/reader.py` 代替 `reader`。

```bash
alias reader='python3 "$HOME/Vibecoding/md-reader/reader.py"'
reader register . --dry-run       # 预览当前目录，不写清单
reader register "学习手册.html"    # 订阅所在目录当层，返回该文档入口
reader register .                 # 或直接订阅当前目录，返回项目入口
reader list                       # 查看所有登记项和直达路径
reader unregister "学习手册.html"  # 排除该文档，其他文档继续自动发现
reader unregister .               # 停止订阅整个目录，不影响独立登记的子目录
```

- **范围变化**：只要登记过一个文件，其所在目录当层现有和新增的 `.md`、`.html`、`.htm`（单份 ≤ 20 MiB）都会显示，旧版清单同样适用。升级前先核对同层文档是否允许共享。不递归、不跟随符号链接，不收隐藏路径、受保护目录、`AGENTS.md`、`CLAUDE.md`。禁止订阅整个允许根目录；直接位于该根的文件只登记单份。
- 默认只在本机生效。CLI 和服务使用相同的 `READER_PROJECT_ROOT`（默认主目录）和 `READER_PROJECTS_FILE`（默认 `cache/projects.txt`）。清单接受旧版相对文件路径、新版以 `/` 结尾的目录行，以及 `-` 加制表符和相对路径的排除行。用 CLI 维护，勿手动删除索引。只授予可信操作者写权限。
- **固定链接**：本机按文件系统标识、OneDrive 按文件 ID 识别同目录改名，不用文件内容猜测。列表保留首次发现时的链接。改名无需撤销再登记。删除重建、跨目录移动或更换存储后端不保证延续。撤销后旧链接失效；重新开放被排除的文件请明确 `register` 该文件，重新订阅整个目录不会清除已有单份排除。
- 本机刷新页面或执行 `list` 时发现变化，索引保存在运行用户的 `~/.cache/md-reader/`；CLI 和本机服务宜使用同一用户。云端每次成功拉取将索引 `.reader-cache` 连同镜像原子切换。索引保留历史链接和已撤销的 ID，应随镜像备份。对升级前已改名、能核实归属的旧书签，可在一次 `pull` 时加 `--restore-link <旧相对路由> <现相对路由>`，仅接受同项目内未被占用或撤销的链接。
- 登录后从首页「项目文档」或 `/projects` 进入。文件按父目录分组，不向知识库索引、搜索和随机学习添加项目目录。文档直链首次登录后回到原文；可用 `READER_BASE_URL` 设置不带认证参数的 HTTPS 站点地址，未设置时输出相对路径。
- 项目 Markdown 使用阅读器排版。自包含 HTML 在隔离的 iframe 中执行内联脚本，支持目录、搜索和勾选。常用 `localStorage` 方法按文档隔离，最多保存 64 Ki 字符，仅限当前浏览器。不要依赖外部资源、相对附件、后端接口或跨设备同步交互状态。只登记可信文档，目录批量登记前先预览。

### 可选：把已登记的 OneDrive 文档送到另一台 Reader

只有在确认材料允许同步、且两端完成配置后使用。默认不联网、不改知识库同步任务。**登记成功不代表手机已可访问**。

1. 在登记端将 `READER_PROJECT_ROOT` 设为对应的 OneDrive 根目录，`READER_PROJECTS_FILE` 设为该根下的 `_Reader/projects.txt`（知识库之外），再执行登记。OneDrive 同步的是原项目和一份路径清单，不另建文档正本。本地其他目录不会因此上传。
2. 接收端由同步用户执行 `python3 reader.py pull onedrive: /srv/clippings/projects`，指定与登记端相匹配的 rclone 根和**独立的专用缓存**。使用已有 `RCLONE_CONFIG` / `RCLONE_BIN` 配置。只列举已订阅目录的当层文件，按筛选清单拉取（单次文档传输上限 128 MiB）。远端需提供 `rclone lsjson` 文件 ID。成功后切换 `current` 并清理上一份受管缓存；清单缺失、无效或传输失败保留原缓存。
3. 接收端 Reader 使用 `READER_PROJECT_ROOT=/srv/clippings/projects/current/files` 和 `READER_PROJECTS_FILE=/srv/clippings/projects/current/projects.txt`，确保同步用户与 Reader 共享只读组权限。不要将缓存放到 `MD_ROOTS` 下。
4. 新增、修改和撤销均在清单及原件同步后、下次 `pull` 成功时在线生效。撤销全部请保留空清单，不要删除清单。确认手机登录后能从直链打开；撤销并拉取后，旧链接应返回 404。本仓库不自动安装定时器，也不把写入权限交给网页。

## 推荐部署架构

```text
OneDrive: 知识库/ ──(rclone --onedrive-delta 单向只读)──▶ /srv/clippings/kb/ (mdsync 写入)
                                                               │
                                                            只读隔离
                                                               ▼
浏览器 ──(http://<your-host>:8081/)──▶ md-reader.service (mdreader 低权用户)
                                          ├─ 状态持久化：/var/lib/mdreader/reading-state.json
                                          └─ 仅可经 sudoers 触发 systemctl start --no-block md-reader-sync.service
```

- **`mdsync`（无登录用户）**：独占 `rclone.conf`（`0600`），通过 `sync-onedrive.sh` 与 systemd timer 定时单向拉取 `.md` 与常见配图（≤20MB），带远端非空安全探测与 `--max-delete` 保护。
- **`mdreader`（无登录用户）**：对知识库目录严格只读，仅对缩略图缓存目录与阅读态 JSON 文件可写。

## 文件说明

- `server.py`：阅读器后端与嵌入式前端（Python 3.9+）
- `reader.py`：项目文档登记、授权清单读取与可选的接收端拉取，和 `server.py` 一同部署
- `sync-onedrive.sh`：OneDrive 单向增量同步脚本（基于 `rclone`）
- `test_server.py`：索引、标签、双语渲染、分页、随机学习与 `/api/state` 自动化测试

## 本地运行与测试

```bash
# 运行全部单元测试
python3 -m unittest -v test_server.py

# 启动本地服务
READER_TOKEN="your-secret-token" \
MD_ROOTS="kb:知识库=$HOME/path/to/your-kb" \
python3 server.py
```

### 常用环境变量

| 变量 | 说明 | 默认值 |
| --- | --- | --- |
| `MD_ROOTS` | 知识库根目录，格式 `key:label=path` | `kb:知识库=~/Library/CloudStorage/OneDrive-个人/知识库` |
| `READER_PROJECT_ROOT` | 项目文档相对路径的解析根，不扫描整个根 | 当前用户主目录 |
| `READER_PROJECTS_FILE` | 项目登记清单 | `./cache/projects.txt` |
| `READER_BASE_URL` | CLI 输出直链时使用的 HTTPS 站点 | 空 |
| `READER_TOKEN` | 访问令牌（Cookie 认证 / `?k=` / `POST /login`） | 启动时随机生成 |
| `STATE_FILE` | 跨设备阅读态 JSON 路径 | `./cache/reading-state.json` |
| `THUMB_CACHE` | 缩略图缓存目录 | `./cache/thumbs` |
| `BIND_ADDR` / `PORT` | 监听地址与端口 | `127.0.0.1` / `8787` |
| `SYNC_STATUS_FILE` | 外部同步状态 JSON 路径（可选） | 空 |
| `SYNC_TRIGGER_CMD` | 顶栏手动同步触发命令（可选） | 空 |

## 生产部署示例

```bash
scp server.py reader.py your-server:/opt/md-reader/
ssh your-server 'sudo systemctl restart md-reader'
```

## 安全注意

- 访问令牌文件（如 `token.env` 或 `/etc/md-reader/token.env`）请设为 `0600` 权限，**严禁提交到 Git**；
- 登录接口内置单 IP 15 分钟 5 次失败限流。

## License

[MIT](LICENSE)
