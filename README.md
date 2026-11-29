# 网络检修工具

浅色桌面程序：打开后先看当前网络能不能用，再按问题修复 FastABC、ChatGPT、访客 Wi-Fi 登录页；实验室 SSH / Cursor / Codex / Y 盘按需启用。

## 分享给同学

**只发根目录这一个文件：** `网络检修工具.exe`。打包后不会保留 `dist` 或 `release` 中的副本。

- 不包含任何人的 SSH 私钥或账号。
- 没有实验室服务器的同学：直接双击即可。首页没有场景选择，也不会出现 SSH / Cursor / Codex / Y 盘。
- 打开软件只做只读的基础网络检查（会探百度 HTTPS）。完整检查和修复要你自己点按钮。
- 点问题卡片只展开原因；「修复此问题」才会改系统配置，高风险操作会先说明影响。
- 有 `lf2` 等服务器：到「设置」打开「使用实验室服务」，再填写已经能 `ssh 主机名` 登录的别名。Codex 远端端口留空即可自适应。
- 朋友电脑需要已安装 FastABC（若要用加速器）。Windows 10/11 即可，无需再装 Python。
- 首次运行可能被 SmartScreen 拦截，选「仍要运行」。

不要把 `%LOCALAPPDATA%\NetRepairToolkit\config.json` 或 `~/.ssh` 私钥一起发出去。

## 访客 Wi-Fi（要弹出登录页）

公共 Wi-Fi 会拦截普通网页，并跳到**当前网络自己的**登录页。每家店的地址都不一样，软件按 HTTP 检测页的跳转/劫持自动找，不写死某个学校或某家店的网址。

1. 连上访客 Wi-Fi 后，首页会显示「需要先完成网页登录」。
2. 点「处理网页登录」：只清系统/WinHTTP 代理、退出 FastABC、必要时断开校园 VPN，然后打开当前 Wi-Fi 给出的登录页。一键修复此时也只做这一步。
3. 登录页能用 HTTP 打开，即视为本机网络配置已通畅。验证码仍需你在浏览器里完成。
4. 若浏览器把地址改成 HTTPS 后提示「连接已关闭」，请改用弹出的 http 链接，不要手工换成别的固定登录站。
5. 点「我已完成登录，重新检查」，确认网页能打开后，再修 FastABC / ChatGPT。
6. 登录页、本机 SOCKS/HTTP 端口、Codex 远端端口都由软件自行查找，不必事先知道。自动找不到登录页时，可把浏览器地址栏填进「手动填写登录网址」当线索。

已经能打开百度的校园网或手机热点，不会因为残留代理就被当成访客登录网。

## 宿舍热点 + 学校 VPN + FastABC

校外 WiFi / 手机热点没有校园网时：

1. 在设置里打开「连接实验室服务器」，并勾选「校园 VPN 与代理」。
2. 先开 **aTrust**（华东师大：`vpn.ecnu.edu.cn`）或 Cisco Secure Client 连学校 VPN，用来 `ssh lf2`。软件会自动识别 VPN 网卡并把 SSH 绑定到它。
3. FastABC 用 **规则/代理模式（SOCKS）**，不要开全局 TAP，用来上 ChatGPT。
4. 再点对应问题的「修复此问题」，或一键修复。SSH 绑定只在修复远程连接时写入，检查网络不会改配置。

两个都开「全局隧道」会抢默认路由，SSH 和 ChatGPT 会互相挤掉。

## 校园网 + FastABC + 实验室

已连接校园网时，在首页选择「校园网 + FastABC」。工具保留 SSH、Cursor、Codex 和 Y 盘等已启用的实验室检查，SSH 使用当前网络路由，FastABC 用规则/代理模式访问外网；此模式不要求登录校园 VPN。首次使用仍需在设置中填写 SSH 别名并启用所需模块。离开校园网后，可切换到「校外实验室」，连接校园 VPN 后再访问服务器。

## 服务器 Codex 无法登录 / Can't sign in

在「服务器 Codex」卡片展开后点「登录帮助」，可以复制服务器登录命令。先修复隧道，再在服务器终端运行：

```sh
. "$HOME/.config/codex-network/env.sh"
codex login --device-auth
```

按终端提示，在本机浏览器打开官方链接并输入一次性代码。设备代码登录需要在 ChatGPT 安全设置或工作区权限中启用。这是 [OpenAI 官方建议的远程服务器登录方式](https://developers.openai.com/codex/auth/#login-on-headless-devices)。浏览器里的账号验证仍需本人完成。

如果采用普通浏览器登录，从本机另建 `ssh -L 1455:localhost:1455 你的SSH主机别名`，在该会话加载上面的环境文件，再运行 `codex login`。本机 1455 端口必须空闲。登录回调需要本地转发，现有 `ssh -R` 反向代理隧道不能代替它。

自动绑定模式会按 SSH 主机当前路由选择本机出口地址；VPN 地址或网络路由变化后，后台隧道会重新选择出口并重连。代理和远端监听端口会从运行中的服务及实际监听状态发现；首选端口都被占用时，由服务器分配空闲端口。

- 已运行的 Codex 不会自动继承修复后的环境变量。检查发现旧代理会话时，Codex 卡片会提供「刷新过期会话」：确认后只停止当前 SSH 用户下代理设置过期的 Codex 进程；VS Code 扩展会话可由扩展宿主重新拉起，终端会话需重新运行 Codex。正在执行的任务会中断，其他用户、SSH 和 VS Code Server 不受影响。
- 工具探测模型接口、API 和登录服务，只验证匿名 HTTPS 请求。401/405 可以说明服务可达；403 可能涉及浏览器验证或节点限制。检查通过不等于账号登录成功，也不保证推理或 WebSocket 正常。
- 新版会检查后台锁和检测时间，避免把旧的健康记录显示成当前正常，并汇总正在运行的 Codex 是否仍使用旧代理。
- 后台仍在运行且近期网络探测通过时，显示“网络链路正常”。旧监控没有独立登录探测、或会话使用了其他代理路径，都只作说明，不据此要求重建隧道、重新登录或重启正在工作的 Codex。账号登录状态没有核验不等于账号异常。
- 新版让后台监控和 HTTP 转发拥有独立的打包资源目录，避免关闭主界面后，后台因临时脚本被删除而持续断开。此修复遵循 [PyInstaller 的后台子进程要求](https://pyinstaller.org/en/stable/common-issues-and-pitfalls.html#using-sys-executable-to-spawn-subprocesses-that-outlive-the-application-process-implementing-application-restart)。

开发验证：`python -m unittest discover -s tests`。

## VS Code 远程 Codex：界面无法启动

`Codex could not start / The extension could not start its user interface` 是扩展内嵌界面的启动提示，现有代理隧道修复不能代替这类检查。当前安装的扩展源码在 `renderer_ready_timeout` 时显示这段提示；模型后端与已有任务仍可能正常。

打开「更多操作 → Codex 扩展界面无法启动…」，先点「只读检查」。它独立检查 Windows VS Code 的 Codex 包、服务器 `.vscode-server` / Insiders 扩展文件，以及有限范围的近期日志。只输出错误分类和路径，不输出日志原文或读取账号凭据。文件检查通过不等于界面已恢复；不会因此把网络卡片改成异常。

- 「备份并重建本机界面缓存」：须先在任务结束后正常关闭 VS Code。只将可再生的 Cache、Code Cache、GPUCache、Service Worker 缓存改名备份，保留 User 目录、设置、登录与会话数据。进程状态无法确认时拒绝操作。
- 「停止 Codex 并修复服务器扩展」：这是会中断任务的显式操作，点击时会显示 SSH 目标、实际登录用户名及 UID。确认用户名必须与服务器当前 UID 的系统账号精确一致；例如本机配置的 `jlyao`（UID 2019），不会把昵称 `jly` 当作另一个账号去匹配。仅向该 UID 下身份核验通过的 Codex 进程发送 SIGTERM；退出并复查后，直接用官方安装器覆盖安装 `openai.chatgpt` 的现有版本。按当前约定不创建备份，不复制、移动或主动删除原扩展目录，失败也不伪称可以自动回滚。不会停止其他用户、VS Code Server、Node、SSH 或代理。进程身份未知、系统不支持安全 pidfd 信号、退出超时或出现新 Codex 进程时，会停止流程，不扩大结束范围或发送 SIGKILL。
- 普通只读检查以及原有受保护的扩展修复接口不会停止进程。停止会话授权只对应上述明确按钮，不会变成普通网络“一键修复”的全局配置。
- 重装成功只表示扩展文件安装完成。任务结束后在 VS Code 执行 `Developer: Reload Window`，再打开侧栏验证；软件不会自动重载窗口。缓存或缺文件以外的兼容性、系统库、扩展本身缺陷仍可能需要进一步排查。

只读命令行检查：`网络检修工具.exe --codex-ide-check`。扩展管理方式参考 [微软 VS Code CLI](https://code.visualstudio.com/docs/configure/command-line)，安装位置说明见 [Remote Development FAQ](https://code.visualstudio.com/docs/remote/faq)。

## 检查耗时与专项复查

操作记录会显示每个阶段的耗时，底部状态栏同步显示最近完成的阶段。修复执行、修复后验证和整个操作分别计时。

同一轮检查共享网卡、VPN、进程、系统代理和端口采集结果；每次新检查及修复后复查都会重新采集。进程列表优先通过 Windows 的只读 Toolhelp 接口获取，失败时回退到原来的 `tasklist`，无需额外安装依赖。

Codex、Cursor / SSH、Y 盘的专项修复只复查相关依赖。未复查的卡片会注明“含上次检查结果”并保留原检测时间。若发现网卡、DNS、VPN、TAP 或代理端口变化，则自动扩大为完整复查。修改系统代理、VPN、DNS、网页登录等影响较广的操作仍然完整复查。

一次本机实测：完整检查从 **26.8 秒降至 10.7 秒**，Codex 专项复查约 **2.9 秒**；各轮进程列表和代理端口均仅采集一次。这是当时网络和系统负载下的观测值，外部网站响应、SSH 和系统接口异常仍会影响耗时。

Windows 接口依据：[微软 Toolhelp 文档](https://learn.microsoft.com/en-us/windows/win32/api/tlhelp32/nf-tlhelp32-createtoolhelp32snapshot)。

## 本机开发

```bat
python app.py
```

依赖：Windows 自带的 `curl.exe`、`ssh`（可选）。打包需要 PyInstaller：

```bat
python -m pip install -r requirements.txt
powershell -ExecutionPolicy Bypass -File build_exe.ps1
```

打包结果：根目录唯一的 `网络检修工具.exe`。打包脚本会先关闭工作区内正在运行的本工具，再删除中间 EXE 和旧副本。

图标：`assets\app.ico`。改图标后重新执行 `build_exe.ps1`。

## 目录

| 路径 | 说明 |
|------|------|
| `app.py` | 主界面 |
| `engine/` | 诊断、端口扫描、ABC / Cursor / Codex / Y 盘 |
| `resources/` | 随 exe 打包的脚本 |
| `assets/app.ico` | 程序图标 |
| `build_exe.ps1` | 一键打包 |
| `网络检修工具.exe` | 当前可分享版本 |
