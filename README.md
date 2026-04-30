# i3-reorganize

Unlike i3's `assign` rules which enforce placement on open, `i3-reorganize` is
on-demand — work freestyle, run it when things get chaotic, revert when done.

## Requirements

- Python 3.11+
- [i3ipc](https://github.com/altdesktop/i3ipc-python) (`pip install i3ipc`)

## Installation

```sh
git clone https://github.com/xunzhou/i3-reorg
ln -s "$PWD/i3-reorg/i3-reorganize.py" ~/.local/bin/i3-reorganize
cp i3-reorg/reorganize.toml.example ~/.config/i3/reorganize.toml
```

Edit `~/.config/i3/reorganize.toml` to define your rules, then optionally
bind the command in your i3 config:

```
bindsym $mod+ctrl+r exec --no-startup-id i3-reorganize --toggle
```

## Usage

```
i3-reorganize                   reorganize (saves stash, overwrites previous)
i3-reorganize --revert / -r     restore layout from stash
i3-reorganize --toggle / -t     revert if stash exists, else reorganize
i3-reorganize --dry-run / -n    preview without moving anything
i3-reorganize --verbose / -v    show all windows including skipped ones
i3-reorganize --config PATH     use an alternate config file
```

## Configuration

Copy `reorganize.toml.example` to `~/.config/i3/reorganize.toml` and adjust.

```toml
[settings]
move_floating     = true       # include non-scratchpad floating windows
verbosity         = "normal"   # "quiet" | "normal" | "verbose"
dry_run           = false
preserve_layout   = false      # save/restore split/tab/stack layout on revert
tabbed_workspaces = ["1", "2"] # set tabbed layout on these after reorganizing

[settings.overflow_workspaces]  # unmatched windows land here, per output
"HDMI-A-0" = "0"                # output name → workspace name

# class only
[[rules]]
class = "firefox"
workspace = "1"

# class + title (AND) — specific rules must come before broader class-only rules
[[rules]]
class = "Alacritty"
title = "^✳"
workspace = "6"

[[rules]]
class = "Alacritty"
workspace = "3"

# instance (first WM_CLASS value)
[[rules]]
instance = "slack"
workspace = "10"

# title regex only
[[rules]]
title = "Mail - Chromium$"
workspace = "2"
```

Rules are evaluated top-to-bottom; the first match wins.

When `preserve_layout = true`, the stash also stores each affected workspace's
split/tab/stack tree. Revert stages the live windows aside, loads a marked
placeholder layout with `append_layout`, moves each live window to its saved
slot by X11 window id, then removes the placeholder. This avoids class/title
swallow matching, but it is still best-effort: windows that disappeared before
revert cannot be placed back into their saved slots.

**Finding window properties:**
```sh
xprop | grep WM_CLASS    # click a window to get its class/instance
xprop | grep WM_NAME     # click a window to get its title
xrandr | grep connected  # list output names for overflow_workspaces
```
