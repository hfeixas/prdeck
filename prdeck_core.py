"""Shared code for prdeck: the PR registry on disk, GitHub status, and the rules
that decide whether a PR is green.

The registry is one JSON file per PR under state/prs next to this file, so agents in
different panes never write the same file at the same time. Writes go to a temp
file and are renamed into place, under a per-PR lock.
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import fcntl
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
from pathlib import Path

# The registry lives next to the code (state/, ignored by git). PRDECK_HOME moves it.
STATE = (
    Path(os.environ["PRDECK_HOME"]).expanduser()
    if os.environ.get("PRDECK_HOME")
    else Path(__file__).resolve().parent / "state"
)
PRS = STATE / "prs"
ARCHIVE = STATE / "archive"
LOCKS = STATE / "locks"
UI_FILE = STATE / "ui.json"

URL_RE = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/(\d+)")
SHORT_RE = re.compile(r"^([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)#(\d+)$")

MAX_EVENTS = 30


def now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


def parse_iso(s: str | None) -> _dt.datetime | None:
    if not s:
        return None
    try:
        return _dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def ago(s: str | None) -> str:
    t = parse_iso(s)
    if not t:
        return ""
    secs = int((_dt.datetime.now(_dt.timezone.utc) - t).total_seconds())
    if secs < 60:
        return f"{max(secs, 0)}s"
    if secs < 3600:
        return f"{secs // 60}m"
    if secs < 86400:
        return f"{secs // 3600}h"
    return f"{secs // 86400}d"


def ensure_dirs() -> None:
    for d in (PRS, ARCHIVE, LOCKS):
        d.mkdir(parents=True, exist_ok=True)


def pr_key(repo: str, number: int) -> str:
    owner, name = repo.split("/", 1)
    return f"{owner}__{name}__{number}"


def canonical_url(repo: str, number: int) -> str:
    return f"https://github.com/{repo}/pull/{number}"


def parse_ref(ref: str) -> tuple[str, int] | None:
    """A full PR URL or owner/repo#N, without asking GitHub."""
    m = URL_RE.search(ref)
    if m:
        return f"{m.group(1)}/{m.group(2)}", int(m.group(3))
    m = SHORT_RE.match(ref.strip())
    if m:
        return f"{m.group(1)}/{m.group(2)}", int(m.group(3))
    return None


def dep_ref(ref: str, default_repo: str | None = None) -> str:
    """Normalise a merge-order reference to "owner/repo#N".

    Takes a URL, owner/repo#N, repo#N (same owner), or #N / N (same repo)."""
    ref = ref.strip()
    parsed = parse_ref(ref)
    if parsed:
        return f"{parsed[0]}#{parsed[1]}"
    m = re.match(r"^#?(\d+)$", ref)
    if m and default_repo:
        return f"{default_repo}#{int(m.group(1))}"
    m = re.match(r"^([A-Za-z0-9_.-]+)#(\d+)$", ref)
    if m and default_repo:
        return f"{default_repo.split('/')[0]}/{m.group(1)}#{int(m.group(2))}"
    raise ValueError(f"can't read {ref!r} as a PR (use a URL or owner/repo#N)")


def ref_key(ref: str) -> str:
    repo, number = ref.rsplit("#", 1)
    return pr_key(repo, int(number))


def short_ref(ref: str) -> str:
    """owner/repo#N -> "repo #N" for display."""
    repo, number = ref.rsplit("#", 1)
    return f"{repo.split('/')[-1]} #{number}"


# --- registry ----------------------------------------------------------------


@contextlib.contextmanager
def locked(key: str):
    ensure_dirs()
    with open(LOCKS / f"{key}.lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".json")
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def read_record(key: str) -> dict | None:
    try:
        return json.loads((PRS / f"{key}.json").read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def load_all() -> dict[str, dict]:
    ensure_dirs()
    out = {}
    for p in sorted(PRS.glob("*.json")):
        try:
            out[p.stem] = json.loads(p.read_text())
        except (json.JSONDecodeError, OSError):
            continue
    return out


def registry_signature() -> tuple:
    """Cheap fingerprint of the registry, to notice changes once a second."""
    ensure_dirs()
    sig = []
    for p in PRS.glob("*.json"):
        try:
            st = p.stat()
        except FileNotFoundError:
            continue
        sig.append((p.name, st.st_mtime_ns, st.st_size))
    return tuple(sorted(sig))


def update_record(repo: str, number: int, mutate, create: bool = True) -> dict | None:
    """Read-modify-write one PR record under its lock. mutate(rec) edits in place."""
    key = pr_key(repo, number)
    with locked(key):
        path = PRS / f"{key}.json"
        rec = None
        try:
            rec = json.loads(path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            # A PR archived earlier comes back with its history.
            arch = ARCHIVE / f"{key}.json"
            if arch.exists():
                try:
                    rec = json.loads(arch.read_text())
                    arch.unlink()
                except (json.JSONDecodeError, OSError):
                    rec = None
        if rec is None:
            if not create:
                return None
            rec = {
                "url": canonical_url(repo, number),
                "repo": repo,
                "number": number,
                "title": None,
                "ready": False,
                "ready_head": None,
                "ready_at": None,
                "note": None,
                "merge_method": None,
                "agent": {},
                "registered_at": now_iso(),
                "events": [],
            }
        mutate(rec)
        rec["updated_at"] = now_iso()
        rec["events"] = rec.get("events", [])[-MAX_EVENTS:]
        _write_json(path, rec)
        return rec


def add_event(rec: dict, what: str, note: str | None = None, by: str = "agent") -> None:
    ev = {"at": now_iso(), "what": what, "by": by}
    if note:
        ev["note"] = note
    rec.setdefault("events", []).append(ev)


def archive(key: str) -> bool:
    with locked(key):
        src = PRS / f"{key}.json"
        if not src.exists():
            return False
        ARCHIVE.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(ARCHIVE / f"{key}.json"))
        return True


# --- who registered it -------------------------------------------------------


def _run(cmd: list[str], timeout: float = 10, cwd: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=cwd)


def clean_title(title: str | None) -> str | None:
    """A pane title without the spinner or status glyphs agents put in front of it."""
    if not title:
        return None
    t = re.sub(r"^[^\w(\[]+", "", title, flags=re.UNICODE).strip()
    t = re.sub(r"\s+", " ", t)
    return t or None


def rex_json(args: list[str], timeout: float = 5) -> dict | None:
    """Run a rex command that prints JSON; None if it fails."""
    try:
        r = _run(["rex", *args], timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout)
    except json.JSONDecodeError:
        return None


def resolve_pane(block: str) -> dict:
    """Where an agent's Rex pane is now: its session, tab and title. {"alive": False} if it is gone."""
    sess = rex_json(["session", "inspect", block, "--json"])
    if not sess:
        return {"alive": False}
    sid = sess.get("session_id")
    info = {
        "alive": True,
        "session_id": sid,
        "session_label": sess.get("name") or sess.get("label"),
    }
    b = rex_json(["block", "inspect", "-s", sid, block, "--json"])
    window = ((b or {}).get("block") or {}).get("window_id")
    if not window:
        return {"alive": False}
    info["window_id"] = window
    windows = [w.get("window_id") for w in sess.get("windows") or []]
    if window in windows:
        info["tab"] = windows.index(window) + 1
    t = rex_json(["block", "call", "-s", sid, "-b", block, "title"])
    info["title"] = clean_title((t or {}).get("title"))
    return info


def agent_info(cwd: str | None = None, claude_session: str | None = None) -> dict:
    cwd = cwd or os.getcwd()
    info = {
        "cwd": cwd,
        "dir": Path(cwd).name,
        "host": socket.gethostname().split(".")[0],
    }
    block = os.environ.get("REX_BLOCK")
    if block:
        info["rex_block"] = block
        pane = resolve_pane(block)
        if pane.get("alive"):
            info["rex_session"] = pane.get("session_id")
            info["rex_session_label"] = pane.get("session_label")
            if pane.get("title"):
                info["title"] = pane["title"]
    if claude_session:
        info["claude_session"] = claude_session
    return info


# --- GitHub ------------------------------------------------------------------

_PR_FIELDS = """
  id number title url state isDraft merged mergedAt closedAt mergeable mergeStateStatus
  reviewDecision headRefName headRefOid baseRefName additions deletions updatedAt
  viewerCanMergeAsAdmin
  author { login }
  autoMergeRequest { enabledAt }
  latestReviews(first: 30) { nodes { author { login } state commit { oid } } }
  commits(last: 1) { nodes { commit { oid statusCheckRollup { state
    contexts(first: 100) { totalCount nodes {
      __typename
      ... on CheckRun { name status conclusion isRequired(pullRequestNumber: %d) }
      ... on StatusContext { context state isRequired(pullRequestNumber: %d) }
    } } } } } }
"""

_REPO_FIELDS = (
    "nameWithOwner viewerPermission squashMergeAllowed mergeCommitAllowed "
    "rebaseMergeAllowed viewerDefaultMergeMethod"
)


def fetch_github(records: dict[str, dict]) -> tuple[dict[str, dict], str | None]:
    """One GraphQL call per 20 PRs. Returns ({key: {"repo":…, "pr":…} | {"error":…}}, error)."""
    out: dict[str, dict] = {}
    keys = list(records)
    err = None
    for i in range(0, len(keys), 20):
        chunk = keys[i : i + 20]
        parts = []
        for j, key in enumerate(chunk):
            rec = records[key]
            owner, name = rec["repo"].split("/", 1)
            n = int(rec["number"])
            parts.append(
                f'p{j}: repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) '
                f"{{ {_REPO_FIELDS} pullRequest(number: {n}) {{ {_PR_FIELDS % (n, n)} }} }}"
            )
        query = "query { viewer { login }\n" + "\n".join(parts) + " }"
        try:
            r = _run(
                [
                    "gh", "api", "graphql",
                    "-H", "Accept: application/vnd.github.merge-info-preview+json",
                    "-f", f"query={query}",
                ],
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as e:
            err = f"gh failed: {e}"
            continue
        try:
            body = json.loads(r.stdout) if r.stdout.strip() else {}
        except json.JSONDecodeError:
            body = {}
        data = body.get("data") or {}
        viewer = (data.get("viewer") or {}).get("login")
        per_alias_errors = {}
        for e in body.get("errors") or []:
            path = e.get("path") or []
            if path:
                per_alias_errors[path[0]] = e.get("message", "error")
        if not data and r.returncode != 0:
            err = (r.stderr or r.stdout or "gh api graphql failed").strip().splitlines()[-1]
        for j, key in enumerate(chunk):
            node = data.get(f"p{j}")
            if node and node.get("pullRequest"):
                pr = node.pop("pullRequest")
                out[key] = {"repo": node, "pr": pr, "viewer": viewer}
            else:
                out[key] = {"error": per_alias_errors.get(f"p{j}", "not found")}
    return out, err


def gh_pr_view(ref: str | None, cwd: str | None = None) -> dict:
    """Resolve a PR (URL, owner/repo#N, number, or the current branch) through gh."""
    cmd = ["gh", "pr", "view"]
    parsed = parse_ref(ref) if ref else None
    if parsed:
        cmd += [str(parsed[1]), "-R", parsed[0]]
    elif ref:
        cmd.append(ref)
    cmd += ["--json", "url,number,title,headRefOid,state"]
    r = _run(cmd, timeout=30, cwd=cwd)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip() or "gh pr view failed")
    return json.loads(r.stdout)


def merge_methods(repo: dict) -> list[str]:
    allowed = []
    if repo.get("squashMergeAllowed"):
        allowed.append("squash")
    if repo.get("mergeCommitAllowed"):
        allowed.append("merge")
    if repo.get("rebaseMergeAllowed"):
        allowed.append("rebase")
    return allowed


def pick_method(rec: dict, repo: dict) -> str | None:
    allowed = merge_methods(repo)
    want = rec.get("merge_method")
    if want in allowed:
        return want
    default = (repo.get("viewerDefaultMergeMethod") or "").lower()
    if default in allowed:
        return default
    return allowed[0] if allowed else None


# --- the rules ---------------------------------------------------------------

OK_CONCLUSIONS = {"SUCCESS", "NEUTRAL", "SKIPPED"}
BAD_CONCLUSIONS = {"FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE"}


def summarize_checks(pr: dict) -> dict:
    nodes = []
    try:
        commit = pr["commits"]["nodes"][0]["commit"]
        roll = commit.get("statusCheckRollup") or {}
        nodes = (roll.get("contexts") or {}).get("nodes") or []
    except (KeyError, IndexError, TypeError):
        pass
    passed, pending, failed_req, failed_opt = [], [], [], []
    for n in nodes:
        if n.get("__typename") == "CheckRun":
            name = n.get("name") or "check"
            if n.get("status") != "COMPLETED":
                pending.append(name)
            elif n.get("conclusion") in OK_CONCLUSIONS:
                passed.append(name)
            elif n.get("conclusion") in BAD_CONCLUSIONS:
                (failed_req if n.get("isRequired") else failed_opt).append(name)
            else:
                passed.append(name)
        else:
            name = n.get("context") or "status"
            st = n.get("state")
            if st in ("PENDING", "EXPECTED"):
                pending.append(name)
            elif st == "SUCCESS":
                passed.append(name)
            else:
                (failed_req if n.get("isRequired") else failed_opt).append(name)
    total = len(nodes)
    if not total:
        text = "no checks"
    elif failed_req or failed_opt:
        text = f"✗ {len(failed_req) + len(failed_opt)}/{total} failing"
    elif pending:
        text = f"◌ {len(pending)}/{total} running"
    else:
        text = f"✓ {total} check{'s' if total != 1 else ''}"
    return {
        "total": total,
        "passed": passed,
        "pending": pending,
        "failed_required": failed_req,
        "failed_optional": failed_opt,
        "text": text,
    }


LEVEL_ORDER = {"green": 0, "review": 1, "queued": 2, "amber": 3, "red": 4, "working": 5, "unknown": 6, "draft": 7, "watch": 8, "merged": 9, "closed": 10}


def merge_order(records: dict[str, dict]) -> tuple[dict[str, dict], dict[str, dict]]:
    """Group PRs linked by "after" into sets, each in merge order.

    Returns ({key: {"set", "pos", "size"}}, {set_id: {"members", "name", "cycle"}})."""
    keys = set(records)
    parent = {k: k for k in keys}

    def find(k):
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    deps: dict[str, list[str]] = {}
    for k, rec in records.items():
        ds = []
        for ref in rec.get("after") or []:
            try:
                ds.append(ref_key(ref))
            except (ValueError, IndexError):
                continue
        deps[k] = ds
        for d in ds:
            if d in keys:
                parent[find(k)] = find(d)

    comps: dict[str, list[str]] = {}
    for k in keys:
        comps.setdefault(find(k), []).append(k)

    def tiebreak(k):
        return (records[k].get("registered_at") or "", k)

    info: dict[str, dict] = {}
    sets: dict[str, dict] = {}
    for members in comps.values():
        if len(members) < 2:
            continue
        indeg = {m: 0 for m in members}
        children: dict[str, list[str]] = {m: [] for m in members}
        for m in members:
            for d in deps[m]:
                if d in indeg:
                    indeg[m] += 1
                    children[d].append(m)
        ready = sorted((m for m in members if indeg[m] == 0), key=tiebreak)
        out: list[str] = []
        while ready:
            m = ready.pop(0)
            out.append(m)
            for c in children[m]:
                indeg[c] -= 1
                if indeg[c] == 0:
                    ready.append(c)
            ready.sort(key=tiebreak)
        cycle = len(out) < len(members)
        if cycle:
            out += sorted((m for m in members if m not in out), key=tiebreak)
        sid = "set-" + min(members)
        name = next((records[m].get("set_name") for m in out if records[m].get("set_name")), None)
        sets[sid] = {"members": out, "name": name, "cycle": cycle}
        for i, m in enumerate(out):
            info[m] = {"set": sid, "pos": i + 1, "size": len(out)}
    return info, sets


def pending_after(rec: dict, gh_all: dict[str, dict]) -> list[dict]:
    """The PRs this one must merge after that have not merged yet."""
    out = []
    for ref in rec.get("after") or []:
        try:
            k = ref_key(ref)
        except (ValueError, IndexError):
            continue
        pr = (gh_all.get(k) or {}).get("pr") or {}
        if pr.get("merged"):
            continue
        state = "closed" if pr.get("state") == "CLOSED" else ("open" if pr else "unknown")
        out.append({"ref": ref, "key": k, "short": short_ref(ref), "state": state})
    return out


def assess(rec: dict, gh: dict | None, pending: list[dict] | None = None) -> dict:
    """Decide the row's colour, label, reason, and what the merge button may do.

    green  = the agent said ready for this exact commit, and GitHub would merge it now.
    review = the agent said ready, and the only thing missing is an approval you can give.
    amber  = the agent said ready, but something is still settling (checks running,
             new commits since, branch behind, protection waiting on a review).
    red    = something needs the agent (conflicts, failing required checks, changes requested).
    working = the agent has not said ready yet.
    """
    a = {
        "level": "unknown",
        "label": "…",
        "reasons": [],
        "checks": None,
        "merge": None,  # None | "normal" | "admin"
        "approve": False,  # True when the viewer can give the approval it is waiting for
        "after_pending": pending or [],  # PRs that must merge first and haven't
        "node_id": None,
        "merge_block": "waiting for GitHub",
        "can_update_branch": False,
        "method": None,
        "head": None,
    }
    if not gh:
        return a
    if "error" in gh:
        a.update(level="unknown", label="ERROR", reasons=[gh["error"]], merge_block=gh["error"])
        return a
    pr, repo = gh["pr"], gh["repo"]
    a["head"] = pr.get("headRefOid")
    a["node_id"] = pr.get("id")
    a["method"] = pick_method(rec, repo)
    checks = summarize_checks(pr)
    a["checks"] = checks

    if pr.get("merged"):
        a.update(level="merged", label="MERGED", merge_block="already merged")
        return a
    if pr.get("state") == "CLOSED":
        a.update(level="closed", label="CLOSED", merge_block="closed")
        return a

    perm = repo.get("viewerPermission")
    can_write = perm in ("WRITE", "MAINTAIN", "ADMIN")
    mss = pr.get("mergeStateStatus")
    mergeable = pr.get("mergeable")

    viewer = gh.get("viewer")
    author = (pr.get("author") or {}).get("login")
    reviews = ((pr.get("latestReviews") or {}).get("nodes")) or []
    head = pr.get("headRefOid")
    approved_now = [r for r in reviews if r.get("state") == "APPROVED" and (r.get("commit") or {}).get("oid") == head]
    i_approved = any((r.get("author") or {}).get("login") == viewer for r in approved_now)
    # Rulesets leave reviewDecision empty, so a BLOCKED PR with no approval on its head is taken
    # to be waiting for one.
    needs_review = pr.get("reviewDecision") == "REVIEW_REQUIRED" or (
        mss == "BLOCKED" and pr.get("reviewDecision") is None and not approved_now
    )
    a["approve"] = bool(
        needs_review and can_write and viewer and viewer != author and not i_approved
        and not pr.get("isDraft") and pr.get("state") == "OPEN"
    )

    problems, waiting = [], []
    conflicts = mergeable == "CONFLICTING" or mss == "DIRTY"
    if conflicts:
        problems.append("merge conflicts")
    if checks["failed_required"]:
        problems.append("failing: " + ", ".join(checks["failed_required"][:3]))
    if pr.get("reviewDecision") == "CHANGES_REQUESTED":
        problems.append("changes requested")
    if checks["pending"]:
        waiting.append(f"{len(checks['pending'])} check(s) running")
    if mergeable == "UNKNOWN" or mss == "UNKNOWN":
        waiting.append("GitHub is computing mergeability")
    if mss == "BEHIND":
        waiting.append("branch is behind base")
        a["can_update_branch"] = can_write
    review_wait = None
    if needs_review and not problems:
        review_wait = "needs your approval" if a["approve"] else "needs an approving review"
        waiting.append(review_wait)
    elif mss == "BLOCKED" and not problems and not checks["pending"]:
        waiting.append("blocked by branch protection")
    notes = []
    if checks["failed_optional"]:
        notes.append("optional failing: " + ", ".join(checks["failed_optional"][:3]))
    if pr.get("autoMergeRequest"):
        notes.append("auto-merge on")

    # What the merge button may do.
    if not can_write:
        a["merge_block"] = "no write access (upstream PR)"
    elif pr.get("isDraft"):
        a["merge_block"] = "draft"
    elif conflicts:
        a["merge_block"] = "merge conflicts"
    elif not a["method"]:
        a["merge_block"] = "no merge method allowed on this repo"
    elif mergeable == "MERGEABLE" and mss in ("CLEAN", "HAS_HOOKS", "UNSTABLE"):
        a["merge"], a["merge_block"] = "normal", None
    elif mergeable == "MERGEABLE" and mss in ("BLOCKED", "BEHIND") and pr.get("viewerCanMergeAsAdmin"):
        a["merge"], a["merge_block"] = "admin", None
    elif checks["pending"]:
        a["merge_block"] = "checks still running"
    else:
        a["merge_block"] = (waiting or problems or [f"GitHub says {mss or 'unknown'}"])[0]

    stale = bool(rec.get("ready") and rec.get("ready_head") and pr.get("headRefOid") != rec.get("ready_head"))

    if not can_write and not pr.get("isDraft"):
        level, label = "watch", "UPSTREAM"
        reasons = (problems + waiting) or ["waiting on the maintainers"]
    elif pr.get("isDraft"):
        level, label, reasons = "draft", "DRAFT", ["draft PR"]
    elif not rec.get("ready"):
        level = "red" if problems else "working"
        label = "WORKING"
        reasons = problems + waiting
    elif stale:
        level, label = "amber", "RECHECK"
        reasons = ["new commits since the agent said ready"] + problems + waiting
    elif problems:
        level, label, reasons = "red", "BROKEN", problems + waiting
    elif waiting == [review_wait] and a["approve"]:
        level, label, reasons = "review", "REVIEW", waiting
    elif waiting or a["merge"] != "normal":
        level, label = "amber", "WAITING"
        reasons = waiting or [a["merge_block"] or "not mergeable yet"]
    else:
        level, label, reasons = "green", "READY", []
    if pending:
        names = ", ".join(p["short"] + (" (closed without merging)" if p["state"] == "closed" else "") for p in pending)
        order_msg = f"merge after {names}"
        if level == "green":
            level, label, reasons = "queued", "QUEUED", [order_msg]
        else:
            reasons = reasons + [order_msg]
    a.update(level=level, label=label, reasons=reasons + notes)
    return a


def ui_running() -> dict | None:
    """The deck's pid and Rex block, if a deck is running."""
    try:
        info = json.loads(UI_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return None
    pid = info.get("pid")
    try:
        os.kill(int(pid), 0)
    except (TypeError, ValueError, ProcessLookupError, PermissionError):
        return None
    return info
