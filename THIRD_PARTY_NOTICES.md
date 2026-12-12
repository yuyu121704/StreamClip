# 第三方代码与授权

## 歌切与本地语音识别

歌声检测、声纹比对和本地歌词转写使用 sherpa-onnx 及三个独立模型。录播本地转写可选 Paraformer-Large 配合 Silero VAD 和 CT-Transformer，或 MOSS-Transcribe-Diarize 配合歌切共用的 CAM++。模型来源与许可见[本地模型说明](licenses/song-audio-models.md)。

Windows 发行包包含 [sherpa-onnx 2.0.2](https://github.com/k2-fsa/sherpa-onnx/tree/v2.0.2) 和随其提供的 [Microsoft ONNX Runtime 1.28.2](https://github.com/microsoft/onnxruntime/tree/v1.28.2)。随包保留 [sherpa-onnx 的 Apache 2.0 许可](licenses/sherpa-onnx-LICENSE.txt)、[ONNX Runtime 的 MIT 许可](licenses/onnxruntime-LICENSE.txt)及其[第三方声明](licenses/onnxruntime-ThirdPartyNotices.txt)。

MOSS 使用 [transcribe.cpp v0.6.0](https://github.com/handy-computer/transcribe.cpp/tree/v0.6.0)（[MIT 许可](https://github.com/handy-computer/transcribe.cpp/blob/v0.6.0/LICENSE)），编译前应用 `tools/moss-runtime/low-memory.patch`。运行库及内含的 ggml、Silero VAD 和 miniz 的版权与许可见[随包声明](licenses/moss-runtime.txt)。[重建运行库](docs/development.md#moss-原生运行库)

## 黑夜与极昼素材

- 两套皮肤的地貌以及工作台太阳娘、月亮娘壁纸于 2026-09-18 使用已配置的 65535 生图通道 `gpt-image-2.5-flare` 独立生成，未提交参考图片，不使用原两套未获授权的角色设计或其派生图片。
- `wallpaper-sun.png` 与 `wallpaper-moon.png` 是按用户反馈重新独立生成的日系动画少女工作台原图，替换此前偏成熟的人物版本；`wallpaper-day.png` 与 `wallpaper-night.png` 是地貌原图，页头是等比裁切派生图。通用应用图标沿用此前无参考图生成的素材。提示词、任务标识和哈希见 `assets/ui/generation-provenance.json`，实际资源及派生配方见 `assets/ui/art-provenance.json`。
- 当前资源目录和 EXE 均不包含旧角色图片。
- 这些生成记录说明来源和制作方式，不构成对生成素材可版权性、不侵权或服务条款的绝对保证。Lucide 图标与程序依赖仍按下述许可证保留声明。

## Lucide 图标

- 导航与操作图标使用 Lucide 的原始 SVG，存放于 `assets/ui/icons`，不包含新的运行时依赖。
- 固定来源：`https://github.com/lucide-icons/lucide/tree/076b52527f0c5fe4cc1cd2472ef716fc332ccf0e/icons`。
- ISC 许可证及部分源自 Feather 的图标所需的 MIT 声明均完整保留于 `licenses/lucide-LICENSE`，随 EXE 打包。图标只在 Qt 中按控件状态着色，源文件未修改。

## Qt / PySide6 与 Qt Multimedia

- 界面使用 PySide6 / Qt 6.11.2，来源：[Qt for Python](https://www.qt.io/qt-for-python)、[PySide 源码](https://code.qt.io/cgit/pyside/pyside-setup.git/)、[Qt 源码](https://code.qt.io/cgit/qt/)。本项目未修改 Qt/PySide6 库。
- 随包保留 LGPLv3 许可证全文 `licenses/qt-LGPL-3.0.txt`；Qt 组件的具体许可证以各组件上游声明为准。项目自身的 GPLv3 声明见下文。
- 内嵌播放器使用 Qt Multimedia 随带的 FFmpeg 7.1.5。运行库声明 LGPL 2.1 或更高版本；全文为 `licenses/ffmpeg-LGPL-2.1.txt`，对应源码见 [FFmpeg n7.1.5](https://github.com/FFmpeg/FFmpeg/tree/n7.1.5)。外部媒体处理仍使用用户已配置或 tools 目录中的 FFmpeg 程序。

## PyAV

媒体信息读取与封面抽帧使用 [PyAV 18.1.0](https://pypi.org/project/av/18.1.0/)。随包保留 [PyAV 的 BSD 声明](licenses/pyav-LICENSE.txt)。本次 Windows 构建使用其官方 wheel 所带的 [FFmpeg 8.1.2](https://github.com/FFmpeg/FFmpeg/tree/n8.1.2) 动态库，库报告 LGPL 3 或更高版本，包内含 LGPLv3 和 GPLv3 全文。外部 FFmpeg 与 FFprobe 仍单独配置。

## Hikami-Go

- 项目：[lililixxx1/hikami-go](https://github.com/lililixxx1/hikami-go)
- 固定来源提交：[`17e30777bc34fc12652df107c84502a9f85d0679`](https://github.com/lililixxx1/hikami-go/tree/17e30777bc34fc12652df107c84502a9f85d0679)
- 作者及版权归属：Hikami-Go 贡献者，以来源仓库的版权声明和提交记录为准。
- 许可证：GNU General Public License，Version 3。未经修改的全文位于 [licenses/hikami-go-LICENSE](licenses/hikami-go-LICENSE)。
- 改编日期：2026-09-08。

`hikami_glossary.py`、`app.py` 中对应的术语和工具调用集成，以及 `self_test.py` 中对应检查，基于以下上游实现改编：

- `internal/glossary/glossary.go`、`discovery.go`、`candidate_store.go`、`review.go`：词表覆盖、自由备注、导入导出、热词、发现提示词、候选合并与评分、AI 复核和人工批准。
- `internal/recap/glossary_correction.go`、`transcript_correction.go`、`provider_util.go`、`prompt.go`、`handler.go`：词表修正版转写、回顾规范写法、引用保护、建议写法提取与清理。
- `internal/asr/dashscope.go`、`internal/mcp/builtin.go`、`loop.go`：Fun-ASR 热词请求、Brave/Tavily 查询、工具调用循环及预算。
- `web/src/components/channel/GlossaryEditor.vue`、`web/src/features/channel/useGlossaryEntries.ts`、`web/src/features/settings/components-v10/GlossaryCardV10.vue`：全局/主播词表和候选审核的操作流程。

本地改编使用 Python 标准库、现有 SQLite 连接、AI 客户端和 Tk/ttkbootstrap 窗口替代 Go/Vue 服务，不依赖上游程序运行。分块上限、候选评分权重、热词权重、审核状态和引用保留规则沿用上游；补充本地旧资料迁移、输入验证、后台结果状态保护、原子文件写入及密钥重定向保护。导入时保留词条启用状态，避免将停用项重新启用。每条录播的侧车文件使用本软件现有的同名文件约定。

本次移植范围是术语识别、回顾参考和候选审核流程，包括内置 Brave/Tavily 联网查词。上游的独立 Go 服务、外部 MCP 服务器管理、专栏/Opus 发布和针对少数游戏的可选百科摘要没有作为本软件功能引入。

派生代码遵循 GPLv3。本源码目录包含这些改编的可读源代码与构建脚本；EXE 同时携带此声明和许可证。分发包含这些派生代码的版本时，应按 GPLv3 提供相应源代码、保留声明并遵守许可证条件。软件按许可证约定提供，不附带担保。

## ncmrecognize

- 歌切的网易云识曲使用原样编译的 Windows amd64 `ncmrecognize.exe`，在本机计算短音频的指纹并发送给网易云音乐匹配。
- 对应源码为 [XiaoMengXinX/NeteaseCloudMusic-Audio-Recognize-Reverse 固定提交](https://github.com/XiaoMengXinX/NeteaseCloudMusic-Audio-Recognize-Reverse/tree/5d7f00f8e9029adad5ec3219b5ef0be38d703a02)。GPLv3、静态依赖声明和重建说明见 [ncmrecognize-LICENSES.txt](licenses/ncmrecognize-LICENSES.txt)。
