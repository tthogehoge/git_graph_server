# git_graph_server

[日本語版 README](README_JP.md)

Licensed under the [MIT License](LICENSE).
Third-party licenses are listed in [THIRD_PARTY_NOTICES](THIRD_PARTY_NOTICES).

A Linux-oriented local browser UI for viewing Git commit graphs, logs, diffs, and working-tree changes. It also supports operations such as branch, tag, merge, rebase, and stash management.

## Requirements

Linux is the supported platform.

- Python 3
- [pygit2](https://www.pygit2.org/) (libgit2; optional, and off by default: the Git CLI is used because libgit2 tends to keep files locked. To use it, `pip install pygit2` and start with `--pygit2`)
- Git (write operations and fallbacks)
- Graphviz `dot`

Keep `git_graph_server.py` and the `git_graph/` package (Python modules, `static/`, and `locales/`) together when copying or deploying the application. `git_graph_server.py` adds its own directory to `sys.path`, so it also works with the Windows embeddable Python. You can also run `python -m git_graph` from the repository root. API endpoints are registered next to their handlers with the `@route` decorator.

## Usage

```sh
python git_graph_server.py --open
```

The default URL is `http://127.0.0.1:8000/`.

```sh
python git_graph_server.py /path/to/repo --port 8080
```

If no revisions are specified, branches, tags, and `HEAD` are shown. Press `Ctrl+C` or the Quit button at the top left of the page to stop the server.

Use the following command when using it in a webview:

```sh
python git_graph_webview.py /path/to/repo
```

## Operating the graph

- Click a graph commit to show its log; clicking a log row only selects that commit (the graph scrolls to it), and clicking the selected row again opens its details.
- The log shows a merge graph to the left of each row (like `git log --graph`; commits are listed in topological order). Merge commits are drawn as hollow circles. So that many merges do not fill the column with lines, long lines (more than two rows from child to parent) are not drawn in full; only short stubs at both ends (down from the child row, up into the fork-point row) show that the branch connects somewhere. The stubs end in a small dot so they do not look attached to the commits above/below, and the stubs arriving at a fork point are drawn as short ticks to the right of its node (so they do not overlap the vertical lines, and the number of arriving lines can be counted). Selecting a commit draws all lines connected to it (to its parents and from its children) in full, even long ones, on top of the other lines with a white outline so they can be followed where they cross other lines; the short stubs at their ends disappear because the full line is drawn (down to the end of the loaded range if the parent is not loaded yet). Going back from the commit details shows the log as it was, without reloading it.
- Click the 🔍 button next to a log's title to open the commit search form (it stays hidden until you need it). You can search by hash prefix (4 or more hex digits), subject / body (space-separated words must all appear; case-insensitive, not a regular expression), author, committer (name or email address) and period (both end dates are included), and choose whether to search only the range of the log you are viewing or all commits (all branches, tags and remote-tracking branches). Press Enter or **Search**; click 🔍 again (or **Clear**) to go back to the full log. Search results are shown without the merge graph. Search is available in commit logs only, not in the branch / tag / stash / reflog lists.
- After the graph is refreshed, the selected node/edge stays at the same place on screen. Selecting a commit in the right-hand log scrolls the graph so that the commit is in the middle of the pane: its node, or for a commit that is not a node, the line that omits it (or the end nodes / containing cluster if that line is not drawn). For a commit that is not a node, that line turns orange and a dot with the commit hash marks its position (the middle of the line).
- When there are many nodes (over 1000 by default; see `--cluster-min-nodes`), the graph is grouped into year / month / day clusters (split finer until each holds about 150 nodes). A collapsed cluster shows its period, node count and the branch/tag names inside, and lines show how clusters connect. Click a cluster to expand it; when more than 500 nodes are expanded, the least recently used clusters are collapsed. The cluster containing HEAD starts expanded, and selecting a commit (e.g. from the log) also expands its cluster (periods are split in UTC).
- The "Show merges" checkbox in the toolbar also adds merge commits and the commits where the merged branches split off (small dots without text) to the graph, and draws each merge as two separate lines (the merged-in side is orange). This makes merges of already-deleted branches visible. The setting is remembered in the browser.
- Right-click a log row (or a graph node), or click it to open the **Actions** menu, and choose **Set as A** / **Set as B** to pick commits to compare. While a commit is selected, Ctrl+click another commit (a graph node or a log row) to set the selected one as A and the clicked one as B. Click A: / B: to open a branch log containing that commit.
- The regular **Actions** menu operates on the selected commit, for example creating a branch or tag, or checking it out.

## Undo / Redo

Write operations (creating/deleting branches and tags, checkout, reset, merge, rebase, cherry-pick, stash, commit, fetch/pull, and so on) are recorded before and after they run, so they can be undone later. Use the **Undo** / **Redo** buttons to the right of the Back button in the toolbar, or Ctrl+Z / Ctrl+Y (Ctrl+Shift+Z). Ctrl+Z / Ctrl+Y do not apply while you are typing in an input field. The buttons are disabled when there is nothing to undo or redo (also with `--no-undo` or in read-only mode). The **Operation history** item in the **Other** menu lists the recorded operations.

- **What is restored**: refs such as branches and tags, HEAD, stashes, the local git config, and the contents of tracked files.
- **What is not restored**: untracked files and the staging area (after an undo the changes are left unstaged), files ignored by `.gitignore`, and anything changed on a remote. Push, tag push and remote branch deletion are not recorded at all. Operations that only change untracked files (such as discarding untracked files) are not recorded either. Stashing is an exception: undoing it brings back untracked files too.
- A merge / rebase / cherry-pick / revert that stops on a conflict is treated as one operation until it is finished or aborted, and cannot be undone midway. Resolve the conflicted files in WIP with ours / theirs / as they are, then commit (Continue for a rebase) or abort. The "Merge editor" button on the diff page of a conflicted file resolves it in one of two modes (switch with the buttons at the top; the choice is remembered). There is one result (the content with conflict markers) and both modes edit the same content, so it is kept when you switch the mode. Conflicts are highlighted in red. **Conflict markers** shows ours | theirs side by side on top and an editable result below; pick ours / theirs / both / base per conflict with the buttons, or edit the result directly. **Edit base** shows ours | result in the upper row and theirs | result in the lower row; apply the change of ours / theirs to the result with the arrow button of each difference (a red arrow resolves the whole conflict with that side; the two result panes always have the same content, so you can edit either). The height of the two rows can be changed by dragging the splitter between them. Shortcut keys follow WinMerge: Alt+Down / Alt+Up go to the next / previous conflict, Alt+Right adopts ours and Alt+Left adopts theirs (add Shift for both). In both modes the file is staged only when you choose "Save and mark as resolved". Interactive rebases stop the same way. If you finish a stopped operation on the command line, the result becomes one history entry (it can be undone); if you abort it there, the record is just cleared. Rebases that need post-processing such as moving tags (range, descendants, etc.) are still aborted automatically on a conflict.
- If another git command has moved the same refs since the operation, it cannot be undone. If files in the working tree changed after the operation, you are asked to confirm; when you overwrite them, the overwritten state can be brought back with Redo.
- The history keeps at most 30 operations and lives only in memory (it is lost when the server restarts). What is saved for undo is written to a temporary directory of the OS, not to `.git`, and is removed on exit (nothing is left in `.git`: no objects and no refs). If the server crashes, a temporary directory `git_graph_objects_*` may be left behind.
- Operations that touch the working tree are a little slower because tracked files are scanned before and after (about 0.1-0.2 s with 20,000 tracked files). In a repository with a very large number of tracked files you can turn recording off with `--no-undo` (undo/redo then become unavailable).

## AB actions

Select both A and B to show these actions:

- **Compare A/B**: Show the file diff between A and B.
- **Compare AB logs**: Show the two commit histories side by side.
- **Rebase A..HEAD onto B**: Move commits after A on the current branch onto B.
- **Rebase A onto B**: Check out the local branch at A and rebase it onto B.
- **Cherry-pick A onto B**: Check out the local branch at B and cherry-pick A onto it.
- **Rebase A..tips onto B**: Move local branches descended from A onto B while preserving their branch structure.
- **Align A with B**: Find equivalent commits in the two histories and move A's later commits onto B's history.
- **Find matching parent in A and B**: Find matching commit trees in both histories and move A/B to them. This does not rewrite history.
- **Find closest branch to A in B**: Find the local branch descended from B that is closest to A, then move B to that branch tip. This does not rewrite history.

The three rebase actions rewrite commits and may affect shared history. Back up the repository first, for example by creating backup branches or a `git bundle`. Check which branches will be affected before rebasing multiple branches.

Histories containing merge commits may not be supported by some rebase actions, or the merge structure may not be preserved. The matching actions may also fail to find the correct equivalent commits in some histories. These features are not guaranteed to work perfectly; review their results and keep a backup before using them on important repositories.

### Submodules
In the file view, a submodule is shown with 🔗 and a **submodule** badge, apart from files (trying to open it as a file says "This is a submodule"). Clicking it opens the submodule's file view in another process: at the recorded commit when viewing a commit, or its working tree when viewing the working tree. If the submodule is not initialized or does not have the recorded commit, it is not opened and the reason is shown (fetch it with the update / fetch below).

In **Other → Submodule list**, click an initialized submodule to open it in another process (another server): a new tab in the browser, or a new window in pywebview. The server state is per process, so a submodule is not opened in the same process. Two processes cannot listen on the same port, so the new server picks a free port automatically (the original `--port` is not inherited). Options such as `--read-only`, `--lang`, and `--pam` are inherited. Opening the same submodule again reuses the server that is already running. The opened server runs independently, so stop it with **Other → Quit** in its page when you no longer need it (when started from a terminal, Ctrl+C also stops them together). Uninitialized submodules cannot be opened (fetch them with the update below).

When writing is enabled, check submodules in the list to update them. **Update selected** updates them to the commit recorded in this repository (`git submodule update --init`; uninitialized ones are fetched). **Update selected to remote latest** updates them to the remote's latest (`--remote`; it shows up as a change in this repository, so commit it if you want to record it). They run one at a time; a failure does not stop the rest and is shown above the list. Uncommitted edits inside a submodule are never overwritten. A submodule's contents are a separate repository, so **Undo** does not cover update and fetch.

**Fetch selected** runs fetch in the selected submodules (the working tree does not change). With **Include nested (--recursive)** checked, update, fetch and add also cover submodules inside submodules (update runs `git submodule update --init --recursive`).

**Add submodule...** takes a URL, a path (prefilled from the end of the URL; editable) and an optional branch, and runs `git submodule add`. It changes the index and `.gitmodules`, so commit it if you want to record it. **Undo** can revert an add, but the cloned directory is left in place (you can add it again to the same path). URLs starting with `-` or containing control characters are rejected, and `ext::` is not usable. When HTTP authentication is needed, you are asked for a username and password per host (`https://host`), and only those paths are retried (if a nested submodule asks for another host, you are asked for that host too). The credentials you enter are used only for questions from that host and are never given to another host. They are remembered while the app runs, so you are not asked again (a configured credential helper or SSH keeps working as before).

### Viewing and editing files

The content in the file view (`/files`) is shown in a read-only CodeMirror 6: line numbers, syntax highlighting, search (click the editor, then Ctrl+F), and jumping to a line with `#L12` in the URL. Syntax highlighting covers Python, JavaScript / TypeScript, Java, C / C++, Go, Rust, Ruby, SQL, shell, JSON, CSS, HTML / XML, Markdown and YAML. It does not depend on any external site, so it looks the same offline.

Diffs are also unified in the right pane of the file view. The left pane's **WIP changes** tab shows the diff from HEAD to the working tree; **Commit** opens the shared commit form in the right pane. Legacy `/diff` URLs redirect to the corresponding file view.

When writing is enabled, the **Edit** button in the file view of the working tree (WIP) edits the file in the same editor and saves it, with undo/redo, find and replace (Ctrl+F), go to line (Ctrl+G) and Ctrl+S to save. The line endings, character encoding and BOM of the original file are restored when saving.

Tick **Vim mode** in the edit bar to edit with Vim keys (`:w` saves, `:q` quits, `:q!` discards changes and quits). The setting is remembered in the browser. The editor (about 1 MB) is loaded when a file's content is first shown, so a directory listing alone does not load it.

When editing a Markdown file, drop an image (or any file) onto the editor, or paste a figure (a screenshot, a copied image), and it is uploaded to `attachments/` next to the Markdown file and a link is inserted at the cursor: `![name](attachments/name.png)` for images, `[name.pdf](attachments/name.pdf)` for other files. An existing file is never overwritten (the new one becomes `name-2.png`, ...), and a pasted image without a name becomes `image-YYYYMMDD-HHMMSS.png`. The preview on the right shows the image as soon as it is uploaded. The uploaded files are untracked files in the working tree, so commit them together with the Markdown file. When the clipboard also holds text (for example cells copied from a spreadsheet), the text is pasted as usual.

To rename a file or move it to another directory, press **Rename / move** while viewing a file in the working tree (or a folder other than the root) and edit the path in the dialog: change only the name to rename, or change the directory too to move (missing directories are created). A tracked file or folder is moved with `git mv`, so the change is staged and can be undone from the operation history; an untracked one is simply moved in the working tree. An existing file is never overwritten.

The left pane of the file view is a tree: click a folder to expand or collapse it (the right pane does not change), and press the ↗ icon on a folder row (or on the root row) to open that folder in the right pane, so the two panes can show different folders. In the working tree, drag a file or folder from the tree or from the right pane's list and drop it on a folder to move it: a folder row in either pane, the root row, the breadcrumb above the right pane, or the empty area of the right pane's list (the folder open there). A closed folder opens when you hold the pointer over it for a moment. To move several at once, select rows with Ctrl / ⌘ + click (add or remove) or Shift + click (range) and drag one of them, or press **Move…** in the bar below the tree and enter the destination folder. Tracked files are moved with `git mv`, and a move can be undone from the operation history. The checkboxes in the tree are separate: they are the staging checkboxes.

## Display language

Set the language with `LANG` when starting the server. Japanese is used for an unset or unsupported language.

English display is currently incomplete; some labels and messages may still appear in Japanese.

```sh
LANG=ja_JP.UTF-8 python git_graph_server.py
LANG=en_US.UTF-8 python git_graph_server.py
```

## External editor / diff tool (pywebview)

When started through `git_graph_webview.py` (which passes `--desktop`), the file view of the working tree (WIP) gets an **External editor** button and the diff view gets an **External diff tool** button. Copy `git_graph_server.json.sample` to `git_graph_server.json` (next to `git_graph_server.py`, or pass `--config FILE`) and write the apps to use. Each command is a list (no shell is used):

- `editor`: `{path}` is replaced with the file. If omitted, the OS default editor is used (Windows "edit" association or Notepad, `open -t` on macOS, `xdg-open` on Linux).
- `diff_tool`: `{left}` / `{right}` are the old / new files, `{left_title}` / `{right_title}` are labels. Content from commits or the index is written to read-only temporary files; the working-tree file is passed as is, so you can edit and save it in the tool. A single string (just the executable) means `[exe, "{left}", "{right}"]`.

These buttons work only with `--desktop` on a loopback address with writing enabled.

## Main options

| Option | Description |
| --- | --- |
| `[repo] [rev ...]` | Repository path (default: current directory), then the revisions to show (default: all). Use `.` as the repo to give only revisions. If the path is not a git repository, a page asks for the folder to open and an optional repository address (if given, it is cloned first and then opened) |
| `--host HOST` / `--port PORT` | Listen address / port (default 8000; if it is in use a free port is chosen automatically, but an explicit `--port` that is in use is an error) |
| `--open` | Open the browser after startup |
| `--no-remotes` / `--no-tags` | Hide remotes / tags |
| `--include-tips` | Include terminal commits without a branch or tag |
| `--no-wip` | Hide the WIP node for uncommitted changes |
| `--plain` | If the folder is not a git repository, open it as a plain file manager (files view only: browse, view, edit, create, move, copy, delete; no history, graph or git operations; nothing is created in the folder). A git repository opens as usual |
| `--start {wip,graph}` | First page: `wip` (default) opens the diff of uncommitted changes in the file view while the graph is built in the background; without any commits, it still opens the WIP file view. `graph` opens the graph |
| `--start-path PATH` | Redirect the first access to `/` to a path on this server (e.g. `/files?hash=...`), once. Only paths starting with `/` are accepted (no redirect to other sites). Used internally to open a submodule in another window |
| `--no-count` | Do not check for collapsed commits (dashed/solid lines) |
| `--cluster-min-nodes N` | Group nodes into year/month/day clusters (click to expand) when there are more than N (0 = never, default 1000) |
| `--merge-max-nodes N` | Cap the total graph nodes when showing merges, newest merges first (0 = unlimited, default 2200) |
| `--full-layout` | Do not skip Graphviz layout optimization |
| `--read-only` | Disable write operations |
| `--no-undo` | Do not record operations (disables undo/redo); makes write operations fastest in repositories with a very large number of tracked files |
| `--lan` | Allow LAN access and write operations |
| `--pam` | Require OS account authentication on HTTP access (Linux/Unix: PAM, Windows: LogonUser; HTTP Basic; verified on every request) |
| `--desktop` | For use from a screen on the same PC such as pywebview (shows external editor / diff tool buttons) |
| `--config FILE` | Config file for the external apps (default: `git_graph_server.json` next to the script) |
| `--pygit2` | Read the repository with pygit2 (libgit2) instead of the Git CLI. Off by default, because libgit2 tends to keep files locked (a problem on Windows in particular). Requires `pip install pygit2`; if it is not installed, a warning is printed and the Git CLI is used. Can also be enabled with the `GIT_GRAPH_PYGIT2=1` environment variable or `"pygit2": true` in the config file |
| `--dot` | Print the dot source the server draws first (clustered when the graph is large) and exit |

## Safety

Write operations are enabled only from localhost by default. `--lan` and `--allow-write` accept unauthenticated requests by default, so use them only on a trusted network. With `--pam`, the browser asks for an OS username and password via HTTP Basic, and each request is checked with PAM (or LogonUser on Windows).

Operations such as reset, checkout, and dropping a stash may cause data loss. Back up important repositories and review each operation before running it. Undo does not restore untracked files, the staging area, or changes on a remote.

## Screenshots

![Graph](screenshot/Screenshot1.png)
![Graph2](screenshot/Screenshot2.png)
![AB log comparison](screenshot/Screenshot3.png)
![Diff](screenshot/Screenshot4.png)
![File](screenshot/Screenshot5.png)
![Diff2](screenshot/Screenshot6.png)
