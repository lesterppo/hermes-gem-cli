# Gemini Agent / Task mode backend — findings (Dec 2026)

Notes from reverse-engineering the Gemini Agent surface (Android app) and its web
counterpart ("Task" mode) from the public client code and live traffic.

## Summary

- Gemini Agent, Gemini Spark (app beta dashboard) and web **Task** mode are clients of
  the **same server-side task backend**. Internal codenames seen in both clients:
  **Remy** (agent goals/tasks) and **Vega** (turn/goal streaming channel).
- The same task objects are visible from both clients: a task created on the phone
  appears in the web "Tasks"/conversation list and in the web RPC `ListRemyGoals`, and
  vice-versa. Suggested task lists and the Scheduled page are identical.
- Tool execution happens in a **persistent per-user Linux sandbox VM** ("remote
  computer"), shared between app and web tasks (same hostname, kernel, user across
  both clients). Files/code persist across tasks; network access is a setting.
- Task memory uses Personal Intelligence memory (shared).
- Connectors (`Customize → Connectors`) and Skills (`Customize → Skills`) are the
  same server-side catalogue on both clients (Gems were migrated into Skills).

## Entry points

| surface | where | notes |
|---|---|---|
| Android Gemini shell | `com.google.android.apps.bard` | thin shell; delegates to the Google app (AGSA) |
| AGSA `Robin` UI | `com.google.android.googlequicksearchbox/...robin.main.MainActivity` | owns chat + Agent/Spark UI + gRPC client |
| App sidebar entry | **Agent (全新)** or **Gemini Spark (BETA)** | server-driven label; opens agent dashboard/thread |
| App composer toggle | `對話` / `任務` (Chat / Task) | inline task dispatch from chat |
| Web | `gemini.google.com/app` composer `Chat` / `Task` | web Task mode = same backend |
| Web pages | `/scheduled`, `/customize` (Discover/Connectors/Skills), `/saved-info` | `/agent` and `/spark` redirect to `/app` |
| Settings | `gemini.google.com/remote-browser-data` | reached from app `任務設定` in a Custom Tab; titled "Gemini Spark Settings" on web |

## Transport

- App: gRPC service **`assistant.mobile.robin.RobinService`** (~305 methods incl.
  `StreamVegaTurn`, `StreamGenerate`, `ListRemyGoals`, `UpdateRemyGoal`,
  `ListVegaTasks`, `CreateRemySchedule`, `ExecuteRemySchedule`, `GetVmSettings`,
  `SaveVmProfile`, `DeleteVmProfile`, `DispatchRemoteTool`, `ExecuteRemoteTools`,
  `DispatchDeviceTool`, `ExecuteDeviceTools`, `ExecuteMutatingOps`, `ConfirmTask`,
  `PauseTask`, `ResumeTask`, `ListSkills`, `CreateSkill`, `ListCustomMcpServers`,
  `CreateCustomMcpServer`, `InitiateCustomMcpAuth`, `GetRemyGoal`, `CreateTask`, ...).
  Host strings: `robinfrontend-pa.googleapis.com`, `webchannel-robinfrontend-pa.googleapis.com`,
  `assistantfrontend-pa.googleapis.com` (+ sandbox/preprod variants).
- Web: `gemini.google.com/_/BardChatUi/data/batchexecute` with browser-shaped
  POST (`f.req`, `at`, `bl`) and method name `/BardFrontendService.<Method>`.
  Same agent methods exist in the web bundle (249 `BardFrontendService` methods).
  Selected RPC ids observed in the web bundle:

| method | rpcid | method | rpcid |
|---|---|---|---|
| ListRemyGoals | GS7W1 | GetRemyGoal | mXV10b |
| UpdateRemyGoal | Dxg8ke | SearchRemyGoals | cf1Ioc |
| CreateRemySchedule | mDJkAd | ListRemySchedules | Ey90Ac |
| GetAllTasks | XPSWpd | CreateTask | Jba3ib |
| GetTask | kwDCne | ListVegaTasks | kSgaZb |
| GetVegaTask | TW3Iue | ApplyVegaTaskAction | kApZAe |
| ConfirmTask | ttdQDb | PauseTask | DH63Df |
| ResumeTask | uFEB7 | ExecuteMutatingOps | IuYYSc |
| StreamGenerate | RxAFq | StreamGenerateYourDay | Skfdkd |
| GetSideNavConfig | DP5jMd | ListManagedSkills | cCSu7 |
| ListCustomMcpServers | SFvMZb | GetUserStatus | otAQ7b |

  `ListRemyGoals` can be called over plain cookie HTTP (`curl_cffi` + browser cookie jar):
  `f.req=[[["GS7W1","[]",null,"generic"]]]` → JSON goal list (titles, ids, state,
  timestamps, account/channel).
- Session caveat: web `__Secure-1PSIDTS` rotates server-side per use; a harvested
  cookie jar goes stale quickly. Refresh from the signed-in browser before batches.

## App side (Android) — headless via adb

No root/tokens needed: drive the UI over adb (`uiautomator dump` + `input tap/text`).

- `gemini --agent "prompt"` (see README) launches the app, opens the sidebar entry
  (`Agent` or `Spark`), sends the prompt, polls until the reply stabilises.
- Two surfaces are handled:
  - **Spark beta dashboard** (`assistant_robin_agent_dashboard_compose_content`):
    tabs All/Scheduled/Needs input/In progress/Completed; input `描述任務`.
    Sending creates a task; task card title is LLM-generated; open the top new card
    and read the reply from resource-id `assistant_robin_text`.
  - **Legacy Agent thread** (header button `打開任務`): reply is the new TextViews
    after send.
- App-only tooling visible in AGSA strings: `DispatchDeviceTool`/`ExecuteDeviceTools`
  (device location/schedules), `PendingSubagentConsent`, `RemyConfirmationCard`,
  `invoke_subagent`, background task notifications, Task settings (`remote-browser-data`).

## Web side — Task mode verified live

- Signed-in `gemini.google.com/app` composer has `Chat | Task`; Task mode dispatches
  to the same backend:
  - `Reply exactly WEB_TASK_OK` → progress line + `WEB_TASK_OK` in a normal conversation URL.
  - `In the remote computer run uname -a ...` → progress steps + output from the same
    sandbox VM as the app (`Linux <host> 6.12.x x86_64`, user `spark`).
- After those runs, `ListRemyGoals` listed the new web tasks alongside the app tasks.
- Headless browser caveat: headless Chromium was treated as signed-out with injected
  cookies; headed Chrome + injected browser cookies works (same `/app` session shows
  the task list).
- Web has `/scheduled` (BETA) with the same suggested tasks as the app task sheet;
  `/agent` and `/spark` redirect to `/app` for this account.

## Memory & remote VM

- Task settings (`remote-browser-data`) controls: dispatch-work-in-task-mode toggle,
  task memory (→ Personal Intelligence), "allow remote computer network access",
  delete remote code-execution data.
- Web Task replies reference memory entries (e.g. recalled a saved memory entry while
  inspecting the sandbox), i.e. the same memory store is used.
- Sandbox: persistent per-user VM, reused across all tasks; kernel 6.12.x x86_64,
  user `spark`; workspace path is hidden from user-facing output. App and web hit the
  same VM.

## Connectors / GitHub / MCP

- `Customize → Connectors` shows Installed (6): Google Workspace, Search services,
  YouTube, Gemini Notebook, Verify AI, **GitHub** ("Import code from public or private
  repositories, and ask questions about it").
- GitHub connector was **installed but not signed in** (`Sign in Required` in its
  detail panel). In that state a Task-mode query gets "I don't have access to a GitHub
  connector in this environment". After signing in, GitHub repos can be imported into
  the task sandbox; an earlier app agent task worked on a repo (ran tests, listed
  files, offered commits).
- Custom MCP servers are supported by both clients:
  `ListCustomMcpServers`, `CreateCustomMcpServer`, `UpdateCustomMcpServer`,
  `DeleteCustomMcpServer`, `InitiateCustomMcpAuth`, `GetCustomMcpRegistrationConfig`.

## Limitations observed

- Web Agent/Spark dashboard entry is not exposed in the sidebar (UI gated); Task mode
  toggle + `/scheduled` + `/customize` are the reachable web surfaces.
- Device tools (phone location/schedules) are app-only.
- Web task send was exercised through the UI; raw batchexecute payload shapes for the
  task-send path were not decoded (requests are gzipped). Read RPCs (`ListRemyGoals`)
  work directly.
