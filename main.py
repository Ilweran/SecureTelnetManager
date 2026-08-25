#!/usr/bin/env python3
"""
SecureTelnetManager - Main Entry Point

Network automation script that:
1. Connects to a console server via SSH
2. Establishes Telnet tunnels to network devices
3. Auto-detects device vendors using multi-method detection
4. Applies Jinja2-templated configurations
5. Supports both auto-detection and manual vendor override

Author: Network Automation Team
Version: 2.0
"""

import os
import sys
import json
import time
import jinja2
import logging
from datetime import datetime
from SecureTelnetManager import SecureTelnetManager
from network_devices import DeviceFactory, CiscoIOSDevice
from connection_params import ConnectionParameters
from eve_ng_api import EVENGApiClient

# =============================================================================
# CONFIGURATION
# =============================================================================

class Config:
    """Centralized configuration for the automation script."""
    SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
    TEMPLATES_DIR = os.path.join(SCRIPT_DIR, "config_templates")
    YAML_FILE = os.path.join(TEMPLATES_DIR, "hosts.yaml")
    JINJA_TEMPLATE = os.path.join(TEMPLATES_DIR, "template_R.j2")
    LOG_FILE = os.path.join(SCRIPT_DIR, "logs", f"automation_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log")
    DEVICE_TIMEOUT = 10  # Seconds to wait for device responses
    COMMAND_DELAY = 0.5  # Seconds between commands
    RETRY_ATTEMPTS = 2   # Number of retries on failure

# =============================================================================
# LOGGING SETUP
# =============================================================================

def setup_logging():
    """Configure logging for the automation script."""
    # Ensure logs directory exists
    os.makedirs(os.path.dirname(Config.LOG_FILE), exist_ok=True)
    
    # Configure logging
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(levelname)s - %(message)s',
        handlers=[
            logging.FileHandler(Config.LOG_FILE),
            logging.StreamHandler(sys.stdout)
        ]
    )
    return logging.getLogger(__name__)

logger = setup_logging()

# =============================================================================
# HELPER FUNCTIONS
# =============================================================================

def print_header(text, char="=", width=60):
    """Print a formatted section header."""
    print(f"\n{char * width}")
    print(f" {text}")
    print(f"{char * width}\n")

def print_device_status(device_name, status, details=""):
    """Print device configuration status with emoji indicators."""
    icons = {
        'success': '✓',
        'failed': '✗',
        'warning': '⚠',
        'info': 'ℹ'
    }
    icon = icons.get(status, '•')
    print(f"  {icon} [{device_name}] {details}")

def validate_inventory(inventory):
    """Validate the loaded device inventory after port resolution."""
    if not inventory:
        raise ValueError("Device inventory is empty")

    for i, device in enumerate(inventory):
        if not device.get('device'):
            raise ValueError(f"Device {i}: Missing required field 'device'")
        if not device.get('tcpport'):
            logger.warning(
                f"Device '{device.get('device', i)}': no tcpport resolved — "
                "it will be skipped (check that the node name in hosts.yaml matches "
                "the EVE-NG lab node label exactly)"
            )

    configurable = [d for d in inventory if d.get('tcpport')]
    if not configurable:
        raise ValueError(
            "No devices have a resolved tcpport. "
            "Verify the EVE-NG API credentials and lab path, "
            "and ensure node names in hosts.yaml match EVE-NG node labels."
        )

    logger.info(
        f"Inventory validation: {len(configurable)}/{len(inventory)} device(s) ready to configure"
    )
    return True

def render_template(template_path, device_info):
    """Render Jinja2 template with device parameters."""
    try:
        with open(template_path, 'r') as f:
            template_content = f.read()
        
        template = jinja2.Template(template_content)
        config_lines = template.render(device_info).split('\n')
        
        # Filter out empty lines
        config_lines = [line for line in config_lines if line.strip()]
        
        logger.debug(f"Rendered {len(config_lines)} configuration lines for {device_info['device']}")
        return config_lines
    
    except FileNotFoundError:
        logger.error(f"Template file not found: {template_path}")
        raise
    except jinja2.TemplateError as e:
        logger.error(f"Jinja2 template error: {e}")
        raise

# =============================================================================
# DEVICE CONFIGURATION WORKFLOW
# =============================================================================

def configure_single_device(session, device_info, device_creds, template_path):
    """
    Configure a single network device.
    
    Args:
        session: SecureTelnetManager instance
        device_info: Dictionary with device parameters
        device_creds: Dictionary with device credentials
        template_path: Path to Jinja2 template
    
    Returns:
        bool: True if successful, False otherwise
    """
    device_name = device_info['device']
    tcp_port = device_info['tcpport']
    
    print_device_status(device_name, 'info', f"Starting configuration (TCP port {tcp_port})")
    
    try:
        # Step 1: Get Telnet connection via SSH tunnel
        logger.debug(f"Opening Telnet connection to {device_name} on port {tcp_port}")
        telnet_conn = session.get_telnet_connection(tcp_port)
        
        # Step 2: Detect vendor (with optional override from YAML)
        vendor_override = device_info.get('vendor', None)
        logger.debug(f"Vendor override: {vendor_override if vendor_override else 'Auto-detect'}")
        
        device_obj = DeviceFactory.detect_and_create(
            telnet_conn,
            device_info,
            manual_vendor=vendor_override
        )
        
        # Step 3: Authenticate to device
        print_device_status(device_name, 'info', "Authenticating...")
        device_obj.authenticate(device_creds)
        
        # Step 4: Detect version and populate metadata
        device_obj.detect_version_info()
        
        # Log device metadata
        logger.info(f"Device {device_name} metadata: {json.dumps(device_obj.dev_data, indent=2)}")
        print_device_status(device_name, 'info', 
                          f"Vendor: {device_obj.dev_data['vendor']} "
                          f"(confidence: {device_obj.dev_data.get('detection_confidence', 'N/A')}%)")
        
        # Step 5: Render configuration template
        print_device_status(device_name, 'info', "Rendering configuration template...")
        config_lines = render_template(template_path, device_info)
        
        # Step 6: Apply configuration
        print_device_status(device_name, 'info', f"Applying {len(config_lines)} configuration commands...")
        device_obj.apply_configuration(config_lines)
        
        # Step 7: Verify configuration (optional)
        # verify_output = device_obj.send_command("show running-config")
        # logger.debug(f"Configuration verification: {verify_output[:500]}")
        
        print_device_status(device_name, 'success', "Configuration completed successfully")
        logger.info(f"✓ Successfully configured {device_name}")
        return True
        
    except Exception as e:
        print_device_status(device_name, 'failed', f"Configuration failed: {str(e)}")
        logger.error(f"✗ Failed to configure {device_name}: {e}", exc_info=True)
        return False

def configure_all_devices(session, inventory, device_creds, template_path):
    """
    Configure all devices in the inventory.
    
    Args:
        session: SecureTelnetManager instance
        inventory: List of device dictionaries
        device_creds: Dictionary with device credentials
        template_path: Path to Jinja2 template
    
    Returns:
        dict: Summary statistics
    """
    stats = {
        'total': len(inventory),
        'successful': 0,
        'failed': 0,
        'devices': []
    }
    
    print_header(f"CONFIGURING {stats['total']} DEVICES", char="=")
    
    for i, device_info in enumerate(inventory, 1):
        print(f"\n[Device {i}/{stats['total']}]")
        
        success = configure_single_device(
            session,
            device_info,
            device_creds,
            template_path
        )
        
        stats['devices'].append({
            'name': device_info['device'],
            'success': success,
            'tcpport': device_info['tcpport']
        })
        
        if success:
            stats['successful'] += 1
        else:
            stats['failed'] += 1
        
        # Small delay between devices
        if i < stats['total']:
            time.sleep(1)
    
    return stats

def print_summary(stats):
    """Print configuration summary."""
    print_header("CONFIGURATION SUMMARY", char="=")
    
    print(f"  Total Devices:    {stats['total']}")
    print(f"  Successful:       {stats['successful']} ✓")
    print(f"  Failed:           {stats['failed']} ✗")
    print(f"  Success Rate:     {(stats['successful']/stats['total']*100):.1f}%")
    
    if stats['failed'] > 0:
        print(f"\n  Failed Devices:")
        for device in stats['devices']:
            if not device['success']:
                print(f"    - {device['name']} (Port {device['tcpport']})")
    
    print(f"\n  Log File: {Config.LOG_FILE}")
    print_header("AUTOMATION COMPLETE", char="=")

# =============================================================================
# MAIN EXECUTION
# =============================================================================

def main():
    """Main entry point for the automation script."""
    
    try:
        # =========================================================================
        # STEP 1: Initialize and Get Credentials
        # =========================================================================
        print_header("SECURE TELNET MANAGER v2.0", char="*")
        
        param_manager = ConnectionParameters()
        param_manager.get_parameters_from_user()
        param_manager.get_eve_api_parameters()
        
        # =========================================================================
        # STEP 2: Initialize SSH Connection to Console Server
        # =========================================================================
        session = SecureTelnetManager(
            ssh_host=param_manager.ssh_host,
            ssh_port=param_manager.ssh_port,
            ssh_user=param_manager.ssh_user,
            ssh_password=param_manager.ssh_password
        )
        
        try:
            session.connect_via_ssh()
        except Exception as e:
            logger.error(f"Failed to connect to console server: {e}")
            print_device_status("CONSOLE SERVER", 'failed', f"SSH connection failed: {e}")
            sys.exit(1)
        
        # =========================================================================
        # STEP 3: Load Device Inventory from YAML
        # =========================================================================
        print_header("LOADING DEVICE INVENTORY", char="-")

        try:
            inventory = session.load_device_inventory(Config.YAML_FILE)
        except Exception as e:
            logger.error(f"Failed to load inventory: {e}")
            print_device_status("INVENTORY", 'failed', str(e))
            session.close_connections()
            sys.exit(1)

        # =========================================================================
        # STEP 3a: Resolve Live Telnet Ports via EVE-NG REST API
        # =========================================================================
        print_header("RESOLVING TELNET PORTS VIA EVE-NG API", char="-")

        api_client = EVENGApiClient(param_manager.ssh_host)
        try:
            api_client.login(param_manager.eve_api_user, param_manager.eve_api_password)
            inventory = session.resolve_ports_from_api(
                inventory, api_client, param_manager.lab_path
            )
            api_client.logout()
        except Exception as e:
            logger.warning(
                f"EVE-NG API login failed ({e}); falling back to static ports in hosts.yaml"
            )

        try:
            validate_inventory(inventory)
        except Exception as e:
            logger.error(f"Inventory validation failed: {e}")
            print_device_status("INVENTORY", 'failed', str(e))
            session.close_connections()
            sys.exit(1)
        
        # =========================================================================
        # STEP 4: Get Device Credentials
        # =========================================================================
        device_creds = param_manager.get_device_credentials()
        logger.info("Device credentials loaded")
        
        # =========================================================================
        # STEP 5: Configure All Devices
        # =========================================================================
        stats = configure_all_devices(
            session=session,
            inventory=inventory,
            device_creds=device_creds,
            template_path=Config.JINJA_TEMPLATE
        )
        
        # =========================================================================
        # STEP 6: Print Summary and Cleanup
        # =========================================================================
        print_summary(stats)
        
        session.close_connections()
        
        # Exit with appropriate code
        sys.exit(0 if stats['failed'] == 0 else 1)
        
    except KeyboardInterrupt:
        print("\n\n⚠ Automation interrupted by user")
        logger.warning("Automation interrupted by user (Ctrl+C)")
        if 'session' in locals():
            session.close_connections()
        sys.exit(130)
    
    except Exception as e:
        print(f"\n✗ Critical error: {e}")
        logger.critical(f"Critical error: {e}", exc_info=True)
        if 'session' in locals():
            session.close_connections()
        sys.exit(1)

if __name__ == "__main__":
    main()
