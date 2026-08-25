#!/usr/bin/env python3
"""
Standalone test script for EVE-NG REST API port resolution.

Phase 1 — discover: lists all folders and labs on the server so you can
           confirm the exact lab path format the API expects.
Phase 2 — resolve:  fetches nodes for the chosen lab and prints the
           resolved Telnet port for each node.
"""

import json
import getpass
import requests
from eve_ng_api import EVENGApiClient

EVE_HOST = "192.168.0.55"


def discover_labs(client):
    """Walk the folder tree and collect every .unl lab path found."""
    print("\n[2] Discovering labs on the server...")

    # Raw GET on /api/folders/ — shows root structure
    root = client.list_folders('/')
    print(f"\n    Raw /api/folders/ response:\n{json.dumps(root, indent=4)}\n")

    labs = []
    data = root.get('data', {})

    # EVE-NG folder responses include 'folders' and 'labs' keys
    for folder in data.get('folders', []):
        fname = folder.get('name', '')
        if not fname:
            continue
        try:
            sub = client.list_folders(f'/{fname}')
            sub_data = sub.get('data', {})
            for lab in sub_data.get('labs', []):
                lpath = f"{fname}/{lab.get('file', '')}"
                labs.append(lpath)
                print(f"    Found lab: {lpath}")
        except requests.HTTPError as e:
            print(f"    Could not list folder '{fname}': {e}")

    for lab in data.get('labs', []):
        lpath = lab.get('file', '')
        if lpath:
            labs.append(lpath)
            print(f"    Found lab (root): {lpath}")

    return labs


def resolve_nodes(client, lab_path):
    """Fetch nodes for lab_path and print name→port table."""
    print(f"\n[3] Fetching nodes for lab '{lab_path}'...")

    # Also print the raw response so we can inspect the 'url' field format
    path = lab_path.lstrip('/')
    resp = client.session.get(
        f"{client.base_url}/labs/{path}/nodes",
        timeout=10
    )
    print(f"    HTTP status: {resp.status_code}")

    if not resp.ok:
        print(f"    Error body : {resp.text}")
        return

    raw = resp.json()
    print(f"\n    Raw /api/labs/{path}/nodes response:")
    print(json.dumps(raw, indent=4))

    port_map = client.get_lab_nodes(lab_path)

    if not port_map:
        print("\n    No nodes with a telnet:// URL found.")
        print("    Check the 'url' field in the raw response above.")
        return

    col_w = max(len(n) for n in port_map) + 2
    print(f"\n    {'Node':<{col_w}} Telnet Port")
    print(f"    {'-' * col_w} -----------")
    for name, port in sorted(port_map.items()):
        print(f"    {name:<{col_w}} {port}")


def main():
    print(f"\n=== EVE-NG API Diagnostic Test — {EVE_HOST} ===")

    username = input("\nEVE-NG API username [admin]: ").strip() or "admin"
    password = getpass.getpass(f"EVE-NG API password for {username}: ")

    client = EVENGApiClient(EVE_HOST)

    print(f"\n[1] Logging in to {client.base_url} ...")
    try:
        resp = client.login(username, password)
        print(f"    Status : {resp.get('status')}")
        print(f"    Message: {resp.get('message')}")
    except Exception as e:
        print(f"    FAILED : {e}")
        return

    labs = discover_labs(client)

    if not labs:
        print("\n    No labs discovered automatically.")
        print("    You can still enter a path manually below.")

    lab_path = input(
        "\nEnter lab path to inspect (e.g. admin/mylab.unl), "
        "or press Enter to skip: "
    ).strip()

    if lab_path:
        resolve_nodes(client, lab_path)

    print("\n[4] Logging out...")
    client.logout()
    print("    Done.\n")


if __name__ == "__main__":
    main()
