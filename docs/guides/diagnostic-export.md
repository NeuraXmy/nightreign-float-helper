# 日志与调试图片打包

入口位于「关于 → 问题反馈」。弹窗支持填写可选的问题描述、多次选择附加图片，以及移除所选附件。点击「导出 ZIP」后在后台线程打包，完成后显示文件路径和「打开所在目录」按钮，用户自行将 ZIP 附在问题反馈中。

输出路径为 `user_data_dir()/reports/diagnostics_{datetime}.zip`，时间精确至微秒。导出仅生成本地文件，不会自动上传。

## 诊断提示

主界面右上角会提示需要处理的故障，例如配置读取失败、联机组件不可用或截图后端连续失败，也会提示手动地图识别和音频试听失败。窗口隐藏或最小化时，提示在重新打开后合并展示。相同提示在显示期间或 30 秒内合并。

游戏尚未启动、手柄未连接、画面没有可识别目标等情况不会触发错误弹窗。后台识别、音频和输入的重复故障在应用日志中记录首次失败及恢复；短时间反复失败时进行限频。手动更新和诊断导出失败在各自的界面显示。

## 压缩包内容

| 路径 | 内容 |
|---|---|
| `problem.txt` | UTF-8 问题描述，未填写时为空 |
| `runtime.json` | 点击导出时的进程、运行时版本、显示器、前台限制、悬浮窗、插件依赖和运行状态、调试图片队列及配置读写状态 |
| `settings.yaml` | 点击导出时的应用和已注册插件设置快照，包含生效的默认值、未落盘的修改、插件开关、截图设置、标定区域和快捷键；不复制原始设置文件里的未知键 |
| `logs/` | 用户数据目录中的现有日志，包括主程序日志和 Windows 独立进程日志。游戏监听写入 `game-watcher.log`，更新安装与回滚写入 `installer.log`。两者各 512 KiB，另保留两份轮转文件，错误信息可能包括文件路径。用户数据目录下的 `backups/` 程序备份与下载的 ZIP 不参与收集 |
| `logs/diagnostics.jsonl` | 按 UTC 时间和 PID 记录启动与退出、插件生命周期、游戏窗口状态、更新检查与下载、辅助进程、失败与恢复、WER 配置、TLS 模块和 Steam 时长查询。每份 512 KiB，另保留两份轮转文件，独立于日常日志级别 |
| `crashes/python-fatal-*.log` | 致命错误的 Python 线程栈，或传出应用入口的未处理 Python 异常；仅导出非空文件 |
| `crashes/python-fatal-*.json` | 与上述日志同名的运行元数据，包括运行 ID、进程号、UTC 启动时间、助手及 Python 版本 |
| `crashes/windows-application-errors.json` | Windows 应用日志中最近 14 天最多 20 条相关崩溃摘要，覆盖本工具、游戏、联机辅助程序、截图探针和音频采集辅助程序的 Application Error（事件 1000） |
| `crashes/native/*.dmp` | 后台自动选择最新 3 份有效转储，合计上限为 128 MiB。若加上更早的转储后总计仍在 16 MiB 以内，最多收录 5 份。大小均按压缩前计算 |
| `debug/` | 当前保留的调试图片与对应 JSON，保留原有子目录结构 |
| `map_issue_reports/` | 手动提交的地图识别问题记录及相关现场资料 |
| `capture-tests/<时间>-<编号>/` | 递归收集每次截图自检留存的 `native.log`、`report.json` 和校验失败时保存的 `rejected-*.jpg` 等文件，跳过 `.tmp`。探针提前退出时也会收集已生成的文件 |
| `p2p_helper/identity/` | 联机辅助程序的恢复事务、停止记录、状态、客户端租约、请求与结果 JSON，包含根目录及两个匹配槽；跳过锁和临时文件 |
| `commendations/` | 独立数据目录下的点赞事务 JSON，用于排查发送结果和冷却状态。常规 Windows 安装的同类记录位于 `p2p_helper/identity/commendations/` |
| `attachments/001_{filename}` | 用户主动选择的图片，原文件内容保持不变，序号避免同名覆盖 |
| `manifest.json` | 应用版本、操作系统、Python 版本、导出时间、已打包及跳过的文件。就算未附转储，`native_dumps` 也记录目录状态、候选文件、排除原因和实际导出结果 |

导出仅收集表中的项目。设置、日志和堆栈可能含本机路径，联机记录可能含账号标识，截图自检失败样本可能拍到桌面或其他窗口，小型转储也可能包含内存片段和本机路径。请在发送前检查。图片按原格式保存，避免再次有损编码；JPEG、PNG、WebP、GIF 直接存入 ZIP，其余文件使用 DEFLATE 压缩。文件流式写入，不一次性读取所有日志和图片。

打包开始前刷新日志缓冲。导出基于收集时已有的文件，不暂停检测；期间产生的新图片可能需下次导出才能收集。若自动保留策略在打包过程中删除文件，则跳过该文件，并在完成提示及 `manifest.json` 中记录。若用户主动添加的图片丢失、损坏或无法读取，或输出磁盘写入失败，显示错误并保留输入，允许修改后重试。

先写入同目录临时文件，ZIP 完成后才发布最终文件；失败会清理临时文件并保留原目标文件。打包期间禁用重复提交和关闭弹窗，压缩任务不访问 Qt 控件。日志或调试目录不存在时仍可导出问题描述和附件。目录中的符号链接及指向用户数据目录外的目录链接不自动收集。

「保存调试图片」开关仅控制后续截图保存，不影响导出已有图片。各检测结果的保留策略见 [调试图片](debug-images.md)。导出包不会自动清理，用户可自行删除 `reports/` 下已发送的 ZIP。

## 闪退后怎么反馈

重开辅助工具后直接导出，最好填写故障时间，以及退出的是游戏、辅助工具还是两者。设置快照反映**导出当时**的设置，若为了复测临时改过开关，请在描述里注明。

- 重开后，主窗口右上角会显示最近一份尚未提示的致命错误及反馈入口。托盘启动时等主窗口打开后提示。提示显示后，同一份记录仍会随诊断 ZIP 导出。

- 辅助工具启动时启用 Python `faulthandler`，使用独立文件保存可捕获的致命信号和线程堆栈，保留最近最多 10 份。正常退出不留下空文件；被强制结束、系统断电或部分原生故障不一定留下 Python 堆栈。
- Windows 崩溃摘要记录 UTC 时间、故障应用、模块名、异常代码及可用版本、偏移和进程号，不导出机器名、用户 ID、程序安装路径或其它应用的事件。`status: ok` 且列表为空表示未找到匹配记录；`unavailable` 表示无法读取，不影响其它文件导出。故障模块和 Python 堆栈需结合应用日志判断，不能保证直接给出根因。
- Windows 正式打包版启动时为 `nightreign-overlay-helper.exe` 配置 WER LocalDumps，默认位置为 `%APPDATA%/NightreignOverlayHelper/crashes/native/`，由 Windows 保留最近 5 份小型转储。配置存放在每个 EXE 对应的 HKLM 子键，已有的该 EXE 专属策略保留。源码启动和自定义数据目录运行不会写入该策略。采集在故障发生时由 Windows 执行，没有常驻采集线程。配置状态写入应用日志。强制结束、断电、自动调试或系统策略可能使转储无法生成。更多限制见 [Microsoft WER LocalDumps](https://learn.microsoft.com/windows/win32/wer/collecting-user-mode-dumps)。

## 如何核对诊断记录

先看 `manifest.json` 的 `source_groups` 和 `issues`。每组列出目录状态、已打包文件数和压缩前字节数。缺失、路径重定向、无法读取和部分收集分别标为 `missing`、`redirected`、`unreadable`、`incomplete`。扫描、读取或序列化错误会附上相对路径、阶段、异常类型和可用的系统错误码。Windows 事件读取失败时，事件摘要也包含失败类型和可用的返回码。

`runtime.json` 由界面线程在点击导出时读取。插件详情取自现有状态，不触发截图、联网或额外硬件探测。先核对 `game` 的检测、显示和输入许可，再看 `plugins` 的开关、状态、依赖和 `runtime`。例如截图已被请求但画面过旧，可查 `capture` 的消费者、工作线程、待处理请求和帧年龄。悬浮窗不显示时可对照 `overlays` 的显示请求、实际可见性和位置与 `screens` 的屏幕范围。调试图片缺失时查 `debug_images` 的排队、丢弃和写入错误数。个别插件或窗口无法读取时会留下 `snapshot_error`，其余部分继续采集。

重启后导出的快照属于新进程。排查上一次运行时，按 PID 和时间对齐 `app.log`、`diagnostics.jsonl`、崩溃元数据和 Windows 事件。应用日志使用本地时间，诊断事件使用 UTC。连续失败通常只写首次异常和恢复摘要，高频重试按类别限频，下一次记录中的 `suppressed` 是期间省略的次数。若没有下一次记录，最后一段被省略的次数不会写出。外部进程的异常摘要不能替代完整堆栈。

核对转储时查 `manifest.json` 的 `native_dumps`。`eligible` 列出扫描时选中的文件，`included` 列出成功写入 ZIP 的文件。如果目录为空或缺失，结合相应 PID 的 `startup.wer` 判断采集条件。目录现状无法区分从未生成和已被系统清理。`excluded` 统计格式不完整、读取失败和超限等情况，`skipped` 记录选中后消失或发生变化的文件。

在 `diagnostics.jsonl` 及轮转文件中按时间、PID 对齐崩溃事件。`tls_modules` 在启动、首次请求前后及首次收到加密、证书错误或完成信号时各采样一次。模块来源按应用目录、Windows、Program Files 归类，其他位置显示为 `external`。采样仅反映当时已加载的模块。若崩溃发生在两次采样之间，优先核对对应的转储。

按 PID 和 `request` 串联一次时长查询。`playtime_direct` 包含 Qt 错误、HTTP 状态、超时和浏览器排队状态。`browser_start` 和 `browser_started` 分别记录助手和初始浏览器进程的提权状态，无法查询时为 `null`。`browser_exit` 记录退出码、耗时、输出字节数和经筛选的 stderr 摘要。解析失败时，`playtime_result.markers` 只记录页面前 256 KiB 中的固定特征。提示截图可作为附件补充。

## 实现与验证

联机记录从实际恢复目录读取，默认位于 `%LOCALAPPDATA%/NightreignOverlayHelper/identity/`，与漫游目录中的应用日志分开。隔离运行时使用 `NROH_DATA_DIR` 下的 `identity/`。这些 JSON 可能包含 Steam ID 和事务信息；不收集 Steam 登录缓存、Cookie 或辅助程序二进制。普通 P2P 辅助程序的 PID、状态变化与 ETW 状态也写入应用日志。导出期间不停止辅助程序，文件可能来自不同的状态更新时间。

- [`core/diagnostics.py`](../../src/nightreign_overlay/core/diagnostics.py)：不依赖 UI 的 ZIP 生成逻辑。
- [`core/crash_diagnostics.py`](../../src/nightreign_overlay/core/crash_diagnostics.py)：保留致命错误堆栈，并在导出时读取 Windows 应用崩溃摘要。
- [`ui/components/diagnostic_export.py`](../../src/nightreign_overlay/ui/components/diagnostic_export.py)：描述、附件选择及线程池后台导出。
- [`ui/pages/about.py`](../../src/nightreign_overlay/ui/pages/about.py)：问题反馈入口。

```bash
python -m pytest tests/core/test_diagnostics.py tests/core/test_crash_diagnostics.py tests/core/test_native_dumps.py tests/core/test_runtime_diagnostics.py tests/plugins/test_keyless_playtime.py tests/ui/test_diagnostic_export.py tests/ui/test_runtime_snapshot.py tests/core/test_debug_images.py tests/core/test_plugin_manager.py -q
```

回归覆盖真实 ZIP 内容及 CRC、中文描述和同名附件、元数据与图片字节保持、缺少诊断目录、保留策略删除文件、无效附件、写入失败清理，设置快照与未知键排除、致命子进程堆栈及 Windows 事件筛选，以及界面的后台执行、重复提交保护、失败重试和关于页入口。

Windows 发布验收可在隔离环境中使用与发布入口相同的打包方式，将测试专用原生异常触发点分别放在界面初始化前和工作线程内。每次运行确认应用日志的 WER 配置状态和系统事件，检查转储的 PID 与对应运行的 UTC 启动时间，并在 WinDbg 中用 `!analyze -v`、`.ecxr` 和 `k` 核对异常线程及原生调用栈。调试时保留与发布版本匹配的 EXE、DLL 和可取得的符号。核对自动收录的转储数量和时间顺序，验证文件可打开，WER 无法采集时仍能导出文本证据。

Windows 开发版还应在多显示器和不同缩放比例下切换游戏前台、暂停与恢复采集、启停插件，核对实际显示和 `runtime.json`。模拟辅助进程缺失、启动失败、退出后重试和恢复，核对 PID、错误码、间隔及日志增长速度。导出时分别测试占用日志文件、设置目录无权限、无转储和已有转储。对比长时间游戏时的 CPU、帧时间和日志写入量，确认正常采集期间没有逐帧日志。

[返回指南索引](README.md)
