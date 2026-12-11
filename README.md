# prdeck

A merge deck for PRs opened by coding agents: a live board in a [Rex](https://www.superlogical.com/rex/) tab. Agents
register their PRs and mark them ready; you approve and merge them with a click.

Built for Claude Code agents on macOS.

## Install

Needs `python3`, `uv`, the GitHub CLI `gh` (signed in with `gh auth login`), and Claude Code. Rex is needed for
`prdeck pane` and the Agent button; the board itself runs in any terminal with `prdeck ui`.

```sh
git clone https://github.com/hfeixas/prdeck.git
prdeck/install.sh
prdeck pane
```

Clone it wherever you like: the command and the hook point at the clone, and the deck keeps its data in `state/` inside
it.

`install.sh` does three things, and skips any that are already done, so it is safe to run again:

1. **Links the command:** `~/.local/bin/prdeck` → `prdeck` in this folder (`PRDECK_BIN` puts it elsewhere). That folder
   must be on PATH for agents to find it.
2. **Adds the hook** to `~/.claude/settings.json` (backing the file up first). The hook registers any PR that an agent
   opens with `gh pr create`, or with a GitHub MCP tool, and tells the agent how to mark it ready:

   ```json
   {
     "hooks": {
       "PostToolUse": [
         {
           "matcher": "Bash|mcp__.*create_pull_request.*",
           "hooks": [{ "type": "command", "command": "~/.local/bin/prdeck hook 2>/dev/null || true", "timeout": 15 }]
         }
       ]
     }
   }
   ```

   The hook takes about 30 ms on commands that open no PR. It never fails the tool call; its errors go to
   `state/hook-errors.log`.
3. **Adds the agent instructions**, [agent-instructions.md](agent-instructions.md), to the end of `~/.claude/CLAUDE.md`.
   Edit them there afterwards if you like (the installer won't add them twice).

Claude Code sessions that are already running pick up the hook straight away; they read CLAUDE.md only when they
start. Hooks live in `~/.claude`, so this covers every Claude Code session on the machine. Other machines and cloud
sessions need their own install, and register PRs on their own deck.

**To uninstall:** remove the `PostToolUse` entry that runs `prdeck hook` from `~/.claude/settings.json`, remove the
"Pull requests go to the PR deck" section from `~/.claude/CLAUDE.md`, and delete `~/.local/bin/prdeck`.

## How agents use it

```sh
prdeck add   <pr-url> -m "what it does"        # register (the hook does this for gh pr create)
prdeck ready <pr-url> -m "why it is ready"     # turns it green, for the commit it is on now
prdeck working <pr-url> -m "fixing review"     # not ready (any more)
prdeck status <pr-url> [--json]                # merged yet? what does the deck see?
prdeck chain <first> <second> ... --name "X"   # these merge in this order
prdeck ready <pr-url> --after <other-pr>       # or one link at a time (--after repeats; replaces the list)
prdeck order <pr-url> --clear                  # drop a PR's merge order
```

A PR can be a URL, `owner/repo#N`, a number in the current repo, or nothing for the current branch's PR. In `--after`
and `chain`, `#N` means the same repo and `repo#N` the same owner.

## The board

| Row | Meaning |
|---|---|
| READY (green) | The agent said ready for this exact commit, and GitHub would merge it now. |
| REVIEW (teal) | The agent said ready, and the only thing missing is an approval you can give. |
| QUEUED (grey) | Would be green, but a PR it merges after hasn't merged yet. |
| WAITING / RECHECK (amber) | Said ready, but checks are running, new commits arrived since, or the branch is behind. |
| BROKEN (red) | Conflicts, a failing required check, or changes requested: the agent has work to do. |
| WORKING (blue) | The agent hasn't said ready. |
| UPSTREAM, DRAFT (grey) | You can't merge it, or it's a draft. |

- **Grouped by agent.** Each agent has a header: its name (its pane's title, which for Claude Code is the session's
  name), its Rex session and tab, and its counts. Click the header to go to the agent.
- **Merge order.** PRs linked with `chain` or `--after` sit together under a "MERGE IN ORDER" header with their position
  (2/5) and the next one to merge. Merging one out of order asks you to confirm.
- **Approve** (`p`) appears when a PR is blocked on a review and you are not its author. It approves the exact commit on
  the board (GitHub's `addPullRequestReview` with that commit's id), so a later push isn't covered.
- **Merge** (`m`) runs `gh pr merge <url> --<method> --match-head-commit <sha>`, so it merges only the commit on the
  board. The method is the agent's `--method`, otherwise your default for the repo, otherwise the first one the repo
  allows. When protection blocks the merge and you can bypass it as an admin, the button reads "Admin merge".
- Approve and Merge both take two clicks: click again within 5 s, or press `y`.
- **Update** (`u`) appears when the branch is behind its base and runs `gh pr update-branch`.
- **Agent** (`a`) shows the agent's pane and puts the PR's link on its input line (pasted, no Enter), so you can ask
  about it. The link isn't typed when the agent is waiting on a question, where its digits could answer it. Switching
  tabs goes through the Rex app showing the deck and needs Remote Control turned on in that app.
- **Open** (`o`) opens the PR in the browser. **✕** (`x`) takes it off the deck.
- **Merged and closed PRs leave the board** as soon as GitHub reports them, with a short notice. A PR in a merge-order
  set is hidden at once but kept until the whole set is done, so the set's count and numbering stay right.

GitHub is checked every 10 s while something is settling and every 30 s otherwise; a new registration appears within a
second. The tab reports to Rex through the Program Status Protocol (OSC 7501): it is `blocked` with "N ready to merge,
N to approve" whenever something needs you, so Rex flags the tab and the session.

The deck runs from a shell in its tab, so `q` leaves the tab where it is. `prdeck pane` starts it again there, and
`prdeck pane --restart` restarts it after an update.

`PRDECK_DRY_RUN=1 prdeck ui` writes approvals and merges to `state/dry-run.log` instead of sending them.

## Files

| Path | What it is |
|---|---|
| `prdeck` | The command agents call (Python standard library only). |
| `deck_ui.py` | The board (Textual, run with `uv run --script`, so nothing to install). |
| `prdeck_core.py` | The registry, the GitHub query, and the rules for the colours. |
| `install.sh`, `agent-instructions.md` | Setup. |
| `state/` | Not in git. One JSON file per PR in `state/prs/`; merged and closed PRs move to `state/archive/` (`prdeck ls --all` lists them). `PRDECK_HOME` moves it. |

## Licence

MIT, see [LICENSE](LICENSE).
