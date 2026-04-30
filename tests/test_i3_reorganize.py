import contextlib
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("i3_reorganize", ROOT / "i3-reorganize.py")
i3_reorganize = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(i3_reorganize)


class FakeWorkspace:
    def __init__(self, name, output="HDMI-A-0"):
        self.id = None
        self.name = name
        self.output = output
        self.commands = []
        self.nodes = []
        self.floating_nodes = []

    def command(self, command):
        self.commands.append(command)
        return []


class FakeCon:
    def __init__(self, window, workspace, window_class="App", title="Title"):
        self.id = window
        self.window = window
        self._workspace = workspace
        self.window_class = window_class
        self.window_instance = None
        self.window_title = title
        self.scratchpad_state = "none"
        self.floating = "auto_off"
        self.commands = []
        self.nodes = []
        self.floating_nodes = []
        self.type = "con"
        self.layout = "splith"
        self.border = "normal"
        self.current_border_width = 2
        self.percent = None
        self.name = title
        self.geometry = None

    def workspace(self):
        return self._workspace

    def command(self, command):
        self.commands.append(command)
        return []


class FakeTree:
    def __init__(self, leaves=None, workspaces=None, focused=None):
        self._leaves = leaves or []
        self._workspaces = workspaces or []
        self._focused = focused
        self.nodes = self._workspaces
        self.floating_nodes = []
        self.name = None
        self.id = None

    def leaves(self):
        return self._leaves

    def workspaces(self):
        return self._workspaces

    def find_focused(self):
        return self._focused

    def find_by_window(self, window):
        for con in self._leaves:
            if con.window == window:
                return con
        return None


class FakeConnection:
    def __init__(self, tree, workspaces):
        self.tree = tree
        self._workspaces = workspaces
        self.commands = []

    def get_tree(self):
        return self.tree

    def get_workspaces(self):
        return self._workspaces

    def command(self, command):
        self.commands.append(command)
        return []


class I3ReorganizeTests(unittest.TestCase):
    def test_workspace_names_are_quoted_for_i3_commands(self):
        self.assertEqual(i3_reorganize._quote_ws("1: web"), '"1: web"')
        self.assertEqual(i3_reorganize._quote_ws("dev; workspace 9"), '"dev; workspace 9"')
        self.assertEqual(i3_reorganize._quote_ws('quote " test'), '"quote \\" test"')
        self.assertEqual(i3_reorganize._quote_ws(r"path\test"), r'"path\\test"')

    def test_load_config_validates_and_compiles_title_regex(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "reorganize.toml"
            path.write_text(
                """
[settings]
verbosity = "verbose"
preserve_layout = true
tabbed_workspaces = [1, "2"]

[settings.overflow_workspaces]
"HDMI-A-0" = 9

[[rules]]
title = "^Mail"
workspace = 3
""",
                encoding="utf-8",
            )

            config = i3_reorganize.load_config(path)

        self.assertEqual(config["settings"]["overflow_workspaces"], {"HDMI-A-0": "9"})
        self.assertEqual(config["settings"]["tabbed_workspaces"], ["1", "2"])
        self.assertTrue(config["settings"]["preserve_layout"])
        self.assertEqual(config["rules"][0]["workspace"], "3")
        self.assertTrue(config["rules"][0]["_title_re"].search("Mail - Chromium"))

    def test_load_config_rejects_invalid_title_regex(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "reorganize.toml"
            path.write_text(
                """
[[rules]]
title = "["
workspace = "1"
""",
                encoding="utf-8",
            )

            err = io.StringIO()
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(err):
                i3_reorganize.load_config(path)

        self.assertIn("invalid title regex", err.getvalue())

    def test_set_workspace_tabbed_uses_exact_workspace_nodes(self):
        ws1 = FakeWorkspace("1")
        ws10 = FakeWorkspace("10")
        tree = FakeTree(workspaces=[ws10, ws1])

        self.assertTrue(i3_reorganize.set_workspace_tabbed(tree, "1"))

        self.assertEqual(ws1.commands, ["layout tabbed"])
        self.assertEqual(ws10.commands, [])

    def test_all_leaves_skips_layout_placeholders(self):
        ws1 = FakeWorkspace("1")
        real = FakeCon(100, ws1)
        placeholder = FakeCon(None, ws1, window_class=None, title=None)
        tree = FakeTree(leaves=[real, placeholder], workspaces=[ws1])

        self.assertEqual(i3_reorganize.all_leaves(tree), [real])

    def test_workspace_layouts_store_slot_order_by_window_id(self):
        ws1 = FakeWorkspace("1")
        con1 = FakeCon(100, ws1, title="shell")
        con2 = FakeCon(101, ws1, title="editor")
        split = FakeCon(None, ws1)
        split.window = None
        split.layout = "splitv"
        split.nodes = [con1, con2]
        ws1.nodes = [split]
        tree = FakeTree(leaves=[con1, con2], workspaces=[ws1])

        layouts, layout_slots = i3_reorganize.save_workspace_layout_snapshot(tree, [con1, con2])

        self.assertIn("1", layouts)
        self.assertIn('"layout": "splitv"', layouts["1"])
        self.assertIn('"id": "^$"', layouts["1"])
        self.assertEqual(layout_slots, {"1": [100, 101]})

    def test_save_stash_can_include_workspace_layouts(self):
        ws1 = FakeWorkspace("1")
        con1 = FakeCon(100, ws1)
        ws1.nodes = [con1]
        tree = FakeTree(leaves=[con1], workspaces=[ws1])

        with tempfile.TemporaryDirectory() as tmp:
            stash = Path(tmp) / "stash.json"
            i3_reorganize.save_stash(tree, [con1], 100, stash, preserve_layout=True)
            data = json.loads(stash.read_text(encoding="utf-8"))

        self.assertEqual(list(data["layouts"]), ["1"])
        self.assertEqual(data["layout_format"], "ordered_slots_v1")
        self.assertEqual(data["layout_slots"], {"1": [100]})

    def test_restore_saved_layouts_calls_append_layout(self):
        conn = FakeConnection(FakeTree(), [])

        errors = i3_reorganize.restore_saved_layouts(conn, {"1: web": "{}"}, {}, dry_run=False, verbosity="quiet")

        self.assertEqual(errors, 0)
        self.assertIn('workspace "1: web"; append_layout ', conn.commands[0])

    def test_layout_revert_moves_window_to_marked_slot_and_removes_placeholder(self):
        ws1 = FakeWorkspace("1")
        staging = FakeWorkspace("__stage")
        con = FakeCon(100, staging, window_class="Foo", title="Title")
        placeholder = FakeCon(None, ws1, window_class=None, title="__i3_reorg_slot_100")
        placeholder.id = 200
        placeholder.name = "__i3_reorg_slot_100"
        ws1.nodes = [placeholder]
        tree = FakeTree(leaves=[con], workspaces=[ws1, staging], focused=con)
        conn = FakeConnection(tree, [ws1, staging])
        original_connection = i3_reorganize.i3ipc.Connection
        i3_reorganize.i3ipc.Connection = lambda: conn

        with tempfile.TemporaryDirectory() as tmp:
            stash = Path(tmp) / "stash.json"
            stash.write_text(
                json.dumps({
                    "focused_window": 100,
                    "layout_format": "ordered_slots_v1",
                    "layouts": {"1": "{}\n"},
                    "layout_slots": {"1": [100]},
                    "windows": [{
                        "window": 100,
                        "workspace": "1",
                        "window_class": "Foo",
                        "window_title": "Title",
                    }],
                }),
                encoding="utf-8",
            )

            try:
                i3_reorganize.revert(stash, dry_run=False, verbosity="quiet")
            finally:
                i3_reorganize.i3ipc.Connection = original_connection

        self.assertIn("move container to workspace \"i3_reorganize_restore_", con.commands[0])
        self.assertEqual(con.commands[1], 'move container to workspace "1"')
        self.assertEqual(con.commands[2], "swap container with con_id 200")
        self.assertTrue(any("[con_id=200] kill" == cmd for cmd in conn.commands))

    def test_layout_revert_uses_non_internal_staging_workspace(self):
        ws1 = FakeWorkspace("1")
        con = FakeCon(100, ws1, window_class="Foo", title="Title")
        tree = FakeTree(leaves=[con], workspaces=[ws1], focused=con)

        i3_reorganize.stage_windows_for_layout_restore(tree, [{
            "window": 100,
            "workspace": "1",
        }], "i3_reorganize_restore_123", "quiet")

        self.assertEqual(con.commands[0], 'move container to workspace "i3_reorganize_restore_123"')

    def test_cleanup_staging_windows_uses_normal_rules_before_stashing(self):
        staging = FakeWorkspace("i3_reorganize_restore_123")
        con = FakeCon(100, staging, window_class="Alacritty", title="shell")
        tree = FakeTree(leaves=[con], workspaces=[staging], focused=con)
        conn = FakeConnection(tree, [staging])
        config = {
            "settings": {
                "overflow_workspaces": {},
            },
            "rules": [{"class": "Alacritty", "workspace": "3"}],
        }

        changed = i3_reorganize.cleanup_staging_windows(conn, config, "quiet")

        self.assertTrue(changed)
        self.assertEqual(con.commands, ['move container to workspace "3"'])

    def test_layout_slot_ids_accepts_placeholder_leaves_with_window_ids(self):
        ws1 = FakeWorkspace("1")
        placeholder = FakeCon(999, ws1, window_class="Placeholder", title="placeholder")
        placeholder.id = 200
        ws1.nodes = [placeholder]
        tree = FakeTree(leaves=[placeholder], workspaces=[ws1])

        slots = i3_reorganize.layout_slot_ids(tree, {"1": [100]})

        self.assertEqual(slots, {100: 200})

    def test_layout_revert_places_already_correct_windows_into_marked_slots(self):
        ws1 = FakeWorkspace("1")
        con = FakeCon(100, ws1, window_class="Foo", title="Title")
        placeholder = FakeCon(None, ws1, window_class=None, title="__i3_reorg_slot_100")
        placeholder.id = 200
        placeholder.name = "__i3_reorg_slot_100"
        ws1.nodes = [placeholder]
        tree = FakeTree(leaves=[con], workspaces=[ws1], focused=con)
        conn = FakeConnection(tree, [ws1])
        original_connection = i3_reorganize.i3ipc.Connection
        i3_reorganize.i3ipc.Connection = lambda: conn

        with tempfile.TemporaryDirectory() as tmp:
            stash = Path(tmp) / "stash.json"
            stash.write_text(
                json.dumps({
                    "focused_window": 100,
                    "layout_format": "ordered_slots_v1",
                    "layouts": {"1": "{}\n"},
                    "layout_slots": {"1": [100]},
                    "windows": [{
                        "window": 100,
                        "workspace": "1",
                        "window_class": "Foo",
                        "window_title": "Title",
                    }],
                }),
                encoding="utf-8",
            )

            try:
                i3_reorganize.revert(stash, dry_run=False, verbosity="quiet")
            finally:
                i3_reorganize.i3ipc.Connection = original_connection

        self.assertIn("swap container with con_id 200", con.commands)

    def test_reorganize_dry_run_counts_planned_moves_without_commands(self):
        ws1 = FakeWorkspace("1")
        con = FakeCon(100, ws1, window_class="Foo", title="Title")
        tree = FakeTree(leaves=[con], workspaces=[ws1], focused=con)
        original_connection = i3_reorganize.i3ipc.Connection
        i3_reorganize.i3ipc.Connection = lambda: FakeConnection(tree, [ws1])
        config = {
            "settings": {
                "move_floating": True,
                "overflow_workspaces": {},
                "tabbed_workspaces": [],
            },
            "rules": [{"class": "Foo", "workspace": "2"}],
        }

        try:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                i3_reorganize.reorganize(config, Path("/tmp/no-stash.json"), dry_run=True, verbosity="normal")
        finally:
            i3_reorganize.i3ipc.Connection = original_connection

        self.assertIn("would do: 1 moved", out.getvalue())
        self.assertEqual(con.commands, [])

    def test_revert_dry_run_counts_planned_moves_without_commands(self):
        ws1 = FakeWorkspace("1")
        con = FakeCon(100, ws1, window_class="Foo", title="Title")
        tree = FakeTree(leaves=[con], workspaces=[ws1], focused=con)
        original_connection = i3_reorganize.i3ipc.Connection
        i3_reorganize.i3ipc.Connection = lambda: FakeConnection(tree, [ws1])

        with tempfile.TemporaryDirectory() as tmp:
            stash = Path(tmp) / "stash.json"
            stash.write_text(
                json.dumps({
                    "focused_window": 100,
                    "windows": [{
                        "window": 100,
                        "workspace": "2",
                        "window_class": "Foo",
                        "window_title": "Title",
                    }],
                }),
                encoding="utf-8",
            )

            try:
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    i3_reorganize.revert(stash, dry_run=True, verbosity="normal")
            finally:
                i3_reorganize.i3ipc.Connection = original_connection

        self.assertIn("would revert: 1 moved", out.getvalue())
        self.assertEqual(con.commands, [])


if __name__ == "__main__":
    unittest.main()
