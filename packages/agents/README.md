# Agents

Agents adds a workspace chat page and three activity views to Dockpipe. Install
[Codex App Server](../codex-app-server) or [Claude CLI](../claude-cli) to send a
message. Install both for explicit handoffs, comparison and cross-provider tasks.
The existing [agent](../agent) container workflows are separate.

## Run from the catalog checkout

Use the absolute CLI selected by the repository lock, Bash and Python 3.10+
with PySide6 Essentials 6.8+ on PATH. Sign in separately through each provider's
CLI. Codex also requires the Go toolchain. This source distribution contains
no provider binaries, installers, authentication or generated conversation data.

```bash
for package in agents codex-app-server claude-cli
do
  "$DOCKPIPE_BIN" package compile resolvers --workdir "$PWD" --from "$PWD/packages/$package" --force
done
"$DOCKPIPE_BIN" package compile workflows --workdir "$PWD" --from "$PWD/packages/agents" --force
"$DOCKPIPE_BIN" --workflow agents.chat
```

For an unrelated workspace install the compiled resolver and workflow archives
through the Dockpipe store. Only enable trusted packages and workspaces. Resolver
profiles and project sources can select host code, including the provider adapter.
Reopen chat after changing installed resolvers, CLI versions or sign-in state.
Before starting a new provider process, Agents checks that Dockpipe still
selects the same resolver assets and provider description. If the check fails
or times out, the request stays unsent. Removing an archive does not stop a
process that is already running. Stop active work before uninstalling.
Opening a page does not start either provider.

## Use the desktop

Select **Agents** in the sidebar. Launchers supporting the
`open-on-navigation.chat` action select a running chat or open one after
the workspace refreshes. Earlier launchers require **Actions → Open chat**.
The public workflow remains `agents.chat`. The surface action ID changed
from `chat` to `open-on-navigation.chat`. Discovery and background refresh
do not open chat. Opening chat does not send a message.

On Linux X11, chat signals the launcher after registering its window so
Dockpipe can check the window immediately. Older launchers discover it on
their next refresh.

On launchers with **Show beside**, open Dockpipe’s existing Terminal,
Git, Web Browser, Workflows, Containers, Virtual Machines or Remote Desktop
view next to the conversation. Drag the
divider to resize it. In narrow panes, **Chats** opens the collapsed list.
Choosing a chat closes the list. Widening the pane restores its previous
visibility. **Close side view** returns the tool to its regular
page. The shell session stays with Dockpipe. Commands you type there
are independent of provider command output in the transcript.
On a Linux X11 launcher with **View → Focus package window**, press F6
in the embedded chat to return to Dockpipe’s page or its visible window selector. From there,
use the launcher shortcuts or press F6 again to return to chat.

In a workspace without chats, the history list starts collapsed. Type
directly into the message box or choose **New chat**. Use **Chats** to
open the list. The first prompt is centered when there is room, then the
message box moves below the transcript.
Opening Agents alone does not create a draft or start a provider turn.
In narrow split views, **Chats** temporarily replaces the conversation.
Select a chat or press Escape in search to return. Stop stays available
while a turn is running. A new decision request returns you to Activity.
The message box grows as you type. During a turn, routing controls give
way to activity and pending decisions. **+** opens the Context menu for
attachments, images and skills. Use **•••** for Chat options and **Settings**
for workspace settings. In a narrow chat, look for the gear button in the
upper right. It opens the same settings menu.
You can draft a message before connecting a provider. **Browse archived
chats** shows saved chats when only archived conversations remain.
It leaves them archived until you explicitly restore one. Use **New chat**
in the Chats sidebar to start another conversation.
When no window is registered, the page shows **Choose Actions → Open chat**
as a reminder. Use the **Actions** menu above the list to open the window.
The reminder does not indicate whether a provider is configured.
On Linux/X11, leaving Agents can move chat into a separate window where
the transcript and draft remain visible. Select **Agents** again in the
same workspace to return to the open chat.

When no provider is ready, choose **Provider setup** above the transcript.
You can also open **Workspace settings → Provider setup** at any time
to review the detected resolvers and required tools for Codex and Claude.
**Check local setup** compares the current Dockpipe catalog and declared
tool availability with the providers loaded at startup. It leaves leads,
drafts and running work unchanged. Local checks have a six-second budget
and allow up to three seconds per Dockpipe command. Closing the dialog
discards the result and stops further lookups after the current one.

This check runs neither provider CLI. Executable overrides, versions and
authentication are verified separately by the providers. In a terminal,
use `codex login status` or `claude auth status` to check sign-in. Keep
credentials out of chat. Reopen Agents after a setup change.

Select a lead and optionally enter its model. Use **Chat options**
for reasoning effort when supported. Claude offers Low, Medium, High, Extra high
and Max. Choose **Provider default** to leave the CLI's setting unchanged.
The Claude adapter checks each explicit choice against the installed CLI
before starting a turn. Model support can vary.

**Models** lists models and their reasoning
options when the lead advertises discovery. Type part of a model ID to
filter the loaded list locally. Hiding a selection clears it in the picker.
Choose a visible model and **Apply settings** to change the conversation.
Codex identifies its advertised default and lists text or image inputs when
known. When changing models with a saved reasoning effort, choose a
compatible effort or an available provider default explicitly. If the
default model’s reasoning options are unknown, choose a listed model.
Once a Codex thread is bound, start
a new conversation to change its model or effort. Account, rate limit, skill and
configured plugin and MCP views are read-only. Each lookup launches the selected
provider on request and can contact its service. Results are transient.

Under **Chat options → Provider catalog**, filter **Skills** and **Plugins**
by name or status without repeating the provider lookup. Codex groups
plugins by marketplace number within the current snapshot. Numbers can
change on refresh. A plugin's enabled setting does not confirm installation.
The plugin view reads configuration only. It does not list remote plugins,
start bundle synchronization, change settings or install packages.

If Codex reports a local skill change during chat, the transcript shows
**Skills changed · Reopen Skills to refresh** once per app-server process.
Reopen **Skills** for a fresh list. The notice leaves the open snapshot
and draft unchanged and never selects or runs a skill.

**Chat options → Provider catalog → MCP servers** lists configuration.
For a separate live snapshot, choose **Check MCP server status…** when
the lead supports `mcp_status`. Review the provider and workspace first.
Confirm only if you trust all configured servers. Codex may start local
processes, contact remote services and use existing sign-in information,
including for servers configured outside this workspace. Cancel before
confirming to avoid the lookup. Closing the view after confirmation
cannot undo connections already made.

**List MCP resources…** requires a separate confirmation and the lead's
`mcp_resources` capability. The same server startup and connection risks
apply. Codex requests full metadata. The view shows up to 64 resource and
template names with their server names. Treat these names as untrusted
text. Agents leaves out URI fields and descriptions, does not read
resource contents and does not save the list to the conversation.
An incomplete or oversized snapshot fails as a whole.

During a Codex turn, **MCP startup** shows counts for the active provider
thread. A server can fail while the chat succeeds. **Awaiting sign-in**
reports that a server needs authentication. It does not start sign-in.
Startup entries omit server names and raw diagnostics. Counts may be
partial if many servers start. Reopen the separate status check for
a fresh snapshot.

The status snapshot shows server names, reported authentication and tool counts.
An empty list or zero tools does not establish connection health. Agents
does not call tools, start OAuth or include server details in chat history.

On Windows, choose **Chat options → Provider catalog → Windows sandbox readiness**
when the lead advertises `windows_readiness`. This read-only check shows
**Ready**, **Not configured** or **Update required**. Readiness does not
establish that the current chat uses a sandbox. The lookup leaves chat
permissions unchanged and never starts setup.

Choose **Chat options → Provider catalog → Permission profiles** to see
profile names and whether the provider permits selecting each one for
this workspace. The optional `permission_profiles` lookup is read-only.
It neither identifies nor changes the permissions in use by a chat.
Profile names stay in this view and are not added to saved history.

Choose **Chat options → Provider catalog → Hooks** when the lead supports
the optional `hooks` capability. This lookup inherits the native hook setting
with plugins disabled. This workspace snapshot shows hook events,
handler types, sources, enabled and managed state, trust and timeouts.
Check the warning and error counts even if the list is empty. Enabled hooks
may still need trust. The view omits commands, paths and diagnostic text.
It cannot execute hooks, grant trust or edit configuration.

Choose **Chat options → Provider catalog → Feature flags** to compare
each feature’s current and default settings and lifecycle stage. Providers
advertise this read-only snapshot through the optional `feature_flags`
capability. Codex lists up to 256 flags from a separate App Server process.
A running thread may have different settings. Filter by name, stage or
setting locally without another lookup. This view cannot change flags.

Choose **Chat options → Provider catalog → Managed requirements** to
inspect selected provider policies. The optional `config_requirements`
capability shows a read-only snapshot. Additional restrictions can apply.
Opening this view neither changes chat permissions nor saves the results.

Choose **Chat options → Provider catalog → Model provider capabilities**
to check reported support for image generation, namespaced tools and web
search. These are provider-wide flags. Image generation is separate from
a model's ability to accept an image. The lookup grants no tools or permissions.

Choose **Chat options → Provider catalog → Usage** to read the selected
provider's current quota snapshot when supported. Codex shows the default
quota first, followed by additional metered quotas. Each can include usage
windows, a reported limit reason and the remaining percentage of an
individual spending limit. The spending limit is separate from the local
worker token threshold. Reset times use UTC. Additional quota numbers
apply only within this snapshot and may change on refresh. Provider labels,
account identifiers, balances and billing history stay outside this view.
Reopen Usage to refresh.

**Chat options → Provider catalog → Account token history** requests
account-wide statistics from a supporting provider. Codex requires an
existing ChatGPT sign-in and may contact its service. The read-only view
shows reported lifetime and peak token counts, streaks, longest turn and
daily totals, newest first. Missing values stay absent. These figures can
include other workspaces and never feed worker thresholds or chat history.

To use a skill, write a message and choose **+ → Send with skill…**.
Choose an enabled skill. With a supporting lead, click or press Space
to toggle up to four enabled skills. Review their names in catalog order.
Then review the provider, access mode, workspace,
new or resumed thread, model, reasoning and exact message. If a different
thread or a newer turn appears in that history, choose the skill again.
Cancel to keep the draft without sending.
Confirm to send to the lead only. This action leaves command-output capture
for a later regular send. The transcript records each selected name. Sending
again does not automatically attach the skill. The provider can retain prior
instructions in conversation context.

Only choose skills you trust. Codex checks the catalog again before dispatch
and loads the current instructions. Edits to the skill body can change its
behavior without changing the displayed metadata.

For a supporting lead, open **Chat options → Provider catalog → Skill settings**.
Select a skill, review the current state and confirm the profile change.
The setting can affect other workspaces and future skills at that path.
Closing the window after confirming cannot undo the write. Refresh to
see the latest list. A change can be verified even if the provider
process has not confirmed shutdown. During recovery, you can refresh
the list while further changes are paused. Check the profile and verify
the process has stopped before clearing the warning in Workspace settings.
Codex offers up to 64 unambiguous user or repository skills here. Use
the provider for installation, managed skills and name-based rules.

To branch a completed conversation, choose **Chat options → Fork provider
thread…**. Use an unarchived, single-provider chat whose latest lead message
completed successfully. Enter the first follow-up and review the workspace,
source thread, access mode, model, reasoning and prompt. **Fork and send** starts
a provider call. The provider copies its own thread history. Agents opens a new
chat containing the new exchange and leaves the original draft and history intact.
The two chats still share the same workspace files. If the provider creates a
copy but the connection fails before the first prompt, an unlinked copy can
remain in provider history. Agents cannot verify or remove that copy. Check
provider history before trying again.

The default uses the entire current provider history. For providers that
support earlier turns, check **Fork through a completed turn** to load a
read-only list of completed turns, newest first. **Older turns** loads the
previous page. Select the last turn to keep and review the displayed turn
number and prompt excerpt. The selected turn is included. Later turns remain
in the original thread only. If the history changes, reopen the dialog and
review the selection again. No selection or a failed lookup cannot silently
switch the request back to latest history.

Continue with the same access mode. **Send read-only** resumes a read-only
fork. Image and skill follow-ups also use the read-only fork when its provider
is the lead. Regular Send uses separate writable history. If the provider cannot confirm
the child, further sends in that chat are blocked. Check the provider for a
possibly created thread before retrying from the source chat. Copying selected
text to a new draft remains available without a native fork.

If an interruption prevented the host from recording the fork, reopen Agents
and choose **Chat options → Recover provider fork…** in the affected chat.
A compatible resolver checks its local receipt for this attempt. If the saved
child still matches, Agents restores the local link without sending a message.
It cannot detect a thread archived or removed outside Agents. The local
transcript may be incomplete. A workspace writer pause stays in place until
you verify the previous writer stopped. Missing or mismatched receipts leave
the chat blocked. Recovery is unavailable for forks made before receipt support.

With a compatible lead, choose **Chat options → Provider catalog → Provider
threads** to browse its indexed conversations in the current workspace.
Search by title or switch to archived threads when available. Providers
with only an archived list open directly in that view. Codex lists up to 32
matches per page and may use a prompt excerpt for an untitled thread. Open a result
to preview up to 64 user and assistant messages per page. Use **Older threads**
or **Earlier messages** to go further back. Each pane remembers the last 128
steps while browsing. **Search** and **Preview selected thread** return to
the latest results. Repeat Preview if the thread changes while browsing.
Text can be truncated, and oversized histories may be unavailable. These previews
can contain sensitive text. Agents keeps them out of local history and
doesn't send them to a model or attach them to your current chat.

Choose **Open linked chat** to return to a saved conversation from a
title or message result. The button shows whether the matched thread
uses read-only or writable access. Agents checks the provider and thread
ID again before switching. If your draft cannot be saved, the current
chat stays open. Opening a link preserves the saved lead and settings.
It does not send a message, import the preview or resume a provider.
Use the matching provider and access mode for a follow-up.

For a matching delegated task, **Open worker transcript** opens the exact
saved run in its parent conversation. This link is separate from the lead’s
continuation. Sending a new message still targets the selected lead.
Worker links are available for runs that recorded a native thread ID.
Threads without a local link remain available for preview only.

Select a provider thread and choose **View goal** when supported. The
read-only snapshot requires native goal support to be enabled. It shows
the objective, status, token usage and budget,
elapsed seconds and last update. Select **View goal** again to refresh.
The lookup neither resumes the thread nor changes its goal. A missing goal
has a separate message from an unavailable preview.

For providers with goal editing enabled, use **View goal** from the
unarchived title list. Choose **Create goal** or **Edit** to save a paused
objective and optionally set or remove a token budget. Existing goals also
offer **Pause**, **Complete** and **Clear**. Review the thread and current
goal before confirming. Close other clients first. The provider rechecks
the snapshot before writing but cannot prevent concurrent updates.
These changes never activate a goal or send a prompt. If confirmation
fails, read the goal again before considering another change.

During a writable Codex turn, **Provider goal** in the transcript shows
reported status changes. Repeated updates with the same status appear
once. A clear appears only after a goal was reported in that turn. These
labels omit the objective and usage. Goal completion does not establish
whether the current turn succeeded.

**Hook** entries show the event and reported status for the active Codex
turn. For example, **Hook · Prompt submission · Failed** describes one
hook. The reply can still finish successfully. Hook output and paths stay
out of these labels. Thread-only notices and late asynchronous completions
from earlier turns do not appear in the current transcript.

**Codex session warning** and **Codex thread warning** flag provider
notices. Agents omits the raw messages. A provider error can appear before
the final reply. **Codex will retry** means the provider reported another
attempt. Repeated error labels appear once until the category or retry
status changes. Wait for the turn result before deciding whether to send again.
Agents does not resubmit the prompt.

**Codex auto-review** shows a provider review number, action category and
reported status. Numbers restart with each turn. A review can finish
without a visible start. **Approved** means the provider's reviewer allowed
an action. Check tool results separately to see whether the action ran.
These labels never answer a pending request for your approval. Commands,
destinations, file names and the reviewer's rationale stay out of the labels.

**Codex Guardian warning** belongs to the active provider thread. It does
not request or grant approval. **Codex Windows warning** asks you to check
write permissions. Codex can send it when a scan fails, so the notice alone
does not establish which paths are writable. Both warnings omit private
details and appear at most once each per provider process.

**Authorization failed** indicates that Codex reported an authorization
error or a structured HTTP 401. After the turn ends, check `codex login status`
in a terminal. If Codex could not save the continuation, inspect the
original thread before using **Copy last prompt to new draft**. During a
comparison the other provider may already have answered.

**Codex is buffering the response** follows the provider's display
indicator. Clearing it does not confirm that the reply is complete.
**Codex model verification notice** reports a provider message. It does
not grant access or change your model.

**Codex reported a model routing change** means the resolver disconnected
instead of accepting a different model. For an attempted turn, the outcome
is unknown. Check the original thread and workspace before retrying.
Agents does not replay the prompt or save a continuation for this turn.

**Codex sent an account notice** means the resolver disconnected during
a turn after an account update or sign-in result. The turn outcome is
unknown. Check **Chat options → Provider catalog → Account**, the original
thread and any workspace changes before trying again. The notice alone
does not establish which account is active or whether sign-in succeeded.
Agents does not start sign-in or retry the turn.

If Codex reports that the active thread closed or was deleted before it
confirmed the result, the chat records an unknown outcome. A closed thread
may still exist. Check the original history and any workspace changes before
trying again. Agents keeps the local chat and does not retry automatically.

**Compacting context** and **Context compacted** show when Codex shortens
the context it uses for the conversation. The local transcript stays in
place. An older provider may report only completion. These notices do not
start another request or confirm that the current reply finished.

To shorten context manually, choose **Chat options → Compact context…**
after a successful Codex turn in an idle single-provider conversation.
Check the chat, thread, access mode and model before confirming. This can
make a billable request and lose details while retaining earlier input.
It preserves the local transcript and unsent draft. Stop is available
during the request. A provider error may prevent resuming that thread.
If continuation cannot be verified, check the original conversation before
starting another chat.

When the provider supports thread changes, use **Titles** to select an
active thread and choose **Rename…** or **Archive with descendants…**. Turn on **Archived
only** to **Restore…** a thread. Review the provider, thread ID, title or
preview and update time. These actions change provider history, which
other applications may share. Close any external session using that
thread. **Chat options → Archive** still affects only the local chat.

Finish running turns before making a change. You cannot select a thread
linked to a local conversation as the archive target. This includes a known
child ID awaiting fork recovery. If an interrupted fork has no saved child
ID, archiving is paused for that provider until recovery identifies the child
or you delete the interrupted local chat and give up its recovery. Other
providers remain available. Codex may archive
eligible spawned descendants too, including threads in other workspaces.
Agents checks the selected parent only. Confirm the entire scope using
the checkbox or cancel. Restoring the parent may leave descendants archived. If the title
or page changes, search and review again. Closing the browser cannot undo
a dispatched change. After any uncertain result, check both active and
archived threads before trying another action.

To find text inside indexed provider conversations, switch from **Titles**
to **Messages** and enter a phrase. Codex scans up to eight threads per
page in the current workspace. Choose **Older threads** even on a page
with no matches to keep looking. Switch **Archived only** on to search
archived threads separately. **Preview matches** shows matching messages.
**Preview full thread** returns to the ordinary paged preview. Matching is
literal and case-insensitive and happens before text is shortened for display.
A failed lookup means the page could not be checked. It does not establish
that there are no matches.

**+ → Attach text file** reads a regular UTF-8 file of up to 32 KiB
for review. Cancel the loading dialog to discard the result immediately.
If a filesystem is slow, another attachment must wait until the previous
read returns. Confirming the preview adds the text to the draft.

To send a file reference, first type your message. Open **+ → Find
workspace file**, search and select a file, then choose **Review send with
@path…** on a supporting lead. If the picker offers multiple references,
use Ctrl or Shift to select up to four files from the same search. The
confirmation lists paths in search result order. Preview and Add path
still act on the current file. Confirm the thread, access, message and
relative paths. This sends to the lead only. The provider can use its tools
to read the file. No file contents are attached. Restoring the prompt
restores the visible path as plain text without a new reference.

With a compatible lead, press Ctrl+P in the composer or open
**+ → Find workspace file**. Enter searches from the query field.
Press Down to focus the results and use the arrow keys to choose a file.
Enter previews the selected file without adding it to your draft.
Ctrl+L selects the query for replacement. Escape closes the picker.

You can also type part of a file name and click **Search**. Codex ranks
fuzzy matches in the workspace. The picker skips generated files under
the workspace's `bin/.dockpipe/` directory and shows up to 64 relative
paths from the provider's response. Search results
are transient. **Add path to draft** inserts only the selected path.
**Preview text** reads the selected regular UTF-8 file, up to 32 KiB.
Links and junctions are excluded. Check the preview before choosing
**Add reviewed text to draft**. These actions leave the message unsent.
The draft and any text you choose to include are saved in local history.

Enter a prompt and choose **Context → Send images** for up to four still
PNG or JPEG files. Leads that accept only one file show **Send image**.
Each image can be up to 4096 × 4096 pixels. All images together must fit
within 16,777,216 pixels and 512 KiB, both before and after preparation.
Agents re-encodes the pixels and shows the prepared images in send order.
Select each numbered tab to review its image. Verify the message, access,
new or resumed thread and command output choice before sending. A changed
saved draft, provider setting or thread history requires a fresh review.
The selected model must accept images. Only
the lead receives the attachments. Local history retains the text prompt and
an attachment notice. Restoring the prompt restores text alone. The provider
may retain the images as part of its native thread.

For a copied screenshot, type your message and choose **+ → Review
clipboard image…**. This reads one image when you choose the action. The
clipboard must offer PNG or JPEG data, with PNG preferred. The same size
limits and review apply. Check the preview before sending. Copying something
else during review leaves the preview unchanged. Cancel and reopen to use
the new image. Clipboard text, links and file paths are ignored by this
action. If the format is unavailable, use the file picker.

Choose **Steer…** in a running turn or worker’s transcript when supported.
The transcript stays with that run even if another worker needs attention.
You can also select a run in **Activity** and steer it there.
Check the provider, worker number when shown,
access mode and run ID before choosing **Send instructions**. If the
target changes state, you switch the selected target or history becomes unavailable, the
dialog keeps your text for copying and disables sending. Reopen it for
the intended run. Agents rechecks the resolver installation before queuing
text or images. Stop remains available independently of steering.

To send images, choose **Steer…** in either view. Enter instructions,
check **Include images with these
instructions** and choose **Choose images…**. Check the provider, run ID,
access mode, images and message before choosing **Steer selected run**.
Only the selected run receives this instruction. The chat draft stays intact.
The same file limits apply. The provider may retain the images. A completed
run cannot be steered. An unconfirmed delivery is never retried automatically.

Consecutive tool updates from the same run share a heading. Each event
remains visible in order. Plans and diffs keep their own review links.
Click a **Tool** heading to open that run’s transcript from chat, an earlier
page or a search result. This opens no file and reveals no captured output.

Codex labels command, file change and MCP tool requests in the transcript.
**Requested** can appear before approval. **Completed** and **Failed** show
the outcome Codex reported for that tool, independent of the turn result.
If a turn stops before the tool reports an outcome, check the workspace
before repeating the task. An MCP call can show **Progress reported** once.
These labels omit output, arguments and progress text.

Command output collection is off by default. For a capable lead, select
**+ → Capture lead command output once** in the message box. The checked
notice remains visible above the model controls until you clear it or send. This
applies to one submission, including only the lead when sending to both.
Workers and automatic follow-ups do not inherit it. Output can include
sensitive information. Open **Chat options → Command output** to view it
by run. You can also open **Command output** directly from a run transcript
when it has a captured preview. Selecting text holds your place during
streaming. If the preview expires, choose another run to view its output.
Changing to a lead without capture support keeps earlier previews available
in this chat. Once they expire or you clear them, the command output menu
disappears for that lead. Switching chats closes the viewer.
Use **Show beside → Terminal** for
an interactive Dockpipe shell.

Agents holds previews in memory for up to 16 recently active runs across chats, with at most 64 KiB
of text per run plus a truncation notice. Clear the current chat's output in
the viewer or exit Agents to clear all previews. Clearing also discards
later preview events from those runs. It cannot stop an already requested
provider stream.
For Codex, **Waiting for command** indicates a background poll and
**Provider sent input** marks a nonempty terminal interaction. The markers
omit input and process IDs. Command output may still echo input.
The viewer sends no commands. A provider can independently include command
results in its transcript or assistant messages.

Choose **Chat options → Start code review** with a compatible lead in an
idle chat. Select uncommitted changes (including untracked files), a base
branch, a full commit ID or custom instructions. Check the workspace,
provider, model, reasoning effort and target before confirming a billable
read-only call. Branch and commit targets require a Git checkout. Codex resolves the ref at execution time.
Use a commit ID when the revision must stay fixed.

The confirmation names the read-only thread to resume or indicates a new
thread. If its local binding changes or another read-only lead run starts
before dispatch, review the scope again. Agents cannot detect changes made
directly in the provider outside this workspace's history.

The result appears in chat under **Read-only review**. A review uses
the lead's read-only thread, including its existing provider context.
It leaves your draft in place. **Stop all** can interrupt the review.
Reviews do not start workers, accept steering or use command previews.

If the lead supports detached reviews and has a saved read-only thread,
select **Review in a new chat** before confirming the scope. Codex copies
the read-only history into a separate thread. The original chat retains
its draft and history. Both chats share the same workspace files. Use
**Send read-only** to continue in the new chat. A failed or interrupted
review may leave a copy at the provider. Check history before retrying
and use **Recover provider fork** if the chat offers it.

**File change · Patch updated** appears once when Codex revises a
proposed change. Check the latest patch in the approval dialog. If a new
revision cannot be shown completely, Agents declines the request instead
of presenting an older patch. The notice does not mean a file was written.

Click **Plan update** or **Diff update** in the conversation to review
that exact Codex update. **Chat options → Review plans and diffs** opens
the most recent update. Neither action reads a workspace file or applies
a change. Patches longer than eight lines or 480 characters appear as
a single **Review patch** link in chat. Ctrl+F expands the recorded text
while you search. Run transcripts keep the full recorded text. Click **Diff
update** or **Plan update** there to review only that run’s updates, even
when the main chat has moved on. **Review diff…** in the run header opens
its latest recorded patch, even when the update is on an earlier page.
Agents looks up that patch in local history without loading the intervening
messages or reading the workspace file. The shortcut stays hidden when
the run has no recorded diff. You can compare files and review eligible
changes for Apply or Revert from the same dialog. To revise the latest plan
across all runs, use the main conversation. Worker updates show the same worker
number as the transcript. The file confirmation repeats the selected update
and its origin before you apply or revert it. A preview may be truncated and
does not establish which changes reached disk.
Choose a plan step, file section or diff hunk, or select any passage by hand.
File sections use Git diff headers or paired unified diff headers. Selecting
one highlights only the displayed lines and never opens the named path.
When Codex is available with workspace file support, **View current file**
reads the displayed path only on request. This also works for Codex worker
updates under a Claude lead. The local comparison does not change the
lead, dispatch a provider request or attach the contents to the draft.
Git headers must match. Agents also recognizes Git’s
quoted UTF-8 octal bytes and the trailing tab used for names with spaces.
The patch retains the original spelling. The file selector shows the decoded
name. For a deletion, **View current file** checks the original path.
You can also check empty files whose Git diff has no text hunks.
A missing path and an existing empty file have distinct status messages.
The comparison shows the current workspace snapshot below the patch,
even when it differs from the preview. Drag the divider to give either
pane more space. For larger files, use **Next page** and **Previous page**
or type a number in **Go to page** and press Enter. Jumping reads the
selected page directly and checks the same snapshot as sequential navigation.
Pages cover about 32 KiB each and keep UTF-8 characters
and CRLF line endings together. Each read checks for links and validates
the selected page as UTF-8 text. If the file identity, size or timestamps
change, choose **View current file** again to start over. Changing sections
discards the snapshot. It stays out of chat history and draft quotes.
Attachments and workspace search previews retain their 32 KiB limit.

To save or reverse changes, open the last diff of a successful writable
Codex turn. Choose a whole file for **Apply file…** or **Revert file…**.
Choose **File N · Hunk M** in the passage list for **Apply hunk…** or
**Revert hunk…**. You can also double-click a file or hunk header in the
diff or press Enter on that line to select it. Selection alone never
writes a file. Freehand selections are for quotes only.

Outside Git, Codex may include the workspace folder in a reported path.
When a whole-file text edit carries both full Git blob IDs and one unambiguous
workspace prefix, choose **Use reported path** or **Remove prefix** before
Dockpipe Files reads the file. Cancel leaves both paths untouched. Choosing
the shorter path requires the complete original and resulting file contents
to match the recorded IDs, including when reverting. The choice applies only
to this review. Hunk edits, moves, creations and deletions always use the
reported paths.

Check the file path, direction and lines in the confirmation dialog.
The line totals and colors show what the selected operation will add and
remove, including when reverting. For a file with multiple hunks, **Jump to
hunk** moves within the confirmation without changing what will be saved.
To save just one hunk, cancel and select that hunk in the passage list.
An earlier change can shift the selected hunk. Agents checks the current
lines against both sides of earlier changes that affect line counts and
stops if the position is uncertain. Check for unsaved edits in other windows,
then explicitly confirm the write. Dockpipe Files checks the reviewed
revision before replacing the file. Agents reserves the workspace while
saving. There is no Git staging, commit or provider request.

This works on UTF-8 workspace files up to 1 MiB with matching
Git headers and complete text hunks. On Linux, Dockpipe Files preserves
existing execute bits during a text update. Agents preserves Git's
`\ No newline at end of file` markers in the review. A hunk with an
empty side normally needs to fill or clear an entire file. For an insertion
or deletion without surrounding lines, select the whole file. Agents can
apply or revert it when the diff supplies both complete Git blob IDs
(SHA-1 or SHA-256) and the original and resulting bytes match. A partial
hunk cannot establish both file versions.
For new or deleted regular files, a matching Git mode header (100644)
and either a complete content hunk with `/dev/null` or an empty Git blob
index for a zero-byte file are required. For creations, deletions and moves
with edits, choose **Select whole file** from a selected hunk to review the
entire operation before applying or reverting it. **Create file** refuses
existing destinations and uses Dockpipe Files permissions (0600 on the
tested Linux host). Recreating a file restores its bytes only. **Delete
file** bypasses the trash and requires matching bytes and revision.
Select the entire file for an unchanged-content Git rename (100% similarity).
**Rename file** moves the current file using Dockpipe Files. Review both
paths, the byte count and the SHA-256 revision. The diff does not identify
the original bytes. Reverting swaps the paths. Both directions require an
existing parent directory and refuse an occupied destination.

Codex 0.144.1 omits pure renames from turn diffs. For a move with edits,
choose the whole file and review **Move and edit**. Agents checks the
original and resulting bytes against both complete Git blob IDs in the
Codex diff. Dockpipe Files first moves the file without overwriting a
destination, then checks the revision again before writing. These are
two separate operations. If the write is unconfirmed, inspect the
destination in Files. Agents leaves the file there to avoid moving an
external edit back to the old path.

Git renames can quote either path or both. The rename headers must match
the source and destination exactly. For moves with edits, Agents also
accepts Git similarity and rename headers with an unchanged regular file
mode. Both move formats require two complete Git blob IDs of the same
type, SHA-1 or SHA-256. For a move, the comparison pane starts on
**Destination**. Choose **Source** to check the old location. Switching paths
discards the previous snapshot. Press **View current file** to read the
selected path. If it is absent, the other path is never opened automatically.

Moves with abbreviated blob IDs, links, mode changes, malformed newline markers
and incomplete hunks are refused. If the file changed or saving was not
confirmed, inspect it before reviewing again. The revision check cannot
exclude an external write racing the final filesystem replacement.

**Quote in draft** adds the selected lines to the current draft. Type your feedback below the quote,
check the intended recipient, then send when ready. Quoting neither applies a
patch nor sends a message. Archived chats retain read-only previews.

On the latest structured plan, choose **Revise plan** to edit a copy.
Add, remove or reorder steps, then choose **Add revision to draft**.
The draft receives a numbered proposal without progress labels or the
provider's explanation. Each step must fit on one line within 512 UTF-8
bytes. A plan can have 1 to 30 steps. If the draft, lead or plan changes
while you edit, reopen the preview. Review the proposal and recipient
before sending. Codex retains the original progress until it issues an update.

Use Ctrl+Enter in the composer to send. The shortcut is inactive in search
and other fields. Use Ctrl+Shift+F to search chats by title or provider.
Use Down or Up to mark a result with an arrow. With an empty search,
navigation starts at the current chat and wraps around the visible list.
Enter opens the marked chat. With a filter, Enter also opens the first
match if you haven’t chosen one.
If the marked chat disappears, choose again. Escape clears the filter and
returns to the composer.
Choose **New chat** or use the system New shortcut (Ctrl+N on Linux) to start
a chat. Switching chats clears the filter only if it hides the destination.
If a new chat was saved but could not be opened, check Chats before
creating another. The previous draft stays in its original chat.
Assistant replies highlight headings and code fenced with backticks. Right-click
inside a complete code block and choose **Copy code** to copy the sample without
the fences. Copying preserves indentation and leaves your selection in place.
The fences remain visible and searchable. A block split across history pages
or still waiting for its closing fence has no copy shortcut.

Use Ctrl+F to search the current transcript page.
Select text in the transcript to hold your reading position while replies
stream in. Scroll back and choose **↓ Latest** in the chat header (**↓** in a
narrow pane) to follow replies again. This button shares the action in
**Chat options → Jump to latest message** (Ctrl+Alt+End). It clears
the selection and resumes following replies. Your search and draft stay in
place. Use **All pages** in the find bar or **Chat options → Search this chat**
(Ctrl+Alt+F) to search saved messages in this chat, including earlier pages.
Press Enter to search, then open a result to see the match in context.
Use **Workspace settings → Search workspace messages** (Ctrl+Shift+H)
to include other open and archived chats.
Use **Older** and **Newer** to page through results, up to 50 matches per
page, newest first. Each page searches the latest saved history again.
New replies and deletions can change results. Each scan stops after 40,000
fragments, 16 million characters or two seconds. A scan limit warning
means some history may be missing. Search terms stay on this device.
On first open, Agents indexes existing messages by conversation and sequence
in a single transaction. Large histories can take longer to open during
this upgrade. Older writers remain supported by an insert trigger.

Choose **Workspace settings → Desktop notifications while chat is open**
to receive generic system tray messages for new decisions, questions,
provider limit alerts and runs ending in this workspace. Alerts start off.
Enabling them skips existing requests and earlier completions. The open chat
counts run endings on its own database connection, including workers that
finish between refreshes. This temporary counter stores no chat content and
resets on restart. Simultaneous changes share one message with requests
taking priority. Desktop permissions
and tray support determine delivery. Alerts contain no chat content and cannot
answer requests. Hiding the chat surface or closing it turns tray alerts off.

For normal chat prompts with a compatible Codex adapter, Activity also shows
a generic notice when Codex explicitly reports an account limit during a turn.
This account-wide signal does not establish why a run ended. Agents retains
only the latest 100 affected run IDs in memory until the backend closes.
The notice does not update usage counters or save account fields in history.

The live view shows up to 4,000 stored fragments or two million characters. Use
**View earlier text** to page through older local messages. Reviewing a
text attachment or a selected passage lets you put it into an unsent draft.
The selected Dockpipe workspace determines the working directory and history.

| Workflow | Purpose |
| --- | --- |
| `agents.chat` | Stream messages, inspect tools, review approvals, steer and stop tasks |
| `agents.active` | See live turns and delegated work with token counts when reported |
| `agents.attention` | See all pending decisions and the latest 100 failed or unknown runs across unarchived chats |
| `agents.recent` | Return to the 20 most recent unarchived conversations |

To add an activity view on Linux/X11, choose **Agents → Actions → Active agents**
and leave the window running. In **Dashboard → Add widget**, select **Active agents**
under live package displays and choose **Add widget**. Repeat for **Needs attention**
or **Recent conversations**. The package
reports a process ID and boot/start token only for an XCB display. The host
verifies window ownership. Other platforms use standalone Qt windows. A dashboard
selection queues the exact conversation and run for chat to pick up when visible.
On supported launchers, **Open conversation** in a dashboard widget returns
to the running chat in the same workspace. Otherwise select **Agents** to
follow the queued link. Only the widget launch ID goes to the host.
One instance of each view is allowed per workspace. Chat titles are hidden in
dashboard lists by default.

Launchers that support saved package widgets keep the placement of **Active
agents**, **Needs attention** and **Recent conversations** in your custom
dashboard. Only the public widget reference is saved with its layout. When
a widget is unavailable, open it from **Agents → Actions** in the current
workspace and choose **Refresh widget** if needed. Restoring the layout
does not start a provider or reuse a saved process ID.

**Active agents** and **Needs attention** show the latest reported input
and output tokens. Hover over **Tokens** or a compact row for the separate
run total across model calls, when available. A dash means the provider
did not report a count. Zero means it explicitly reported zero. These
figures are snapshots and may change while work is pending.

If the selected row disappears or the dashboard cannot read local activity,
**Open conversation** stays disabled until you select a row again. Click a
row or focus it and press Space, then press Enter to open it. The widget
rechecks that the same conversation and task still appear in that view
in the same database transaction that queues the link. Once queued, a link
from **Active agents** follows that task even if it finishes before chat opens.
Visible widgets check for local database changes every 400 ms and skip
unchanged rows. Hiding a widget stops its timer. **Needs attention** also
checks that the task has
not changed status since selection. If a second question replaces the first
on the same worker, select it again. Agents discards a queued alert link
if its status changed before chat received it, including during restart.
Opening a link never answers a pending request.

### Close Agents before removal

Stop active tasks and close the chat and each dashboard window before
uninstalling. On Linux/X11, releasing an embedded view returns it to a
standalone window. If you remove the Agents resolver while chat is open,
the desktop can return to Apps while the chat keeps running. Close the
separate Agents window to end that session. Removing the resolver also
leaves the individual workflow packages installed. Use **Packages → Installed**
to review and remove any remaining optional workflows.

## Routing and permissions

A lead receives new prompts. Agents restores the unsent prompt text when
all selected routes are known to have failed or stopped before dispatch,
unless you edited the draft. This includes a local I/O thread failing to
start before any write was claimed. A restored draft does not prove the
adapter process exited. The workspace stays reserved if shutdown is uncertain.
When history is busy, Agents retries the save and keeps a separate local
`unsent.sqlite3` receipt with the run ID, outcome and shutdown confirmation.
On restart the next chat owner can restore a wholly unsent draft without
resending it. If both stores fail, keep Agents open for retries. Without a
receipt the outcome may remain unknown after restart. The original prompt
remains in the transcript. Reattach any images
before resending. Partial delivery never restores the message
automatically. Only one writable turn can run per workspace.
Switching lead preserves separate native threads.

If a provider update removes support for a saved model or reasoning setting,
use **Chat options → Reset unsupported settings**. Review the provider and
values before confirming. You can keep sending to a healthy lead while a
second provider needs attention. Bound Codex settings require a new chat.

A steering request marked **Delivery unconfirmed** may have reached the
provider. If the adapter queue rejected it, Agents records a correction.
When history is busy, Agents keeps that correction in memory until the
next control or the end of the turn. It never retries the instruction.
Closing before the correction is saved can leave delivery unconfirmed.
If the final history save also fails, Agents displays a storage error and
discards the pending correction even if the window stays open. The transcript
can still show **Delivery unconfirmed** for that rejected instruction.

After a dispatched turn confirms cancellation, its transcript keeps the
provider’s status message or shows **Turn cancelled** if none was supplied.
Reopening the conversation does not retry the prompt.

If you choose Stop while an adapter is starting, Agents records the request
without waiting for the operating system to finish launching it. A process
that arrives after cancellation is terminated before receiving your prompt.
The workspace stays reserved during cleanup. If you close the window during
startup, the desktop process can remain in the background until cleanup
finishes and the unsent draft is saved. A pending provider thread change
also retains workspace ownership until its worker exits.

Before launching a rename, archive or restore, Agents saves its operation ID,
provider, thread ID, action, descendant scope and start time in local history.
The reviewed title, proposed name and search text stay out of this record.
New turns and native changes remain paused across restarts after an
unexpected exit, a failed cleanup save or an unconfirmed outcome or shutdown.
Cancelling after dispatch can also leave the change unconfirmed.
Check that the provider has stopped and refresh the active and archived
lists, including affected descendants. Confirm the
specific change using **Workspace settings → Confirm interrupted provider
action stopped…** only after verifying its outcome. This clears the
reservation without repeating or undoing the action.

While stopping, Agents continues to record output when storage is available. If SQLite is
busy, Agents reports a storage failure without waiting for the lock.

If a writable provider exits without confirming shutdown, Agents reserves the
workspace across restarts. Read-only work remains available. Check the provider
session and its processes. Once you know the previous writer has stopped, use
**Workspace settings → Confirm previous writer stopped** for the displayed run.
Confirming releases the reservation and never resends the prompt.

On POSIX hosts with non-reaping exit observation, Agents owns a private process
group for the adapter and its inherited commands. Stop requests cancellation
first, then terminates the group if necessary. Linux also checks the private
session through /proc before releasing a writer. A command in another process
group in that session keeps the reservation. This check assumes a visible
process table and trusted providers. Commands that detach into another session
are outside its scope. When session observation is unavailable, including on
Windows and macOS, verify shutdown manually before releasing a writer.
Read-only comparisons remain available.

For a single read-only text prompt, select **Chat options → Send read-only**
when your lead supports it. The confirmation identifies the provider, model,
reasoning effort, command output choice and read-only thread. Only the lead
receives this prompt, even with multiple providers enabled. It can resume
the lead’s read-only history from a comparison or review. Regular **Send**
continues the separate writable history. If routing changed since the lead
was displayed, Send keeps the draft and asks you to check the lead. Routing
changes also clear one-time command output collection on refresh. The
read-only choice applies once.
A changed thread, provider, draft or settings requires another review.

**Enable multiple providers** allows individually reviewed workers from any
available provider with read-only support. **Send to both** requires exactly
two available providers and starts two billable read-only turns after a preview. Each provider
has a separate read-only thread so it cannot inherit a writable conversation.
Review the lead and peer, their models and reasoning settings, tool access
and each new or resumed thread. Command output collection applies only to
the lead. Agents rechecks both routes, the saved draft and the capture
choice before starting either call. If a route changed, review both again.
Switching leads, changing multi-provider access or archiving a chat expires
pending worker, summary and comparison reviews for that chat. Restoring
the previous setting requires a fresh review, even after restart.
A missing provider never causes automatic failover. A thread that cannot be
verified may require a fresh conversation. An unknown outcome is never replayed.

If the provider cannot resume, check what ran in the original thread.
Choose **Chat options → Copy last prompt to new draft…** to review the
last regular prompt and create a separate, unsent draft. The original
draft stays in place. The new chat uses the workspace default lead.
Check the recipient, access and model before sending. Images, skill
selections, native history and earlier decisions do not carry over.
**Restore last prompt** puts the text back in the current chat without
sending it. Confirm before replacing a draft. If the conversation, routing,
last prompt or draft changes during review, reopen the action and check
the current text. Neither recovery action sends a provider request.

Open **Activity** to compare each run's token counts and estimated cost in USD.
Claude supplies an estimate when its final result includes usage and a cost.
A dash means the provider did not report a usable amount. For example, Codex
token counters alone give no dollar amount. Estimates are stored with the run
and rounded to six decimal places. Actual charges may differ.

When Codex reports the model's context window, Activity shows the last
call's input as a share of that window, rounded down to a whole percent.
This snapshot cannot predict the space available after compaction or
measure cumulative worker usage.

When Codex requests additional permissions, Agents automatically declines
the request and ends the turn. It grants no new permissions. The status
also identifies automatic denials of commands and workspace changes when
Agents cannot offer a one-time review. If the outcome is uncertain, check
the workspace before retrying.

Use **Activity → Review decision…** to check the provider, role, conversation,
run and request. Codex labels the exact command and working directory or the
workspace patch. **Allow once** applies to this request only. **Deny** ends
the supervised Codex turn and can prevent resuming its thread. **Review later**
leaves the request pending until the provider deadline. A separate worker
proposal shows the proposed objective and billing scope. If the request
expires, changes or cannot be verified, close the dialog and check Activity.

**Activity → Delegate** starts a fresh worker with the reviewed objective.
Workers default to read-only and inherit the selected provider’s saved
model and reasoning effort. Use **Choose settings for this worker only** to
enter a model ID or choose a reasoning effort when supported. A blank model
or **Provider default** effort uses the provider’s default for that field.
Check both choices in the review. The worker starts a fresh thread and
leaves the lead and later workers’ settings unchanged. The provider still
validates the requested combination.

Select text in the transcript before opening
Delegate to offer that excerpt as context. Sharing is off by default.
Choose a requested response format or leave the default reply unchanged.
The review shows the exact prompt, including any format request and quoted
lines. The worker may return a different format. Check its actual answer
before sharing reports with the lead. The reviewed prompt is stored with
the worker and can appear in the synthesis preview.

A lead can also propose a worker by returning a final JSON line with
`delegate` and `objective` fields. Agents asks for a one-use decision before
dispatch. Chat shows the proposed worker, access and objective only when
Agents recognized a request. While the proposal is pending, choose **Review
worker…** in chat to inspect that exact request without changing the selected
run in Activity. Opening the review sends nothing. **View original proposal** opens its run without
starting a worker. Find in transcript also shows the original JSON. Older
history without a recorded proposal marker keeps the original reply.
Both review paths show the worker provider and ID, model, reasoning,
workspace, access, reply format and exact objective. Agents sends only this
objective as the worker prompt and attaches no files. Read-only Codex workers can use
tools to inspect workspace files. Read-only Claude workers have tools disabled,
so include the necessary text in the objective. Provider configuration and
ambient context still apply. Agents rechecks the worker descriptor and
route before dispatch, including the adapter path and default effort.
If the settings changed, deny the stale proposal and review a new task.
Each read-only review covers the exact objective, including any quoted
context. Starting that task consumes the review even if the worker fails or
is cancelled. Review it again to retry. Other objectives can still run in
parallel when the worker budget allows.
A child cannot delegate again or inherit an approval. Both adapters
disable built-in provider delegation tools for leads and workers, including
writable turns. This keeps delegation in the reviewed Agents flow. It does
not prevent an independently authorized shell command or external tool from
starting other processes. There are four concurrent slots and at most eight
children per lead turn.

For edits, finish a writable lead turn and select **Request workspace write
access for this worker** in the objective dialog. Review the workspace,
provider and exact task (up to 8,000 UTF-8 bytes) before confirming. A lead
can also propose an edit with a final line such as
`{"delegate":"provider-id","objective":"Update the example","access":"workspace_write"}`.
Use the enabled provider ID. Review the proposal in Activity. Neither path
starts a writable worker without a separate decision.

A writable worker can edit the shared workspace and run tools under its own
provider permissions. Existing provider rules apply. Claude cannot approve
new permission requests through chat. A worker uses a fresh thread, keeps
the lead thread intact and holds the same workspace reservation as a writable
lead. Another writer invalidates an outstanding review even after it finishes.
If shutdown is uncertain, verify the previous writer stopped before clearing
the reservation in Workspace settings. Stopping a worker does not undo edits.

**Workspace settings → Worker token threshold** optionally checks reported
input plus output across all workers of each lead turn before starting another.
Zero keeps parallel delegation enabled. A positive threshold allows one worker
at a time per lead turn. Only successful workers with explicit cumulative
usage count as confirmed. A failed, cancelled or unknown worker, missing totals
from an older resolver or reaching the threshold blocks the next worker.
The review shows usage so far. Changing the
threshold applies to existing chats and invalidates pending reviews with a
different threshold. It leaves running work alone. A single call can exceed
the threshold. Lead calls, summaries and other lead turns have separate usage.
This setting cannot cap provider charges.

Click a worker heading in chat to open that worker’s transcript. This also
works on earlier pages and in the message preview from search. Each link
follows the original run, even when two workers use the same provider or
another worker needs attention. Opening the transcript leaves your draft
and the selection in **Activity** alone.

In **Activity**, double-click a run or select it and press Enter to follow
its local transcript in a separate window. You can also use **Chat options
→ View selected run…**. It shows that run’s objective, messages and tool
updates, including earlier pages. The transcript shows the model and reasoning
effort requested for this run, even after a restart. **Provider default**
means Agents sent no override. Older runs without this information show
**Model and reasoning not recorded**. These values describe the request
and cannot confirm which model the provider actually used.
The window stays with the same run when another worker asks for input.
Choose **Review decision…** or **Answer question…** in the transcript header
to inspect that run’s request without moving the selection in **Activity**.
Opening the dialog sends nothing. Review the proposed action or your
answer before confirming.
**Stop worker** stops only the worker in this window and leaves any file
edits in place. **Show in Activity** closes the window and selects that run
without sending a message or answering a request. Switching conversations
also closes the window.

In a narrow chat, **Activity** scrolls a new question or approval into
view without moving keyboard focus. You can scroll back to the transcript
while the request waits. **Next request** cycles through pending questions
and approvals in the conversation. With only one pending item, **Find
request** returns to it from any run. Selecting a request sends no decision.
Choose **Review decision…** or **Answer question…** to inspect it.

In **Activity**, select a worker and choose **Stop run** to stop just
that worker. **Stop tree** stops a lead turn and all its running workers.
Select the lead even if it already finished, or select a running worker
when its lead or a sibling is still active. Other lead turns are unaffected.
**Stop all** applies to the entire conversation. The Claude CLI resolver
supports cancellation. It cannot redirect a worker in place. Wait for
its result or stop it before reviewing a new delegation.

**Summarize worker results**
sends the reviewed reports to the lead only after checking the exact worker
batch, lead settings, access mode and provider thread again. Use **Worker reports**
to inspect each objective, status and response. If a run did not succeed,
the review flags its response and asks the lead to treat its claims as
unverified. For example, a worker can claim it saved a file after the
provider denied the write. Check the workspace before relying on that claim.
The local review shows
the worker’s access, requested model and reasoning, and provider-reported
token total for that run. The recorded settings stay local and are excluded
from the summary prompt and dashboard widgets.
An unavailable total is distinct from zero. Claude workers show local
event counts for Edit, Write, MultiEdit and NotebookEdit when recorded.
Requests and results count separately. Untracked names lack a paired
outcome. A result without a status does not establish success. The
adapter omits arguments and paths. These counts exclude shell commands,
do not verify disk changes and stay out of the summary prompt.

When a Codex worker
reports a diff, **Reported files** groups up to 16 file sections from each
worker’s latest diff by worker number and status. This local list does
not read the workspace or establish which edits reached disk. Agents
does not add it to the lead prompt. Objectives and responses may themselves
mention paths. In **Worker reports**, choose **View reported patch…** to
inspect that worker’s latest recorded Codex diff up to 8 KiB, including
reports withheld from the lead. This read-only preview does not access
workspace files. If the patch changes, review the reports again before
sending. For larger updates open the run transcript. Use **Review plans
and diffs** to compare a file with the workspace.

In the main conversation, **View synthesis request** opens the run transcript
with the generated instructions and worker records. The reply stays in the
conversation. Unsent attempts are labeled separately. Use **All pages** to
search the saved request text.

**Exact prompt** shows the
complete message including any retry notice. Selecting a worker changes
only the preview. When there are several workers, clear **Share this worker’s
objective and response with the lead** to send just that worker’s number,
provider, status and a marker that the report was withheld. Include at least
one report. Each new review starts with all reports included, including
retries. Check the exact message each time. Withholding a report does not
erase local history, other workers’ references to it or earlier messages
in the lead thread. The review
shows the model, reasoning effort, workspace and whether the lead thread
will resume. The transcript, Activity, dashboard and reports use the same
worker numbers in dispatch order, even when replies arrive out of order.
Numbering restarts for each lead turn. Agents keeps local run IDs out
of the prompt. After a confirmed cancellation or an explicit summary failure,
review the reports again before retrying. An unknown outcome blocks a retry.
The summary inherits the lead turn's access mode. The review marks truncated
objectives and reports. Each provider's account, context files, model billing
and policies still apply. Read-only capabilities differ between resolvers.

The user's Dockpipe package scope for `dockpipe.agents` holds SQLite history,
drafts, task objectives, tool messages, approvals and provider continuation
evidence. This is local, unencrypted data. Never paste credentials. Deleting a
chat or cleaning up archived conversations removes its local history and thread
references. It does not purge provider transcripts, separate audit records,
backups or underlying storage pages. Uninstallation retains durable state.

Archived chat cleanup uses the last saved update, including archiving, a
rename, a draft change or a routing edit. Review the list before deleting.
Older versions did not record every edit time, so check older chat titles
carefully. A changed selection requires a new review.

## Provider contract

Dockpipe catalog discovery filters `agents.chat` resolvers. Each exports
`assets/agents-provider.json` with version `v: 1`, stable `id`, display
`name`, `requires`, `capabilities` and `command: ["python3", "adapter.py"]`.
Agents resolves the assets through Dockpipe and runs the fixed adapter with the
current Python interpreter. No shell command is accepted from the descriptor.

Resolvers with `read_only` can declare `read_only_tools` as `disabled` or
`workspace_read` to explain tool access during delegation review. Omit it
when file access is unspecified. This field grants no permissions.

The optional `default_effort` names the reasoning effort used when an adapter
receives no explicit choice. For a model that excludes this effort, select an
advertised setting before applying it. A provider with the `reasoning`
capability may narrow the choices using `reasoning_efforts`, a nonempty list
of unique effort names. Include any declared default in this list. Saved
settings outside the list require a new choice before dispatch.

The optional `model_provider_capabilities` capability adds a read-only
inspection section of the same name. Agents displays the option descriptions
together without applying settings or changing the capabilities of any turn.

The `thread_goal` capability adds a non-paged inspection section of the
same name for providers with a thread list and message previews. Pass one
`thread` ID without a search query or cursor. A successful read returns
one plain-text option with the same ID and up to 4,096 UTF-8 bytes, or no
options when the thread has no goal.

The optional `goal_changes` capability requires `thread_goal`, `threads`
and `thread_messages`. A confirmed `goal_change` supplies the selected
`thread`, exact preview in `expected` (empty for creation), `confirm_goal: true`
and an `action` of `pause`, `complete`, `clear` or `save_paused`. Only
`save_paused` supplies an `objective` (up to 3,072 UTF-8 bytes). Omit
`budget_action` to preserve the budget, use `remove` for an existing goal
or `set` with an integer `token_budget` between 1 and 9007199254740991.
Success requires exactly a done event with status success, the same thread
and the action as its id, followed by verified provider shutdown.

The optional `account_tokens` capability enables the inspection section of
the same name without extending the legacy `inspect` list. For either an
`account_tokens` or `usage` lookup, include the date, window or other context
in each option's `text`. Agents displays the descriptions together as a
read-only snapshot without the option IDs.

An optional `inspect` list advertises one or more of `models`, `account`, `usage`,
`skills`, `mcp`, `plugins`, `threads`, `archived_threads` and `thread_messages`.
A separate process receives a single
`{"v":1,"op":"inspect","section":"models"}` request and emits `option` records
with `id`, `text` and optional `efforts`. For a successful inspection, emit
`{"type":"done","status":"success"}` as the final event, close stdout and exit
with status zero. Each option requires an `id` of 1–256 characters and `text` of
1–4096 characters. Section-specific UTF-8 byte limits also apply where specified
below. If supplied, `efforts` must be a list containing only `none`, `minimal`,
`low`, `medium`, `high`, `xhigh`, `max` or `ultra`. The same values apply to
`default_effort`. Lookups are limited to 160 seconds including adapter startup,
1 MiB and 1,000 rows.

The `skill_settings` capability adds a nonpaged `skill_settings`
inspection. Each option has a `setting-` ID with 64 lowercase hexadecimal
digits and a label such as `Example · user · Enabled`. Scope is `user`
or `repo`. After review, the `skill_setting` operation sends version 1,
the selected `id`, its exact label in `expected`, the new boolean
`enabled` and `confirm_profile: true`. Success requires a matching
receipt ID, `enabled` or `disabled` in `text` and verified shutdown.
The workspace reserves the same provider change slot as thread actions.

The `skill_input` capability adds the nonpaged `skill_choices` lookup without
changing the legacy `inspect` list. Accept no parameters and return up to 64
enabled options. Each `id` is `skill-` followed by 64 lowercase hexadecimal
digits and must be unique in the lookup. Each `text` is a nonblank printable
name of 1–128 characters and at most 256 UTF-8 bytes without path separators.
Names must also be unique after trimming surrounding whitespace and applying
Unicode case folding (`strip().casefold()`). Omit reasoning options.
The client accepts the chosen name and ID from a recent lookup for that
lead for up to five minutes. Send `skill_id` for one selection. Providers with
both `skill_input` and `multi_skill_input` can instead receive `skill_ids`,
an ordered list of two to four distinct IDs, on an ordinary text start.
The adapter must recheck the entire selection in its own workspace
before dispatch. Never accept a client-supplied skill path or silently
fall back to an ordinary prompt. Reviews, image attachments, summaries,
worker tasks, command-output capture and broadcast cannot use this field.

The `workspace_files` capability enables the `workspace_files` inspection
section without adding it to the legacy `inspect` list. Require a nonblank
single-line `search` up to 256 UTF-8 bytes, without control characters or
directional marks. Do not accept a thread ID, cursor or caller-supplied
roots. Return up to 64 unique file names in rank order. Each option has
a sequential `id` from `file-1` through `file-64` and a workspace-relative
`text` path of up to 4096 UTF-8 bytes with forward slash separators.
Exclude absolute paths, empty components, dot and parent components,
backslashes, colons, controls and directional marks. Return names only.
The chat host handles explicit preview and draft insertion separately.

With both `file_reference` and `workspace_files`, a single lead start can
include `file_reference` equal to the relative path at the end of the
reviewed prompt after two newlines and an @ sign. The reference is sent
as text with a span. With the additional `file_references` capability,
use the `file_references` array instead for two to four distinct paths.
The final paragraph contains one @path per line in the same order.
No local file data is passed. This mode excludes
images, skills, terminal output collection, worker instructions and broadcast.

For `threads` and `archived_threads`, the optional single-line `search`
string filters titles in the workspace and is limited to 256 UTF-8 bytes.
Search strings may contain ordinary right-to-left text. Exclude Unicode
control characters (`Cc`, including tabs), line and paragraph separators
(`Zl` and `Zp`), and bidirectional formatting marks. Each lookup returns up
to 32 options with the native thread ID, a one-line title and
a UTC timestamp on the next line. Use exactly `YYYY-MM-DDTHH:MM:SSZ`,
without fractional seconds or a numeric offset. Each native thread ID must match
`[A-Za-z0-9][A-Za-z0-9._:-]{0,127}` in full. Native thread IDs must be unique
within each thread-list or thread-search page. For `thread_messages`, supply the
selected ID as `thread`. Providers must check the workspace and thread
identity before returning any text. Return up to 64 recent user and
assistant text messages in chronological order. Message IDs must be unique,
at most 128 characters and match `(?:user|assistant)-[1-9][0-9]*` in full
(e.g. `user-1` and `assistant-2`). Each option allows at most 4096 UTF-8 bytes of
text. Neither inspection creates a continuation claim.

The optional `thread_search` capability extends the existing `inspect` entries.
Advertise `thread_messages` and at least one of `threads` or `archived_threads`.
Do not add the derived section names below to the descriptor. Each requires a
nonblank, single-line `search` of at most 256 UTF-8 bytes with the same
character restrictions as a title query.

- `search_threads` and `search_archived_threads` require the corresponding
  thread list. Inspect up to eight threads and return one row per matching
  thread with its native ID, title, timestamp and a matching excerpt. Keep
  the complete match within the first 360 characters of the excerpt.
- `search_messages` requires a native `thread` ID. Return up to 64 matching
  user and assistant messages using the ordinary preview format. Recheck the
  workspace and thread identity before reading messages. Include the match
  when cropping long text. Each option still has a 4096-byte text limit.

Providers advertising `thread_pages` can include an opaque `next_cursor` on
a successful `done` for thread lists, previews and message searches. Omit it on the last page.
Repeat the same lookup with `cursor` to read an older page, even after an
empty page. Use 1–2048 printable ASCII bytes excluding spaces. Do not repeat
the input cursor. Keep cursors out of chat history, logs and error messages.
Codex re-reads and verifies the full native thread before projecting earlier
messages, so the native frame limit still applies.

Providers with `thread_actions` advertise both `threads` and
`archived_threads`. A dedicated process receives `v: 1` and
`op: "thread_action"` with `action` (`rename`, `archive` or `restore`),
the selected `thread` ID and `expected` (the displayed title or preview,
one LF, then the same UTC timestamp in `YYYY-MM-DDTHH:MM:SSZ` format). The optional `search` and `cursor` refer
to the original title-list page. A rename also requires `name`, a
printable title of up to 256 UTF-8 bytes with normalized spacing.
Archive additionally requires the `archive_descendants` capability and
explicit `"include_descendants": true` consent. Omit this field otherwise.
Revalidate the identity, workspace, list entry and inactive status
before writing. Return only `done`. Reserve `failure` for rejection before
native dispatch. Success must include the exact
`thread` ID and the requested action as `id`. Use `unknown` if the
provider might have changed the thread without confirming the result.
An exact success receipt followed by EOF and a nonzero exit means the
change was confirmed but provider shutdown is uncertain. Check for a
remaining process before continuing. Even with a zero exit code, the
adapter must finish all provider work before exiting. On Linux a dedicated
child subreaper checks for unfinished descendants after the adapter exits.
Agents also checks the private session while its leader ID is still reserved.
If a process remains or the host cannot verify shutdown (including on
macOS and Windows), the change stays paused for explicit reconciliation
in Workspace settings. Providers must not detach work outside this session.

Providers advertising both `review` and `read_only` can accept a native
review on a read-only start frame. The `prompt` is the local history label.
Use the separate `review` object as the sole target. Its `type` is
`uncommittedChanges` alone, `baseBranch` with `branch`, `commit` with `sha`,
or `custom` with `instructions`. Branch names use at most 128 ASCII bytes
with alphanumeric component starts and a conservative subset of Git
syntax. Commit IDs are 40 or 64 lowercase hexadecimal characters.
Instructions allow 8192 UTF-8 bytes of printable text, line feeds and tabs.
Only cancellation is available during the review. Deliver the final
review once as assistant text. When `resume` is available, send a provisional
`thread` event and echo that exact ID on successful `done.thread` only after
confirming that the thread can resume. If that receipt is missing or
mismatched, Agents records an unknown outcome. Failed and cancelled reviews
leave established bindings intact and never create a new binding.

A provider with `detached_review`, `review`, `read_only`, `resume`,
`thread_fork` and `fork_recovery` can receive a separate review. Agents
adds `delivery: "detached"` inside the target and sends the read-only
`fork_thread` and a unique `fork_attempt` instead of `thread`. Only a
confirmed new child may bind to the review chat. Use the same fork
recovery and continuation rules described below.

One process handles one turn. The first UTF-8 JSON line contains `v: 1`,
`op: "start"`, `prompt`, `read_only` and the private `state_dir`. Optional
fields are `model`, `reasoning` and the exact native `thread`. Keep stdin open.
A resolver advertising `resume` must emit a `thread` event with the native
thread ID in the `thread` field (1–1024 characters) before each successful
`done`, including on resumed turns. The ID must match any supplied `thread`.
Missing confirmation leaves the outcome unknown. A worker must report a
fresh ID for its provider. Reusing a linked chat or worker ID, changing
the ID mid-run or returning a conflicting completion ID makes the outcome
unknown. Worker IDs are stored locally for correlation and never used as
resume targets.
When a resolver advertises both `steer` and `image_steer`, an active turn can
receive a separate control containing exactly `op` set to `steer_images`,
`text` (nonblank, up to 4096 UTF-8 bytes) and `images` (an ordered array of
one to four prepared PNG or JPEG data URLs). The combined decoded budget
is 512 KiB. A rejected image control must never become a text-only steer.

Other controls use `op` values `cancel`, `steer` with `text`, or `decision` with
`id` and boolean `allow`. Each event carries a `type`. Both `delta` and `tool`
require a nonempty `text` string. An `approval` requires nonempty `text` and an
`id` of 1–512 characters. Providers may include `approval_kind` with the
value `command_execution` or `workspace_change` and a boolean
`denial_ends_turn`. The complete action and scope must remain in `text` for
older clients. Only the host can label a delegation. Allow at most one pending request per turn at a
time, whether it is an approval or a question. Use a unique ID for every
request across both kinds for the entire turn, even after an answer or denial.
An optional `decision_received` receipt with the same `id` confirms that the
adapter sent the decision. The provider can still reject the action.
A single terminal `done` must carry a `status` of
`success`, `failure`, `cancelled` or `unknown`. The client limits output
to 256 KiB per line, 8 MiB and 50,000 events per turn. Chat turns and workers have a
30-minute deadline starting before adapter process creation, after the
resolver check. An adapter returning after expiry receives no prompt.
If launch is still pending after the cancellation grace period, Agents
reports an unconfirmed outcome and retains any workspace write reservation
while it waits for the late process to clean up. Cancellation allows five
seconds for graceful shutdown and six seconds overall for confirmation.
Waiting for the pipe reader and writer shares that same budget. Stop and
completion discard queued steering, answers and decisions. A write already
claimed can finish. A submission in history does not confirm delivery.
Providers may impose lower limits.

A provider advertising `image` accepts an optional `image` field on start
with a canonical base64 PNG or JPEG data URL. A provider advertising both
`image` and `images` also accepts an ordered `images` array of two to four
such URLs in place of `image`. Never send both fields. The complete request
including attachments must fit in 1 MiB. Agents requests `terminal_output: true` on
start only for an explicitly selected send to a lead advertising
`terminal_output`. Only those runs
can emit `terminal` events with a nonempty `text` field. A `usage` event requires
token counts `input` and `output`. It may include `cached_input` and
`reasoning_output` as details of those counts. Every supplied count must be an
integer `n` with `0 <= n < 2**63`. Omit optional counts when unavailable.
Agents does not add these to the totals. An optional `cost_usd_micros` field
gives the provider's estimate for this run in millionths of a US dollar, with
the same nonnegative integer range. Each usage event replaces the previous
snapshot for its run. Omitted fields revert to unknown.

An optional `context_window` gives the model's reported capacity in tokens.
Supply it only with the corresponding call's counters and only when
`0 < context_window < 2**63`.

An optional `run_tokens` is the cumulative input plus output for this run
across all model calls, in the same integer range. It must cover the displayed
call. Do not include past turns or add cached and reasoning subsets again.
Only report it when the provider can distinguish the run total. The worker
threshold uses the final reported aggregate after success. Activity retains
the provider's display counters separately.

A writable provider advertising `question` can ask a non-secret question. Codex CLI 0.144.1 lists `default_mode_request_user_input` as under
development and disabled by default. Agents respects the native configuration.
When a question arrives, choose **Answer question…**, review your answer, then choose **Send
answer**. **First incomplete** jumps to a missing or invalid answer in a
multi-question form. Pressing Enter on a choice leaves the form open.
**Review later** closes the form and discards your entries. The provider
still waits for a response. Reopen the question from Activity while it
is pending. **Stop** interrupts the entire Codex turn without submitting
a pending answer. Codex can notify the MCP server that the request was
cancelled. Agents reports cancellation only after Codex confirms the
interruption. If the connection closes first, check the original thread
before retrying. If the request expires or
changes, the dialog clears the prompt, choices and answer and offers
only **Close**. A temporary refresh failure pauses sending and preserves
your draft until Agents can verify the request. Leave private credentials
out. Agents keeps the prompt and answer
out of its history and dashboard. The provider receives the answer and may
retain or repeat it in its own output.

During a writable Codex turn, an active MCP tool may ask for one
required choice. Check the server, tool and field shown in **Answer
question…**. Treat the server message as untrusted. **Send value** shares
the listed value with that server after review. **Decline request** and
**Cancel request** send only the corresponding action. Neither stops
the entire turn. No answer is selected initially. URL requests, free
text from MCP, extra metadata and complex forms are unsupported. An
unsupported or mismatched request can disconnect the turn with an
unknown outcome. Check the provider before trying again.

The `question` event carries `id`, `text` and up to 16 `options` with opaque
IDs, labels and optional descriptions. Question IDs, question text, option IDs
and nonempty descriptions must be nonblank printable text of at most 512
UTF-8 bytes each. Labels follow the same rules with a 128-byte limit. Agents
uses Python’s `str.isprintable()`, which rejects tabs and newlines. Option IDs
must be unique. Labels must also be unique after `strip().casefold()`.

The `answer` control includes the same
request ID and either a `choice` ID or, for an empty list, nonblank `text`
up to 4096 UTF-8 bytes. The `answer_received` receipt confirms dispatch and must include the
same question `id` as the answer.
Agents checks the conversation, provider, run, request, prompts and choices
again when sending. If the live request cannot be checked, sending pauses
and the open dialog keeps the draft. A matching refresh restores the Send
button without submitting. A changed or expired request clears the answers.

For providers advertising both `question` and `question_forms`, Agents
requests `question_forms: true` on writable turns. Use **Answer questions…**
to fill in every field, review the answers together and submit them once.
A form uses one request ID, one decision and one receipt. The provider
receives no partial answers. Secret questions are unsupported.

For two to eight questions the event replaces `text` and `options` with
an ordered `fields` list. Each field has a distinct `id` that must be nonblank,
printable and at most 512 UTF-8 bytes. Each also has `text` and `options` as above
and may include a printable `header` of up to 128 UTF-8 bytes. The
`answer` control carries the request ID and an ordered `answers` list.
Each entry has the matching field ID and either a choice ID or text.
When a choice field has `allow_other: true`, you can enter a custom text
answer instead of picking a listed option. Such questions use the form
even when there is only one field. The same 4096-byte text limit applies.

```json
{
  "op": "answer",
  "id": "request-1",
  "answers": [
    {"id": "format", "choice": "brief"},
    {"id": "source", "text": "notes.txt"}
  ]
}
```

A resolver advertising both `thread_fork` and `resume` may accept a single
text start with `fork_thread` instead of `thread`. The value identifies the
native parent in the current workspace and access mode. No transcript or draft
is attached. The adapter must release the parent before emitting the new child
ID in a `thread` event. Agents can then resume the parent while the child runs,
subject to the usual workspace writer restriction. The adapter must
repeat it on successful `done` only after saving the continuation. The parent
must stay reusable. A missing, conflicting or already bound identity cannot
establish a new link. A history trigger blocks new runs on unconfirmed forks
even if an older Agents host opens the same database after a downgrade.

The optional `fork_points` capability adds an inspection section of the same
name. It accepts a native `thread` and optional paging cursor. Each page
returns at most 64 rows in chronological order, with a `point-` ID followed
by 64 lowercase hex characters and a short plain-text summary. A reviewed
start may include that opaque `fork_point` alongside `fork_thread`. The
resolver must check that the point still belongs to the parent and that the
child ends exactly there before sending the first prompt. Agents keeps these
previews and identifiers out of the local transcript.

A resolver may declare `fork_recovery_requires` as a subset of `requires`
for local receipt lookup. When omitted, lookup requires all normal dependencies.
Missing provider tools still prevent sends. A pending fork keeps its model
and reasoning settings pinned until the receipt is confirmed.

For resolvers advertising `fork_recovery`, the host saves a random 64-character
lowercase hex `fork_attempt` with the pending run before dispatch. A local
`recover_fork` request carries only `v`, `op`, `state_dir`, `fork_attempt`,
`fork_thread` and `read_only`. Return one successful `done` with `id` matching
the attempt and `thread` naming its verified, published child. The adapter
must verify the parent, workspace, access mode and current saved continuation.
Agents checks any previously observed child ID and updates history in one
transaction. This lookup must never launch a new provider turn.

## Verification

```bash
"$DOCKPIPE_BIN" package test --workdir "$PWD" --only agents
```

The hook checks isolated compiled archives, user-store removal and state retention,
provider combinations, subprocess
fixtures and the [Codex inventory](parity/README.md). PySide6 enables the
offscreen Qt tests. Without it, those tests report a skip. [Epic #46](https://github.com/Dockpipe-Industries/dockpipe-packages/issues/46)
tracks remaining live-provider, native desktop, packaging and feature coverage.
The current interface covers a subset of the Codex feature inventory.
