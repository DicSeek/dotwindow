# DotWindow

**English** · [简体中文](README.zh-CN.md)

**A third-party Dot desktop client for Windows. Choose your model, set the reasoning level, and pick up where you left off with the same assistant.**

Use **批量创建子助手** to select one verified Dot conversation and choose a model and reasoning level for each subagent. DotWindow requests creation one at a time. Channels such as A-01 and A-02 keep separate histories and assistant references while sharing the same subscription. Open a channel in the sidebar to resume its assistant.

**Windows x64** · Portable ZIP · [MIT](LICENSE)

The desktop interface and detailed guides are in Chinese. English setup instructions are included below.

![New chat with model and reasoning controls in the lower right](docs/images/new-chat.png)

## Desktop API preview

**Before switching builds**, drain the queue, exit the running service and back up the local data folder. Starting the new API migrates the scheduler database to schema version 2. Older builds may reject that file. Windows user protection covers pending background jobs and keyed foreground requests. Background jobs can resume before dispatch. Foreground clients must reconnect with the same identity, key and request body. Uncertain dispatches stay on their original lane for review.

HTTP clients may set a single X-DotWindow-Priority header to low, normal or high. Waiting jobs gain one level every 30 seconds. Diagnostics report lane scores, continuation hits, first and complete replies, and transport write times. Client receipt is tracked only when the authenticated client explicitly confirms it.

Open **API 管理** (API Management) below **通道池** in the sidebar. You can start or stop the local API, copy its address, check lane verification, and open the queue and diagnostics. Stopping the service releases the port. Pausing admissions keeps the port listening and stops new jobs from entering the queue. Both actions let accepted jobs continue.

The standard app starts with the API off. Users with an existing desktop API pairing can turn it on and approve requests individually. The switch applies to the current run. Native API launch settings still apply at startup. The API defaults to lane A and keeps its own lane settings. Use **设置默认通道** to choose the lanes for the next API startup. See the [queue and recovery guide](docs/NATIVE-API-SCHEDULER.zh-CN.md).

When reading older messages, click **最新消息** to return to the newest reply. The button counts new messages while you read. Chat and project windows open the latest 40 messages first. Scroll to the top or click **加载更早消息** to load an earlier page without losing your place.

## Dot project windows in 1.3.0

Press **Ctrl+N** to select a trusted folder. Each project window uses the Dot default model with low reasoning unless you choose otherwise. Choose a model and reasoning level before sending. Once an assistant is bound, open a new window to change its configuration. Each verified lane supports one active request. Automatic assignment prefers idle verified lanes. Select an authorized lane manually if only some support project operations. Windows stay on their original lane.

Read-only is the default. Reviewed mode lets you save selected text and run checks manually. The optional **项目完全访问** mode authorizes project operations for one open window. After sending a task, the client can automatically list, read, create and edit files, run preset checks and send results through your private Site to Dot. It stops after 24 operations per turn. Stopping revokes access without rolling back changes. Closing the window also revokes access.

Only use trusted projects without secrets. Project test scripts run as your Windows account and can access the network and files outside the folder. The built-in project window has no arbitrary shell interface. The separate preview offers an explicit CLI launcher for trusted projects. Each original conversation must accept PROJECT_V2 directly. Choose the corresponding lane, then copy its rules from the project tools menu.

## Get started

You need Dot, private ChatGPT Sites, Site service credentials, and event subscriptions. Choosing a model also requires access to Dot’s subagent tools. Available models and reasoning levels depend on your account.

1. Extract the entire ZIP and launch **DotWindow.exe**. No Python installation is required. Version 1.5.0 is unsigned and was tested offline on Windows x64.
2. Open the built-in guide to deploy your private Site and pair at least one Dot conversation. The ZIP includes a Site template and a setup wizard. Run `Setup.cmd` to review the pairing later. Select **检查已部署版本** to verify support for batched replies without sending a chat message.
3. Click **新建 Dot 子助手**, choose a model and reasoning level, then confirm your first message. Dot creates an assistant for that conversation.

## Everyday controls

| Action | How to use it |
| --- | --- |
| Ask about a screenshot | Paste with `Ctrl+V`, drop files, or use the image button. Attach up to three images per message. |
| Resume a chat | Select its title in the sidebar to request the same assistant. |
| Talk directly to Dot | Choose a verified lane to use that conversation’s existing settings. |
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

1. Deploy [site/](site/) as your own **owner-only** ChatGPT Site with MCP enabled, D1 bound as `DB` and all six migrations applied in order (0000 through 0005). Use your own Site ID in `.openai/hosting.json`. Run `node scripts/build.mjs` inside the private Site checkout.
2. Run `.\DotWindow.cmd --setup`. Enter your Site origin and the service credential for that specific Site. Configure `WINDOW_HASH` from the output and `WINDOW_WRAP` as a separate Base64-encoded 32-byte random key in Site secrets. Redeploy as needed. Keep credentials out of chat and source control.
3. When upgrading from 1.2.1, back up the Site database and apply `0005_pool.sql` once. A Site already on 1.3.x needs only the updated Worker. Keep its identity, access settings, database and secrets. The default channel term is 24 hours when the platform omits a duration. Follow the [pairing guide](docs/SETUP.md). The first verified `bridge.window.ready` subscription establishes ownership. Cancel it, then subscribe one distinct Dot conversation per enabled lane (`bridge.chat.a` through `bridge.chat.z`). One verified lane is sufficient. Each must handle `WB_CHILD_V1` using native assistant tools. Each lane must pass two exact echo checks.
4. Launch `DotWindow.cmd`. Press `Ctrl+N` to open a project window, `Ctrl+B` to toggle the sidebar, `Shift+Enter` for a line break and `Enter` to review and confirm a send.

## Privacy and message flow

Your private Site notifies Dot when you confirm a message. The desktop displays the completed reply. When a child accepts only text, the selected conversation describes the images for it after confirmation. Each lane sees the messages it routes and processes one request at a time. Model availability, assistant references and subscription renewal depend on the platform. The client checks reported configuration and references but cannot independently attest to a remote assistant’s identity. Keep your Site private and avoid sending secrets.

See [Privacy](SECURITY.md), [model and keyboard shortcuts](docs/GUIDE.md), and [build and test instructions](docs/DEVELOPMENT.md).

DotWindow is an independent project unaffiliated with OpenAI.

## License

DotWindow is released under the [MIT License](LICENSE), including v1.3.0.
