# iWork 多任务管理改进计划

**目标**　让用户可以定位每个工单卡在哪一步、恢复或停止任务，并在证据保存目录统一管理暂存文件与恢复缓存。

**架构**　沿用 Chrome 扩展、Python Native Messaging、SQLite 和按 Bug 加锁的机制。由本地助手统一维护任务状态、恢复点和操作结果，弹窗根据这些信息显示可执行操作。浏览器状态保留下载 ID、交接回执和离线摘要。

**实施顺序**　先恢复任务控制，再隔离浏览器交接，随后统一缓存。最后完善任务列表、诊断入口和升级回归。首版按当前仓库的 Linux、Python 3.10+、Chrome/Chromium 120+ 和标准库运行环境设计。

组件职责、状态机及接口约定见[软件架构与流程](multitask-management-architecture.md)。

## 现状与证据

| 问题 | 影响和证据 |
| --- | --- |
| 进程退出后仍显示处理中 | 临时工作区复现了无进程持锁时仍返回 `processing`。当前摘要主要取持久化状态和进度文件。工作进程启动后异常退出没有统一的异常收尾。`iwork_collector/service.py:108`、`iwork_collector/service.py:1032` |
| 取消和重试反馈不可靠 | 已有两个入口。临时工作区复现了持锁时取消直接报错，重试写请求后仍返回同一个 `processing`。阻塞下载或解压期间，用户难以判断请求是否已接收或何时执行。`iwork_collector/service.py:899`、`iwork_collector/service.py:921` |
| 一条错误回执可拖住其他任务 | 用模拟浏览器复现了未知旧回执被改成失败回执后再次遭拒，下一条正常任务回执一直留在队列。浏览器后台还将轮询、读列表和操作请求串行执行，而大文件交接在 Native 请求内复制并计算哈希。`extension/lib/bridge.mjs:58`、`extension/background.mjs:4`、`iwork_collector/service.py:870` |
| 下载重试存在串代风险 | 源码显示，重试会复用浏览器任务 ID 和下载路径，回执只有 `task_id` 和 `download_id`。需要回归验证旧下载迟到、取消时完成以及浏览器重启时的处理。`iwork_collector/service.py:540`、`extension/lib/bridge.mjs:52` |
| 缓存归属不一致 | SQLite、常规暂存和解压工作区已经在证据根目录的 `.iwork/`。恢复索引的默认路径仍在源码仓库下，本次检查该文件不存在。历史记录显示工程内验证产物曾占用约 35 GB，影响正式任务解压。`iwork_collector/service.py:42`、`iwork_collector/storage.py:139`、`docs/IMPLEMENTATION_STATUS.md:21` |
| 活跃任务可能消失，离线可能显示过期状态 | 当前先由助手截取最近写入的 50 条任务，再由浏览器给活跃任务排序。扩展缓存逐条追加，连接失败时回退旧数据，缺少逐条新鲜度和清理规则。`iwork_collector/service.py:991`、`extension/lib/bridge.mjs:27`、`extension/popup.mjs:41` |

## P0 任务异常可诊断、可恢复、可取消

主要文件为 `iwork_collector/service.py`、`iwork_collector/state.py`、`iwork_collector/native.py`、`iwork_collector/cli.py`、`extension/popup.mjs` 和 `extension/lib/progress.mjs`。

- [ ] 在 SQLite 保存每次执行的 `run_id`、启动和心跳时间、当前阶段、最近进展、失败原因及控制请求。按当前执行批次读取进度。用过期心跳加执行锁复核进程是否已经退出。心跳在线但进度长时间不变时按各阶段超时预算显示「长时间无进展」。钉钉下载和大包解压的正常等待时间纳入预算。
- [ ] 将重试和取消改为可持久化、可幂等的操作，先返回已受理状态。取消检查覆盖候选之间、下载、解压和发布边界。阻塞子进程采用有界等待和针对当前执行批次的终止机制。本地执行停止且未提交的浏览器尝试已撤销后确认取消。浏览器离线时单独显示「清理待完成」，重连后对账。发布记录先于取消提交时，收尾保留已校验材料。
- [ ] 把进程启动失败、异常退出、浏览器等待、磁盘不足、页面登录失效和材料部分成功写成结构化状态。任务摘要增加 `last_progress_at`、`blocking_reason` 和 `available_actions`。弹窗用当前状态给出「重试失败项」「继续处理已下载文件」「重新打开原工单」「取消任务」等对应入口，并显示操作受理和最终结果。
- [ ] 每个证据根由同一个本地调度器负责领取任务和回收名额。CLI 和 Native Host 统一入队，关闭弹窗后由调度器继续补位。首版默认运行一个本地工作进程，双并发通过验收后再提高默认值。同一 Bug 的写入串行，等待浏览器释放名额。先恢复已登记、已校验的文件，再由用户显式触发中断下载的重跑。
- [ ] 在 `tests/test_progress.py`、`tests/test_service.py` 和 `tests/test_native_integration.py` 增加用例。覆盖进程启动失败、终止进程后重开、阶段阻塞时请求取消、连续点击重试、同 Bug 并发、不同 Bug 补位，以及重试时复用暂存的原包。

**验收**　模拟进程退出后，列表将任务标为可恢复的中断。用户可以看到正在等待哪个环节，并执行对应操作。取消 A 时 B 继续推进。已发布材料的路径和哈希可核对。

## P0 浏览器下载和回执按任务隔离

主要文件为 `iwork_collector/service.py`、`iwork_collector/state.py`、`extension/background.mjs`、`extension/lib/bridge.mjs` 和 `extension/lib/helpers.mjs`。

- [ ] 为每次浏览器下载分配 `attempt_id`，将其纳入回执、扩展缓存键、下载目录和交接校验。由本地助手对「已处理」「旧尝试」「无效交接」「可重试故障」返回明确结果。重复回执可安全重放。终止或旧尝试的回执完成对账后标记归档，保留脱敏原因，随后处理其他任务。断连时保留未确认回执并退避重试。
- [ ] 将大文件校验和复制移入本地有界工作队列。Native 接口快速登记回执，在路径、尝试身份、哈希和持久化记录确认后清理浏览器中转副本。重启后重新处理已登记的交接。按任务轮转读取待下载项，对浏览器请求设并发上限。分开存储扩展摘要和待发回执，下载相关更新使用短时串行写入。将慢操作移出浏览器状态写入及证据目录全局锁的临界区。
- [ ] 在 `tests/js/bridge.test.mjs`、`tests/js/background.test.mjs` 和 `tests/test_native_integration.py` 验证旧回执在队首、重复完成通知、取消时下载恰好完成、重试后收到旧回执、浏览器重启及磁盘交接到一半时进程重启。

**验收**　A 的旧回执或大文件交接期间，B 可查询、可取消、可完成交接。旧尝试的文件不能覆盖新尝试的文件。浏览器离线重连后，每份材料最多发布一次。

## P0 工件全部归属证据保存目录

主要文件为 `iwork_collector/storage.py`、`iwork_collector/recovery.py`、`iwork_collector/service.py`、`iwork_collector/archives.py`、`scripts/verify.py` 和 `README.md`。

| 数据 | 规划位置 |
| --- | --- |
| 正式报告、原名证据、每单清单和历史 | `<证据根>/bug_<YYMMDD>_<编号>/` |
| 任务数据库、控制请求和进度 | `<证据根>/.iwork/` |
| 原包、交接副本和解压中间文件 | `<证据根>/.iwork/staging/<job_id>/`，细分到材料和执行批次 |
| 已校验的恢复索引和复用材料 | `<证据根>/.iwork/recovery/` |
| 本机验证输出和诊断导出 | 显式指定私有目录或临时目录。发布 ZIP 继续由打包命令输出到 `dist/` |
| Chrome 下载中转 | 浏览器配置的 Downloads 下 `iwork-collector/`，交接成功后清理登记副本 |

- [ ] 把恢复索引默认位置从源码 checkout 改到 `<证据根>/.iwork/recovery/catalog.json`，通过集中路径规则派生其他运行目录。将散落在共享暂存根里的解压工作目录纳入所属任务。扩展设置和 `doctor` 显示实际证据根目录、暂存位置及可用空间，详细用量由用户按需扫描。文档明确浏览器中转和长期存放位置。
- [ ] 提供旧恢复索引的显式导入与预览。只处理索引登记且核对来源、大小和哈希的数据。同盘优先使用现有硬链接策略，跨盘先估算空间，先写临时文件并校验，再切换索引。保留旧条目直到新索引验证成功。兼容显式设置的 `recovery_catalog`，显示其位置和导入方式。
- [ ] 提供按任务查看暂存和清理预览。只自动回收已提交且可重建的本工具中间文件。失败原包、活跃任务、尚未确认的浏览器交接和唯一副本继续登记保留。允许用户确认释放指定任务的可重下缓存，同时更新恢复状态。清理前复核受管根目录、符号链接、引用和任务锁。磁盘预算计入并发任务已预留的空间。
- [ ] 在 `tests/test_storage.py`、`tests/test_archives.py` 和 `tests/test_recovery.py` 增加自定义根、迁移中断、跨盘空间不足、过期缓存、活跃任务保护、重复导入及源文件保护用例。验证旧任务可以复用原暂存路径的文件，切换证据根时扩展回执按工作区隔离。用只读源码目录在临时根运行离线 demo，核对报告、数据库和运行缓存位置。

**验收**　将证据根改到另一块盘后，正式采集的持久化运行文件进入所选根目录。可在界面上查明哪个任务占用空间。导入中断后，原索引和文件仍然可读。

## P1 任务列表、异常详情与历史

主要文件为 `iwork_collector/service.py`、`iwork_collector/state.py`、`extension/popup.mjs`、`extension/lib/task-panel.mjs`、`extension/lib/rows.mjs` 和 `extension/lib/bridge.mjs`。

- [ ] 在服务端优先查询活跃、等待和异常任务，对完成历史分页，避免先截断再排序。支持按 Bug 编号筛选并展开单项材料详情，展示成功、失败、待浏览器及跳过的原因。按证据根和 Bug 标识确定当前任务。新快照带来的历史任务仍可查阅，忙碌时明确显示这次采集请求是否已登记。
- [ ] 离线摘要标记最后同步时间和不可执行的操作。重连后替换当前页摘要，按保留策略清理历史缓存及已经确认的下载记录。用户切换行时保留选择，动作状态按 `job_id` 和操作标记，避免旧响应覆盖另一个任务。支持复制脱敏的工单编号、任务 ID、阶段和错误摘要，详情入口指向该任务的记录。
- [ ] 在 `tests/js/task-panel.test.mjs`、`tests/js/rows.test.mjs` 和 `tests/test_service.py` 增加超过 50 条历史任务、离线重连、任务切换、旧响应、同 Bug 多次采集和部分成功的用例。

**验收**　列表中有 60 条完成记录时，较早创建的等待任务和异常任务仍能找到。离线时明确显示缓存时间。对一项任务的操作和反馈始终归属该项。

## 验证与升级

- [ ] 分阶段运行 `python3 -m unittest discover -s tests -p test_progress.py -v`、`python3 -m unittest discover -s tests -p test_service.py -v` 和 `node --test tests/js/bridge.test.mjs tests/js/background.test.mjs tests/js/task-panel.test.mjs tests/js/rows.test.mjs`。各阶段再运行对应的存储、恢复或 Native 集成测试。
- [ ] 用旧版数据库和待交接回执做升级测试，再运行 `python3 scripts/verify.py`。以兼容字段扩展状态，升级前备份用户任务数据库。扩展和本地助手用版本握手控制新操作，对旧回执完成核对后再切换至新尝试标识。验证降级后的清单和交接可回放。恢复备份前保留升级后的数据库、清单和暂存数据，方便核对升级后的新增任务。
- [ ] 用三个工单做联测。A 正常采集，B 在大包解压中终止并恢复，C 在关闭原标签后等待浏览器。再覆盖助手断连、磁盘空间不足、过期授权和迟到回执。验收记录包含状态变化、操作反馈、最终文件哈希和实际落盘位置。真实 iWork 与钉钉验证在有登录态的环境执行。
