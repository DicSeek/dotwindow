# DotWindow · 窗桥

[English](README.md) · **简体中文**

**DotWindow —— 支持自由选择模型、推理等级和原生续聊的第三方 Dot 桌面客户端。**

Windows x64 · v1.1.0 · 非官方个人项目

## Dot 项目窗口

按 **Ctrl+N** 选择可信的项目目录。每个窗口独立保存会话历史和子助手引用，统一请求 GPT-6 Luna、低推理。多个窗口可以同时整理材料和运行本机检查。Dot 消息共用 A 通道排队发送，需要完成 A、B 配对和验证。

首次发送默认附上目录与最多四个顶层文本文件的节选，可取消勾选。发送前请核对预览，筛选规则无法识别所有隐私内容。用「项目工具」追加文件节选或子目录清单。每次发送仍受 12,000 字节的通道限制，超长时请缩短正文或取消摘要。

默认只读。切换到「允许审核修改和检查」，选中回复文字后，可以保存为新文件或替换唯一匹配的原文。Git 检查、Python 测试和 npm test 需手动选择并确认。项目脚本按当前用户权限运行，可能访问项目外文件和网络。检查输出进入本机草稿。

客户端不调用 Codex CLI，也不自动执行 Dot 回复。Dot 根据已发送的文本和图片作答，不能自行浏览电脑。模型可用性和额度归属由平台决定。

## [下载 Windows x64 免安装版（约 37 MB）](https://github.com/DicSeek/dotwindow/releases/download/v1.1.0/DotWindow-v1.1.0-Windows-x64.zip)

完整解压 ZIP，双击 **DotWindow.exe**。无需安装 Python。首次使用请打开窗口内的离线指南，按步骤部署自己的私人站点、配对并绑定两个 Dot 对话。已完成配置的用户可以直接进入聊天。

需要支持私人 Sites、站点服务凭据、Dot 和事件订阅的账号。指定模型还需子助手权限。包内附站点模板和图形配置工具。可双击 `Setup.cmd` 再次查看配对摘要。

[SHA-256 校验文件](https://github.com/DicSeek/dotwindow/releases/download/v1.1.0/DotWindow-v1.1.0-Windows-x64.zip.sha256) · Windows 11 x64 已做离线启动测试 · 程序未签名

[首次配置](docs/SETUP.md) · [模型与使用说明](docs/GUIDE.md) · [数据与隐私](SECURITY.md) · [更新记录](CHANGELOG.md)

![DotWindow 新对话界面，左侧选择会话，右下方选择模型和推理等级](docs/images/new-chat.png)

DotWindow 把日常文字问答放进一个独立的桌面窗口。比如，开一个低推理对话修改文案，再开一个高推理对话讨论方案。下次点回左侧标题，就能请求 Dot 续接原来的子助手。图片中的会话均为离线演示数据。

## 为什么做它

对已启用共享额度的 Plus 用户来说，长时间写代码、做分析和日常聊天可能挤在同一份用量预算里。做这个工具的初衷很简单，**把适合 Dot 的日常问答交给 Dot，尽量把共享额度留给需要它的工作。**

- 根据 OpenAI 的[共享额度说明](https://help.openai.com/en/articles/20001625-understanding-chatgpt-and-codex-shared-usage-limits)，目前由 Dot 自己完成的工作不扣 ChatGPT 与 Codex 的共享额度。Dot 在 ChatGPT 或 Codex 另开的任务会计入。Instant 纯文字聊天本身也不扣这份共享额度。
- Plus 的 Dot 有自己的每日工作上限，具体规则可能调整。参见 [Dot 使用说明](https://help.openai.com/en/articles/20001530-getting-started-with-your-dot)。
- **子助手的每一轮如何计量，客户端无法判定。** 选择模型只会向 Dot 提交配置请求。请结合 Dot 活动记录和「设置 → 用量」查看实际变化。项目不承诺零消耗或无限次数。

## 怎么聊

| 想做什么 | 操作 |
| --- | --- |
| 看图提问 | 点击图片按钮、拖放图片或按 Ctrl+V 粘贴，每次最多 3 张。子助手只支持文字时，由 A 识图转述 |
| 指定模型 | 点「新建 Dot 聊天」，选择模型及推理等级，确认发送首条消息后由 Dot 创建子助手 |
| 接着上次聊 | 在侧栏点回会话。若引用已失效，会提示失败，不自动换模型或重建 |
| 直接问 Dot | 选择「窗桥 A」或「窗桥 B」，沿用该对话的配置 |
| 管理会话 | 按标题搜索、重命名、归档或恢复，按 `Ctrl+B` 折叠侧栏 |

![DotWindow 多轮对话，底部显示当前会话的模型与推理等级](docs/images/chat.png)

## 从源码运行

准备一台 Windows 电脑、Python 3.13，以及具备 **Dot、私人 ChatGPT Sites、插件事件订阅和子助手工具** 的账号。每位用户部署自己的私人站点并绑定两个不同的 Dot 对话。公开源码中没有共享服务或预设凭据。

在仓库根目录打开 PowerShell，安装界面依赖并运行离线自检。

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\DotWindow.cmd --self-test
```

看到 `offline UI OK` 表示桌面组件可以启动。接下来按[首次配置](docs/SETUP.md)部署站点、运行 `.\DotWindow.cmd --setup`、绑定 A 和 B 并各验证两次。完成后双击 **DotWindow.cmd** 即可使用。

## 消息去哪里

```text
Windows 桌面端  ⇄  仅自己可见的 Sites 站点  ⇄  Dot 主对话 A  ⇄  指定的子助手
                                         ↳  Dot 独立对话 B
```

每次发送都要手动确认。站点用事件通知 Dot 取件，桌面端收到完整回复后显示。A 和所有子助手共用一个处理位置，B 可单独收发。A 能看到子助手的消息。站点和 Dot 处理时能读取正文，请勿发送凭据。详见[数据与隐私](SECURITY.md)。

## 开发与验证

- [windowbridge/](windowbridge/) 包含桌面端、收发协议与本机存储。
- [site/](site/) 包含私有 Worker、建表脚本和部署模板。
- [tests/](tests/) 提供 Windows 单元测试和内存数据库模拟的事件测试。
- [构建与测试](docs/DEVELOPMENT.md) 说明如何验证源码包。测试不需要真实站点。

DotWindow 为独立项目，与 OpenAI 无隶属关系。模型、权限、事件投递及用量政策由平台决定。

## 许可证

DotWindow 采用 [MIT 许可证](LICENSE) 开源，涵盖首版及本版。
