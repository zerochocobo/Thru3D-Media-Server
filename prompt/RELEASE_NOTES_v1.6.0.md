# Thru3D Media Server v1.6.0

## English

### 2D to 3D conversion

- The server now uses the player's ZipDepth models, scene-aware depth stabilization and stereo rendering. Choose CUDA edge stretching or OpenGL layered hole filling.
- Live conversion offers 384 and 512, with 384 selected by default. Offline conversion adds 1024 and defaults to 512.
- You can now precompile ZipDepth TensorRT engines from the desktop app. The server verifies that TensorRT actually ran and reports a fallback to CUDA or CPU.

### VR subtitles and playback

- Preview, live streaming and seek playback now share the same per-eye subtitle placement. Fixed subtitles crossing the eye boundary on 720p conversions and improved alignment on VR180 and fisheye video.
- Outlines no longer force unnecessary line breaks. Oversized horizontal captions are typeset again at a smaller font size for that cue only.
- Fixed missing final frames on some 59.94 fps streams, audio starting before the seek point and gradual timing drift in HEVC exports.
- Seekable passthrough entries now expose external subtitles to compatible DLNA players. Virtual MP4 playback uses a bounded memory buffer to reduce temporary disk writes.

### Offline conversion and upgrades

- Previews and partial exports no longer block live conversion or seeking through the full video. Changing stereo strength or other conversion settings triggers a fresh export.
- Fixed missing audio in segmented exports and video being cut short when the audio track ends early. The server also stays running when a media drive is offline.
- Keep the `.2dvr.json` file alongside its video. Older exports without matching settings metadata may be regenerated the next time you convert them.

## 中文

### 2D 转 3D

- 服务端引入播放器的 ZipDepth 深度模型、场景深度稳定和双眼渲染算法，支持 CUDA 边缘拉伸和 OpenGL 分层补洞。
- 实时转换可选 384、512 两档，默认 384。离线转换另提供 1024 档，默认 512。
- 可在桌面端预编译 ZipDepth 的 TensorRT 引擎。预编译会验证实际推理结果，回退到 CUDA 或 CPU 时不再误报成功。

### VR 硬字幕与播放

- 预览、实时串流和跳转播放共用逐眼字幕定位。修复 720p 转换后字幕横跨左右眼分界线的问题，改善 VR180 和鱼眼视频的双眼字幕对齐。
- 修复描边导致的意外换行。横排字幕过高时，仅缩小当前句的字号并重新排版，下一句恢复原有字号。
- 修复部分 59.94 fps 串流丢失末帧、跳转后播放跳转点之前的音频，以及 HEVC 导出时音画逐渐不同步的问题。
- 支持跳转的透视视频可向兼容的 DLNA 播放器提供外挂字幕。虚拟 MP4 改用有容量上限的内存缓存，减少临时文件写盘。

### 离线转换与升级提示

- 生成预览或导出片段后，仍可实时转换和跳转播放整部原片。修改立体强度等参数后，重新转换会按新设置生成视频。
- 修复分段导出缺少音轨、音轨提前结束导致视频被截断的问题。媒体盘离线时，服务器也能继续运行。
- 请将 `.2dvr.json` 设置记录与对应视频放在一起。旧版成片缺少匹配记录时，再次转换可能会重新生成文件。
