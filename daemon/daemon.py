#!/usr/bin/env python3
# TODO: handle the keyboard interrupt
"""Follow configured system log files and forward new records to Fluentd."""
import yaml
import os
import platform
import sys
import time
import json
from pathlib import Path

from fluent import sender

def load_config(config_path):
    """Resolve log paths from saved setup settings or the platform-specific YAML configuration."""
    with open(config_path, "r") as f:
        data = yaml.safe_load(f) or {}

    # Choices saved by the dashboard setup page take priority over the YAML file.
    settings_path = Path(__file__).resolve().parent.parent / "config" / "model_settings.json"
    # A missing or invalid settings file just means we fall back to YAML.
    try:
        saved = json.loads(settings_path.read_text(encoding="utf-8"))
        if saved.get("setup_complete") and saved.get("log_paths"):
            return saved["log_paths"]
    except (FileNotFoundError, json.JSONDecodeError, AttributeError):
        pass

    # Prefer paths configured for this OS; keep the old `logs` key as a
    # fallback so existing config files continue to work.
    logs_by_os = data.get("logs_by_os", {})
    operating_system = platform.system()
    if operating_system in logs_by_os:
        print(f"Detected operating system: {operating_system}")
        return logs_by_os[operating_system] or []
    if "logs" in data:
        print(
            f"No log paths configured for {operating_system}; "
            "using the generic 'logs' list."
        )
        return data["logs"] or []
    print(
        f"No log paths configured for operating system {operating_system}. "
        "Add it under 'logs_by_os' in the config file.",
        file=sys.stderr,
    )
    return []

def tail_files(file_paths):
    """Open files at their current end and track their inode for rotation checks."""
    handles = {}
    # A file that cannot be opened here is skipped and not retried later.
    for path in file_paths:
        try:
            fd = open(path, "r", encoding="utf-8", errors="replace")
            fd.seek(0, os.SEEK_END)  # start at end (like tail -f)
            handles[path] = {
                "fd": fd,
                "inode": os.fstat(fd.fileno()).st_ino,
            }
        except Exception as e:
            print(f"Error opening {path}: {e}", file=sys.stderr)
    return handles

def follow_logs(config_path):
    """Watch configured files and forward appended log lines to Fluentd."""
    log_files = load_config(config_path)
    if not log_files:
        print("No log files found in config.")
        return

    # setup fluentd logger (read from config.yaml)
    with open(config_path, "r") as f:
        data = yaml.safe_load(f) or {}
    fluentd_config = data.get("fluentd", {})
    # Records are tagged "myapp.log" (this prefix plus the label passed to emit).
    fluent_sender = sender.FluentSender(
        "myapp",
        host=fluentd_config.get("host", "127.0.0.1"),
        port=int(fluentd_config.get("port", 24224)),
    )

    # Open and watch files
    handles = tail_files(log_files)
    if not handles:
        print("No configured log files could be opened.", file=sys.stderr)
        fluent_sender.close()
        return

    print("Watching logs... (Ctrl+C to exit)", flush=True)
    try:
        # Poll forever; each pass forwards whatever was appended since the last one.
        while True:
            for path, state in handles.items():
                fd = state["fd"]
                # The path can briefly disappear during rotation; check again next pass.
                try:
                    path_stat = os.stat(path)
                except FileNotFoundError:
                    continue

                # A new inode means the path now points to a different file (rotation).
                # A size below our read position means the same file was emptied (truncation).
                if path_stat.st_ino != state["inode"]:
                    fd.close()
                    fd = open(path, "r", encoding="utf-8", errors="replace")
                    state["fd"] = fd
                    state["inode"] = path_stat.st_ino
                    print(f"Detected log rotation: {path}", flush=True)
                elif path_stat.st_size < fd.tell():
                    fd.seek(0)
                    print(f"Detected log truncation: {path}", flush=True)

                line = fd.readline()
                while line:
                    log_line = line.strip()
                    if log_line:
                        # Keep the source path so later stages can tell the log files apart.
                        sent = fluent_sender.emit(
                            "log", {"file": path, "message": log_line}
                        )
                        if sent:
                            print(f"Sent to Fluentd: [{path}] {log_line}", flush=True)
                        else:
                            print(
                                f"Failed to send log to Fluentd: {fluent_sender.last_error}",
                                file=sys.stderr,
                                flush=True,
                            )
                            # Reset so the next failure does not report this stale error.
                            fluent_sender.clear_last_error()
                    line = fd.readline()
            time.sleep(0.25)
    finally:
        fluent_sender.close()
        for state in handles.values():
            state["fd"].close()


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(f"Usage: {sys.argv[0]} <config.yaml>")
        sys.exit(1)

    follow_logs(sys.argv[1])
