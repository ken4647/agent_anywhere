# Agent Anywhere

Use a local Codex or Pi installation from a private WeChat chat. Send tasks and attachments together or in separate messages. Ask the agent to save a proven approach as a workflow when you want to reuse it.

## Installation

You need Linux, Python 3.11 or later, Bubblewrap (`bwrap`), and a signed-in Codex or Pi CLI. Install the backend selected in your configuration.

Create an isolated Python environment from the project directory:

```bash
cd ~/agent_anywhere
python3.12 -m venv .venv_agent_anywhere
.venv_agent_anywhere/bin/python -m pip install \
  wechat-agent-sdk==0.2.1 httpx==0.29.0 qrcode==8.2 "PyYAML>=6,<7"
```

If `python3.12` is unavailable on your PATH, use the full path to an installed interpreter. For example, a Miniconda installation may provide `~/miniconda3/bin/python3.12`.

## Start the Service and Link WeChat

```bash
.venv_agent_anywhere/bin/python main.py --check
.venv_agent_anywhere/bin/python main.py
```

`--check` verifies local dependencies, backend executables, filesystem isolation, and pseudoterminal allocation. On the first launch, scan the terminal QR code with WeChat and confirm authorization. Once the service reports that it is running, send a message from the linked chat. Later launches reuse the saved credentials. Press `Ctrl+C` to stop the service.

Run one polling process per WeChat bot. If `wechat_bot` is still using the same account, stop it before starting Agent Anywhere.

## Configuration

The service reads [config.yaml](config.yaml) from the project root by default. Use `main.py --config PATH` to select another file. Restart the service after changing the configuration.

| Setting | Default | Purpose |
| --- | --- | --- |
| `workspace` | `"."` | Working directory for the agent. Relative paths resolve from the project root. |
| `backend` | `"codex"` | Backend for WeChat tasks. Set to `"codex"` or `"pi"`. |
| `codex`, `pi` | `"codex"`, `"pi"` | CLI executable names or paths. |
| `execution_timeout_seconds` | `600` | Maximum time for one backend invocation, in seconds. |
| `attachment_limit_mib` | `25` | Size limit per attachment, in MiB. |
| `heartbeat_interval_seconds` | `3600` | Interval between scheduled backend calls. Set to `0` to disable them. |
| `heartbeat_backend` | `null` | Uses `backend` by default. You can select either backend explicitly. |
| `heartbeat_prompt` | Review the workspace and outstanding tasks | Instructions for each independent read-only heartbeat session. The service also reviews and saves any validated revision to long-term memory. |
| `proxy` | `null` | Uses the environment's proxy settings by default. The WeChat attachment CDN bypasses the proxy. |

To use Pi, set `backend` to `"pi"`. Pi uses its configured model unless you set `pi_model`. It resolves its configuration directory from `pi_agent_dir`, then `PI_CODING_AGENT_DIR`, then `~/.pi/agent`. Codex and Pi maintain separate threads, so you can resume a thread by switching back to its backend.

## WeChat Usage

Describe a task in the chat or send files first and follow up with instructions. After a task, you can ask the agent to save its approach as a workflow for similar requests.

Send these built-in commands as standalone text messages. The service handles them directly.

| Command | Purpose |
| --- | --- |
| `/help` | Show available commands. |
| `/status` | Show recent tasks and delivery status. |
| `/new` | Start a new session for the current backend on the next task. |
| `/resend` | Resend files from the most recent task with artifacts. |
| `/resend TASK_NUMBER` | Resend files from a specific task. |

Run `.venv_agent_anywhere/bin/python main.py --status` locally to inspect task and delivery records.

## Data Locations

| Path | Contents |
| --- | --- |
| `config/private/wechat/accounts.json` | WeChat credentials and account information. |
| `memory/memory.md` | Long-term memory, including confirmed preferences and verified capabilities or limitations. Regular tasks can propose updates. Heartbeats can consolidate duplicate entries and organize the file. |
| `memory/log/` | Conversation records, backend thread IDs, and delivery status. |
| `memory/files/` | Incoming attachments and completed artifacts. The service stores new artifacts directly in this directory and sends them under their original names. |
| `memory/workflows/` in the workspace | Reusable workflows saved at the user's request. |

Keep `config/private/`, local conversation records, and private attachments on the host. See [Architecture](design/architecture.md) for module responsibilities and [Agent.md](Agent.md) for guidance for the model.

## Troubleshooting

- If pip reports ROS dependency conflicts, remove the inherited `PYTHONPATH` for the current command:

  ```bash
  env -u PYTHONPATH .venv_agent_anywhere/bin/python -m pip check
  env -u PYTHONPATH .venv_agent_anywhere/bin/python main.py
  ```

- If pip repeatedly reports TLS failures for an extra index, use the following command to query PyPI for this installation. When a proxy is required, add `--proxy http://127.0.0.1:7890` to the install command.

  ```bash
  env -u PYTHONPATH -u PIP_EXTRA_INDEX_URL PIP_CONFIG_FILE=/dev/null \
    .venv_agent_anywhere/bin/python -m pip install --index-url https://pypi.org/simple \
    wechat-agent-sdk==0.2.1 httpx==0.29.0 qrcode==8.2 "PyYAML>=6,<7"
  ```
