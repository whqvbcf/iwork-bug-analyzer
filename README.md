# iWork 本地证据采集

从已登录的 iWork 工单页面采集正文、评论、附件与图片，结合钉钉群文件检索，在本地生成 `bugreport.md`。后续 Agent 从报告中的相对路径读取证据并分析根因。

本文介绍安装、操作与恢复；组件、状态、数据流见[系统架构](docs/architecture.md)。

```text
~/iwork_space/bug_261111_123456/
├── bugreport.md
├── attachments/          # iWork 附件及其解压结果
│   ├── 原始日志名.txt
│   └── 复现视频.mp4
├── 设备日志/             # 座舱日志包解压结果
├── files/                # 仅用于同名冲突，文件仍保留原名
└── .iwork/               # 快照、清单、OCR、来源与历史报告
```

目录格式为 `bug_<YYMMDD>_<数字Bug编号>`，日期为首次采集的本地日期。同一 Bug 补采使用同一个目录，旧报告存入 `.iwork/history/`。升级后自动把旧格式目录迁移为新格式，保留原日期、证据和任务进度。同名不同内容放入来源子目录，已有文件不覆盖；用户自己选取的原始文件不会被删除。

## 快速验证

要求 Linux、Python 3.10+、Chrome/Chromium 120+。Python 核心无需第三方依赖，扩展无需 npm 构建。

在项目根目录执行：

```bash
python3 -m iwork_collector doctor
python3 -m iwork_collector demo
```

`demo` 使用真正的文本文件和嵌套压缩包生成离线演示报告，不读取真实工单或钉钉消息。默认保存到 `~/iwork_space`；需要临时验证时：

```bash
python3 -m iwork_collector --root /tmp/iwork-demo demo
```

## 浏览器一次性安装

1. 保持项目目录位置固定。在该目录运行：

   ```bash
   python3 -m iwork_collector install-native
   ```

   该命令写入当前用户 Chrome、Chromium、Edge 的 Native Messaging 注册文件和启动脚本，不需要 sudo。项目移动后重新执行此命令。

2. 打开 `chrome://extensions`，启用开发者模式，选择“加载已解压的扩展程序”，选择本项目的 `extension/` 目录。
3. 固定扩展图标，打开 iWork 工单后点击扩展图标打开右侧常驻面板，再点“采集当前工单”。任务列表和所选任务详情会在面板中同时显示。若面板打开后切换到了其他标签页，首次采集时在该工单标签页再点击一次扩展图标以授予当前页访问权限。开始采集后，扩展会自动展开详情、评论、附件和“视频/日志信息”等懒加载区域，等待页面渲染；它会优先自动识别生产 iWork 的 `entityId`、详情字段、日志文件名和“见：【群名】钉钉群”线索。只有自动识别仍缺内容时，才在“设置”中配置 CSS 选择器。
4. 扩展显示当前文件、检索/下载/解压/校验阶段、耗时和已完成材料数；解压时显示实际展开量与文件数。下载没有字节回执时显示活动提示，进度条表示完成材料数，不表示当前文件下载百分比。可打开报告、打开文件夹、重试或取消。浏览器断开后，已开始的本地工作进程继续处理；需要浏览器下载的步骤等待重新连接。

更新源码后，在 `chrome://extensions` 重新加载扩展。更多安装细节见[扩展安装说明](extension/INSTALL.md)。

固定扩展 ID：`oblbdhfcbmklhaebkonhfdidglfhinac`。不要移除 `manifest.json` 中的公钥，否则 ID 与原生宿主注册不匹配。

仅准备可检查的安装文件、不写用户浏览器配置：

```bash
python3 -m iwork_collector install-native --output ./dist/native-host
```

如果浏览器下载目录不是 `~/Downloads`，安装时明确指定（这是浏览器临时下载目录，不是最终的 `iwork_space` 报告目录）：

```bash
python3 -m iwork_collector --downloads-root /实际下载目录 install-native
```

下载交接路径由工具登记，格式为 `iwork-collector/<工作区>/<任务>/<文件任务>/<尝试>/<原名>`。`--downloads-root` 填浏览器的实际下载目录，如 `/home/你的用户名/Downloads`。浏览器若提示“另存为”，请保留登记的文件名和路径。

完成校验交接后自动删除浏览器中转副本及工具空目录，Downloads 不保留额外材料。新版启动时也清理旧版残留的工具空目录；其他下载文件、非空目录及正在使用的任务目录会保留。

## 任务操作

- **采集**：点击扩展图标打开右侧面板查看任务。点击「采集当前工单」后才读取工单；同一 Bug 已有任务时，可以在面板中「刷新任务」或「清除并重新采集」。
- 任务列表和当前任务详情始终在同一面板内。点击「采集材料」展开文件状态，查看失败原因并勾选需要重试的材料。若来源失效，先打开原工单并点击「刷新工单来源」。
- 在「更多操作」中可**刷新状态、取消、删除或归档**任务。「取消采集」停止当前任务。「删除」会先在面板内确认，再清理任务记录和暂存，保留已生成的报告及证据。「归档」保留任务，可在「已归档」中移回。浏览器离线时，撤销的中转下载可能需等浏览器重连后才清理。
- **查看报告**：`bugreport.md` 用可点击的相对路径指向本地日志、视频和图片；「打开报告」会更新旧报告并整理可核验的旧单文件包装目录。逐项路径、来源、哈希、解压和失败明细见 Bug 目录中的 `.iwork/manifest.json`。

## 工单页面配置

扩展设置支持编号、标题、正文、字段、评论、附件、图片、钉钉群和文件线索的 CSS 选择器。生产 iWork 页面还会在登录页上下文读取详情、评论树和变更记录接口，因此评论/时间线通常不需要单独配置选择器；真实页面不能访问时，通过 `tests/fixtures/iwork-ticket.html` 了解结构。

Bug 编号取明确的数字字段，或 `/bug/123456`、`/issues/123456`、`#/bug/123456`、`?bugId=123456` 等明确定位地址。生产 iWork 缺陷页的 `?entityId=123456` 也会自动识别。页面与 URL 编号冲突时拒绝采集；不会从任意标题数字猜编号。

页面采集会自动展开当前页面能识别的折叠区并等待异步渲染，并在 iWork 登录页面上下文读取已知的详情、评论树和变更记录接口；分页、历史评论、跨域 iframe、接口权限和特殊附件点击机制的未证实项保存在清单中。普通链接和 Cookie 保护下载由浏览器处理，特殊 POST/页面内 Blob 下载需要针对真实页面继续适配。

评论报告显示作者、评论 ID 和“回复谁”的链接，保留原文换行及 `@姓名`。评论及嵌套回复中的 HTML、JSONML、富文本图片会提取为独立证据，下载后显示在对应评论下；共享图片只下载一次。采集期间保持原工单标签页打开：图片在该页面的登录会话中读取，凭据留在页面中；跨域读取受限时使用浏览器下载，失败详情保存在清单中。

正文内可识别明确的“钉钉群：某某群”和文件名。未指定关联群、多个群无法确定、没有真实下载资源时，保留线索与缺口，避免取第一个结果。

## 钉钉与图片识别

钉钉接入使用本机 `dws` 和已有登录态，工具不会发消息、修改工单或主动要求登录。

- P1 指定群中提到的文件 → P2 群内关联文件 → P3 工单附件 → P4 URL。
- 优先级针对同一材料执行，不同日志、视频、图片分别收集。
- 精确群名和完整文件名足够建立检索任务。明确的 `log_…` 标识即使没有扩展名，也按完整标识匹配压缩包；有多个文件名时分别检索。优先取群消息原附件，再查群文件，均未取得后才尝试匹配的日志平台副本。
- 检索是有界的。没有工单创建时间时，优先取文件名或正文中的 `YYYYMMDD` 日期，检索前后 3 天；否则仅查采集前 7 天。清单分别记录检索命中和下载结果。
- 车端日志平台的下载网关路径属于访问凭据，不随代码分发：通过环境变量 `IWORK_VEHICLELOG_GATEWAY` 提供，或在项目根目录放置 `local.env`（内容为 `export IWORK_VEHICLELOG_GATEWAY='实际路径段'`，原生宿主启动脚本会自动加载，该文件不应提交到版本库）。未配置时解析文件下载会明确报告配置缺口。

可选配置写入 `~/iwork_space/.iwork/config.json`：

```json
{
  "dws_executable": "dws",
  "dws_profile": "实际组织ID:实际用户ID",
  "downloads_root": "/home/你的用户名/Downloads",
  "ocr_languages": "chi_sim+eng",
  "image_command": ["/绝对路径/图片观察程序"]
}
```

仅填写实际需要的键；不要照抄示例组织身份。项目包自带 Linux x86_64 的 DWS runtime，未在 PATH 中找到 dws 时使用它；`dws_executable` 可固定机器上的绝对路径。配置的 `dws_profile` 贯穿该客户端的全部查询和下载调用。

OCR 使用已安装的 Tesseract 和指定语言包；默认 `eng`。`image_command` 为可选的本地图像观察程序：以参数数组启动，最后一个参数是原图路径，标准输出为观察文本，不经过 shell。未配置时保留原图并报告缺口，不生成虚构图片描述。图片 OCR 发现的 URL 和文件名最多回流两轮；原图始终保存。

## CLI 与恢复

```bash
python3 -m iwork_collector collect examples/snapshot.json
python3 -m iwork_collector status job_实际任务ID
python3 -m iwork_collector resume job_实际任务ID
python3 -m iwork_collector cancel job_实际任务ID
python3 -m iwork_collector list
python3 -m iwork_collector detail job_实际任务ID
python3 -m iwork_collector resume job_实际任务ID --target 材料ID
python3 -m iwork_collector archive job_实际任务ID
python3 -m iwork_collector list --archived
python3 -m iwork_collector unarchive job_实际任务ID
```

- **日志原包解压失败**：保留原名，直接保存到与 `bugreport.md` 同级的目录。报告的「已保存的日志原包（未解压）」给出链接和失败原因；同名内容不同则放入 `files/` 的来源子目录，不覆盖已有证据。
- **已下载但还没入库**：若连原包也无法入库，查看报告的「已下载、待处理的文件」。重试优先复用证据根 `.iwork/staging/` 中的原包；不要删除任务或选择「清除并重新采集」，以免清掉暂存原件。
- **原证据目录已删除**：打开对应工单重新采集；不要继续依赖旧目录的完成记录或下载回执。
- **大文件解压**：支持 ZIP/TAR/GZIP；7z/RAR 依赖本机工具。默认累计展开上限 64 GiB、20,000 项、6 层、30 分钟，磁盘至少保留 1 GiB；可通过 `archive_limits` 调整。解压不执行包内文件。
- **复用已验证的解压结果**：默认读取证据根的 `.iwork/recovery/catalog.json`，也可配置 `recovery_catalog`。只复用已登记且身份和哈希通过校验的文件。用 `doctor` 查看实际工作区、暂存、索引路径及剩余空间。

本机 JSON 引用已有日志时，显式加入 `--allow-local`：

```bash
python3 -m iwork_collector collect 你的快照.json --allow-local
```

浏览器提交的 `local_path` 会被拒绝。文件清单和报告保存来源、哈希、解压关系、完整性和失败原因，报告不包含 Cookie、Authorization、签名链接凭证。短期下载链接仅保存在权限为当前用户可读的运行状态库中，目录中可能包含企业原始证据，整体复制时包含隐藏 `.iwork/` 子目录。

通常不需要常驻服务；原生桥接收到任务后启动独立工作进程，SQLite 保存进度。机器重启后可从扩展或 CLI 重试。若需要持续恢复已登记任务，可手动启动：

```bash
python3 -m iwork_collector daemon
```

## 验证与交付

```bash
python3 scripts/verify.py
python3 scripts/package.py
```

测试覆盖实际临时文件与压缩包、下载交接与重启、原名冲突、目录映射、URL 脱敏、报告与 native 协议。HTTP 单元测试使用响应流替身，不构成真实网络端到端验证；真实 iWork 页面、已登录浏览器和 DWS 仍需首次安装后联调。
