# cli-anything-desktop

让 AI agent 在**不抢前台、不动你鼠标键盘**的前提下，操作 Windows 桌面上的原生应用。

一个常驻在 Windows 机器上的小服务端（Python + pywinauto），对外只提供一组白名单动作的 HTTP+JSON 接口；agent 通过控件树定位元素，用控件模式和窗口消息在后台完成填值、点击、打字，并对每个写动作做**读回核对**——不认回执，只认状态真的变了。

## 应用场景

- 你在电脑前看视频、写东西，agent 同时在后台的记事本/设置/小工具里干活，互不打扰
- 自动化那些**没有 CLI、没有 API**的老牌 Windows 原生软件
- 远程（经 Tailscale 等内网）驱动一台 Windows 机器的桌面，做完即走、全程留痕

## 实际作用（动作清单）

| 动作 | 说明 |
|---|---|
| `health` | 服务存活检查 |
| `windows` / `foreground` | 列出顶层窗口 / 当前前台窗口是谁 |
| `snapshot` | 对某个窗口拍控件树快照，元素发令牌（如 `s3:e17`） |
| `set_value` | 后台给控件赋值（走 ValuePattern），写后读回核对 |
| `invoke` | 后台触发按钮/菜单（InvokePattern） |
| `bg_click` | 后台点击：先做命中测试，投不进明确拒绝，不抢前台 |
| `type_text` | 用 WM_CHAR 逐字直投目标窗口，不经过系统输入焦点 |
| `screenshot` | PrintWindow 拍后台窗口截图（窗口被遮挡也能拍） |
| `launch` | 启动白名单内的应用（记事本/计算器/画图/字符映射表） |

设计纪律（借鉴自 Cua Driver 的公开文档与实测）：

- **永远先试后台**，投不进去返回结构化错误 `background_unavailable`，绝不自作主张切前台
- **令牌有代际**：同一窗口拍新快照，旧令牌立即作废（`stale_token`），防 agent 对着过期界面乱点
- **结果契约**：写动作返回 `verified` 字段，以读回的实际状态为准

## 具体限制

- **只管控件规矩的原生应用**（Win32/WPF/WinForms 等暴露 UI Automation 的程序）
- Electron 应用（VS Code、Discord、Obsidian 等）、自绘画布、游戏：后台投递基本无效——这类软件请改走它自己的 CLI 或前台自动化工具，本工具明确拒绝、不会硬来
- 提权窗口（UIPI）动不了，这是 Windows 的安全边界
- `launch` 只允许白名单应用；服务端**没有任何执行任意命令/脚本的接口**
- 服务端只能跑在 Windows 上；客户端任意平台（纯标准库）

## 安全模型

- 默认只绑 `127.0.0.1:8765`；要远程用，请绑到 Tailscale 这类内网地址（环境变量 `CAD_HOST`/`CAD_PORT`），**不要暴露到公网**
- 每个请求都要带 token（`X-Token` 头），token 存在服务端同目录 `token.txt` 里，自己生成一串随机字符串即可
- 每个动作都写审计日志 `audit.log`（只记动作与目标，不记填入的文本内容）

## 安装与用法

服务端（Windows）：

```bat
pip install pywinauto
echo 一串足够长的随机字符串 > token.txt
python server.py
```

想让它随登录常驻：把 `run-server.vbs` 放进计划任务（登录时触发）或启动文件夹，它会隐藏窗口拉起服务端。

客户端（任意机器）：

```bash
cp client-config.example.json client-config.json   # 填上服务端的地址与 token
python client.py health
python client.py windows
python client.py snapshot <HWND>
python client.py set-value <快照:令牌> "要填的文字"
python client.py type <快照:令牌> "要打的字"
python client.py screenshot <HWND> -o out.png
```

客户端若需经 HTTP 代理才能到达服务端，设环境变量 `CAD_PROXY=http://host:port`。

## 测试状态

2026-12-03 在 Windows 11 笔记本实测 12 项过 11：后台填值中文读回逐字一致、WM_CHAR 直投核对通过、PrintWindow 截图与窗口尺寸严丝合缝、Electron 窗口按设计拒绝、三类写动作前后前台焦点不变。未过的一项是计算器验收——测试机自身的计算器应用未正常注册，与本工具无关。详见开发记录（DESIGN/TEST 文档未随发布版附带，结论以本节为准）。

## License

MIT © Sansheng
