# DotWindow

A personal Windows client for text and image conversations with your Dot. Choose a model and reasoning level when starting a chat. Pick the thread from the sidebar to ask Dot to resume the same assistant later. The desktop UI is in Chinese.

[English home](../README.md) · [中文首页](../README.zh-CN.md) · [Setup and subscription prompts in Chinese](SETUP.md) · [Model list](GUIDE.md) · [Privacy](../SECURITY.md)

![DotWindow conversation view with offline sample text](images/chat.png)

## Why DotWindow

For people on a shared Plus allowance, handling everyday questions in Dot can leave more room for other work. According to [OpenAI’s shared usage guide](https://help.openai.com/en/articles/20001625-understanding-chatgpt-and-codex-shared-usage-limits), work Dot handles itself currently does not draw on the shared ChatGPT and Codex allowance. Tasks it starts in ChatGPT or Codex do count. [Dot has its own limits](https://help.openai.com/en/articles/20001530-getting-started-with-your-dot). DotWindow cannot tell how an individual assistant turn is metered or guarantee a particular usage outcome.

## Start on Windows

Use Python 3.13. From the project root in PowerShell, install the UI dependency and run the offline check.

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\DotWindow.cmd --self-test
```

1. Deploy [site/](../site/) as your own **owner-only** ChatGPT Site with MCP enabled, D1 bound as `DB` and all five migrations applied. Use your own Site ID in `.openai/hosting.json`. Run `node scripts/build.mjs` inside the private Site checkout.
2. Run `.\DotWindow.cmd --setup`. Enter your Site origin and the service credential for that specific Site. Configure `WINDOW_HASH` from the output and `WINDOW_WRAP` as a separate Base64-encoded 32-byte random key in Site secrets. Redeploy as needed. Keep credentials out of chat and source control.
3. Follow the [pairing guide](SETUP.md). The first verified `bridge.window.ready` subscription establishes ownership. Cancel it, then subscribe two distinct Dot conversations to `bridge.chat.a` and `bridge.chat.b`. A must handle `WB_CHILD_V1` using native assistant tools. Each lane must pass two exact echo checks.
4. Launch `DotWindow.cmd`. Press `Ctrl+N` to open a project window, `Ctrl+B` to toggle the sidebar, `Shift+Enter` for a line break and `Enter` to review and confirm a send.

Attach up to three images by pasting, dropping files or using the image button. When a child accepts only text, A describes the images for it after confirmation. A sees child conversations and processes one request at a time across them. B can handle its own request separately. Model availability, assistant references and subscription renewal depend on the platform. The client checks reported configuration and references but cannot independently attest to a remote assistant’s identity. Keep your Site private and avoid sending secrets.

DotWindow is an independent project unaffiliated with OpenAI.

## License

DotWindow is released under the [MIT License](../LICENSE), including v1.0.0.
