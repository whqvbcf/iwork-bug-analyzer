# 失败任务管理软件流程与架构

任务服务统一计算可用操作。弹窗与 CLI 根据相同的任务状态提交取消、材料重试和归档。SQLite 记录任务与操作状态，证据根目录承载报告、正式证据和暂存材料。

参见[失败任务管理实施方案](failed-task-management-plan.md)和[多任务管理总体架构](multitask-management-architecture.md)。

## 组件职责

```mermaid
flowchart LR
    Popup[Chrome 弹窗] --> Bridge[扩展后台]
    Bridge -->|任务操作与浏览器回执| Service[本地助手与任务服务]
    CLI[CLI] --> Service
    Service <--> DB[(SQLite 任务与操作记录)]
    Scheduler[调度器] <--> DB
    Scheduler --> Worker[采集进程]
    Worker <--> DB
    Browser[Chrome 下载] <--> Bridge
    Browser --> Downloads[下载中转目录]
    Downloads --> Worker
    Worker --> Evidence[证据目录与报告]
```

| 组件 | 职责 |
| --- | --- |
| `extension/popup.mjs`、`extension/lib/task-panel.mjs` | 选中任务后展示材料详情、允许的操作和阻塞原因。提交时绑定任务 ID 与操作 ID |
| `extension/background.mjs`、`extension/lib/bridge.mjs` | 传递操作，按工作区缓存摘要。浏览器下载和回执走独立队列，状态查询和取消可在下载等待时返回 |
| `iwork_collector/service.py`、`state.py`、`native.py`、`cli.py` | 校验操作与作用范围，原子登记状态变更。以稳定的原因代码向界面和 CLI 返回结果 |
| `iwork_collector/scheduler.py` 与采集进程 | 领取可执行任务、复核进程身份、收尾取消。继续使用工单锁保护同一 Bug 的材料发布和报告 |

## 状态与持久化

| 记录 | 增量字段与约束 |
| --- | --- |
| 任务 | 延用 `job_id`、`bug_id`、`current_run_id` 和 `status`。增加 `archived_at`、`previous_job_id`，保留 `workspace_deleted`。状态、动作、阻塞原因或可见性变化时递增 `revision` |
| 执行批次 | 记录 `run_id`、PID、进程启动时间、结束结果与心跳。采集进程的发布和终态更新校验当前批次 |
| 材料目标及来源 | `target_id` 表示要取得的材料，候选来源保留各自的候选 ID。记录失败阶段、原因代码、脱敏摘要和最后一次结果。重试按 `target_id` 选择，允许同一目标在原有候选来源间回退 |
| 浏览器下载尝试 | 用工作区、浏览器任务、尝试 ID 和已分配的下载 ID 匹配回执。记录尝试是否已发给扩展、是否撤销及撤销确认。撤销待确认信息保留到扩展确认，即使任务已经开始新的尝试 |
| 操作请求 | 以工作区与 `operation_id` 定位，记录动作、规范化请求摘要、目标任务、进度和结果。重发同一请求查询原操作。相同 ID 配上不同任务、动作或参数时返回冲突 |

`captured` 和 `queued` 在界面显示「排队中」，`processing` 显示「执行中」。`partial` 表示已有部分产出，`blocked` 表示当前需要用户处理。已有产出和材料阻塞原因可同时显示。归档只改变可见性，已取消和已归档是两个独立的概念。

服务根据队列、当前批次、浏览器尝试和待处理操作计算 `available_actions`。还有工作在推进时允许取消。停止后的异常任务提供重试。退役任务提供重新采集入口。归档前检查所有活动引用，已归档任务可移回列表。请求到达后，服务按当时的记录再次校验动作。

## 接口约定

| 接口 | 请求与结果 |
| --- | --- |
| `ping` | 返回工作区 ID 和支持的任务操作。扩展据此启用对应功能，变更类请求携带已确认的 `workspace_id` |
| `list_jobs(view, offset, limit)` | `view` 取 `default` 或 `archived`。服务先筛选再分页，返回 `jobs`、`total`、`offset`、`limit`。摘要包含 `job_id`、`status`、`revision`、`archived_at`、`available_actions` 和阻塞原因 |
| `job_detail(job_id)` | 返回任务摘要和 `targets`。材料项包含 `target_id`、名称、状态、失败阶段、原因代码、脱敏摘要和建议动作 |
| `cancel(job_id, operation_id)` | 返回操作结果及最新任务摘要。排队任务可直接完成取消，活跃批次先进入 `cancelling` |
| `resume(job_id, operation_id, target_ids)` | 可省略 `target_ids` 以处理全部可重试目标。指定目标时先核对全部 ID 归属，再按目标返回结果，登记可执行的工作 |
| `refresh_sources(job_id, operation_id, snapshot)` | 校验工单和材料身份后刷新运行时来源。快照内容有变化时返回 `snapshot_changed`，界面提供重新采集入口 |
| `capture` | 相同快照命中归档时返回归档摘要。用户确认新建时提交新快照、旧任务 ID 和操作 ID，服务创建关联任务 |
| `archive_jobs(job_ids, operation_id)`、`unarchive_jobs(job_ids, operation_id)` | 批量操作按任务提交，返回每条操作结果和最新摘要。中断后用同一 ID 续办尚未处理的条目 |
| `operation_status(operation_id)` | 查询已登记操作的结果及最新任务摘要。适用于取消收尾、批量恢复显示和请求响应丢失 |

新增操作响应包含 `operation_id`、`outcome`、`reason_code` 和任务摘要。`outcome` 取 `accepted`（已持久化并等待执行）、`completed`、`blocked` 或 `conflict`。批量和材料操作另带 `items` 明细。未传 `operation_id` 的旧 `cancel` 和 `resume` 调用保持原任务摘要格式。

## 取消与并发控制

```mermaid
sequenceDiagram
    participant U as 弹窗或 CLI
    participant S as 任务服务
    participant D as SQLite
    participant W as 调度器与采集进程
    U->>S: cancel(job_id, operation_id)
    S->>D: 撤队、撤销尝试、清理待重试请求、登记取消
    alt 当前批次需要收尾
        S-->>U: accepted / cancelling
        W->>D: 复核批次和发布记录，登记结束
        U->>S: operation_status(operation_id)
        S-->>U: completed / cancelled
    else 队列撤销后已停止
        S-->>U: completed / cancelled
    end
```

1. 取消事务与调度领取、回执登记和新发布意图共用 SQLite 写入顺序。若取消先提交，阻止新领取、新发布及已撤销尝试的正常回执。若发布意图先提交，当前批次完成该次发布或由调度器对账。事务中只处理记录，复制、哈希、网络与进程等待在事务外执行。
2. 取消时移除已登记但尚未执行的重试。`cancelling` 期间收到恢复请求，返回 `blocked` 和 `cancel_in_progress`，队列保持原状。服务重启后先对账旧取消请求。显式恢复在取消结束后用新操作 ID 提交。
3. 对正在运行的任务，先由工作进程在检查点退出。超时后，调度器核对该任务的当前批次与进程启动时间，对确认归属的进程执行有界终止。批次已退出并完成发布对账后，在工单锁下提交 `cancelled`。同 Bug 的其他任务保留各自的队列与进程。
4. 浏览器离线时允许本地完成取消或删除。已分发并撤销的尝试保留撤销记录。扩展重连后按尝试身份停止下载，并通过 `cancel_ack` 确认下载已停止。助手按撤销记录清理该次尝试的受管中转文件，成功后清除撤销记录。路径校验或删除失败时保留待清理状态，后续轮询会重试。取消前已登记的有效交接仍可恢复。
5. 事务提交后唤醒调度器。若助手在提交与唤醒之间退出，下次助手启动、浏览器轮询或任务操作时检查已提交的队列和未完成的取消，恢复调度。重复唤醒由现有调度器锁处理。

## 材料诊断与恢复

| `reason_code` | 界面操作 |
| --- | --- |
| `network_interrupted` | 重试该材料 |
| `page_unavailable`、`authorization_expired` | 打开对应工单并刷新来源，然后发起重试 |
| `insufficient_disk` | 显示证据根目录、所需空间和可用空间，以便用户处理后重试 |
| `evidence_needs_review` | 显示登记的文件位置和校验问题，保留原件待核对 |
| `unknown` | 展示脱敏错误摘要，旧任务缺少原因代码时使用此项 |

1. 用户先查询目标列表，再选择全部可重试项或特定目标。服务登记选中的目标范围，保留已完成目标和未选目标的状态。只有通过前置检查或可执行本地校验的目标会被排队。调度器领取时将重试范围交给当前批次。
2. 采集进程先查已发布材料、已校验暂存和已登记的浏览器交接，再按现有来源优先级补取缺件。需要重新下载时生成新 `attempt_id`。如果没有可用来源，记录对应阻塞原因并更新任务摘要。
3. 刷新来源时核对同一工单、快照指纹及稳定的材料标识。指纹相同且来源匹配时更新未完成材料的运行时地址与页面绑定，原任务保留。快照内容变化或原工作区目录已经退役时，用户提交新快照创建关联任务。签名地址和页面凭据保存在本地私有运行状态，摘要、缓存和操作历史只写脱敏信息。

## 批量归档与离线列表

1. 批量操作展开为逐任务事务。每项重新确认无排队、无当前运行批次、无待执行请求、无活跃下载或未完成交接，然后设置 `archived_at` 并递增 `revision`。浏览器尚未确认撤销时返回该条阻塞原因。失败的交接在采集进程确认停止后登记结果和文件位置，供用户查询。
2. 扩展按 `workspace_id` 保存任务摘要，以 `job_id` 与 `revision` 合并数据。归档或移回成功时先更新本地摘要，再刷新对应页。旧版本摘要和切换工作区前发出的列表响应均不应用。归档视图与默认视图各自保留页缓存，已加载任务的可见性由最新 `archived_at` 决定。离线时显示缓存时间并禁用变更操作。
3. 只有归档记录命中相同指纹时，返回最新的匹配记录及可用操作。如果已有同指纹的未归档任务，复用该任务。用户选择「移回列表」时保留原任务 ID，选择「重新采集」时创建关联任务。自动采集保留归档记录的可见性。报告、证据、暂存和历史继续可查。

## 升级与验证

- 缺少 `archived_at` 的记录按未归档读取。迁移旧请求时以取消为先，结合批次和工单锁校验后补齐状态。原目录已退役的任务进入可重新采集或归档的状态。
- 用合成工作区验证领取与取消同时提交、助手重启时重试请求残留、浏览器离线取消、重复回执以及同 Bug 任务互不影响。
- 验证按项重试、过期地址刷新和工单内容变化。核对已成功材料哈希、报告以及暂存文件位置。
- 验证批量归档部分成功、离线查阅、第二页和旧列表响应、归档后同指纹采集。运行 `python3 scripts/verify.py`，并在有登录态的 Chrome 和 iWork 中验证关键路径。
