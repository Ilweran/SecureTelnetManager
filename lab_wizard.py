#!/usr/bin/env python3
"""
lab_wizard.py — Entry point for the EVE-NG Lab Configuration Wizard.

All class definitions, constants, and helper functions live in wizard_core.py.
This file contains only the main() orchestration sequence.
"""

import getpass
from wizard_core import LabWizard

EVE_HOST = "192.168.0.55"


def main():
    print("\n" + "=" * 60)
    print("  EVE-NG Lab Configuration Wizard")
    print("=" * 60)

    username = input("\nEVE-NG API username [admin]: ").strip() or "admin"
    password = getpass.getpass("EVE-NG API password for {}: ".format(username))

    wizard = LabWizard(EVE_HOST)

    wizard.connect(username, password)
    wizard.fetch_template_metadata()
    wizard.select_lab()
    wizard.discover_nodes()
    wizard.run_shared_wizard()
    wizard.run_device_wizard()
    wizard.review_and_save_yaml()
    wizard.review_and_save_template()
    wizard.disconnect()


if __name__ == "__main__":
    main()
