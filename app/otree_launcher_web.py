#!/usr/bin/env python3
"""oTree Lab Launcher: web-tech front end.

This is the re-skin of ``otree_lab_launcher.py``. Every button is HTML/CSS/JS
(``web/index.html``), but the real work (picking folders, validating the project,
saving configs, resetting the database and starting ``otree prodserver``) is done
here in Python, so the app keeps the full filesystem and process powers a browser
tab can never have.

    Web tech for the looks, a native Python process for the powers.

BROWSER MODE IS THE DEFAULT on every platform (v1.1.0): the UI is served over a
tiny standard-library HTTP server and opened in the operator's DEFAULT BROWSER.
That path uses ONLY the Python standard library (plus ``otree_core``) -- no
pywebview, no pythonnet, no pyobjc -- so it runs on any Python and never has to
build the heavy, fragile native GUI wheels that fail on macOS Python 3.12. Run
it with just::

    python otree_launcher_web.py

A native desktop window (pywebview) is an OPTIONAL opt-in via ``--window`` (or
``--pywebview``); it is never required, and if pywebview is not installed the
launcher falls back to browser mode automatically.

The pure logic (config model, DATABASE_URL, seat files, resetdb/prodserver
commands, the settings.py block, presets storage) is imported unchanged from
``otree_lab_launcher.py``; this file only wires that logic to the web UI.
"""

from __future__ import annotations

import copy
import functools
import getpass
import json
import logging
import os
import socket
import subprocess
import sys
import threading
import time
import traceback

import otree_core as core

HERE = os.path.dirname(os.path.abspath(__file__))
INDEX_HTML = os.path.join(HERE, "web", "index.html")

# Browser-mode self-shutdown timing. The open page POSTs /api/heartbeat every
# ~HEARTBEAT_INTERVAL_MS ms, always carrying the tab's document.hidden state.
#
# The PRIMARY real-close signal is a navigator.sendBeacon to /api/quit (fired on
# pagehide only: beforeunload may still be cancelled by the person), which shuts the server down INSTANTLY on an actual close.
# The heartbeat watchdog is only a GENEROUS FALLBACK for a crash / sleep / lost
# network: HEARTBEAT_TIMEOUT is deliberately well ABOVE browser background-tab
# timer throttling (~60s, not a few seconds) so a backgrounded-but-open tab -- whose
# heartbeats the browser throttles -- is NEVER falsely killed. In addition, the
# watchdog does not fire at all while the tab reports itself hidden (see
# BrowserBridge._heartbeat_watchdog): a hidden tab is expected to be throttled.
# The interval constant is exported so the served page and the watchdog stay in step.
# The beacon only starts CLOSE_GRACE_SECONDS: pagehide also fires on a reload or on a typed
# address, and a new page load or beat calls it off.
CLOSE_GRACE_SECONDS = 10.0
HEARTBEAT_INTERVAL_MS = 1500
HEARTBEAT_TIMEOUT = 60.0
HEARTBEAT_CHECK_INTERVAL = 1.5
# NOTE: the in-app updater is NOTIFY-ONLY (git pull, then ask the operator to quit
# and reopen). It does NOT self-relaunch: a self-spawned child is not attached to
# the macOS GUI (Aqua/WindowServer) session, so the reopened instance is half-dead
# (native Browse dialog will not open, cannot launch a study). See run_git_pull and
# _ai/auto_update.md. The old self-relaunch machinery (RELAUNCH_* constants,
# spawn_new_launcher, the hand-off watcher) was removed with that decision.

# WebView devtools are a security exposure (they run JS against the privileged
# js_api), so they are OFF unless this env var is explicitly set to a truthy
# value. Debugging on a dev machine: set OTREE_LAB_LAUNCHER_DEBUG=1.
DEBUG_ENV_VAR = "OTREE_LAB_LAUNCHER_DEBUG"


def webview_debug_enabled(env=None):
    """True only when the debug opt-in env var is set to a truthy value.

    Truthy means "1", "true", "yes" or "on" (case-insensitive); anything else
    (including unset or "0") is False, so the shipped launcher never opens
    devtools by accident.
    """
    env = os.environ if env is None else env
    value = str(env.get(DEBUG_ENV_VAR, "")).strip().lower()
    return value in ("1", "true", "yes", "on")

# ---------------------------------------------------------------------------
# Diagnostics. On Windows the pywebview console shows nothing, so we tee a full
# log to data/web_launcher.log: startup, every Api method entry/exit, and any
# exception with traceback. Julian reads this file after clicking a button. The
# log lives in the app's data/ folder like everything else the launcher writes.
# ---------------------------------------------------------------------------

LOG_DIR = core.data_dir()
LOG_PATH = os.path.join(LOG_DIR, "web_launcher.log")

# On Windows the windowless launcher runs under pythonw.exe (no console), so
# stdout/stderr are None and a startup crash would be invisible. Point them at
# the crash log before anything else (in particular before the StreamHandler
# below captures sys.stderr). A normal console run, where the streams already
# exist, is left untouched. The log lives in data/, falling back to the user's
# home folder only if data/ cannot be created or written.
def _resolve_crash_log_path():
    data_target = os.path.join(core.data_dir(), "otree-lab-launcher.log")
    try:
        os.makedirs(core.data_dir(), exist_ok=True)
        with open(data_target, "a", encoding="utf-8"):
            pass
        return data_target
    except OSError:
        return os.path.join(os.path.expanduser("~"), "otree-lab-launcher.log")


CRASH_LOG_PATH = _resolve_crash_log_path()


class _NullStream(object):
    """A no-op stdout/stderr used only as a last resort, when running under
    pythonw (no console, so the real streams are None) AND the crash log cannot
    be opened. It swallows every write so that ``sys.stdout``/``sys.stderr`` are
    never None -- otherwise a plain ``sys.stderr.write(...)`` later in startup
    (e.g. in run_browser) would raise AttributeError and kill the windowless
    launcher before anything appeared."""

    def write(self, *_a, **_k):
        return 0

    def flush(self):
        pass


def _install_crash_log():
    if sys.stdout is not None and sys.stderr is not None:
        return
    # pythonw gives no console, so the missing stream(s) are None. Point them at
    # the crash log if we can; if even that fails, use an inert sink so the
    # streams are guaranteed non-None (no AttributeError on a later write).
    try:
        stream = open(CRASH_LOG_PATH, "a", buffering=1, encoding="utf-8")
    except OSError:
        stream = _NullStream()
    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream


def _log_startup_crash(exc):
    try:
        with open(CRASH_LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write("\n" + "=" * 60 + "\n")
            fh.write("otree_launcher_web startup crash %s\n"
                     % time.strftime("%Y-%m-%d %H:%M:%S"))
            traceback.print_exception(type(exc), exc, exc.__traceback__, file=fh)
    except OSError:
        pass


_install_crash_log()


def _setup_logging():
    logger = logging.getLogger("otree_web")
    logger.setLevel(logging.DEBUG)
    if logger.handlers:
        return logger
    fmt = logging.Formatter("%(asctime)s %(levelname)s [%(threadName)s] %(message)s")
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        fh = logging.FileHandler(LOG_PATH, encoding="utf-8")
        fh.setFormatter(fmt)
        logger.addHandler(fh)
    except OSError:
        pass
    # Also echo to stderr, so a visible terminal shows the same lines. The FILE
    # handler above always keeps the full DEBUG log; the console is quiet by
    # DEFAULT (WARNING and up, so the terminal is not flooded with DEBUG http
    # logs and per-heartbeat lines) and only goes verbose (DEBUG) when the debug
    # opt-in env var OTREE_LAB_LAUNCHER_DEBUG is truthy -- that is what the
    # debug_ launcher scripts set.
    sh = logging.StreamHandler(sys.stderr)
    sh.setFormatter(fmt)
    sh.setLevel(logging.DEBUG if webview_debug_enabled() else logging.WARNING)
    logger.addHandler(sh)
    return logger


LOG = _setup_logging()


def _close_logging():
    """Close and detach the launcher's file log handler(s).

    Called on a clean shutdown so the launcher does not keep an open handle on
    ``data/web_launcher.log``. On Windows an open file handle blocks deleting the
    ``data/`` folder, so releasing it lets the operator delete the folder once
    the launcher has closed. Fail-soft: any error is swallowed."""
    for handler in list(LOG.handlers):
        if isinstance(handler, logging.FileHandler):
            try:
                handler.close()
            except Exception:
                pass
            try:
                LOG.removeHandler(handler)
            except Exception:
                pass

# The value an Api method returns if its body raises. Returning *something*
# JSON-serializable is what keeps the JS promise from hanging forever (a hung
# promise is indistinguishable from a frozen UI on EdgeChromium).
_SAFE_ERROR = {"ok": False, "error": True,
               "message": "Internal launcher error. See data/web_launcher.log."}


def api_call(fn):
    """Wrap a JS-invoked Api method: log entry/exit, and never raise into the
    WebView bridge. Method names are logged, but NOT their arguments (the field
    dicts carry admin/db passwords). On any exception the traceback goes to the
    log and a safe JSON value is returned so the caller's promise resolves.

    The enter/exit lines are INFO for normal methods but DEBUG for ``heartbeat``:
    the page beats every ~1.5s, so logging those at INFO would spam the console.
    They still land in the DEBUG file log.
    """
    log_level = logging.DEBUG if fn.__name__ == "heartbeat" else logging.INFO

    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        LOG.log(log_level, "Api.%s: enter", fn.__name__)
        try:
            result = fn(self, *args, **kwargs)
            LOG.log(log_level, "Api.%s: exit ok", fn.__name__)
            return result
        except Exception:
            LOG.exception("Api.%s: EXCEPTION", fn.__name__)
            return dict(_SAFE_ERROR)
    return wrapper


# ---------------------------------------------------------------------------
# Turning a form's field dict into a config the logic layer understands
# ---------------------------------------------------------------------------


def _ui_text():
    """UI wording that core owns, for the page (the JS keeps a fallback copy of
    each so the static preview reads the same)."""
    return {
        # Additional services (2026-10-30).
        "services_card": core.SERVICES_CARD_TITLE,
        "timeline_title": core.TIMELINE_TITLE,
        "timeline_reorder": core.TIMELINE_REORDER_LABEL,
        "timeline_reorder_done": core.TIMELINE_REORDER_DONE_LABEL,
        "timeline_available": core.TIMELINE_AVAILABLE_TITLE,
        "timeline_available_none": core.TIMELINE_AVAILABLE_NONE,
        "scripts_card": core.SCRIPTS_CARD_TITLE,
        "script_add": core.SCRIPT_ADD_LABEL,
        "own_script_edit": core.OWN_SCRIPT_EDIT_TITLE,
        "dashboard_sent_logged_in": core.DASHBOARD_SENT_LOGGED_IN,
        "dashboard_sent_login_page": core.DASHBOARD_SENT_LOGIN_PAGE,
        "script_add_own": core.SCRIPT_ADD_OWN_LABEL,
        "script_add": core.SCRIPT_ADD_LABEL,
        "website_add": core.WEBSITE_ADD_LABEL,
        "script_show": core.SCRIPT_SHOW_LABEL,
        "script_hide": core.SCRIPT_HIDE_LABEL,
        "timeline_copy_link": core.TIMELINE_COPY_LINK_LABEL,
        "timeline_copied": core.TIMELINE_COPIED_LABEL,
        "project_missing_line": core.PROJECT_MISSING_LINE,
        "project_missing_short": core.PROJECT_MISSING_SHORT,
        "project_missing_tip": core.PROJECT_MISSING_TIP,
        "project_choose_first": core.PROJECT_CHOOSE_FIRST_TIP,
        "undo": core.UNDO_LABEL,
        "undo_seconds": core.UNDO_NOTICE_SECONDS,
        "undo_deleted": core.UNDO_DELETED_NOTICE,
        "undo_replaced": core.UNDO_REPLACED_NOTICE,
        "open_website": core.OPEN_WEBSITE_LABEL,
        "open_website_tip": core.OPEN_WEBSITE_TIP,
        "try_script": core.TRY_SCRIPT_LABEL,
        "lab_env_add_own": core.LAB_ENV_ADD_OWN_LABEL,
        "lab_env_add_own_tip": core.LAB_ENV_ADD_OWN_TIP,
        "browser_gone_title": core.BROWSER_MODE_GONE_TITLE,
        "browser_gone_text": core.BROWSER_MODE_GONE_TEXT,
        "address_show": core.ADDRESS_SHOW_LABEL,
        "address_hide": core.ADDRESS_HIDE_LABEL,
        "local_changes_block_parts": list(core.LOCAL_CHANGES_BLOCK_PARTS),
        "local_changes_block_link_tip": core.LOCAL_CHANGES_BLOCK_LINK_TIP,
        "website_add_own": core.WEBSITE_ADD_OWN_LABEL,
        "script_include": core.SCRIPT_INCLUDE_LABEL,
        "script_hidden": core.SCRIPT_HIDDEN_LABEL,
        "script_hidden_short": core.SCRIPT_HIDDEN_SHORT,
        "script_text": core.SCRIPT_TEXT_LABEL,
        "script_position": core.SCRIPT_POSITION_LABEL,
        "script_wait": core.SCRIPT_WAIT_LABEL,
        "script_port": core.SCRIPT_PORT_LABEL,
        "script_positions": [list(item) for item in core.SCRIPT_POSITIONS],
        "script_wait_options": [list(item) for item in core.SCRIPT_WAIT_OPTIONS],
        "script_delete_confirm": core.SCRIPT_DELETE_CONFIRM,
        "report_title": core.LAUNCH_REPORT_TITLE,
        "services_section": core.OPENS_ON_LAUNCH_TITLE,
        "opens_group_admin": core.OPENS_GROUP_ADMIN,
        "opens_group_lab": core.OPENS_GROUP_LAB,
        "opens_group_own": core.OPENS_GROUP_OWN,
        "services_advanced": core.SERVICES_ADVANCED_LABEL,
        "port_pill": core.LAUNCH_PORT_PILL,
        "port_tag_lab": core.LAUNCH_PORT_TAG_LAB,
        "port_tag_default": core.LAUNCH_PORT_TAG_DEFAULT,
        "port_tag_own": core.LAUNCH_PORT_TAG_OWN,
        "port_reset": core.LAUNCH_PORT_RESET,
        "port_hint": core.LAUNCH_PORT_HINT,
        "port_invalid": core.LAUNCH_PORT_INVALID_MESSAGE,
        "lab_port_label": core.LAB_PORT_LABEL,
        "lab_port_hint": core.LAB_PORT_HINT,
        "service_include": core.SERVICE_INCLUDE_LABEL,
        "service_default_tag": core.SERVICE_DEFAULT_TAG,
        "service_reset": core.SERVICE_RESET_LABEL,
        "service_add": core.SERVICE_ADD_LABEL,
        "service_add_own": core.SERVICE_ADD_OWN_LABEL,
        "services_no_lab": core.SERVICES_NO_LAB_TEXT,
        "service_delete_confirm": core.SERVICE_DELETE_CONFIRM,
        "activity_log_button": core.ACTIVITY_LOG_BUTTON_LABEL,
        "no_project": core.NO_PROJECT_TEXT,
        "no_project_github": core.NO_PROJECT_GITHUB_TEXT,
        "pg_blank_password_hint": core.PG_BLANK_PASSWORD_HINT,
        "pg_new_user_password_hint": core.PG_NEW_USER_PASSWORD_HINT,
        "admin_login_note": core.ADMIN_LOGIN_NOTE,
        "admin_login_missing": core.ADMIN_LOGIN_MISSING,
        "github_login_action": core.GITHUB_LOGIN_ACTION_LABEL,
        "github_login_title": core.GITHUB_LOGIN_DIALOG_TITLE,
        "github_login_save_retry": core.GITHUB_LOGIN_SAVE_RETRY_LABEL,
        "clone_researcher_missing": core.CLONE_RESEARCHER_MISSING,
        "clone_history_link": core.CLONE_HISTORY_LINK_LABEL,
        "clone_history_empty": core.CLONE_HISTORY_EMPTY_TEXT,
        "clone_folder_missing": core.CLONE_FOLDER_MISSING_TEXT,
        "github_add_token": core.GITHUB_ADD_TOKEN_LABEL,
        "github_delete_token": core.GITHUB_DELETE_TOKEN_LABEL,
        "github_token_name_label": core.GITHUB_TOKEN_NAME_LABEL,
        "github_token_name_placeholder": core.GITHUB_TOKEN_NAME_PLACEHOLDER,
        "github_token_name_button": core.GITHUB_TOKEN_NAME_BUTTON,
        "github_token_name_prompt": core.GITHUB_TOKEN_NAME_PROMPT,
        "github_token_name_max": core.GITHUB_TOKEN_NAME_MAX,
        "github_tokens_row": core.GITHUB_TOKENS_ROW_LABEL,
        "github_no_tokens": core.GITHUB_NO_TOKENS_TEXT,
        "github_who_label": core.GITHUB_WHO_LABEL,
        "github_who_missing": core.GITHUB_TOKEN_WHO_MISSING,
        "github_token_link": core.GITHUB_TOKEN_LINK_LABEL,
        "github_login_note": core.GITHUB_LOGIN_DIALOG_NOTE,
        "github_login_prompt": core.GITHUB_LOGIN_DIALOG_PROMPT,
        "github_login_missing": core.GITHUB_LOGIN_MISSING_MESSAGE,
        "github_platform_note": core.github_platform_note(),
        # The study update check / Git pull wording (core owns it).
        "git_pull_button": core.GIT_PULL_BUTTON_LABEL,
        "git_update_action": core.GIT_UPDATE_ACTION_LABEL,
        "git_fresh_copy": core.GIT_FRESH_COPY_LABEL,
        # The launcher's own update.
        "update_check": core.UPDATE_CHECK_LABEL,
        "update_discard": core.UPDATE_DISCARD_LABEL,
        # UX simplification: the one label for the append-block action, the
        # info-tip texts (core.UI_TIPS) and a few shared sentences.
        "get_ready_label": core.GET_READY_LABEL,
        # The participant-link check after a launch (2026-11-02).
        "link_check_running": core.LINK_CHECK_RUNNING_TEXT,
        "tips": dict(core.UI_TIPS),
        "seat_file_missing": core.SEAT_FILE_MISSING_WARNING,
        # Main page pass 2: the header subline words and the Quit action.
        "quit_launcher": core.QUIT_LAUNCHER_LABEL,
        "quit_launcher_note": core.QUIT_LAUNCHER_NOTE,
        "launch_history": core.LAUNCH_HISTORY_LABEL,
        "launch_history_button": core.LAUNCH_HISTORY_BUTTON_LABEL,
        "deleted_configs": core.DELETED_CONFIGS_LABEL,
        "deleted_configs_empty": core.DELETED_CONFIGS_EMPTY,
        "deleted_recover": core.DELETED_RECOVER_LABEL,
        "delete_confirm": core.DELETE_CONFIRM_TEXT,
        "view_block_link": core.VIEW_BLOCK_LINK_LABEL,
        # Remove lab support block + the branch selector (2026-11-09).
        "remove_block": core.REMOVE_BLOCK_LABEL,
        "remove_block_title": core.REMOVE_BLOCK_TITLE,
        "remove_block_text": core.REMOVE_BLOCK_TEXT,
        "remove_block_done": core.REMOVE_BLOCK_DONE_TEXT,
        "branch_switch_label": core.BRANCH_SWITCH_LABEL,
        "branch_row": core.BRANCH_ROW_LABEL,
        "check_branches": core.CHECK_BRANCHES_LABEL,
        "checking_branches": core.CHECKING_BRANCHES_LABEL,
        "branch_switch_button": core.BRANCH_SWITCH_BUTTON_LABEL,
        "branch_current": core.BRANCH_CURRENT_MARK,
        "branch_default": core.BRANCH_DEFAULT_MARK,
        "branch_switch_title": core.BRANCH_SWITCH_TITLE,
        "unsaved_changes": core.UNSAVED_CHANGES_TEXT,
        "unsaved_settings": core.UNSAVED_SETTINGS_TITLE,
        # Saving a config: the words the page needs before it has asked Python.
        "save_config_label": core.SAVE_CONFIG_LABEL,
        "launch_plain": core.LAUNCH_PLAIN_LABEL,
        "launch_anyway": core.LAUNCH_ANYWAY_LABEL,
        "save_name_label": core.SAVE_NAME_LABEL,
        "save_researcher_label": core.SAVE_RESEARCHER_LABEL,
        "save_replace_hint": core.SAVE_REPLACE_RESEARCHER_HINT,
        "shortcut_needs_save": core.SHORTCUT_NEEDS_SAVE_LEAD,
        "shortcut_saved": core.SAVE_ROW_SHORTCUT_SAVED,
        "config_history": core.CONFIG_HISTORY_LABEL,
        "config_history_note": core.CONFIG_HISTORY_NOTE,
        "config_history_empty": core.CONFIG_HISTORY_EMPTY,
        "tools": core.launch_tools_ui_text(),
        "seat_pick": core.seat_pick_ui_text(),
        "env_vars": core.env_vars_ui_text(),
        "advanced": core.advanced_ui_text(),
    }


def fields_to_config(fields):
    """Merge a partial field dict from the UI onto the defaults and normalize."""
    cfg = dict(core.DEFAULT_CONFIG)
    for key in core.FIELD_KEYS:
        if key in fields and fields[key] is not None:
            cfg[key] = fields[key]
    if fields.get(core.PORT_OVERRIDE_KEY) is not None:
        cfg[core.PORT_OVERRIDE_KEY] = fields[core.PORT_OVERRIDE_KEY]
    return core.normalize_config(cfg)


def project_status(path):
    """Validation summary for a project path, in the shape the UI wants."""
    level, message = core.validate_project(path)
    name = os.path.basename(os.path.normpath(path)) if path else ""
    apps = core.find_app_packages(path) if path and os.path.isdir(path) else []
    # A valid project (2026-10-28): the page shows a green tick + the bold green
    # headline ("oTree project with N app packages"), and `apps_line` (the app
    # names, title-cased) on its own muted line below. Core words both; the Tk
    # face renders the same two lines. core.validate_project keeps the
    # parenthetical form for the activity log.
    apps_line = ""
    app_names = []
    if level == "ok" and apps:
        message = core.project_ok_headline(len(apps))
        apps_line = core.project_ok_apps_line(apps)
        app_names = core.project_ok_app_names(apps)      # one pill each on the page
    # Who added this folder through the GitHub dialog (this computer's clone
    # log): "added by Julian" after the folder name, the details in its tip.
    # Empty for a folder picked with Browse or a pasted path.
    added = core.project_added_by(path) if path else {"line": "", "tip": ""}
    return {"level": level, "message": message, "name": name, "apps": apps,
            "apps_line": apps_line, "app_names": app_names,
            "added_by": added["line"], "added_by_tip": added["tip"],
            # Whether the Git pull button applies to this folder (a git working
            # tree that is not the launcher's own; since 2026-10-01 whatever the
            # GitHub Organisation Sync setting): the page hides the button for a
            # plain folder.
            "is_repo": _study_is_git_repo(path),
            # Which branch the folder is on, read locally (2026-11-09): the page shows
            # core's note when it is not the default branch, and the branch selector
            # when the lab allows switching.
            "branch": core.study_branch_info(path),
            "missing": core.project_folder_missing(path)}


def _github_sync_on():
    try:
        return bool(core.load_github_sync().get("enabled"))
    except Exception:
        return False


def _study_is_git_repo(path):
    """True when ``path`` is a study folder git can act on. Cheap and local: no
    network. The launcher's own folder never counts. (Not tied to GitHub
    Organisation Sync: that setting only shows the clone button.)"""
    path = str(path or "").strip()
    if not path or not os.path.isdir(path):
        return False
    try:
        return bool(core.is_git_repo(path)) and not core._is_launcher_folder(path)
    except Exception:
        return False


def _db_row(entry):
    """One database for a picker / Lab Settings list, with its grey host note
    ("" for localhost), warn-coloured location warning and default tag. The
    "created on" line rides along only for the Edit dialog; lists never show it."""
    return dict(entry, host_note=core.database_host_note(entry),
                created_on_line=core.database_created_on_line(entry),
                location_warning=core.database_location_warning(entry),
                location_note=core.database_location_note(entry),
                is_default=bool(entry.get("is_default")))


def _db_rows(entries):
    return [_db_row(e) for e in (entries or [])]


def _lab_rows(presets):
    """Lab-settings table rows (every lab, shown and hidden), in stored order.

    Soft-deleted presets are skipped, so a deleted lab vanishes from the
    settings table while staying in the store JSON (core.soft_delete_lab_preset).
    """
    return [{"id": p["id"], "name": p["name"], "ip": p["ip"],
             "seats": p["seats"], "display": p["display"], "cols": p.get("cols", 0),
             "default_room": p["default_room"], "shortcut_label": p["shortcut_label"],
             "default_port": p["default_port"],
             # The lab's additional services (Settings -> Additional services).
             # Each with ``state``: its For staff choice (core.staff_state).
             "services": [dict(s, state=core.staff_state(s))
                          for s in core.normalize_lab_services(p.get(core.SERVICES_KEY))],
             # The lab's launch scripts.
             "scripts": [dict(s, state=core.staff_state(s))
                         for s in core.normalize_lab_scripts(p.get(core.LAB_SCRIPTS_KEY))],
             # Its environment variables, built-in suggestions included.
             "env_vars": core.lab_env_var_rows(p),
             # The two built-in values (the former tools) and what staff may add.
             "tools": core.lab_tool_rows(p),
             "scripts_add_own": p.get(core.LAB_SCRIPTS_ADD_OWN_KEY, True) is not False,
             "services_add_own": p.get(core.LAB_SERVICES_ADD_OWN_KEY, True) is not False,
             core.LAB_ENV_ADD_OWN_KEY: bool(p.get(core.LAB_ENV_ADD_OWN_KEY))}
            for p in presets if not p.get("deleted")]


def _lab_tiles(presets, config_lab=None):
    """The lab selector tiles for a config, with their seat maps.

    Every DISPLAYED preset, PLUS the given config's own saved lab even when it
    is hidden (``config_lab``) -- so a config saved on a now-hidden lab keeps a
    tile for it (core.lab_options_for_config). With no ``config_lab`` this is
    exactly the displayed labs, unchanged."""
    return [{"id": p["id"], "name": p["name"], "host": p["ip"],
             "seats": p["seats"], "map": p["map"], "default_port": p["default_port"],
             "default_room": p["default_room"], "shortcut_label": p["shortcut_label"]}
            for p in core.lab_options_for_config(presets, config_lab)]


def preset_row(preset):
    cfg = core.normalize_config(preset)
    project_path = (cfg.get("project_path") or "").strip()
    folder = os.path.basename(os.path.normpath(project_path)) if project_path else ""
    builtin = core.is_builtin(preset)
    return {
        "name": preset.get("name", ""),
        # The built-in Lab default is a launch TEMPLATE, never a saved config, so
        # it NEVER shows a run time (Job 2) -- only researcher configs do.
        "when": "" if builtin else core.format_last_run(preset.get("last_run")),
        # Who saved it and when, for the header subline (core.saved_by_line).
        "saved": core.saved_by_line(preset),
        "author": preset.get("author", ""),
        "builtin": builtin,
        # The raw lab id; the UI derives the lab-name suffix from it at display
        # time (using the matching lab preset's name) and never stores it.
        "lab": cfg.get("lab", ""),
        # The loaded project's folder name, or "" when no project is set.
        "folder": folder,
        # The folder is gone: a faint line on the sidebar row.
        "folder_missing": (not builtin) and core.project_folder_missing(project_path),
    }


# ---------------------------------------------------------------------------
# Browser-mode native folder picker (opened ON THE SERVER MACHINE).
#
# A plain browser cannot hand a folder PATH back to the page -- that is a native
# power a browser tab never has. BUT the browser-mode HTTP server runs LOCALLY on
# the operator's own machine, so it can pop a native folder dialog here, on the
# server side, and return the chosen path over POST /api/browse_folder. That
# gives Windows users on Python 3.14 (no pywebview) a REAL Browse dialog instead
# of only pasting a path.
#
# The dialog runs in a SHORT-LIVED SUBPROCESS: a tiny helper that uses ONLY the
# standard library (tkinter.filedialog.askdirectory). It creates a hidden Tk
# root, lifts it -topmost so the dialog comes to the front, runs askdirectory(),
# prints the chosen path to stdout and exits. Running it OUT OF PROCESS sidesteps
# every tkinter-in-a-thread hazard inside the long-lived threaded HTTP server
# (Tk must own its own thread/mainloop), and the whole process is gone the moment
# the user answers. The helper is launched with the WINDOWLESS interpreter
# (pythonw.exe, derived from sys.executable) plus CREATE_NO_WINDOW so no extra
# console flashes while the GUI dialog still shows. Cancel or any error yields an
# empty path, so the UI just keeps the paste-the-path field.
# ---------------------------------------------------------------------------

# Shared helper-source fragments so every dialog (folder / custom-folder / save)
# comes to the FOREGROUND the same way. The dialog runs in a subprocess whose
# Tk window does NOT steal focus by default -- on aqua especially it opens
# BEHIND the browser -- so before showing the dialog we lift the hidden root
# -topmost, update/lift/focus_force it, and on macOS also activate THIS process
# to the front via osascript (Tk from a subprocess cannot do that itself; we use
# osascript, never pyobjc). The osascript call is wrapped so a failure never
# blocks the dialog. Afterwards we drop -topmost and destroy the root.
_DIALOG_RAISE_FRONT = (
    "try:\n"
    "    root.attributes('-topmost', True)\n"
    "    root.update()\n"
    "    root.lift()\n"
    "    root.focus_force()\n"
    "except Exception:\n"
    "    pass\n"
    "if sys.platform == 'darwin':\n"
    "    try:\n"
    "        import os as _os, subprocess as _sp\n"
    "        _sp.run(['osascript', '-e',\n"
    "            'tell application \"System Events\" to set frontmost of "
    "(first process whose unix id is %d) to true' % _os.getpid()],\n"
    "            stdout=_sp.DEVNULL, stderr=_sp.DEVNULL, timeout=5)\n"
    "    except Exception:\n"
    "        pass\n"
)

_DIALOG_DROP_FRONT = (
    "try:\n"
    "    root.attributes('-topmost', False)\n"
    "except Exception:\n"
    "    pass\n"
    "try:\n"
    "    root.destroy()\n"
    "except Exception:\n"
    "    pass\n"
)

# The helper program source, run as ``python -c``. stdlib ONLY (tkinter + sys,
# plus os/subprocess for the macOS activation): it never imports otree_core or
# any third-party module, so it runs on the barest Python. It withdraws the
# root, raises it to the FOREGROUND (see :data:`_DIALOG_RAISE_FRONT`), runs
# askdirectory(), then writes the chosen path (empty string on cancel) to stdout
# as its sole output and exits.
_FOLDER_DIALOG_HELPER = (
    "import sys\n"
    "import tkinter\n"
    "from tkinter import filedialog\n"
    "root = tkinter.Tk()\n"
    "root.withdraw()\n"
    + _DIALOG_RAISE_FRONT +
    "path = filedialog.askdirectory(title='Choose your oTree project folder')\n"
    + _DIALOG_DROP_FRONT +
    "sys.stdout.write(path or '')\n"
    "sys.stdout.flush()\n"
)


def _build_folder_dialog_helper(title, initialdir=""):
    """A stdlib-tkinter folder-picker helper source with a custom window title
    (JSON-encoded so any quote/backslash is safe). Mirrors
    :data:`_FOLDER_DIALOG_HELPER` but lets the caller name what folder to choose
    (e.g. where to save the participant-PC shortcuts) and, optionally, the folder
    the picker opens in."""
    title_lit = json.dumps(str(title or "Choose a folder"))
    if initialdir:
        title_lit += ", initialdir=%s" % json.dumps(str(initialdir))
    return (
        "import sys\n"
        "import tkinter\n"
        "from tkinter import filedialog\n"
        "root = tkinter.Tk()\n"
        "root.withdraw()\n"
        + _DIALOG_RAISE_FRONT +
        "path = filedialog.askdirectory(title=%s)\n" % title_lit +
        _DIALOG_DROP_FRONT +
        "sys.stdout.write(path or '')\n"
        "sys.stdout.flush()\n"
    )


def _pythonw_executable():
    """The windowless interpreter to run the dialog helper with, so no console
    flashes on Windows while the GUI dialog still shows.

    Derives ``pythonw.exe`` from ``sys.executable`` (``python.exe`` ->
    ``pythonw.exe``) when that file exists; otherwise returns ``sys.executable``
    unchanged (non-Windows, a frozen build, or no pythonw sitting next to
    python).
    """
    exe = sys.executable or ""
    if exe and sys.platform.startswith("win"):
        directory, name = os.path.split(exe)
        if name.lower() == "python.exe":
            candidate = os.path.join(directory, "pythonw.exe")
            if os.path.isfile(candidate):
                return candidate
    return exe


def _native_folder_dialog_subprocess(helper=None, executable=None, timeout=600):
    """Open a native folder dialog in a short-lived subprocess and return the
    chosen absolute path ("" on cancel, timeout or ANY error).

    ``helper`` / ``executable`` are injectable for tests (a fake helper that
    prints a known path -- or nothing, for cancel -- proves the plumbing without
    a real dialog); production uses the stdlib-tkinter ``_FOLDER_DIALOG_HELPER``
    on the windowless interpreter. ``core._no_window_flags`` adds CREATE_NO_WINDOW
    on Windows (0 elsewhere) so the console stays hidden while the GUI dialog
    still appears. Nothing here ever raises into the HTTP handler.
    """
    exe = executable or _pythonw_executable()
    if not exe:
        return ""
    src = _FOLDER_DIALOG_HELPER if helper is None else helper
    try:
        proc = subprocess.run(
            [exe, "-c", src],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=timeout, creationflags=core._no_window_flags())
    except Exception:
        LOG.exception("folder-dialog subprocess failed")
        return ""
    try:
        out = (proc.stdout or b"").decode("utf-8", "replace")
    except Exception:
        return ""
    # The helper writes only the path; take the last non-empty line so any stray
    # tkinter/deprecation chatter that lands on stdout is ignored.
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    return lines[-1] if lines else ""


def _build_save_dialog_helper(default_name, ext):
    """The stdlib-tkinter SAVE-dialog helper source, with the suggested filename
    and default extension embedded as JSON literals (so any quote/backslash is
    safe). Mirrors :data:`_FOLDER_DIALOG_HELPER` but calls
    ``filedialog.asksaveasfilename`` -- the browser-mode counterpart of pywebview's
    ``create_file_dialog(SAVE_DIALOG)``."""
    extension = str(ext or "")
    if extension and not extension.startswith("."):
        extension = "." + extension
    name_lit = json.dumps(str(default_name or ""))
    ext_lit = json.dumps(extension)
    label = ("Shortcut (*%s)" % extension) if extension else "All files (*.*)"
    label_lit = json.dumps(label)
    return (
        "import sys\n"
        "import tkinter\n"
        "from tkinter import filedialog\n"
        "root = tkinter.Tk()\n"
        "root.withdraw()\n"
        + _DIALOG_RAISE_FRONT +
        "ext = %s\n" % ext_lit +
        "ftypes = [(%s, ('*' + ext) if ext else '*.*'), ('All files', '*.*')]\n" % label_lit +
        "path = filedialog.asksaveasfilename(title='Save the one-click shortcut',\n"
        "    initialfile=%s, defaultextension=ext, filetypes=ftypes)\n" % name_lit +
        _DIALOG_DROP_FRONT +
        "sys.stdout.write(path or '')\n"
        "sys.stdout.flush()\n"
    )


def _native_save_dialog_subprocess(default_name, ext=".bat", helper=None,
                                   executable=None, timeout=600):
    """Open a native SAVE dialog in a short-lived subprocess; return the chosen
    absolute path ("" on cancel, timeout or ANY error).

    The browser-mode counterpart of pywebview's ``create_file_dialog(SAVE_DIALOG)``:
    the browser-mode server runs on the operator's OWN machine, so a real Save-as
    dialog can pop here even though a plain browser cannot return a path. Same
    windowless / ``-topmost`` / ``CREATE_NO_WINDOW`` treatment as
    :func:`_native_folder_dialog_subprocess`, so no console flashes on Windows.
    ``helper`` / ``executable`` are injectable for tests. Never raises into the
    HTTP handler.
    """
    exe = executable or _pythonw_executable()
    if not exe:
        return ""
    src = _build_save_dialog_helper(default_name, ext) if helper is None else helper
    try:
        proc = subprocess.run(
            [exe, "-c", src],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=timeout, creationflags=core._no_window_flags())
    except Exception:
        LOG.exception("save-dialog subprocess failed")
        return ""
    try:
        out = (proc.stdout or b"").decode("utf-8", "replace")
    except Exception:
        return ""
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    return lines[-1] if lines else ""


# ---------------------------------------------------------------------------
# The JS API: every method here is callable from the page as
# window.pywebview.api.<name>(...). Keep the returns JSON-serializable.
# ---------------------------------------------------------------------------


# The startup storage result (core.prepare_storage), set by main() BEFORE the Api
# exists, so the page can show the one-time upgrade banner, a fail-soft warning or
# the blocking "newer launcher" message.
STORAGE_RESULT = None


def _storage_summary(result):
    """The part of a core.prepare_storage result the page needs."""
    result = result or {}
    return {"ok": bool(result.get("ok", True)),
            "newer_schema": bool(result.get("newer_schema", False)),
            "message": str(result.get("message", "") or "")}


class Api(object):
    def __init__(self, store_path=None, storage=None):
        self.storage = _storage_summary(storage if storage is not None else STORAGE_RESULT)
        self.store_path = store_path or core.presets_path()
        # ONE in-process lock for every read-modify-write-save of the store
        # (self.presets / self.store_extra). The UI (js_api) methods run on the
        # WebView thread while launch / database / dialog workers run on their
        # own daemon threads and ALSO mutate-and-save the store; without this a
        # background last_run stamp and a UI "save as new" could interleave so
        # one save clobbers the other's change. Re-entrant so a helper that calls
        # another store-mutating method on the same thread does not deadlock.
        self._store_lock = threading.RLock()
        # The automatic update check: last result per project folder, and the
        # checks still running (so the pre-launch screen can give one a moment).
        self._update_lock = threading.Lock()
        self._update_status = {}
        self._update_pending = {}
        # Which token showed each repository in the clone dialog's list
        # ({org: {name_lower: label}}): a clone of a listed name skips its check.
        self._listed_repos = {}
        # Every git command the launcher runs goes into the activity log, with
        # its duration (core strips credentials). Held weakly by core.
        core.add_git_command_listener(self._log_git_command)
        self.presets, self.store_extra = core.load_store(self.store_path)
        # The saved_configs.json mtime at load, so _mutate_store can tell when ANOTHER
        # process (e.g. the headless one-click shortcut) wrote the store and merge
        # its change in before re-applying ours (cross-process lost-update guard).
        self._store_mtime = self._store_mtime_now()
        # Resolve WHICH database is the lab-shared default from the store's
        # default_database reference, so core.LAB_DB (what every DB_MODE_LAB launch
        # uses) points at the chosen database -- the setup-wizard DB by default, or
        # a custom DB promoted in Lab Settings. Mirrors the Tk app exactly.
        core.apply_default_database(self.store_extra)
        # This PC's lab (machine.json home_lab) configures the built-in
        # default's lab AND its room (from that lab's default_room). Applied in
        # memory to the built-in only; user configs are untouched. A no-op on
        # first launch (marker unset).
        core.apply_lab_marker(
            self.presets, lab_presets=core.lab_presets_from_store(self.store_extra))
        # The built-in Lab default is a launch TEMPLATE: force its last_run to
        # None on load so a stamp a previous version wrote is cleared (Job 2).
        core.clear_builtin_last_run(self.presets)
        # ...and force its project folder blank so it always opens Browse-first
        # (the launcher opens selected on the built-in every start, Job 2).
        core.clear_builtin_project_path(self.presets)
        self.presets = core.order_presets_for_display(self.presets)
        if not os.path.exists(self.store_path) and not self.storage.get("newer_schema"):
            try:
                self._mutate_store(lambda: None)
            except (OSError, core.NewerSchemaError):
                pass
        self.window = None  # set by main() once the window exists

    # -- helpers -----------------------------------------------------------

    def _mutate_store(self, mutate):
        """Serialise one read-modify-write-save of the store under the app lock.

        Holds ``self._store_lock`` across BOTH the mutation callback and the
        ``save_store`` that persists it, so no two threads can interleave their
        read-modify-write-save sequences (a lost update) and no thread can mutate
        ``self.presets`` / ``self.store_extra`` while another is serialising them
        to disk. ``mutate`` does the in-place change (and may return a value the
        caller wants); the whole store is then written atomically. Any
        ``save_store`` OSError propagates so callers can report it -- the
        in-memory mutation has still been applied.
        """
        with self._store_lock:
            # Cross-process lost-update guard: if another process wrote the store
            # since our last save, merge its change in (identity-preserving) before
            # applying ours, so a headless --run stamp is not clobbered here.
            self._reconcile_store()
            result = mutate()
            core.save_store(self.presets, self.store_extra, self.store_path)
            self._store_mtime = self._store_mtime_now()
            return result

    def _store_mtime_now(self):
        """The saved_configs.json modification time, or None when it does not exist."""
        try:
            return os.path.getmtime(self.store_path)
        except OSError:
            return None

    def _reconcile_store(self):
        """Re-read the store and merge in another process's changes when the file
        changed on disk since our last save (see core.merge_store_from_disk).
        Called under the store lock at the top of every _mutate_store."""
        current = self._store_mtime_now()
        if current is None or current == self._store_mtime:
            return
        try:
            disk_presets, disk_extra = core.load_store(self.store_path)
        except Exception:
            return
        self.presets, self.store_extra = core.merge_store_from_disk(
            self.presets, self.store_extra, disk_presets, disk_extra)
        # Keep the app-owned built-in and the live LAB_DB consistent after
        # adopting disk content (these are re-derived, never launched-from state).
        core.apply_default_database(self.store_extra)
        core.apply_lab_marker(
            self.presets, lab_presets=core.lab_presets_from_store(self.store_extra))
        core.clear_builtin_last_run(self.presets)
        core.clear_builtin_project_path(self.presets)

    def _find(self, name):
        for preset in self.presets:
            if preset.get("name") == name:
                return preset
        return None

    def _config_fields(self, preset):
        # A config saved with the lab's default room follows the lab's CURRENT
        # default room (core.follow_lab_room): the screen shows what will launch.
        preset = core.follow_lab_room(preset, core.lab_presets_from_store(self.store_extra))
        cfg = core.normalize_config(preset)
        return {key: cfg[key] for key in core.FIELD_KEYS + (core.PORT_OVERRIDE_KEY,)}

    def _lab_room_for(self, cfg=None):
        """This config's (or this machine's) lab default room, for the settings
        inspector / room picker. Falls back to the machine marker lab, then
        "study"."""
        presets = core.lab_presets_from_store(self.store_extra)
        lab = ""
        if cfg is not None:
            lab = str(cfg.get("lab", "") or "").strip()
        lab = lab or core.read_lab_marker() or ""
        return core.lab_default_room(presets, lab)

    def _default_author(self):
        """The author to prefill in Save As: last used, else the OS username."""
        remembered = str(self.store_extra.get("last_author", "")).strip()
        if remembered:
            return remembered
        try:
            return getpass.getuser()
        except Exception:
            return ""

    # NOTE on threading / the EdgeChromium freeze:
    # ``evaluate_js`` must only ever be called from a BACKGROUND thread, never
    # from inside a method that JavaScript invoked. On the Windows WebView2
    # backend a js_api handler runs on the WebView message-loop thread; calling
    # evaluate_js (or opening a native dialog) from there re-enters that loop
    # and deadlocks the whole UI forever. So ``_call_js``/``_log``/``_status``
    # and ``_callback`` below are only used from worker threads we spawn
    # ourselves (the launch/resetdb streamers and the file-dialog workers).
    # JS-invoked methods instead RETURN plain JSON and let the page update its
    # own DOM.

    def _call_js(self, snippet):
        """Run a JS snippet in the page. Background threads only (see note)."""
        if self.window is None:
            return
        try:
            self.window.evaluate_js(snippet)
        except Exception:
            LOG.exception("evaluate_js failed: %s", snippet[:80])

    def _callback(self, fn_name, payload):
        """Deliver a result to a named window callback from a worker thread."""
        self._call_js("window.%s && window.%s(%s)"
                      % (fn_name, fn_name, json.dumps(payload)))

    def _spawn(self, target, name):
        """Run work off the WebView thread (dialogs, streaming launches)."""
        LOG.info("spawn worker: %s", name)
        threading.Thread(target=target, name=name, daemon=True).start()

    def _log_git_command(self, line, level):
        """core reports a finished git command: one quiet activity-log line."""
        self._log("warn" if level == "warn" else "", line)

    def _log(self, level, text):
        """Push one line into the page's activity log. Worker threads only."""
        self._call_js("window.pywLog && window.pywLog(%s,%s)"
                      % (json.dumps(level), json.dumps(text)))

    def _status(self, level, text):
        """Set the page status line. Worker threads only."""
        self._call_js("window.pywStatus && window.pywStatus(%s,%s)"
                      % (json.dumps(level), json.dumps(text)))

    # -- initial state -----------------------------------------------------

    @api_call
    def get_initial_state(self):
        # Order at DISPLAY time (built-in default pinned top, then most-recently-
        # launched first) and OPEN selected on the last-launched config, falling
        # back to the pinned default when nothing has been launched. Both come
        # from core so the Tk face agrees exactly.
        ordered = core.order_presets_for_display(self.presets)
        rows = [preset_row(p) for p in ordered]
        selected = core.select_on_open(self.presets)
        # The labs the selector should offer, seeded from lab_info.json and
        # narrowed to the displayed ones. The JS builds its lab buttons and seat
        # maps from this list; no lab data is hardcoded in the page.
        all_presets = core.lab_presets_from_store(self.store_extra)
        if selected:
            fields = self._config_fields(selected)
        else:
            # A brand-new config's room follows the ACTIVE lab's default_room (this
            # machine's lab), not the hardcoded "study".
            fields = dict(core.DEFAULT_CONFIG)
            fields["room_name"] = core.lab_default_room(
                all_presets, core.read_lab_marker() or fields.get("lab"))
        # The per-config selector tiles: the displayed labs PLUS the initially
        # selected config's own lab even if it is hidden, so a config saved on a
        # now-hidden lab still shows (and keeps) its own lab (BUG B).
        labs = _lab_tiles(all_presets, fields.get("lab"))
        # The full preset list (incl. hidden ones) + the Postgres admin config
        # feed the Lab Settings page. Both live in the store's extra, read here
        # through the existing core helpers (no new logic).
        lab_presets = _lab_rows(all_presets)
        pg_admin = core.pg_admin_from_store(self.store_extra)
        setup_needed = core.setup_needed()
        state = {
            "native": True,
            "presets_path": self.store_path,
            "configs": rows,
            "selected": selected.get("name") if selected else "",
            "fields": fields,
            "project": project_status(fields.get("project_path", "")),
            "settings": core.inspect_settings(
                fields.get("project_path", ""),
                core.lab_default_room(all_presets, fields.get("lab"))),
            # The startup storage step (core.prepare_storage): newer_schema True
            # means a newer launcher wrote this data folder -> the page blocks.
            "storage": dict(self.storage),
            # True -> the page opens the per-PC setup wizard (core decides).
            "setup_needed": setup_needed,
            "setup": core.setup_state() if setup_needed else None,
            # One-time banners (e.g. "Settings upgraded ..."), each shown once.
            "notices": self._take_notices(),
            "labs": labs,
            # Save As prefill, and this PC's lab (machine.json home_lab), which the
            # Lab Settings "which lab is this computer" control shows/changes.
            "default_author": self._default_author(),
            "lab_marker": core.read_lab_marker() or "",
            "lab_presets": lab_presets,
            "pg_admin": pg_admin,
            # Round 3 database registry (global list + roster + default), read
            # from the store's extra through the shared core helpers so the web
            # picker, create dialog and Lab Settings match the Tk app exactly.
            "databases": self._db_list(),
            "researchers": core.list_researchers(self.store_extra, self.presets),
            # The lab-shared default is now a REFERENCE (an id) to one entry in the
            # one database list; default_db_options is the set a user may pick from
            # (the lab built-in + every custom DB; SQLite excluded).
            "default_database": core.default_database_id(self.store_extra),
            "default_db_options": _db_rows(core.default_database_options(self.store_extra)),
            # The persisted light/dark theme (machine.json). In browser mode
            # the served page already applied it pre-paint from an injected marker;
            # this lets the native pywebview path apply it right after boot too.
            "theme": core.load_ui_theme(),
            # GitHub: the organisation name (a lab setting, in lab_info.json; an
            # empty name is OFF). It only decides whether the page shows the
            # GitHub (clone) button; the update check and Git pull work for any
            # git repository. ``github`` carries what core decided (no login
            # lookup here: that runs when Settings opens).
            "github_sync": core.load_github_sync(),
            "github": self._github_state(with_login=False),
            "databases_localhost_only": core.load_databases_localhost_only(),
            # Wording owned by core so both faces say the same thing.
            "ui_text": _ui_text(),
        }
        state.update(self._db_card(fields))
        return state

    def _db_list(self):
        """This PC's databases (no SQLite built-in) as list rows (see _db_row)."""
        return _db_rows([e for e in core.list_databases(self.store_extra)
                         if not e.get("builtin")])

    def _take_notices(self):
        """The one-time banners, never twice (core.take_notices). Suppressed
        while the data folder belongs to a newer launcher (nothing may be written)."""
        if self.storage.get("newer_schema"):
            return []
        try:
            return core.take_notices()
        except Exception:
            return []

    def _db_card(self, fields):
        """The Database card extras for a config, computed by core: the one-line
        label, the grey host note ("" for localhost), the warn-coloured location
        warning of the database it resolves to and the note when its database is
        not on this PC. No "created on" line: that is in the Edit view only."""
        cfg = fields_to_config(fields or {})
        entry = core.find_database(self.store_extra, core.current_database_id(cfg))
        return {"db_label": core.database_summary_label(cfg),
                "db_host_note": core.database_host_note(cfg),
                # Short on the card; the full sentence rides along as its tip.
                "db_warning": core.database_location_note(entry) if entry else "",
                "db_warning_full": core.database_location_warning(entry) if entry else "",
                "db_note": core.config_database_note(cfg),
                # The collapsed oTree admin row (core.admin_summary).
                "admin_summary": core.admin_summary(cfg)}

    @api_call
    def database_card(self, fields=None):
        """The Database card extras for the on-screen fields (see _db_card)."""
        out = {"ok": True}
        out.update(self._db_card(fields or {}))
        return out

    @api_call
    def select_config(self, name):
        preset = self._find(name)
        if not preset:
            return {"ok": False, "message": "No config named %r." % name}
        fields = self._config_fields(preset)
        out = {
            "ok": True,
            "fields": fields,
            # The per-config selector tiles: displayed labs UNION this config's
            # own lab (even if hidden), so loading it never drops its lab (BUG B).
            "labs": _lab_tiles(
                core.lab_presets_from_store(self.store_extra), fields.get("lab")),
            "project": project_status(fields.get("project_path", "")),
            "settings": core.inspect_settings(
                fields.get("project_path", ""), self._lab_room_for(fields)),
        }
        out.update(self._db_card(fields))
        return out

    # -- native file dialogs ----------------------------------------------

    # Native dialogs are opened on a WORKER thread and their result is pushed
    # back to a page callback, so the js_api method returns at once and never
    # blocks the WebView thread on a modal (the EdgeChromium deadlock).

    @staticmethod
    def _dialog_path(result):
        if not result:
            return None
        return result[0] if isinstance(result, (list, tuple)) else result

    @api_call
    def pick_project_folder(self):
        # Browser mode has no native file dialog (that is a pywebview-only
        # power), so the Browse button falls back to the paste-the-path field.
        # Never import/call pywebview on the browser path.
        if getattr(self, "browser_mode", False):
            return {"ok": False, "browser": True,
                    "message": "Type or paste the project folder path in the box "
                               "(native folder pickers need the desktop app)."}
        self._spawn(self._dialog_project, "dlg-project")
        return {"ok": True, "pending": True}

    def _dialog_project(self):
        import webview
        try:
            result = self.window.create_file_dialog(webview.FOLDER_DIALOG)
        except Exception:
            LOG.exception("folder dialog failed")
            return
        path = self._dialog_path(result)
        if not path:
            LOG.info("folder dialog cancelled")
            return
        self._callback("pywOnProjectPicked",
                       {"path": path, "project": project_status(path),
                        "settings": core.inspect_settings(path, self._lab_room_for())})

    @api_call
    def browse_folder(self):
        """Browser-mode native folder picker, opened ON THE SERVER MACHINE.

        A real browser cannot return a folder PATH, but the browser-mode server
        runs LOCALLY on the operator's machine, so it pops a native folder dialog
        here (a short-lived stdlib-tkinter subprocess, see
        ``_native_folder_dialog_subprocess``) and hands the chosen absolute path
        back SYNCHRONOUSLY. This is the browser-mode counterpart of the pywebview
        ``pick_project_folder`` (which uses ``create_file_dialog``); the page's
        Browse button posts here when it is in browser mode. Blocking is fine:
        in browser mode every /api call runs on its own HTTP-server thread, not
        the WebView message loop, so there is no re-entrancy deadlock.

        Returns ``{"ok": True, "path": ...}`` -- ``path`` is "" on cancel/error
        (the UI then just keeps the paste-the-path field). On a real pick it also
        carries the project + settings summaries, so the page renders the folder
        exactly as the native ``pywOnProjectPicked`` push does.
        """
        path = _native_folder_dialog_subprocess()
        if not path or not os.path.isdir(path):
            return {"ok": True, "path": ""}
        return {"ok": True, "path": path,
                "project": project_status(path),
                "settings": core.inspect_settings(path, self._lab_room_for())}

    @api_call
    def pick_participant_file(self):
        # Browser mode: no native dialog -> paste the path instead (see
        # pick_project_folder). Never touch pywebview on the browser path.
        if getattr(self, "browser_mode", False):
            return {"ok": False, "browser": True,
                    "message": "Type or paste the participant file path in the box "
                               "(native file pickers need the desktop app)."}
        self._spawn(self._dialog_participant, "dlg-file")
        return {"ok": True, "pending": True}

    def _dialog_participant(self):
        import webview
        try:
            result = self.window.create_file_dialog(
                webview.OPEN_DIALOG,
                file_types=("Text files (*.txt)", "All files (*.*)"))
        except Exception:
            LOG.exception("participant-file dialog failed")
            return
        path = self._dialog_path(result)
        if not path:
            LOG.info("participant-file dialog cancelled")
            return
        summary = core.seat_summary({"seat_mode": core.SEAT_FILE, "seat_file": path})
        self._callback("pywOnFilePicked", {"path": path, "summary": summary})

    @api_call
    def validate_project(self, path):
        return {"project": project_status(path),
                "settings": core.inspect_settings(path, self._lab_room_for())}

    # -- saving / deleting configs ----------------------------------------

    @api_call
    def save_config_as(self, name, fields, author=None, mode=core.SAVE_MODE_NEW, target=""):
        """The Save dialog and the save row of Before you launch: a new config, or (``mode``
        replace) over ``target``. All the rules are core.save_config_choice's, shared with
        the Tk face."""
        cfg = fields_to_config(fields or {})
        return self._save_answer(core.save_config_choice(
            self, mode, name, author, cfg, target=target,
            lab_presets=core.lab_presets_from_store(self.store_extra)), cfg)

    @api_call
    def save_launched_config(self, name, author=None, mode=core.SAVE_MODE_NEW, target="",
                             fields=None):
        """The save row on the launched screen: saves the settings that RAN (the snapshot
        taken at the launch, never the form as it is now) and stamps the saved config as
        run at that launch. The launch history line is left as it was written (it records
        what was true at the launch); the saved config's Last run says these settings ran."""
        snap = getattr(self, "_launch_snapshot", None)
        if not snap:
            return {"ok": False, "message": core.SAVE_FAILED % "no launch to save"}
        answer = self._save_answer(core.save_config_choice(
            self, mode, name, author, snap["cfg"], target=target,
            lab_presets=core.lab_presets_from_store(self.store_extra),
            last_run=snap["at"]), snap["cfg"])
        if answer.get("ok") and fields is not None:
            # ``fields`` = the form now: clean only when it still holds what ran.
            answer["form_matches"] = not core.configs_differ(fields_to_config(fields),
                                                             snap["cfg"])
        return answer

    def _save_answer(self, result, cfg):
        if not result["ok"]:
            return {"ok": False, "message": result["message"]}
        # Log line is RETURNED for the page to append, not pushed via
        # evaluate_js from this JS-invoked method (that would deadlock).
        said = ("Replaced config %r." if result["mode"] == core.SAVE_MODE_REPLACE
                else "Saved config %r.") % result["name"]
        log = [["ok", said]]
        if result["warning"]:
            log.append(["warn", result["warning"]])
        return {"ok": True, "copy_id": result.get("copy_id", ""),
                "configs": [preset_row(p) for p in self.presets],
                "selected": result["name"], "mode": result["mode"],
                "warning": result["warning"], "log": log,
                "done": core.save_row_done(result, cfg, self._labs())}

    def _labs(self):
        return core.lab_presets_from_store(self.store_extra)

    def _os_user(self):
        try:
            return getpass.getuser()
        except Exception:
            return ""

    @api_call
    def save_dialog_state(self, fields, config_name="", lead=""):
        """What the Save dialog shows (core.save_dialog_state)."""
        state = core.save_dialog_state(fields_to_config(fields or {}), config_name, self.presets,
                                       self.store_extra, self._labs(), self._os_user(), lead)
        return dict(state, ok=True)

    @api_call
    def launch_save_offer(self, fields, config_name=""):
        """The save row of Before you launch (core.launch_save_offer); None = no row."""
        return {"ok": True, "offer": core.launch_save_offer(
            fields_to_config(fields or {}), config_name, self.presets, self.store_extra,
            self._labs(), self._os_user())}

    @api_call
    def unsaved_question(self, fields, config_name=""):
        """Would replacing the form lose work? (core.unsaved_work_question)"""
        return dict(core.unsaved_work_question(fields_to_config(fields or {}), config_name,
                                               self.presets, self._labs()), ok=True)

    @api_call
    def config_history(self, limit=200):
        """The edit log for the read-only viewer, newest first (fail-soft in core)."""
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            limit = 200
        return {"ok": True, "rows": core.config_history_rows(limit)}

    @api_call
    def delete_config(self, name):
        preset = self._find(name)
        if not preset:
            return {"ok": False, "message": "No config named %r." % name}
        # Built-in / built-in configs are the shared, app-owned defaults:
        # they can never be deleted, so nobody can remove a colleague's baseline.
        if core.is_builtin(preset):
            return {"ok": False, "builtin": True,
                    "message": "%r is a built-in config and cannot be deleted." % name}
        result = core.delete_config_keeping_copy(self, name)
        if not result["ok"]:
            return {"ok": False, "message": result["message"]}
        if not self.presets:
            self.presets = [core.default_preset()]
        return {"ok": True, "configs": [preset_row(p) for p in self.presets],
                "selected": self.presets[0].get("name"), "warning": result["warning"],
                "copy_id": result.get("copy_id", "")}

    @api_call
    def undo_config_change(self, copy_id, name=""):
        """Undo from the notice after a Delete or a Replace (core.undo_config_change)."""
        result = core.undo_config_change(self, copy_id, name)
        if not result["ok"]:
            return {"ok": False, "message": result["message"]}
        return {"ok": True, "message": result["message"], "warning": result["warning"],
                "name": result["name"], "configs": [preset_row(p) for p in self.presets]}

    @api_call
    def deleted_configs(self):
        """The Old configs popup: no password ever reaches the page."""
        return {"ok": True, "rows": core.deleted_config_rows(self._labs())}

    @api_call
    def recover_config(self, entry_id):
        """Back in the saved list; the page refreshes its sidebar and leaves the form."""
        result = core.recover_deleted_config(self, entry_id)
        if not result["ok"]:
            return {"ok": False, "message": result["message"]}
        return {"ok": True, "message": result["message"], "warning": result["warning"],
                "name": result["name"], "configs": [preset_row(p) for p in self.presets]}

    def _apply_lab_identity(self, lab):
        """BUG A: after this PC's lab is (re)written, collapse the DISPLAYED labs to
        ``lab`` and re-point the built-in Lab default at it, persisting both
        under the store lock. Mirrors the Tk ``_set_lab_identity`` display step
        (core.apply_lab_identity), which the web path used to skip. Returns the
        refreshed lab-preset list (normalized)."""
        def _apply():
            presets = core.lab_presets_from_store(self.store_extra)
            ok, _msg, presets = core.apply_lab_identity(presets, lab)
            if ok:
                self.store_extra["lab_presets"] = presets
            # Re-point the built-in default's lab (and room) at this machine's
            # lab, using the just-collapsed list.
            core.apply_lab_marker(self.presets, lab, lab_presets=presets)
            return presets
        try:
            return self._mutate_store(_apply)
        except OSError:
            return core.lab_presets_from_store(self.store_extra)

    def _lab_identity_response(self, lab, current_config_name="", dirty=False):
        """The shared payload for set_/change_lab_marker: refreshed config rows,
        the refreshed lab-settings rows + the per-config selector tiles (now
        collapsed to ``lab``) so the page repaints the main selector and the Shown
        column live (BUG A).

        Crucially it does NOT clobber the config open on screen: the page passes
        its ``current_config_name`` and whether the form is ``dirty``. When the
        form is clean the SAME config's fields are returned (so the page reselects
        exactly what was open, not the built-in), and when it is dirty NO ``fields``
        are returned at all, so the page keeps its unsaved on-screen edits (the old
        code always returned self.presets[0], silently replacing them). Mirrors the
        Tk _set_lab_identity, which only reselects when nothing is dirty.
        """
        presets = self._apply_lab_identity(lab)
        preset = (core.find_lab_preset(lab, presets)
                  or core.find_lab_preset(lab, core.default_lab_presets()))
        target = self._find(current_config_name) if current_config_name else None
        resp = {"ok": True, "lab_marker": lab,
                "lab_name": preset.get("name") if preset else lab,
                # Said in full, including the side effect (other labs hidden).
                "status": core.lab_identity_status(preset.get("name") if preset else lab),
                "configs": [preset_row(p) for p in self.presets],
                "selected": (target.get("name") if target else (current_config_name or "")),
                "lab_presets": _lab_rows(presets)}
        config_lab = core.normalize_config(target).get("lab") if target is not None else None
        if not dirty:
            chosen = target or (self.presets[0] if self.presets else None)
            if chosen is not None:
                fields = self._config_fields(chosen)
                resp["selected"] = chosen.get("name", "")
                resp["fields"] = fields
                config_lab = fields.get("lab")
        resp["labs"] = _lab_tiles(presets, config_lab)
        return resp

    @api_call
    def set_lab_marker(self, lab, current_config_name="", dirty=False):
        """First-launch operator choice of this machine's lab.

        Records this PC's lab (machine.json) ONCE. Refuses if a valid marker already exists, so the
        identity can never revert silently; changing it is a hand-edit of the
        file. ``lab`` is a lab id from the data-driven list (lab_info.json), so
        no small/large names are hardcoded. On success the built-in default's lab
        is updated in memory and the refreshed rows + selected config are
        returned for the page to repaint.
        """
        lab = (lab or "").strip()
        presets = core.lab_presets_from_store(self.store_extra)
        if not lab or core.find_lab_preset(lab, presets) is None:
            return {"ok": False, "message": "Choose one of the available labs."}
        if core.read_lab_marker() is not None:
            return {"ok": False, "already": True,
                    "message": "This computer's lab is already set."}
        try:
            written = core.write_lab_marker(lab)
        except OSError as error:
            return {"ok": False, "message": "Could not save this computer's lab: %s" % error}
        if not written:
            return {"ok": False, "already": True,
                    "message": "This computer's lab is already set."}
        # Collapse the displayed labs to the chosen one + re-point the default,
        # then hand the page refreshed rows/tiles to repaint (BUG A). The page's
        # current config + dirty flag are passed so unsaved on-screen edits survive.
        return self._lab_identity_response(lab, current_config_name, dirty)

    @api_call
    def change_lab_marker(self, lab, current_config_name="", dirty=False):
        """Lab Settings "which lab is this computer" CHANGE path (OVERWRITE).

        Unlike ``set_lab_marker`` (the first-run, refuse-if-exists chooser), this
        is the change-it-later control: it calls ``core.set_lab_marker`` which
        OVERWRITES this PC's lab (machine.json), so a machine that already has an identity can be
        re-pointed at a different lab without hand-editing the file. It then
        re-applies the marker to the in-memory built-in default (under the store
        lock, persisted) and returns refreshed rows + selected so the page
        repaints and the built-in "Lab default" immediately shows the new lab.
        """
        lab = (lab or "").strip()
        presets = core.lab_presets_from_store(self.store_extra)
        if not lab or core.find_lab_preset(lab, presets) is None:
            return {"ok": False, "message": "Choose one of the available labs."}
        try:
            core.set_lab_marker(lab)
        except (OSError, ValueError) as error:
            return {"ok": False, "message": "Could not save this computer's lab: %s" % error}
        # OVERWRITE path: same as first-run once the marker is written -- collapse
        # the displayed labs to the chosen one, re-point the default, return the
        # refreshed rows/tiles so the selector shifts live (BUG A). The page's
        # current config + dirty flag keep unsaved on-screen edits intact.
        return self._lab_identity_response(lab, current_config_name, dirty)

    # -- room picker / create-database / lab-settings bridges --------------
    # Each maps straight onto an existing otree_core function; no launch logic
    # lives here. Used by the rebuilt web UI (room picker, Create-a-database,
    # the Lab Settings page).

    @api_call
    def list_project_rooms(self, project_path):
        """The room names the project's own settings.py defines, plus the lab room
        when the project has a LIVE lab support block (which defines it at launch),
        so a just-appended block lets the user pick "study" (Feature 3)."""
        return core.enumerate_rooms_for_picker(project_path, self._lab_room_for())

    # -- the global database registry + researcher roster (Round 3) --------
    # These map straight onto the shared core helpers so the web picker, create
    # dialog and Lab Settings render the SAME global list as the Tk app. The
    # registry is passive (only create_database touches Postgres).

    def _current_database_id(self, cfg):
        """The id of the database this config uses, for the picker to tick
        (core.current_database_id: its own id, the PC default, or SQLite)."""
        return core.current_database_id(cfg)

    @api_call
    def list_seat_files(self, project_path=""):
        """The participant-label files found in the project
        (core.find_candidate_label_files), for the "Use a file from my project"
        list: browser mode has no native file picker, so the page offers these
        plus a paste field. Mirror of the Tk found-files list."""
        path = str(project_path or "").strip()
        if not path or not os.path.isdir(path):
            return {"ok": True, "files": []}
        files = []
        for found in core.find_candidate_label_files(path):
            try:
                label = os.path.relpath(found, path)
            except ValueError:
                label = found
            files.append({"path": found, "label": label})
        return {"ok": True, "files": files}

    @api_call
    def check_seat_file(self, path=""):
        """Whether a pasted participant-file path exists (so the page can say so
        at once instead of at launch)."""
        path = str(path or "").strip()
        return {"ok": True, "path": path, "exists": bool(path and os.path.isfile(path))}

    @api_call
    def settings_summaries(self):
        """The one-line summaries of the collapsed Settings cards, all from core
        so both faces show the same words."""
        presets = core.lab_presets_from_store(self.store_extra)
        home = core.read_lab_marker() or ""
        home_preset = core.find_lab_preset(home, presets) if home else None
        return {"ok": True,
                "this_computer": (home_preset or {}).get("name") or "Not set",
                "labs": core.labs_summary(presets),
                "databases": core.databases_summary(
                    self._db_list(), core.default_database_id(self.store_extra)),
                "pg_admin": core.pg_admin_summary(core.pg_admin_from_store(self.store_extra)),
                "services": core.services_summary(presets),
                "scripts": core.scripts_summary(presets),
                "env_vars": core.env_vars_summary(presets),
                "advanced": core.advanced_summary(presets, home)}

    @api_call
    def admin_summary(self, fields=None):
        """The collapsed oTree admin row for the on-screen fields."""
        return {"ok": True, "text": core.admin_summary(fields_to_config(fields or {}))}

    @api_call
    def list_databases(self, fields=None):
        """The whole database picker list (Round 3, Task 1): the SQLite built-in,
        the lab shared built-in, then every custom database in the global
        registry. Each carries its creator ``researcher`` (grey in the UI).
        ``current_id`` ticks the database the on-screen config uses now."""
        cfg = fields_to_config(fields or {})
        databases = [_db_row(entry) for entry in core.list_databases(self.store_extra)]
        return {"ok": True,
                "databases": databases,
                "current_id": self._current_database_id(cfg)}

    @api_call
    def database_config_fields(self, db_id):
        """The config field overrides to apply when a picker entry is chosen
        (Round 3, Task 1). One path for all three kinds via
        ``core.database_config_fields``; ``None`` when the id is unknown."""
        entry = core.find_database(self.store_extra, db_id)
        if entry is None:
            return {"ok": False, "message": "No such database."}
        return {"ok": True, "entry": entry,
                "fields": core.database_config_fields(entry)}

    @api_call
    def list_researchers(self, project_path=""):
        """The shared researcher roster (Round 3, Task 2): the same list that
        feeds Save-as-new's author field AND the create-database Researcher
        field. ``suggested`` prefills whoever added ``project_path`` through the
        GitHub dialog, else the last author used (core.suggested_author)."""
        suggested = core.suggested_author(self.store_extra, project_path,
                                          self._default_author())
        return {"ok": True,
                "researchers": core.list_researchers(self.store_extra, self.presets),
                "suggested": suggested}

    @api_call
    def launch_history(self, limit=200):
        """The recent launch history (fable review F), newest first, for the
        read-only viewer opened from the bottom of Lab Settings. Read-only: it
        never manages or re-runs anything. Fail-soft in core."""
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            limit = 200
        entries = core.read_sessions(limit=limit)
        # The tools' columns, only for a tool that was on in one of these launches.
        columns = core.history_tool_columns(entries)
        for entry in entries:
            # The study version that ran, as one short label (core words it).
            entry["version_label"] = core.study_version_label(entry.get("study_version"))
            entry["config_label"] = core.session_config_label(entry)
            entry["tool_cells"] = {key: core.history_tool_cell(entry, key)
                                   for key, _title in columns}
        return {"ok": True, "entries": entries,
                "tool_columns": [{"key": key, "title": title} for key, title in columns]}

    @api_call
    def app_version(self):
        """Just the build version, NO network. Feeds the whole-app sidebar footer
        (identity only). The update check is :meth:`update_badge` (in the
        background after start) and :meth:`version_info` (Settings)."""
        return {"ok": True, "version": core.APP_VERSION, "label": core.version_label()}

    @api_call
    def update_badge(self):
        """Is a newer launcher known? Called once by the page, in the background
        after it has loaded: core.check_for_update asks GitHub at most ONCE A DAY
        (the answer is cached in data/) and is fail-soft, so most starts make no
        network call at all. The page only puts a small dot on the gear; the
        details and the Update button stay in Settings. A lab PC whose Settings
        nobody opens used to never learn of a new version."""
        try:
            update = core.check_for_update()
        except Exception:
            return {"ok": True, "update_available": False, "remote_version": ""}
        return {"ok": True, "update_available": bool(update.get("update_available")),
                "remote_version": update.get("remote_version", "")}

    @api_call
    def version_info(self, force=False):
        """The build version + a quiet, fail-soft once-a-day update check (fable
        review I). Called when Lab Settings is OPENED (not on app launch), and with
        ``force=True`` from the on-demand "Check for update" button (which bypasses
        the once-a-day cache and hits the network now). The JS only renders what
        this returns; the network decision and the newer-than comparison stay here
        in Python (re-skin rule). The result is persisted in data/ by core so the
        flag reads the stored value and stays visible even offline."""
        try:
            update = core.check_for_update(force=bool(force))
        except Exception:
            update = {"update_available": False, "current": core.APP_VERSION,
                      "remote_version": "", "checked": False, "check_failed": True,
                      "label": "", "tooltip": core.UPDATE_TOOLTIP,
                      "repo_url": core.REPO_URL}
        # Resolve the install type UP FRONT so the page can render the Update
        # control's FINAL action in one click (git pull for a git working tree, the
        # GitHub download link otherwise). is_git_install never raises.
        return {"ok": True, "version": core.APP_VERSION, "update": update,
                "is_git_repo": core.is_git_install()}

    @api_call
    def git_repo_status(self):
        """Is the launcher's OWN install a git working tree? Drives the Update
        button: a git install offers a one-click ``git pull`` (the Run pill); a
        plain download points at the GitHub page instead. Fail-soft (a False
        answer just routes to the download path)."""
        return {"ok": True, "is_git_repo": core.is_git_install(),
                "repo_url": core.REPO_URL}

    @api_call
    def run_git_pull(self, discard=None):
        """Run ``git pull`` on the launcher's OWN install directory (core.git_pull,
        fail-soft). ``discard`` is the list of changed launcher files the user
        confirmed may be put back first ("Discard these changes and update";
        core copies them to data/retired/ before restoring them). On success this
        is NOTIFY-ONLY: it updates the working tree in
        place and then asks the operator to quit and reopen the launcher -- it does
        NOT self-relaunch or spawn a new server.

        Why notify-only: a self-spawned child is not attached to the macOS GUI
        (Aqua/WindowServer) session, so a self-relaunched instance is half-dead --
        the native Browse dialog will not open and a study cannot be launched. A
        clean, fully-working instance only comes from a normal (double-click /
        ``open`` script) launch. Rather than leave a half-broken or dead app, we
        pull and tell the operator to relaunch by hand. Full history and rationale
        are in _ai/auto_update.md.

        This updates ONLY the launcher; it never touches any oTree/experiment
        process. On failure the result carries ``ok`` False plus the git output/
        message and NOTHING is relaunched, so the running app stays usable and the
        operator can retry."""
        result = core.git_pull(discard=list(discard)) if discard else core.git_pull()
        result.setdefault("ok", False)
        if result.get("can_discard") and result.get("files"):
            result["discard_confirm"] = core.update_discard_confirm(result["files"])
        if result.get("ok"):
            # Notify-only: the checkout is now on the new version, but THIS running
            # instance still has the OLD code loaded. Do not self-relaunch (see the
            # docstring / _ai/auto_update.md) -- just tell the operator to quit and
            # reopen to finish. ``relaunching`` stays False so the page shows the
            # quit-and-relaunch banner rather than any hand-off UI.
            result["relaunching"] = False
            result["message"] = ("Updated. Please quit this window and reopen the "
                                 "launcher to finish updating.")
            # Shipped template files put back so the pull could run (core).
            if result.get("restored_note"):
                result["message"] += " " + result["restored_note"]
        return result

    @api_call
    def get_theme(self):
        """The persisted light/dark theme (machine.json). Fail-soft: a
        missing/broken file returns the 'dark' default."""
        return {"ok": True, "theme": core.load_ui_theme()}

    @api_call
    def set_theme(self, theme):
        """Persist the chosen light/dark theme in this PC's machine.json (the only
        store: the page keeps no copy of its own). Fail-soft (never raises; the UI
        has already updated instantly)."""
        return {"ok": True, "theme": core.save_ui_theme(theme)}

    @api_call
    def get_github_sync(self):
        """The persisted GitHub Organisation Sync opt-in (a lab setting, in
        lab_info.json). Fail-soft: a missing/broken file returns the OFF default
        and an empty org.
        """
        stored = core.load_github_sync()
        return {"ok": True, "enabled": stored["enabled"], "org": stored["org"]}

    def _github_state(self, with_login=True):
        """Everything the GitHub card in Settings shows, decided by core: the
        organisation (empty = off), this computer's tokens ("Token, added <date>
        by <researcher>": never a token, never a GitHub account name), the
        one-line summary, the token-expiry notice and the prefilled "create the
        token" link. ``with_login`` also takes over an older single login found
        in git's credential store (asks the store: Settings only, not at start)."""
        sync = core.load_github_sync()
        on = core.github_clone_enabled(sync)
        tokens = core.github_tokens(adopt=with_login)
        return {"ok": True, "enabled": on, "org": sync["org"] if on else "",
                "tokens": [{"id": e["id"], "name": e.get("name", ""),
                            "text": core.github_token_text(e),
                            "confirm": core.github_delete_confirm_text(e)}
                           for e in tokens],
                "summary": core.github_summary(sync, tokens),
                "expiry_notice": core.github_token_expiry_notice(tokens=tokens or None),
                "token_url": core.github_token_create_url(sync["org"]),
                "clone_parent": core.clone_parent_default(),
                # "Allow experimenters to switch branches" (lab_info.json, off by default).
                "branch_switch": core.load_branch_switch_enabled()}

    @api_call
    def github_state(self):
        return self._github_state()

    @api_call
    def set_github_org(self, org=""):
        """The ONE GitHub setting: the organisation name (a lab setting, in
        lab_info.json). A name switches the GitHub button on for it; an empty
        field switches it off. Fail-soft."""
        core.save_github_org(org)
        return self._github_state()

    @api_call
    def set_branch_switch(self, enabled):
        """Persist "Allow experimenters to switch branches" (a lab setting in
        lab_info.json, off by default). Returns the GitHub state, which carries it."""
        core.save_branch_switch_enabled(bool(enabled))
        return self._github_state(with_login=False)

    @api_call
    def study_branches(self, project_path=""):
        """"Check branches": git fetch, then the branches of the study folder, local and
        on GitHub, merged (core.study_branches). Downloads only; no file changes."""
        path = str(project_path or "").strip()
        self._wait_for_update_check(path)
        return core.study_branches(path)

    @api_call
    def switch_branch(self, project_path="", branch="", port=""):
        """Switch the study folder to ``branch`` (core.git_switch_branch: the lab block
        out and back in, a fast-forward-only pull, everything put back on a failure,
        refused on any other local change). The page asked first. Returns core's
        result plus the project and settings summaries of the folder as it is now."""
        path = str(project_path or "").strip()
        self._wait_for_update_check(path)
        result = dict(core.git_switch_branch(path, branch, port=port))
        if result.get("status") == "switched":
            # Another branch: the last update check was about the old one.
            with self._update_lock:
                self._update_status.pop(self._update_key(path), None)
        result["project"] = project_status(path)
        result["settings"] = core.inspect_settings(path, self._lab_room_for())
        return result

    @api_call
    def set_databases_localhost_only(self, enabled):
        """Persist the "Databases on this computer only (localhost)" lab setting
        (lab_info.json, default on). Returns the value now in effect."""
        return {"ok": True,
                "enabled": core.save_databases_localhost_only(bool(enabled))}

    @api_call
    def set_github_sync(self, enabled, org=""):
        """Persist the GitHub Organisation Sync tick box AND the organisation name
        as lab settings (lab_info.json, like the Lab Settings Database section).
        The tick box only shows/hides the buttons; nothing runs here. Fail-soft."""
        stored = core.save_github_sync_settings(enabled, org)
        return {"ok": True, "enabled": stored["enabled"], "org": stored["org"]}

    @api_call
    def github_add_token(self, token, added_by, name=""):
        """Add one GitHub token (core.github_add_token): core asks GitHub ONCE
        whether it accepts it (a rejected one is not stored), then hands it to the
        SYSTEM credential store under its own label. ``added_by`` joins the shared
        researcher roster, as everywhere else. The token is never logged
        (api_call logs no arguments), never written to a launcher file and never
        part of the result."""
        result = dict(core.github_add_token(token, added_by, name=name))
        if result.get("ok"):
            who = str(added_by or "").strip()
            try:
                self._mutate_store(lambda: core.add_researcher(self.store_extra, who))
            except Exception:
                pass                       # the token is stored; the roster can wait
            result["researchers"] = core.list_researchers(self.store_extra, self.presets)
            result["github"] = self._github_state()
        return result

    @api_call
    def github_rename_token(self, token_id, name):
        """Name a token from its row, without the token itself."""
        result = dict(core.github_rename_token(token_id, name))
        result["github"] = self._github_state()
        return result

    @api_call
    def github_delete_token(self, token_id):
        """Delete one token (git credential reject for its label, and its line in
        machine.json). The page asked first, naming who added it and when."""
        result = dict(core.github_delete_token(token_id))
        result["github"] = self._github_state()
        return result

    @api_call
    def list_org_repos(self):
        """The repositories of the configured organisation that this computer's
        tokens can see (all of them, merged), for the clone dialog's list (core.github_list_org_repos;
        typing a name still works when the list cannot be fetched)."""
        org = core.load_github_org()
        result = core.github_list_org_repos(org)
        self._listed_repos[org.lower()] = {
            repo["name"].lower(): repo.get("token_label")
            for repo in result.get("repos") or [] if repo.get("token_label") is not None}
        return result

    @api_call
    def git_update_study(self, project_path):
        """Per-config Git update: run ``git pull`` in the SELECTED study folder
        (core.git_update_study, fail-soft), NEVER the launcher app/ folder and never
        any oTree/experiment process. Returns core's result (not_repo / current /
        updated / error, plus the changed files, latest commit and plain-language
        failure reason) for the page to render in the study status card."""
        self._wait_for_update_check(project_path)
        result = core.git_update_study(project_path or "")
        # A successful pull settles the automatic update check too: the banner
        # turns into "Experiment up to date" and the pre-launch warning goes.
        after = core.update_status_after_pull(result)
        if after is not None:
            self._remember_update_status(project_path, after)
            result = dict(result, update_status=after)
        return result

    # -- automatic update check (once per selected project) ------------------
    def _wait_for_update_check(self, project_path):
        """A background update check (a git fetch) may still be running in this
        folder: let it finish first, so nothing collides with it on git's own lock
        files."""
        with self._update_lock:
            pending = self._update_pending.get(self._update_key(project_path))
        if pending is not None:
            pending.wait(core.GIT_UPDATE_CHECK_TIMEOUT + 2)

    def _update_key(self, project_path):
        return os.path.normcase(os.path.abspath(str(project_path or "").strip() or "."))

    def _remember_update_status(self, project_path, status):
        with self._update_lock:
            self._update_status[self._update_key(project_path)] = dict(status or {})

    def known_update_status(self, project_path, wait=0.0):
        """The last update-check result for a project, or None. ``wait`` gives a
        check that is still running a moment to finish (the pre-launch screen
        uses it), but never long: a launch is never held up by the check."""
        key = self._update_key(project_path)
        with self._update_lock:
            pending = self._update_pending.get(key)
        if pending is not None and wait > 0:
            pending.wait(wait)
        with self._update_lock:
            status = self._update_status.get(key)
        return dict(status) if status else None

    @api_call
    def project_update_check(self, project_path="", only_if_stale=False):
        """Is the selected study folder behind its online copy? Called by the
        page once per project / config selection, in the background, and again
        when Launch is pressed with ``only_if_stale`` (an answer older than
        core.GIT_UPDATE_RECHECK_SECONDS is repeated; a fresh one is returned as
        it is, with no fetch). core.project_update_status does it: a ``git
        fetch`` (which downloads only and never changes the experiment files, and
        can never ask for a login), then HEAD against its upstream. Quiet by
        design: state "none" (not a repo, no upstream, offline, timeout) shows
        nothing. Runs for ANY git repository, whatever the GitHub Organisation
        Sync setting."""
        path = str(project_path or "").strip()
        none = {"state": core.UPDATE_STATE_NONE, "is_repo": False, "message": "",
                "action": "", "action_label": "", "behind": 0, "ahead": 0,
                "dirty": False, "checked": "", "checked_at": 0.0, "files": [],
                "reason": ""}
        if not path or not os.path.isdir(path):
            self._remember_update_status(path, none)
            return {"ok": True, "path": path, "status": none}
        if only_if_stale:
            known = self.known_update_status(path)
            if known is not None and not core.update_status_is_stale(known):
                return {"ok": True, "path": path, "status": known, "fresh": True,
                        "action_label": core.GIT_UPDATE_ACTION_LABEL}
        key = self._update_key(path)
        done = threading.Event()
        with self._update_lock:
            self._update_pending[key] = done
        try:
            status = core.project_update_status(path)
        except Exception:
            LOG.exception("project_update_check failed")
            status = dict(none)
        finally:
            with self._update_lock:
                if self._update_pending.get(key) is done:
                    del self._update_pending[key]
        self._remember_update_status(path, status)
        done.set()
        return {"ok": True, "path": path, "status": status,
                "action_label": core.GIT_UPDATE_ACTION_LABEL}

    @api_call
    def pick_clone_folder(self, repo=""):
        """GitHub Organisation Sync, step 1 of 2: open ONLY the destination-parent
        folder picker (no clone) and return the chosen parent path, so the page can
        show it and gate a separate Clone button.

        Splits the folder choice out of the clone so the dialog can require BOTH a
        repository name and a parent folder (in either order) before cloning. Reuses
        :meth:`_pick_folder_for_clone` so it opens on the right thread and keeps the
        repo-named dialog title. Returns ``{"ok": True, "path": <parent>,
        "cancelled": False}`` on a pick, or ``{"ok": False, "cancelled": True,
        "path": ""}`` when the picker is cancelled (the page then leaves the folder
        unset and keeps its dialog open).
        """
        path = self._pick_folder_for_clone(repo)
        if not path:
            return {"ok": False, "cancelled": True, "path": ""}
        return {"ok": True, "cancelled": False, "path": path}

    @api_call
    def clone_org_repo(self, repo, dest_parent="", researcher=""):
        """GitHub Organisation Sync, step 2 of 2: clone ``<org>/<repo>`` into the
        ALREADY-chosen ``dest_parent`` in the BACKGROUND.

        The org comes from the saved prefs (set in Settings). The parent folder is
        picked separately (``pick_clone_folder``) and passed in here, then the clone
        runs on a worker thread (so the WebView thread never blocks) using the
        machine's read-only git credential. Progress goes to the page status/log;
        the final result (with the cloned folder + its project/settings summaries for
        auto-select) is pushed via pywOnCloneDone. Returns immediately with ``pending``
        True, or an error when the org is unset, the repo is blank, or no destination
        parent was supplied.
        """
        org = core.load_github_org()
        repo = (repo or "").strip()
        # A pasted full github.com link names its own owner (core.clone_target).
        if not core.clone_target(org, repo)[0]:
            return {"ok": False,
                    "message": ("Set the GitHub organisation name in Settings > "
                                "GitHub Organisation Sync first.")}
        if not repo:
            return {"ok": False, "message": "Enter the experiment repository name."}
        dest_parent = (dest_parent or "").strip()
        if not dest_parent:
            return {"ok": False,
                    "message": "Choose a parent folder for the clone first."}
        researcher = str(researcher or "").strip()
        if not researcher:
            # Who gets the study (the clone log on this computer records it).
            return {"ok": False, "field": "researcher",
                    "message": core.CLONE_RESEARCHER_MISSING}
        self._spawn(lambda: self._do_clone_org_repo(org, repo, dest_parent, researcher),
                    "git-clone")
        return {"ok": True, "pending": True}

    def _do_clone_org_repo(self, org, repo, dest_parent, researcher=""):
        """Worker: clone into the ALREADY-chosen ``dest_parent`` and push
        pywOnCloneDone.

        The destination parent is picked earlier by ``pick_clone_folder`` and passed
        through, so this worker only clones. On success it also builds the project +
        settings summaries so the page can auto-select the cloned folder exactly like
        a Browse pick."""
        dest = (dest_parent or "").strip()
        if not dest:
            self._callback("pywOnCloneDone", {"ok": False, "cancelled": True,
                                              "message": "GitHub clone cancelled."})
            return
        self._status("", "Cloning %s/%s into %s ..." % (org, repo, dest))
        # Checking -> cloning phases drive the busy line INSIDE the clone dialog,
        # which stays open until the clone has succeeded.
        # A name picked from the list that a token just fetched needs no check.
        known = self._listed_repos.get(str(org or "").lower(), {}).get(repo.lower()) \
            if "/" not in repo and ":" not in repo else None
        result = core.git_clone_org_repo(
            org, repo, dest, researcher=researcher, known_label=known,
            on_phase=lambda phase: self._callback(
                "pywOnCloneProgress", {"phase": phase, "org": org, "repo": repo}))
        if result.get("ok") and result.get("path"):
            path = result["path"]
            try:   # a new name joins the shared researcher roster, as elsewhere
                self._mutate_store(lambda: core.add_researcher(self.store_extra, researcher))
            except Exception:
                pass
            result["researchers"] = core.list_researchers(self.store_extra, self.presets)
            result["project"] = project_status(path)
            result["settings"] = core.inspect_settings(path, self._lab_room_for())
        self._callback("pywOnCloneDone", result)

    @api_call
    def clone_dialog_state(self):
        """What the clone dialog opens with: the folder a clone is saved into
        (ALWAYS the default local/ folder, never the last one used:
        core.clone_parent_default), the organisation and the researcher roster."""
        return {"ok": True, "parent": core.clone_parent_default(),
                "org": core.load_github_org(),
                "researchers": core.list_researchers(self.store_extra, self.presets),
                "suggested": (str(self.store_extra.get("last_author", "")).strip()
                              or self._default_author())}

    @api_call
    def clone_history(self):
        """The studies cloned from GitHub on this computer, newest first
        (core.clone_history_rows; a missing or partly corrupt log never breaks
        this). Each row says whether its folder still exists."""
        org = core.load_github_org()
        return {"ok": True, "rows": core.clone_history_rows(), "org": org,
                "title": core.CLONE_HISTORY_LINK_LABEL % (org or "GitHub")}

    @api_call
    def open_folder(self, path):
        """Show a folder in the computer's file browser (core.open_folder)."""
        return core.open_folder(path)

    @api_call
    def fresh_copy(self, project_path="", port=""):
        """"Get a fresh copy" (core.git_fresh_copy), in the BACKGROUND: the study is
        cloned again, the new copy takes this folder's name and the old folder
        remains as a backup, RETIRED_<name>_<date>. Pushes pywOnFreshCopyDone with
        the project + settings summaries, so the page re-reads the (same) path.
        ``port`` is the port on the form: a server there refuses it."""
        path = str(project_path or "").strip()
        plan = core.fresh_copy_plan(path)
        if not plan["ok"]:
            return {"ok": False, "message": plan["message"]}
        running = core.study_server_problem(plan["top"], port)
        if running:
            return {"ok": False, "status": "server_running", "message": running}
        self._spawn(lambda: self._do_fresh_copy(path, port), "git-fresh-copy")
        return {"ok": True, "pending": True, "target": plan["target"]}

    def _do_fresh_copy(self, path, port=""):
        self._wait_for_update_check(path)
        result = core.git_fresh_copy(path, port=port)
        if result.get("ok") and result.get("path"):
            new = result["path"]
            # The same path now holds another copy: the old answer is about the
            # folder that just retired.
            with self._update_lock:
                self._update_status.pop(self._update_key(new), None)
            result["project"] = project_status(new)
            result["settings"] = core.inspect_settings(new, self._lab_room_for())
        self._callback("pywOnFreshCopyDone", result)

    @api_call
    def update_local_diff(self, project_path="", files=None):
        """"Show what's different": a read-only diff of the files in the way of an
        update (core.update_local_diff)."""
        return core.update_local_diff(str(project_path or "").strip(), files)

    @api_call
    def discard_and_update(self, project_path="", files=None, port="", confirmed=False):
        """"Discard my edits to these files and update", after the page's confirm
        naming the files (core.git_discard_and_update decides and refuses; same
        result shape as git_update_study)."""
        path = str(project_path or "").strip()
        self._wait_for_update_check(path)
        result = core.git_discard_and_update(path, files or [], confirmed=confirmed is True,
                                             port=port)
        after = core.update_status_after_pull(result)
        if after is not None:
            self._remember_update_status(path, after)
            result = dict(result, update_status=after)
        return result

    def _pick_folder_for_clone(self, repo=""):
        """Return the chosen destination PARENT folder path (or "" on cancel), using
        the right picker for the current mode. The repo is cloned into a NEW
        ``<repo>`` subfolder inside whatever the user picks, so the dialog title
        names that folder ("Choose where to create the '<repo>' folder") to make
        the moment of selection self-explanatory.

        Browser mode runs the local stdlib-tkinter subprocess dialog, whose
        ``askdirectory`` supports a title. Native pywebview uses create_file_dialog
        on this worker thread; pywebview's FOLDER_DIALOG has no title parameter, so
        the OS default folder prompt is shown there. Both open in the gitignored
        local/ scratch folder (core.default_clone_parent), not the launcher
        checkout the process runs in."""
        repo = (repo or "").strip()
        title = ("Choose where to create the '%s' folder" % repo if repo
                 else "Choose where to create the cloned study folder")
        start = core.clone_parent_default()
        if getattr(self, "browser_mode", False):
            return _native_folder_dialog_subprocess(
                helper=_build_folder_dialog_helper(title, start))
        try:
            import webview
            result = self.window.create_file_dialog(
                webview.FOLDER_DIALOG, directory=start)
        except Exception:
            LOG.exception("clone destination dialog failed")
            return ""
        return self._dialog_path(result) or ""

    @api_call
    def save_default_db(self, db_id):
        """Make one of this PC's databases its DEFAULT, by reference (its id, in
        machine.json). A config that follows the PC default (the generated Lab
        default) then uses it. Mirrors the Tk ``_save_default_db``."""
        db_id = (db_id or "").strip()
        try:
            self._mutate_store(
                lambda: core.set_default_database(self.store_extra, db_id))
        except ValueError as error:
            return {"ok": False, "message": str(error)}
        except OSError as error:
            return {"ok": False, "message": "Could not save: %s" % error}
        return {"ok": True,
                "default_database": core.default_database_id(self.store_extra),
                "databases": self._db_list(),
                "default_db_options": _db_rows(core.default_database_options(self.store_extra))}

    @api_call
    def create_database(self, new_db, new_user="", new_password="", researcher="",
                        already_exists=False, host="", port=""):
        """Create a Postgres database with the stored admin config (Feature 2),
        then, on a confirmed create, register it in the global registry with its
        creator researcher and persist the store (Round 3, Task 2).

        The admin credentials come from the store's ``pg_admin`` (set on the Lab
        Settings page), exactly as the Tk ``create_database_dialog`` uses them.
        Mirrors the Tk ``_run_create_database``: the Postgres user (a credential)
        is recorded separately from the researcher (the person). Registration
        must never lose a created database, so a registry error is reported but
        does not fail the create. Returns core.create_database's result dict; on
        success ``fields`` holds the Custom DB config for the page to auto-fill.

        ``already_exists`` (the create dialog's "Database already exists" tick)
        REGISTERS the connection WITHOUT running CREATE DATABASE, mirroring the Tk
        ``_run_register_existing_database``. The registry entry is identical either
        way, so the database is selectable/editable afterward.

        ``host``/``port`` are the dialog's Host/Port fields (blank = the Lab
        Settings admin host/port, localhost by default). Registering keeps them
        so launches use that host; creating on a non-local host is refused by
        ``core.create_database``.
        """
        admin = core.pg_admin_from_store(self.store_extra)
        defaults = core.new_database_host_defaults(admin)
        host = str(host or "").strip() or defaults["host"]
        port = str(port or "").strip() or defaults["port"]
        refusal = core.database_host_refusal(host)
        if refusal:
            return {"ok": False, "reason": "localhost_only", "message": refusal}
        if already_exists:
            return self._register_existing_database(new_db, new_user, new_password,
                                                    researcher, host, port)
        result = core.create_database(admin, new_db, new_user, new_password,
                                      host=host, port=port)
        if result.get("ok"):
            fields = result.get("fields") or {}
            try:
                entry = self._mutate_store(lambda: core.register_database(
                    self.store_extra, title=new_db, researcher=researcher,
                    connection=fields, postgres_user=fields.get("db_user", "")))
                result["registered"] = entry
                result["databases"] = self._db_list()
                result["default_database"] = core.default_database_id(self.store_extra)
                result["default_db_options"] = _db_rows(
                    core.default_database_options(self.store_extra))
                result["researchers"] = core.list_researchers(self.store_extra, self.presets)
            except Exception as error:   # registration must never lose the DB
                result["register_error"] = str(error)
        return result

    def _register_existing_database(self, new_db, new_user, new_password, researcher,
                                    host="", port=""):
        """Register an ALREADY-EXISTING database (no CREATE DATABASE). Host/port
        are the dialog's Host/Port fields (blank = the Lab Settings admin
        host/port) and a blank user/password falls back to the admin role, so the
        resulting registry entry is IDENTICAL in shape to a freshly-created one
        (mirror of the Tk ``_run_register_existing_database``)."""
        new_db = (new_db or "").strip()
        if not new_db:
            return {"ok": False, "message": "Enter a database name."}
        admin = core.pg_admin_from_store(self.store_extra)
        fields = core.existing_database_fields(admin, new_db, new_user, new_password,
                                               host=host, port=port)
        result = {"ok": True, "created_db": False, "registered_only": True,
                  "fields": fields,
                  "message": "Registered the existing database %r (not created)." % new_db}
        self._register_conn(fields, researcher, result)
        if result.get("register_error"):
            return {"ok": False,
                    "message": "Could not register the database: %s"
                               % result["register_error"]}
        if core.is_local_host(fields.get("db_host", "")):
            # The same login check a create gets: kept either way, but a refused
            # login (e.g. a blank password on a password-only Postgres) is said.
            warning = core.registered_database_login_warning(fields)
            if warning:
                result["warning"] = warning
        self._advise_remote_connection(fields, result)
        return result

    def _advise_remote_connection(self, fields, result):
        """Non-blocking connect check for a REMOTE registered database. On a local
        host it does nothing. On a remote host it tries a short connect and either
        notes it reachable or adds an ADVISORY -- registration is never undone."""
        host = fields.get("db_host", "")
        if core.is_local_host(host):
            return
        check = core.test_database_connection(
            fields.get("db_name", ""), fields.get("db_user", ""),
            fields.get("db_password", ""), host, fields.get("db_port", ""))
        result["connect_test"] = check
        if check.get("ok"):
            result["reachable"] = True
            result["advisory"] = ("Connected to %s successfully; the database is reachable."
                                   % host)
        else:
            result["reachable"] = False
            result["advisory"] = (
                "Could not connect to %s. The database has been registered anyway. "
                "Before using it, verify the database exists on that machine set up this "
                "way, and that the host is switched on and reachable." % host)

    @api_call
    def edit_database(self, db_id, fields):
        """Edit one of this PC's databases (Feature 2). All shaping/persistence
        is ``core.edit_database`` (machine.json via the store). Returns the
        refreshed database + default lists so the page can repaint."""
        fields = fields or {}
        updates = {}
        for key in ("title", "researcher", "db_name", "db_user", "db_password",
                    "db_host", "db_port"):
            if key in fields and fields[key] is not None:
                updates[key] = fields[key]
        try:
            entry = self._mutate_store(
                lambda: core.edit_database(self.store_extra, db_id, **updates))
        except ValueError as error:
            return {"ok": False, "message": str(error)}
        except OSError as error:
            return {"ok": False, "message": "Could not save: %s" % error}
        return {"ok": True, "entry": entry,
                "databases": self._db_list(),
                "default_db_options": _db_rows(core.default_database_options(self.store_extra)),
                "default_database": core.default_database_id(self.store_extra)}

    @api_call
    def delete_database(self, db_id):
        """Soft-delete a custom database from the Lab Settings custom-databases
        list. Flags the entry ``deleted`` (core.soft_delete_database) so it is
        hidden from every UI list but KEPT in machine.json (recoverable by
        hand-editing). It never touches Postgres. If it was this PC's default, the
        next remaining database becomes the default. Returns the refreshed lists."""
        try:
            ok, message = self._mutate_store(
                lambda: core.soft_delete_database(self.store_extra, db_id))
        except ValueError as error:
            return {"ok": False, "message": str(error)}
        except OSError as error:
            return {"ok": False, "message": "Could not save: %s" % error}
        return {"ok": ok, "message": message,
                "databases": self._db_list(),
                "default_db_options": _db_rows(core.default_database_options(self.store_extra)),
                "default_database": core.default_database_id(self.store_extra)}

    @api_call
    def save_pg_admin(self, fields):
        """Persist the Postgres admin config to the store's extra (Lab Settings).

        Used by Create-a-database, and as the LOGIN of every database that uses
        the admin login (uses_admin_login, resolved live at launch). Mirrors the
        Tk Lab Settings auto-save.
        """
        fields = fields or {}
        admin = {k: str(fields.get(k, "") or "") for k in core.PG_ADMIN_KEYS}

        def _set():
            self.store_extra["pg_admin"] = admin
            # Databases that use the admin login follow it live: republish.
            core.apply_default_database(self.store_extra)
        try:
            self._mutate_store(_set)
        except OSError as error:
            return {"ok": False, "message": "Could not save: %s" % error}
        return {"ok": True, "pg_admin": core.pg_admin_from_store(self.store_extra),
                "databases": self._db_list()}

    @api_call
    def test_database_connection(self, fields):
        """Advisory, non-blocking connect check for an existing database (Feature
        1). Never raises; the caller uses it only to warn. Delegates entirely to
        core.test_database_connection with a short timeout."""
        fields = fields or {}
        check = core.test_database_connection(
            str(fields.get("db_name", "") or "").strip(),
            str(fields.get("db_user", "") or "").strip(),
            str(fields.get("db_password", "") or ""),
            str(fields.get("db_host", "") or "").strip(),
            str(fields.get("db_port", "") or "").strip())
        return {"ok": True, "check": check}

    # -- first-run setup wizard -------------------------------------------

    def _register_conn(self, fields, researcher, result):
        """Append a provisioned database to the global registry + roster, in
        place, and attach the refreshed lists to ``result``. A registry error
        must never lose the database, so it is reported, not raised."""
        try:
            entry = self._mutate_store(lambda: core.register_database(
                self.store_extra, title=fields.get("db_name", ""),
                researcher=researcher, connection=fields,
                postgres_user=fields.get("db_user", "")))
            result["registered"] = entry
            result["databases"] = self._db_list()
            result["default_database"] = core.default_database_id(self.store_extra)
            result["default_db_options"] = _db_rows(
                core.default_database_options(self.store_extra))
            result["researchers"] = core.list_researchers(self.store_extra, self.presets)
        except Exception as error:   # registration must never lose the DB
            result["register_error"] = str(error)

    @api_call
    def provision_database(self, connection, create_new=False, admin=None,
                           researcher="", register=False):
        """The setup wizard's two-fold database control (also reusable by the
        Lab Settings add-database flow). All Postgres work stays in core.

        ``create_new`` False = LINK an existing database: the connection details
        are recorded and Postgres is never touched. ``create_new`` True = CREATE
        it: the admin credentials are saved (``save_pg_admin``, so later creates
        work) and ``core.create_database`` runs. An already-existing database of
        that name is treated as SUCCESS and used (not a hard error). A real
        failure returns the create's own message so the UI can show the reason.
        With ``register`` the confirmed database is added to this PC's list.
        """
        conn = connection or {}
        fields = {
            "db_mode": core.DB_MODE_CUSTOM,
            "db_name": str(conn.get("db_name", "") or "").strip(),
            "db_user": str(conn.get("db_user", "") or "").strip(),
            "db_password": str(conn.get("db_password", "") or ""),
            "db_host": str(conn.get("db_host", "") or "localhost").strip() or "localhost",
            "db_port": str(conn.get("db_port", "") or "5432").strip() or "5432",
        }
        if not fields["db_name"]:
            return {"ok": False, "message": "Enter a database name."}
        refusal = core.database_host_refusal(fields["db_host"])
        if refusal:
            return {"ok": False, "reason": "localhost_only", "message": refusal}

        if not create_new:
            result = {"ok": True, "created": False, "existed": None,
                      "fields": fields,
                      "message": "Using the existing database %r." % fields["db_name"]}
            if register:
                self._register_conn(fields, researcher, result)
                self._advise_remote_connection(fields, result)
            return result

        # Create-new: persist the admin creds, then create the database.
        saved = self.save_pg_admin(admin or {})
        if not saved.get("ok"):
            return saved
        admin_cfg = core.pg_admin_from_store(self.store_extra)
        res = core.create_database(admin_cfg, fields["db_name"],
                                   fields["db_user"], fields["db_password"],
                                   host=fields["db_host"], port=fields["db_port"])
        if res.get("ok"):
            result = {"ok": True, "created": True, "existed": False,
                      "fields": res.get("fields") or fields,
                      "message": res.get("message", "") or "Database created."}
            if register:
                self._register_conn(result["fields"], researcher, result)
            return result
        if res.get("reason") == "db_exists":
            # Already present: treat as success and use the details as entered.
            result = {"ok": True, "created": False, "existed": True,
                      "fields": fields,
                      "message": "Database %r already exists; using it." % fields["db_name"]}
            if register:
                self._register_conn(fields, researcher, result)
            return result
        # A real failure (bad admin creds / unreachable / privilege): surface it.
        return {"ok": False, "created": False, "reason": res.get("reason", ""),
                "message": res.get("message") or "Could not create the database."}

    # -- the per-PC setup wizard (core.WIZARD_STEPS) ------------------------
    # Lab -> Postgres -> Databases -> Save. Every decision is core's
    # (setup_state / test_pg_admin_connection / finish_machine_setup); these
    # methods only hand the page what it renders.

    def _reload_store(self):
        """Re-read the store after the wizard wrote the data files, exactly as
        __init__ does."""
        with self._store_lock:
            self.presets, self.store_extra = core.load_store(self.store_path)
            self._store_mtime = self._store_mtime_now()
            core.apply_default_database(self.store_extra)
            core.apply_lab_marker(
                self.presets, lab_presets=core.lab_presets_from_store(self.store_extra))
            core.clear_builtin_last_run(self.presets)
            core.clear_builtin_project_path(self.presets)
            self.presets = core.order_presets_for_display(self.presets)

    @api_call
    def wizard_state(self):
        """Everything the setup wizard shows (core.setup_state)."""
        return {"ok": True, "setup": core.setup_state()}

    @api_call
    def wizard_test_pg(self, admin=None):
        """Step 2's Test connection against THIS computer's Postgres."""
        return core.test_pg_admin_connection(admin or {})

    @api_call
    def wizard_pg_next(self, admin=None):
        """What Next on the Postgres step does (core.wizard_postgres_next): skip
        with no superuser, go on when the login works, stay with the error when
        it does not."""
        return core.wizard_postgres_next(admin or {})

    @api_call
    def wizard_use_example(self):
        """Step 1 with no labs yet: write the shipped example lab_info.json
        (core.example_lab_info_to_save) and return the fresh wizard state."""
        example = core.example_lab_info_to_save()
        if not example:
            return {"ok": False, "message": "Could not read the example lab settings."}
        try:
            core.save_lab_info(example)
            core.reload_lab_info()
        except Exception as error:
            LOG.exception("wizard_use_example failed")
            return {"ok": False, "message": "Could not save: %s" % error}
        return {"ok": True, "setup": core.setup_state()}

    @api_call
    def wizard_finish(self, payload=None):
        """Step 4: core.finish_machine_setup does it all (create/link databases,
        write machine.json; lab_info.json too when labs were created here). On
        success the store is reloaded and a fresh initial state returned; on
        failure nothing was written and the wizard stays open for Retry."""
        p = payload or {}
        try:
            index = int(p.get("default_index") or 0)
        except (TypeError, ValueError):
            index = 0
        try:
            result = core.finish_machine_setup(
                p.get("home_lab") or "",
                pg_admin=p.get("pg_admin") or None,
                databases=p.get("databases") or [],
                default_index=index,
                default_database_id=p.get("default_database_id") or None,
                new_labs=p.get("new_labs") or None,
                default_admin=p.get("default_admin") or None,
                researcher=str(p.get("researcher") or ""))
        except Exception as error:
            LOG.exception("wizard_finish failed")
            return {"ok": False, "message": "Could not finish the setup: %s" % error}
        if not result.get("ok"):
            return {"ok": False, "message": result.get("message") or "Setup failed.",
                    "results": result.get("results", [])}
        self._reload_store()
        return {"ok": True, "message": result.get("message", ""),
                "results": result.get("results", []),
                "warnings": result.get("warnings", []),
                "state": self.get_initial_state()}

    @api_call
    def set_lab_display(self, lab_id, display, config_lab=None):
        """Show/hide a lab in the main selector from the Lab Settings table.

        ``config_lab`` is the lab of the config currently open on screen; the
        returned selector tiles keep it even when it was just hidden, so hiding a
        lab does not drop the open config's own lab tile (BUG B, Tk parity)."""
        presets = core.lab_presets_from_store(self.store_extra)
        ok, message, presets = core.set_lab_display(presets, lab_id, display)
        if not ok:
            return {"ok": False, "message": message}
        try:
            self._mutate_store(
                lambda: self.store_extra.__setitem__("lab_presets", presets))
        except OSError as error:
            return {"ok": False, "message": "Could not save: %s" % error}
        return {"ok": True, "presets": _lab_rows(presets),
                "labs": _lab_tiles(presets, config_lab)}

    @api_call
    def add_lab(self, name, ip, seats, cols=0, default_room=None,
                shortcut_label=None, config_lab=None, default_port=None):
        """Add a lab preset from the Lab Settings page (web parity with Tk).

        Wraps core.add_lab_preset (validate → append), persists to the store, and
        returns the refreshed preset rows + selector tiles for the page to
        repaint. Also carries the per-lab default_room + optional shortcut_label.
        """
        presets = core.lab_presets_from_store(self.store_extra)
        ok, message, presets, preset = core.add_lab_preset(
            presets, name, ip, seats, display=True, cols=cols or 0,
            default_room=default_room, shortcut_label=shortcut_label,
            default_port=default_port)
        if not ok:
            return {"ok": False, "message": message}
        try:
            self._mutate_store(
                lambda: self._store_lab_presets(presets))
        except OSError as error:
            return {"ok": False, "message": "Could not save: %s" % error}
        return {"ok": True, "message": message, "presets": _lab_rows(presets),
                "labs": _lab_tiles(presets, config_lab),
                "configs": [preset_row(p) for p in self.presets],
                "new_id": preset["id"] if preset else ""}

    @api_call
    def update_lab(self, lab_id, name=None, ip=None, seats=None, cols=None,
                   default_room=None, shortcut_label=None, config_lab=None,
                   default_port=None):
        """Edit an existing lab preset from the Lab Settings page (web/Tk parity).

        A changed ``default_room`` also re-derives the built-in Lab default's room
        live (via ``_store_lab_presets`` -> apply_lab_marker), so the default
        config follows the lab immediately."""
        presets = core.lab_presets_from_store(self.store_extra)
        ok, message, presets, preset = core.update_lab_preset(
            presets, lab_id, name=name, ip=ip, seats=seats, cols=cols,
            default_room=default_room, shortcut_label=shortcut_label,
            default_port=default_port)
        if not ok:
            return {"ok": False, "message": message}
        try:
            self._mutate_store(
                lambda: self._store_lab_presets(presets))
        except OSError as error:
            return {"ok": False, "message": "Could not save: %s" % error}
        return {"ok": True, "message": message, "presets": _lab_rows(presets),
                "labs": _lab_tiles(presets, config_lab),
                "configs": [preset_row(p) for p in self.presets]}

    @api_call
    def open_website(self, url):
        """A website row's Open button."""
        return core.open_website(url)

    @api_call
    def try_script_confirm(self, lab_id, script_id):
        return core.try_script_confirm(self._labs(), lab_id, script_id)

    @api_call
    def try_lab_script(self, lab_id, script_id, fields=None):
        """Try it in Settings, after the page's confirm: runs the script as saved, on a worker,
        and tells the page when there is an exit code (window.pywOnTryScript). Nothing here can
        stop it (PRINCIPLES 15)."""
        cfg = fields_to_config(fields or {})
        labs = self._labs()

        def work():
            self._callback("pywOnTryScript", core.try_lab_script(labs, lab_id, script_id, cfg))
        self._spawn(work, "try-script")
        return {"ok": True}

    @api_call
    def set_lab_env_add_own(self, lab_id, on):
        """The lab's tick: researchers can add their own variables."""
        return self._lab_service_change(
            lambda presets: core.set_lab_env_add_own(presets, lab_id, bool(on)))

    # -- additional services (2026-10-30) -----------------------------------

    def _lab_service_change(self, change):
        """Run one core lab-service change (``change(presets) -> (ok, message,
        presets, ...)``) under the store lock and save it into lab_info.json.
        Returns the page's answer: the refreshed lab rows (with their services)
        and the Settings card summary."""
        answer = {}

        def mutate():
            presets = core.lab_presets_from_store(self.store_extra)
            result = change(presets)
            answer["ok"], answer["message"] = bool(result[0]), result[1]
            if result[0]:
                self._store_lab_presets(result[2])
            answer["presets"] = result[2]
            return result
        try:
            self._mutate_store(mutate)
        except OSError as error:
            return {"ok": False, "message": "Could not save: %s" % error}
        presets = core.lab_presets_from_store(self.store_extra)
        return {"ok": answer.get("ok", False), "message": answer.get("message", ""),
                "presets": _lab_rows(presets), "summary": core.services_summary(presets),
                "scripts_summary": core.scripts_summary(presets),
                "env_vars_summary": core.env_vars_summary(presets),
                "advanced_summary": core.advanced_summary(presets, core.read_lab_marker() or "")}

    @api_call
    def add_lab_service(self, lab_id, name, url, include_by_default=False, state=None):
        """Add a website to a lab (Settings -> Advanced). ``state``: its For staff choice."""
        return self._lab_service_change(lambda presets: core.add_lab_service(
            presets, lab_id, name, url, include_by_default=bool(include_by_default),
            state=state))

    @api_call
    def update_lab_service(self, lab_id, service_id, name=None, url=None,
                           include_by_default=None, state=None):
        """Edit a lab service (its id stays, so configs keep their choice)."""
        return self._lab_service_change(lambda presets: core.update_lab_service(
            presets, lab_id, service_id, name=name, url=url,
            include_by_default=include_by_default, state=state))

    @api_call
    def set_lab_tool_state(self, lab_id, tool_id, state):
        """The lab's For staff choice for a built-in value (Computers to start, Lab
        session number)."""
        return self._lab_service_change(lambda presets: core.set_lab_tool_state(
            presets, lab_id, tool_id, state))

    @api_call
    def set_lab_add_own(self, lab_id, kind, on):
        """May staff add their own scripts / websites / values on this lab?"""
        return self._lab_service_change(lambda presets: core.set_lab_add_own(
            presets, lab_id, kind, bool(on)))

    @api_call
    def tool_choice(self, fields, tool_id, on):
        """What the config stores after a built-in value is switched on or off."""
        cfg = fields_to_config(fields or {})
        answer = core.tool_choice(cfg, core.lab_presets_from_store(self.store_extra), tool_id,
                                  bool(on))
        return dict(answer, ok=True)

    @api_call
    def env_var_choice(self, fields, name, on, value=None):
        """What the config stores after a lab value is added, taken out or typed in."""
        cfg = fields_to_config(fields or {})
        answer = core.env_var_choice(cfg, core.lab_presets_from_store(self.store_extra), name,
                                     bool(on), value)
        return dict(answer, ok=True)

    @api_call
    def place_step(self, fields, item_id, position):
        """The launch order with a new step where the Add form's When says."""
        cfg = fields_to_config(fields or {})
        presets = core.lab_presets_from_store(self.store_extra)
        return {"ok": True, "order": core.place_new_step(cfg, presets, item_id, position)}

    @api_call
    def delete_lab_service(self, lab_id, service_id):
        """Remove a service from a lab."""
        return self._lab_service_change(lambda presets: core.delete_lab_service(
            presets, lab_id, service_id))

    @api_call
    def validate_service(self, name, url):
        """Check a config's own service before the page adds it to the list."""
        ok, message, entry = core.validate_service(name, url)
        return {"ok": ok, "message": message, "service": entry}

    @api_call
    def validate_launch_port(self, value):
        """Check the launch port box while it is typed in."""
        message = core.launch_port_problem(value)
        return {"ok": not message, "message": message}

    @api_call
    def config_services(self, fields=None):
        """The main page's "Additional services on launch" for the on-screen
        fields: one tick box per lab service (checked + lab default / your
        choice, all decided by core), the config's own services and the caption
        count for the collapsed Advanced row."""
        cfg = fields_to_config(fields or {})
        presets = core.lab_presets_from_store(self.store_extra)
        return {"ok": True, "rows": core.config_service_rows(cfg, presets),
                "extras": cfg[core.EXTRA_SERVICES_KEY],
                "caption": core.launch_caption(cfg, presets)}

    # -- launch scripts + the timeline (2026-11-04) -------------------------------

    @api_call
    def launch_timeline(self, fields=None):
        """Advanced's two lists for the on-screen fields, all decided by core: the
        timeline in run order and the Available tools."""
        cfg = fields_to_config(fields or {})
        presets = core.lab_presets_from_store(self.store_extra)
        answer = core.launch_timeline(cfg, presets)
        answer.update(ok=True, caption=core.launch_caption(cfg, presets))
        return answer

    @api_call
    def move_launch_item(self, fields, item_id, direction):
        """The config's launch order after one move (the page keeps only the order)."""
        cfg = fields_to_config(fields or {})
        presets = core.lab_presets_from_store(self.store_extra)
        return {"ok": True, "order": core.move_launch_item(cfg, presets, item_id, direction)}

    @api_call
    def validate_script(self, name, script, wait=core.SCRIPT_WAIT_CARRY_ON, wait_port=""):
        """Check a config's own script before the page adds it."""
        ok, message, entry = core.validate_script(name, script, wait, wait_port)
        if ok:
            entry["id"] = core.new_script_id("own-")
            entry["enabled"] = True
        return {"ok": ok, "message": message, "script": entry}

    @api_call
    def own_script_stored(self, config_name, script_id):
        """Is there a saved config to write this own script's edit to?"""
        stored = core.own_script_is_stored(self._find(config_name), script_id)
        return {"ok": True, "stored": stored, "note": "" if stored else core.OWN_SCRIPT_UNSAVED_NOTE}

    @api_call
    def edit_own_script(self, config_name, script_id, name, script,
                        wait=core.SCRIPT_WAIT_CARRY_ON, wait_port=""):
        """Save an edit of one own script straight into its saved config (only that
        script; see core.save_own_script_edit). The page moves its dirty baseline for
        this script only when the answer says ``saved``."""
        return core.save_own_script_edit(self._mutate_store, lambda: self._find(config_name),
                                         script_id, name, script, wait, wait_port)

    @api_call
    def add_lab_script(self, lab_id, name, script, include_by_default=False, hidden=False,
                       position=core.SCRIPT_POSITION_AFTER, wait=core.SCRIPT_WAIT_CARRY_ON,
                       wait_port="", state=None):
        """Add a script to a lab (Settings -> Advanced)."""
        return self._lab_service_change(lambda presets: core.add_lab_script(
            presets, lab_id, name, script, include_by_default=include_by_default, hidden=hidden,
            position=position, wait=wait, wait_port=wait_port, state=state))

    @api_call
    def update_lab_script(self, lab_id, script_id, name=None, script=None,
                          include_by_default=None, hidden=None, position=None, wait=None,
                          wait_port=None, state=None):
        """Edit a lab script (its id stays, so configs keep their choice)."""
        return self._lab_service_change(lambda presets: core.update_lab_script(
            presets, lab_id, script_id, name=name, script=script,
            include_by_default=include_by_default, hidden=hidden, position=position,
            wait=wait, wait_port=wait_port, state=state))

    @api_call
    def delete_lab_script(self, lab_id, script_id):
        """Remove a script from a lab."""
        return self._lab_service_change(lambda presets: core.delete_lab_script(
            presets, lab_id, script_id))

    @api_call
    def add_lab_env_var(self, lab_id, name, value="", hidden=True, description="", folder=False,
                        state=None, label="", fixed=False):
        """Add a value (an environment variable) to a lab (Settings -> Advanced)."""
        return self._lab_service_change(lambda presets: core.add_lab_env_var(
            presets, lab_id, name, value, hidden=bool(hidden), description=description,
            folder=bool(folder), state=state, label=label, fixed=bool(fixed)))

    @api_call
    def update_lab_env_var(self, lab_id, name, value=None, hidden=None, description=None,
                           folder=None, state=None, label=None, fixed=None):
        """Change a lab value: its starting value, For staff choice, words or folder mark."""
        return self._lab_service_change(lambda presets: core.update_lab_env_var(
            presets, lab_id, name, value=value, hidden=hidden, description=description,
            folder=folder, state=state, label=label, fixed=fixed))

    @api_call
    def delete_lab_env_var(self, lab_id, name):
        """Remove one of a lab's own variables."""
        return self._lab_service_change(lambda presets: core.delete_lab_env_var(
            presets, lab_id, name))

    @api_call
    def validate_env_var(self, name, value="", taken=None, description="", folder=False):
        """Check a config's own variable before the page adds it."""
        ok, message, entry = core.validate_env_var(name, value, taken or (), description, folder)
        return {"ok": ok, "message": message, "variable": entry}

    @api_call
    def pick_env_folder(self, name, current=""):
        """A folder variable's Browse: the same pickers as the clone folder. In browser mode
        the local tkinter dialog, in the app pywebview's. ``path`` is "" on cancel or when no
        dialog could open, and the page keeps the box to type in."""
        start = current if current and os.path.isdir(current) else ""
        if getattr(self, "browser_mode", False):
            path = _native_folder_dialog_subprocess(helper=_build_folder_dialog_helper(
                core.ENV_VAR_BROWSE_TITLE % name, start))
        else:
            try:
                import webview
                path = self._dialog_path(self.window.create_file_dialog(
                    webview.FOLDER_DIALOG, directory=start))
            except Exception:
                LOG.exception("variable folder dialog failed")
                path = ""
        return {"ok": True, "path": os.path.normpath(path) if path else ""}

    def _store_lab_presets(self, presets):
        """Store new lab presets AND re-derive the built-in Lab default's room
        from the machine lab (a lab's default_room may have just changed).
        Called under the store lock (via _mutate_store)."""
        self.store_extra["lab_presets"] = presets
        core.apply_lab_marker(self.presets, lab_presets=presets)

    @api_call
    def delete_lab(self, lab_id, selected_lab=None, config_lab=None):
        """Soft-delete a lab preset from the Lab Settings Edit view (web/Tk parity).

        Flags the preset ``deleted`` (core.soft_delete_lab_preset) so it is
        hidden from every UI list but KEPT in lab_info.json (recoverable by
        hand-editing). Refuses to remove the last displayed lab, so the selector
        always keeps a lab. Returns the next lab to select when the deleted one
        was the current selection. ``config_lab`` keeps the open config's own
        (possibly hidden) lab in the returned tiles when it still exists (BUG B,
        Tk parity)."""
        presets = core.lab_presets_from_store(self.store_extra)
        ok, message, presets, next_selected = core.soft_delete_lab_preset(
            presets, lab_id, selected_lab=selected_lab)
        if not ok:
            return {"ok": False, "message": message}
        try:
            self._mutate_store(
                lambda: self.store_extra.__setitem__("lab_presets", presets))
        except OSError as error:
            return {"ok": False, "message": "Could not save: %s" % error}
        return {"ok": True, "message": message, "presets": _lab_rows(presets),
                "labs": _lab_tiles(presets, config_lab), "next_selected": next_selected}

    @api_call
    def export_pc_shortcuts(self, lab_id, hotkey_key=None):
        """Write a folder of per-seat Windows kiosk .lnk shortcuts for a lab.

        Web/Tk parity for review feature D. Reuses the lab's own host, room, seat
        list and shortcut label (core.export_participant_shortcuts) and always
        produces Windows .lnk files, whatever OS the launcher runs on. The
        destination folder is chosen with the SAME native folder-dialog machinery
        the project picker uses: ``create_file_dialog`` under pywebview (async,
        via ``pywOnShortcutsResult``), the server-side folder subprocess in
        browser mode (returned synchronously). Two entry points call this: the
        Add/Edit-lab tick box and the Lab Settings "Export PC shortcuts" button.

        ``hotkey_key`` is the optional single key from the "Global shortcut key"
        field; blank/None means no hotkey (the default). The SAME Ctrl+Alt+<key>
        hotkey is written to every seat .lnk when it is set.
        """
        presets = core.lab_presets_from_store(self.store_extra)
        preset = core.find_lab_preset(lab_id, presets)
        if preset is None:
            return {"ok": False, "message": "No lab with that id."}
        if not preset.get("seats"):
            return {"ok": False,
                    "message": "This lab has no seats, so there is nothing to make shortcuts for."}
        # The shortcuts open this lab's default port.
        port = preset.get("default_port") or core.DEFAULT_CONFIG["port"]
        # Browser mode: pop a native folder dialog on the server machine and write
        # the bundle synchronously (every /api call runs on its own HTTP thread).
        if getattr(self, "browser_mode", False):
            dest = _native_folder_dialog_subprocess(
                helper=_build_folder_dialog_helper(
                    "Choose where to save the participant-PC shortcuts"))
            if not dest or not os.path.isdir(dest):
                return {"ok": True, "path": ""}      # cancelled
            return core.export_participant_shortcuts(
                dest, preset["name"], preset["ip"], preset["seats"],
                room=preset.get("default_room"), port=port,
                shortcut_label=preset.get("shortcut_label", ""),
                hotkey_key=hotkey_key)
        # Desktop (pywebview): pick the folder off the WebView thread, then push
        # the result back to the page.
        self._spawn(lambda: self._dialog_export_shortcuts(preset, port, hotkey_key),
                    "dlg-pcshortcuts")
        return {"ok": True, "pending": True}

    def _dialog_export_shortcuts(self, preset, port, hotkey_key=None):
        import webview
        try:
            result = self.window.create_file_dialog(webview.FOLDER_DIALOG)
        except Exception:
            LOG.exception("shortcut folder dialog failed")
            self._callback("pywOnShortcutsResult",
                           {"ok": False, "message": "Folder dialog failed. See the activity log."})
            return
        dest = self._dialog_path(result)
        if not dest:
            LOG.info("shortcut folder dialog cancelled")
            return
        res = core.export_participant_shortcuts(
            dest, preset["name"], preset["ip"], preset["seats"],
            room=preset.get("default_room"), port=port,
            shortcut_label=preset.get("shortcut_label", ""),
            hotkey_key=hotkey_key)
        self._callback("pywOnShortcutsResult", res)

    # -- settings.py block -------------------------------------------------

    @api_call
    def settings_status(self, project_path):
        # Read-only: we detect whether the researcher's settings.py has the
        # block and report it. The launcher never writes into their code.
        return core.inspect_settings(project_path, self._lab_room_for())

    @api_call
    def settings_block_text(self):
        return core.LAB_BLOCK

    @api_call
    def append_settings_block(self, project_path):
        """Append the lab support block to the project's settings.py (Deliverable 3).

        This is the one action that writes into a researcher's own code, so it
        mirrors the Tk ``add_block`` flow exactly: refuse if there is no
        readable settings.py, refuse to append a second time when the block
        markers are already present, otherwise take a timestamped ``.bak``
        backup (in ``core.append_block``) and append. The confirmation click
        lives in the web UI's modal, the same way the Tk confirmation lives in
        its GUI handler (PRINCIPLES principle 4).
        """
        project_path = (project_path or "").strip()
        lab_room = self._lab_room_for()
        state = core.inspect_settings(project_path, lab_room)
        if not state["readable"]:
            return {"ok": False, "message": "Could not read %s" % state["path"]}
        if state["has_block"]:
            # Refuse to append twice: the markers are already in the file.
            return {"ok": False, "already": True,
                    "settings": state,
                    "message": "settings.py already has the oTree lab support block, "
                               "so it was left unchanged."}
        try:
            backup, path = core.append_block(project_path)
        except core.BlockAlreadyPresent:
            # A race: the block was appended between the check above and the lock
            # inside core.append_block. Report it as already-present, not an error.
            return {"ok": False, "already": True,
                    "settings": core.inspect_settings(project_path, lab_room),
                    "message": "settings.py already has the oTree lab support block, "
                               "so it was left unchanged."}
        except OSError as error:
            return {"ok": False, "message": "Could not add the block: %s" % error,
                    "log": [["err", "Could not add the block: %s" % error]]}
        return {"ok": True, "backup": backup, "path": path,
                "settings": core.inspect_settings(project_path, lab_room),
                "log": [["ok", "Backed up settings.py to %s" % backup],
                        ["ok", "Appended the oTree lab support block to %s" % path]]}

    @api_call
    def remove_settings_block(self, project_path):
        """"Remove lab support block": take the launcher's block out of settings.py
        and nothing else (core.remove_block: timestamped .bak first, other edits kept,
        no old backup restored). The page asked first."""
        project_path = (project_path or "").strip()
        lab_room = self._lab_room_for()
        try:
            backup, path = core.remove_block(project_path)
        except core.BlockNotPresent:
            return {"ok": False, "message": core.REMOVE_BLOCK_NONE_TEXT,
                    "settings": core.inspect_settings(project_path, lab_room)}
        except OSError as error:
            return {"ok": False, "message": "Could not remove the block: %s" % error,
                    "settings": core.inspect_settings(project_path, lab_room),
                    "log": [["err", "Could not remove the block: %s" % error]]}
        return {"ok": True, "backup": backup, "path": path,
                "message": core.REMOVE_BLOCK_DONE_TEXT % backup,
                "settings": core.inspect_settings(project_path, lab_room),
                "log": [["ok", "Backed up settings.py to %s" % backup],
                        ["ok", "Removed the oTree lab support block from %s" % path]]}

    @api_call
    def refresh_settings_block(self, project_path):
        """Replace an OUTDATED lab support block with the current one (Pass 7).

        Mirrors ``append_settings_block`` but for a project stuck on an old/stale
        block: ``core.append_block`` refuses when a marker is present, so this
        uses ``core.refresh_block`` (same lock + timestamped .bak + atomic write)
        to remove the old block region and append the current ``core.LAB_BLOCK``.
        Fully revertible from the backup. Wired to the get-ready "Refresh lab
        block" button.
        """
        project_path = (project_path or "").strip()
        lab_room = self._lab_room_for()
        state = core.inspect_settings(project_path, lab_room)
        if not state["readable"]:
            return {"ok": False, "message": "Could not read %s" % state["path"]}
        try:
            backup, path = core.refresh_block(project_path)
        except OSError as error:
            return {"ok": False, "message": "Could not refresh the block: %s" % error,
                    "log": [["err", "Could not refresh the block: %s" % error]]}
        return {"ok": True, "backup": backup, "path": path,
                "settings": core.inspect_settings(project_path, lab_room),
                "log": [["ok", "Backed up settings.py to %s" % backup],
                        ["ok", "Refreshed the oTree lab support block in %s" % path]]}

    # -- save a one-click shortcut -----------------------------------------

    @api_call
    def save_shortcut(self, name, fields):
        """Save a LIVE one-click shortcut for the current SAVED config.

        Mirrors the Tk ``save_shortcut``: the shortcut calls the launcher
        headlessly (``otree_lab_launcher.py --run "<name>"``), so it always
        reflects the latest saved settings and the DB password is NOT written
        into the file -- the secret stays in saved_configs.json. It therefore requires
        a saved, unmodified config: an unsaved or edited setup is refused with a
        clear "save it first" message rather than a password-baked snapshot.
        """
        name = (name or "").strip()
        match = None
        for preset in self.presets:
            if str(preset.get("name", "")).strip() == name:
                match = preset
                break
        if match is None:
            return {"ok": False, "needs_save": True,
                    "message": "Save these settings as a named config first (Save "
                               "config), then create the one-click shortcut."}
        if core.configs_differ(fields_to_config(fields), core.follow_lab_room(
                match, core.lab_presets_from_store(self.store_extra))):
            return {"ok": False, "needs_save": True,
                    "message": 'This config ("%s") has unsaved changes. Save it first, '
                               "then create the one-click shortcut." % name}
        # The shortcut invokes the Tk launcher's headless entry point, resolved to
        # an absolute path next to this file (both apps ship in the same folder).
        launcher_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                     "otree_lab_launcher.py")
        # Record the oTree a launch from here runs (and this Python), so the
        # shortcut runs the same one even when the PATH differs at click time.
        shortcut = core.headless_shortcut(
            name, launcher_path, otree_path=core.shortcut_otree_path(),
            python_path=core.shortcut_python_path(),
            pass_own_path=True)
        # Saved anyway when oTree is missing; the page says so after the save.
        warning = shortcut.get("warning", "")
        # Browser mode: no native Save dialog -> hand the file back to the page,
        # which downloads it through the browser. (A .command still needs a
        # `chmod +x` afterwards, which the page notes; a Windows .bat does not.)
        if getattr(self, "browser_mode", False):
            return {"ok": True, "browser": True, "download": True,
                    "filename": shortcut["filename"], "ext": shortcut["ext"],
                    "content": shortcut["content"], "warning": warning}
        self._spawn(lambda: self._dialog_export(shortcut["content"], shortcut["filename"],
                                                shortcut["ext"], warning), "dlg-export")
        return {"ok": True, "pending": True, "warning": warning}

    def _dialog_export(self, text, default_name, ext=".bat", warning=""):
        import webview
        try:
            result = self.window.create_file_dialog(
                webview.SAVE_DIALOG, save_filename=default_name,
                file_types=("One click shortcut (*%s)" % ext, "All files (*.*)"))
        except Exception:
            LOG.exception("save dialog failed")
            self._callback("pywOnBatResult",
                           {"ok": False, "message": "Save dialog failed. See the activity log."})
            return
        path = result if isinstance(result, str) else (result[0] if result else None)
        if not path:
            LOG.info("save dialog cancelled")
            return
        written = self._write_export_file(path, text)
        if written.get("ok"):
            self._callback("pywOnBatResult", {"ok": True, "path": written["path"],
                                              "warning": warning})
        else:
            self._callback("pywOnBatResult",
                           {"ok": False, "message": written.get("message", "Save failed.")})

    def _write_export_file(self, path, text):
        """Write an exported shortcut to ``path`` (utf-8, no newline translation)
        and set the executable bit for a shell shortcut. ONE writer, shared by the
        pywebview ``_dialog_export`` and the browser-mode ``save_file_dialog`` so
        both save the exact same bytes and permissions. Returns a small result
        dict; never raises."""
        try:
            with open(path, "w", encoding="utf-8", newline="") as handle:
                handle.write(text)
        except OSError as error:
            return {"ok": False, "message": "Could not write %s: %s" % (path, error)}
        # A macOS/Unix shell shortcut (.command/.sh, or a shebang script) must be
        # executable or the OS refuses to run it ("no appropriate access
        # privileges"). Windows .vbs/.bat/.txt need no exec bit -- leave them.
        lower = path.lower()
        if lower.endswith(".command") or lower.endswith(".sh") or text.startswith("#!"):
            try:
                os.chmod(path, os.stat(path).st_mode | 0o111)
            except OSError:
                LOG.exception("could not set executable bit on %s", path)
        return {"ok": True, "path": path, "filename": os.path.basename(path)}

    @api_call
    def save_file_dialog(self, content, default_name, ext=".bat"):
        """BROWSER-MODE server-side Save-as for an exported file (the one-click
        shortcut, and any future export).

        pywebview's ``create_file_dialog(SAVE_DIALOG)`` does not exist in browser
        mode, so a plain browser cannot choose WHERE to save. The browser-mode
        server runs on the operator's OWN machine, so this pops a native Save
        dialog here (:func:`_native_save_dialog_subprocess`) and writes ``content``
        to the chosen path with the SAME bytes + executable-bit handling as the
        pywebview save (:meth:`_write_export_file`). Returns
        ``{"ok": True, "path": <abs>, "filename": ...}`` on save,
        ``{"ok": True, "path": ""}`` on cancel, or ``{"ok": False, "message": ...}``
        on a write error. Blocking is fine: in browser mode every /api call runs on
        its own HTTP-server thread.
        """
        content = "" if content is None else str(content)
        path = _native_save_dialog_subprocess(default_name, ext)
        if not path:
            return {"ok": True, "path": ""}      # cancelled
        return self._write_export_file(path, content)

    # -- the launch --------------------------------------------------------

    @api_call
    def launch_briefing(self, fields):
        """What to tell the experimenter BEFORE the server starts (Deliverable 4).

        A pure description: it starts nothing. The web UI shows this in a
        confirmation modal and only calls ``launch`` after an explicit OKAY.
        The behaviour described is the real, verified one: the lab machines
        open a per-seat link
        ``http://HOST:PORT/room/ROOM?participant_label=SEAT&welcome_page_ok=1``
        (always active; welcome_page_ok=1 skips oTree 6's Welcome page so the
        seat auto-admits), and a participant arriving turns their seat from a grey
        to a green presence badge on the monitor. If the room the researcher
        chose is NOT the ``study`` room the desktop shortcuts point at, that is
        flagged so they know the computers must open the chosen room's link
        instead of the shortcut.
        """
        cfg = fields_to_config(fields)
        # The whole host/room/caution decision stays in core.launch_briefing so
        # the web UI only renders it, the same dict the Tk app uses. Resolved
        # against THIS store's lab presets, so added labs and the Local host work.
        lab_presets = core.lab_presets_from_store(self.store_extra)
        briefing = core.launch_briefing(cfg, lab_presets)
        # The JS reads shared_db; core names it caution (True on the shared lab DB).
        briefing["shared_db"] = briefing.get("caution", False)
        return briefing

    @api_call
    def launch_tools_state(self, fields, values=None):
        """What Before you launch shows for the tools that are on (core decides, the page
        only renders). Nothing here is stored: the values live until this launch."""
        cfg = fields_to_config(fields or {})
        return core.launch_tools_state(cfg, core.lab_presets_from_store(self.store_extra), values)

    @api_call
    def seat_pick_state(self, fields, values=None):
        """Select seats on the Lab card, tool on or off (core decides, the page only renders).
        Nothing here is stored: a launch gets these values through launch_tools_state."""
        cfg = fields_to_config(fields or {})
        return core.seat_pick_state(cfg, core.lab_presets_from_store(self.store_extra), values)

    @api_call
    def launch_issues(self, fields, config_name=""):
        """Everything to tell the user before a launch, as ONE ordered list.

        This is the data for the consolidated "Before you launch" screen, and it
        mirrors the Tk ``LauncherApp.gather_launch_issues`` exactly: the hard
        blocks (no fix), the missing-lab-support-block case (a warning with an
        inline one-click fix), and the fail-SOFT ``core.preflight`` warnings
        (psycopg2-missing, database, port, project/room, oTree). Each entry is
        ``{level:'block'|'warn', title, hint, fix, fix_label, info}`` where
        ``fix`` is a string the page maps to an inline action ('add_block') or ''
        for a hint-only item. Every host/room/db/psycopg2/oTree decision lives in
        core; nothing here decides whether to launch; the page only renders.

        A hard blocker on a field SUPPRESSES the softer warning about that same
        field, so the two are mutually exclusive: with no usable project folder
        the list carries only the blocking "choose your folder" item (with its
        [Choose folder…] action), never also the preflight "Project folder not
        found" warning that fires on the identical condition.
        """
        cfg = fields_to_config(fields)
        lab_presets = core.lab_presets_from_store(self.store_extra)
        issues = []
        folder_problem = self._project_folder_problem(cfg)
        # The saved config the screen was loaded from (None for the built-in
        # default / an unsaved setup): the room-mismatch warning is only for it.
        saved_config = next((p for p in self.presets
                             if config_name and p.get("name") == config_name), None)
        # Preflight checks whose field already has a hard blocker above them.
        blocked_checks = {"project"} if folder_problem else set()
        for message in self._hard_block_problems(cfg, lab_presets):
            issue = {"level": "block", "title": message, "hint": "",
                     "fix": "", "fix_label": "", "info": ""}
            if folder_problem and message == folder_problem:
                # Fixable right on the screen: the page maps 'choose_folder' to a
                # [Choose folder…] button that opens the SAME native folder picker
                # as the main Browse (pick_project_folder), then re-checks.
                issue["fix"] = "choose_folder"
                issue["fix_label"] = "Choose folder…"
            issues.append(issue)
        if folder_problem:
            # While no usable folder is chosen, that is the whole story: warnings about a
            # database or an address cannot be acted on yet, and a folder may change them.
            return {"ok": True, "issues": issues}
        block_state = self._block_state(cfg)
        # While the block is missing (and seats are used) it is the ONE issue:
        # adding it also defines the room, so the "room is not defined" warning
        # (and its second button for the same fix) is not shown beside it.
        block_missing = bool(block_state.get("readable") and not block_state.get("has_block")
                             and core.effective_seat_mode(cfg) != core.SEAT_NONE)
        if block_missing:
            issues.append({
                "level": "warn",
                "title": core.NO_BLOCK_ISSUE_TITLE,
                "hint": core.NO_BLOCK_ISSUE_HINT,
                "fix": "add_block", "fix_label": core.GET_READY_LABEL, "info": "block"})
        elif block_state.get("needs_refresh"):
            # The block is present but OUTDATED (stale body / cut off): a refresh
            # replaces it in place. append_block refuses when a marker exists.
            issues.append({
                "level": "warn",
                "title": "This project's oTree lab support block is out of date, so "
                         "the lab room (especially with no seats) may not work.",
                "hint": "Refreshes the block in place to the current version, after "
                        "a timestamped .bak backup (fully revertible).",
                "fix": "refresh_block", "fix_label": "Refresh lab block",
                "info": "block"})
        for warning in core.env_var_folder_warnings(cfg, lab_presets):
            issues.append({"level": "warn", "title": warning["title"], "hint": warning["hint"],
                           "fix": "", "fix_label": "", "info": ""})
        for failure in core.preflight_failures(core.preflight(cfg, core.load_lab_info())):
            if failure.get("check") in blocked_checks:
                continue
            if block_missing and failure.get("kind") == "room":
                continue
            # A check that makes a launch impossible (the port already answers:
            # a session is running) is a MUST-FIX, not a "launch anyway" warning.
            issue = {"level": "block" if failure.get("blocking") else "warn",
                     "title": failure.get("message", ""),
                     "hint": str(failure.get("detail", "")),
                     "fix": "", "fix_label": "", "info": "", "rooms": []}
            # The "no settings.py / not an oTree project" check is a warning (you
            # CAN still launch), but it is very likely a wrong-folder mistake, so
            # flag it for RED error styling on the pre-launch screen.
            if failure.get("kind") == "not_otree":
                issue["danger"] = True
            # Inline action so the user can resolve it and Launch at once: the
            # page maps 'change_to_sqlite' / 'recheck' / 'pick_room' to a button
            # or (for pick_room) a "Rooms found" selector. Shared with the Tk
            # launcher via core.issue_fix_for so both agree.
            meta = core.issue_fix_for(failure)
            if meta.get("fix"):
                issue["fix"] = meta["fix"]
                issue["fix_label"] = meta.get("fix_label", "Fix")
                issue["rooms"] = list(meta.get("rooms", []))
                # Addendum (Round 3, Task 5): on a room-not-in-ROOMS issue, also
                # offer to DEFINE the chosen room in the project via the SAME safe
                # settings.py append path (timestamped .bak, marker-guarded,
                # refuse-if-present, revertible). Offered only when seats are used
                # (the block defines the room from the seat file) and the block is
                # not there yet. The page renders an "Add <room> room" button that
                # calls append_settings_block then re-checks. Mirror of the Tk
                # ``_configure_issue`` add_room addendum.
                if meta["fix"] == "pick_room":
                    room = (cfg.get("room_name") or "").strip()
                    path = (cfg.get("project_path") or "").strip()
                    if room and path and core.effective_seat_mode(cfg) != core.SEAT_NONE:
                        state = core.inspect_settings(path, self._lab_room_for(cfg))
                        if state.get("readable") and not state.get("has_block"):
                            issue["add_room"] = room
            issues.append(issue)
        # The participant link's address is not this computer (2026-11-02): an
        # amber warning, never a block; the same check runs again after launch.
        address_issue = core.participant_address_issue(cfg, lab_presets)
        if address_issue:
            address_issue["rooms"] = []
            issues.append(address_issue)
        # Non-blocking: the lab's default room changed since this config was saved.
        # One click switches THIS config to the lab default; launching as-is is
        # fine (silent when the rooms already match).
        # An update known to be waiting on GitHub: an AMBER reminder with the
        # existing Git pull as its fix. It warns; it never blocks the launch.
        update_warning = core.prelaunch_update_warning(
            self.known_update_status(cfg.get("project_path", ""), wait=1.5))
        if update_warning:
            issues.append({"level": "warn", "title": update_warning, "hint": "",
                           "fix": "git_pull", "fix_label": core.GIT_UPDATE_ACTION_LABEL,
                           "info": ""})
        seat_warning = core.seat_file_missing_warning(cfg)
        if seat_warning:
            issues.append({"level": "warn", "title": seat_warning, "hint": "",
                           "fix": "", "fix_label": "", "info": ""})
        mismatch = core.launch_room_mismatch(cfg, saved_config, lab_presets)
        if mismatch:
            issues.append({
                "level": "warn", "title": mismatch["message"],
                "hint": "Existing saved configs keep their room; this switches only "
                        "this config. You can also just launch as-is.",
                "fix": "use_lab_room", "fix_label": core.ROOM_USE_DEFAULT_LABEL, "info": "",
                "lab_room": mismatch["lab_room"]})
        return {"ok": True, "issues": issues}

    def _block_state(self, cfg):
        """inspect_settings for this config's project, against its lab room. "" /
        missing folder -> an unreadable state (so no block warning fires)."""
        path = (cfg.get("project_path") or "").strip()
        if not path or not os.path.isdir(path):
            return {"readable": False, "has_block": False, "needs_refresh": False}
        return core.inspect_settings(path, self._lab_room_for(cfg))

    @staticmethod
    def _project_folder_problem(cfg):
        """The project-folder must-fix message, or "" when the folder is fine
        (mirror of the Tk ``_project_folder_problem``; same two conditions as
        before, split out so ``launch_issues`` can attach the inline
        [Choose folder…] fix to exactly this item)."""
        path = (cfg.get("project_path") or "").strip()
        if not path:
            return ("Choose your oTree project folder before launching (the folder that "
                    "holds settings.py).")
        if not os.path.isdir(path):
            return ('The project folder does not exist: "%s". Choose it again, or check '
                    "whether the drive is connected." % path)
        return ""

    def _hard_block_problems(self, cfg, lab_presets):
        """Launch-blocking reasons with no one-click fix (mirror of the Tk
        ``_hard_block_problems``). oTree-not-installed and the missing lab block
        are fail-soft warnings handled elsewhere, so they are NOT repeated here.
        """
        problems = []
        folder_problem = self._project_folder_problem(cfg)
        if folder_problem:
            problems.append(folder_problem)
        if cfg.get("lab") == core.LAB_CUSTOM and not (cfg.get("custom_host") or "").strip():
            problems.append(
                "Other host is selected but the address box is empty. Type an "
                "address, or choose a lab.")
        # Seats are NEVER a hard block (Julian): no seat file / no default seats
        # falls back to the open (none) room. The ONLY genuine seat block is a
        # chosen FILE that DOES exist but holds labels oTree would reject.
        mode = cfg.get("seat_mode")
        if mode == core.SEAT_FILE:
            seat_file = (cfg.get("seat_file") or "").strip()
            if seat_file and os.path.isfile(seat_file):
                try:
                    bad = core.invalid_seats(core.read_seat_file(seat_file))
                except OSError:
                    bad = []
                if bad:
                    problems.append(
                        "The chosen participant file has labels oTree would reject "
                        "(only letters, numbers and underscores are allowed): %s"
                        % ", ".join(bad[:6]))
        elif mode in (core.SEAT_DEFAULT, core.SEAT_EDIT):
            bad = core.invalid_seats(core.resolve_seats(cfg, lab_presets))
            if bad:
                problems.append(
                    "oTree only accepts letters, numbers and underscores in a "
                    "seat label. These would be rejected: %s" % ", ".join(bad[:6]))
        problems.extend(core.env_var_problems(cfg, lab_presets))
        return problems

    def _project_needs_block(self, cfg):
        """True when a seat-using launch needs the lab support block but the
        project's settings.py does not have it yet (mirror of the Tk helper)."""
        if core.effective_seat_mode(cfg) == core.SEAT_NONE:
            return False
        path = (cfg.get("project_path") or "").strip()
        if not path or not os.path.isdir(path):
            return False
        state = core.inspect_settings(path)
        return bool(state.get("readable")) and not state.get("has_block")

    @api_call
    def launch(self, fields, force=False, config_name="", tools=None):
        """Validate, run the pre-launch preflight, then launch on a worker thread.

        Validation errors and preflight failures are RETURNED to the page (which
        shows them); nothing is pushed via evaluate_js from this JS-invoked
        method. When preflight finds problems and ``force`` is not set, the launch
        is NOT started: the failures come back so the page can show a "Launch
        anyway" / "Cancel" prompt (mirroring the Tk PreflightWarningDialog). This
        catches an unreachable DB / missing oTree / busy port / bad project up
        front, BEFORE anything runs and before any handoff banner. The actual
        work runs on a daemon thread, and only that thread streams the log and
        reports the REAL outcome via window.pywOnLaunchResult.

        A launch never saves: the save row has its own Save button
        (``save_config_as``), and on the launched screen ``save_launched_config`` saves
        the snapshot kept here.

        ``tools`` is what was typed for the tools that are on, for this launch only
        (core.launch_tools_state). A refused value returns ``tools_error``: nothing is
        saved or started.
        """
        cfg = fields_to_config(fields)
        project = cfg.get("project_path", "").strip()
        level, message = core.validate_project(project)
        if level == "error":
            return {"ok": False, "message": message}
        problem, cfg = core.with_launch_run(cfg, self._labs(), tools)
        if problem:
            return {"ok": False, "tools_error": problem}

        if not force:
            results = core.preflight(cfg, core.load_lab_info())
            failures = core.preflight_failures(results)
            if failures:
                return {"ok": False, "preflight": [
                    {"check": f.get("check", ""), "message": f.get("message", ""),
                     "detail": f.get("detail", "")}
                    for f in failures]}

        answer = {"ok": True, "launching": True}
        labs = self._labs()
        # config_name is the SELECTED config's identity (the page's
        # currentConfigName); settings equal to another saved config run as that one.
        run_name = core.launch_run_name(cfg, config_name, self.presets, labs)
        if run_name != config_name:
            answer["selected"] = run_name
            answer["configs"] = [preset_row(p) for p in self.presets]
        # What ran, for the launched screen's save row (save_launched_config).
        self._launch_snapshot = {"cfg": copy.deepcopy(cfg), "name": run_name,
                                 "at": core.now_iso()}
        self._spawn(lambda: self._run_launch(cfg, run_name), "launch")
        return answer

    @api_call
    def reopen_dashboard(self):
        """Re-open the admin dashboard (the handoff 'No dashboard? Click here'
        link). Re-runs the real authenticated open with the last launch's params
        (fresh form-login + one-shot cookie relay), on a worker thread so this
        JS-invoked method returns at once and never re-enters the WebView loop.
        """
        last = getattr(self, "_last_launch", None)
        if not last:
            return {"ok": False, "message": "No dashboard to open yet."}

        def worker():
            result = core.open_dashboard_authenticated(
                core.AUTOLOGIN_HOST, last["port"], last["room_name"],
                last["admin_username"], last["admin_password"],
                auto_login=last["auto_login"])
            if result["method"] == "cookie":
                self._log("ok", "Sent the dashboard to the browser again, already logged in.")
            else:
                self._log("info", "Sent the dashboard login page to the browser again. %s"
                          % result["reason"])

        self._spawn(worker, "reopen-dashboard")
        return {"ok": True}

    @api_call
    def close(self):
        """Close the launcher window (used by the hand-off takeover screen).

        ``destroy`` is marshalled onto a worker thread so this js_api call
        returns immediately rather than tearing the window down from inside the
        WebView message loop.
        """
        self._spawn(self._do_close, "close")
        return {"ok": True}

    def _do_close(self):
        try:
            self.window.destroy()
        except Exception:
            LOG.exception("window.destroy failed")

    @api_call
    def heartbeat(self, hidden=False):
        """Browser-mode liveness ping from the open page (sent every few seconds and
        immediately on every Page Visibility change).

        ``hidden`` carries the page's document.hidden state. The server's watchdog
        uses the beats to notice a closed tab, but is only a GENEROUS ~60s fallback
        and never fires while the tab reports itself hidden -- so a backgrounded but
        open tab is never falsely killed (item 8). A real close is caught promptly by
        the /api/quit sendBeacon instead. This is the ONLY process the launcher ever
        stops. No-op under the pywebview window (whose own close ends the process)."""
        beat = getattr(self.window, "heartbeat", None)
        if callable(beat):
            beat(bool(hidden))
        return {"ok": True}

    @api_call
    def page_closed(self):
        """The page's beacon on pagehide (browser mode). Not a Quit: see page_went_away."""
        went = getattr(self.window, "page_went_away", None)
        if callable(went):
            went()
        return {"ok": True}

    @api_call
    def quit(self):
        """Explicit, clean shutdown of the launcher's OWN web-UI server (the Quit
        button). Stops ONLY this Python process; it NEVER stops or kills any
        oTree/experiment process, not even one the launcher started. Under the
        pywebview window this closes the window instead (same effect)."""
        shutdown = getattr(self.window, "request_shutdown", None)
        if callable(shutdown):
            shutdown()
            return {"ok": True}
        # pywebview window path: close the native window (ends the process).
        self._close_allowed = True
        self._spawn(self._do_close, "quit")
        return {"ok": True}

    # -- the window's close box (pywebview only) ----------------------------
    # The closing event runs ON the GUI thread and waits for its handler, so asking the
    # page from inside it would deadlock (evaluate_js needs that same thread on macOS).
    # So the first close is always cancelled and the page is asked from a worker: it runs
    # the same path as Quit (Save / Discard / Cancel when the form has unsaved changes),
    # and Api.quit closes for real. If the page does not answer in time (it hung), the
    # window closes anyway: a launcher window that cannot be closed is worse.
    CLOSE_ANSWER_SECONDS = 4.0

    def _on_window_closing(self):
        if getattr(self, "_close_allowed", False):
            return True
        self._close_answered = threading.Event()
        self._spawn(self._ask_page_to_close, "ask-close")
        return False

    def _ask_page_to_close(self):
        self._callback("pywCloseRequested", {})
        if not self._close_answered.wait(self.CLOSE_ANSWER_SECONDS):
            LOG.warning("the page did not answer the close request; closing anyway")
            self._close_allowed = True
            self._do_close()

    @api_call
    def close_request_seen(self):
        """The page has taken over the close request (see _on_window_closing)."""
        seen = getattr(self, "_close_answered", None)
        if seen is not None:
            seen.set()
        return {"ok": True}

    def _run_launch(self, cfg, config_name=""):
        LOG.info("_run_launch: begin (resetdb=%s, open_browser=%s)",
                 cfg.get("resetdb"), cfg.get("open_browser"))
        try:
            project = cfg["project_path"]
            self._status("", "Launching…")
            # The last guard, BEFORE anything is written or reset: a session
            # already answering on this port means this launch cannot work, and
            # a resetdb now would wipe the database under that running session.
            running = core.launch_port_refusal(cfg) or core.running_server_problem(cfg)
            if running:
                self._status("err", running)
                self._launch_result(False, running)
                self._failure_reason = running
                self._record_session(cfg, config_name, "fail", None)
                return
            label_file, note = core.prepare_label_file(cfg)
            self._log("muted", note)
            env = core.build_env(cfg, label_file=label_file)
            self._log("muted", core.env_log_line(core.launcher_env_keys(cfg, label_file), env))

            presets = core.lab_presets_from_store(self.store_extra)
            started = {}

            def start_otree(_scripts_running):
                """The oTree row of the timeline: reset (when on), then the server."""
                if cfg.get("resetdb"):
                    self._log("cmd", "$ otree resetdb   (answering \"y\" on stdin)")
                    code = self._run_resetdb(project, env)
                    if code != 0:
                        self._log("err", "otree resetdb exited with code %s." % code)
                        return {"step": "resetdb", "code": code, "message": (
                            "otree resetdb failed (exit code %s). Nothing was started." % code)}
                    self._log("ok", "otree resetdb finished with exit code 0.")
                launch = core.build_server_launch(cfg, project, env)
                self._log("info", "Starting the server: %s" % launch["description"])
                popen_kwargs = dict(
                    cwd=launch["cwd"], env=env,
                    creationflags=launch.get("creationflags", 0),
                    shell=launch.get("shell", False),
                )
                if sys.platform.startswith("win"):
                    # Start the server console MINIMISED and without stealing focus, so
                    # it runs in the background and the oTree dashboard (sent next) is
                    # what takes the screen.
                    startup = subprocess.STARTUPINFO()
                    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                    startup.wShowWindow = 7  # SW_SHOWMINNOACTIVE
                    popen_kwargs["startupinfo"] = startup
                started["time"] = time.monotonic()
                if launch.get("kind") == "linux-background":
                    started["proc"] = core.spawn_background_server(launch["cmd"], **popen_kwargs)
                else:
                    started["proc"] = subprocess.Popen(launch["cmd"], **popen_kwargs)
                started["launch"] = launch
                self._log("ok", "otree prodserver started in its OWN terminal window (in the "
                                "background). Watch that window for live server logs and any errors.")
                return None

            def script_log(level, text):
                self._log({"ok": "ok", "info": "muted", "err": "err"}.get(level, "warn"), text)

            def open_admin(ready_timeout):
                """Auto login (default ON): open the admin room monitor already
                authenticated via a REAL form-login + one-shot localhost cookie relay
                (core.open_dashboard_authenticated). oTree ignores Basic Auth, so the
                old credentials-in-URL trick was dead; this replays a real login and
                plants the session cookie in the SYSTEM DEFAULT BROWSER. With auto
                login off, or if the login fails, it opens the plain login page and
                the operator logs in by hand. Opened on localhost (the operator's own
                machine); the per-seat participant links keep the lab host. Mirror of
                the Tk otree_lab_launcher launch. The readiness poll lives in core
                (wait_for_server), which RETURNS whether the server actually came up."""
                self._log("muted", "Waiting for the server to respond, then opening the dashboard …")
                answer = core.open_dashboard_authenticated(
                    core.AUTOLOGIN_HOST, cfg.get("port", "8000"), cfg.get("room_name", ""),
                    cfg.get("admin_username", ""), cfg.get("admin_password", ""),
                    auto_login=cfg.get("auto_login", True),
                    ready_timeout=ready_timeout,
                    on_wait=lambda s: self._log(
                        "muted", "Still waiting for the server to respond (%d s)…" % s))
                if answer["method"] == "cookie":
                    self._log("ok", "Sent the oTree dashboard to the browser, already logged in "
                                    "(auto-login: form-login + cookie relay).")
                else:
                    self._log("info", "Sent the oTree dashboard login page to the browser. %s Log in with "
                                      "the admin username and password shown here."
                                      % answer["reason"])
                return answer

            seq = core.run_launch_sequence(
                cfg, presets, project, start_otree, log=script_log, open_admin=open_admin,
                on_wait=lambda s: self._log(
                    "muted", "Still waiting for the server to respond (%d s)…" % s))
            if seq["stage"] in (core.SEQUENCE_SCRIPT_FAILED, core.SEQUENCE_OTREE_FAILED):
                # ANY script failure stops here, BEFORE any browser page: on purpose,
                # so nobody carries on with a broken setup. Drive the handoff banner
                # with the REAL failure, so it never claims "dashboard sent".
                msg = seq["message"]
                self._status("err", msg)
                self._log("err", msg)
                core.finish_launch_report(seq)
                self._launch_result(False, msg, report=core.launch_box_report(seq))
                self._failure_reason = msg
                self._record_session(cfg, config_name, "fail", None)
                return
            server_proc = started["proc"]
            launch = started["launch"]
            server_start = started["time"]

            self._remember_launch(cfg)
            monitor_url = "http://%s:%s%s" % (
                core.AUTOLOGIN_HOST, cfg.get("port", "8000"),
                core.room_monitor_path(cfg.get("room_name", "")))
            result = {"ok": True, "method": "manual", "monitor_url": monitor_url,
                      "server_ready": False}
            if cfg.get("open_browser"):
                # Already opened at its place in the order, or now (it waits for the server).
                result = seq.get("dashboard") or open_admin(seq["ready_timeout"])
            else:
                # No browser open: still confirm the server really came up before
                # reporting success, so a crash is not mis-reported as "Launched".
                self._log("muted", "Open in browser is off. Confirming the server is up …")
                result["server_ready"] = core.wait_for_server(
                    core.AUTOLOGIN_HOST, cfg.get("port", "8000"), timeout=seq["ready_timeout"],
                    on_wait=lambda s: self._log(
                        "muted", "Still waiting for the server to respond (%d s)…" % s))

            if not result.get("server_ready"):
                # A startup crash / missing project / port race: prodserver did not
                # answer. Do NOT stamp last_run or claim "Launched" -- the real
                # traceback is in the server terminal window. Only the
                # linux-background child is our own pollable prodserver; on Windows
                # (detached console) and macOS (osascript, which exits 0 the moment
                # it has told Terminal to open) server_proc is NOT prodserver, so
                # polling it would falsely annotate "already exited with code 0".
                poll_proc = server_proc if launch.get("kind") == "linux-background" else None
                msg = self._startup_failure_message(poll_proc)
                if seq.get("message"):
                    msg += " " + seq["message"]
                self._status("err", msg)
                self._log("err", msg)
                core.finish_launch_report(seq, ready=False,
                                          dashboard=result if cfg.get("open_browser") else None)
                # Fail-soft: a page may already be open (manual fallback), so keep
                # the url so the operator can retry, but report the honest failure.
                self._launch_result(False, msg, url=result.get("monitor_url", monitor_url),
                                    method=result.get("method", "manual"),
                                    report=core.launch_box_report(seq))
                self._failure_reason = msg
                self._record_session(cfg, config_name, "fail", None)
                return

            # The websites still to open: only now that the server is READY, right after
            # the admin page. A page that cannot open is one log line; it never
            # fails the launch (core.open_launch_services never raises).
            opened = core.open_launch_services(
                cfg, presets, seq=seq,
                log=lambda level, text: self._log(
                    {"ok": "ok", "info": "muted"}.get(level, "warn"), text))
            late = core.recheck_launch_scripts(
                seq, dashboard=result if cfg.get("open_browser") else None, services=opened)
            core.finish_launch_report(
                seq, dashboard=result if cfg.get("open_browser") else None, services=opened,
                ready=True)
            if late:
                self._status("err", late)
                self._launch_result(False, late, url=result.get("monitor_url", monitor_url),
                                    method=result.get("method", "manual"),
                                    report=core.launch_box_report(seq))
                self._failure_reason = late
                self._record_session(cfg, config_name, "fail", None)
                return

            self._failure_reason = ""
            matched = self._mark_run(cfg, config_name)
            self._record_session(cfg, config_name, "ok", time.monotonic() - server_start)
            self._status("ok", ("Launched: the oTree dashboard was sent to your browser. The "
                                if cfg.get("open_browser") else "Launched. The ")
                         + "server runs in its own window; watch there for live logs. You "
                           "can close this launcher.")
            # Only a real, server-ready success reaches here: tell the handoff
            # banner, with the method so it reports honestly (already logged in vs
            # at the login page). Also push the REFRESHED config rows + selected so
            # the sidebar shows the just-launched config's new run time and its
            # updated recency slot LIVE, without a relaunch. Only here (a ready
            # success) -- a failed/not-ready launch below never restamps/refreshes.
            configs, selected = self._launched_config_state(matched)
            self._launch_result(True, "", url=result["monitor_url"],
                                method=result["method"],
                                configs=configs, selected=selected,
                                report=core.launch_box_report(seq),
                                headline=core.launch_report_headline(seq))
            # The participant-link check (2026-11-02): only now, after the
            # success is on screen, so it never delays or blocks the launch.
            self._run_link_check(cfg)
        except Exception:
            LOG.exception("_run_launch: EXCEPTION")
            self._log("err", traceback.format_exc())
            self._status("err", "Launch failed. See the activity log.")
            self._launch_result(False, "Launch failed. See the activity log.")
        finally:
            LOG.info("_run_launch: end")

    def _run_link_check(self, cfg, checker=None):
        """Check the participant link of a launched config (core, never raises,
        bounded) and push the result to the page (window.pywOnLinkCheck), plus
        ONE activity-log line. Worker-thread only. ``checker`` is a test seam."""
        lab_presets = core.lab_presets_from_store(self.store_extra)
        try:
            result = (checker or core.check_participant_link)(cfg, lab_presets)
        except Exception as error:  # noqa: BLE001 - never break a launch
            LOG.exception("participant link check failed")
            result = {"status": core.LINK_CHECK_SKIPPED, "reason": str(error)}
        level, line = core.link_check_log_line(result)
        if level:
            self._log(level, line)
        self._callback("pywOnLinkCheck", result)
        return result

    def _launch_result(self, ok, message, url="", method="manual",
                       configs=None, selected=None, report=None, headline=None):
        """Deliver the REAL launch outcome to the page's handoff banner.

        Worker-thread only (it uses evaluate_js via _callback). ``ok`` True means
        the server actually started; ``url`` is then the open-dashboard link and
        ``method`` is "cookie" (opened already logged in) or "manual" (opened the
        login page). On failure ``message`` explains what went wrong; there is NO
        false success.
        """
        payload = {"ok": bool(ok), "message": message, "url": url,
                   "method": method}
        # On a READY success the caller passes the refreshed rows so the page can
        # repaint the sidebar live (Bug E). Absent on failure -> the JS leaves the
        # config list untouched (no restamp/reorder on a failed launch).
        if configs is not None:
            payload["configs"] = configs
            payload["selected"] = selected or ""
        # The timeline with what really happened to each row (core.launch_report).
        if report is not None:
            payload["report"] = report
        if headline is not None:
            payload["headline"] = headline
        if ok:
            # The save row again on the launched screen: what ran, if it is not saved.
            payload["save_offer"] = self._launched_save_offer()
        self._callback("pywOnLaunchResult", payload)

    def _launched_save_offer(self):
        snap = getattr(self, "_launch_snapshot", None)
        if not snap:
            return None
        try:
            return core.launch_save_offer(snap["cfg"], snap["name"], self.presets,
                                          self.store_extra, self._labs(), self._os_user(),
                                          launched=True)
        except Exception:  # noqa: BLE001 - an offer must never break a launch result
            LOG.exception("launched save offer failed")
            return None

    def _remember_launch(self, cfg):
        """Stash the params the takeover 'Click here' needs to re-open the
        dashboard (the cookie relay is one-shot, so a fresh form-login is done
        each time)."""
        self._last_launch = {
            "port": cfg.get("port", "8000"),
            "room_name": cfg.get("room_name", ""),
            "admin_username": cfg.get("admin_username", ""),
            "admin_password": cfg.get("admin_password", ""),
            "auto_login": cfg.get("auto_login", True),
        }

    def _run_resetdb(self, project, env):
        # CREATE_NO_WINDOW so the resetdb child never flashes its own console when
        # this launcher runs windowless under pythonw (the browser-mode .vbs). Its
        # stdio is fully piped here, so no console is needed. No-op off Windows.
        proc = subprocess.Popen(
            core.resetdb_command(), cwd=project, env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, creationflags=core._no_window_flags(),
        )
        try:
            proc.stdin.write("y\n")
            proc.stdin.flush()
        except (BrokenPipeError, OSError):
            pass
        for line in iter(proc.stdout.readline, ""):
            line = line.rstrip("\n")
            if line:
                self._log("out", line)
        proc.stdout.close()
        return proc.wait()

    def _startup_failure_message(self, server_proc=None):
        """The message shown when prodserver never became ready.

        Points the operator to the server terminal window (which holds the real
        traceback) and, when the child has already exited (easy to see on the
        Linux background path), surfaces its exit code.
        """
        base = ("The oTree server did not become ready — it may have crashed on "
                "startup (%s). Nothing was marked as launched. Check the server terminal "
                "window for the real error." % core.SERVER_START_FAILED_CAUSES)
        try:
            if server_proc is not None:
                code = server_proc.poll()
                if code is not None:
                    base += " (The server process already exited with code %s.)" % code
        except Exception:
            pass
        return base

    def _mark_run(self, cfg, config_name=""):
        """Stamp the just-launched saved config as run now, and return it.

        Prefers the SELECTED config's identity (``config_name``, the page's
        currentConfigName). A launch of an edited config WITHOUT saving is not stamped
        (Julian's PRINCIPLES 14 call, 2026-11-04): "Last run" next to a saved config says
        those saved settings ran, and picking it next time gives the saved settings, not
        what ran. The launch history records it as "<name> (changed)". The config is
        still returned, so it stays selected. Only when no selected identity is given
        (e.g. a headless one-click run) does it fall back to matching by config content.

        Runs on the launch WORKER thread, so it goes through the store lock: a
        UI-thread "save as new" cannot interleave with this stamp-and-save and
        clobber either change.
        """
        matched = {"preset": None}

        def _apply():
            preset = self._find(config_name) if config_name else None
            if preset is None:
                labs = core.lab_presets_from_store(self.store_extra)
                for candidate in self.presets:
                    if not core.configs_differ(core.follow_lab_room(candidate, labs), cfg):
                        preset = candidate
                        break
            if preset is not None:
                matched["preset"] = preset
                # The built-in Lab default is a launch TEMPLATE you launch FROM,
                # never a saved config, so it must NEVER record a run (Job 2).
                # Keep it as the matched/selected config, but do not stamp it.
                if (not core.is_builtin(preset)
                        and not core.launch_differs_from_config(cfg, preset, self._labs())):
                    preset["last_run"] = core.now_iso()

        try:
            self._mutate_store(_apply)
        except OSError:
            pass
        return matched["preset"]

    def _record_session(self, cfg, config_name, outcome, ready_seconds):
        """Append ONE launch line to data/sessions.jsonl (fable review F).

        Fail-soft in core, so it can never break a launch; logged alongside the
        _mark_run last_run stamp so every launch (success or ready-failure) is
        recorded. The author is the selected config's saved author when known.
        ``self._failure_reason`` is why a failed one failed.
        Mirror of the Tk LauncherApp._record_session.
        """
        preset = self._find(config_name) if config_name else None
        author = preset.get("author", "") if preset else ""
        core.record_session(
            cfg, config_name=config_name, author=author, outcome=outcome,
            server_ready_seconds=ready_seconds,
            lab_presets=core.lab_presets_from_store(self.store_extra),
            config_changed=core.launch_differs_from_config(cfg, preset, self._labs()),
            reason=getattr(self, "_failure_reason", ""))

    def _launched_config_state(self, matched):
        """Refreshed config rows + selected name for a live post-launch repaint.

        Re-derives the display order (built-in default pinned, then most-recently-
        launched first) so the just-stamped config jumps to its recency slot, and
        selects the config that was launched (the freshly stamped one) so the
        sidebar highlights it. READY-launch only -- the caller does not build this
        for a failed/not-ready launch, so a failure never restamps or reorders.
        """
        ordered = core.order_presets_for_display(self.presets)
        rows = [preset_row(p) for p in ordered]
        selected = ""
        if matched is not None:
            selected = matched.get("name", "")
        elif ordered:
            chosen = core.select_on_open(self.presets)
            selected = chosen.get("name", "") if chosen else ""
        return rows, selected


# ---------------------------------------------------------------------------
# Browser mode: the SAME Api served from a tiny stdlib HTTP server and opened in
# the default browser, so the web launcher runs on ANY Python (3.13 / 3.14
# included) with ZERO third-party dependencies -- no pywebview, no pythonnet.
#
# The page talks to Python two ways, exactly mirroring the pywebview bridge:
#   * REQUEST/RESPONSE:  POST /api/<method> with a JSON array of positional args
#     dispatches to the SAME Api object the pywebview js_api uses and returns the
#     method's JSON result. (The page's transport shim posts here when
#     window.pywebview is absent.)
#   * PUSH (worker -> page):  the Api's worker threads already deliver log lines,
#     status and launch/handoff results by calling ``self.window.evaluate_js(...)``.
#     In browser mode ``self.window`` is a BrowserBridge whose ``evaluate_js``
#     queues the snippet; a Server-Sent-Events stream (GET /events) hands each
#     snippet to the page, which evals it. So the entire existing launch /
#     resetdb streaming machinery works UNCHANGED -- only the transport differs.
#
# Only the Python standard library is used here (http.server, socketserver via
# ThreadingHTTPServer, threading, queue, json, webbrowser) plus otree_core.
# ---------------------------------------------------------------------------

WEB_DIR = os.path.join(HERE, "web")

# The browser-mode marker: injected as the very first thing inside <head> of the
# served index.html by the --browser HTTP server ONLY. It lets the page KNOW,
# deterministically and synchronously (before first paint), that it is running as
# the plain-browser launcher -- where there is no native folder picker -- so it
# hides Browse and shows the paste-the-path field. The pywebview native path
# (create_window(INDEX_HTML)) and a plain file:// open never inject it, so there
# Browse stays visible. This replaces the old, fragile (http/https + no
# window.pywebview.api) heuristic, which misfired on macOS pywebview (it serves
# the page over its own internal http server and injects window.pywebview.api
# only asynchronously, after first paint).
BROWSER_MODE_MARKER = "<script>window.__LAUNCHER_BROWSER_MODE__=true;</script>"


def _browser_mode_marker(token="", theme=""):
    """The <head> script the --browser server injects: it flags the page as the
    plain-browser launcher, hands it the per-run CSRF-style token the page must
    echo back on every POST /api (see the origin/token check in the handler), and
    hands it the persisted light/dark theme so the head script can apply it BEFORE
    first paint (no flash; browser-mode localStorage does not survive a new port,
    so the theme must come from the server)."""
    parts = ("window.__LAUNCHER_BROWSER_MODE__=true;"
             "window.__LAUNCHER_TOKEN__=%s;" % json.dumps(str(token or "")))
    if theme:
        parts += "window.__LAUNCHER_THEME__=%s;" % json.dumps(str(theme))
    return "<script>%s</script>" % parts


def _index_html_browser_mode(token=""):
    """Read index.html and inject the browser-mode marker right after <head>.

    Placed immediately after the opening ``<head>`` tag, BEFORE the page's own
    detection script, so ``window.__LAUNCHER_BROWSER_MODE__`` (and the per-run
    ``window.__LAUNCHER_TOKEN__``) are set synchronously before the detection
    script runs and before first paint (no Browse-button flicker). Only the
    --browser server calls this.
    """
    with open(INDEX_HTML, "r", encoding="utf-8") as fh:
        html = fh.read()
    try:
        theme = core.load_ui_theme()
    except Exception:
        theme = ""
    idx = html.find("<head>")
    if idx != -1:
        insert_at = idx + len("<head>")
        html = html[:insert_at] + "\n" + _browser_mode_marker(token, theme) + html[insert_at:]
    return html


class BrowserBridge(object):
    """Stand-in for a pywebview ``window`` on the browser path.

    The Api's worker threads call ``self.window.evaluate_js(snippet)`` to push
    log/status/handoff updates into the page. Here that snippet is fanned out to
    every connected Server-Sent-Events subscriber (usually one: the open page),
    which evaluates it -- the same effect pywebview's evaluate_js has, over HTTP.
    """

    def __init__(self):
        import queue  # noqa: F401  (imported lazily; stdlib only)
        self._queue_cls = queue.Queue
        self._subscribers = []
        self._lock = threading.Lock()
        # Clean self-shutdown driven by the page HEARTBEAT (browser mode). The open
        # page POSTs /api/heartbeat every few seconds; when the beats stop for
        # _hb_timeout seconds -- because the tab was closed -- the server shuts
        # ITSELF down (clean flush then exit). This is the ONLY process the launcher
        # ever stops; it never touches any oTree/experiment process. The Quit button
        # takes the same path via request_shutdown. Armed by enable_self_shutdown.
        self._shutdown = None
        self._hb_timeout = HEARTBEAT_TIMEOUT
        self._hb_interval = 3.0
        self._hb_last = None
        self._hb_seen = False
        # The tab's last-reported Page Visibility state. While True the watchdog
        # does NOT fire from missed beats (a hidden tab is expected to be throttled).
        self._hb_hidden = False
        self._shutting_down = False
        self._grace_mark = None

    def enable_self_shutdown(self, shutdown, heartbeat_timeout=HEARTBEAT_TIMEOUT,
                             check_interval=HEARTBEAT_CHECK_INTERVAL):
        """Arm the heartbeat watchdog: after the page's heartbeats stop for
        ``heartbeat_timeout`` seconds, call ``shutdown`` (httpd.shutdown) exactly
        once. Also the target of the Quit button (request_shutdown). Browser mode
        only; the pywebview window ends the process by its own close."""
        self._shutdown = shutdown
        self._hb_timeout = float(heartbeat_timeout)
        self._hb_interval = float(check_interval)
        threading.Thread(target=self._heartbeat_watchdog,
                         name="heartbeat-watchdog", daemon=True).start()

    def heartbeat(self, hidden=False):
        """Record a liveness beat from the open page (Api.heartbeat calls this).

        ``hidden`` is the page's current document.hidden state; it is remembered so
        the watchdog can suppress a shutdown while the tab is a throttled background
        tab (see _heartbeat_watchdog)."""
        with self._lock:
            self._hb_last = time.monotonic()
            self._hb_seen = True
            self._hb_hidden = bool(hidden)
            self._grace_mark = None

    def request_shutdown(self):
        """Shut the launcher's own server down now (the Quit button / hand-off)."""
        self._trigger_shutdown("quit requested")

    def page_went_away(self, grace=None):
        """The page says it is going: a closed tab, but just as well a reload or a typed
        address. Stop after a short grace unless a page comes back (page_is_here). Stops
        this process only; a server the launcher started is not touched (PRINCIPLES 15)."""
        wait = CLOSE_GRACE_SECONDS if grace is None else float(grace)
        with self._lock:
            if self._shutting_down or self._shutdown is None:
                return
            self._grace_mark = mark = object()

        def later():
            time.sleep(wait)
            with self._lock:
                still = self._grace_mark is mark
            if still:
                self._trigger_shutdown("the page went away and did not come back")
        threading.Thread(target=later, name="close-grace", daemon=True).start()

    def page_is_here(self):
        """A page load or a beat: a pending close from page_went_away is called off."""
        with self._lock:
            self._grace_mark = None

    def _heartbeat_watchdog(self):
        # Poll for a heartbeat gap. Only AFTER the first beat (a page actually
        # connected) does a gap count, so a slow browser open never trips it; once
        # the beats stop for longer than _hb_timeout the tab is gone -> shut down.
        #
        # A HIDDEN tab is never killed by this watchdog (item 8): the browser
        # throttles a background tab's timers, so its beats legitimately slow down or
        # pause. While the last-reported state is hidden we simply skip the gap check;
        # a real close still fires the /api/quit sendBeacon promptly. The tab tells us
        # the moment it is shown again (an un-throttled visibilitychange beat), which
        # resets the countdown.
        while True:
            time.sleep(self._hb_interval)
            with self._lock:
                if self._shutting_down or self._shutdown is None:
                    return
                seen = self._hb_seen
                last = self._hb_last
                hidden = self._hb_hidden
            if hidden:
                continue
            if seen and last is not None and (time.monotonic() - last) > self._hb_timeout:
                self._trigger_shutdown("heartbeat lost (browser tab closed)")
                return

    def _trigger_shutdown(self, reason):
        with self._lock:
            if self._shutting_down or self._shutdown is None:
                return
            self._shutting_down = True
            shutdown = self._shutdown
        LOG.info("browser mode: %s; shutting down the launcher's OWN server", reason)
        # shutdown() (httpd.shutdown) must not run on a serving thread; give it its
        # own. serve_forever then returns and run_browser's finally cleans up.
        threading.Thread(target=shutdown, name="server-shutdown", daemon=True).start()

    def subscribe(self):
        q = self._queue_cls()
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q):
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def evaluate_js(self, snippet):
        """Fan a JS snippet out to every connected page (worker threads only)."""
        with self._lock:
            subs = list(self._subscribers)
        for q in subs:
            q.put(snippet)

    def destroy(self):
        """The hand-off 'close the launcher' button. A browser tab cannot be
        force-closed by script the way a native window can, so we ask the page to
        try window.close(); then we shut the launcher's OWN server down cleanly
        (this stops only this Python process, never any oTree/experiment process)."""
        self.evaluate_js("window.close && window.close()")
        self.request_shutdown()


def _make_browser_handler(api, bridge, token="", allowed_origins=()):
    """Build the request handler class bound to this Api + bridge.

    ``token`` is the per-run secret the served page echoes back as the
    ``X-Launcher-Token`` header on every POST /api; ``allowed_origins`` is the set
    of ``Origin`` values a POST may carry (the server's own loopback origins).
    Together they reject a cross-site request another page in the same browser
    could otherwise fire at the local API (see do_POST); the genuine page always
    passes because it is same-origin and carries the injected token.
    """
    from http.server import BaseHTTPRequestHandler

    # Kept as a live reference (not copied) so run_browser can add the server's
    # real loopback origins to it AFTER the free port is known.

    class Handler(BaseHTTPRequestHandler):
        # Quiet the default one-line-per-request stderr spam; route to our log.
        def log_message(self, fmt, *args):
            LOG.debug("http: " + fmt, *args)

        def _send_json(self, obj, code=200):
            body = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, OSError):
                pass

        def _send_file(self, path):
            try:
                with open(path, "rb") as fh:
                    body = fh.read()
            except OSError:
                self.send_error(404, "Not found")
                return
            ctype = "text/html; charset=utf-8" if path.endswith(".html") \
                else "text/plain; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, OSError):
                pass

        def _send_index(self):
            # Serve index.html WITH the browser-mode marker injected, so the page
            # deterministically knows it is the plain-browser launcher (Browse
            # hidden). Only this --browser server does this injection.
            try:
                body = _index_html_browser_mode(token).encode("utf-8")
            except OSError:
                self.send_error(404, "Not found")
                return
            # A page load calls off a pending close. Never cached: a stored copy opened after
            # the launcher stopped is a page with nothing behind it.
            bridge.page_is_here()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, OSError):
                pass

        def _serve_static(self):
            # "/" -> index.html; otherwise a file under web/, path-traversal safe.
            rel = self.path.split("?", 1)[0].lstrip("/")
            if rel in ("", "index.html"):
                self._send_index()
                return
            target = os.path.normpath(os.path.join(WEB_DIR, rel))
            if not target.startswith(os.path.abspath(WEB_DIR) + os.sep):
                self.send_error(403, "Forbidden")
                return
            if os.path.isfile(target):
                self._send_file(target)
            else:
                self.send_error(404, "Not found")

        def _serve_events(self):
            # A long-lived Server-Sent-Events stream: each queued JS snippet is
            # delivered as one `data:` event for the page to eval. json.dumps in
            # the Api escapes newlines, so every snippet is a single SSE line.
            import queue as _queue
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            q = bridge.subscribe()
            try:
                self.wfile.write(b": connected\n\n")
                self.wfile.flush()
                while True:
                    try:
                        snippet = q.get(timeout=15)
                    except _queue.Empty:
                        self.wfile.write(b": ping\n\n")  # heartbeat
                        self.wfile.flush()
                        continue
                    self.wfile.write(("data: %s\n\n" % snippet).encode("utf-8"))
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                bridge.unsubscribe(q)

        # Icon paths the browser auto-requests but we do not ship. Answer them with
        # an empty 204 so they stop logging "code 404, message Not found" (item 11).
        _ICON_PATHS = frozenset((
            "/favicon.ico", "/apple-touch-icon.png",
            "/apple-touch-icon-precomposed.png"))

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path == "/events":
                self._serve_events()
            elif path in self._ICON_PATHS:
                # No content: quiet the harmless favicon / touch-icon probes.
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                self._serve_static()

        def do_POST(self):
            path = self.path.split("?", 1)[0]
            if not path.startswith("/api/"):
                self.send_error(404, "Not found")
                return
            # Reject a cross-site request another page in the same browser could
            # fire at this local API (its side effect would run even though the
            # response is unreadable). Three cheap, independent checks, ALL of which
            # the genuine same-origin page passes:
            #   * Content-Type application/json -- a simple cross-site POST can only
            #     set text/plain, form or multipart without triggering a CORS
            #     preflight this server never answers;
            #   * Origin (when the browser sends one) must be one of our own
            #     loopback origins -- a foreign page's Origin never matches;
            #   * X-Launcher-Token must equal the per-run secret injected into the
            #     served page -- a custom header also forces a preflight, so a
            #     cross-origin caller cannot even send it.
            # The pywebview js_api path is unaffected (it never reaches this server).
            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                self._send_json({"ok": False, "error": True,
                                 "message": "Bad content type."}, code=403)
                return
            origin = self.headers.get("Origin")
            if origin is not None and origin not in allowed_origins:
                self._send_json({"ok": False, "error": True,
                                 "message": "Bad origin."}, code=403)
                return
            # The genuine page sends the per-run token in the X-Launcher-Token
            # header. A page-close beacon (navigator.sendBeacon -> /api/quit) cannot
            # set custom headers, so the token is ALSO accepted from a ?token= query
            # parameter; the Origin check above still rejects a cross-site beacon.
            supplied = self.headers.get("X-Launcher-Token")
            if supplied is None:
                from urllib.parse import urlparse, parse_qs
                supplied = (parse_qs(urlparse(self.path).query).get("token") or [""])[0]
            if supplied != token:
                self._send_json({"ok": False, "error": True,
                                 "message": "Bad or missing launcher token."}, code=403)
                return
            method = path[len("/api/"):]
            # Only public, callable Api methods are reachable -- never a private
            # helper or a data attribute.
            fn = getattr(api, method, None)
            if method.startswith("_") or not callable(fn):
                self._send_json({"ok": False, "error": True,
                                 "message": "Unknown method %r." % method}, code=404)
                return
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length > 0 else b""
            try:
                args = json.loads(raw.decode("utf-8")) if raw else []
            except ValueError:
                args = []
            if not isinstance(args, list):
                args = [args]
            try:
                result = fn(*args)
            except Exception:
                LOG.exception("api dispatch %s failed", method)
                result = dict(_SAFE_ERROR)
            self._send_json(result)

    return Handler


def _pick_free_port(host="127.0.0.1"):
    """Return a currently-free TCP port on ``host`` by binding an ephemeral socket
    and releasing it. A generic utility (kept available for callers that need a
    known-free port); the in-app updater is notify-only and no longer self-spawns a
    new server. See run_git_pull / _ai/auto_update.md."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind((host, 0))
        return int(s.getsockname()[1])
    finally:
        s.close()


def _server_answers(port, host="127.0.0.1", timeout=0.75):
    """True if a launcher HTTP server is listening AND answering on ``port``. A GET
    of ``/`` (no API token needed) confirms a server is really serving its UI, not
    merely holding the socket. Any HTTP status counts as answering; a refused
    connection / timeout / error is False. Generic utility; the in-app updater is
    notify-only and no longer health-checks a self-spawned server."""
    import urllib.error
    import urllib.request
    url = "http://%s:%d/?probe=%d" % (host, port, int(time.time() * 1000))
    try:
        with urllib.request.urlopen(url, timeout=timeout):
            return True
    except urllib.error.HTTPError:
        return True          # answered with an HTTP error status = it IS serving
    except Exception:
        return False


def run_browser(host="127.0.0.1", port=0, open_browser=True):
    """Serve the web UI over a local HTTP server and open it in the browser.

    Binds to 127.0.0.1 only (never a public interface). ``port=0`` picks a free
    port. Returns 0 when the server stops. Uses only the standard library.
    """
    from http.server import ThreadingHTTPServer

    if not os.path.isfile(INDEX_HTML):
        LOG.error("UI not found at %s", INDEX_HTML)
        sys.stderr.write("Cannot find the UI at %s\n" % INDEX_HTML)
        return 2

    import secrets

    api = Api()
    bridge = BrowserBridge()
    api.window = bridge          # worker-thread pushes go through the SSE bridge
    api.browser_mode = True      # dialog methods fall back to paste-the-path

    # A per-run secret the served page echoes back on every POST /api, plus the
    # set of loopback origins a POST may carry -- filled in after the port is known.
    token = secrets.token_urlsafe(32)
    allowed_origins = set()

    class _Server(ThreadingHTTPServer):
        daemon_threads = True    # SSE threads never block shutdown
        allow_reuse_address = True

    # A fresh manual launch ALWAYS passes port=0 (an OS-chosen free port) so it can
    # never collide. An explicit --port (e.g. a test harness) binds attempt 1. The
    # retry + free-port fallback below is a last-ditch guard only: if a fixed port is
    # somehow taken it retries briefly, then takes any free port rather than dying.
    handler = _make_browser_handler(api, bridge, token, allowed_origins)
    httpd = None
    for attempt in range(6):
        try:
            httpd = _Server((host, port), handler)
            break
        except OSError as error:
            LOG.warning("port %s busy (attempt %d/6): %s", port, attempt + 1, error)
            time.sleep(0.3)
    if httpd is None:
        LOG.warning("requested port %s stayed busy; taking an OS-chosen free port", port)
        httpd = _Server((host, 0), handler)
    actual_port = httpd.server_address[1]
    # Record the bound port on the Api (browser_mode was set above). Harmless and
    # informational now that the updater is notify-only (no self-relaunch).
    api.current_port = actual_port
    for origin_host in (host, "127.0.0.1", "localhost"):
        allowed_origins.add("http://%s:%d" % (origin_host, actual_port))
    # Closing the browser tab must actually END this Python process. A clean close
    # fires an instant /api/quit beacon (the primary signal); the heartbeat watchdog
    # is only a generous ~60s fallback for a crash / sleep / lost network, and never
    # fires while the tab reports itself hidden, so a backgrounded but open tab is
    # never falsely killed (item 8). The Quit button takes the same path. This is the
    # ONLY process the launcher ever stops -- it never touches any oTree process.
    bridge.enable_self_shutdown(httpd.shutdown, heartbeat_timeout=HEARTBEAT_TIMEOUT,
                                check_interval=HEARTBEAT_CHECK_INTERVAL)
    url = "http://%s:%d/" % (host, actual_port)
    LOG.info("browser mode serving at %s", url)
    sys.stderr.write("\noTree Lab Launcher (browser mode) is serving at:\n  %s\n" % url)
    sys.stderr.write("Your browser should open automatically. Leave THIS window "
                     "open while you work; closing it stops the server.\n\n")
    if open_browser:
        try:
            import webbrowser
            webbrowser.open(url)
        except Exception:
            LOG.exception("webbrowser.open failed (open %s manually)", url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        LOG.info("browser mode: interrupted, shutting down")
    finally:
        httpd.server_close()
        # Release the launcher's OWN log file handle so the data/ folder is not
        # left locked (Windows) and can be deleted once the launcher is closed.
        _close_logging()
    return 0


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    # BROWSER MODE IS THE DEFAULT ON EVERY PLATFORM (v1.1.0). The launcher serves
    # its UI over a tiny stdlib HTTP server and opens it in the operator's DEFAULT
    # BROWSER, so it runs on ANY Python with ZERO third-party dependencies -- no
    # pywebview, no pythonnet, no pyobjc (the heavy, fragile deps that fail to
    # build on macOS Python 3.12). Flags:
    #   --window / --pywebview : OPT IN to the native pywebview desktop window
    #                            instead (only if pywebview is installed; it is
    #                            NOT needed for the normal path and the launcher
    #                            falls back to browser mode if it is missing).
    #   --browser              : force browser mode. Now the default, so this is
    #                            redundant; kept so existing shortcuts/scripts
    #                            (e.g. the Windows .vbs) that pass it still work.
    #   --port N               : bind the browser-mode server to a fixed port
    #                            (0 = free port).
    #   --no-open              : do not auto-open the browser (headless self-test).
    want_window = ("--window" in argv) or ("--pywebview" in argv)
    no_open = "--no-open" in argv
    # Browser mode unless the operator explicitly opts into the pywebview window.
    browser_mode = not want_window
    port = 0
    if "--port" in argv:
        try:
            port = int(argv[argv.index("--port") + 1])
        except (ValueError, IndexError):
            port = 0

    LOG.info("=" * 60)
    LOG.info("startup: otree_launcher_web on %s, python %s (browser_mode=%s)",
             sys.platform, sys.version.split()[0], browser_mode)
    LOG.info("log file: %s", LOG_PATH)
    # Upgrade an old data folder / load the live state BEFORE any UI exists.
    global STORAGE_RESULT
    STORAGE_RESULT = core.prepare_storage()
    if not STORAGE_RESULT.get("ok", True):
        LOG.warning("storage: %s", STORAGE_RESULT.get("message"))

    if want_window:
        try:
            import webview  # noqa: F401
        except ImportError:
            # Opted into the window but pywebview is not installed -> fall back to
            # browser mode instead of failing. Browser mode needs NOTHING beyond
            # the standard library.
            LOG.warning("pywebview not importable; falling back to browser mode")
            sys.stderr.write(
                "pywebview is not available, so starting in BROWSER mode "
                "(no pywebview / pythonnet needed).\n")
            browser_mode = True

    if browser_mode:
        return run_browser(port=port, open_browser=not no_open)

    # Opt-in pywebview window path: reached only when --window/--pywebview was
    # passed AND the import above succeeded (otherwise browser_mode is True and we
    # returned via run_browser).
    import webview
    LOG.info("pywebview %s", getattr(webview, "__version__", "?"))

    if not os.path.isfile(INDEX_HTML):
        LOG.error("UI not found at %s", INDEX_HTML)
        sys.stderr.write("Cannot find the UI at %s\n" % INDEX_HTML)
        return 2

    api = Api()
    window = webview.create_window(
        core.APP_NAME, INDEX_HTML, js_api=api,
        width=1120, height=820, min_size=(960, 680),
        background_color="#1b1b1c",
    )
    api.window = window
    # Older pywebview without window.events: the close box simply closes, as it used to.
    events = getattr(window, "events", None)
    if events is not None:
        events.closing += api._on_window_closing
    # devtools (right-click -> Inspect) let JS run against the privileged js_api
    # (e.g. append_settings_block), so they are OFF by default in the shipped
    # launcher and only enabled by an explicit opt-in env var for debugging.
    debug = webview_debug_enabled()
    if debug:
        LOG.warning("WebView devtools ENABLED via %s -- the js_api is reachable "
                    "from the browser Console. Do not use on a shared machine.",
                    DEBUG_ENV_VAR)
    LOG.info("webview.start(debug=%s)", debug)
    try:
        webview.start(debug=debug)
    except Exception:
        LOG.exception("webview.start crashed")
        raise
    LOG.info("webview.start returned; exiting")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - last-resort startup diagnostics
        _log_startup_crash(exc)
        raise
