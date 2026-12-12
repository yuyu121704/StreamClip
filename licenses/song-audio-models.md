# 歌切与本地语音识别模型

使用 Python 3.11 或更高版本，在项目目录运行以下命令下载并校验歌切模型。EXE 用户可从同版本源码中取出 [prepare_song_models.py](../tools/prepare_song_models.py)，放到程序旁的 `tools` 目录，在 EXE 所在目录执行同一命令。脚本只使用 Python 标准库。

```powershell
python tools/prepare_song_models.py --cache-dir (Join-Path $env:TEMP 'streamclip-song-models')
```

脚本默认把模型装到 `tools/song-models`，会复用缓存目录中校验通过的下载文件。歌切权重和标签一共约 266 MiB。安装完成后，歌声分类、主播声纹比对和歌词转写在本机运行。识曲和获取歌词需要联网。「设置 → 语音与 AI」部署的是录播转写模型，歌切模型需单独准备。

| 文件 | 上游模型与数据 | 许可与来源 |
| --- | --- | --- |
| `ced-mini.int8.onnx` | Xiaomi MiLM Plus Speech Team 的 CED-Mini，使用 sherpa-onnx 的 2024-04-19 ONNX 量化版本 | [Apache 2.0 模型卡](https://huggingface.co/mispeech/ced-mini) · [转换包](https://github.com/k2-fsa/sherpa-onnx/releases/tag/audio-tagging-models) |
| `class_labels_indices.csv` | CED-Mini 转换包随附的 AudioSet 类别映射 | [Google AudioSet Ontology](https://github.com/audioset/ontology) |
| `campplus.onnx` | 3D-Speaker 的中英 CAM++ Advanced 声纹模型，使用 sherpa-onnx 转换版本 | [模型卡](https://www.modelscope.cn/models/iic/speech_campplus_sv_zh_en_16k-common_advanced) · [3D-Speaker Apache 2.0](https://github.com/modelscope/3D-Speaker/blob/main/LICENSE) · [转换包](https://github.com/k2-fsa/sherpa-onnx/releases/tag/speaker-recongition-models) |
| `sensevoice.int8.onnx`、`sensevoice.tokens.txt` | 阿里巴巴 FunAudioLLM 的 SenseVoiceSmall，使用 sherpa-onnx 的 2024-07-17 量化版 | [FunASR 模型开源协议 v1.1](https://github.com/modelscope/FunASR/blob/58830eca4012644aac0c3218c3ccc7d98f003fda/MODEL_LICENSE) · [模型卡](https://huggingface.co/FunAudioLLM/SenseVoiceSmall) · [转换包](https://github.com/k2-fsa/sherpa-onnx/releases/tag/asr-models) |
| `paraformer.int8.onnx`、`paraformer.tokens.txt` | 录播本地转写使用 Paraformer-Large，sherpa-onnx 2023-09-14 中英双语时间戳版 | [原始模型卡及许可](https://modelscope.cn/models/iic/speech_paraformer-large-vad-punc_asr_nat-zh-cn-16k-common-vocab8404-onnx) · [转换说明](https://k2-fsa.github.io/sherpa/onnx/pretrained_models/offline-paraformer/paraformer-models.html) |
| `ct-punct.int8.onnx` | 录播本地标点恢复使用 CT-Transformer，sherpa-onnx 2024-04-12 INT8 版 | [原始模型卡及许可](https://modelscope.cn/models/iic/punc_ct-transformer_zh-cn-common-vocab272727-pytorch) · [转换说明](https://k2-fsa.github.io/sherpa/onnx/punctuation/pretrained_models.html) |
| `silero_vad.onnx` | 录播本地转写使用的 Silero VAD 16 kHz 版。通过「语音与 AI」一键部署，歌切脚本无需下载此文件。 | [Silero VAD MIT 许可](https://github.com/snakers4/silero-vad/blob/master/LICENSE) · [sherpa-onnx 转换说明](https://k2-fsa.github.io/sherpa/onnx/vad/silero-vad.html) |
| `MOSS-Transcribe-Diarize-Q5_K_M.gguf` | OpenMOSS-Team 的 MOSS-Transcribe-Diarize，使用 handy-computer 的 Q5_K_M 量化版，配合上表的 CAM++ 关联说话人 | [原始模型卡](https://huggingface.co/OpenMOSS-Team/MOSS-Transcribe-Diarize) · [GGUF 量化版](https://huggingface.co/handy-computer/moss-transcribe-diarize-gguf) · [Apache 2.0](https://www.apache.org/licenses/LICENSE-2.0) |

ONNX 模型使用 [sherpa-onnx 2.0.2](https://github.com/k2-fsa/sherpa-onnx/tree/v2.0.2)，运行库许可见[第三方声明](../THIRD_PARTY_NOTICES.md#歌切与本地语音识别)。MOSS 的 GGUF 权重使用 [transcribe.cpp v0.6.0](https://github.com/handy-computer/transcribe.cpp/tree/v0.6.0)，运行库许可见[随包声明](moss-runtime.txt)。
