# Voice2Txt — Windows / Linux 语音转文字

> 🔗 [项目主页](https://fwz233-re.github.io/Voice2Txt/) · [最新版下载](https://github.com/fwz233-RE/Voice2Txt/releases/latest)

Windows / Linux 桌面语音输入小工具：**按住 `F3` 说话**（热键可改），松开后文字自动插入光标处。识别走 [DeepSeek 语音识别接口](https://api-docs.deepseek.com/zh-cn/guides/asr/)（`POST /v1/tools/asr`），支持 Windows ARM64 / x64（Win32/WinForms + Raw Input 单文件）与 Linux X11（GTK3 + Python）。

> 前身为 macOS 版菜单栏语音输入应用，本仓库先移植为 Windows 重制版，v0.2.0 起新增 Linux 版并换成 DeepSeek ASR。

## 功能

- **按住说话**：默认 `F3` 按住录音、松开识别（点按忽略，250ms 长按阈值防误触）；热键可在设置里修改，Windows 还支持「录制热键」实测绑定 `Fn` 等非常规键
- **准实时上屏**：说话停顿即切段流水识别，文字逐段跳进面板，不必等松开（API 为整段式，故为「停顿切段」的准流式）
- **面板自动呼出/消失**：按住热键时面板在光标旁置顶呼出（不抢焦点），松开/插入完成后自动隐藏
- **自动插入**：识别完成写入剪贴板并 `Ctrl+V` 到前台窗口，带「再次插入 / 复制」兜底
- **识别历史**：本地保存（Windows `%APPDATA%\Voice2Txt\history.jsonl`，Linux `~/.config/Voice2Txt/history.jsonl`），双击复制
- **余额查询**：设置窗口中自动显示 DeepSeek 账户余额（CNY/USD，含充值余额与赠金余额）
- **托盘风扇图标**：Linux 托盘显示 5 叶 Material 风格风扇图标，按风扇转速实时旋转（RPM 越高转得越快，0 停止），悬停显示实时风扇转速（RPM），点击打开主界面
- **开机自启**：设置内一键开关（Windows 写 HKCU Run 键；Linux 写 `~/.config/autostart/voice2txt.desktop`）
- **API Key 只存本机**：环境变量或配置文件，不进源码、不进产物、不进仓库

## 快速开始

### Windows

1. 从 [Releases](https://github.com/fwz233-RE/Voice2Txt/releases/latest) 下载对应架构的 zip（`win-arm64` 或 `win-x64`），解压
2. 运行 `Voice2Txt.exe`（单文件，图标已内置），首次启动填入 DeepSeek API Key（`sk-` 开头）
3. 光标点进任意输入框 → **按住 `F3`** 说话 → 松开，文字自动插入

### Linux

依赖：X11 会话（Xorg；Wayland 下无法做全局 Raw Input 热键）、Python 3.8+、PyGObject（GTK 3）、`parec`（PipeWire/PulseAudio 工具）或 `arecord`（alsa-utils）、`libXi` / `libXtst`（通常随桌面环境安装）。

```bash
python3 linux/voice2txt.py
```

首次运行填入 DeepSeek API Key。应用会出现在桌面应用列表（如 XFCE 的应用程序菜单 → Voice2Txt）：点击启动即显示界面；程序已在运行时再次启动不会开新实例，而是唤起已有窗口。关闭窗口后程序在后台继续响应热键；热键识别并粘贴完成后界面自动隐藏。系统托盘显示 5 叶风扇图标（悬停显示当前风扇转速 RPM），点击可打开主界面；可在设置里开启开机自启动。需要 X11 会话（Xorg），Wayland 下请改用 Xorg 会话登录。

## 使用

| 操作 | 效果 |
|---|---|
| **按住 `F3`**（默认，可在设置里改） | 开始录音，面板在光标旁呼出 |
| 松开（任一键） | 面板消失，识别完成后自动粘贴插入 |
| 按住「按住说话」按钮 | 同上，但**主窗口保持打开**（适合在窗口里连续使用） |
| 设置 → 录制热键… | 按下任意按键组合实测绑定（Windows 可用 `Fn` 等非常规键） |
| 设置 → 开机自启动 | 登录自动运行 |
| 再次插入 | 把窗口文字重新粘贴出去（Linux 会切回上一次的前台窗口） |
| 复制 / 清空 / 历史 | 剪贴板、清框、历史记录（双击条目复制纯文本） |
| 关闭窗口 | 缩到托盘，热键继续可用 |

热键格式：默认单键 `F3`（也可在设置里改成 `F4`、`Alt+F2` 等）。Windows 额外支持 `Fn` 与 `VK:500`（录制捕获的原始键 id）；Linux 使用普通键名，不支持 `Fn`。

### 关于 Fn 键（Windows）

`Fn` 多为键盘固件层按键，是否上报系统因键盘而异。Windows 版通过 Raw Input 捕获（含未映射键），部分键盘的 Fn 可直接绑定；若捕获不到，请用「录制热键」换绑其它键。

## 识别接口

DeepSeek 官方语音识别（ASR）工具接口：

- 端点：`POST https://api.deepseek.com/v1/tools/asr`（`config.txt` 的 `BASE_URL` 可覆盖，如代理）
- 鉴权：`Authorization: Bearer <DeepSeek API Key>`
- 请求：`multipart/form-data`，字段 `file` = 16-bit PCM WAV 或 Ogg Opus；单文件 ≤ 120 秒、≤ 8 MiB；本客户端上传 16 kHz 单声道 16-bit PCM WAV
- 语言：自动检测（中/英/日/韩等 21 种），无语言参数
- 响应：`{"request_id":"...","text":"...","duration_ms":3200}`
- 错误：401 Key 无效、413 超过 8 MiB、429 并发请求超限（单账号最多 50 并发）、503/504 服务繁忙或识别超时
- 该接口为**整段式**（无流式），故客户端做「停顿切段 + 并发识别」实现实时感

## API Key 配置

优先级：环境变量 > 配置文件（`API_KEY`，也接受 `DEEPSEEK_API_KEY`）：

```powershell
$env:DEEPSEEK_API_KEY = "sk-..."   # 或 VOICE_TO_TEXT_API_KEY
```

```bash
export DEEPSEEK_API_KEY="sk-..."
```

配置文件位置：

- Windows：`%APPDATA%\Voice2Txt\config.txt`
- Linux：`${XDG_CONFIG_HOME:-~/.config}/Voice2Txt/config.txt`（权限 600）

可参考 `config.example.txt`。**请勿把真实 Key 写进仓库、提交记录或截图**；泄露后立即到 DeepSeek 控制台撤销重建。

## 从源码运行 / 构建

### Windows

```powershell
.\build.ps1            # 产出 bin\Voice2Txt.exe（win-arm64 单文件）
.\build.ps1 -Arch x64  # win-x64 版本（产出 bin-x64\）
.\build.ps1 -InstallSdk # 没装 .NET SDK 8 时先装（arm64）
.\run.ps1              # 不构建直接跑（PowerShell 7 内存编译）
```

| 命令 | 产物 | 说明 |
|---|---|---|
| `.\build.ps1` | win-arm64 单文件 exe | 需 .NET SDK 8；图标嵌入 exe |
| `.\build.ps1 -Arch x64` | win-x64 单文件 exe | 普通 64 位机器用 |
| `.\build.ps1 -SelfContained` | 较大单文件 | 目标机器无需装 .NET |
| `.\build.ps1`（无 SDK 时） | .NET Framework 独立 exe | 兜底路径，ARM64 上走模拟 |

### Linux

源码可直接运行：

```bash
python3 linux/voice2txt.py
```

也可以打包成独立的单文件可执行程序（PyInstaller，依赖系统 GTK 3）：

```bash
pyinstaller --onefile --name voice2txt   --add-data "assets/icon_256.png:assets" --add-data "assets/fan_tray.png:assets"   linux/voice2txt.py
install -m 755 dist/voice2txt ~/.local/bin/voice2txt
```

再把 `voice2txt.desktop` 放到 `~/.local/share/applications/` 即可出现在应用列表；开机自启会以 `voice2txt --hidden` 启动，登录后只显示托盘风扇图标。

## 目录结构

```
Voice2Txt.cs         Windows 版全部源码（C# 单文件，Win32/WinForms）
linux/voice2txt.py   Linux 版全部源码（Python + GTK3 + X11 XInput2/XTest）
run.ps1              Windows 开发运行（内存编译）
build.ps1            Windows 构建脚本（SDK 原生 / 5.1 兜底）
index.html           GitHub Pages 项目主页
config.example.txt   配置示例（两平台通用）
assets/              Material 图标生成脚本与 icon.ico / icon_256.png
build/               SDK 构建的工程文件
```

## 故障排查

- **麦克风错误 / 没录到声音**：Windows 检查 设置 → 隐私 → 麦克风 允许桌面应用访问；Linux 检查 `parec`/`arecord` 与 PipeWire/PulseAudio 默认输入源（`pactl list short sources`）
- **识别报错 401**：确认填写的是 DeepSeek API Key（`sk-` 开头），必要时用 `BASE_URL` 检查端点
- **热键没反应**：Windows 用设置 → 录制热键实测绑定；Linux 确认当前是 X11（Xorg）会话，Wayland/XWayland 下拿不到全局按键
- **粘贴没进目标窗口**：用「再次插入」按钮（Linux 会激活上一次的外部前台窗口）；某些窗口不支持 EWMH 激活时先点一下目标窗口再说话
- **Linux 托盘图标不显示**：桌面环境不支持 XEmbed 托盘（如原生 GNOME）时可忽略，窗口功能不受影响

## License

MIT
