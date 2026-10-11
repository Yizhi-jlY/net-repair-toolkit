# 网络检修工具

浅色桌面程序：打开后先看当前网络能不能用，再按问题修复 FastABC、ChatGPT、访客 Wi-Fi 登录页；实验室 SSH / Cursor / Codex / Y 盘按需启用。

## 分享给同学

**只发这一个文件即可：** `网络检修工具.exe`（本目录或 `release\` 里）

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

1. 在设置里打开「使用实验室服务」，并勾选「我需要同时使用校园 VPN 和 ChatGPT」。
2. 先开 **Cisco Secure Client（AnyConnect）** 连学校 VPN，用来 `ssh lf2`。
3. FastABC 用 **规则/代理模式（SOCKS）**，不要开全局 TAP，用来上 ChatGPT。
4. 再点对应问题的「修复此问题」，或一键修复。SSH 绑定只在修复远程连接时写入，检查网络不会改配置。

两个都开「全局隧道」会抢默认路由，SSH 和 ChatGPT 会互相挤掉。

## 本机开发

```bat
python app.py
```

依赖：Windows 自带的 `curl.exe`、`ssh`（可选）。打包需要 PyInstaller：

```bat
python -m pip install -r requirements.txt
powershell -ExecutionPolicy Bypass -File build_exe.ps1
```

打包结果：

- `dist\NetRepairToolkit.exe`（内部名，避免中文打包编码问题）
- 复制为同目录 `网络检修工具.exe` 和 `release\网络检修工具.exe`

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
