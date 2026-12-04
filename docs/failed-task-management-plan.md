# 失败任务管理实施方案

**目标** 让用户查明失败原因、重试未完成的材料、可靠取消运行中的任务，并批量归档旧记录。

**架构** Python 本地助手统一判定任务状态和可用操作，SQLite 持久化操作请求及结果。Chrome 弹窗与 CLI 复用同一规则。归档用独立的 `archived_at` 字段保留任务原有的执行状态。参见[失败任务管理软件流程与架构](failed-task-management-architecture.md)。

**技术栈** Python 3.10+ 标准库和 SQLite、Chrome Manifest V3、`unittest` 与 Node `node:test`。

## 操作规则

| 条件 | 用户可执行的操作 | 处理结果 |
| --- | --- | --- |
| 排队、执行中、等待浏览器 | 取消 | 撤队并撤销尚未确认交接的浏览器尝试。运行中的任务先显示「正在取消」，当前执行批次退出并收尾后显示「已取消」 |
| 正在取消 | 查看取消进度 | 重复提交返回原操作的最新结果。恢复请求返回「正在取消」，用户待取消完成后重新提交 |
| 失败、部分完成、中断、受阻 | 重试未完成项、查看处理建议 | 复用已校验的本地材料。需要页面、授权或空间时显示解决办法。有可运行工作时才能入队 |
| 已取消且原工单目录有效 | 恢复采集、归档 | 恢复时为需要重新下载的材料发放新尝试 ID，复用已登记且可校验的材料 |
| 原工单目录已退役 | 重新采集、归档 | 用户打开对应工单并提交新快照，创建关联旧记录的新任务 |
| 已停止且无待执行请求、活跃下载或待交接材料 | 归档 | 保留报告、证据、暂存和任务历史。从默认列表移至归档列表 |
| 已归档 | 移回列表 | 恢复原任务记录的可见性。用户可再选择重试 |

失败或部分完成的任务如仍有活跃工作，也提供取消。待交接材料由交接流程收尾，交接异常时登记为待人工核对，保留唯一副本并显示文件位置。永久删除任务记录与清理缓存均放在后续版本，需要先确定同一 Bug 的共享证据、待交接材料和迟到回执如何处理。

## 阶段一　统一操作规则并修复取消

涉及 `iwork_collector/{state,service,scheduler,native,cli}.py`、`extension/{popup,background}.mjs`、`extension/lib/task-panel.mjs`、`tests/test_cancel.py`、`tests/test_scheduler.py` 和 `tests/js/task-panel.test.mjs`。

- [ ] 先复现取消时点击恢复会留下未执行请求的故障。再覆盖排队任务刚被领取、工作进程刚退出、浏览器离线和同 Bug 另一任务正持锁的场景。
- [ ] 以 SQLite 中的请求状态为准。在同一短事务内核对当前 `run_id`、撤队、撤销尚未确认交接的下载尝试、清理待处理的重试并写入取消请求。调度领取、终态更新与回执处理都重新核对请求和批次。对已经进入发布提交阶段的文件，允许原批次收尾或在重启后按发布记录对账。
- [ ] 调度器确认进程身份和工单锁后完成取消。到达超时后复核当前批次、PID 及进程启动时间，只有确认归属的进程才可终止。浏览器离线时本地可结束取消，未完成的浏览器清理单独显示并在重连后处理。
- [ ] `cancel(job_id, operation_id)` 与 `resume(job_id, operation_id)` 返回 `operation_id`、`outcome` 和最新 `job` 摘要。操作重放按工作区、任务、动作及请求参数校验，返回同一操作的最新结果。为未传 `operation_id` 的旧调用保留原摘要响应。弹窗使用 `available_actions` 控制按钮，按任务 ID 展示操作结果。
- [ ] 运行 `PYTHONPATH=tests python3 -m unittest -v test_cancel test_scheduler test_native_integration` 和 `node --test tests/js/task-panel.test.mjs tests/js/background.test.mjs`。验收要求取消后队列和待恢复请求均为空，离线取消可结束，同 Bug 的另一任务不受影响，显式恢复只入队一次。

## 阶段二　按材料诊断和重试

涉及 `iwork_collector/{service,state}.py`、`extension/popup.mjs`、`extension/lib/bridge.mjs` 及现有服务和原生消息测试。

- [ ] 增加 `job_detail(job_id)`，按现有 `target_id` 汇总未完成材料，返回失败阶段、原因代码和下一步操作。区分网络中断、页面不可用、授权失效、空间不足和本地文件校验失败。旧记录按现有状态和结构化字段归类，原因无法确认时显示原脱敏错误摘要。
- [ ] `resume(job_id, operation_id, target_ids)` 支持重试所选目标，省略 `target_ids` 时处理全部可重试目标。先校验已登记的原包、暂存和待交接材料，复用有效副本。空间不足时保留阻塞状态。页面或授权失效时，提示用户打开对应 iWork 工单。
- [ ] 用 `refresh_sources(job_id, operation_id, snapshot)` 接收新页面快照。先校验工单编号和来源标识，再更新未完成材料的运行时地址和标签页绑定。快照内容发生变化时提示用户确认重新采集，并关联旧任务。重复提交动作只生成一个有效执行批次。
- [ ] 增加过期链接、标签页关闭、空间不足、已校验原包及用户只选一项重试的测试。运行 `PYTHONPATH=tests python3 -m unittest -v test_service test_service_review test_handoff test_native_integration` 和 `node --test tests/js/bridge.test.mjs tests/js/task-panel.test.mjs`。验收要求重试后继续显示每项结果，已成功材料的文件哈希保持一致，无有效来源时任务保持受阻且给出具体操作。

## 阶段三　可撤销的批量归档

涉及 `iwork_collector/{state,service,cli}.py`、`extension/{background,popup}.mjs`、`extension/lib/{bridge,task-panel}.mjs` 和 `tests/test_list_jobs.py`。

- [ ] 增加 `archive_jobs(job_ids, operation_id)` 和 `unarchive_jobs(job_ids, operation_id)`。按任务提交并返回各自结果。写入前复核队列、执行批次、下载及交接状态和待处理请求。还在活动的记录返回当前冲突原因，其他符合条件的记录仍可归档。
- [ ] `list_jobs(view, offset, limit)` 支持 `default` 和 `archived` 两个视图。在服务端筛选后分页。扩展缓存按工作区、视图及任务版本处理归档结果，提交成功即更新对应记录及选择状态。分页结果仅更新所请求的页。
- [ ] 归档任务命中相同快照时，采集接口返回归档记录并让用户选择移回列表或显式新建。新建结果关联旧任务。后台自动采集遇到归档记录时保持归档状态。旧库缺少 `archived_at` 时按未归档读取。
- [ ] 测试批量操作混合成功与冲突、归档中途收到迟到回执、离线重开、任务位于第二页、移回列表和同指纹重采集。运行 `PYTHONPATH=tests python3 -m unittest -v test_list_jobs test_deleted_workspace test_native_integration` 和 `node --test tests/js/bridge.test.mjs tests/js/task-panel.test.mjs tests/js/rows.test.mjs`。验收要求报告与证据文件保持原位，归档项可在离线归档视图找到，迟到回执和上一轮列表响应无法将它重新放回默认列表。

## 升级与联调

- [ ] 用合成旧库覆盖「原目录已删除」「部分完成且待重试」「正在取消」三类数据。迁移旧的取消与重试标记时按取消优先处理。升级只登记字段和操作状态，由用户决定归档范围。
- [ ] 运行 `python3 scripts/verify.py`。在有登录态的 Chrome 和 iWork 中分别验证过期链接后重试、运行中取消、批量归档后离线重开和移回列表。记录操作响应、最终状态及证据校验结果。
