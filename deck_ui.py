#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["textual>=8.0,<9"]
# ///
"""The PR deck: a live board of PRs that agents registered, with click to merge."""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from rich.text import Text  # noqa: E402
from textual import on, work  # noqa: E402
from textual.app import App, ComposeResult  # noqa: E402
from textual.binding import Binding  # noqa: E402
from textual.containers import Horizontal, Vertical, VerticalScroll  # noqa: E402
from textual.css.query import NoMatches  # noqa: E402
from textual.widgets import Button, Footer, Static  # noqa: E402

import prdeck_core as core  # noqa: E402

DRY_RUN = os.environ.get("PRDECK_DRY_RUN") == "1"
CONFIRM_SECONDS = 5.0
DONE = ("merged", "closed")  # these leave the board as soon as GitHub says so
FAST_POLL, SLOW_POLL = 10.0, 30.0

LEVELS = ("green", "review", "queued", "amber", "red", "working", "unknown", "draft", "watch", "merged", "closed")
LEVEL_STYLE = {
    "green": "bold #3fb950",
    "review": "bold #39c5cf",
    "queued": "bold #9da7b3",
    "amber": "bold #d29922",
    "red": "bold #f85149",
    "working": "#58a6ff",
    "unknown": "#8b949e",
    "draft": "#8b949e",
    "watch": "#8b949e",
    "merged": "#a371f7",
    "closed": "#8b949e",
}


def widget_id(key: str) -> str:
    return "row-" + re.sub(r"[^A-Za-z0-9_-]", "-", key)


def run(cmd: list[str], timeout: float = 60) -> subprocess.CompletedProcess:
    env = {**os.environ, "GH_PROMPT_DISABLED": "1", "NO_COLOR": "1"}
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL, env=env)


def last_line(r: subprocess.CompletedProcess) -> str:
    text = (r.stderr or r.stdout or "").strip()
    return text.splitlines()[-1] if text else f"exit {r.returncode}"


class PRRow(Vertical):
    can_focus = True

    def __init__(self, key: str) -> None:
        super().__init__(id=widget_id(key))
        self.key = key
        self.rec: dict = {}
        self.gh: dict | None = None
        self.a: dict = core.assess({}, None)
        self.confirm_until = 0.0
        self.confirm_action: str | None = None  # "merge" | "approve"
        self.busy: str | None = None
        self.last_error: str | None = None
        self.built = False  # set once compose has run and the children exist
        self.removing = False  # set when it leaves the board
        self.order: dict | None = None  # {"set", "pos", "size"} when it is part of a merge order

    def compose(self) -> ComposeResult:
        with Horizontal(classes="line1"):
            yield Static("", classes="pill")
            yield Static("", classes="title")
            for label, cls, tip in (
                ("Merge", "merge", "merge this PR (click twice to confirm)  [m]"),
                ("Approve", "approve", "approve this commit on GitHub (click twice to confirm)  [p]"),
                ("Update", "update", "bring the branch up to date with its base  [u]"),
                ("Open", "open", "open the PR in the browser  [o]"),
                ("Agent", "agent", "go to the agent's pane in Rex  [a]"),
                ("✕", "dismiss", "take it off the deck  [x]"),
            ):
                b = Button(label, classes=cls, compact=True, tooltip=tip)
                b.can_focus = False
                b.display = cls not in ("approve", "update")  # shown once GitHub says so
                yield b
        yield Static("", classes="meta")
        yield Static("", classes="note")

    def on_mount(self) -> None:
        self.built = True
        self.refresh_view()

    @property
    def confirming(self) -> bool:
        return time.monotonic() < self.confirm_until

    def confirming_for(self, action: str) -> bool:
        return self.confirming and self.confirm_action == action

    def set_data(self, rec: dict, gh: dict | None, pending: list | None = None, order: dict | None = None) -> None:
        self.rec = rec
        if gh is not None:
            self.gh = gh
        self.order = order
        self.a = core.assess(rec, self.gh, pending)

    def refresh_view(self) -> None:
        if not self.built or self.removing or not self.is_mounted:
            return
        try:
            self._refresh_view()
        except NoMatches:  # being built or taken down; the next refresh catches up
            pass

    def _refresh_view(self) -> None:
        rec, a = self.rec, self.a
        for lvl in LEVELS:
            self.set_class(a["level"] == lvl, f"lvl-{lvl}")

        pill = self.query_one(".pill", Static)
        label = a["label"]
        if self.busy:
            label = self.busy.upper()
        pill.update(label)
        for lvl in LEVELS:
            pill.set_class(a["level"] == lvl, f"lvl-{lvl}")

        pr = (self.gh or {}).get("pr") or {}
        self.set_class(self.order is not None, "in-set")
        title = Text()
        if self.order:
            title.append(f"{self.order['pos']}/{self.order['size']}  ", style="bold #d2a8ff")
        title.append(f"{rec.get('repo', '?').split('/')[-1]}", style="bold")
        title.append(f" #{rec.get('number')}  ", style="bold")
        title.append(pr.get("title") or rec.get("title") or "")
        self.query_one(".title", Static).update(title)

        # Merge button
        mb = self.query_one(".merge", Button)
        if self.busy == "merging":
            mb.label, mb.disabled, mb.variant = "Merging…", True, "default"
        elif a["merge"] is None:
            mb.label, mb.disabled, mb.variant = "Merge", True, "default"
            mb.tooltip = f"can't merge: {a['merge_block']}"
        else:
            admin = a["merge"] == "admin"
            mb.disabled = False
            mb.tooltip = f"{a['method']} merge" + (" as admin (bypasses branch protection)" if admin else "")
            if self.confirming_for("merge"):
                mb.label = "Confirm admin merge" if admin else "Confirm merge"
                mb.variant = "error"
            else:
                mb.label = "Admin merge" if admin else "Merge"
                mb.variant = "success" if a["level"] == "green" else ("warning" if admin else "default")
        ab = self.query_one(".approve", Button)
        ab.display = bool(a["approve"]) or self.busy == "approving"
        if self.busy == "approving":
            ab.label, ab.disabled, ab.variant = "Approving…", True, "default"
        else:
            ab.disabled = self.busy is not None
            if self.confirming_for("approve"):
                ab.label, ab.variant = "Confirm approve", "warning"
            else:
                ab.label = "Approve"
                ab.variant = "success" if a["level"] == "review" else "default"
            ab.tooltip = f"approve commit {(a.get('head') or '')[:7]} as {(self.gh or {}).get('viewer') or 'you'}"
        ub = self.query_one(".update", Button)
        ub.display = bool(a["can_update_branch"])
        ub.disabled = self.busy is not None
        agb = self.query_one(".agent", Button)
        pane = self.pane()
        agb.display = bool((rec.get("agent") or {}).get("rex_block")) and (pane is None or pane.get("alive"))
        title, where = self.agent_label()
        agb.tooltip = f"go to {title or 'the agent'}" + (f" ({where})" if where else "") + "  [a]"

        # Second line: why, checks, review, size, branches, who, age.
        meta = Text()
        style = LEVEL_STYLE.get(a["level"], "")
        if a["reasons"]:
            meta.append("; ".join(a["reasons"]), style=style)
            meta.append("  ·  ", style="dim")
        checks = a.get("checks")
        if checks:
            cstyle = "#f85149" if checks["failed_required"] or checks["failed_optional"] else (
                "#d29922" if checks["pending"] else "#3fb950")
            meta.append(checks["text"], style=cstyle if checks["total"] else "dim")
            meta.append("  ·  ", style="dim")
        review = pr.get("reviewDecision")
        if review:
            meta.append({"APPROVED": "approved", "CHANGES_REQUESTED": "changes requested",
                         "REVIEW_REQUIRED": "review required"}.get(review, review.lower()))
            meta.append("  ·  ", style="dim")
        if pr:
            meta.append(f"+{pr.get('additions', 0)}", style="#3fb950")
            meta.append(f" −{pr.get('deletions', 0)}", style="#f85149")
            meta.append(f"  {rec.get('repo', '').split('/')[0]}  {pr.get('headRefName', '')} → {pr.get('baseRefName', '')}", style="dim")
            if a.get("method") and a["merge"]:
                meta.append(f" ({a['method']})", style="dim")
        when = f"ready {core.ago(rec.get('ready_at'))} ago" if rec.get("ready") else f"added {core.ago(rec.get('registered_at'))} ago"
        meta.append(f"  ·  {when}", style="dim")
        self.query_one(".meta", Static).update(meta)

        note = Text()
        if rec.get("note"):
            note.append(f"“{rec['note']}”", style="italic")
        if self.last_error:
            if note:
                note.append("   ")
            note.append(f"⚠ {self.last_error}", style="#f85149")
        nw = self.query_one(".note", Static)
        nw.update(note)
        nw.display = bool(note)

    def pane(self) -> dict | None:
        block = (self.rec.get("agent") or {}).get("rex_block")
        return self.app.panes.get(block) if block else None  # type: ignore[attr-defined]

    def agent_label(self) -> tuple[str | None, str | None]:
        """(the agent's name, where its pane is) for the row."""
        who = self.rec.get("agent") or {}
        pane = self.pane()
        title = (pane or {}).get("title") or who.get("title") or who.get("dir")
        if pane and pane.get("alive"):
            where = pane.get("session_label") or ""
            if pane.get("tab"):
                where += f", tab {pane['tab']}"
        elif pane is not None:
            where = "pane closed"
        else:
            where = who.get("rex_session_label")
        return title, where

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self.focus()
        b = event.button
        app: Deck = self.app  # type: ignore[assignment]
        if b.has_class("merge"):
            app.request_merge(self)
        elif b.has_class("approve"):
            app.request_approve(self)
        elif b.has_class("update"):
            app.request_update(self)
        elif b.has_class("open"):
            app.open_pr(self)
        elif b.has_class("agent"):
            app.jump_to_agent(self)
        elif b.has_class("dismiss"):
            app.dismiss_row(self)


def agent_key(rec: dict) -> str:
    a = rec.get("agent") or {}
    return a.get("rex_block") or a.get("claude_session") or a.get("cwd") or "unknown"


class AgentHeader(Static):
    """The line above one agent's PRs. Click it to go to the agent."""

    def __init__(self, key: str) -> None:
        super().__init__("", id="agent-" + re.sub(r"[^A-Za-z0-9_-]", "-", key)[-60:], classes="agent-header")
        self.key = key
        self.block: str | None = None

    def show(self, rows: list["PRRow"]) -> None:
        first = rows[0]
        self.block = (first.rec.get("agent") or {}).get("rex_block")
        title, where = first.agent_label()
        counts: dict[str, int] = {}
        for r in rows:
            counts[r.a["level"]] = counts.get(r.a["level"], 0) + 1
        t = Text()
        t.append("● ", style="#d2a8ff")
        t.append(title or "an agent", style="bold #d2a8ff")
        if where:
            t.append(f"  {where}", style="#d2a8ff")
        t.append(f"  ·  {len(rows)} PR{'s' if len(rows) != 1 else ''}", style="dim")
        for lvl, word in (("green", "ready"), ("review", "to approve"), ("queued", "queued"),
                          ("red", "need the agent"), ("working", "in progress")):
            if counts.get(lvl):
                t.append(f"  ·  {counts[lvl]} {word}", style=LEVEL_STYLE[lvl])
        self.update(t)
        self.tooltip = "go to this agent" if self.block else "registered outside Rex"

    def on_click(self) -> None:
        if self.block:
            self.app._jump_worker(self.block)  # type: ignore[attr-defined]


class SetHeader(Static):
    """The line above a group of PRs that merge in order."""

    def __init__(self, set_id: str) -> None:
        super().__init__("", id="hdr-" + re.sub(r"[^A-Za-z0-9_-]", "-", set_id), classes="set-header")
        self.set_id = set_id

    def show(self, info: dict, rows: list["PRRow"]) -> None:
        done = sum(1 for r in rows if r.a["level"] == "merged")
        name = info.get("name")
        if not name:
            heads = {((r.gh or {}).get("pr") or {}).get("headRefName") for r in rows} - {None}
            name = heads.pop() if len(heads) == 1 else f"{len(rows)} PRs"
        nxt = next((r for r in rows if r.a["level"] not in ("merged", "closed")), None)
        t = Text()
        t.append(" MERGE IN ORDER ", style="bold reverse #d2a8ff")
        t.append(f"  {name}", style="bold")
        t.append(f"  ·  {done} of {len(rows)} merged", style="dim")
        if nxt:
            t.append(f"  ·  next: {nxt.rec['repo'].split('/')[-1]} #{nxt.rec['number']}", style="#d2a8ff")
        if info.get("cycle"):
            t.append("  ·  the order has a loop", style="#f85149")
        self.update(t)


class Deck(App):
    TITLE = "PR Deck"
    CSS = """
    Screen { background: $background; }
    #top { height: 1; padding: 0 1; background: $panel; }
    #list { height: 1fr; padding: 1 1 0 1; }
    #empty { padding: 2 4; color: $text-muted; }
    PRRow { height: auto; padding: 0 1; margin: 0 0 1 0; background: $surface; border-left: outer $panel-lighten-2; }
    PRRow.lvl-green { background: #2ea043 12%; border-left: outer #2ea043; }
    PRRow.lvl-review { border-left: outer #1f9fb4; }
    PRRow.lvl-queued { border-left: outer #6e7681; }
    PRRow.lvl-amber { border-left: outer #d29922; }
    PRRow.lvl-red { border-left: outer #da3633; }
    PRRow.lvl-working { border-left: outer #388bfd; }
    PRRow.lvl-merged { border-left: outer #8957e5; opacity: 70%; }
    PRRow.lvl-closed, PRRow.lvl-draft, PRRow.lvl-watch, PRRow.lvl-unknown { opacity: 80%; }
    PRRow:focus { background: $boost; border-left: outer $accent; }
    PRRow.lvl-green:focus { background: #2ea043 22%; }
    .agent-header { height: 1; margin: 1 0 1 0; }
    .agent-header:hover { background: $boost; }
    .set-header { height: 1; margin: 0 0 1 2; }
    PRRow { margin-left: 2; }
    PRRow.in-set { margin-left: 4; }
    .line1 { height: 1; }
    .pill { width: 10; text-style: bold; text-align: center; margin-right: 1; background: $panel-lighten-1; }
    .pill.lvl-green { background: #2ea043; color: #ffffff; }
    .pill.lvl-review { background: #1b7c83; color: #ffffff; }
    .pill.lvl-queued { background: #484f58; color: #ffffff; }
    .pill.lvl-amber { background: #9e6a03; color: #ffffff; }
    .pill.lvl-red { background: #da3633; color: #ffffff; }
    .pill.lvl-working { background: #1f6feb; color: #ffffff; }
    .pill.lvl-merged { background: #8957e5; color: #ffffff; }
    .title { width: 1fr; height: 1; overflow: hidden; }
    .line1 Button { margin-left: 1; min-width: 7; }
    .line1 Button.dismiss { min-width: 3; }
    .meta { height: auto; padding-left: 11; }
    .note { height: auto; padding-left: 11; }
    """
    BINDINGS = [
        Binding("m", "merge", "Merge"),
        Binding("p", "approve", "Approve"),
        Binding("y", "confirm", "Confirm", show=False),
        Binding("o", "open", "Open"),
        Binding("a", "agent", "Agent"),
        Binding("u", "update_branch", "Update branch"),
        Binding("x", "dismiss", "Remove"),
        Binding("r", "refresh", "Refresh"),
        Binding("down,j", "next_row", "Next", show=False, priority=True),
        Binding("up,k", "prev_row", "Prev", show=False, priority=True),
        Binding("q", "quit", "Quit"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.records: dict[str, dict] = {}
        self.gh: dict[str, dict] = {}
        self.sig: tuple | None = None
        self.gh_error: str | None = None
        self.gh_at: float | None = None
        self.next_gh = 0.0
        self.fetching = False
        self.first_fetch_done = False
        self.prev_level: dict[str, str] = {}
        self.last_status = None
        self.my_session: str | None = None
        self.panes: dict[str, dict] = {}
        self.next_panes = 0.0

    def compose(self) -> ComposeResult:
        yield Static("", id="top")
        with VerticalScroll(id="list"):
            yield Static(
                "No open PRs on the deck.\n\n"
                "Agents register a PR with  prdeck add <url>  and turn it green with  prdeck ready <url>.\n"
                "PRs opened with  gh pr create  in Claude Code are added automatically.",
                id="empty",
            )
        yield Footer()

    # --- lifecycle -------------------------------------------------------------

    def on_mount(self) -> None:
        core.ensure_dirs()
        block = os.environ.get("REX_BLOCK")
        core.UI_FILE.write_text(json.dumps({"pid": os.getpid(), "rex_block": block, "started_at": core.now_iso()}))
        if block:
            try:
                r = run(["rex", "session", "inspect", block, "--json"], timeout=5)
                self.my_session = json.loads(r.stdout).get("session_id") if r.returncode == 0 else None
            except Exception:  # noqa: BLE001
                pass
        self.scan(force=True)
        self.set_interval(1.0, self.tick)

    def on_unmount(self) -> None:
        self.report_status(clear=True)
        try:
            info = json.loads(core.UI_FILE.read_text())
            if info.get("pid") == os.getpid():
                core.UI_FILE.unlink()
        except Exception:  # noqa: BLE001
            pass

    def tick(self) -> None:
        self.scan()
        if not self.fetching and time.monotonic() >= self.next_gh and self.records:
            self.fetch()
        if time.monotonic() >= self.next_panes and self.records:
            self.next_panes = time.monotonic() + 15.0
            self.refresh_panes()
        for row in self.rows():
            if row.confirm_until and not row.confirming:
                row.confirm_until = 0.0
                row.refresh_view()
        self.update_top()

    # --- data ------------------------------------------------------------------

    def rows(self) -> list[PRRow]:
        return [r for r in self.query(PRRow) if not r.removing]

    def row_for(self, key: str) -> PRRow | None:
        try:
            return self.query_one(f"#{widget_id(key)}", PRRow)
        except Exception:  # noqa: BLE001
            return None

    def scan(self, force: bool = False) -> None:
        sig = core.registry_signature()
        if not force and sig == self.sig:
            return
        self.sig = sig
        old = set(self.records)
        self.records = core.load_all()
        self.next_panes = 0.0
        if set(self.records) - old or force:
            self.next_gh = 0.0  # a new PR: ask GitHub now
        else:
            # a ready/note change: re-ask soon (the head may have moved)
            self.next_gh = min(self.next_gh, time.monotonic() + 1.0)
        self.render_rows()

    @work(thread=True, exclusive=True, group="gh")
    def fetch(self) -> None:
        self.fetching = True
        try:
            recs = dict(self.records)
            for rec in self.records.values():
                for ref in rec.get("after") or []:
                    try:
                        k = core.ref_key(ref)
                        repo, n = ref.rsplit("#", 1)
                    except ValueError:
                        continue
                    recs.setdefault(k, {"repo": repo, "number": int(n)})
            result, err = core.fetch_github(recs) if recs else ({}, None)
            self.call_from_thread(self.apply_github, result, err)
        finally:
            self.fetching = False

    @work(thread=True, exclusive=True, group="panes")
    def refresh_panes(self) -> None:
        blocks = {(r.get("agent") or {}).get("rex_block") for r in self.records.values()} - {None}
        found = {b: core.resolve_pane(b) for b in blocks}
        self.call_from_thread(self.apply_panes, found)

    def apply_panes(self, found: dict) -> None:
        self.panes = found
        self.render_rows()  # rows and agent headers show the pane titles

    def apply_github(self, result: dict, err: str | None) -> None:
        self.gh.update(result)
        self.gh_error = err
        self.gh_at = time.monotonic()
        self.render_rows()
        unsettled = any(r.a["level"] in ("amber", "unknown") or r.busy for r in self.rows())
        self.next_gh = time.monotonic() + (FAST_POLL if unsettled else SLOW_POLL)
        self.archive_done()
        self.first_fetch_done = True

    def archive_done(self) -> None:
        """Merged and closed PRs go to the archive at once. A merge-order set keeps its done PRs (hidden) until the
        whole set is done, so its count and numbering stay right."""
        order_info, sets = core.merge_order(self.records)
        done = {r.key for r in self.rows() if r.a["level"] in DONE and r.key in self.records}
        gone = [k for k in done if k not in order_info]
        for info in sets.values():
            if all(k in done for k in info["members"]):
                gone += info["members"]
        for k in gone:
            core.archive(k)

    def render_rows(self) -> None:
        lst = self.query_one("#list", VerticalScroll)
        current = {r.key: r for r in self.rows()}
        for key in set(current) - set(self.records):
            gone = current.pop(key)
            gone.removing = True  # no more refreshes while it is being taken down
            gone.remove()
        order_info, sets = core.merge_order(self.records)
        for key, rec in self.records.items():
            row = current.get(key)
            if row is None:
                row = PRRow(key)
                current[key] = row
                lst.mount(row)
            row.set_data(rec, self.gh.get(key), core.pending_after(rec, self.gh), order_info.get(key))
            row.display = row.a["level"] not in DONE
            row.refresh_view()
        visible = [r for r in current.values() if r.display]
        self.query_one("#empty").display = not visible

        # Headers for merge-order sets.
        headers = {h.set_id: h for h in self.query(SetHeader)}
        for sid in set(headers) - set(sets):
            headers.pop(sid).remove()
        for sid, info in sets.items():
            if sid not in headers:
                headers[sid] = SetHeader(sid)
                lst.mount(headers[sid])
            headers[sid].show(info, [current[k] for k in info["members"]])
            headers[sid].display = any(current[k].display for k in info["members"])

        # Lay out: a set sits where its most urgent open member would, in merge order.
        def urgency(rows):
            open_rows = [r for r in rows if r.a["level"] not in ("merged", "closed")] or rows
            lvl = min(core.LEVEL_ORDER.get(r.a["level"], 99) for r in open_rows)
            newest = max((core.parse_iso(r.rec.get("updated_at")) or core.parse_iso("1970-01-01T00:00:00+00:00")).timestamp() for r in rows)
            return (lvl, -newest)

        # Units: a merge-order set (with its header) or a single row, each under one agent
        # (a set that spans agents goes under the agent of its first PR).
        groups: dict[str, list] = {}
        for sid, info in sets.items():
            members = [current[k] for k in info["members"]]
            groups.setdefault(agent_key(members[0].rec), []).append((urgency(members), [headers[sid]] + members))
        for k, r in current.items():
            if k not in order_info:
                groups.setdefault(agent_key(r.rec), []).append((urgency([r]), [r]))

        agents = {h.key: h for h in self.query(AgentHeader)}
        for ak in set(agents) - set(groups):
            agents.pop(ak).remove()
        ordered_groups = []
        for ak, units in groups.items():
            units.sort(key=lambda u: u[0])
            if ak not in agents:
                agents[ak] = AgentHeader(ak)
                lst.mount(agents[ak])
            rows_here = [w for _, ws in units for w in ws if isinstance(w, PRRow) and w.display]
            agents[ak].display = bool(rows_here)
            if rows_here:
                agents[ak].show(rows_here)
            ordered_groups.append((min(u[0] for u in units), [agents[ak]] + [w for _, ws in units for w in ws]))
        ordered_groups.sort(key=lambda g: g[0])
        layout = [w for _, ws in ordered_groups for w in ws]
        order = [w for w in layout if isinstance(w, PRRow)]
        present = [c for c in lst.children if isinstance(c, (PRRow, SetHeader, AgentHeader))]
        if present != layout:
            for i, w in enumerate(layout):
                if i == 0:
                    lst.move_child(w, before=0)
                else:
                    lst.move_child(w, after=layout[i - 1])

        # Say so when something turns green or needs an approval (not on the first look).
        for row in order:
            lvl = row.a["level"]
            prev = self.prev_level.get(row.key)
            if self.first_fetch_done and lvl == "green" and prev not in (None, "green"):
                self.notify(f"{row.rec['repo']} #{row.rec['number']} is ready to merge", title="Ready", timeout=8)
                self.bell()
            elif self.first_fetch_done and lvl == "review" and prev not in (None, "review", "green"):
                self.notify(f"{row.rec['repo']} #{row.rec['number']} needs your approval", title="Review", timeout=8)
                self.bell()
            elif self.first_fetch_done and lvl in DONE and prev not in (None, *DONE):
                name = f"{row.rec['repo']} #{row.rec['number']}"
                if lvl == "closed":
                    self.notify(f"{name} was closed without merging", title="Closed", timeout=6)
                elif not row.rec.get("merged_by_deck_at"):  # the deck already said so for its own merges
                    self.notify(f"{name} was merged", title="Merged", timeout=6)
            self.prev_level[row.key] = lvl
        focused = self.focused_row()
        if (self.focused is None or (focused is not None and not focused.display)) and visible:
            next(r for r in order if r.display).focus()
        self.update_top()
        self.report_status()

    def update_top(self) -> None:
        counts = {lvl: 0 for lvl in LEVELS}
        for r in self.rows():
            counts[r.a["level"]] = counts.get(r.a["level"], 0) + 1
        t = Text()
        t.append(" PR DECK ", style="bold reverse")
        t.append("  ")
        for lvl, word in (("green", "ready"), ("review", "to approve"), ("queued", "queued"), ("amber", "waiting"), ("red", "need the agent"), ("working", "in progress")):
            if counts[lvl]:
                t.append(f"● {counts[lvl]} {word}   ", style=LEVEL_STYLE[lvl])
        if DRY_RUN:
            t.append("DRY RUN (merges are not sent)   ", style="bold #d29922")
        if self.gh_error:
            t.append(f"GitHub: {self.gh_error}", style="#f85149")
        elif self.fetching:
            t.append("checking GitHub…", style="dim")
        elif self.gh_at is not None:
            t.append(f"GitHub checked {int(time.monotonic() - self.gh_at)}s ago", style="dim")
        self.query_one("#top", Static).update(t)

    def report_status(self, clear: bool = False) -> None:
        """Program Status Protocol (OSC 7501): Rex marks the tab and session when PRs are ready."""
        if clear:
            body = "state=clear"
        else:
            green = sum(1 for r in self.rows() if r.a["level"] == "green")
            review = sum(1 for r in self.rows() if r.a["level"] == "review")
            busy = any(r.busy for r in self.rows())
            if busy:
                msg, state = "Working on GitHub…", "working"
            elif green or review:
                parts = []
                if green:
                    parts.append(f"{green} PR{'s' if green != 1 else ''} ready to merge")
                if review:
                    parts.append(f"{review} to approve")
                msg = ", ".join(parts)
                state = "blocked:kind=permission"
            else:
                n = len(self.records)
                msg, state = f"{n} PR{'s' if n != 1 else ''} on the deck, none ready", "idle"
            b64 = base64.b64encode(msg.encode()).decode()
            body = f"state={state}:app=prdeck:msg={b64}"
        if body == self.last_status:
            return
        self.last_status = body
        try:
            self._driver.write(f"\x1b]7501;{body}\x1b\\")  # type: ignore[union-attr]
        except Exception:  # noqa: BLE001
            pass

    # --- actions -----------------------------------------------------------------

    def focused_row(self) -> PRRow | None:
        f = self.focused
        while f is not None and not isinstance(f, PRRow):
            f = f.parent  # type: ignore[assignment]
        return f if isinstance(f, PRRow) else None

    def action_next_row(self) -> None:
        self.screen.focus_next(PRRow)

    def action_prev_row(self) -> None:
        self.screen.focus_previous(PRRow)

    def action_merge(self) -> None:
        if row := self.focused_row():
            self.request_merge(row)

    def action_confirm(self) -> None:
        row = self.focused_row()
        if row and row.confirming_for("merge"):
            self.request_merge(row)
        elif row and row.confirming_for("approve"):
            self.request_approve(row)

    def action_approve(self) -> None:
        if row := self.focused_row():
            self.request_approve(row)

    def action_open(self) -> None:
        if row := self.focused_row():
            self.open_pr(row)

    def action_agent(self) -> None:
        if row := self.focused_row():
            self.jump_to_agent(row)

    def action_update_branch(self) -> None:
        if row := self.focused_row():
            self.request_update(row)

    def action_dismiss(self) -> None:
        if row := self.focused_row():
            self.dismiss_row(row)

    def action_refresh(self) -> None:
        self.scan(force=True)
        self.next_gh = 0.0

    def request_merge(self, row: PRRow) -> None:
        a = row.a
        if row.busy:
            return
        if a["merge"] is None:
            self.notify(f"Can't merge {row.rec['repo']} #{row.rec['number']}: {a['merge_block']}", severity="warning")
            return
        if row.confirming_for("merge"):
            row.confirm_until = 0.0
            self.do_merge(row)
            return
        row.confirm_until = time.monotonic() + CONFIRM_SECONDS
        row.confirm_action = "merge"
        row.refresh_view()
        warn = ""
        if a["level"] not in ("green", "queued"):
            warn = "\nThe agent has not marked this ready" if not row.rec.get("ready") else f"\nNot green: {'; '.join(a['reasons'])}"
        if a["after_pending"]:
            warn += "\nOut of order: " + ", ".join(p["short"] for p in a["after_pending"]) + " hasn't merged yet."
        if a["merge"] == "admin":
            warn += "\nAdmin merge bypasses branch protection."
        self.notify(
            f"{a['method']} merge {row.rec['repo']} #{row.rec['number']}? Click again (or press y).{warn}",
            title="Confirm merge",
            severity="warning" if warn else "information",
            timeout=CONFIRM_SECONDS,
        )

    def do_merge(self, row: PRRow) -> None:
        row.busy = "merging"
        row.last_error = None
        row.refresh_view()
        self.report_status()
        self._merge_worker(row, row.rec["url"], row.a["method"], row.a["head"], row.a["merge"] == "admin")

    @work(thread=True, group="merge")
    def _merge_worker(self, row: PRRow, url: str, method: str, head: str | None, admin: bool) -> None:
        cmd = ["gh", "pr", "merge", url, f"--{method}"]
        if head:
            cmd += ["--match-head-commit", head]
        if admin:
            cmd.append("--admin")
        if DRY_RUN:
            with open(core.STATE / "dry-run.log", "a") as fh:
                fh.write(f"{core.now_iso()} {' '.join(cmd)}\n")
            time.sleep(1.0)
            ok, msg = True, "dry run: not sent"
        else:
            try:
                r = run(cmd, timeout=120)
                ok, msg = r.returncode == 0, last_line(r)
            except Exception as e:  # noqa: BLE001
                ok, msg = False, str(e)
        self.call_from_thread(self._merge_done, row, ok, msg, method)

    def _merge_done(self, row: PRRow, ok: bool, msg: str, method: str) -> None:
        row.busy = None
        if ok:
            def mark(rec):
                rec["merged_by_deck_at"] = core.now_iso()
                core.add_event(rec, "merged", f"{method} merge from the deck", by="deck")
            core.update_record(row.rec["repo"], row.rec["number"], mark, create=False)
            self.notify(f"Merged {row.rec['repo']} #{row.rec['number']} ({msg})" if DRY_RUN else
                        f"Merged {row.rec['repo']} #{row.rec['number']}", title="Merged")
        else:
            row.last_error = msg
            self.notify(f"Merge failed: {msg}", severity="error", timeout=10)
        row.refresh_view()
        self.next_gh = 0.0
        self.report_status()

    def request_approve(self, row: PRRow) -> None:
        a = row.a
        if row.busy:
            return
        if not a["approve"] or not a["node_id"] or not a["head"]:
            self.notify(f"Nothing to approve on {row.rec['repo']} #{row.rec['number']}", severity="warning")
            return
        if row.confirming_for("approve"):
            row.confirm_until = 0.0
            row.busy = "approving"
            row.last_error = None
            row.refresh_view()
            self.report_status()
            self._approve_worker(row, a["node_id"], a["head"])
            return
        row.confirm_until = time.monotonic() + CONFIRM_SECONDS
        row.confirm_action = "approve"
        row.refresh_view()
        warn = ""
        if not row.rec.get("ready"):
            warn = "\nThe agent has not marked this ready."
        elif a["label"] == "RECHECK":
            warn = "\nNew commits since the agent said ready."
        self.notify(
            f"Approve {row.rec['repo']} #{row.rec['number']} at {a['head'][:7]}? Click again (or press y).{warn}",
            title="Confirm approval",
            severity="warning" if warn else "information",
            timeout=CONFIRM_SECONDS,
        )

    @work(thread=True, group="approve")
    def _approve_worker(self, row: PRRow, node_id: str, head: str) -> None:
        mutation = (
            "mutation($id: ID!, $oid: GitObjectID!) { addPullRequestReview(input: "
            "{pullRequestId: $id, commitOID: $oid, event: APPROVE}) { pullRequestReview { state } } }"
        )
        cmd = ["gh", "api", "graphql", "-f", f"query={mutation}", "-f", f"id={node_id}", "-f", f"oid={head}"]
        if DRY_RUN:
            with open(core.STATE / "dry-run.log", "a") as fh:
                fh.write(f"{core.now_iso()} approve {row.rec['url']} at {head} (node {node_id})\n")
            time.sleep(0.5)
            ok, msg = True, "dry run"
        else:
            try:
                r = run(cmd, timeout=60)
                ok = r.returncode == 0 and '"APPROVED"' in r.stdout
                msg = "approved" if ok else last_line(r)
            except Exception as e:  # noqa: BLE001
                ok, msg = False, str(e)

        def done():
            row.busy = None
            if ok:
                def mark(rec):
                    core.add_event(rec, "approved", f"approved {head[:7]} from the deck", by="deck")
                core.update_record(row.rec["repo"], row.rec["number"], mark, create=False)
                self.notify(f"Approved {row.rec['repo']} #{row.rec['number']}", title="Approved")
            else:
                row.last_error = msg
                self.notify(f"Approval failed: {msg}", severity="error", timeout=10)
            row.refresh_view()
            self.next_gh = 0.0
            self.report_status()

        self.call_from_thread(done)

    def request_update(self, row: PRRow) -> None:
        if row.busy or not row.a["can_update_branch"]:
            return
        row.busy = "updating"
        row.refresh_view()
        self._update_worker(row, row.rec["url"])

    @work(thread=True, group="update")
    def _update_worker(self, row: PRRow, url: str) -> None:
        cmd = ["gh", "pr", "update-branch", url]
        if DRY_RUN:
            with open(core.STATE / "dry-run.log", "a") as fh:
                fh.write(f"{core.now_iso()} {' '.join(cmd)}\n")
            ok, msg = True, "dry run"
        else:
            try:
                r = run(cmd, timeout=60)
                ok, msg = r.returncode == 0, last_line(r)
            except Exception as e:  # noqa: BLE001
                ok, msg = False, str(e)

        def done():
            row.busy = None
            row.last_error = None if ok else msg
            self.notify("Branch updated; checks will run again" if ok else f"Update failed: {msg}",
                        severity="information" if ok else "error")
            row.refresh_view()
            self.next_gh = 0.0

        self.call_from_thread(done)

    def open_pr(self, row: PRRow) -> None:
        self._open_worker(row.rec["url"])

    @work(thread=True, group="open")
    def _open_worker(self, url: str) -> None:
        # rex open uses the Rex app that shows this pane, which may be on another computer.
        try:
            r = run(["rex", "open", url], timeout=10)
            if r.returncode == 0:
                return
            msg = last_line(r)
        except Exception as e:  # noqa: BLE001
            msg = str(e)
        if not os.environ.get("REX_BLOCK"):
            subprocess.run(["open", url], capture_output=True)  # not in Rex: this machine's browser
            return
        self.call_from_thread(self.notify, f"Couldn't open it: {msg}", severity="error", timeout=10)

    def jump_to_agent(self, row: PRRow) -> None:
        block = (row.rec.get("agent") or {}).get("rex_block")
        if not block:
            self.notify("This PR was registered outside Rex; no pane to go to.", severity="warning")
            return
        self._jump_worker(block, row.rec["url"])

    @work(thread=True, group="jump")
    def _jump_worker(self, block: str, url: str | None = None) -> None:
        def say(msg, sev="information"):
            self.call_from_thread(self.notify, msg, severity=sev, timeout=10)

        try:
            pane = core.resolve_pane(block)
            if not pane.get("alive"):
                say("The agent's pane is closed.", "warning")
                return
            session, window = pane["session_id"], pane["window_id"]
            where = f"{pane.get('title') or 'the agent'}: {pane.get('session_label')}, tab {pane.get('tab', '?')}"
            # Focus the agent's pane inside its tab (server side)...
            run(["rex", "focus", "-s", session, block], timeout=5)
            # ...then ask the Rex app to show that session and tab. That is the app showing the deck
            # (it may be on another computer); without one, every app attached to the agent's session.
            clients = (core.rex_json(["client", "ls", "--json"]) or {}).get("clients", [])
            apps = {c["client_id"]: c for c in clients if (c.get("info") or {}).get("kind") == "app"}
            owner = None
            me = os.environ.get("REX_BLOCK")
            if me:
                owner = ((core.rex_json(["block", "inspect", me, "--json"]) or {}).get("block") or {}).get("owner")
            targets = [owner] if owner in apps else [cid for cid, c in apps.items() if session in (c.get("session_ids") or [])]
            if not targets:
                say(f"No Rex app to switch. The agent is {where}.", "warning")
                return
            errors = []
            for cid in targets:
                r = run(["rex", "-C", cid, "do", "session.select", f"session_id={session}", f"window_id={window}"], timeout=5)
                if r.returncode != 0:
                    errors.append(last_line(r))
            if len(errors) == len(targets):
                say(f"Rex didn't switch: {errors[0]}\nThe agent is {where}.", "warning")
            if url:
                self._type_link(session, block, url, say)
        except Exception as e:  # noqa: BLE001
            say(f"Couldn't go to the agent: {e}", "error")

    def _type_link(self, session: str, block: str, url: str, say) -> None:
        """Put the PR link on the agent's input line (no Enter), unless it is waiting on a question:
        there, the digits in the link could answer it."""
        st = core.rex_json(["block", "call", "-s", session, "-b", block, "program_status"]) or {}
        if any(r.get("state") == "blocked" for r in st.get("records") or []):
            say(f"The agent is waiting on a question, so the link wasn't typed:\n{url}", "warning")
            return
        screen = run(["rex", "capture", "-s", session, "-b", block, "--trim"], timeout=5).stdout
        if url in "\n".join(screen.splitlines()[-12:]):
            return  # already on its input line
        modes = core.rex_json(["block", "call", "-s", session, "-b", block, "modes"]) or {}
        paste = any(m.get("name") == "bracketed_paste" and m.get("set") for m in modes.get("modes") or [])
        text = f"\x1b[200~{url}\x1b[201~ " if paste else f"{url} "
        r = run(["rex", "send", "-s", session, "-b", block, text], timeout=5)
        if r.returncode != 0:
            say(f"Couldn't type the link: {last_line(r)}", "warning")

    def dismiss_row(self, row: PRRow) -> None:
        core.archive(row.key)
        self.notify(f"Took {row.rec['repo']} #{row.rec['number']} off the deck (prdeck add brings it back)")
        self.scan(force=True)


if __name__ == "__main__":
    Deck().run()
