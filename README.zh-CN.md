# D5 Forum

[English](README.md) · [更新记录](CHANGELOG.md)

在桌面 AI 助手中浏览和搜索 [D5 中文论坛](https://forum.d5render.cn) 和 [D5 国际论坛](https://forum.d5render.com)，查看回复和私信，上传截图、发帖、回复、编辑或删除内容。浏览公开内容可以不登录，需要登录时通过浏览器授权，无需把密钥发给 AI。

## 安装

需要 Windows（PowerShell）或 macOS、Python 3.10 以上版本（含 3.10）、网络连接，以及允许执行本地脚本的桌面 Agent。匿名浏览只用 Python 标准库。首次授权还需要 `venv`、`pip`、`cryptography>=42`、默认浏览器和可用的本机端口 `127.0.0.1:17890`。

**手动安装：只复制 [skills/d5-forum](skills/d5-forum) 这个文件夹**，保留里面的 `scripts` 和 `agents`。按使用的客户端选择一个位置，安装后的文件路径应为：

- Cursor：`~/.cursor/skills/d5-forum/SKILL.md`
- Claude Code：`~/.claude/skills/d5-forum/SKILL.md`
- Codex：`~/.agents/skills/d5-forum/SKILL.md`

`~` 代表当前用户的主目录，Windows 下可在资源管理器输入 `%USERPROFILE%`。从旧版升级时，替换原 Skill 目录，避免多套同名指令并存。不要把整个仓库复制到 Skill 目录。

**命令行安装（可选）：** 安装 Node.js 后，在解压后的仓库根目录运行：

```sh
npx skills add . --skill d5-forum -g
```

若已发布到 GitHub，把 `OWNER/REPO` 替换成实际的用户名和仓库名：

```sh
npx skills add OWNER/REPO --skill d5-forum -g
```

打开新对话，试着说：“使用 d5-forum，匿名查看 D5 中文论坛最新的 5 个主题。” 如果客户端没有识别，先确认 `d5-forum` 目录下直接包含 `SKILL.md`，再重启客户端。

## 检查本地环境

在仓库根目录执行对应命令。`--help` 不联网也不读取登录信息。若已安装到客户端，请替换成对应启动器的完整路径，保留引号。草稿和截图的相对路径始终以当前工作目录为准。

Windows PowerShell：

```powershell
& ".\skills\d5-forum\scripts\run.ps1" --help
```

macOS 终端：

```sh
/bin/sh "./skills/d5-forum/scripts/run.sh" --help
```

如果 PowerShell 不允许执行脚本，请遵守设备管理策略。也可以用已获准的 Python 3.10+ 直接检查：`py -3 -B ".\skills\d5-forum\scripts\d5_forum_tool.py" --help`。

## 账号授权

1. 只看公开内容可跳过授权。要查看个人回复或私信，可以说：“帮我用只读权限连接 D5 中文论坛。” 若需要发帖，请求读写权限。默认是 `read,write`。
2. 如果缺少授权依赖，助手会先询问能否下载 `cryptography`。同意后，脚本会在专用虚拟环境里安装并继续本次授权，不修改系统 Python。拒绝则停止，不影响匿名浏览。
3. 在浏览器确认域名、账号和权限后，点击 **Authorize**。授权窗口有效期为 15 分钟。完成后请助手检查连接状态。两个论坛要分别授权，端口占用时请先完成前一次授权。

如果 WorkBuddy 只显示 `missing_dependency`，确认你愿意安装后，可以回复：“同意安装授权依赖，请在刚才的 connect 命令后加上 `--install-deps`，保持原站点和权限不变。” 不要单独再发起一次授权。遇到 `dependency_setup_failed` 时，请根据失败步骤检查 Python 的 `venv`、`pip` 或网络。

手动运行时，前台交互终端会显示 `[y/N]`，回车默认拒绝。`--detach` 模式不等待键盘输入。只想预装依赖时，可将上方命令中的 `--help` 改为 `setup`。启动器会自动复用专用虚拟环境，无需激活：

- Windows：`%LOCALAPPDATA%\D5ForumCLI\venv`
- macOS：`~/Library/Application Support/D5ForumCLI/venv`

账号凭据按站点分开保存，Windows 使用 DPAPI，macOS 使用钥匙串。同一系统用户下具备相应访问权限的应用可能复用该连接。不要分享授权回调地址、密钥或私信内容。

## 对话示例

- “在国际论坛搜索最近关于显存不足的讨论，总结解决方案。”
- “查看中文论坛有哪些未读回复和提及。”
- “把当前项目里的 `draft.md` 整理成国际论坛反馈帖，附上 `error.png`，先给我预览。”
- “帮我回复主题 12345 的第 3 楼，先不要发送。”

上传、发帖、回复、编辑和删除默认只预览。助手应展示目标站点和内容，等你明确确认后再操作。直接调用命令时，`--confirm` 会立即提交，不会再弹出确认框。收到 `pending_review` 表示正在审核，请勿重复提交。

## 断开与撤销

让助手“断开 D5 中文论坛连接”会移除该站点的本地凭据。要撤销服务端授权，还需到[中文论坛安全设置](https://forum.d5render.cn/my/preferences/security)或[国际论坛安全设置](https://forum.d5render.com/my/preferences/security)移除对应应用。

## 测试与发布

在独立开发环境中安装 `PyYAML`，从仓库根目录运行 `python -B -m unittest discover -s tests -v`。测试使用临时目录和空依赖清单模拟安装，论坛写入使用模拟接口。它们不能替代真实浏览器授权和钥匙串测试。

正式发布前，建议在 Windows 和 macOS 分别用测试账号验证：只读授权 → 重启助手 → 检查连接 → 断开连接 → 在论坛撤销授权。
