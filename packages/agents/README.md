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

If a view cannot open, check the `python3` selected by the launcher.
All four views require Python 3.10+ and PySide6 Essentials 6.8+.
An interface import error after those checks can also indicate an
incomplete Agents package. No provider sign-in is needed to open a view.

On clean exit, chat sends the launcher a `::dockpipe-display-closed::<launch-id>`
line after saving local state and releasing the chat lock. Supporting hosts
clear only that pending launch. This lets you reopen chat immediately even
if the window closed before the host detected it. Older hosts can keep
the sidebar request pending for up to two minutes.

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
On a Linux X11 launcher with **View → Focus package window**, choose
**Chat options → Return to Dockpipe** or press F6 in the embedded chat
to return to Dockpipe’s page or its visible window selector. From there,
use the launcher shortcuts or press F6 again to return to chat.
With Terminal beside chat on launchers supporting companion focus,
press F6 in the embedded chat, then Ctrl+Shift+F6 in Dockpipe to focus
the selected running shell. Ctrl+Shift+F6 in the shell returns to chat.
The shortcut does not start a shell.
From **Command output** or **Run transcript**, press F6 to return to chat.
You can also choose **Back to chat** in the transcript. This closes both
views, clears the output search and hides the Chats list in narrow panes.
If you open **Command output** from a run transcript, choose **Transcript**
to return to the same run and keep your text selection. Switching the output
to a different run opens that run’s transcript instead. Esc closes only the
active dialog. Press F6 again from chat to return to Dockpipe. These steps
keep the selected task in Activity and leave pending requests and the draft
untouched.

The chat header shows the workspace folder and its parent. Hover over
the path to check the full location. An open chat stays with its original
workspace when you switch projects in Dockpipe.

In a workspace without chats, the history list starts collapsed. Choose
a lead in the message box to start a draft with that provider, or type
directly to use the workspace default. Picking a lead here leaves the
workspace default unchanged. Use **Chats** to
open the list. The message box stays centered while you draft the first
prompt, including in tall split views. Opening Activity or starting a turn
moves the message box below the conversation.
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

If the provider catalog is unavailable or discovery times out, Agents
opens your local history and lets you save drafts. Startup allows six
seconds for provider discovery and up to three seconds per Dockpipe
lookup. A timeout discards partial results. If a Codex or Claude resolver
lookup times out, the notice names that resolver. If two packages claim
the same provider ID, check the user store and explicit package store for
conflicting installations. Choose **Provider setup → Check local setup**
and reopen Agents when discovery succeeds.
The workspace and its local state must still be accessible.

You can type and save a local draft before installing a provider. When
no provider is ready, choose **Provider setup** above the transcript.
The lead selector stays hidden until a provider is available or the chat
has a saved lead. A saved lead remains visible if it becomes unavailable.
Use the Up and Down arrows in the lead picker to skip unavailable providers.
After installing a resolver, reopen Agents and choose a lead for the
draft. Choosing the lead keeps the draft local until you press **Send**.
You can also open **Workspace settings → Provider setup** at any time
to review the detected resolvers and required tools for Codex and Claude.
The **Provider setup** shortcut stays available when your default or saved
lead is unavailable, even if another provider works. In a chat with multiple
providers enabled, losing the second provider disables **Send to both**.
If a resolver lacks read-only support, chat identifies it. Provider setup
also checks whether exactly two available resolvers advertise read-only
support. This check does not enable multiple providers or change the lead.
Regular **Send** still targets the saved lead when it is available.
Dockpipe can find resolvers in both the user store and an explicit
package store. Setting `DOCKPIPE_PACKAGES_ROOT` alone does not limit chat
to that directory. If an unexpected provider appears, check both stores
and confirm the lead before sending.

**Check local setup** compares the current Dockpipe catalog and declared
tool availability with the providers loaded at startup. **Installed resolver**
shows the resolver name and package version when the catalog supplies them.
For example, the current source packages identify themselves as
`codex-app-server 0.1.0` and `claude-cli 0.1.0`. These versions are separate
from the installed CLI version and the JSONL contract version.
**Changes since chat opened** identifies providers that appeared, disappeared
or changed. Two stores can have different copies of the same resolver version.
If Dockpipe selects a different copy, reopen Agents before sending to that
provider. On the welcome screen, **Default lead when setup opened** checks
the workspace default without creating a chat. In a conversation, **Lead
when setup opened** checks its selected lead instead. A draft with no lead
stays unassigned. Both checks flag unavailable or changed resolvers.
If only the other provider
is available, select it explicitly in chat to switch. The check leaves
leads, drafts and running work unchanged.
Local checks have a six-second budget and allow up to three seconds per
Dockpipe command. Closing the dialog discards the result and stops further
lookups after the current one.

On Linux and macOS, **Check local setup** looks for Codex, Go and Claude
in absolute PATH directories outside the workspace. It skips tools linked
back into the workspace and continues looking for an external installation.
If you set `CLAUDE_CLI_BIN`, the check uses that path for Claude instead
of PATH and verifies that it points to an executable outside the workspace.
The report omits paths. It excludes providers with unusable tools from
its **Send to both** availability check and leaves the lead unchanged.
This check runs neither provider CLI. The adapter checks the executable
again at launch. CLI versions and sign-in remain separate. In a terminal,
use `codex login status` or `claude auth status` to check sign-in. Keep
credentials out of chat. Reopen Agents after a setup change.

Use **Settings → Set default lead…** to choose the recipient for new
chats in this workspace. Existing chats keep their saved lead. Changing
the lead in one chat leaves its draft in place and sends nothing.
Each provider keeps its own thread. Check the draft and any shared
context before sending. If another chat opens or routing changes while
you confirm a handoff or enable multiple providers, review the choice
again in the intended chat.

If the selected chat, draft or lead changes while you hold a send button,
Agents cancels that click. Review the current message and click again.

Select a lead and optionally enter its model. Use **Chat options**
for reasoning effort when supported. Claude offers Low, Medium, High, Extra high
and Max. Choose **Provider default** to leave the CLI's setting unchanged.
The Claude adapter checks each explicit choice against the installed CLI
before starting a turn. Model support can vary.

If the saved model changes while you type, Agents keeps your edit in the
model field and stops the send. Press **Escape** in that field to reload
the saved model. Check the current reasoning effort before sending again.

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

When Codex reports a remote control connection change, the transcript
shows **Codex remote control** with its reported state. This describes
the provider process at the time of the notice. It does not establish
where a command ran or whether a task succeeded. Agents does not start
a connection or store the server name, installation ID or environment ID.
An initially disabled connection is silent. After eight changes, a final
notice indicates that further updates are hidden.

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
Choose **Refresh usage** to request another snapshot from the same provider.
The previous numbers clear while the request runs. Closing the view cancels
a pending lookup. No automatic refresh is scheduled.

**Chat options → Provider catalog → Workspace messages** requests active
headlines and announcements from the signed-in provider workspace. This
can contact the account service. Agents shows the result as plain text
only in the dialog. It never polls for messages or adds them to a prompt.

**Chat options → Provider catalog → Account token history** requests
account-wide statistics from a supporting provider. Codex requires an
existing ChatGPT sign-in and may contact its service. The read-only view
shows reported lifetime and peak token counts, streaks, longest turn and
daily totals, newest first. Missing values stay absent. These figures can
include other workspaces and never feed worker thresholds or chat history.

To use a skill, write a message and choose **+ → Send with skill…**.
For a read-only turn in a writable chat, choose **+ → Send read-only
→ Choose skill…** when the lead supports both options. This uses the lead’s
separate read-only history and leaves the writable thread unchanged.
When writes are paused or the chat is read-only, the regular skill
action already uses read-only access. Check the mode in the review.
Filter enabled skills by name locally. With a supporting lead, click or press
Space to toggle up to four skills. These picks stay visible as you search.
For single selection, filtering out the chosen skill clears the choice.
Review the selected names in catalog order.
Then review the provider, access mode, workspace,
new or resumed thread, model, reasoning and exact message. If a different
thread or a newer turn appears in that history, choose the skill again.
Changing the workspace or provider history location also invalidates the
review. Agents checks the prepared message and settings before adding
the reviewed skill identifiers.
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
is the lead. **Send (separate history)…** uses separate writable history.
In a narrow pane, the read-only and writable buttons can stack. Check the lead,
workspace, new or resumed writable thread, model, reasoning and command
output choice before confirming. If the writable history advances during
review, review the message again. If the provider cannot confirm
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
In narrow windows, results appear above the message preview. Drag the
divider to adjust the space for each. Resizing keeps the selected match
and both page histories without fetching the thread again.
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

Title and message results mark **Linked chat** and **Worker transcript**
with the saved read-only or writable access mode. Selecting a result checks
the link again. If local history was unavailable during search, selecting
a result retries the lookup.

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
offer **Pause** and **Complete**. Agents cannot safely clear a goal because
the provider can delete a replacement goal on the same thread.
Review the thread and current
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

When Codex reports a Windows sandbox setup result, chat shows only success
or failure. The latest startup result waits for the first accepted turn.
Each outcome appears at most once per process. To verify the current state,
choose **Chat options → Provider catalog → Windows sandbox readiness** on
Windows. Receiving a report never starts setup or changes permissions.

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

Choose **Titles · both lists** to browse or search active and archived
provider threads together when both lists are available. Each page shows
up to 32 titles per list. Codex merges the two lists by update time,
newest first. Other providers show active matches first. **Older threads**
continues the search. A failed lookup or a thread appearing on
both lists discards the page. Combined results are read-only. Return to
**Titles** to change a thread or its goal.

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
page in the current workspace. Each Codex result shows how many messages
matched in that thread and who wrote the newest matching excerpt. For
example, **3 messages · Assistant** means three messages matched and
the newest one was an assistant reply. Repeated hits in a single message
count once in the list. Choose **Older threads** even on a page
with no matches to keep looking. Switch **Archived only** on to search
archived threads separately. If the provider exposes both lists, choose
**Messages · both lists** to search them together. Each page checks up to
eight threads per list in sequence. Codex uses the same newest-first order
as title search. If one list has no matches on a page but more threads
to check, **Older threads** continues before showing older matches from
the other list. When several pages have no matches, Agents waits to
recheck the other list until it can show results. It verifies the
deferred page before displaying it. Restart the search if a page
changes. If either lookup fails
or a thread appears in both lists on the same page, the page is discarded.
Try again to refresh the results. **Preview matches** shows matching messages.
Use **Next** or F3 and **Previous** or Shift+F3 to step through repeated
matches on the displayed page. The current match is underlined. Navigation
wraps without loading another page or including the speaker labels.
**Preview full thread** returns to the ordinary paged preview. Matching is
literal and case-insensitive and happens before text is shortened for display.
A failed lookup means the page could not be checked. It does not establish
that there are no matches.

**+ → Attach text file** reads a regular UTF-8 file of up to 32 KiB
for review. Cancel the loading dialog to discard the result immediately.
If a filesystem is slow, another attachment must wait until the previous
read returns. Confirming the preview adds the text to the draft.

In a writable chat, **+ → Send read-only** offers the lead’s supported
file references, image files, clipboard images and skills. Each choice
uses the separate read-only thread for one message. Check the access
mode and thread before confirming. Adding text to a draft leaves the
access mode of a later send unchanged.

To send a file reference, first type your message. Open **+ → Find
workspace file**, search and select a file, then choose **Review send with
@path…** on a supporting lead. If the picker offers multiple references,
use Ctrl or Shift to select up to four files. Choose **Keep selected paths**
before searching again. Kept paths stay visible until you remove them or
close the picker. With paths kept, a new search starts with no matches
selected. Click a match or press Down then Space to include it.
The confirmation lists kept paths first, then selected matches in search
result order, skipping duplicates. Preview and Add path
still act on the current file. Confirm the workspace, thread, access,
message and relative paths. Changing the workspace or provider history
location invalidates the review. Agents checks the prepared request before
adding the path annotations. This sends to the lead only. The provider can use its tools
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
**Add whole file to draft**. In either file preview, highlight an excerpt
and choose **Add selection to draft** to copy just that text with a line
reference such as `docs/guide.md#L3-L5`. Local file picks use the file name
only. Workspace searches use the relative path. These actions leave the message unsent.
The draft and any text you choose to include are saved in local history.

Enter a prompt and choose **Context → Send images** for up to four still
PNG or JPEG files. Leads that accept only one file show **Send image**.
Each image can be up to 4096 × 4096 pixels. All images together must fit
within 16,777,216 pixels and 512 KiB, both before and after preparation.
Agents re-encodes the pixels and shows the prepared images in send order.
Select each numbered tab to review its image. Drag tabs or choose **Move
earlier** or **Move later** to change the send order. Numbers identify the
original selections. **Remove image** excludes the current tab from this
send and leaves the original file untouched. At least one image must
remain. Cancel to start over or send text alone from the composer.
Agents sends the remaining images in the final tab order. Changing tabs
or reordering images while holding Send cancels that click.
The same ordering controls are available when steering a run. For a new
message, verify the workspace, message, access, new or resumed thread and
command output choice before sending. Nonprinting characters in the workspace
path appear as Unicode escapes. A changed workspace, provider history
location, saved draft, provider setting or thread requires a fresh review.
Agents checks the prepared request against this review before adding the images.
The selected model must accept images. Only
the lead receives the attachments. Local history retains the text prompt and
an attachment notice. Restoring the prompt restores text alone. The provider
may retain the images as part of its native thread.

For a copied screenshot, type your message and choose **+ → Review
clipboard image…**. This reads one image when you choose the action. The
clipboard can offer PNG or JPEG data, with PNG preferred. If the clipboard
offers only native Qt image pixels and no encoded image format, Agents
prepares a PNG from those pixels. The 4096 × 4096 dimension limit and
512 KiB prepared image limit still apply. An invalid encoded image stops
the review. Check the preview before sending. Copying something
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
the intended run. Agents rechecks the resolver installation and the run's
status revision before queuing text or images. If the run pauses and resumes
during review, reopen Steer to check the current task before sending.
Stop remains available independently of steering.

To send images, choose **Steer…** in either view. Enter instructions,
select **Image files** and choose **Choose images…**. For a copied screenshot,
select **Clipboard image**, then **Review clipboard image…**. Only this
review action reads the clipboard. It accepts the same image formats
as the composer and ignores clipboard text. Changing the clipboard during review leaves the image unchanged.
Check the provider, run ID,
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
the outcome Codex reported for that tool. Commands and file changes can
also show **Declined**. The turn result is reported separately.
If a turn stops before the tool reports an outcome, check the workspace
before repeating the task. An MCP call can show **Progress reported** once.
These labels omit output, arguments and progress text.

Command output collection is off by default. For a capable lead, select
**+ → Capture lead command output once** in the message box. The checked
notice remains visible above the model controls until you clear it or send. This
applies to one submission, including only the lead when sending to both.
Workers and automatic follow-ups do not inherit it.
If the worker supports command output, check **Capture this worker’s command
output once** in **Worker objective** or when reviewing a proposed worker.
The proposal review updates its scope when capture changes. If you were
holding **Allow once**, release it and confirm again after checking the new
scope. Choosing **Review later** clears the checkbox.
Review the capture notice before starting that worker. The preview belongs
to that run even if other workers use the same provider. It stays out of
the worker report and the prompt sent for synthesis. Output can include
sensitive information. Open **Chat options → Command output** to view it
by run. Windows line endings display as single line breaks, even across
streamed events. Progress updates separated by carriage returns appear
on successive lines so earlier values stay visible.
You can also open **Command output** directly from a run transcript
when it has a captured preview. Choose **Transcript** beside the run
picker to open that run’s transcript without changing the selected task in
Activity. Returning to the same transcript preserves your place. Choosing
another run replaces the open transcript. The output search clears, and
the captured text stays out of the transcript.
Selecting text holds your place during
streaming. **Pause display** freezes the preview while capture continues
within the same limits. **New output** indicates that more text has arrived.
Press **Ctrl+F** (**⌘F** on macOS) or use **Find in this run**.
With focus in the output pane, the shortcut fills the field from a
single-line selection that fits. Longer or multiline selections leave
the query unchanged. Enter pauses the preview and searches for literal
text, ignoring case. Ordinary and nonbreaking spaces match separately.
**Previous** (Shift+F3) and **Next** (F3) wrap at the ends of
the preview. Both shortcuts work from the search field or the output pane
without moving keyboard focus. The counter shows your position among
non-overlapping matches in this paused preview. Turn on **Aa** to match
case and press Enter to search again. New output waits until you resume.
Resume, switch runs or close the preview to clear the search. Searches
stay in the viewer and send nothing to the shell or provider.
When you scroll back or select text, incoming output leaves your reading
position in place. **Show latest** appears when new text arrives. It clears
the selection and follows the end of that run without switching tasks.
**Resume display** jumps to the latest captured text. Changing runs ends
the pause. Clearing or expiring a preview removes it even while paused.
If the preview expires, choose a run to view its output. If the same run
starts a new preview, select it again. The new preview can use only the
bytes remaining from that run’s original 64 KiB allowance. Expired text
is discarded. Pending clicks and searches from
the expired preview do not carry over.
Changing to a lead without capture support keeps earlier previews available
in this chat. Once they expire or you clear them, the command output menu
disappears for that lead. Switching chats closes the viewer and retains
the captured output in memory. The run picker includes the worker number
when available and a run ID prefix. Press **Ctrl+Page Down** or **Ctrl+Page Up**
(**⌘** on macOS) to cycle through captured runs from the search field or
output pane. The cycle follows the picker order at the first keypress,
even as new text arrives. Choosing a run in the picker or a change in
available previews resets that order. **Clear preview** discards the
selected preview and ignores later output from that run. Select another
run to see its output. To discard every run’s preview in this
chat, click **Clear all** or focus it and press Space. You can also
clear capture before the first output arrives, even when only a worker
supports capture. The viewer counts runs waiting for output, including
those whose previews expired with space left. Clearing stops local
collection for current runs in this chat. The runs keep working.
If a preview appears, expires or is replaced while you hold the button, review the
updated list and try again. New text in the same previews does not
cancel the action.
Return does not clear output.
The run status updates even while the display is paused. Click **Stop run**
or focus it and press Space to interrupt the entire selected provider turn.
Other runs, including delegated workers, keep running. Return does not
stop the turn. Wait for the final status before retrying an operation.
In narrow windows the run controls move below the selector. Resizing
keeps the same run selected and leaves a paused preview frozen.
While the run list is open, new output leaves the rows in place. Close the
list to refresh their order. If a listed preview expires, the list closes.
Changing the selected run while holding **Stop run**, **Transcript** or
**Show in Activity** cancels that click, even if you return to the first run. A refresh that
detects a status change also cancels a held click, even when a new question
has replaced an earlier one between refreshes.
Choose **Show in Activity** to close the preview
and select that run in chat. If the run is waiting for a decision or answer,
Agents checks that the displayed request is still current before leaving
the preview. Use **Command output** in Activity to reopen
the selected run’s preview, even if another worker has produced output
more recently. The chat menu opens the most recent preview instead.
If another run in this chat needs an answer or approval, **View request**
opens that run in Activity even if it has no captured output. The link
updates while the preview is paused. Use **Next run** to cycle through other
waiting and running tasks without switching the captured output. **View run**
opens a running task in Activity. A new request takes priority over a running
task. Changing the target cancels a held click. These controls send no response.
From Activity you can review a pending request,
steer a supported turn or stop it. Steering sends an instruction to the
agent. Use **Show beside → Terminal** for an interactive Dockpipe shell.

Agents holds previews in memory for up to 16 recently active runs across chats, with at most 64 KiB
of text per run plus a truncation notice. When output exceeds this limit,
a notice below the preview appears even while paused. Resume shows the
captured text up to the limit. Further output discarded from a full preview
does not move that run to the top of the list. Codex counts bytes before
the viewer converts Windows line endings to single line breaks. The limit
notice can therefore appear with less than 64 KiB of displayed text.
If a run drops out of the
16 previews and produces more output, the viewer tells you that earlier
output is unavailable. The run keeps only its remaining capture allowance.
The notice stays outside the text you can search and copy.
Clear the current chat's output in
the viewer or exit Agents to clear all previews. Clearing also discards
later preview events from those runs. It cannot stop an already requested
provider stream.
Codex shows **Command execution · In progress** once per command when it
first reports output or polls the running process, even with capture off.
In the preview, **Waiting for command** indicates a background poll and
**Provider sent input** marks a nonempty terminal interaction. The markers
omit input and process IDs. Consecutive polls share one waiting marker.
After new command output or provider input, the next poll shows a fresh
marker. Command output may still echo input.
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

When Codex streams a plan, **Drafting plan** appears once for that plan.
**Plan failed** means the plan item failed. The assistant may still reply.
Codex may send a completed plan as plain text. Its preview shows the final
text, omitting draft fragments. You can quote a passage or use **Revise plan**
on the latest plan to edit a copy as plain text. Lists and progress labels
remain literal text.

Click **Plan update** or **Diff update** in the conversation to review
that exact Codex update. **Chat options → Review plans and diffs** opens
the most recent update. Neither action reads a workspace file or applies
a change. Patches longer than eight lines or 480 characters appear as
a single **Review patch** link in chat. Ctrl+F expands the recorded text
while you search. Run transcripts keep the full recorded text. Click **Diff
update** or **Plan update** there to review only that run’s updates, even
when the main chat has moved on. **Review plan…** opens that run’s latest
recorded plan, even after another worker posts a newer one or the plan
moves to an earlier page. You can quote from that plan. To revise the
conversation’s latest plan, use the main chat preview.
**Review diff…** in the run header opens
its latest recorded patch, even when the update is on an earlier page.
Agents looks up that patch in local history without loading the intervening
messages or reading the workspace file. The shortcut stays hidden when
the run has no recorded diff. You can compare files and review eligible
changes for Apply or Revert from the same dialog.

In the main conversation, **Chat options → Review plans and diffs** also
includes **Earlier plan** or **Earlier diff** when the latest Codex update
of that kind is on a previous page. The newest update appears first.
Agents looks up these updates in local history without scrolling the chat
or loading intervening pages. An empty diff retires the previous patch.
Open the relevant run transcript to review another worker's patch.
Worker updates show the same worker
number as the transcript. Reopen the preview if a new update replaces the
one you selected, even when its text matches exactly and it appears at the
same position on the next page. The file confirmation repeats the selected update
and its origin before you apply or revert it. A preview may be truncated and
does not establish which changes reached disk.
Choose a plan step, file section or diff hunk, or select any passage by hand.
File sections use Git diff headers or paired unified diff headers. Selecting
one highlights only the displayed lines and never opens the named path.
When Codex is available with workspace file support, select a file or hunk
and choose **View current file** to read the displayed path. If the diff
includes an unambiguous workspace prefix and both full Git blob IDs, choose
**Reported path** or **Without prefix** first. Changing paths clears the
snapshot and requires a new read. This choice is for comparison only.
Apply and Revert ask you to choose the path again. This also works for Codex worker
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
or type a number in **Page L42 /text** and press Enter. A page jump reads the
selected page directly and checks the same snapshot as sequential navigation.
After opening the current file, select a hunk with F7. Choose **Old L42**
or **New L45** to jump to its original or resulting start line in that
same snapshot. Choose the number that matches the version on disk.
Matching starts share one **Hunk L42** button. A side with no lines has
no shortcut. These numbers come from the patch header. If only some hunks
are applied, the line can differ from both numbers. You can also enter
**L42** for line 42 or search for nearby text.
Line search counts Git line endings from the start of the
file and scans up to 1 MiB. Enter **/text** to find a case-sensitive literal
in the first 1 MiB. Press Enter again to find the next match, wrapping to
the first. A query can contain up to 128 characters on one line. Matches
spanning two pages appear in full. Use page numbers beyond the scan limit.
Pages cover about 32 KiB each and keep UTF-8 characters
and CRLF line endings together. Each read checks for links and validates
the selected page as UTF-8 text. If the file identity, size or timestamps
change, choose **View current file** again to start over. Changing sections
discards the snapshot. It stays out of chat history and draft quotes.
Attachments and workspace search previews retain their 32 KiB limit.

To save or reverse changes, open the last diff of a successful writable
Codex turn. Earlier updates stay available for comparison. If the latest
patch is empty, exceeds 8 KiB or contains unsupported control characters,
the previous patch stays in history and cannot be applied or reverted.
**Diff update · No preview** means Agents cannot show the replacement.
Check the workspace before relying on earlier changes. **Review diff**
returns when a new preview is available.
The viewer explains why a diff is preview-only, including when a worker
stopped or another update replaced the patch. Open **Review diff…** in
the run transcript to inspect the latest available preview.
If a run stopped without confirming
success, inspect the workspace for changes.

While a writer or provider change is active or its outcome is uncertain,
you can still inspect earlier diffs. Apply and Revert stay hidden until
workspace writes are available again. If a worker disconnected, use
**Workspace settings → View previous writer’s run…** to identify it.
Confirm it stopped only after checking its processes and workspace changes.
Releasing the pause leaves the interrupted run’s status unchanged.

Choose a whole file for **Apply file…** or **Revert file…**.
Choose **File N · Hunk M** in the passage list for **Apply hunk…** or
**Revert hunk…**. You can also double-click a file or hunk header in the
diff or press Enter on that line to select it. Selection alone never
writes a file. Freehand selections are for quotes only.
For a supported text change, **File diff** or **Hunk diff** shows lines
added (+) and removed (−) in the selected patch, excluding context.
These counts follow the displayed diff. Revert reverses the changes, and
the save confirmation shows which changes still need to be made.

Binary content changes, unsupported Git headers and incomplete hunks stay available
for quotes. Agents hides Apply and Revert for the entire affected file,
even when its first hunk is complete. Select another file in the same
update to review its changes independently.

Use **Find in this update** (Ctrl+F) to search the displayed plan or diff.
Enter or F3 finds the next match. Shift+F3 goes back. Both wrap around.
Search ignores case and accepts up to 128 characters. Press Escape in the
search field to return to the preview. Finding text clears the selected
file or hunk and its workspace comparison. For a match inside a change,
choose **Select this hunk** to highlight that change for review. For a
match in a file header, rename or mode line, **Select this file** highlights
the whole file section, including all its hunks. Neither action reads a
workspace file. Apply and Revert still require separate confirmation.
Switching updates clears the query.

With focus in the diff, press F7 for the next hunk or Shift+F7 for the
previous one. F8 and Shift+F8 step between whole files, including changes
to permissions alone. Both shortcuts wrap at either end
of the displayed update. Tab to **Apply hunk…** or **Revert hunk…** and
press Space to review the selected change.

Outside Git, Codex may include the workspace folder in a reported path.
When a text edit carries both full Git blob IDs and one unambiguous
workspace prefix, choose **Use reported path** or **Remove prefix** before
Dockpipe Files reads the file. Cancel leaves both paths untouched. Choosing
the shorter path requires the complete original and resulting file contents
to match the recorded IDs, including when reverting. The choice applies only
to this review. For a single hunk, Agents checks the entire patch against
both versions and saves just the selected change. A partially edited file
must pass the full-ID checks below. Moves, creations and deletions always
use the reported paths.

Check the file path, direction and lines in the confirmation dialog.
Confirmation applies only to this chat session and this specific update.
Choose **Preview result** to inspect the proposed text before saving a file,
creating it or moving it with edits. For a single hunk this includes the
rest of the file as it was when you opened the confirmation. The result
uses the prepared bytes and does not read the file again. It stays local
to this review. Use F7 in the confirmation diff to choose a hunk before
opening the result. The preview jumps to its first change, skipping leading
context. For removed lines it shows the line that follows or the end of
the file. In a multi-hunk result, use **Jump to hunk**, F7 or Shift+F7
to inspect another change across pages. The highlighted page shows the
hunk and line number. Both previews keep the original hunk number when
you choose one hunk or finish a partial save. **Back to diff** returns to that
hunk. This navigation keeps the save scope unchanged.
Use **Find exact text** in either preview to search the entire prepared
version. Enter or F3 advances and Shift+F3 goes back, wrapping across
pages. Both directions include overlapping matches. The line number
beside the search field locates the match in the displayed version.
The hunk label above it still identifies the change under review.
Matches are case-sensitive and use the original characters before
display escapes. Switching between **Before save** and **Result** keeps
the query and restarts the search. Returning to the diff clears it.
Pages of about 32 KiB keep UTF-8 characters and CRLF
pairs together. A notice identifies pages that escape hidden characters
and double literal backslashes. Choose **Back to diff** and check consent
again to save. In the result preview, toggle **Before save** to inspect the
workspace text used to prepare this change. Toggle it again to return to the
result. Both views follow the same hunk even when line numbers differ. This
works for Apply and Revert, including moves with edits. For a deletion, use
**Preview before deletion** to inspect the file being removed. A creation
has only a result preview. For a rename without edits, choose **Preview
current file** to inspect the workspace text that will move. Returning
to the diff requires fresh consent to apply or revert the rename.

The file selector, comparison path and save confirmation show nonprinting
characters in file names as Unicode escapes. For example, `note\u200B.txt`
contains a zero-width space. Dockpipe Files uses the original name.
After restarting Agents or receiving a replacement diff, review the file
again even if the patch text looks identical.
The line totals and colors show what the selected operation will add and
remove, including when reverting. When the reviewed lines contain carriage
returns, the confirmation labels each line ending after the diff sign.
For example, changing `- [LF] same` to `+ [CRLF] same` changes only the line
ending. `[CR]` marks a final carriage return without a line feed, and `[none]`
marks an unterminated line. These labels are never written to disk.
**Show whitespace** marks spaces and tabs in the diff, the proposed file
and the file before saving. The setting follows you between these views.
It turns on automatically when an added or removed line contains a tab
or ends with a space. Toggling it leaves the reviewed bytes unchanged.
The confirmation escapes characters Python classifies as nonprinting in
hunk text, apart from tabs and line endings. Supplementary characters
such as Unicode tags use eight hex digits. For example,
`\u00A0` marks a nonbreaking space and `\\u00A0` marks the
literal six characters. In this view, backslashes in hunk text are
doubled for display only. Apply and Revert use the original bytes.
For a file with multiple hunks, **Jump to hunk** moves within the
confirmation without changing what will be saved. F7 and Shift+F7 in
the confirmation diff also move between hunks without narrowing the edit.
To save from the keyboard, press Space on the consent checkbox, then
tab to the save action and press Space. Enter on the save action cancels.
To narrow a whole-file text review, choose **Select hunk** with the original
hunk number. This closes the confirmation without saving and selects that
passage in the diff. Choose **Apply hunk** or **Revert hunk** to check the
file again. The previous confirmation does not carry over.
An earlier change can shift the selected hunk. Agents checks the current
lines against both sides of earlier changes that affect line counts.
If repeated lines match both sides, Agents uses the two complete Git
blob IDs to verify the position. It stops if either ID is missing or
abbreviated, or if multiple layouts still match.
Check for unsaved edits in other windows,
then explicitly confirm the write. Dockpipe Files checks the reviewed
revision before replacing the file. Agents reserves the workspace while
saving. There is no Git staging, commit or provider request.

This works on UTF-8 workspace files up to 1 MiB with matching
Git headers and complete text hunks. On Linux, Dockpipe Files preserves
existing execute bits during a text update. Agents preserves Git's
`\ No newline at end of file` markers in the review. A hunk with an
empty side normally needs to fill or clear an entire file. For an insertion
or deletion without surrounding lines, select the whole file or one hunk.
Agents verifies the full diff against both complete Git blob IDs (SHA-1 or
SHA-256). You can apply or revert hunks individually, even after restarting
Agents. When a file contains a mix of old and new hunks, Agents reconstructs
both complete versions using the unchanged lines and checks both IDs.
To finish a partially applied text edit, choose **Select whole file** and
then **Apply** or **Revert**. When both complete Git blob IDs establish
a unique mix of old and new hunks, the confirmation lists the original
hunk numbers still needed in that direction. Its preview shows only those
changes, with line numbers based on the current file. Check them before
saving. Agents verifies the result against the requested file version. It
refuses unrelated edits, ambiguous matches and searches that would require
more than 32 possible layouts. Review the complete file if this happens.
You can also finish a partial edit when Git supplies abbreviated IDs of
at least seven digits each. Every hunk must identify its own side by its
lines alone. Agents checks both reconstructed files against those prefixes
using the same hash algorithm. The confirmation warns that only the supplied
digits were verified. This warning also appears when a whole-file or
single-hunk operation checks abbreviated IDs. The diff still shows just
the remaining hunks when finishing a partial edit.
Saving checks the full current file revision again in either case.
When both sides contain lines and one starts with the entire other side,
Agents checks the Git index for both whole-file and single-hunk edits.
This catches retries that could delete the next identical line after
another editor changes the file. For abbreviated IDs, both prefixes must
match the complete file versions using the same Git hash algorithm.
Short IDs verify only the supplied digits. Without an index, Agents can
only compare the lines. If a removal matches both versions at the same
position, the confirmation shows the starting line of the first ambiguous
hunk. Check the current file before saving. Applying or reverting the
change again could remove another copy of a repeated line.
If other changes prevent verification, Agents refuses the edit.
For new or deleted regular files, a matching Git mode header (100644)
and either a complete content hunk with `/dev/null` or an empty Git blob
index for a zero-byte file are required. When a creation or deletion includes
a Git index, Agents checks the exact file bytes against the recorded blob
ID or its supplied prefix in both directions. This includes the final
newline. For abbreviated IDs, the confirmation warns that only the
supplied digits were verified, including for empty files. The file
revision check still uses the complete SHA-256 digest.

For creations, deletions and moves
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
This path also supports binary files up to 1 MiB. Files containing a NUL
byte or invalid UTF-8 show only the rename details, size and revision.
When Git reports
a change between 100644 and 100755 alongside a 100% rename, choose
**Apply rename only** or **Revert rename only**. The current permissions
and file contents stay unchanged.

Codex 0.144.1 omits pure renames from turn diffs. For a move with edits,
choose the whole file and review **Move and edit**. Agents checks the
original and resulting bytes against both complete Git blob IDs in the
Codex diff. Dockpipe Files first moves the file without overwriting a
destination, then checks the revision again before writing. These are
two separate operations. If the write is unconfirmed, inspect the
destination in Files. **Move confirmed** means the rename succeeded,
even if the text write could not be confirmed. The notice shows hidden
characters in both paths as Unicode escapes. Agents leaves the file there
to avoid moving an external edit back to the old path.

If the file already moved, select the same whole-file **Apply** or **Revert**
again and choose **Destination text only**. For Revert the destination
is the original path. This option requires both complete Git blob IDs.
Agents checks only the selected destination. It must contain exactly
the text expected before the change. Review the proposed text and confirm
**Save destination text**. A successful write leaves the other path and
permissions alone. The worker report records that only the destination
text was saved. If the change is already present or another editor changed
the file, inspect the file in Files before taking further action.

Git renames can quote either path or both. The rename headers must match
the source and destination exactly. For moves with edits, Agents also
accepts Git similarity and rename headers. If Git also reports a change
between 100644 and 100755, **Apply move and text** and **Revert move and
text** leave current permissions unchanged. Check the excluded modes in
the confirmation dialog. Codex moves require two complete Git blob IDs.
With explicit Git similarity and rename headers, Agents also accepts two
abbreviated IDs of 7–39 digits each. Both file versions must match the
same hash type, SHA-1 or SHA-256. The confirmation flags abbreviated IDs
because only the supplied digits were verified. For a move, the comparison pane starts on
**Destination**. Choose **Source** to check the old location. Switching paths
discards the previous snapshot. Press **View current file** to read the
selected path. If it is absent, the other path is never opened automatically.

For a regular file with both text changes and a Git mode change between
100644 and 100755, select the whole file or a single hunk. Review the
text-only patch before confirming Apply or Revert. Agents must be able to
verify both complete file versions against the Git blob IDs or their
supplied prefixes of at least seven digits. With abbreviated IDs you can
apply or revert several text hunks in any order when each block matches
only one side of the change. Agents reconstructs both file versions and
checks both prefixes. If one side starts with the entire other side, a
partial edit must restore the recorded target. The mode values shown
come from the diff. Agents leaves the file's current permissions alone.
Permission-only changes are preview only.

Moves with abbreviated blob IDs but no explicit Git rename headers,
links, binary content changes, file
creation or deletion with executable mode, malformed newline markers and
incomplete hunks are refused. If review or saving fails, Agents clears
the comparison snapshot and keeps the selected path. Choose **View current
file** to check that path again before retrying. The revision check cannot
exclude an external write racing the final filesystem replacement.

**Quote in draft** adds the selected lines to the current draft. Type your feedback below the quote,
check the intended recipient, then send when ready. Quoting neither applies a
patch nor sends a message. Archived chats retain read-only previews.

Choose **Revise plan** on the latest plan. For structured updates, add,
remove or reorder steps. The proposal includes only the numbered steps,
without progress labels or the provider's explanation. Each step must fit
on one line within 512 UTF-8 bytes. A structured plan can have 1 to 30
steps. For a completed text plan, edit the full text, including line breaks.
Choose **Add revision to draft**. If the draft, lead or plan changes
while you edit, reopen the preview. Review the proposal and recipient
before sending. Codex retains the original progress until it issues an update.

To propose a change directly to a running agent that supports steering,
open its run transcript and choose **Review plan → Revise plan to steer**.
Edit the latest plan for that run. **Review steering** shows the exact
instructions, provider, worker or turn, access mode and run ID. **Send
instructions** queues the proposal for that run alone. The 4096-byte
steering limit includes the proposal heading. Cancel to keep editing.
A new plan, even one with identical text, requires a fresh review.
Steering leaves the main draft alone and does not establish that the
agent received or adopted the proposal.

Use Ctrl+Enter in the composer to send. The shortcut is inactive in search
and other fields. Use Ctrl+Shift+F to search chats by title or provider.
The **Draft** label marks chats with saved composer text. Enter `is:draft`
to list them, or add a title or provider after it, such as `is:draft Claude`.
Use **Show archived** to include archived drafts. The sidebar does not
search or display the draft body.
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
to include other open and archived chats. Matches show the recorded provider
ID and message type, including the worker number for delegated tasks.
Read-only runs and confirmed unsent prompts are labeled separately.
In either search, use **All messages** to narrow results before paging.
For example, choose **Worker replies** to find the original reports or
**Synthesis** to find the lead’s combined answer. **Writable worker replies**
uses the recorded access level. It does not imply a file was changed.
**Unsent prompts** includes only prompts confirmed as unsent.
Choose **Plan updates** or **Diff updates** to search saved Codex tool
updates by their text, including file names in a diff. **Worker diffs**
limits matches to delegated Codex runs. These filters include earlier
updates for inspection. Finding a change does not authorize a file edit.
When two lead turns in the same chat both have a **Worker 1** on the
results page, the run reference beside each worker distinguishes them.
The number after **Tool** identifies the saved update. It follows the
match into diff review, even if two patches have identical text.
Open a matching Codex diff and choose **Review diff** to inspect that
exact update. A newer patch from the same run leaves the older match
available for reading only. Apply and Revert still require a separate
review of the workspace change.
If you change rows while holding **Open match**, release it and press
again to open the newly selected message.
Changing the filter clears results. Press Enter in the text field or
choose **Search** to run the new search.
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
taking priority. A replacement question or approval can trigger a new alert
even if the provider reuses its ID. Requests that open and close between
refreshes may be missed. Desktop permissions and tray support determine delivery. Alerts contain no chat content and cannot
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
| `agents.attention` | See pending decisions, a paused writer and the latest 100 failed or unknown runs across unarchived chats |
| `agents.recent` | Return to the 20 most recent unarchived conversations |

To add an activity view on Linux/X11, choose **Agents → Actions → Active agents**
and leave the window running. In **Dashboard → Add widget**, select **Active agents**
under live package displays and choose **Add widget**. Repeat for **Needs attention**
or **Recent conversations**. The package
reports a process ID and boot/start token only for an XCB display. The host
verifies window ownership. Other platforms use standalone Qt windows. A dashboard
selection queues the exact conversation and run for chat to pick up when visible.
If you open a worker request while chat is refreshing, it reloads the chat
and checks that the same request is still waiting.
On supported launchers, **Open conversation** in a dashboard widget returns
to the running chat in the same workspace. Otherwise select **Agents** to
follow the queued link. Only the widget launch ID goes to the host.
One instance of each view is allowed per workspace. Chat titles are hidden in
dashboard lists by default. In **Active agents** and **Needs attention**,
the worker number appears before the chat title so you can distinguish
workers using the same provider even when the title is cut short.
Worker numbering restarts on each lead turn. When the same worker number
appears more than once in one chat in a widget or the Activity list,
each row includes the first eight characters of its run ID. If these
match too, the rows show the full IDs. Open the run transcript to check
the full ID.

Filter each widget independently. **Waiting** shows pending decisions and
questions, or recent chats containing either. Choose **Approvals** or
**Questions** to see just one kind of request. A recent chat can appear
under both filters, even when its latest run finished. Hover over **Updated**
or a compact row to check the two counts. In **Active agents**, choose
**Workers** for delegated tasks, **Running** for runs in progress or
**Stopping** for cancellation in progress. In **Needs attention**, choose
**Paused** for the run blocking workspace writes, **Failed** for failures
or **Unknown** for uncertain outcomes. In **Recent conversations**, choose
**Active** or **Idle** based on every run in each chat, even if the latest
run finished first. Choose **All tasks** or **All chats** to clear this filter.

When multiple providers appear, combine this with the provider filter.
**Active agents** and **Needs attention** filter by the provider handling
each run. **Recent conversations** filters the 20 most recent chats by
lead, even when a different provider ran the latest task. Hidden rows
and their waiting requests are counted. **Needs attention** also flags a
hidden paused writer. Filtering never changes routing or opens a chat.
Choose a row again after changing the filter. A filter stays in place
when the last matching task leaves the list. Select **All providers** or
**All leads** to clear it.

If a filter hides a request, choose **Filters → Show waiting across
providers**. In **Recent conversations**, choose **Show waiting across
leads** to see chats with waiting requests among the 20 most recent.
**Clear current filters** shows all rows in this widget. Neither command
changes saved filters, selects a row or answers a request. If saved
filters load late, your choice in the open widget takes precedence.

By default, reopening a widget shows all rows. Choose **Filters → Save
current filters** (**…** in narrow widgets) to remember the provider and
activity for this widget in this workspace. Reopening restores those
filters with chat titles hidden and no task selected. A missing provider
stays selected until you change the filter. Temporary changes are local
to the window. **Restore saved filters** brings back the saved choices.
**Forget saved filters** leaves the current view alone and starts the next
window with all rows.

Launchers that support saved package widgets keep the placement of **Active
agents**, **Needs attention** and **Recent conversations** in your custom
dashboard. Only the public widget reference is saved with its layout. When
a widget is unavailable, open it from **Agents → Actions** in the current
workspace and choose **Refresh widget** if needed. Restoring the layout
does not start a provider or reuse a saved process ID.

**Active agents** and **Needs attention** show the latest reported input
and output tokens. Hover over **Tokens** or a compact row for the separate
run total across model calls, cached and reasoning token counts, context
window usage and estimated USD cost when reported. Screen readers can
access the same details. A dash means the provider
did not report a count. Zero means it explicitly reported zero. These
figures are snapshots and may change while work is pending.

**Recent conversations** keeps one row per chat. The Lead column shows
the current lead. Hover over **Updated** or a compact row to see the
provider, status and usage of the most recently started run, which may
be a worker. The most recently started run can finish before an older
one. **This chat** counts all active runs, including those waiting for
approval or an answer. Token and cost figures cover the last run alone.
Opening the row returns to the chat.
In a narrow window this closes the **Chats** list to reveal the conversation,
even when that chat is already selected. A side-by-side list stays open.
Use **Active agents** or **Needs attention** to open a specific task.
**Not sent** beside a status means Agents confirmed that the prompt,
worker objective or synthesis request never reached the provider.
**Needs attention** shows this on the affected task. **Recent conversations**
includes it in the latest run details. Choose **Not sent** in the activity
filter to show only those alerts or only recent chats whose latest run
was unsent. A later run can remove a chat from this filter while its
earlier alert remains in **Needs attention**. Opening a link does not
resend anything. An ordinary failure alone cannot establish delivery.
If a chat is archived, its lead changes or send-to-both is toggled after
you select a Recent row, select it again before opening it. Restoring the
previous settings still requires a fresh selection. Draft edits alone
keep the selection valid.

Select a worker from a lead turn with multiple workers to see how many
have succeeded. The total includes workers that already left the list.
The token details also show how many are active, succeeded, failed,
cancelled or unknown. **Active workers** breaks down that active count
by workers awaiting approval, awaiting an answer, running or stopping.
These counts cover one lead turn across providers, including workers
hidden by the current filter. They exclude the lead.

**Needs attention** marks a failed or unconfirmed run that still holds the
workspace reservation with **Writes paused**. It appears after pending
requests even if 100 newer failures have arrived. Open the row to inspect
the run in Agents. Opening it never releases the reservation.

**File edit reserved** links to the successful turn or worker whose
reviewed Apply or Revert holds the workspace. The edit may still be
running. If the row persists after an interruption, check Workspace
settings and inspect the affected files. A new reservation on the same
run requires a fresh selection. The **Paused** filter includes these
edits. Older reservations may appear only in Workspace settings.

On first open after upgrading, Agents indexes visible alerts in the local
history database. Archiving or restoring a chat updates its alert entries
in the same transaction. This keeps widget refreshes and link checks from
scanning archived failures. Older Agents writers also update the index.

If the selected row disappears or the dashboard cannot read local activity,
**Open conversation** stays disabled until you select a row again. Click a
row or focus it and press Space, then press Enter to open it. The widget
rechecks that the same conversation and task still appear in that view
in the same database transaction that queues the link. A queued link to a
recent conversation expires if the chat is archived or leaves the 20 most
recent chats before navigation, including while saving a draft. Changing
the lead or send-to-both setting also expires the link. Restoring the chat
or its previous routing requires a fresh click. Editing a draft alone keeps
the link valid. A link to a
running task in **Active agents** follows it even if it finishes before chat opens.
If the conversation is archived or the worker now needs an approval or
answer, chat discards the queued link. Select the new request to open it.
Each widget first reads activity when shown, then checks for local database
changes every 400 ms and skips unchanged rows. Hiding a widget stops its
timer. If the destination changes while you hold **Open conversation**,
release the button and click again, even if you return to the same row.
If the first read fails, select a row once activity returns. When a task
leaves the list, the keyboard cursor moves to the first visible row.
Press Space to select it before pressing Enter. Updates to token counts
alone leave the selection in place.
**Needs attention** checks that the task
has kept the same status since selection. **Active agents** applies the same
check to approvals and questions. If a running worker asks for input just
as you click, select the new request to open it. If a second question replaces the first
on the same worker, select it again. Agents discards a queued alert link
if its status changed before chat received it, including during restart.
Chat checks the destination after saving the current draft and model,
before switching conversations. A switch clears the editor’s selection
and undo history, including changes you could redo, even if both drafts
contain identical text. Opening a link to the current chat keeps your
editing history when the draft is unchanged. If a task lookup delays navigation,
chat checks the alert again before retrying. A replacement request needs
a fresh selection.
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
Switching leads preserves separate native threads. Confirming a handoff
keeps the current draft text, including unsaved edits, and clears the
selection and undo history. Select any excerpt again for the new lead.
Canceling the handoff leaves the draft and editing history intact.
The confirmation shows the incoming lead’s requested model and reasoning
and whether this chat has a saved writable or read-only thread for that
provider. A saved thread does not guarantee the provider can resume it.
If these settings or either local history changes, review the handoff again.
Changing the lead makes no provider call.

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

If you stop a Codex worker while a file change awaits approval, Agents
declines the change and closes the connection. The outcome remains unknown
because Codex did not confirm interruption. Check the workspace for earlier
edits before retrying.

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

**Outcome unknown** means Agents could not verify the result. A partial
reply does not confirm completion. Check the original session and workspace
before trying again. A confirmed cancellation appears as **Stopped**.

If a writable turn has an unknown outcome or the provider exits without
confirming shutdown, Agents reserves the workspace across restarts.
Read-only work remains available. Choose **View run** next to the pause
notice or **Workspace settings → View previous writer’s run…** to inspect the lead or
worker transcript if it is still available. Opening it preserves your draft
and keeps writes paused. Check the provider session and its processes
separately. Once you know the previous writer has stopped, use
**Workspace settings → Confirm previous writer stopped** for the displayed run.
Confirming releases the reservation and never resends the prompt.
It does not establish that the provider thread is idle. For example,
stopping while Codex is waiting for a file decision can decline the edit
and close the connection before Codex confirms the outcome. The run stays
unconfirmed. If Codex cannot verify the writable thread, check that thread
and the workspace before starting a new chat. The separate read-only thread
can still be used if the provider verifies it.

If Agents closes during a reviewed Apply or Revert, **View original diff run…**
opens the source transcript. The interrupted Dockpipe Files operation has
its own ID. Verify it has stopped and inspect the workspace, including both
paths for a move. Then choose **Confirm interrupted file edit stopped…**.
This releases the reservation without retrying or undoing the edit.
If history was busy after a confirmed move and an unconfirmed text write,
the save dialog identifies both paths. After restarting, the reservation
identifies the original task. Inspect the files before deciding whether
the destination still needs a text update. Older reservations may lack
the source run and show the general writer warning.

If chat history is unavailable before Agents reserves a reviewed edit,
the dialog says no change was sent. If history fails after Dockpipe Files
confirms the change, the file may already contain the edit even though the
worker has no saved confirmation. Inspect the affected paths in Files and
check Workspace settings for an interrupted edit before doing anything
else. Agents does not retry the save.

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
when your lead supports it. The confirmation identifies the workspace, provider, model,
reasoning effort, command output choice and read-only thread. Only the lead
receives this prompt, even with multiple providers enabled. It can resume
the lead’s read-only history from a comparison or review. Regular **Send**
continues the separate writable history. If routing changed since the lead
was displayed, Send keeps the draft and asks you to check the lead. Routing
changes also clear one-time command output collection on refresh. The
read-only choice applies once.
A changed thread, provider, draft or settings requires another review.

When two compatible providers are ready, choose **Enable both…** beside
the message box. Check the lead and peer, then choose **Enable**. On the
welcome screen this creates an empty chat. Cancelling leaves the welcome
screen open. The primary button names the lead, for example **Send to Codex**.
It sends only to that provider. Providers with matching display names show
their IDs on the welcome screen, in setup errors, in the lead picker and
in the handoff prompt. Image reviews identify the recipient by provider ID
for both new messages and steering an active run. The button can use a short
provider ID or **Send to lead** when space is limited. If a provider name
looks like “Both” or contains nonprinting characters, the tooltip and
accessible name identify the single lead by ID. Choose
**Send to both…** to review a comparison. To turn it off, use **Chat
options → Disable multiple providers**.

**Worker options** lists providers eligible for a separate task. During a
turn, open **Activity** to see these options when delegation is available.
Choosing a worker still requires a separate review. Regular **Send** sends
your message only to the lead. Agents saves the draft and checks that
the lead’s writable thread and latest local writable turn still match
when dispatch starts. If either changed while you held **Send**, the
draft stays in chat. Check the conversation before sending again.

**Chat options → Enable multiple providers** allows individually reviewed workers from any
available provider with read-only support. **Send to both** requires exactly
two available providers and starts two billable read-only turns after a preview. Each provider
has a separate read-only thread so it cannot inherit a writable conversation.
Both receive the entire draft, including the filename and contents of
any text file added to it. Remove private passages before confirming.
To compare only an excerpt, highlight text in the message box and choose
**+ → Send selection to both…**. Check the excerpt and the two read-only
threads before confirming. Only the excerpt is sent as the new message.
The complete draft stays in the message box, including the selected text.
With an excerpt highlighted, **Send to both…** previews the full draft.
Choose **Send full draft to both** to include text outside the selection,
or **Review selection only…** to check the excerpt in a second preview.
Switching previews sends nothing. Earlier provider history and workspace
access are unaffected.
The preview uses the text in your draft even if the file changes on disk.
When the review contains tabs, nonbreaking spaces or other nonprinting
characters, choose **Show hidden characters…** to inspect them as Unicode
escapes. Line feeds remain line breaks. A literal backslash appears twice.
Closing this view returns to the original review without sending anything.
The providers receive the reviewed text with its original characters.
Review the workspace, lead and peer, their models and reasoning settings, tool access
and each new or resumed thread. **Lead · Last turn** and **Peer · Last turn**
open the most recent local read-only turn for that provider in this chat
when one exists. Earlier and Newer stay within that turn. This can include
a failed or unsent attempt. The provider may retain different context.
Returning to the comparison leaves the outgoing text unchanged.
Command output collection applies only to
the lead. Agents rechecks both routes, the saved draft and the capture
choice before starting either call. Agents checks the prepared text,
read-only access, model, reasoning, thread and output capture for each
recipient. The review is specific to the workspace and each provider’s local
state directory. A text review cannot authorize extra attachments, file
references or skills. If either request differs from the review, neither starts.
Once both comparison tasks are staged, the installed resolver checks run
in parallel. Both must pass before either adapter starts. A failed check
or a wait longer than four seconds for the other check stops both launches.
Agents restores the unsent draft unless you edited it. Chat, the individual
run transcripts and Activity mark each confirmed unsent prompt **Not sent**.
A failure after dispatch can leave delivery uncertain. Use **Provider setup**
to check the local catalog. Installation changes after the checks, startup
failures and cancellation can still leave one recipient with the message.
If one call fails after dispatch, check each provider’s result in Activity.
Agents keeps the other result and does not automatically retry either call.
To retry just the failed side, select its run in **Activity**. Check what
ran and resolve any setup issue first. If needed, change the lead to that
provider and confirm the handoff. When the chat is idle and the failed
prompt is the current lead’s latest read-only turn, choose **Review retry…**
in Activity. Verify the provider, thread, workspace, settings and text.
**Retry text read-only** starts one billable call and leaves the current
draft intact. It sends the original prompt text, including any paths or
file contents already in that text. Images, skill selections and file
annotations are not reattached. The resumed provider thread may still
contain previous attachments and instructions. A newer read-only turn
invalidates the review. Cancel to keep both results without starting another call.
**Send to both…** would also contact the successful provider again.

To retry an excerpt without replacing your draft, make the intended
provider the lead, select the text and choose **+ → Send selection
read-only…**. Verify the recipient and its read-only thread. The lead
receives only the reviewed selection as the new message. The full draft
stays in the message box. With part of the draft selected, **Send
read-only…** still previews the full draft. Choose **Review selection
only…** there to narrow the message before confirming.

Switching leads, changing multi-provider access or archiving a chat expires
pending worker, summary and comparison reviews for that chat. Restoring
the previous setting requires a fresh review, even after restart.
A missing provider never causes automatic failover. A thread that cannot be
verified may require a fresh conversation. An unknown outcome is never replayed.

Read-only Codex sessions require Codex CLI 0.144.1. Claude requires a 2.x
CLI with the advertised streaming and tool controls. If a CLI is missing
or incompatible, check the installed version in a terminal and reopen
Agents after correcting it. For a failed read-only send, use **Restore
last prompt** and **Send read-only**. Check the provider and thread in
the confirmation. Regular Send uses a separate writable history.

If Claude reports a sign-in failure, check its status in a terminal and
complete sign-in there. Reopening chat does not retry the call. Use
**Restore last prompt (text only)** to review the text, then check the lead and
permissions before sending. When the initial sign-in check fails, the
adapter withholds the prompt from the CLI. A sign-in failure during a
turn can occur after the CLI received the prompt. Check what ran before
resending. For a read-only request, choose **Send read-only** again.

If the provider cannot resume, check what ran in the original thread.
Choose **Chat options → Copy last prompt to new draft…** to review the
last regular prompt and create a separate, unsent draft. The original
draft stays in place. The new chat uses the workspace default lead.
Check the recipient, access and model before sending. Images, skill
selections, native history and earlier decisions do not carry over.
**Restore last prompt (text only)** puts the text back in the current chat
without sending it. If an image request failed because the selected model
does not support images, choose an image-capable model and select the
images again. Check the order in the new review. Confirm before replacing
a draft. If the conversation, routing,
last prompt or draft changes during review, reopen the action and check
the current text. Neither recovery action sends a provider request.

Choose **Chat options → Chat usage** for a local snapshot of all retained
runs in the selected chat, including older runs outside Activity. Each
provider's totals include worker runs and exclude unsent requests. The
counts beside tokens and estimated USD show how many runs reported each
figure. A dash means no reports. Active or interrupted runs can have
partial figures. Reopen to refresh, even after archiving a chat or removing
a provider. This view makes no provider request.

Open **Activity** to compare each run's token counts and estimated cost in USD.
Select a lead, worker or synthesis run to see **Run total** across its model
calls. The **Tokens** column shows the latest reported input and output counts.
Cached and reasoning tokens are already included. A dash for the run total
means the provider did not supply a usable cumulative count. For example,
resumed Codex threads can include earlier turns in their thread totals, so
Agents leaves the run total unknown even when it has the last call's counts.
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
run and request. Long titles and identifiers wrap in both approval and
question dialogs. Use Tab to reach a scrollable heading and Page Down to
inspect the rest of the text. Codex labels the exact command and working directory or the
workspace patch. **Allow once** applies to this request only. **Deny** ends
the supervised Codex turn and can prevent resuming its thread. **Review later**
leaves the request pending until the provider deadline. A separate worker
proposal shows the proposed objective and billing scope. If the request
expires, changes or cannot be verified, close the dialog and check Activity.

Before sending **Allow once** or a question response, Agents checks the
installed resolver again in the background. If it cannot verify the same
resolver, it withholds the reply and requests cancellation of that run.
Check the transcript for the outcome. Agents never retries the decision
or saves the answer text. **Deny** and **Stop** still work with the original
process if the resolver has been removed. A worker proposal starts a new
process and has its own launch check.

If the worker resolver disappears during **Review worker**, **Allow once**
can leave a failed worker with “Cannot verify the selected provider.”
No worker prompt is sent in that case. Restoring the resolver and reopening
Agents leaves the old decision expired. Review a new delegation to retry.

If a Codex worker loses its resolver while an edit is pending, **Allow once**
can end with **Approval was not sent** and an unknown turn outcome. Restoring
the resolver never retries the edit. Check that the worker has stopped and
inspect the workspace before clearing the write reservation. **Deny** can
still reach the original worker while its request is pending.

**Activity → Delegate** starts a fresh worker with the reviewed objective.
In **Worker objective**, Tab moves from the task text to the requested
response format, optional context, write access and available worker
settings. Space toggles a focused checkbox. Review the exact prompt before
starting the worker. **Edit objective** returns to the same form so you
can revise the task, remove quoted context or change access. Each review
requires fresh confirmation for writable access. Cancel discards the form.
When a worker requests approval for an edit, Tab moves from the details
to **Review later**, **Deny** and **Allow once**. Press Space to choose
the focused action. Enter leaves the request pending.

Workers default to read-only and inherit the selected provider’s saved
model and reasoning effort. Use **Choose settings for this worker only** to
enter a model ID or choose a reasoning effort when supported. If the worker
supports model discovery, **Browse…** requests its model list and may
contact its service. Filter the list by ID, select a compatible effort
and choose **Use for this worker**. This fills the objective form. You
still review the task and access before dispatch. A blank model
or **Provider default** effort uses the provider’s default for that field.
Check both choices in the review. The worker starts a fresh thread and
leaves the lead and later workers’ settings unchanged. The provider still
validates the requested combination.

Select text in the transcript, the unsent draft or both before opening
Delegate. Each selected excerpt has a separate checkbox, off by default.
The review labels the source of each quote. Quoting draft text leaves
the draft intact. The quoted text becomes part of the worker objective
and can reach the lead if you share that objective during synthesis.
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
Repeated JSON fields leave the reply as ordinary chat. When an objective
contains tabs, nonbreaking spaces or other nonprinting characters, chat and
approval details show Unicode escapes and double literal backslashes. Line
breaks (LF) stay visible as new lines. This display leaves the prompt unchanged.
Both review paths show the worker provider and ID, model, reasoning,
workspace, access, reply format and exact objective. Agents sends only this
objective as the worker prompt and attaches no files. Read-only Codex workers can use
tools to inspect workspace files. Read-only Claude workers have tools disabled,
so include the necessary text in the objective. Provider configuration and
ambient context still apply. Agents rechecks the worker descriptor and
route before dispatch, including the adapter path and default effort.
Agents checks the route and records the worker in one database transaction.
If another window disables multiple providers first, the earlier review
expires even if you enable them again.
If the settings changed, deny the stale proposal and review a new task.
Each read-only review covers the exact objective, including any quoted
context. Starting that task consumes the review even if the worker fails or
is cancelled. Review it again to retry. On the same lead turn, Agents
blocks a second active read-only task with the same objective, provider,
model and reasoning effort. Check **Activity** for the existing worker,
including while it waits for input or stops. If this happens after you
choose **Start worker**, the objective form reopens with your text and
settings. Command output capture resets. Edit the task and review it again,
or cancel to leave the existing worker alone. Different objectives, providers,
models or reasoning efforts can run in parallel when the worker budget allows.
A child cannot delegate again or inherit an approval. Both adapters
disable built-in provider delegation tools for leads and workers, including
writable turns. This keeps delegation in the reviewed Agents flow. It does
not prevent an independently authorized shell command or external tool from
starting other processes. There are four concurrent slots and at most eight
children per lead turn.

Before scheduling a worker, Agents checks the prepared request against
the reviewed objective, access mode, provider state directory, model,
reasoning and command output choice. An inherited thread or extra
attachment blocks the launch. If this check fails on a proposed task,
review the proposal again or deny it. Command output capture starts
unchecked on the next review.

For edits, finish a writable lead turn and select **Request workspace write
access for this worker** in the objective dialog. Review the workspace,
provider and exact task (up to 8,000 UTF-8 bytes) before confirming. A lead
can also propose an edit with a final line such as
`{"delegate":"provider-id","objective":"Update the example","access":"workspace_write"}`.
Use the enabled provider ID. Review the proposal in Activity or choose
**Review worker…** in chat. On providers with model discovery, use
**Choose model for this worker…** to request the model list and select
a one-task override. For workers without model discovery, such as Claude,
use **Settings for this worker…** to enter a model ID or choose an effort
when supported. This form makes no provider call. Choose **Use for this
worker** to return to the review. Check the updated model and reasoning
before allowing the task. The objective, provider and access stay unchanged.
**Review later** leaves the proposal pending and discards the override.
**Allow once** starts that worker. If its provider requests permission to
edit a file, review the change separately. A change to the request status
expires the open review even if the next request has identical wording.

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
When usage is unconfirmed, Activity identifies the first affected worker
by dispatch number for this lead turn. Choose **View worker transcript**
under the warning to inspect that run without changing the selected task
or sending a new request. If the warning moves to a different worker,
select the button again. A successful worker can still lack
a run total even when the latest call shows input and output counts.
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

When any unarchived chat in this workspace needs an answer or approval,
a dot appears beside **Chats**. Open **Chats** and choose **Find request**
or **Next request**. At larger text sizes the button shows how many are
waiting. Press Ctrl+Shift+J (⌘⇧J on macOS) to do this directly
from chat. The shortcut cycles through waiting runs in creation order,
including chats outside your current search. It saves your draft before
switching conversations and opens Activity without answering the request.
If the request changes before the switch, choose again.

In **Activity**, **Stop run** stops only the selected turn, even if a worker
starts before the next refresh. Changing the selected run or its decision
while holding a button cancels that click. **Stop tree** stops a lead turn
and all its running workers. With workers active, select the running lead
to choose between the two. Stopping just the lead leaves the workers
running and their reports available for later synthesis.
Select the lead even if it already finished, or select a running worker
when its lead or a sibling is still active. Other lead turns are unaffected.
**Stop all** targets the runs active in this conversation when you press
the button, including each active lead’s workers. Releasing the button in
another chat leaves its runs alone. The Claude CLI resolver
supports cancellation. It cannot redirect a worker in place. Wait for
its result or stop it before reviewing a new delegation.

**Summarize worker results**
sends the reviewed reports to the lead only after checking the exact worker
batch, lead settings, access mode and provider thread again. The lead and
thread stay fixed from this check through recording the summary request.
Agents also compares the prepared request with your review before scheduling
the lead. If withheld text or extra context appears, the send stops and
your draft and reports remain available.
While a worker is active, finish or stop it before switching leads.
After a switch, the reports stay with the original lead. Return to that
lead and reopen **Summarize worker results** to send them. Switching back
does not restore a previous review.
If the lead stopped or failed, wait for its workers to finish. You can
review their reports after restart and explicitly send them for synthesis.
The review and exact prompt identify the interrupted lead. This starts a
new turn with the lead's original access mode. You cannot add workers to
that interrupted turn. An unknown lead outcome blocks synthesis.
For a lead with workspace write access, review the reports again after
restarting Agents or after another write attempt in the workspace. This
includes applying and reverting the same patch, even if the final bytes
match. Canceling a review before saving leaves the previous review valid.
Agents tracks its own write reservations. Check for external edits separately.

If a chat is archived, workspace writes block synthesis or the lead provider is unavailable,
**Chat options → View worker reports locally** shows the objectives,
responses and available patch previews, even with both resolvers removed.
This view leaves write reservations unchanged and sends nothing. Once the
lead and workspace are available, open **Summarize worker results** for a fresh
review. Starting a new lead turn in this chat can replace the set of
reports available for synthesis. Use a separate chat for other work.

In the synthesis review, choose **Lead · Last turn…** to inspect the most
recent local lead attempt for the reviewed access mode. This can include
a review or a failed or unsent turn. Provider history can differ. Returning
to the reports leaves the sharing choices and exact prompt unchanged.
A newer local lead attempt in that mode requires a fresh review, even
when the provider thread and the worker answers are unchanged.

To revisit an earlier group, open a finished worker’s run transcript and
choose **Worker reports**. The preview starts on that worker and includes
only workers from the same lead turn. Reopen it to see later results.
This works after synthesis and in archived chats without restoring them.
Earlier reports stay local and cannot replace the current synthesis request.

Use **Worker reports**
to inspect each objective, status and response. If a run did not succeed,
the review flags its response and asks the lead to treat its claims as
unverified. The notice beside the send controls lists every unsuccessful
worker whose response will be shared, even while you inspect another
report or the exact prompt. It also identifies workers whose objectives
will be sent without any response text in the preview. This can happen
after a failed launch or when both ends of a long response contain only
whitespace. Check **Exact prompt** before sharing the objective.
For example, a worker can claim it saved a file after the
provider denied the write. Check the workspace before relying on that claim.
The local review shows
the worker’s access, requested model and reasoning, and provider-reported
token total for that run. The recorded settings stay local and are excluded
from the summary prompt and dashboard widgets.
An unavailable total is distinct from zero. A worker's estimated cost appears
when its provider reports one. For two or more workers, open **Usage** to
compare each worker’s usage alongside its requested model and reasoning.
When workers used different providers, **All providers** shows their
combined figures above the provider subtotals. Token and cost totals each
show how many workers supplied that figure. A dash means no figure was reported.
The breakdown includes withheld reports and can include partial figures for
unsuccessful runs. It excludes lead calls and stays out of the synthesis
prompt. These figures do not change the worker token threshold.

If you steered a worker, its report shows how many steering requests were
recorded and how many images were included. A request can fail to queue.
The count does not confirm delivery. Open the run transcript to check
the later instructions against the original objective. Agents omits the
steering messages, counts and images from the synthesis prompt. Check
the response before sharing it because the worker may quote those instructions.

Choose **View worker transcript…** in the report to read that worker’s
local messages. The original objective and later steering requests have
separate headings. **Earlier** and **Newer** stay within the same run.
**Return to reports** keeps your sharing choices and selected worker.
This also works in local reports and archived chats. Viewing the transcript
does not send its contents to the lead.

In a short window, scroll through the review to see the sharing notices
and confirmation buttons below the reports. Use **Exact prompt** to check
which objectives and responses the lead will receive.

**Worker reports** counts file tool requests and results separately.
Codex workers show requested, completed, failed and declined file changes.
Patch revisions do not count as additional requests. Claude workers show
local counts for Edit, Write, MultiEdit and NotebookEdit. Untracked names
lack a paired outcome. A result without a status does not establish success.
These counts exclude shell commands and stay out of the summary prompt.

For a failed worker, the report shows a confirmed denial when the resolver
recorded one. Codex automatic denials identify extra permissions, a command
or a workspace change. For **Claude CLI denied permission**, check the
provider terminal before retrying. Agents does not attribute that denial to
a particular tool or assume a file stayed unchanged. The notice stays
local, including after restart. It excludes the provider’s request reason
and paths. Sign-in failures and interruptions alone do not establish a denial.

**Unconfirmed file changes** lists workers with untracked file tools
(including a plain Codex **File change**), results without a status or
missing results. Agents checks each tool in transcript order. A Claude
**Write** result cannot account for a missing **Edit** result. A result
recorded before a request cannot resolve that request, even if the totals
match when you reopen the chat. Check
the workspace even when a worker gave no response or you chose to share
only its status. Matching counts alone cannot prove that files changed.

The review flags a response when a file tool reported failure or a file
change was declined, even if the turn completed successfully or a later
edit succeeded. Check the workspace to see which changes took effect.
Every synthesis prompt reminds the lead that turn success alone cannot
verify files on disk. File warnings stay local by default. To include a
warning, select the worker and check **Share Worker 1’s file warning with
the lead** for that worker number. Check **Exact prompt** before sending.
The warning adds the worker number and whether an operation failed, a
change was declined, an outcome is unconfirmed or a patch preview is
unavailable in Worker reports. After a local Apply or Revert attempt,
the same option can tell the lead that the reported file state may be
outdated. This wording is the same whether or not Dockpipe confirmed
the save. The warning adds no paths, tool
output, counts or file contents. Objectives and answers can still mention
those details. Choosing status only clears the warning choice. Each new
review, including a retry, requires a fresh opt-in.

When a Codex worker
reports a diff, **Reported files** groups up to 16 file sections from each
worker’s latest diff by worker number and status. For executable text
files created or deleted with Git mode 100755, the list shows the path,
operation and **preview only**. Agents cannot apply or revert those
sections. This local list does
not read the workspace or establish which edits reached disk. Agents
does not add it to the lead prompt. Objectives and responses may themselves
mention paths. On **Reported files**, double-click a file line or press
Enter on it to open that section of the recorded patch. Use the worker
heading for the whole patch. Nonprinting characters in file names appear
as Unicode escapes in the list. Closing the preview leaves your selected
worker, sharing choices and prompt unchanged.
In **Worker reports**, choose **View reported patch…** to
inspect that worker’s latest recorded Codex diff up to 8 KiB, including
reports withheld from the lead. This read-only preview does not access
workspace files. A replacement without a preview clears the worker’s
file list and patch button. The notice stays local. If the patch changes,
review the reports again before
sending. A diff over 8 KiB from the Codex App Server resolver has no saved
preview. The synthesis review lists workers whose latest diff has no
preview here, even when another worker is selected. This does not mean
the edit failed. Check the workspace in Dockpipe Git. A run transcript can show
larger updates only when a resolver actually recorded them.

For a successful writable Codex worker with a saved patch in an active
chat, place the cursor on a file line in **Reported files** and choose
**Review file for Apply or Revert…**. The review opens on that file in
that worker’s diff. Enter and double-click still open the read-only preview.
To see the entire patch, choose **Review for Apply or Revert…** on the
**Worker reports** tab. It opens just that
worker’s patch, including when the original message is on an earlier page.
Choose a file or hunk to compare it with the workspace. Saving requires
a separate review and confirmation. When you return to the synthesis
review, Agents keeps the selected worker and your text exclusions in
the open dialog. Nothing is sent automatically. After workspace activity,
Agents clears optional file warning selections and shows **Exact prompt**.
The local notice names the worker whose patch you reviewed, even if a
different worker is selected on the reports tab. This reminder stays out
of the lead's prompt.
Recheck what the lead will receive, including any claims about changes
you reverted. Check **I rechecked the exact prompt** before sending.
Changing sharing choices clears that confirmation and cancels a held
press, even if you restore the previous choices. A failed Apply or
Revert review also requires this check, even if a terminal edit prevented
Agents from preparing a change and no save was attempted. The warning
stays in the open review. When a confirmed Apply or Revert reserves the
workspace, Agents also records a local flag on that worker. Reopening the
reports, even after a restart, shows which workers need a recheck before
synthesis. The flag records an attempt, including when the final file check
fails. After Dockpipe Files confirms the operation, the worker’s details
show **Apply** or **Revert**, the file number in the recorded patch and
the hunk number for a single-hunk save. This local confirmation describes
one save. Check the current file before relying on it. Another save attempt
for the worker clears the previous confirmation. A replacement diff also
hides it. Neither the flag nor the confirmation adds paths, file contents
or save details to the lead’s prompt.
Canceling before the save or only previewing a patch sets no flag. Older
history cannot identify earlier attempts. Agents does not monitor external file changes.
A newer diff invalidates this review,
even if it contains the same text. Reopen the reports to start again.
You can also reach this action from **Worker reports** in the worker’s
run transcript while a read-only sibling is still running. Another writer
keeps the review in preview mode. Archived chats retain local previews only.

In the main conversation, **View synthesis request** opens the run transcript
with the generated instructions and worker records. The reply stays in the
conversation. Unsent attempts are labeled separately. Use **All pages** to
search the saved request text. Choose **Worker reports** in that transcript
to inspect the local reports behind this specific attempt, including after
restart or archival. The list identifies which fields each request included.
The local objective and response remain visible even when withheld from
the lead. The list excludes workers added later and does not establish
delivery. Older requests may contain only the beginning of long reports.
Agents checks the original excerpt format when opening those requests.
The local report can show a conclusion that was absent from the request.
Check the transcript for the exact saved text.
If the recorded request no longer matches the reports, Agents
leaves the transcript available and declines to link the two.

**Exact prompt** shows the
complete message including any retry notice. Selecting a worker changes
only the preview. For a worker with a response, choose **Objective and
response**, **Response only** or **Objective only**. This also works for
a single worker. The lead receives the worker number, provider, status
and an explicit marker for any withheld field. Check the remaining text
for details repeated from the omitted field. File warnings are a separate
choice. When there are several workers, clear the numbered
**Share** checkbox for a worker to send just that worker’s number,
provider, status and a marker that the report was withheld. Include at least
one report unless all worker objectives were unsent. When Agents can
confirm that an objective never reached its worker, the first review
shares only the status and identifies the unsent task by number and provider.
Choose **Share** to include its objective in the message to the lead.
This does not retry the worker. Other reports start included. After a failed or stopped
attempt, the next review keeps the recorded field and status-only choices for that
lead turn, even after restart. Closing the review without sending does
not save changes. Newly added workers follow the same first-review defaults. If the saved sharing
choices are missing or inconsistent, Agents blocks the retry. Open a
finished worker’s transcript and choose **Worker reports** to inspect
the reports locally.

**After a downgrade**, check **Exact prompt** before retrying. Older
builds can select every worker’s full report again, including text you
previously withheld. If the older build cannot express your choices,
close the review and return to the newer build. A new attempt in the
older build replaces the sharing choices used for the next retry, even
if the provider fails to start.

Check the exact message each time. Withholding a report does not
erase local history, other workers’ references to it or earlier messages
in the lead thread. The review
shows the model, reasoning effort, workspace and whether the lead thread
will resume. The transcript, Activity, dashboard and reports use the same
worker numbers in dispatch order, even when replies arrive out of order.
Numbering restarts for each lead turn. Agents keeps local run IDs out
of the prompt. When a shared response is empty or its excerpt contains
only whitespace and the truncation marker, the prompt names the worker
and tells the lead to avoid treating the task or its status as a finding.
This notice excludes withheld responses and unsent tasks.
After a confirmed cancellation or an explicit summary failure,
review the reports again before retrying. An unknown outcome blocks a retry.
The summary inherits the lead turn's access mode. For long objectives and
responses, the review keeps the beginning and end and marks the omitted
middle with `[truncated]`. Open the run transcript for the full response.
The review and lead prompt name each worker field shared as an excerpt.
Withholding a field also removes its excerpt notice from the prompt.
On retry, Agents flags shared fields whose text differs from the previous
attempt. For example, an upgrade may include the end of a response that
previously showed only its beginning. Withhold the changed fields or
recheck **Exact prompt** and confirm before sending.
**Exact prompt** shows nonprinting characters in the JSON as escapes.
The decoded field keeps its original characters.
Each provider's account, context files, model billing
and policies still apply. Read-only capabilities differ between resolvers.

The user's Dockpipe package scope for `dockpipe.agents` holds SQLite history,
drafts, task objectives, tool messages, approvals and provider continuation
evidence. This is local, unencrypted data. Never paste credentials. Deleting a
chat or cleaning up archived conversations removes its local history and thread
references. It does not purge provider transcripts, separate audit records,
backups or underlying storage pages. Uninstallation retains durable state.
The deletion dialog names the chat and defaults to Cancel. If you change
the draft or another message arrives during confirmation, review the chat
again before deleting it.

If the saved draft changes while you type, Agents stops autosave and
ordinary Send. Choose **Keep my draft in a new chat** to save your text
separately with the current lead. The original chat keeps the other saved
draft. This copies text only and sends neither draft.

**Rename…**, **Archive** and **Restore** in Chat options change the local
conversation only. If another window changes the title, routing or archive
status, check the updated conversation before trying again.

Archived chat cleanup remembers the age filter for this workspace when you
accept it, even if you keep all the chats. The initial filter is 30 days.
Agents never deletes chats automatically. The filter uses the last saved
update, including archiving, a rename, a draft change or a routing edit.
Review the list before deleting.
Older versions did not record every edit time, so check older chat titles
carefully. A changed selection requires a new review.

## Provider contract

### Ownership and compatibility

[Dockpipe package surfaces](https://github.com/Dockpipe-Industries/dockpipe/blob/dev/docs/packages/package-model.md)
provide catalog discovery, workflow execution, resolver asset paths and
project-scoped package state. A workflow declares the resolver package
name in `requires_resolvers`. The provider ID selects the conversation
recipient. The current pairs are `codex-app-server` → `codex` and
`claude-cli` → `claude`. The [agent package](../agent/README.md) retains
its existing container profiles, including the separately named `codex`
and `claude` resolvers.

The table maps the extracted [Go session contract](../codex-app-server/resolvers/codex-app-server/assets/providersession/contract.go)
to the package-owned JSONL protocol. The Go contract version is
`dorkpipe.provider_session.v1`. Consumers of the JSONL protocol check
`v: 1` and advertised capabilities. They need no Go imports.

| Go operation | Package interaction | Responsibility |
| --- | --- | --- |
| Catalog | Descriptor and supported inspection sections | The resolver advertises model, reasoning and optional operations. |
| Start, Send | One process per turn and an initial `start` frame | The consumer selects the recipient and context. The resolver opens or resumes the native session. |
| EffectivePolicy | Requested access, capability limits and provider checks | A read-only request must be honored or rejected. The wire protocol has no general effective-policy snapshot. |
| Decide | `approval` and one `decision` for its ID | Bind the choice to the issuing run. A worker receives its own requests. |
| UserInputPrompt, RespondUserInput | `question` and its correlated `answer` | A consumer without interactive input must stop and report the unsupported request. |
| Cancel | `cancel` and terminal `done` | A request to stop does not establish a cancelled outcome. |
| Recover | Exact `thread` continuation and optional recovery operations | A disconnect can leave an unknown result. Never replay the prompt automatically. |

Agents keeps conversation history under the local user's Dockpipe project
scope for `dockpipe.agents`. A lead binding additionally includes the local
conversation, provider ID and read-only or writable access. A native thread
ID alone cannot establish the project or principal. The CLI owns sign-in.
Version 1 has no portable account fingerprint to prove that a later login
belongs to the original provider account. Keep account-change qualification
open when evaluating a new consumer.

The [DorkPipe TASK-008 record](https://github.com/Dockpipe-Industries/dorkpipe/blob/19053d471c105c09bcd140dafecea65eaae8d8b5/docs/agents/tasks/agentic-app-ui/overview.md)
describes broader workflow and model authoring. DorkPipe retains its
orchestration policy. Agents owns chat, delegation review and its widgets.
The standalone resolver owns provider protocol and supervision.
[Dockpipe #375](https://github.com/Dockpipe-Industries/dockpipe/issues/375)
tracks the SDK and stock installation baseline. Story Management integration
and [DorkPipe retirement](https://github.com/Dockpipe-Industries/dorkpipe/issues/23)
require separate evidence.

### Non-chat conformance fixture

The Linux conformance test in `tests/test_catalog.py` compiles a separate
issue-triage workflow from `tests/triage` with one declared resolver at a
time. Its [consumer](tests/workflow_consumer.py) imports only Python standard
library modules. The test binds the consumer and workflow manifest to
the same resolver name. Before each request the consumer requires the
fixture's pinned resolver version 0.1.0, the expected provider ID and
version 1 of the wire contract. This fixture pin does not constrain chat.
The workflow sends a read-only classification request and checks the adapter
path again before resuming the exact thread to assign priority. It rejects
interactive requests and unconfirmed results.
Each resolver runs alone, alongside the other resolver and after reinstall.
With both installed, a fixture peer streams a plausible label or priority
then disconnects before confirming completion. The workflow stops without
publishing a report, replaying a prompt or switching providers. Its failure
diagnostic omits the prompt and thread ID.
Removing the declared resolver before launch stops the workflow before
either CLI receives a prompt. In separate runs the test replaces the resolver
with different content at the same version or uninstalls it after the
first adapter exits and before the workflow resumes. Only the original
classification request reaches a CLI. No continuation, replay, fallback
or partial report occurs, even with the other provider installed.
The test moves the workflow source out of the workspace before launch.
The temporary catalog contains neither Agents nor DorkPipe. The CLI peers
are offline fixtures and no actual issue is read or updated.

### Discovery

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
and an `action` of `pause`, `complete` or `save_paused`. Only
`save_paused` supplies an `objective` (up to 3,072 UTF-8 bytes). Omit
`budget_action` to preserve the budget, use `remove` for an existing goal
or `set` with an integer `token_budget` between 1 and 9007199254740991.
Success requires exactly a done event with status success, the same thread
and the action as its id, followed by verified provider shutdown.

The optional `workspace_messages` capability enables a read-only inspection
of the same name. Return only active message descriptions as plain text,
with local option IDs. Keep account identity and provider message IDs out
of the response. Distinguish an unavailable feature from an empty inbox.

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
If a successful completion includes `done.thread`, it must agree with the
reported thread. Missing or conflicting confirmation leaves the outcome
unknown. A worker must report a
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
start only for an explicitly selected lead send or a separately reviewed
worker task with a provider advertising `terminal_output`. Only those runs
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
When a question arrives, choose **Answer question…**. Use Tab and Shift+Tab
to move between fields. Enter adds a line in a text answer and leaves a
choice field open. **First incomplete** jumps to a missing or invalid answer
in a multi-question form. Choose **Review answer…** to read the preview.
When available, **Show hidden characters** reveals tabs, nonbreaking spaces,
other nonprinting characters and spaces at the start or end of a line as
Unicode escapes. Line breaks remain visible and literal backslashes are
doubled. This changes only the preview. Typed answers retain the original
characters. For choices, the preview shows the provider's display label.
Codex marks choices with nonprinting characters or unusual spacing as
**Quoted**. Read these in the original preview. For example, `\u0020` is a
space in a quoted value. **Show hidden characters** doubles the backslashes
in those labels too. Selecting a choice sends the original value.
Enter in the preview sends nothing. To submit from the keyboard, tab to
**Send answer** or **Send answers** and press Space.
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

During a writable Codex turn, an active MCP tool may ask for up to eight
required or optional fields. Check the server, tool and fields shown in **Answer
question…**. Treat the server message, field details and labels as untrusted.
The Codex resolver recognizes the standard 2020-12, 2019-09 and draft-07
JSON Schema identifiers locally. A declaration cannot add fields to the
answer or select a default. Agents never downloads the declared schema.
**Server field details** shows any supplied field titles and descriptions.
For a titled choice, **Server labels by field and value** shows each value
and its server-supplied title. Review the actual value before sending.
Agents leaves field details and labels out of the answer. **Send value** shares
the listed text with that server after review. **Send boolean: false**
and **Send boolean: true** share a Boolean answer. Sending false still
accepts the request and sends an answer. For multiple or optional fields, each
**Send** option shows one complete JSON object. Choose the exact combination
to share. Quoted values are text and unquoted true or false are Booleans.
To omit an optional field, choose an object without its name. If every
field is optional, **Accept with no fields** accepts the request and sends
an empty object. Choose **Decline request** to refuse instead.
For a bounded integer field, Agents offers every whole number from the
minimum through the maximum. **Send integer** sends a number. For example,
selecting zero sends the number 0, even when another field is false.
For a list of choices, review the entire selection in brackets. For example,
`{"format":["plain","rich"]}` sends both values in the server's order.
`{"format":[]}` sends an empty list when permitted. Omitting an optional
field leaves its name out of the answer entirely. Only selections within
the server's minimum and maximum counts are offered.
**Server defaults (not selected)** lists any suggested values. They must
match available choices. Nothing is preselected. Choose the exact answer
to send, even when you agree with a suggestion. Omitting an optional field
keeps it out of the answer. The server may apply its own default afterward.
Forms must fit in 14 combinations with labels up to 128 UTF-8 bytes.
**Decline request** and
**Cancel request** send only the corresponding action. Neither stops
the entire turn. No answer is selected initially. URL requests, free
text from MCP and complex forms are unsupported. An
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
Agents checks the conversation, provider, run, request, status revision,
prompts and choices again when sending. A replacement question requires
a fresh answer even if its wording is identical.
If the live request cannot be checked, sending pauses
and the open dialog keeps the draft. A matching refresh restores the Send
button without submitting. A changed or expired request clears the answers.
Stopping a worker also clears its open answer form. If Codex reports a
question resolved before Agents submits an answer, the resolver disconnects
and reports **Outcome unknown**. For a writable worker, the workspace
stays reserved across restarts. Verify the worker has stopped and inspect
its changes before confirming the previous writer in Workspace settings.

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
DOCKPIPE_BIN="$DOCKPIPE_BIN" GO_BIN="$(command -v go)" \
  "$DOCKPIPE_BIN" package test --workdir "$PWD" --only agents
```

For Linux offscreen qualification, run the same package hook with the
following flag and a Python environment containing PySide6 Essentials 6.8+
on PATH.

```bash
AGENTS_REQUIRE_OFFSCREEN=1 DOCKPIPE_BIN="$DOCKPIPE_BIN" GO_BIN="$(command -v go)" \
  "$DOCKPIPE_BIN" package test --workdir "$PWD" --only agents
```

Check for the PySide6 version in the log and a completed package count of one.
This mode uses isolated Python imports, as the installed fixtures do. It fails
on missing Qt, empty discovery or skipped tests, including skips inside the
installed delegation and history subprocesses. It installs nothing. The default
portable run permits skips. Neither run qualifies a native desktop or a live
provider session.

The hook checks isolated compiled archives, user-store removal and state retention,
provider combinations, subprocess fixtures and the [Codex inventory](parity/README.md).
On Linux with PySide6, a fresh process opens each installed desktop view
offscreen. Idle chat is checked with neither provider, each provider alone,
both providers and after removal. The test checks for new chats, runs, tool
launches and Python socket activity through the first refreshes. It does
not monitor native networking or subprocess network traffic. Resolver
removal stops discovery but can leave extracted sources in Dockpipe’s
workspace cache.
On POSIX systems, fresh processes use the installed chat workflow manifest
and a local Claude fixture to create history, verify a second workspace
is empty and check that all five workflow manifests resolve the same
private state directory. The test uninstalls the entire temporary catalog,
compares the database bytes and restores Agents without a provider.
It edits the draft offline, restores the resolver and checks that only an
explicit send resumes the original read-only thread with its model and
reasoning settings. This exercises local recompilation of the same version.
On Linux with non-reaping process observation, a separate Python process loads
Agents and both adapters from the installed archives. It requires Go to build
the Codex bridge. The only provider executables on its search path are offline
fixtures. Separate catalogs also exercise each resolver by itself. The
Claude-only test interrupts a turn and resumes the original thread after
restart with neither Go nor Codex on the search path. With PySide6, the
Codex-only chat approves one edit, displays streaming text and command
output, opens Activity, steers the selected turn, stops it and resumes
the same thread after restart with the same model and reasoning effort.
Another Codex-only test keeps a path across two file searches, cancels
the first review and verifies the confirmed message and UTF-8 path offsets
at the App Server boundary. It checks that the unselected match and file
contents stay out of the request.

With both providers installed, each leads a conversation with two concurrent read-only
workers. The test checks the native inputs, restarts the backend and verifies
the reviewed summary reaches the original lead thread. One case shares a
failed worker’s status while withholding its objective and answer.
With each lead, an offscreen test removes the other resolver from the test
catalog during a writable worker review. It checks that only the lead ran,
then restores the resolver and checks the expired decision, private draft
and release of the workspace write reservation after restart.
With Codex leading a writable Claude worker, a simulated Write failure
followed by a successful turn tests the local warning after restart and
checks the exact prompt sent to the original lead thread.
With Claude leading a writable Codex worker, the tests check separate
authorization for the worker and its revised edit, denial, Stop with and
without a pending approval, and reviewed Revert and Apply after restart.
They also check a provider-reported decline during an otherwise successful
turn and verify that only the reviewed report reaches the lead after restart.
The diff stays available for local review and out of the summary prompt.
The same installation compares simultaneous read-only replies, checks
per-provider thread continuity after restart and verifies that command
output stays in memory for the opted-in lead only. With PySide6, an
offscreen chat cancels and then accepts the two-provider preview, checks
both received prompts and uses **Stop all** while both adapters are active.
After restart, the offscreen chat also reviews a worker's patch, cancels
the first confirmation, reverts and reapplies it, and checks that a file
edited elsewhere during review survives an attempted revert.
From **Reported files**, the tests change the file either before review
or after checking consent for Revert. Both paths preserve the newer text,
require a fresh prompt check and keep that text out of the lead request.
Another installed chat test applies two hunks after restart and reverts
them in the same order. It checks the shifted line numbers in the review,
the saved bytes after each change and preservation of an unrelated edit
between the hunks.
The mixed worker tests stop a read-only worker while another worker waits
for an edit decision. **Stop run** leaves that decision pending. After
approval and restart, the owner can share the cancelled worker’s status
without its objective or partial answer. **Stop tree** expires the pending
decision. The fixture confirms that the proposed file was never created.
The offscreen tests also reopen a dual-provider chat with the saved lead
absent, edit its draft offline and restore both packages. A simulated
Claude sign-out checks that restoring a prompt does not dispatch it and
that a subsequent explicit send resumes the original provider thread.
A separate fixture rejects a read-only prompt after receiving it. The
test restarts Agents, cancels the first review, then confirms the retry
and compares the entire CLI request with the one that failed.
With Claude leading, a failed Codex comparison retries only the selected
excerpt after an explicit handoff and restart. Other Codex retries check
that images stay out of the new request and visible paths remain plain text
without their original annotations.
The fixtures supply the replies, so this test covers
routing and attribution without evaluating model quality or sign-in.

The installed idle test runs the compiled **agents.snapshot** workflow
before either provider is installed, with both installed and after removing
each provider. It checks for the same chat guide with no registered display
and verifies that the provider and build tool fixtures were never invoked.

The archive check expects three resolvers and five workflows, including the snapshot workflow.
The archive check compares packaged source bytes with their owning files,
checks identity, version and Apache-2.0 license fields in normalized manifests,
and verifies the generated workflow runtime records declare offline networking.
The four user-facing workflows require only the Agents resolver. The snapshot
workflow requires no resolver. The check compares compiled host commands and
tool IDs with the expected tools for each resolver and checks both provider
descriptors against the same lists. The local store build must list exactly
the reviewed packages and match their versions, archive names, sizes, SHA-256
digests and checksum files. Only the two provider entries advertise
`agents.chat`. The pinned Linux CLI omits the Agents page title and description
from the store index. They remain in the resolver archive.
This checks local compilation and store export. Distribution provenance and observed network
behavior require separate evidence. PySide6 enables the
offscreen Qt tests. Without it, those tests report a skip. [Epic #46](https://github.com/Dockpipe-Industries/dockpipe-packages/issues/46)
tracks remaining live-provider, native desktop, packaging and feature coverage.
The current interface covers a subset of the Codex feature inventory.
