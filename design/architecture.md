# Agent Anywhere Architecture

## 1. Product Scope

Agent Anywhere runs on a personal computer. Its design supports starting tasks from WeChat or the web, continuing the same authorized conversation across channels, and finding previously uploaded files and generated artifacts. Codex or Pi executes tasks. The service manages conversations, task records, permissions, and delivery.

The current implementation supports one host, one user, and private WeChat chats with either Codex or Pi. It handles general tasks, provides context, and delivers results. Users can ask the agent to save a reusable approach after completing a task. A web connector is planned.

## 2. Modules and Dependencies

```mermaid
flowchart LR
    WX[WeChat connector] --> APP[component/runtime.py]
    WEB[Web connector] --> APP
    APP --> LOG[Conversation files]
    APP --> ART[Attachments and artifacts]
    APP --> MEM[Markdown memory]
    APP --> BE[Backend interface]
    BE --> CX[Codex]
    BE --> PI[Pi]
    APP --> WX
    APP --> WEB
```

| Location | Responsibility |
| --- | --- |
| `main.py` | Load configuration, initialize storage, the backend, and the connector, run the task and delivery loop, and handle shutdown signals. |
| `component/runtime.py` | Coordinate messages, conversations, backend execution, and delivery. Handle status and resend commands. |
| `component/log.py` | Write runtime logs and update conversation records atomically. |
| `connector/wechat.py` | Handle QR code linking, normalize WeChat messages, transfer CDN attachments, and report platform errors. |
| `connector/website.py` | Reserved for web authentication, conversation and task endpoints, file uploads, and authorized downloads through the application interface. |
| `backend/__init__.py` | Define the shared backend interface, requests, and results. Provide a factory, isolation, and process execution. |
| `backend/codex.py`, `backend/pi.py` | Translate execution requests into CLI calls, collect output and thread IDs, and handle timeouts and cancellation. |
| `component/` | Provide startup checks, structured logging, proxy configuration, and health checks. |
| `memory/` | Store readable summaries, detailed memory, and user-approved behavior rules. |
| `.agents/skills/` | Hold project skills that the operator installs and manages for Codex. |

`main.py` assembles the service. The application coordinates connectors and backends through their interfaces. The runtime and logging components own the conversation file format, and connectors own platform-specific message formats.

## 3. Interfaces and Permissions

The application receives normalized requests that identify the connector, external message, authenticated sender, conversation, text, and any attachments. A connector can submit a message, request task status, or resend a registered artifact. The service checks the sender's identity for each operation.

The execution request supplies the workspace, input, allowed attachment paths, output directory, backend thread, time limit, and permissions. The backend returns a reply and thread ID or reports a failure. The application validates and registers files in the output directory. Any standalone CLI entry point should reuse the same adapter and return JSON.

WeChat QR authorization links a local user to a private chat. The planned web connector will authenticate independently and associate the signed-in account with that local user on the server. The service resolves paths, workspaces, and backend names from configuration or the conversation record. User input can reference authorized resources. Attachments, web content, and memory summaries are task data. The server sets sandbox permissions and controls backend command-line options.

## 4. Data and Directories

Each conversation has one JSON file in `memory/log/`. It records message IDs, backend thread IDs, task results, attachment paths, and delivery status. The service keys each conversation by the connector account, linked user, and workspace. Incoming attachments and generated artifacts live in `memory/files/`. Backends create artifacts in a temporary directory. The service saves completed artifacts directly to `memory/files/` using unique disk names and sends them under their original names. The service atomically replaces conversation records and registers generated regular files as artifacts.

After a successful WeChat QR scan, the service writes the login token and SDK account metadata to `config/private/wechat/accounts.json`. It reads that file on restart. The path is relative to the project root. Future web secrets and other local credentials also belong in connector-specific directories under `config/private/`. Connectors manage any platform context tokens that require local persistence.

The service creates private directories with mode `0700` and saves credentials with mode `0600`. Updates use a temporary file in the same directory and an atomic replacement. Keep `config/private/` and local data under `memory/log/` and `memory/files/` out of version control. Mask private credentials from the backend. When the service and backend share an operating-system account, enforce that boundary with filesystem isolation or a separate runtime account. Keep tokens and signed CDN URLs out of routine logs.

## 5. Request Flow and Recovery

1. The connector authenticates the sender and normalizes the message. The application finds the conversation and deduplicates messages by platform ID. It registers attachment paths after a successful download and reports attachment failures to the user.
2. For an attachment-only message, save the files and acknowledge receipt. When the user sends task instructions later, look up the referenced file in the same conversation. Prefer a recent file that matches the description and ask the user when several files are plausible. Use file names or attachment identifiers to make follow-up references clear.
3. Execute messages in order to avoid concurrent changes to a backend thread. A task moves from `running` to `succeeded`, `failed`, or `timed_out`.
4. After execution, save the reply, artifacts, and updated thread ID. Track delivery separately through `pending`, `sending`, and `sent`. Use `failed` or `unknown` for unsuccessful or unconfirmed delivery. Keep the artifact when the platform reports an error.
5. For a WeChat attachment, request the upload URL, upload the encrypted file, obtain the download credential, and send the attachment message. Record delivery based on the send response. The planned web connector can provide an authorized download.
6. After a restart, mark unfinished tasks as `interrupted` and unconfirmed deliveries as `unknown`. Keep registered artifacts. The user can confirm the result and resend an existing artifact without rerunning the task.

## 6. Memory and Context

- **Conversation records** live in `memory/log/` and contain messages and task results. Keep credentials, temporary signatures, and internal debug data out of them.
- **Long-term memory** lives in `memory/memory.md`. Regular tasks and read-only heartbeats receive it as context. Record confirmed preferences, verified capabilities and limitations, and reusable findings. Regular tasks can submit a complete revision. Heartbeats can consolidate duplicates and improve the structure. The service validates and atomically applies updates, preserving manual edits made during the task. Memory revisions stay local.
- **Supplementary memory** can use `memory/attention.md` for recent goals and open tasks, with further detail in `memory/details/`. Important notes should be traceable to their sources.
- **Behavior rules** live in `memory/pipline.md`. Update them with user confirmation. Configuration and code govern permissions and runtime limits.
- **Attachment context** comes from structured conversation records. Backend threads provide conversational context. The runtime also supplies relevant file paths on each invocation. Recent messages, memory summaries, and attachment indexes can help rebuild context when a thread becomes unusable or the user switches backends.
- Include memory relevant to the user, workspace, and current task.

### Reusable Workflows

After a task, the user can ask the agent to save or revise its approach. Each workflow is a Markdown file in `memory/workflows/` within the current workspace. Record when it applies, the inputs, the steps, the tools it requires, and how to verify the result. The runtime includes a workflow index, and the backend reads a workflow when it applies. Workflows operate within existing tools and permissions. New dependencies, skills, or permission changes follow the deployment environment's rules.

## 7. Configuration and Health Checks

`backend` selects the backend for WeChat tasks. Codex and Pi keep separate thread IDs and share the same conversation records, attachments, and delivery logic. Pi collects replies from a JSON event stream and uses the local Pi configuration. Set `pi_model` to override its default model. Pi mounts the host filesystem read-only and provides writable mounts for the workspace, output, temporary files, and its configuration directory. Both backends hide credentials and service conversation logs.

`component/heartbeat.py` calls a backend every `heartbeat_interval_seconds` while the service is running. The default is 3600 seconds. Set the interval to `0` to disable it. The heartbeat follows the main backend unless `heartbeat_backend` selects another. Each invocation uses an independent read-only session with instructions from `heartbeat_prompt`. Heartbeats run serially with WeChat tasks, and their status is recorded in service logs.

`config.yaml` configures the workspace, executables, time limits, attachment limits, and proxies. The connector stores credentials obtained through QR authorization in `config/private/`. Deployment secrets can be supplied through the environment. Startup checks cover the workspace, backend executable, filesystem isolation, and pseudoterminal allocation. WeChat API, CDN, and backend service failures should identify the stage that failed. The attachment CDN and model services can use different proxy routing.

Runtime logs report message receipt, download, execution, upload, and delivery. Status checks should reveal recent task or delivery failures and whether the connector is still receiving messages. Shutdown cancels the current task. On restart, the service marks interrupted work from the saved conversation record.

## 8. Rollout and Acceptance

| Phase | Work | Acceptance |
| --- | --- | --- |
| 1. WeChat and task execution | Adapt WeChat linking and attachment handling from `wechat_bot`. Add backend execution, startup configuration, file-based conversations, and artifact registration. Run one poller per account. | Send an attachment and follow up with a task. The service uses the earlier attachment and delivers a downloadable result. The original file and artifact survive a restart. |
| 2. Recovery and operations | Add message deduplication, execution and delivery status, structured logs, manual resend, and startup checks. | A duplicate event creates no second task. Upload failures are reported. Resending reuses the existing artifact. Commands in the same conversation run in order. |
| 3. Web connector | Reuse the application and attachment storage. Add authentication, conversation selection, task status, and authorized downloads. | A linked web user can continue a WeChat conversation. Access to tasks and attachments requires authorization. |
| 4. Memory maintenance | Make memory updates traceable. | Each backend can use authorized attachments and memory for the same conversation. Backend failures have a consistent status. |

Check multi-turn tasks, duplicate attachment names, service restarts, CDN upload failures, and permission boundaries. Confirm downloads in a real WeChat chat. To verify workflow reuse, complete a new task, ask the agent to save its approach, and try a similar task in a new session.
