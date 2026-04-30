#!/usr/bin/env python3
"""
i3-reorganize — sort i3 windows to their assigned workspaces.

Rules are defined in a TOML config file.  Each rule maps a window
(matched by WM_CLASS, WM_INSTANCE, output, or title regex) to a target workspace.
Unmatched windows are collected into per-monitor overflow workspaces.

A stash of the pre-reorganize layout is saved automatically, enabling
one-step revert via --revert or toggled via --toggle.

Usage:
    i3-reorganize                   reorganize (saves stash, overwrites previous)
    i3-reorganize --revert          restore layout from stash
    i3-reorganize --toggle          revert if stash exists, else reorganize
    i3-reorganize --dry-run         preview without moving anything
    i3-reorganize --list-windows    show all windows and which rule they match
    i3-reorganize --status          show stash summary
    i3-reorganize --check-config    validate config and print rule summary
    i3-reorganize --add-rule        interactive wizard to add a new rule

Requires: Python 3.11+, i3ipc (pip install i3ipc), xprop (for --add-rule)
"""

import re
import sys
import json
import argparse
import tomllib
import os
import time
import tempfile
import subprocess
import shutil
from pathlib import Path

import i3ipc

DEFAULT_CONFIG  = Path.home() / ".config" / "i3" / "reorganize.toml"
DEFAULT_STASH   = Path.home() / ".cache" / "i3-reorganize-stash.json"
SCRATCHPAD_NAME = "__i3_scratch"
STAGING_WS_PREFIX = "i3_reorganize_restore_"
LAYOUT_MARK_PREFIX = "__i3_reorg_slot_"
LAYOUT_FORMAT = "ordered_slots_v1"
VALID_VERBOSITY = {"quiet", "normal", "verbose"}
VALID_LAYOUTS = {"tabbed", "stacking", "splitv", "splith"}


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def _as_workspace_name(value, label: str) -> str:
    if not isinstance(value, (str, int)):
        die(f"config error: {label} must be a string or integer")
    return str(value)


def load_config(path: Path) -> dict:
    if not path.exists():
        die(f"config not found: {path}\nSee reorganize.toml.example for a starting point.")
    with open(path, "rb") as f:
        raw = tomllib.load(f)

    # --- settings ---
    settings = raw.get("settings", {})
    if not isinstance(settings, dict):
        die("config error: [settings] must be a table")

    settings.setdefault("move_floating", True)
    settings.setdefault("verbosity", "normal")
    settings.setdefault("dry_run", False)
    settings.setdefault("preserve_layout", False)
    settings.setdefault("overflow_workspaces", {})
    settings.setdefault("tabbed_workspaces", [])
    settings.setdefault("workspace_layouts", {})
    settings.setdefault("stash_max_age_hours", None)

    if not isinstance(settings["move_floating"], bool):
        die("config error: settings.move_floating must be true or false")
    if not isinstance(settings["dry_run"], bool):
        die("config error: settings.dry_run must be true or false")
    if not isinstance(settings["preserve_layout"], bool):
        die("config error: settings.preserve_layout must be true or false")
    if not isinstance(settings["verbosity"], str) or settings["verbosity"] not in VALID_VERBOSITY:
        die(f"config error: settings.verbosity must be one of: {', '.join(sorted(VALID_VERBOSITY))}")
    if not isinstance(settings["overflow_workspaces"], dict):
        die("config error: settings.overflow_workspaces must be a table")
    if not isinstance(settings["tabbed_workspaces"], list):
        die("config error: settings.tabbed_workspaces must be a list")
    if not isinstance(settings["workspace_layouts"], dict):
        die("config error: settings.workspace_layouts must be a table")
    if settings["stash_max_age_hours"] is not None:
        v = settings["stash_max_age_hours"]
        if not isinstance(v, (int, float)) or v <= 0:
            die("config error: settings.stash_max_age_hours must be a positive number")

    settings["overflow_workspaces"] = {
        str(output): _as_workspace_name(workspace, f"settings.overflow_workspaces.{output}")
        for output, workspace in settings["overflow_workspaces"].items()
    }
    settings["tabbed_workspaces"] = [
        _as_workspace_name(workspace, f"settings.tabbed_workspaces[{i}]")
        for i, workspace in enumerate(settings["tabbed_workspaces"])
    ]
    settings["workspace_layouts"] = {
        _as_workspace_name(ws, f"settings.workspace_layouts key"): layout
        for ws, layout in settings["workspace_layouts"].items()
    }
    for ws, layout in settings["workspace_layouts"].items():
        if layout not in VALID_LAYOUTS:
            die(f"config error: settings.workspace_layouts[{ws!r}] must be one of: {', '.join(sorted(VALID_LAYOUTS))}")
    # tabbed_workspaces is sugar for workspace_layouts with "tabbed"
    for ws in settings["tabbed_workspaces"]:
        settings["workspace_layouts"].setdefault(ws, "tabbed")

    # --- rules ---
    rules = raw.get("rules", [])
    if not isinstance(rules, list):
        die("config error: [[rules]] must be an array of tables")

    for i, rule in enumerate(rules):
        n = i + 1
        if not isinstance(rule, dict):
            die(f"rule #{n} must be a table")
        if "workspace" not in rule:
            die(f"rule #{n} missing required 'workspace' field")
        rule["workspace"] = _as_workspace_name(rule["workspace"], f"rule #{n} workspace")
        if not any(k in rule for k in ("class", "instance", "title", "output")):
            die(f"rule #{n} must have at least one of: class, instance, title, output")

        for field in ("class", "instance", "output"):
            if field in rule:
                v = rule[field]
                if isinstance(v, str):
                    pass
                elif isinstance(v, list):
                    if not all(isinstance(x, str) for x in v):
                        die(f"rule #{n} field '{field}' must be a string or list of strings")
                else:
                    die(f"rule #{n} field '{field}' must be a string or list of strings")

        if "title" in rule:
            v = rule["title"]
            if isinstance(v, str):
                try:
                    rule["_title_re"] = re.compile(v)
                except re.error as e:
                    die(f"rule #{n} invalid title regex {v!r}: {e}")
            elif isinstance(v, list):
                if not all(isinstance(x, str) for x in v):
                    die(f"rule #{n} field 'title' must be a string or list of strings")
                patterns = []
                for j, pat in enumerate(v):
                    try:
                        patterns.append(re.compile(pat))
                    except re.error as e:
                        die(f"rule #{n} title[{j}] invalid regex {pat!r}: {e}")
                rule["_title_re"] = patterns
            else:
                die(f"rule #{n} field 'title' must be a string or list of strings")

    return {"settings": settings, "rules": rules}


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------

def _rule_matches(con, rule: dict, output: str | None = None) -> bool:
    """Return True if all criteria in the rule match the container (AND logic).

    Each field supports a single string (exact / regex) or a list of strings (OR).
    """
    if "class" in rule:
        v = rule["class"]
        match = con.window_class in v if isinstance(v, list) else con.window_class == v
        if not match:
            return False
    if "instance" in rule:
        v = rule["instance"]
        match = con.window_instance in v if isinstance(v, list) else con.window_instance == v
        if not match:
            return False
    if "_title_re" in rule:
        v = rule["_title_re"]
        if not con.window_title:
            return False
        if isinstance(v, list):
            if not any(p.search(con.window_title) for p in v):
                return False
        elif not v.search(con.window_title):
            return False
    if "output" in rule and output is not None:
        v = rule["output"]
        match = output in v if isinstance(v, list) else output == v
        if not match:
            return False
    return True


def match_window(con, rules: list, output: str | None = None) -> str | None:
    """Return the target workspace for the first matching rule, or None."""
    for rule in rules:
        if _rule_matches(con, rule, output):
            return str(rule["workspace"])
    return None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _quote_ws(name: str) -> str:
    """Return a safely quoted workspace name for use in i3 command strings."""
    escaped = name.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _quote_criteria_regex(pattern: str) -> str:
    escaped = pattern.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _move_to_workspace(con, workspace: str):
    return con.command(f"move container to workspace {_quote_ws(workspace)}")


def _move_to_mark(con, mark: str):
    return con.command(f"move container to mark {mark}")


def _swap_with_mark(con, mark: str):
    return con.command(f"swap container with mark {mark}")


def _swap_with_con_id(con, con_id: int):
    return con.command(f"swap container with con_id {con_id}")


def _command_failed(replies) -> str | None:
    if replies and not replies[0].success:
        return replies[0].error
    return None


def _layout_mark(window_id: int) -> str:
    return f"{LAYOUT_MARK_PREFIX}{window_id}"


def is_staging_workspace_name(name: str | None) -> bool:
    return isinstance(name, str) and name.startswith(STAGING_WS_PREFIX)


def is_scratchpad(con) -> bool:
    if con.scratchpad_state != "none":
        return True
    ws = con.workspace()
    return ws is not None and ws.name == SCRATCHPAD_NAME


def all_leaves(tree) -> list:
    """Return real, non-scratchpad window leaf containers."""
    return [con for con in tree.leaves() if con.window is not None and not is_scratchpad(con)]


def workspace_name(con) -> str | None:
    ws = con.workspace()
    return ws.name if ws else None


def set_workspace_layout(tree, ws_name: str, layout: str) -> bool:
    """Set the layout of an exact-named workspace to the given i3 layout string."""
    for ws in tree.workspaces():
        if ws.name == ws_name:
            ws.command(f"layout {layout}")
            return True
    return False


def set_workspace_tabbed(tree, ws_name: str) -> bool:
    """Set the layout of an exact-named workspace to tabbed."""
    return set_workspace_layout(tree, ws_name, "tabbed")


def workspace_names_for(leaves: list) -> list[str]:
    names = {
        con.workspace().name
        for con in leaves
        if con.workspace() is not None
    }
    return sorted(names)


def log(verbosity: str, level: str, msg: str):
    if verbosity == "quiet":
        return
    if level == "verbose" and verbosity != "verbose":
        return
    print(msg)


def die(msg: str):
    print(f"i3-reorganize: {msg}", file=sys.stderr)
    sys.exit(1)


# ---------------------------------------------------------------------------
# Stash
# ---------------------------------------------------------------------------

def _rect_dict(rect) -> dict | None:
    if rect is None:
        return None
    return {
        "x": rect.x,
        "y": rect.y,
        "width": rect.width,
        "height": rect.height,
    }


def _layout_leaf(con, slot_order: list[int]) -> dict | None:
    if con.window is None:
        return None

    slot_order.append(con.window)
    node = {
        "type": "con",
        "swallows": [{"id": "^$"}],
    }
    for attr in ("border", "floating", "percent"):
        value = getattr(con, attr, None)
        if value is not None:
            node[attr] = value

    width = getattr(con, "current_border_width", None)
    if width is not None and width != -1:
        node["current_border_width"] = width

    geometry = _rect_dict(getattr(con, "geometry", None))
    if geometry and any(geometry.values()):
        node["geometry"] = geometry

    return node


def _layout_node(con, tracked_windows: set[int], slot_order: list[int]) -> dict | None:
    nodes = getattr(con, "nodes", [])
    floating_nodes = getattr(con, "floating_nodes", [])

    if not nodes and not floating_nodes:
        return _layout_leaf(con, slot_order) if con.window in tracked_windows else None

    child_nodes = [
        child_layout
        for child in nodes
        if (child_layout := _layout_node(child, tracked_windows, slot_order)) is not None
    ]
    child_floating = [
        child_layout
        for child in floating_nodes
        if (child_layout := _layout_node(child, tracked_windows, slot_order)) is not None
    ]

    if not child_nodes and not child_floating:
        return None

    node = {"type": getattr(con, "type", None) or "con"}
    for attr in ("layout", "border", "floating", "percent"):
        value = getattr(con, attr, None)
        if value is not None:
            node[attr] = value

    width = getattr(con, "current_border_width", None)
    if width is not None and width != -1:
        node["current_border_width"] = width

    if child_nodes:
        node["nodes"] = child_nodes
    if child_floating:
        node["floating_nodes"] = child_floating
    return node


def save_workspace_layout_snapshot(tree, leaves: list) -> tuple[dict[str, str], dict[str, list[int]]]:
    tracked_windows = {
        con.window
        for con in leaves
        if con.window is not None and con.workspace() is not None
    }
    layouts = {}
    layout_slots = {}

    for ws in tree.workspaces():
        slot_order = []
        nodes = [
            child_layout
            for child in getattr(ws, "nodes", [])
            if (child_layout := _layout_node(child, tracked_windows, slot_order)) is not None
        ]
        floating_nodes = [
            child_layout
            for child in getattr(ws, "floating_nodes", [])
            if (child_layout := _layout_node(child, tracked_windows, slot_order)) is not None
        ]
        layout_nodes = nodes + floating_nodes
        if layout_nodes:
            layouts[ws.name] = "\n\n".join(json.dumps(node, indent=4) for node in layout_nodes) + "\n"
            layout_slots[ws.name] = slot_order

    return layouts, layout_slots


def save_stash(tree, leaves: list, focused_x11: int | None, stash_path: Path, preserve_layout: bool = False):
    layouts, layout_slots = save_workspace_layout_snapshot(tree, leaves) if preserve_layout else ({}, {})
    data = {
        "focused_window": focused_x11,
        "layout_format": LAYOUT_FORMAT if preserve_layout else None,
        "layouts": layouts,
        "layout_slots": layout_slots,
        "windows": [
            {
                "window":       con.window,
                "workspace":    con.workspace().name if con.workspace() else None,
                "window_class": con.window_class or "",
                "window_title": con.window_title or "",
            }
            for con in leaves
        ],
    }
    stash_path.parent.mkdir(parents=True, exist_ok=True)
    with open(stash_path, "w") as f:
        json.dump(data, f, indent=2)


def append_saved_layout(conn, workspace: str, layout: str):
    fd, layout_path = tempfile.mkstemp(prefix="i3-reorganize-layout-", suffix=".json")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(layout)

        error = _command_failed(conn.command(f"workspace {_quote_ws(workspace)}; append_layout {layout_path}"))
        if error:
            raise RuntimeError(error)
    finally:
        try:
            os.unlink(layout_path)
        except OSError:
            pass


def stage_windows_for_layout_restore(tree, stash: list, staging_ws: str, verbosity: str) -> int:
    errors = 0
    for entry in stash:
        x11_id = entry.get("window")
        if x11_id is None or entry.get("workspace") is None:
            continue

        con = tree.find_by_window(x11_id)
        if con is None:
            continue

        try:
            error = _command_failed(_move_to_workspace(con, staging_ws))
            if error:
                log(verbosity, "normal", f"    layout staging error: {error}")
                errors += 1
        except Exception as e:
            log(verbosity, "normal", f"    layout staging exception: {e}")
            errors += 1
    return errors


def cleanup_staging_windows(conn, config: dict, verbosity: str) -> bool:
    """Move windows left on old staging workspaces back through normal rules before stashing."""
    tree = conn.get_tree()
    staging_leaves = [
        con for con in all_leaves(tree)
        if is_staging_workspace_name(workspace_name(con))
    ]
    if not staging_leaves:
        return False

    settings = config["settings"]
    rules = config["rules"]
    overflow_map = settings["overflow_workspaces"]
    ws_to_output = {ws.name: ws.output for ws in conn.get_workspaces()}
    moved = errors = 0

    log(verbosity, "normal", f"  cleaning {len(staging_leaves)} stale restore window(s)")
    for con in staging_leaves:
        current_ws_name = workspace_name(con)
        output = ws_to_output.get(current_ws_name)
        target_ws = match_window(con, rules, output)
        if target_ws is None and overflow_map:
            target_ws = overflow_map.get(output) if output else None
        if target_ws is None:
            log(verbosity, "verbose", f"    stale restore left in place [{con.window_class}] {con.window_title!r}")
            continue

        log(verbosity, "normal", f"    CLEAN {current_ws_name} -> {target_ws:<6} [{con.window_class}] {con.window_title!r}")
        try:
            error = _command_failed(_move_to_workspace(con, target_ws))
            if error:
                log(verbosity, "normal", f"      error: {error}")
                errors += 1
            else:
                moved += 1
        except Exception as e:
            log(verbosity, "normal", f"      exception: {e}")
            errors += 1

    if moved:
        log(verbosity, "normal", f"  cleaned {moved} stale restore window(s)")
    if errors:
        log(verbosity, "normal", f"  note: {errors} stale restore cleanup error(s)")
    return moved > 0


def restore_saved_layouts(conn, layouts: dict, layout_slots: dict, dry_run: bool, verbosity: str) -> int:
    if not layouts:
        return 0

    if dry_run:
        log(verbosity, "normal", f"  would restore saved layout for {len(layouts)} workspace(s)")
        return 0

    errors = 0
    for workspace, layout in layouts.items():
        try:
            append_saved_layout(conn, str(workspace), layout)
            log(verbosity, "verbose", f"  layout restored -> workspace {workspace}")
        except Exception as e:
            log(verbosity, "normal", f"    layout restore error for workspace {workspace!r}: {e}")
            errors += 1
            continue

        # Mark each new placeholder immediately while the workspace contains
        # only these fresh containers — positional pairing is reliable here.
        window_ids = layout_slots.get(workspace, [])
        if not window_ids:
            continue
        try:
            fresh = conn.get_tree()
            for ws in fresh.workspaces():
                if ws.name != workspace:
                    continue
                windowless = [
                    con for con in _iter_tree_nodes(ws)
                    if _is_leaf(con)
                    and getattr(con, "window", None) is None
                    and getattr(con, "id", None) is not None
                ]
                for con_obj, window_id in zip(windowless, window_ids):
                    mark = _layout_mark(window_id)
                    err = _command_failed(conn.command(f"[con_id={con_obj.id}] mark --add {mark}"))
                    if err:
                        log(verbosity, "verbose", f"    mark failed for {mark}: {err}")
        except Exception as e:
            log(verbosity, "verbose", f"    mark error for workspace {workspace!r}: {e}")

    return errors


def _is_leaf(con) -> bool:
    return not getattr(con, "nodes", []) and not getattr(con, "floating_nodes", [])


def _iter_tree_nodes(con):
    yield con
    for child in getattr(con, "nodes", []):
        yield from _iter_tree_nodes(child)
    for child in getattr(con, "floating_nodes", []):
        yield from _iter_tree_nodes(child)


def placeholder_leaf_ids_by_workspace(tree, workspace_names: set[str], windowless_only: bool) -> dict[str, list[int]]:
    placeholders = {}
    for ws in tree.workspaces():
        if ws.name not in workspace_names:
            continue
        placeholders[ws.name] = [
            con.id
            for con in _iter_tree_nodes(ws)
            if _is_leaf(con)
            and (not windowless_only or getattr(con, "window", None) is None)
            and getattr(con, "id", None) is not None
        ]
    return placeholders


def layout_slot_ids(tree, layout_slots: dict) -> dict[int, int]:
    # Primary: match by mark embedded in each placeholder's layout JSON.
    slots = {}
    for ws in tree.workspaces():
        for con in _iter_tree_nodes(ws):
            if not _is_leaf(con) or getattr(con, "id", None) is None:
                continue
            for mark in getattr(con, "marks", []) or []:
                if mark.startswith(LAYOUT_MARK_PREFIX):
                    try:
                        slots[int(mark[len(LAYOUT_MARK_PREFIX):])] = con.id
                    except ValueError:
                        pass
    if slots:
        return slots

    # Fallback for stash files written before mark embedding: positional zip.
    placeholders = placeholder_leaf_ids_by_workspace(tree, set(layout_slots), windowless_only=False)
    for workspace, window_ids in layout_slots.items():
        for window_id, con_id in zip(window_ids, placeholders.get(workspace, [])):
            slots[int(window_id)] = con_id
    return slots


def cleanup_existing_placeholders(conn, tree, workspace_names: set[str], verbosity: str) -> int:
    errors = 0
    placeholders = placeholder_leaf_ids_by_workspace(tree, workspace_names, windowless_only=True)
    for con_ids in placeholders.values():
        for con_id in con_ids:
            try:
                error = _command_failed(conn.command(f"[con_id={con_id}] kill"))
                if error:
                    log(verbosity, "verbose", f"    placeholder cleanup skipped for con_id {con_id}: {error}")
                    errors += 1
            except Exception as e:
                log(verbosity, "verbose", f"    placeholder cleanup exception for con_id {con_id}: {e}")
                errors += 1
    return errors


def remove_layout_placeholder(conn, con_id: int | None, mark: str, verbosity: str) -> int:
    if con_id is not None:
        try:
            error = _command_failed(conn.command(f"[con_id={con_id}] kill"))
            if not error:
                return 0
            log(verbosity, "verbose", f"    placeholder cleanup by con_id skipped for {mark}: {error}")
        except Exception as e:
            log(verbosity, "verbose", f"    placeholder cleanup by con_id exception for {mark}: {e}")

    pattern = _quote_criteria_regex(f"^{re.escape(mark)}$")
    try:
        error = _command_failed(conn.command(f"[con_mark={pattern}] kill"))
        if error:
            log(verbosity, "verbose", f"    placeholder cleanup skipped for {mark}: {error}")
            return 1
    except Exception as e:
        log(verbosity, "verbose", f"    placeholder cleanup exception for {mark}: {e}")
        return 1
    return 0


def restore_window_to_saved_slot(conn, con, x11_id: int, target_ws: str, layouts: dict, slot_ids: dict, verbosity: str) -> str | None:
    if target_ws not in layouts:
        return _command_failed(_move_to_workspace(con, target_ws))

    mark = _layout_mark(x11_id)
    slot_id = slot_ids.get(x11_id)

    # Move to the target workspace first.  i3's cross-workspace swap is
    # unreliable — it can report success but leave the window on staging.
    move_error = _command_failed(_move_to_workspace(con, target_ws))
    if move_error:
        return move_error

    if slot_id is None:
        log(verbosity, "verbose", f"    slot not found for window {x11_id}")
        return None

    # Both containers are now on the same workspace; swap into the saved slot.
    swap_error = _command_failed(_swap_with_con_id(con, slot_id))
    if swap_error:
        log(verbosity, "verbose", f"    slot swap failed: {swap_error}")
    remove_layout_placeholder(conn, slot_id, mark, verbosity)
    return None  # window is at target_ws regardless of swap outcome


def focus_window(tree, x11_id: int | None, verbosity: str):
    if x11_id is None:
        return
    con = tree.find_by_window(x11_id)
    if con:
        con.command("focus")
        log(verbosity, "verbose", f"  focus -> [{con.window_class}] {con.window_title!r}")


# ---------------------------------------------------------------------------
# Diagnostic / utility modes
# ---------------------------------------------------------------------------

def show_stash_status(stash_path: Path, verbosity: str):
    if not stash_path.exists():
        print("no stash found")
        return
    age_secs = time.time() - stash_path.stat().st_mtime
    if age_secs < 60:
        age_str = f"{int(age_secs)}s"
    elif age_secs < 3600:
        age_str = f"{int(age_secs / 60)}m"
    else:
        age_str = f"{age_secs / 3600:.1f}h"
    with open(stash_path) as f:
        raw = json.load(f)
    windows = raw.get("windows", [])
    layouts = raw.get("layouts", {})
    workspaces = sorted({str(w["workspace"]) for w in windows if w.get("workspace")})
    focused_id = raw.get("focused_window")
    focused = next((w for w in windows if w.get("window") == focused_id), None)
    has_layout = bool(raw.get("layout_format") and layouts)
    print(f"stash found (saved {age_str} ago, {len(windows)} windows)")
    print(f"  workspaces: {', '.join(workspaces) if workspaces else 'none'}")
    layout_note = f"yes ({len(layouts)} workspaces)" if has_layout else "no"
    print(f"  layout preserved: {layout_note}")
    if focused:
        print(f"  focused: [{focused['window_class']}] {focused['window_title']!r}")


def list_windows(config: dict, verbosity: str):
    conn = i3ipc.Connection()
    tree = conn.get_tree()
    ws_to_output = {ws.name: ws.output for ws in conn.get_workspaces()}
    rules = config["rules"]
    leaves = all_leaves(tree)

    if not leaves:
        print("no windows found")
        return

    col_class  = max(len("CLASS"),  max((len(con.window_class  or "") for con in leaves), default=0))
    col_ws     = max(len("WS"),     max((len(workspace_name(con) or "") for con in leaves), default=0))
    col_output = max(len("OUTPUT"), max((len(ws_to_output.get(workspace_name(con) or "", "") or "") for con in leaves), default=0))
    col_rule   = 14

    header = f"{'CLASS':<{col_class}}  {'WS':<{col_ws}}  {'OUTPUT':<{col_output}}  {'RULE->TARGET':<{col_rule}}  TITLE"
    print(header)
    print("-" * len(header))

    for con in sorted(leaves, key=lambda c: (workspace_name(c) or "", c.window_class or "")):
        ws     = workspace_name(con) or "?"
        output = ws_to_output.get(ws, "?")
        target = match_window(con, rules, output)
        rule_str = f"-> {target}" if target else "no match"
        title = (con.window_title or "")[:60]
        print(f"{con.window_class or '':<{col_class}}  {ws:<{col_ws}}  {output:<{col_output}}  {rule_str:<{col_rule}}  {title}")


def check_config(config_path: Path):
    config = load_config(config_path)
    settings = config["settings"]
    rules = config["rules"]

    print(f"config OK: {config_path}")
    print(f"  {len(rules)} rule(s):")
    for i, rule in enumerate(rules):
        criteria = {k: rule[k] for k in ("class", "instance", "title", "output") if k in rule}
        print(f"    #{i + 1}: {criteria} -> workspace {rule['workspace']!r}")
    overflow = settings["overflow_workspaces"]
    print(f"  overflow_workspaces: {overflow if overflow else 'none'}")
    wl = settings["workspace_layouts"]
    print(f"  workspace_layouts: {wl if wl else 'none'}")
    print(f"  preserve_layout: {settings['preserve_layout']}")
    print(f"  move_floating: {settings['move_floating']}")
    if settings["stash_max_age_hours"] is not None:
        print(f"  stash_max_age_hours: {settings['stash_max_age_hours']}")


def _find_shadow_index(rules: list, new_fields: dict) -> int | None:
    """Return the index of the first existing rule that would shadow the new one.

    An existing rule shadows when it fires first AND matches every window the new
    rule matches.  The key case: existing rule has class=X (no title restriction)
    while new rule has class=X + title=Y — the existing rule will always win.
    """
    for i, rule in enumerate(rules):
        if "title" in rule:
            continue  # existing is already title-restricted; unlikely to shadow broadly
        for field in ("class", "instance", "output"):
            if field not in rule:
                continue
            ev = rule[field]
            nv = new_fields.get(field)
            if nv is None:
                break  # existing has a criterion the new rule doesn't → won't shadow
            ev_list = ev if isinstance(ev, list) else [ev]
            nv_list = nv if isinstance(nv, list) else [nv]
            if not any(v in ev_list for v in nv_list):
                break  # values disagree → can't shadow
        else:
            if "title" in new_fields:  # new rule is more specific → existing shadows it
                return i
    return None


def _insert_rule_before(config_path: Path, rule_index: int, rule_text: str):
    """Insert rule_text immediately before the Nth [[rules]] block in the config file."""
    lines = config_path.read_text().splitlines(keepends=True)
    rule_line_indices = [i for i, ln in enumerate(lines) if re.match(r'\s*\[\[rules\]\]', ln)]
    if rule_index >= len(rule_line_indices):
        with open(config_path, "a") as f:
            f.write(rule_text)
        return
    lines.insert(rule_line_indices[rule_index], rule_text.lstrip("\n") + "\n")
    config_path.write_text("".join(lines))


def _xprop_select_window() -> dict:
    """Prompt the user to click a window; return its class/instance/title via xprop."""
    try:
        result = subprocess.run(
            ["xprop", "WM_CLASS", "_NET_WM_NAME", "WM_NAME"],
            capture_output=True, text=True, timeout=30,
        )
    except FileNotFoundError:
        die("xprop not found — install x11-utils (apt) or xorg-xprop (pacman)")
    except subprocess.TimeoutExpired:
        die("xprop timed out waiting for a click")
    if result.returncode != 0:
        die(f"xprop failed: {result.stderr.strip() or 'unknown error'}")

    props: dict = {}
    title_source: str | None = None
    for line in result.stdout.splitlines():
        if line.startswith("WM_CLASS"):
            m = re.findall(r'"([^"]*)"', line)
            if len(m) >= 2:
                props["instance"] = m[0]
                props["class"]    = m[1]
            elif len(m) == 1:
                props["instance"] = m[0]
                props["class"]    = m[0]
        elif line.startswith("_NET_WM_NAME") and title_source != "_NET_WM_NAME":
            m = re.search(r'"(.*)"', line)
            if m:
                props["title"]  = m.group(1)
                title_source = "_NET_WM_NAME"
        elif line.startswith("WM_NAME") and title_source is None:
            m = re.search(r'"(.*)"', line)
            if m:
                props["title"]  = m.group(1)
                title_source = "WM_NAME"
    return props


def add_rule_interactive(config_path: Path):
    """Interactive wizard: click a window with xprop, then write a new [[rules]] entry."""
    if not config_path.exists():
        die(f"config not found: {config_path}\nCreate it first (see reorganize.toml.example).")

    print("Click the window you want to create a rule for...")
    props = _xprop_select_window()

    if not props.get("class") and not props.get("instance"):
        die("could not read WM_CLASS from xprop output")

    print(f"\nWindow properties:")
    print(f"  class    : {props.get('class', '(none)')}")
    print(f"  instance : {props.get('instance', '(none)')}")
    print(f"  title    : {props.get('title', '(none)')}")

    # Show current workspace from i3 tree if we can match the window.
    try:
        conn = i3ipc.Connection()
        workspaces = [ws.name for ws in conn.get_workspaces()]
        for con in all_leaves(conn.get_tree()):
            if con.window_class == props.get("class") and con.window_instance == props.get("instance"):
                cws = workspace_name(con)
                if cws:
                    print(f"  current workspace: {cws}")
                break
    except Exception:
        workspaces = []

    print()

    rule_fields: dict = {}

    for field in ("class", "instance"):
        value = props.get(field)
        if not value:
            continue
        resp = input(f"Match on {field} = {value!r}? [Y/n]: ").strip().lower()
        if resp in ("", "y", "yes"):
            rule_fields[field] = value

    current_title = props.get("title", "")
    if current_title:
        print(f"Title matching (current title: {current_title!r})")
    else:
        print("Title matching (no title detected)")
    print("  Type a substring to match, or leave blank to skip.")
    print("  The text will be treated as plain (auto-escaped) unless you wrap it in /slashes/.")
    title_input = input("  Title contains: ").strip()
    if title_input:
        if title_input.startswith("/") and title_input.endswith("/") and len(title_input) > 1:
            raw_pattern = title_input[1:-1]
            pattern_note = "raw regex"
        else:
            raw_pattern = re.escape(title_input)
            pattern_note = "plain text → auto-escaped"
        print(f"  Pattern: {raw_pattern!r}  ({pattern_note})")
        edit = input("  Use this? [Y/n/e to edit as raw regex]: ").strip().lower()
        if edit in ("e", "edit"):
            raw_pattern = input("  Raw regex: ").strip()
            if not raw_pattern:
                print("  (title match skipped)")
            else:
                rule_fields["title"] = raw_pattern
        elif edit not in ("n", "no"):
            rule_fields["title"] = raw_pattern

    if not rule_fields:
        die("no match fields selected — rule not created")

    ws_hint = f" ({', '.join(workspaces[:10])})" if workspaces else ""
    target = input(f"Target workspace{ws_hint}: ").strip()
    if not target:
        die("no workspace specified — rule not created")

    layout_choices = "/".join(sorted(VALID_LAYOUTS)) + "/none"
    layout_input = input(f"Layout for workspace {target!r}? ({layout_choices}) [none]: ").strip().lower()
    layout = layout_input if layout_input in VALID_LAYOUTS else None

    # Build the [[rules]] block.
    rule_lines = ["[[rules]]"]
    for field, value in rule_fields.items():
        rule_lines.append(f"{field} = {json.dumps(value)}")
    rule_lines.append(f"workspace = {json.dumps(target)}")
    rule_text = "\n" + "\n".join(rule_lines) + "\n"

    print("\nPreview (will be appended to config):")
    for line in rule_text.strip().splitlines():
        print(f"  {line}")

    if layout:
        print(f"\nTo set the layout, add to [settings.workspace_layouts] in your config:")
        print(f'  "{target}" = "{layout}"')

    # Detect ordering conflicts: find an existing rule that would fire before this one
    # and match the same windows (i.e., it's more general — no title restriction).
    insert_before: int | None = None
    try:
        existing = load_config(config_path)
        shadow_idx = _find_shadow_index(existing["rules"], rule_fields)
        if shadow_idx is not None:
            sr = existing["rules"][shadow_idx]
            sr_criteria = {k: sr[k] for k in ("class", "instance", "title", "output") if k in sr}
            print(f"\nWarning: rule #{shadow_idx + 1} {sr_criteria} -> workspace {sr['workspace']!r}")
            print("  is more general and would match this window first, shadowing the new rule.")
            resp = input(f"  Insert new rule before rule #{shadow_idx + 1}? [Y/n]: ").strip().lower()
            if resp in ("", "y", "yes"):
                insert_before = shadow_idx
    except SystemExit:
        pass  # config invalid; skip shadow check

    # Dry-validate before writing.
    tmp_path = Path(tempfile.mktemp(suffix=".toml"))
    try:
        shutil.copy(config_path, tmp_path)
        if insert_before is not None:
            _insert_rule_before(tmp_path, insert_before, rule_text)
        else:
            with open(tmp_path, "a") as f:
                f.write(rule_text)
        try:
            load_config(tmp_path)
        except SystemExit:
            die("the new rule would make the config invalid — not written")
    finally:
        tmp_path.unlink(missing_ok=True)

    action = f"Insert before rule #{insert_before + 1} in" if insert_before is not None else "Append to"
    confirm = input(f"\n{action} {config_path}? [Y/n]: ").strip().lower()
    if confirm not in ("", "y", "yes"):
        print("Cancelled.")
        return

    if insert_before is not None:
        _insert_rule_before(config_path, insert_before, rule_text)
    else:
        with open(config_path, "a") as f:
            f.write(rule_text)
    print("Rule added.")


# ---------------------------------------------------------------------------
# Revert
# ---------------------------------------------------------------------------

def revert(stash_path: Path, dry_run: bool, verbosity: str, max_age_hours: float | None = None):
    if not stash_path.exists():
        die("no stash found — run i3-reorganize first to save one")

    if max_age_hours is not None:
        age_hours = (time.time() - stash_path.stat().st_mtime) / 3600
        if age_hours > max_age_hours:
            die(
                f"stash is {age_hours:.1f}h old (max {max_age_hours}h) — "
                "run i3-reorganize to create a fresh stash"
            )

    with open(stash_path) as f:
        raw = json.load(f)

    stash       = raw.get("windows", [])
    focused_x11 = raw.get("focused_window")
    layouts     = raw.get("layouts", {}) if raw.get("layout_format") == LAYOUT_FORMAT else {}
    layout_slots = raw.get("layout_slots", {}) if raw.get("layout_format") == LAYOUT_FORMAT else {}

    conn = i3ipc.Connection()
    tree = conn.get_tree()
    moved = already_correct = not_found = errors = 0
    slot_ids = {}

    if layouts:
        if dry_run:
            restore_saved_layouts(conn, layouts, layout_slots, dry_run=True, verbosity=verbosity)
        else:
            staging_ws = f"{STAGING_WS_PREFIX}{os.getpid()}"
            log(verbosity, "verbose", f"  staging windows -> workspace {staging_ws}")
            errors += stage_windows_for_layout_restore(tree, stash, staging_ws, verbosity)
            tree = conn.get_tree()
            errors += cleanup_existing_placeholders(conn, tree, set(layouts), verbosity)
            errors += restore_saved_layouts(conn, layouts, layout_slots, dry_run=False, verbosity=verbosity)
            tree = conn.get_tree()
            slot_ids = layout_slot_ids(tree, layout_slots)
            log(verbosity, "verbose", f"  layout slots found: {len(slot_ids)}")

    for entry in stash:
        x11_id    = entry["window"]
        target_ws = str(entry["workspace"]) if entry["workspace"] is not None else None
        label     = f"[{entry['window_class']}] {entry['window_title']!r}"

        if x11_id is None or target_ws is None:
            not_found += 1
            continue

        con = tree.find_by_window(x11_id)
        if con is None:
            not_found += 1
            if layouts and target_ws in layouts and not dry_run:
                remove_layout_placeholder(conn, slot_ids.get(x11_id), _layout_mark(x11_id), verbosity)
            log(verbosity, "verbose", f"  GONE {label}")
            continue

        current_ws_name = con.workspace().name if con.workspace() else None

        if current_ws_name == target_ws and target_ws not in layouts:
            already_correct += 1
            log(verbosity, "verbose", f"  OK  ws={target_ws:<6} {label}")
            continue

        if current_ws_name == target_ws:
            already_correct += 1
            log(verbosity, "verbose", f"  PLACE ws={target_ws:<6} {label}")
        else:
            moved += 1
            log(verbosity, "normal", f"  RESTORE {current_ws_name} -> {target_ws:<6} {label}")
        if not dry_run:
            try:
                error = restore_window_to_saved_slot(conn, con, x11_id, target_ws, layouts, slot_ids, verbosity)
                if error:
                    log(verbosity, "normal", f"    error: {error}")
                    if current_ws_name != target_ws:
                        moved -= 1
                    errors += 1
            except Exception as e:
                log(verbosity, "normal", f"    exception: {e}")
                if current_ws_name != target_ws:
                    moved -= 1
                errors += 1

    if not dry_run:
        if errors == 0:
            stash_path.unlink()
            log(verbosity, "normal", "  stash cleared")
        focus_window(conn.get_tree(), focused_x11, verbosity)

    log(verbosity, "normal", "")
    summary = "would revert" if dry_run else "reverted"
    log(verbosity, "normal",
        f"{summary}: {moved} moved, {already_correct} already correct, "
        f"{not_found} gone, {errors} errors"
        + (" [dry-run]" if dry_run else ""))


# ---------------------------------------------------------------------------
# Reorganize
# ---------------------------------------------------------------------------

def reorganize(config: dict, stash_path: Path, dry_run: bool, verbosity: str, no_overflow: bool = False):
    conn = i3ipc.Connection()
    tree = conn.get_tree()

    settings          = config["settings"]
    rules             = config["rules"]
    move_floating     = settings["move_floating"]
    preserve_layout   = settings.get("preserve_layout", False)
    overflow_map      = settings["overflow_workspaces"]
    workspace_layouts = dict(settings.get("workspace_layouts", {}))

    if not dry_run and cleanup_staging_windows(conn, config, verbosity):
        tree = conn.get_tree()

    ws_to_output = {ws.name: ws.output for ws in conn.get_workspaces()}

    leaves = all_leaves(tree)
    skipped_scratchpad = len(tree.leaves()) - len(leaves)

    focused = tree.find_focused()
    focused_x11 = focused.window if focused else None

    if not dry_run:
        save_stash(tree, leaves, focused_x11, stash_path, preserve_layout=preserve_layout)
        log(verbosity, "verbose", f"  stash saved ({len(leaves)} windows) -> {stash_path}")

    matched_moved = already_correct = overflow_moved = skipped_floating = errors = 0
    unmatched = []

    # Pass 1: move windows that match a rule
    for con in leaves:
        if not move_floating and con.floating in ("user_on", "auto_on"):
            skipped_floating += 1
            log(verbosity, "verbose", f"  SKIP floating    [{con.window_class}] {con.window_title!r}")
            continue

        current_ws_name = con.workspace().name if con.workspace() else None
        output          = ws_to_output.get(current_ws_name)
        target_ws       = match_window(con, rules, output)

        if target_ws is None:
            unmatched.append((con, current_ws_name))
            continue

        if current_ws_name == target_ws:
            already_correct += 1
            log(verbosity, "verbose", f"  OK  ws={target_ws:<6} [{con.window_class}] {con.window_title!r}")
            continue

        log(verbosity, "normal", f"  MOVE {current_ws_name} -> {target_ws:<6} [{con.window_class}] {con.window_title!r}")
        matched_moved += 1
        if not dry_run:
            try:
                error = _command_failed(_move_to_workspace(con, target_ws))
                if error:
                    log(verbosity, "normal", f"    error: {error}")
                    matched_moved -= 1
                    errors += 1
            except Exception as e:
                log(verbosity, "normal", f"    exception: {e}")
                matched_moved -= 1
                errors += 1

    # Pass 2: send unmatched windows to per-output overflow workspaces,
    # sorted oldest-first by X11 window ID.
    overflow_used: set[str] = set()

    if no_overflow:
        if unmatched:
            log(verbosity, "verbose",
                f"  {len(unmatched)} unmatched window(s) left in place (--no-overflow)")
    elif unmatched and overflow_map:
        unmatched.sort(key=lambda item: item[0].window or 0)

        for con, current_ws_name in unmatched:
            output      = ws_to_output.get(current_ws_name)
            overflow_ws = overflow_map.get(output) if output else None

            if overflow_ws is None:
                log(verbosity, "verbose",
                    f"  SKIP no-overflow [{con.window_class}] {con.window_title!r} (output={output})")
                continue

            if current_ws_name == overflow_ws:
                already_correct += 1
                overflow_used.add(overflow_ws)
                log(verbosity, "verbose", f"  OK  ws={overflow_ws:<6} [{con.window_class}] {con.window_title!r}")
                continue

            log(verbosity, "normal", f"  OVFL {current_ws_name} -> {overflow_ws:<6} [{con.window_class}] {con.window_title!r}")
            overflow_moved += 1
            if not dry_run:
                try:
                    error = _command_failed(_move_to_workspace(con, overflow_ws))
                    if error:
                        log(verbosity, "normal", f"    error: {error}")
                        overflow_moved -= 1
                        errors += 1
                    else:
                        overflow_used.add(overflow_ws)
                except Exception as e:
                    log(verbosity, "normal", f"    exception: {e}")
                    overflow_moved -= 1
                    errors += 1
    elif unmatched:
        log(verbosity, "normal",
            f"  note: {len(unmatched)} unmatched window(s) left in place (no overflow_workspaces configured)")

    # Apply layouts: workspace_layouts (which includes tabbed_workspaces) plus
    # overflow workspaces that were actually used default to tabbed.
    for ws_name in overflow_used:
        workspace_layouts.setdefault(ws_name, "tabbed")

    if workspace_layouts and not dry_run:
        fresh_tree = conn.get_tree()
        for ws_name, layout in workspace_layouts.items():
            if set_workspace_layout(fresh_tree, ws_name, layout):
                log(verbosity, "verbose", f"  layout {layout} -> workspace {ws_name}")
            else:
                log(verbosity, "verbose", f"  layout {layout} skipped; workspace not found: {ws_name}")

    # Restore focus to the previously active window, following it to its new workspace.
    if not dry_run and focused_x11 is not None:
        focus_window(conn.get_tree(), focused_x11, verbosity)

    log(verbosity, "normal", "")
    summary = "would do" if dry_run else "done"
    log(verbosity, "normal",
        f"{summary}: {matched_moved} moved, {overflow_moved} to overflow, "
        f"{already_correct} already correct, {skipped_scratchpad} scratchpad, "
        f"{skipped_floating} floating-skipped, {errors} errors"
        + (" [dry-run]" if dry_run else ""))


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Sort i3 windows to assigned workspaces per config rules.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Find a window's WM_CLASS:   xprop | grep WM_CLASS   (then click the window)
Find a window's title:      xprop | grep WM_NAME
List connected outputs:     xrandr | grep ' connected'
        """,
    )
    parser.add_argument("--config", "-c", type=Path, default=DEFAULT_CONFIG,
                        metavar="PATH", help=f"config file (default: {DEFAULT_CONFIG})")
    parser.add_argument("--stash", type=Path, default=DEFAULT_STASH,
                        metavar="PATH", help=f"stash file (default: {DEFAULT_STASH})")
    parser.add_argument("--profile", "-p", metavar="NAME",
                        help="named stash profile; stash saved to ~/.cache/i3-reorganize-stash-NAME.json")
    parser.add_argument("--dry-run", "-n", action="store_true",
                        help="print what would happen without moving anything")
    parser.add_argument("--no-overflow", action="store_true",
                        help="skip sending unmatched windows to overflow workspaces")

    output_group = parser.add_mutually_exclusive_group()
    output_group.add_argument("--verbose", "-v", action="store_true",
                              help="show all windows including skipped ones")
    output_group.add_argument("--quiet", "-q", action="store_true",
                              help="suppress all output")

    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--revert",       "-r", action="store_true",
                      help="restore previous layout from stash")
    mode.add_argument("--toggle",       "-t", action="store_true",
                      help="revert if stash exists, otherwise reorganize")
    mode.add_argument("--organize",     "-o", action="store_true",
                      help="reorganize (default; overwrites any existing stash)")
    mode.add_argument("--list-windows", "-l", action="store_true",
                      help="list all windows with their rule matches (read-only)")
    mode.add_argument("--status",       "-s", action="store_true",
                      help="show stash summary (read-only)")
    mode.add_argument("--check-config", "-C", action="store_true",
                      help="validate config and print rule summary (read-only)")
    mode.add_argument("--add-rule",     "-a", action="store_true",
                      help="interactive wizard: click a window to add a rule to the config")
    args = parser.parse_args()

    verbosity = "verbose" if args.verbose else "quiet" if args.quiet else "normal"
    dry_run   = args.dry_run

    # Apply named profile to stash path.
    if args.profile:
        args.stash = args.stash.parent / f"i3-reorganize-stash-{args.profile}.json"

    # Read-only modes that don't need a full config.
    if args.status:
        show_stash_status(args.stash, verbosity)
        return

    if args.check_config:
        check_config(args.config)
        return

    if args.add_rule:
        add_rule_interactive(args.config)
        return

    # Load config (optional for revert; required for all other modes).
    config = load_config(args.config) if args.config.exists() else None
    if config:
        dry_run   = dry_run or config["settings"]["dry_run"]
        verbosity = verbosity if verbosity != "normal" else config["settings"]["verbosity"]

    if args.list_windows:
        if config is None:
            config = load_config(args.config)
        list_windows(config, verbosity)
        return

    if args.revert:
        max_age = config["settings"].get("stash_max_age_hours") if config else None
        revert(args.stash, dry_run=dry_run, verbosity=verbosity, max_age_hours=max_age)
        return

    if args.toggle:
        if args.stash.exists():
            max_age = config["settings"].get("stash_max_age_hours") if config else None
            # If stash is expired, fall through to reorganize instead of reverting.
            if max_age is not None:
                age_hours = (time.time() - args.stash.stat().st_mtime) / 3600
                if age_hours > max_age:
                    log(verbosity, "normal", f"stash expired ({age_hours:.1f}h old) — reorganizing")
                    if config is None:
                        config = load_config(args.config)
                    reorganize(config, stash_path=args.stash, dry_run=dry_run,
                               verbosity=verbosity, no_overflow=args.no_overflow)
                    return
            log(verbosity, "normal", "stash found — reverting")
            revert(args.stash, dry_run=dry_run, verbosity=verbosity, max_age_hours=max_age)
        else:
            if config is None:
                config = load_config(args.config)  # dies with helpful message if not found
            reorganize(config, stash_path=args.stash, dry_run=dry_run,
                       verbosity=verbosity, no_overflow=args.no_overflow)
        return

    if config is None:
        config = load_config(args.config)
    reorganize(config, stash_path=args.stash, dry_run=dry_run,
               verbosity=verbosity, no_overflow=args.no_overflow)


if __name__ == "__main__":
    main()
