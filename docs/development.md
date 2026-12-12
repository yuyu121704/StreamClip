# 环境、测试与构建

## 环境

- Windows 10/11，x64。仅源码版需要 64 位 Python 3.11～3.13，启动脚本可自动安装。
- 完整版 FFmpeg 和 FFprobe，需要支持 H.264/AAC、字幕、绘字以及 MP4 输出。
- 下载 Bilibili 回放需要 yt-dlp。
- 本地语音识别使用 CPU，无需 ASR Key。云端识别和 AI 分析需要各自的服务账号、API Key、模型权限及额度。
- 默认封面字体依赖 Windows 的等线粗体和微软雅黑粗体；也可在设置中导入有使用授权的字体。本仓库不分发字体文件。

FFmpeg、FFprobe、yt-dlp 的可执行文件不放入 Git 仓库。从 [FFmpeg 官方下载页的 Windows 构建入口](https://ffmpeg.org/download.html#build-windows)获取含字幕功能的完整构建，从 [yt-dlp 官方 Releases](https://github.com/yt-dlp/yt-dlp/releases)获取 `yt-dlp.exe`。将对应 EXE 放到 `tools/ffmpeg.exe`、`tools/ffprobe.exe`、`tools/yt-dlp.exe`。启动脚本不会自动下载这三个工具。

「设置 → 高级设置 → 媒体处理」自动检查工具和编码方式。点「工具路径」或「修复路径」可更换 FFmpeg 与 FFprobe，点「检查媒体工具」验证。选择「恢复自动查找」可优先使用随附工具。修改后点「保存设置」。省内存模式限制线程和并发数，均衡模式允许两项媒体任务并行，极速模式优先使用可用的 NVIDIA、Intel 或 AMD 硬件编码，失败后重试软件编码。

PyAV 直接读取本地文件的时长、判断有无视频流，并共用解码器提取封面候选帧。无法安全读取时回退到外部工具。旋转信息、录制分段兼容性与成片校验仍使用 FFprobe。无字幕、无需画面变换的横向 H.264 MP4 在 12 至 600 秒内可尝试智能切片。帧率稳定且有足够的完整关键帧区间时，复制中段，首尾按需编码，音频连续编码。关键帧不独立、时间轴不稳定、帧数或解码校验失败时改为完整编码。烧录字幕仍需完整编码。

## 源码启动

**首次使用源码版：完整解压到可写目录，双击 `StartStreamClip.cmd`，首次安装时保持联网。** 不要直接在 ZIP 内运行，也不要放在需要管理员权限才能写入的目录。

启动器检查 Python、pip、SQLite、Pillow、Qt 和其他固定版本依赖；没有合适的 Python 时从 python.org 下载官方 3.13.15 x64 安装器，验证固定 SHA-256 和 Python Software Foundation 签名后按当前用户安装，不修改 PATH。随后在项目旁创建独立 `.venv`，从 PyPI 安装依赖，不改动系统 Python 的包。后续依赖完整时不重复下载；移动目录造成虚拟环境失效时保留旧环境备份再重建。

检查和应用错误记录在 `data/logs/startup-日期-进程号.log`，失败会保留控制台，不再静默退出。运行期间保持控制台打开；不要同时运行 EXE 和源码版。没有网络或安装失败时不会继续启动，按日志排查网络或手动安装 [Python](https://www.python.org/downloads/windows/)（勾选 pip）后重试。`.runtime` 为下载缓存，不要提交。

只检查并补齐环境、不启动录制等服务：

```powershell
.\StartStreamClip.cmd -CheckOnly
```

已安装受支持 Python 的开发者也可手动运行：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe app.py
```

默认启动完整 Qt Quick 界面。`StartStreamClip.cmd` 与 `--qml` 是兼容入口；无需运行任何独立服务器。

旧 Tk 界面保存在 `legacy/`，仅用于开发回归。需要运行旧界面检查时，在独立开发环境安装 `ttkbootstrap==2.2.2` 后运行 `python self_test.py --legacy-ui`。

首次使用：

1. 在「设置 → 语音与 AI」选择识别方式。需要 AI 分析时再填写 AI API 地址和 Key，获取并选择模型。OpenAI 兼容地址填写到 `/v1`。
2. 在「账号」添加账号，用 Bilibili App 扫码并确认登录。
3. 在「直播间」添加并选中房间，配置监控与录制。本地媒体从「切片 → 录播素材」导入。
4. 在「基础与自动化」确认保存目录、自动处理和投稿可见性后再开始。

「设置 → 高级设置 → 管理知识库」打开主播资料。先核对右上角的主播，再补充外号、粉丝称呼、常联动的人、梗的用法和标题口吻。「AI 整理百科」读取该主播的萌娘百科词条并生成可编辑草稿，保留手工补充，核对后点击「保存知识库」。选片和标题会优先参考手工补充，具体事件以本场内容为准。

「易错词纠正」只需填写常见错写和规范写法。启用后应用到新生成的录播 SRT、切片字幕和编辑器预览，原始转写 JSON 保留。主播规则优先，停用同名规则可屏蔽全局纠正。重新总结可复用已校验的转写来更新录播字幕，已导出的切片需要重新生成。

「待确认新词」默认推荐同一主播多场录播中重复出现、尚未收录的错写。旧记录依据已保存的场次信息筛选，切到「全部待确认」可查看其余候选。AI 只复核推荐项，人工通过后才应用。「录播工具」可关联录播或手动提取。自动提取默认关闭，需要时在「设置 → 基础与自动化」开启并保存，分析后会额外调用 AI。

联网查词默认关闭，需要时打开开关，在「配置查词」填写 Brave 或 Tavily 任意一个密钥。搜索轮次为上限。返回高级设置后，修改仍需点击「保存设置」生效。

## 语音识别

「语音识别方式」默认为「阿里云识别」。在「设置 → 语音与 AI」选一个本地模型，点击「一键部署本地模型」，自检通过后点「保存设置」。已有完整模型时可直接保存，切回阿里云仍保留原有 Key 和模型。

- **本地识别 · Paraformer-Large INT8** 适合普通话和中英混说，不区分说话人。按原音频的采样位置分段，保留模型给出的词元起点，根据下一起点估算结束时间。释放识别模型后再加载标点模型。首次从 sherpa-onnx 的 GitHub Releases 下载约 286 MiB，安装后约 305 MiB，可复用已有的 Silero VAD。
- **本地识别 · MOSS 0.9B Q5** 适合多人对话，提供句级时间戳和匿名说话人编号。程序用 CAM++ 尝试关联相邻片段的发言，编号仅供片段内参考，跨段可能有误，不能据此确认身份。首次从 Hugging Face 下载 MOSS 权重，缺少歌切共用的 CAM++ 时会从 sherpa-onnx 补齐，合计最多约 729 MB。需要 Windows x64 和支持 AVX2 的 CPU。EXE 已含运行库，源码版缺少 DLL 时请先[重建运行库](#moss-原生运行库)。

模型经 SHA-256 校验后安装到程序旁的 `tools/song-models`。下载失败时检查网络与目录写入权限，再点「重新部署」。文件损坏时可点「校验并修复模型」。[模型来源](../licenses/song-audio-models.md)

本地识别不使用云端热词，术语表仍可用于识别后校正。未检测到有效语音或模型加载失败时保留旧字幕，不会改用云端识别。切换模型后，重新总结仍可复用已校验的转写。要更新旧录播的字幕或说话人标签，请重新识别语音。

## 歌切模型与识曲工具

使用 EXE 时只需准备歌切模型，识曲工具已包含在程序中。将 [prepare_song_models.py](../tools/prepare_song_models.py) 保存到程序旁的 `tools` 目录。在程序所在目录打开 PowerShell，使用 Python 3.11 或更高版本运行第一行。源码版还需执行第二行来构建识曲工具。

```powershell
python tools/prepare_song_models.py --cache-dir (Join-Path $env:TEMP 'streamclip-song-models')
pwsh -File tools/prepare_song_recognizer.ps1
```

识曲工具按固定版本和哈希构建。模型权重单独存放于程序旁，检测、声纹和歌词核验在本机运行；识曲和取词需要联网。[依赖及许可](../THIRD_PARTY_NOTICES.md)

## Key 获取

打开软件、扫码登录、监控录播和本地转写均无需 Key。只有阿里云转写需要 ASR Key，自动总结与选题需要 AI Key，搜索 Key 只在启用联网查词时需要。

| 用途 | 填写位置 | 获取与验证 |
| --- | --- | --- |
| 阿里云转写 | 设置 → 语音与 AI → 阿里云 ASR Key | 按[阿里云官方说明](https://help.aliyun.com/zh/model-studio/get-api-key)登录百炼，在北京地域创建并复制 Key（默认 ASR 地址是北京地域），填写后点「测试并加载 ASR 模型」，选择模型并保存。界面也有「获取 API Key」入口。 |
| 总结、选题和画面复核 | 同页的 AI API 地址、AI API Key | 在自己所用模型服务商的控制台创建 API Key，复制该服务商提供的 OpenAI 兼容 Base URL（一般到 `/v1`），点「连接并获取模型」，选择支持图片输入的模型后保存。Key、地址与模型须属于同一服务商和对应地域。 |
| 可选联网查词 | 设置 → 高级设置 → 联网查词 | [Brave](https://api-dashboard.search.brave.com/documentation/guides/authentication)：在控制台开通相应计划，在 API Keys 创建 Key；或 [Tavily](https://docs.tavily.com/documentation/quickstart)：登录控制台后从 API Keys 获取。二选一即可，不用搜索就保持关闭。 |

模型列表加载成功仅表示接口可访问，实际调用还需模型权限和可用额度。不要把 Bilibili Cookie 当成 API Key，Bilibili 只需在「账号」扫码。不要把真实 Key 放在截图、命令行、Issue 或仓库中。

**直播自动处理默认开启。自动和手动投稿共用「投稿可见性」。** 保存为公开时，正常自动稿件将公开发布。自动稿件带有隐私、敏感内容等提示或画面复核未通过时，强制仅自己可见，重试不会自动转公开。 导入和回放的自动处理需另行勾选。手动投稿先保存草稿，在投稿队列核对账号和可见性后确认。稿件或文件发生变化需要重新确认。收到平台回执或提交结果不明确时，仅查询稿件状态，避免重复提交。明确拒绝传播、禁止转载或已拒绝的稿件仍会拦截。手动稿件保留原有的风险拦截。请自行核对账号、素材使用许可、标题和可见性，不要将自动检查当作人工审片或平台审核通过的保证。

## 数据与隐私

运行数据默认在程序旁的 `data/`，包括配置、数据库、登录凭据和日志；录播与切片可设置独立目录。新版会对数据目录加锁。请先关闭旧版再启动新版。从日期版首次升级到 1.1 后，数据库将升级到 v9，旧版私密审核记录仅供留存。旧版投稿可见性初始化为仅自己可见，重新选择公开后会同时用于手动和自动稿件。已有稿件默认全部保留在队列中。移出队列仅归档本地记录，保留回执和去重依据。升级前请备份程序、数据库和配置，回退时请在独立目录使用配套的旧数据库副本，避免覆盖新产生的记录。

切片的渲染记录包含源媒体、视频参数、实际字幕内容及成片的大小和修改时间。修改封面时，匹配的成片可直接复用。手动编辑另存为独立文件。旧成片缺少校验信息时，首次重新生成仍需编码。录播恢复会保留原始分段，有采集时钟信息时按各段时长修正弹幕，旧录播缺少时钟信息时保留原时间轴。

API Key 与账号凭据使用 Windows 当前用户的 DPAPI 加密，不再以用户名、机器名或程序路径充当密钥。旧配置中的明文 API Key 在成功读取时原子迁移；能解密的旧 Cookie 在数据库打开时迁移，失败不清空原凭据。新格式不依赖程序目录；更换 Windows 用户或电脑后需要重新配置 Key、扫码登录。API Key 无法解密时会停止读取并保留原文件，按错误提示备份配置后清空对应字段再填写，不能降级为明文保存。升级后不要让不支持新格式的旧程序打开同一数据目录。

账号凭据、API Key、数据库、录播、字幕和日志仍不应提交到 Git，也不要放进 Issue。DPAPI 不能抵御已经控制当前 Windows 账号的程序，历史配置副本、数据库备份中的旧凭据不会自动消失；曾泄露过的 Key 应在服务商控制台撤销重建，账号应重新登录，不能仅靠升级撤回泄露。

仍有旧版 `v1:` 登录凭证的用户，请在原电脑上用原 Windows 用户启动此版本一次，完成配置文件和账号库的 DPAPI 迁移。迁移日志只记格式，不记录凭证值。兼容读取计划在后续版本移除；不能解密的旧记录会保留，可在账号页重新扫码。

阿里云识别会上传音频。两个本地模型均在本机识别，不上传音频。AI 分析独立配置，启用后可能向所选服务发送转写、弹幕、主播知识库、标题及画面抽帧。只处理有权使用并可发送至相应服务的内容，费用由所用服务收取。

## 开发检查

在项目虚拟环境安装开发依赖后，可启用仓库的提交前检查。CI 使用同一套 Ruff 规则，并用 mypy 检查已标注的新模块。

```powershell
python -m pip install -r requirements-test.txt
git config core.hooksPath .githooks
python -m ruff check .
python -m mypy
python -m pytest -q -m unit -n 2
```

## 测试

Windows CI 检查公开文件、Ruff、mypy 和离线回归。Windows x64 发行包另行构建和自测。

测试使用隔离数据，不执行真实录制、收费 ASR / AI 调用或平台投稿。仅允许 PowerShell 7 的本机环境可在运行自测或构建前设置 `$env:LIVECLIP_TEST_ONLY_PWSH7 = "1"`，让更新器自测仅使用 PowerShell 7。界面检查需要 Windows 桌面会话和可用的图形驱动。

将环境变量 `LIVECLIP_TEST_ASR_WAV` 指向 SenseVoiceSmall 2024-07-17 包内的 `test_wavs/zh.wav`。部署 Paraformer 后，运行 `python -m pytest -q tests/test_local_asr.py` 检查真实离线识别、静音后的时间轴和字幕保存。若只部署了 MOSS，在命令末尾加 `-k test_installed_moss_recording`，单独验证离线部署自检、转写和说话人标签。

```powershell
$testRoot = Join-Path $env:TEMP 'StreamClip-tests'
$env:TEMP = Join-Path $testRoot 'tmp'
$env:TMP = $env:TEMP
$env:TMPDIR = $env:TEMP
New-Item -ItemType Directory -Force $env:TEMP | Out-Null
$env:LIVECLIP_UI_TEST_OUTPUT = Join-Path $testRoot 'ui-check'
$env:LIVECLIP_TEST_FFMPEG = (Resolve-Path .\tools\ffmpeg.exe).Path
.\.venv\Scripts\python.exe -X utf8 -B release_check.py
$env:LIVECLIP_TEST_POWERSHELL = (Get-Process -Id $PID).Path
.\.venv\Scripts\python.exe -X utf8 -B security_test.py
.\.venv\Scripts\python.exe -X utf8 -B self_test.py
.\.venv\Scripts\python.exe -X utf8 -B quick_ui_test.py
```

`self_test.py` 中的启动器和更新器离线检查固定覆盖 Windows PowerShell 5.1。`LIVECLIP_TEST_POWERSHELL` 可指定额外宿主，例如 PowerShell 7，指定同一宿主时只运行一次。单独复查这两项可运行 `python -X utf8 -B update_test.py`。

本地输入检查扫描构建脚本声明的资源、程序源码和离线历史，核对素材哈希。私有工作记录和用户数据留在开发目录。公开版检查命令 `python release_check.py` 扫描完整 Git 快照，另外核对公开文档和许可，仅供独立的发布仓库使用。启动器离线测试模拟缺 Python、缺包、安装失败、旧环境失效、重复启动和应用异常，不实际安装软件。

## MOSS 原生运行库

从源码使用 MOSS 或打包 EXE 需要 `tools/moss-runtime/transcribe.dll`。在 PowerShell 7 的 x64 MSVC 开发环境中使用 MSVC 14.29.30133、Windows SDK 10.0.19041.0、CMake 3.31.6 和 Ninja 1.11.1。确认 `cl`、`git`、`cmake`、`ninja` 在 PATH 中。从项目根目录执行以下命令，`--cache` 指向源码目录外的可写目录，存放上游源码包和编译中间文件。

```powershell
$env:TMP = $env:TMPDIR = $env:TEMP
.\.venv\Scripts\python.exe -B tools/moss-runtime/build.py --cache (Join-Path $env:TEMP 'StreamClip-moss')
```

脚本校验 [transcribe.cpp v0.6.0](https://github.com/handy-computer/transcribe.cpp/tree/v0.6.0) 源码包，应用 `tools/moss-runtime/low-memory.patch`，编译 Windows x64 AVX2 版本。工具链版本有差异时，产物的 SHA-256 可能不同。只有匹配 `streamclip/asr/moss_models.py` 中固定哈希的 DLL 才会写入项目。`build.ps1` 打包前强制校验 DLL，打包后逐字节核对包内副本。

## 构建

将虚拟环境的 Python 放到当前 PowerShell 的 PATH 后执行：

```powershell
$env:PATH = "$PWD\.venv\Scripts;$env:PATH"
.\.venv\Scripts\python.exe -m pip install -r requirements-build.txt
$env:LIVECLIP_TEST_FFMPEG = (Resolve-Path .\tools\ffmpeg.exe).Path
.\build.ps1 -BuildRoot (Join-Path $env:TEMP 'StreamClip-build')
```

`-BuildRoot` 可指定其他有写入权限的构建目录；不要指向源码或数据目录。脚本先构建、逐字节验证包内 QML 和图片资源，再运行打包后的业务、歌切模型和界面自检；全部成功且当前程序未运行时，才备份并替换项目根目录的 `StreamClip.exe`。它不会停止正在录制的进程。请勿直接分发未通过检查的 EXE。

发布包仅包含 EXE，模型保留在项目旁的 `tools/song-models`。随包依赖的上游来源见[第三方声明](../THIRD_PARTY_NOTICES.md)。


## 更新安装

版本页连接 GitHub 的公开发行渠道。EXE 版支持「下载更新」、进度和取消；仅接受带 SHA-256 校验信息的 Windows x64 ZIP。校验信息优先来自 GitHub API；API 不可用时，读取同一正式版附件 `SHA256SUMS.txt` 中与 ZIP 文件名精确匹配的唯一记录，并以 HEAD 请求确认包大小，检查时不下载整个 ZIP。缺少有效校验信息时仍显示新版本，但不开放下载和自动安装。校验通过后需主动点击「安装并重启」并确认，不会自动下载、重启或降级。录制、处理、术语或排队任务未结束时暂不安装；未保存的表单会在确认前提示。源码版只提供发布页面下载入口。

更新仅原子替换 `StreamClip.exe`，不会覆盖账号、配置、数据库、录播或媒体工具。旧版备份和更新结果保存在程序旁的 `data/updates/`；替换失败或无法启动新进程时保留/恢复原程序，不自动回退已经启动后发生的故障，以免旧程序打开已迁移的数据。更新前仍应备份数据；GitHub SHA-256 校验依赖 GitHub HTTPS 和仓库发布权限，不等同于独立代码签名。

本地版本号和离线历史由 `CHANGELOG.md` 生成。新增记录使用 `## v1.1 (2026-12-12)` 格式，版本号按 1.1、1.2、…、1.9、1.10 递增，括号内的发布日期不参与排序。发布标签使用 `v1.1` 这样的两段式编号。旧日期编号仅保留在历史记录中，旧客户端无法识别新标签，首次切换需手动更新程序。在 API 可用时，版本页另行同步最近 100 个公开正式版本，过滤草稿和预发布版本。
