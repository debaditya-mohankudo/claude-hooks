"""Powerline tab bar (tab_bar_style custom), with a REC marker while `mac mic` records.

MIC_STATE is written by cli-graph's mac/groups/mic.py: {pid, started, ends, device}, pid being the
recorder's. The marker needs that process alive and `ends` not long past, so a leftover file never
shows REC. It sits at the bar's right end because hooks/kitty_status.py repaints tab titles and
colours. Deployed by copying to ~/.config/kitty/, then `kitten @ load-config` TWICE: kitty 0.50 clears its
cached copy of this module only after applying the reloaded config, so one reload still runs the old code.
"""
import json
import os
import time

from kitty.boss import get_boss
from kitty.fast_data_types import Screen, add_timer
from kitty.tab_bar import (
    DrawData, ExtraData, TabBarData, as_rgb, draw_tab_with_powerline,
)

MIC_STATE = os.path.expanduser("~/.claude/mic_recording.json")
MIC_GRACE_S = 10
REC_FG, REC_BG = 0xffffff, 0xf7373f

_timer_id = None
_ticks = 0
_was_recording = False


def rec_label():
    """" ● REC 0:12 " while the mic is live, else ""."""
    try:
        with open(MIC_STATE) as f:
            state = json.load(f)
        now = time.time()
        if now > state["ends"] + MIC_GRACE_S:
            return ""
        os.kill(int(state["pid"]), 0)
        elapsed = max(0, int(now - state["started"]))
        return f" ● REC {elapsed // 60}:{elapsed % 60:02d} "
    except Exception:  # no file, half-written, recorder gone: a tab bar must never raise
        return ""


def _redraw(_timer_id):
    """Every second while recording (and once after), otherwise every fifth second."""
    global _ticks, _was_recording
    _ticks += 1
    recording = bool(rec_label())
    if recording or _was_recording or _ticks % 5 == 0:
        for tm in get_boss().all_tab_managers:
            tm.mark_tab_bar_dirty()
    _was_recording = recording


def _draw_rec(screen):
    label = rec_label()
    if not label or screen.columns < len(label):
        return
    # The cursor stays at the right edge: kitty erases from it to the end of the line afterwards.
    cursor = screen.cursor
    start = screen.columns - len(label)
    if cursor.x < start:
        cursor.bg = cursor.fg = 0
        screen.draw(" " * (start - cursor.x))
    cursor.x = start
    cursor.fg, cursor.bg, cursor.bold = as_rgb(REC_FG), as_rgb(REC_BG), True
    screen.draw(label)
    cursor.fg = cursor.bg = 0
    cursor.bold = False


def draw_tab(
    draw_data: DrawData, screen: Screen, tab: TabBarData,
    before: int, max_title_length: int, index: int, is_last: bool,
    extra_data: ExtraData,
) -> int:
    global _timer_id
    if _timer_id is None:
        _timer_id = add_timer(_redraw, 1.0, True)
    end = draw_tab_with_powerline(
        draw_data, screen, tab, before, max_title_length, index, is_last, extra_data)
    if is_last and not extra_data.for_layout:
        _draw_rec(screen)
    return end
