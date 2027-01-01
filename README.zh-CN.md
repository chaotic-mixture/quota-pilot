# QuotaPilot 0.2 · 本地额度调度器

**当前为影子模式。** 程序只回答下一段能否推荐、预算还剩多少、重启后是否需要先对账。
它不启动模型、不接管 Persistent、不购买或冻结积分，也不能限制其他客户端的消耗。
前台观察器只读取状态，不安装后台服务。

[English](README.md) · [原始设计讨论](docs/design-discussion.zh-CN.md) · [验证记录与边界](docs/validation.zh-CN.md)

## 一分钟试用

在项目目录使用 Python 3.11 以上版本，无第三方依赖。以下命令离线运行，不需要登录。

    python pilot.py demo
    python pilot.py demo --file examples/resume.json --trace
    python pilot.py compare
    python -m unittest -v

- [基础演示](demo.json) 用 0%、5%、10%、15% 四档红线独立记账。剩 12 点、红线 5 点、缓冲 2 点，可用 5 点。8 点的编译段放不下，允许补位时推荐 3 点的审查段。
- [双窗口接续](examples/resume.json) 演示短窗口先刷新、周窗口权限未知、模拟暂停回执、进程重启和结算后的新读数。接续只在模拟中可验证。
- [策略比较](scenarios.json) 覆盖按时、提前和延迟重置。加 `--trace` 可逐步查看读数、理由和缺口。数字来自模拟，不能据此推算真实花费或节省。

## 在本机配置

使用可信、已登录、能在 PATH 中找到的 Codex。Windows 优先查找原生 `codex.exe`。先看不含别名的汇总，再生成本地文件。重定向会覆盖同名文件，已有队列不要重新初始化。

    python pilot.py inspect --summary
    python pilot.py inspect > snapshot.local.json
    python pilot.py init --snapshot snapshot.local.json > queue.local.json

`inspect` 通过独立 app-server 查询当前账号可见的本地索引和额度。最多 10 页，每页 50 条，默认交互来源，不包含归档。服务可能访问账号接口，进程内响应可能有私人文本。输出仅保留别名、窗口、权限、状态和适配器能力。项目优先采用服务分配的 projectId，缺失时使用工作目录，二者均转换为别名。别名为 SHA-256 的前 16 个十六进制字符，仍可关联。不要上传配置、快照、账本或原始会话。

`init` 生成的项目全部禁用，任务队列为空。若已知原始会话 ID，可在本地终端用下列命令交互输入，匹配快照中的项目和会话别名。不要把原始 ID 写入命令行、配置或聊天。

    python pilot.py identify --snapshot snapshot.local.json

编辑 `queue.local.json` 的 `config`。仅启用自己选定的项目，在 `threads` 中只保留授权的会话别名。按实际窗口填写每段成本。下面是单周窗口的示意配置，需替换别名。每段的验收条件和停止点由用户定义，观察器不执行其中的文字。

```json
{
  "config": {
    "account": "ACCOUNT_ALIAS",
    "windows": {"codex": [10080]},
    "floor": 10, "margin": 2, "pending": {}, "backfill": false, "effort": "medium",
    "projects": [
      {"project": "PROJECT_ALIAS", "enabled": true, "priority": 70,
       "threads": ["THREAD_ALIAS"],
       "overrides": {"THREAD_ALIAS": {"priority": 85, "effort": "low"}}}
    ],
    "jobs": [
      {"id": "review-01", "project": "PROJECT_ALIAS", "thread": "THREAD_ALIAS",
       "approved": true, "origin": "manual", "state": "queued",
       "acceptance": "列出这一份补丁的审查结论", "stop": "仅审查一次，修改文件前停止",
       "cost": {"codex:10080": 3}}
    ]
  }
}
```

- 任务段、会话覆盖项、项目默认值依次决定优先级和强度。优先级为 0 至 100，越高越优先，同级按输入顺序。强度只参与估算和展示。项目可省略 `threads` 清单，此时仍逐项要求项目匹配和显式批准。
- 撤销批准用 `approved: false`。禁用项目或将会话覆盖项设为 `enabled: false` 会移出候选。任一段设为 `state: "manual_stop"` 时，该会话所有段都停止推荐。已有预留仍要人工对账。这些设置不会中断正在运行的任务。
- Tab 仅支持手工录入。设置 `origin: "tab"`、`approved: true`、`tab_approved: true` 及未来的 `expires_at`，单位为 Unix 秒。到期、撤销、会话移出项目或不在清单内均不推荐。建议源发生变化时请主动撤销，本程序不读取 Tab 界面。
- 正在观察的工作可标为 `state: "running"`。同一账号一次只能跟踪一个运行段。会话必须明确为 active，若配置了 task 代号也必须匹配。已承诺的消耗计入 pending，cost 只估算下一个增量。此时不推荐新段。若任一窗口放不下，checkpoint.advice 会显示 `stop_at_checkpoint` 并列出窗口，否则显示 `observe`。这只是建议，状态不明时 HOLD。
- `pilot_paused` 标签本身不能证明已经暂停。模拟适配器先匹配上一条停止建议，再核实原状态、账号、项目、会话、任务、额度原因、窗口、断点和成功回执。新快照还须确认仍处于同一次暂停，才能优先接续。真实 Codex 适配器只观察。

## 查看决策与对账

每个账号使用一个独立的本地 SQLite 文件，所有进程指向同一路径。查看实时状态前先更新快照。观察器每轮自行读取，默认 300 秒，最短 60 秒。去掉 `--once` 可持续前台观察，按 Ctrl+C 退出。

    python pilot.py inspect > snapshot.local.json
    python pilot.py plan --file queue.local.json --snapshot snapshot.local.json --db pilot.db
    python watch.py queue.local.json --db pilot.db --once
    python pilot.py history --db pilot.db --limit 10

| 结果 | 含义和处理 |
|---|---|
| PROPOSE | 只推荐一个任务段。按 segment 在本地配置核对验收条件和停止点。reserve 为估计成本，after 为扣除估计成本后的可用余量。 |
| WAIT | 预算不足或已有跟踪中的运行段。查看 shortfalls 的逐窗口缺口和 checkpoint 的断点建议。 |
| HOLD | 证据缺失、矛盾、过期或权限不可用。先核查 reason，不能手改快照放行。 |
| IDLE | 没有合适的段。excluded 会列出被排除的段和原因。未启用任何工作时跳过服务读取。 |
| RECONCILE | 账本仍有未结段。核对 outstanding，不能自动重试。 |

`notLoaded`、`resting`、活动、未知或错误状态均不作为空闲。即使桌面会话正在工作，独立服务也可能只看到 `notLoaded`。此时会排除该会话。缺少项目归属、重复会话、分页截断也不能作为授权依据。

只有需要模拟占用时才运行以下命令。先核对预留的段，确认结果后再将最后一条命令里的示例 ID 换成实际 ID 执行。

    python pilot.py reserve --file queue.local.json --snapshot snapshot.local.json --db pilot.db
    python pilot.py history --db pilot.db
    python pilot.py settle --db pilot.db --segment review-01

只有返回 `reserved: true` 才写入了这次预留。结算会永久退休该段 ID，下一次需要严格晚于结算时刻的新快照。崩溃后先查账本，不能靠重开进程或更换数据库清空占用。
`plan` 和 `watch` 带 `--db` 时核对预留并记录决策，不占用任务。省略时是无账本预览，无法排除已完成或未结段。观察器只打印变化。程序异常或数据文件不可读一律按 HOLD 处理。

## 预算、缓冲与检查频率

逐窗口以百分点计算。**可用余量 = 剩余 − 红线 − 尚未反映的承诺 − 缓冲 − 机动保留**。每个窗口都放得下才推荐。禁止把短窗口和周窗口相加，购买积分不计入预算。账号、桶和窗口必须完全匹配，快照年龄为 0 到 60 秒，重置时间仍在未来，没有已知限额阻断，且 `ordinaryUsageAllowed` 明确为 true。读到 100% 或收到预告都不能代替权限。

- `floor` 可选 0、5、10、15，`margin` 至少 1 点。`pending` 按窗口填未反映金额，例如 `{"codex:10080": 2}`。也可用 `{"codex:10080": {"points": 2, "reflected": true}}` 表示已在读数中反映，避免重复扣减。由用户核对，程序不猜测归因。
- 成本取配置值与最近 50 个可归因样本的最近秩 P95 两者中较大值。单段可填 `isolated: {"codex:10080": [2,3]}`。跨段样本见下方，只有模型、实际强度、工作类型和窗口一致且明确隔离的样本才会使用。样本按时间从旧到新，先单段再共享。P95 不能保证最高消耗。
- `backfill: true` 允许较小的已批准段补位。否则首选段放不下就等待。默认尽快推荐，不依赖预测。
- 以下均为可选的 `config` 字段。动态缓冲取最低缓冲与“取整误差 + 停止开销 + 最近 50 次读数延迟和并发偏差的 P95”中较大值。机动保留示例平时留 4 点，距**快照中的实际窗口到期时间**不足或等于一小时才释放 2 点，红线不变。

```json
{
  "samples": [
    {"model": "example", "effort": "low", "work_type": "review",
     "isolated": true, "cost": {"codex:10080": 4}}
  ],
  "risk": {"codex:10080": {"rounding": 0.5, "stop": 0.5, "drift": [1, 2, 3]}},
  "flex": {"codex:10080": {"hold": 4, "release": 2, "within_seconds": 3600}}
}
```

`forecast` 默认关闭，只能把轮询缩短到 60 秒。可填 `announcement`（预告的 Unix 秒时间戳），或 `last_reset`（上次实际到账时间）、`intervals`（已结束的可比间隔，秒）、`horizon`（默认 86400 秒）、`threshold`（默认 0.5）。只在间隔严格长于已等待时间的样本中计算未来一段时间内结束的比例。没有可比样本就保持常规频率。预告和预测都不能释放机动保留或提高预算。

## 从 0.1 迁移

保留原账本，先备份。用新快照核对项目别名、会话和所有窗口。为已批准任务补齐 `acceptance` 和 `stop`，为 Tab 补齐有效期。旧版非空账本没有账号记录，仅在人工确认归属后执行一次 `python pilot.py bind --file queue.local.json --db pilot.db`。该操作保留旧预留和已结段。新账本在首次有效决策时绑定账号。

[可选 Skill](skills/quota-pilot/SKILL.md) 只帮助已获授权的任务定义验收和断点。调度本身不需要模型。
