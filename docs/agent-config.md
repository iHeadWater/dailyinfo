# 与外部调度 / 备份集成（可选）

如果只需要 Agent 查询、阅读简报内容，请使用[只读 MCP 接入说明](mcp.md)，其中提供固定 endpoint、个人 Bearer key 填写规则、Claude Code 的完整 JSON 示例和 Codex 的 TOML 示例。81 采用已生成内容的只读模式；内容生产由[独立采集任务](production.md)负责，不需要 Agent 配置采集或发布。

dailyinfo 自身**不依赖任何外部 agent 框架**。本文是给已经在用 [myopenclaw](https://github.com/OuyangWenyu/myopenclaw) 之类生态的用户的一份"开箱即用"说明。

如果你只想跑 dailyinfo，优先使用[生产部署](production.md)的自带调度 compose 栈；本文只适用于仍想外置调度的自定义部署。

---

## 为什么默认数据根是 `~/.myagentdata/dailyinfo/`

dailyinfo 把所有持久化数据（FreshRSS DB、conference SQLite、briefings、pushed 归档、publications、deliveries、state）放在用户目录下一个统一的子目录里：

```
~/.myagentdata/dailyinfo/
```

这只是一个**约定的默认值**，可以通过环境变量 `DAILYINFO_DATA_ROOT` 覆盖到任何位置。

之所以默认选这个路径，是为了让 myopenclaw 这类把整个 `~/.myagentdata/` 作为统一备份卷的 agent 生态可以**零配置**地接管备份。如果你不用 myopenclaw，这个路径对你而言只是一个普通目录。

验证当前生效的数据根：

```bash
uv run python -c "from scripts.paths import WORKSPACE_ROOT; print(WORKSPACE_ROOT)"
```

---

## 备份（如果你用 myopenclaw）

myopenclaw 的 `docker-compose.yml` 通常把 `~/.myagentdata/` 以只读方式挂进 `backup-cron` 容器：

```yaml
volumes:
  - ${HOME}/.myagentdata:/.myagentdata:ro
```

只要 dailyinfo 的数据根保持默认值，就会自动跟着这套备份流程被快照到云盘，**dailyinfo 这一侧不用做任何事**。
会议统计的按快照导出与只读镜像位于 `conference/stats/`，随整个数据根一起备份。

排查：

```bash
ls ~/.myagentdata/dailyinfo/                            # 数据是否存在
docker compose ps                                       # backup-cron 是否在跑（在 myopenclaw 项目目录里执行）
```

---

## 调度（如果你用 myopenclaw 的 hermes cron）

> 2026-11-07 起，生产调度已收回 dailyinfo 自己的容器栈（见[生产部署](production.md)）。本节只适用于仍然外置调度的自定义部署；迁移步骤见[切换记录](migration-selfhosted-scheduler-20261107.md)。

把下面这几条命令注册到 hermes cron（或你自己的等价机制）即可：

| Cron | Command | Purpose |
|------|---------|---------|
| `0 3 * * *`  | `dailyinfo run -p 3` | Pipeline 3：arXiv CS.AI |
| `30 3 * * *` | `dailyinfo run -p 5` | Pipeline 5：院所通知 |
| `45 3 * * *` | `dailyinfo run -p 4` | Pipeline 4：代码趋势 |
| `0 4 * * *`  | `dailyinfo run -p 1` | Pipeline 1：期刊论文 |
| `30 4 * * *` | `dailyinfo run -p 2` | Pipeline 2：AI 资讯 |
| `45 4 * * *` | `dailyinfo run -p 7` | Pipeline 7：政府/资助通知（canonical + MCP，不推 Discord） |
| `0 5 * * *`  | `dailyinfo run -p 6` | Pipeline 6：OpenReview 会议投稿 + 已启用的机构/领域统计快照（canonical `conference`，不推 Discord） |
| `30 5 * * *` | `dailyinfo push -c ai_news,code,resource` | 早间推送 |
| `0 6 * * *`  | `dailyinfo push -c papers` | 论文推送 |
| `0 7 * * *`  | `dailyinfo push -c arxiv` | arXiv 推送 |
| `30 7 * * *` | `dailyinfo push -c conference` | 会议速览推送 |
| `40 7 * * *` | `dailyinfo publish --sink web` | Web 发布（需要宿主 Node 22/npm/git） |

> macOS 默认不手写这条 cron：用仓库自带的宿主任务
> `./deploy/launchd/install-web-publish.sh`，它每天 07:40 执行同一条命令。

> 调度器只是"定时触发器"——它**不需要**理解 markdown 内容，**不需要**直接发 Discord。所有读取文件 + POST Discord 的逻辑都在 `scripts/push_to_discord.py`（纯 Python，无 AI 调用）。

### 幂等保证

`dailyinfo run` 和 `dailyinfo push` 都是幂等的，可以安全地重复触发：

- **`run`**：若某数据源今日已有非占位 briefing（`briefings/` 或 `pushed/` 任一目录），跳过抓取与 AI 调用，所以重试不会重复烧 token。
- **`push`**：若今天没有待推送文件，对应频道会收到一条"暂无新简报"提示，不会重复发已归档内容。

退出码语义（2026-09 更新）：`0` 表示本次至少处理了一份内容、且**没有源失败**；非零表示"没东西可干"、出错，或者**有源失败导致当天的简报不完整**。

某个源抓取或 AI 失败不再拖垮整个类别：已成功的部分照常进入 canonical 简报并发布到 Discord 与网站，失败的源会出现在末尾的 `Canonical publication gaps` 汇总行里，并让退出码非零。**所以非零现在是有意义的信号**，调度器可以把它当"需要看一眼"（此前建议忽略非零）。

注意两点：

- 部分发布在两端**看不出来**——网站上的那天就是少了那个源，没有任何标记。要确认完整性，只能看运行日志里的 `Canonical publication gaps` 行。
- 失败的条目**不会**被写进 seen 状态，所以下次运行会重新抓取并重试；但简报本身不会自动补跑。要补就 `dailyinfo resume -c <类别> -s <源名>`：只重跑这一个源、合并进当日简报、**只把新增片段补发到 Discord**，并让网站重新渲染。注意它只支持 `papers` / `ai_news` / `arxiv`（这三个类别的源是逐个跑的）；`code` / `resource` 是整类函数，用 `dailyinfo run --force all`，**并且当天要再跑一次 `dailyinfo push`**（以及 `dailyinfo publish --sink web`）——补进来的内容会被标记为待重发，但没有任何定时任务会替你发当天的。

---

## 手动触发（排错 / 临时运行）

```bash
dailyinfo run                      # 立即跑一次所有 pipeline（幂等，可重复触发）
dailyinfo run -f all               # 强制刷新今天所有数据源
dailyinfo run -p 1 -f arxiv_cs_ai  # 强制刷新单个源
dailyinfo conference-stats         # 生成会议统计快照与 canonical `conference` 简报
dailyinfo conference-stats --snapshot-date 2026-12-15   # 补跑指定快照日期
dailyinfo push                     # 立即推送今天已生成的 briefings
dailyinfo push -d 2026-04-22       # 补推指定日期的 briefings
dailyinfo status                   # 查看 briefings / pushed 的文件数
```

---

## Discord 频道映射

由 `.env` 配置，`push_to_discord.py` 启动时读取。每个分类一个变量：

```env
DISCORD_CHANNEL_PAPERS=...
DISCORD_CHANNEL_AI_NEWS=...
DISCORD_CHANNEL_CODE=...
DISCORD_CHANNEL_RESOURCE=...
DISCORD_CHANNEL_ARXIV=...
DISCORD_CHANNEL_CONFERENCE=...   # 未配置时回落到 AI_NEWS
```

缺失某一个时该分类会被跳过（WARN），不影响其他分类。

---

## Troubleshooting

### FreshRSS DB 找不到

`run_pipelines.py` 会打印 warning 并跳过 Pipeline 1 的 RSS 部分。排查：

```bash
docker compose ps                                        # FreshRSS 容器是否在跑
ls ~/.myagentdata/dailyinfo/freshrss/data/users/         # 用户目录是否存在
```

如果你的 FreshRSS 用户名和 `$USER` 不一致，在 `.env` 里设置 `FRESHRSS_USER`。

### 推送时没有今日文件

`dailyinfo push` 在 `briefings/{category}/` 里没有今日文件时，会向对应频道发一条"暂无新简报"提示并继续处理下一个分类，不算错误。

### 数据没被备份（仅 myopenclaw 用户）

- 确认 dailyinfo 写入的是 `~/.myagentdata/dailyinfo/`：
  ```bash
  uv run python -c "from scripts.paths import WORKSPACE_ROOT; print(WORKSPACE_ROOT)"
  ```
- 确认 myopenclaw 的 `backup-cron` 容器在跑（在 myopenclaw 项目目录执行 `docker compose ps`）
- 手动触发备份（在 myopenclaw 项目目录）：
  ```bash
  docker compose exec backup-cron /scripts/backup-all-docker.sh
  ```
