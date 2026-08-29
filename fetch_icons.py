#!/usr/bin/env python3
"""
fetch_icons.py — Entry point for mirroring EVE-NG's device icon set locally.

All connection and transfer logic lives in icon_fetch_core.py.
This file contains only the main() orchestration sequence.

Usage:
    python3 fetch_icons.py
"""

import os
import sys

import paramiko

from connection_params import ConnectionParameters
from icon_fetch_core import (
    connect_ssh,
    find_remote_icons_dir,
    download_icons,
    DEFAULT_LOCAL_ICONS_DIR,
)

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))


def main():
    print('\n' + '=' * 60)
    print('  EVE-NG Icon Sync')
    print('=' * 60)

    params = ConnectionParameters()
    params.get_ssh_parameters()

    ssh_client = connect_ssh(
        params.ssh_host, params.ssh_port, params.ssh_user, params.ssh_password
    )

    try:
        sftp = paramiko.SFTPClient.from_transport(ssh_client.get_transport())
        try:
            try:
                remote_dir = find_remote_icons_dir(sftp)
            except FileNotFoundError as e:
                print(f"  ! {e}")
                remote_dir = input(
                    "  Enter the remote icons directory manually "
                    "(or Enter to abort): "
                ).strip()
                if not remote_dir:
                    sys.exit(1)
            print(f"  + Remote icons directory: {remote_dir}")

            local_dir = os.path.join(SCRIPT_DIR, DEFAULT_LOCAL_ICONS_DIR)
            print(f"Downloading icons to {local_dir} ...")
            downloaded, skipped = download_icons(sftp, remote_dir, local_dir)
            print(f"\n  + {downloaded} icon(s) downloaded, {skipped} file(s) skipped.")
        finally:
            sftp.close()
    finally:
        ssh_client.close()
        print("\n✓ Connection closed.")

    print('=' * 60 + '\n')


if __name__ == '__main__':
    main()
