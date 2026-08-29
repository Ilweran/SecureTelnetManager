#!/usr/bin/env python3
"""
icon_fetch_core.py — Definitions for mirroring EVE-NG's device icon set
from the EVE-NG server filesystem to a local assets directory.

Imported by fetch_icons.py (entry point).
"""

import os
import sys
import stat
import posixpath

try:
    import paramiko
except ImportError:
    print("ERROR: paramiko is required.  Run: pip3 install paramiko")
    sys.exit(1)

# Candidate remote paths to probe, in priority order — standard EVE-NG path first.
CANDIDATE_ICON_DIRS = [
    '/opt/unetlab/html/images/icons',
    '/opt/ovf/html/images/icons',   # some EVE-NG Pro/OVF builds
]

DEFAULT_LOCAL_ICONS_DIR = 'assets/eve_icons'


def connect_ssh(ssh_host, ssh_port, ssh_user, ssh_password):
    """Open a paramiko SSHClient — mirrors SecureTelnetManager.connect_via_ssh."""
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    print(f"Connecting to {ssh_host}:{ssh_port} via SSH...")
    try:
        client.connect(ssh_host, port=ssh_port, username=ssh_user, password=ssh_password)
        print("✓ SSH connection established.")
    except Exception as e:
        print(f"✗ SSH Connection failed: {e}")
        raise
    return client


def find_remote_icons_dir(sftp):
    """Probe CANDIDATE_ICON_DIRS via sftp.stat(); return the first that exists.

    Raises FileNotFoundError if none exist — caller decides whether to prompt
    the user for a manual path.
    """
    for candidate in CANDIDATE_ICON_DIRS:
        try:
            sftp.stat(candidate)
            return candidate
        except FileNotFoundError:
            continue
    raise FileNotFoundError(
        "Could not locate an EVE-NG icons directory in any of: {}".format(
            ', '.join(CANDIDATE_ICON_DIRS)))


def list_remote_tree(sftp, remote_dir):
    """Recursively list file paths under remote_dir via SFTP.

    Returns a flat list of remote file paths, walking subdirectories if any
    exist (EVE-NG's icons dir is expected flat, but this handles the general
    case safely). Skips dotfile/dot-directory entries (e.g. a '.git' the
    icons directory may be under version control with on the server — its
    internals aren't icons and would just bloat the local mirror). Uses
    posixpath since the remote side is always POSIX.
    """
    files = []
    for entry in sftp.listdir_attr(remote_dir):
        if entry.filename.startswith('.'):
            continue
        remote_path = posixpath.join(remote_dir, entry.filename)
        if stat.S_ISDIR(entry.st_mode):
            files.extend(list_remote_tree(sftp, remote_path))
        else:
            files.append(remote_path)
    return files


def download_icons(sftp, remote_dir, local_dir, extensions=None):
    """Download every file under remote_dir into local_dir (mirroring subpaths).

    extensions: optional tuple of lowercase suffixes to include (e.g. ('.png',));
    None means mirror everything found — the real file types aren't confirmed
    up front, and the directory is small, so filtering is left off by default.

    Returns (downloaded_count, skipped_count).
    """
    os.makedirs(local_dir, exist_ok=True)
    remote_files = list_remote_tree(sftp, remote_dir)
    downloaded, skipped = 0, 0
    for remote_path in remote_files:
        if extensions and not remote_path.lower().endswith(extensions):
            skipped += 1
            continue
        rel = posixpath.relpath(remote_path, remote_dir)
        local_path = os.path.join(local_dir, rel.replace('/', os.sep))
        os.makedirs(os.path.dirname(local_path) or local_dir, exist_ok=True)
        sftp.get(remote_path, local_path)
        downloaded += 1
        print(f"  + {rel}")
    return downloaded, skipped
