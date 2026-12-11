# Pull requests go to the PR deck

The user approves and merges agents' PRs from the PR deck, a tab in Rex. Use `prdeck`, which is on PATH:

- **Register every PR you open:** `prdeck add <pr-url> -m "<one line: what it does>"`. A hook registers PRs opened
  with `gh pr create` on its own; running `add` again is harmless and adds your note.
- **Mark it ready when it is:** `prdeck ready <pr-url> -m "<one line: why it is ready>"`. Ready means checks are
  green, review comments are handled, and you have verified the change. That turns it green (or REVIEW, when it still
  needs the user's approval), and the user approves and merges it from the deck. Don't merge it yourself unless the
  user told you to.
- **Record the merge order** when PRs must land in sequence: `prdeck chain <first> <second> <third> ...` (add
  `--name "<what the set is>"`), or `--after <pr>` on `add` / `ready`. The deck groups them, numbers them, and keeps
  each one QUEUED until the one before it has merged. A note isn't enough: the deck can't read it.
- **New commits undo ready.** After pushing more commits, run `prdeck ready` again; until then the deck shows it amber.
  If it stops being ready, run `prdeck working <pr-url> -m "<why>"`.
- **Check whether it was merged** with `prdeck status <pr-url>` (`--json` for scripts).
