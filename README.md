# DotWindow

**English** · [简体中文](README.zh-CN.md)

**A third-party Dot desktop client for Windows. Choose your model, set the reasoning level, and pick up where you left off with the same assistant.**

Start a quick chat to polish a draft, then open another with a higher reasoning level to review a plan. Click either title in the sidebar to ask Dot to resume the original assistant using its native tools. If the reference has expired, DotWindow tells you instead of silently changing models or starting over.

**[Download for Windows x64](https://github.com/DicSeek/dotwindow/releases/download/v1.1.0/DotWindow-v1.1.0-Windows-x64.zip)** · Portable ZIP, ~37 MB · [Release notes and checksums](https://github.com/DicSeek/dotwindow/releases/tag/v1.1.0) · [MIT](LICENSE)

The desktop interface and detailed guides are in Chinese. English setup instructions are included below.

![New chat with model and reasoning controls in the lower right](docs/images/new-chat.png)

## Dot project windows

Press **Ctrl+N** and select a trusted project. Each window keeps its own conversation and requests GPT-6 Luna with low reasoning. Windows queue messages through Dot A. Your existing A and B pairing must be verified.

Review the proposed folder listing and excerpts from up to four top-level files before sending. Uncheck the summary to omit it. Project tools let you include file excerpts, save selected reply text, replace a unique match or run a preset check. Writes and checks require explicit approval. Project scripts run with your Windows account permissions. Only run them in trusted folders.

The client does not call Codex CLI or execute model replies automatically. Dot works from the material you confirm. Availability and usage accounting depend on the platform.

## Get started

You need Dot, private ChatGPT Sites, Site service credentials, and event subscriptions. Choosing a model also requires access to Dot’s subagent tools. Available models and reasoning levels depend on your account.

1. Extract the entire ZIP and launch **DotWindow.exe**. No Python installation is required. Version 1.1.0 is unsigned and was tested offline on Windows 11 x64.
2. Open the built-in guide to deploy your private Site and pair two different Dot conversations. The ZIP includes a Site template and a setup wizard. Run `Setup.cmd` to review the pairing later.
3. Click **新建 Dot 聊天**, choose a model and reasoning level, then confirm your first message. Dot creates an assistant for that conversation.

## Everyday controls

| Action | How to use it |
| --- | --- |
| Ask about a screenshot | Paste with `Ctrl+V`, drop files, or use the image button. Attach up to three images per message. |
| Resume a chat | Select its title in the sidebar to request the same assistant. |
| Talk directly to Dot | Choose 窗桥 A or 窗桥 B to use that conversation’s existing settings. |
| Organize chats | Search by title, rename, archive, or restore chats. Press `Ctrl+B` to toggle the sidebar. |

![Conversation showing the active model and reasoning level](docs/images/chat.png)

Both screenshots use offline sample conversations.

## Why DotWindow

For people on a shared Plus allowance, handling everyday questions in Dot can leave more room for other work. According to [OpenAI’s shared usage guide](https://help.openai.com/en/articles/20001625-understanding-chatgpt-and-codex-shared-usage-limits), work Dot handles itself currently does not draw on the shared ChatGPT and Codex allowance. Tasks it starts in ChatGPT or Codex do count. [Dot has its own limits](https://help.openai.com/en/articles/20001530-getting-started-with-your-dot). DotWindow cannot tell how an individual assistant turn is metered or guarantee a particular usage outcome.

## Run from source on Windows

Use Python 3.13. From the project root in PowerShell, install the UI dependency and run the offline check.

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\DotWindow.cmd --self-test
```

After the check prints `offline UI OK`, pair your conversations. For the portable build, use the setup wizard and `DotWindow.exe` in place of the source commands.

1. Deploy [site/](site/) as your own **owner-only** ChatGPT Site with MCP enabled, D1 bound as `DB` and all five migrations applied. Use your own Site ID in `.openai/hosting.json`. Run `node scripts/build.mjs` inside the private Site checkout.
2. Run `.\DotWindow.cmd --setup`. Enter your Site origin and the service credential for that specific Site. Configure `WINDOW_HASH` from the output and `WINDOW_WRAP` as a separate Base64-encoded 32-byte random key in Site secrets. Redeploy as needed. Keep credentials out of chat and source control.
3. Follow the [pairing guide](docs/SETUP.md). The first verified `bridge.window.ready` subscription establishes ownership. Cancel it, then subscribe two distinct Dot conversations to `bridge.chat.a` and `bridge.chat.b`. A must handle `WB_CHILD_V1` using native assistant tools. Each lane must pass two exact echo checks.
4. Launch `DotWindow.cmd`. Press `Ctrl+N` to open a project window, `Ctrl+B` to toggle the sidebar, `Shift+Enter` for a line break and `Enter` to review and confirm a send.

## Privacy and message flow

Your private Site notifies Dot when you confirm a message. The desktop displays the completed reply. When a child accepts only text, A describes the images for it after confirmation. A sees child conversations and processes one request at a time across them. B can handle its own request separately. Model availability, assistant references and subscription renewal depend on the platform. The client checks reported configuration and references but cannot independently attest to a remote assistant’s identity. Keep your Site private and avoid sending secrets.

See [Privacy](SECURITY.md), [model and keyboard shortcuts](docs/GUIDE.md), and [build and test instructions](docs/DEVELOPMENT.md).

DotWindow is an independent project unaffiliated with OpenAI.

## License

DotWindow is released under the [MIT License](LICENSE), including v1.1.0.
