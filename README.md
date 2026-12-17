# md-reader

一个面向个人 Markdown 知识库的极简只读网页阅读器（单文件 Python 服务，零前端构建依赖）。采用 Apple Human Interface Guidelines（macOS Split View / Safari Reader）风格设计，支持跨设备同步已读/星标/阅读进度、四层标签检索、双语文章视图切换与随机学习模式。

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

- `server.py`：单文件阅读器后端与嵌入式前端（Python 3.9+）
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
| `READER_TOKEN` | 访问令牌（Cookie 认证 / `?k=` / `POST /login`） | 启动时随机生成 |
| `STATE_FILE` | 跨设备阅读态 JSON 路径 | `./cache/reading-state.json` |
| `THUMB_CACHE` | 缩略图缓存目录 | `./cache/thumbs` |
| `BIND_ADDR` / `PORT` | 监听地址与端口 | `127.0.0.1` / `8787` |
| `SYNC_STATUS_FILE` | 外部同步状态 JSON 路径（可选） | 空 |
| `SYNC_TRIGGER_CMD` | 顶栏手动同步触发命令（可选） | 空 |

## 生产部署示例

```bash
scp server.py sync-onedrive.sh your-server:/opt/md-reader/
ssh your-server 'chmod 0755 /opt/md-reader/sync-onedrive.sh && sudo systemctl restart md-reader'
```

## 安全注意

- 访问令牌文件（如 `token.env` 或 `/etc/md-reader/token.env`）请设为 `0600` 权限，**严禁提交到 Git**；
- 登录接口内置单 IP 15 分钟 5 次失败限流。

## License

[MIT](LICENSE)
