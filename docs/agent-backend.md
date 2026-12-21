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
| Web Agent | sidebar **Agent** (NEW, first item) → `/agent` | live 2026-12-22 (ppoppo2051 free); thread, not dashboard — see below |
| Web pages | `/scheduled`, `/customize` (Discover/Connectors/Skills), `/saved-info` | `/agent` resolves since 2026-12-22 (previously redirected to `/app`) |
| Settings | `/gemini-spark` (task settings), `/browser-settings`, `/channels`; older `remote-browser-data` | `/gemini-spark`: Use task mode, Get proactive help, channels, task memory, delete remote code-execution data |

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
  `/agent` and `/spark` redirected to `/app` for this account (Dec 17) —
  `/agent` resolves since 2026-12-22 (see Web Agent section).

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

## Web Agent tab — live 2026-12-22 (ppoppo2051, free tier)

- Sidebar: **Agent** NEW (first), New chat, Library, Images, Scheduled,
  Customize, More (Videos, Labs), Notebooks, All/Recent. **No Daily brief.**
  `/app` H1 "Try your new agent", composer keeps Auto model + Chat|Task.
- `/agent` is a conversation **thread**: H1 Agent, avatar "Agent, open
  activity" → Activity panel (status "Standing by", 5 rotating/personalized
  Suggested cards), composer "Ask Gemini" (placeholder alternates "Type @
  for connectors, skills and more"), `+` = Upload files / Add from Drive /
  Google Photos, Dictate, **no model picker, no Chat|Task toggle**.
  Ideas cards e.g. Organize my subscriptions / Recommend wellness tips /
  Recommend local events.
- Onboarding (first run): consent card "Hand off tasks to Gemini" →
  **mandatory** Connect Gmail/Calendar/Drive (Workspace; "Not now" loops to
  "you'll need to select continue") → all set, proactive check-ins.
- Live send: "Reply exactly AGENT_WEB_OK…" → exact reply in seconds, pill
  "Working on it" (follow-up "Figuring this out", exact `AGENT_WEB_OK_2`),
  URL stays `/agent` (no id), **no Recent-chats entry, Activity still
  "Standing by" with only Suggested cards — trivial replies create no
  visible task card**. No approval prompts, no stop/pause seen.
- `@` menu = Mentions: Connectors (Google Keep, Google Tasks, Gemini
  Notebook, Gmail, Google Calendar) + Styles (monochrome, goldenhour,
  motionblur, bluehour, nighttime) — **no skills** despite the placeholder.
  Message options: Copy / Listen / Report legal issue, Good/Bad response.
- Customize: Discover / Connectors (Installed 4: Workspace, Notebook,
  Password Manager, Verify AI; All 71; +Custom) / Skills (All 9, Gems
  migrated banner). `/scheduled` empty, filters All/Active/Paused/Completed,
  composer "Describe a task". `/browser-settings` Permissions Allow;
  `/channels` Email with Gemini on.
- CLI: `gemini.py --agent-list/-get/-search/-schedules/-tasks/-vega-tasks/
  -skills/-connectors` read via BrowserBatchRPC source-path `/agent`;
  `--agent-web` sends (featureMode 40), `--agent-pause/-resume/-confirm`
  mutate by task id; Skills CRUD `--create-skill/-list-skills/-get-skill/
  -delete-skill/-recommended-skills`. See bundle-discovery section below.
  Live 2026-12-22 with fresh jars: GREEN (cyc236ha list n=21 real Remy
  goals, all state 3, channel/summary/updated parsed; get/search proven).
  Stale jar = HTTP 401 `AUTH_EXPIRED`; rotation after ~1h heavy use.

## Limitations observed

- ~~Web Agent/Spark dashboard entry is not exposed in the sidebar~~ —
  superseded 2026-12-22: Agent tab is in the web sidebar (above); it is a
  thread, and trivial replies surface no task card / Recent entry.
- Device tools (phone location/schedules) are app-only.
- ~~Web task send payload not decoded~~ — decoded 2026-12-22 from the
  BardChatUi bundle (below).

## Cookies-file import (2026-12-22)

`--cookies-file FILE` / `GEMINI_COOKIES_FILE` imports a full `.google.com`
jar exported by another agent/machine (Cookie header, Netscape, or JSON).
`resolve_auth` returns its pair ahead of cache/browser (after explicit
`GEMINI_SID` env); `BrowserBatchRPC` sends the whole jar when its 1PSID
matches the resolved sid and refuses it on mismatch (never mix sessions).
Without this, an exported session was unusable: the pair alone fails every
SNlM0e-gated read. The jar is a credential — mode 600, never log/commit it.

## Bundle RPC discovery (2026-12-22)

Method: fetch `/app`+`/agent`+`/customize*` HTML with the cookie jar,
download the BardChatUi JS bundles from gemini.gstatic.com (main chunk
~5.9MB), extract the descriptor table
`{rc:"<rpcid>",Ac:"/BardFrontendService.<Method>",Bc,wc:<resp>,Cc:<req>}`
— **249 methods**. Payload shapes come from the service classes that
build the request protos (field number = positional index+1).

Evidenced rpcids (new): CreateManagedSkill `JnAqpb`, CreateOrUpdateSkill
`SMuXte` (zip-upload path: [blobId, skillId, mode, enabled, resources…],
not implemented), DeleteManagedSkill `SL49ud`, UpdateManagedSkill
`rLQSxe`, GetManagedSkill `pvBRnd`, GetManagedSkillByDriveId `pHNcP`,
ListRecommendedSkills `z11P6b`, SetManagedSkillEnabled `pdelZc`,
AddRecommendedSkill `fqaGEc`, MigrateBot `UkGqGc`, DeleteTask `Q4Gw3c`,
UpdateTask `HRoTod`, GetTasksInConversation `qWymEb`, MarkTasksAsRead
`k81mDb`, DeleteRemyGoal `w4yNDb`, CreateCustomMcpServer `wZoKRb`,
DeleteCustomMcpServer `CXdTEd`.

Payload shapes proven:
- ListManagedSkills/ListRemySchedules/GetAllTasks/ListRecommendedSkills:
  empty request `[]`. ListCustomMcpServers: `[100, pageToken, true, false]`.
- CreateManagedSkill: `[name, description]`; name must be slug
  (lowercase/non-Latin/numbers/hyphens ≤64, error 1134). Returns
  `[[skill]]`, skill = `[uuid, name, description, "", enabled,
  version_path, [[[SKILL.md, content, mime]]], content, download_url,
  [ts], …]`. Get/Delete: `[uuid]`. List propagation lag ~20s both ways
  (live create→get→delete→list-empty cycle, cyc236ha).
- PauseTask/ResumeTask/ConfirmTask/DeleteTask: `[taskId]`
  (Confirm field1; Delete field2). Not yet live-exercised on a running
  task (no running task available to pause safely).
- **Agent send**: StreamGenerate `RxAFq` with
  `userSelectedFeatureMode=40` at inner[49] (proto field 50). Live:
  exact reply + Remy goal created (list n 21→22→23, channel
  `gemini_app`). Mode 26 = plain chat (no goal). CreateTask `Jba3ib`
  builds a scheduled task (query/conversationId/schedule), not Agent send.
- ListVegaTasks `kSgaZb`: descriptor only in main bundle, no client
  usage found; `[]` returns structured `[null,"",0]` — shape unverified.
