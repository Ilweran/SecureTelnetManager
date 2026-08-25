#!/usr/bin/env python3
import os
import paramiko
import telnetlib
import time
import yaml

class SecureTelnetManager:
    def __init__(self, ssh_host, ssh_port, ssh_user, ssh_password):
        self.ssh_host = ssh_host
        self.ssh_port = ssh_port
        self.ssh_user = ssh_user
        self.ssh_password = ssh_password
        self.ssh_client = None
        self.tunnels = {}

    def connect_via_ssh(self):
        """Establish SSH connection to the console server."""
        self.ssh_client = paramiko.SSHClient()
        self.ssh_client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        print(f"Connecting to {self.ssh_host}:{self.ssh_port} via SSH...")
        try:
            self.ssh_client.connect(
                self.ssh_host, 
                port=self.ssh_port, 
                username=self.ssh_user, 
                password=self.ssh_password
            )
            print("✓ SSH connection established.")
        except Exception as e:
            print(f"✗ SSH Connection failed: {e}")
            raise

    def get_telnet_connection(self, tcp_port):
        """Create a Telnet object wrapped around an SSH Tunnel."""
        tcp_port = int(tcp_port)
        
        if tcp_port not in self.tunnels:
            print(f"  Opening SSH tunnel for Telnet on port {tcp_port}...")
            tunnel = self.ssh_client.get_transport().open_channel(
                "direct-tcpip",
                ("127.0.0.1", tcp_port),
                ("127.0.0.1", 0)
            )
            self.tunnels[tcp_port] = tunnel

        tunnel = self.tunnels[tcp_port]
        telnet_conn = telnetlib.Telnet()
        telnet_conn.sock = tunnel 
        return telnet_conn

    def load_device_inventory(self, yaml_file):
        """Load device parameters from YAML file."""
        try:
            with open(yaml_file, 'r') as f:
                data = yaml.safe_load(f)
            
            if not data or 'devices' not in data:
                raise ValueError("YAML file must contain a 'devices' key")
            
            inventory = []
            for device in data['devices']:
                normalized = self.normalize_device_params(device)
                inventory.append(normalized)
                
            print(f"✓ Loaded {len(inventory)} devices from {yaml_file}")
            return inventory

        except FileNotFoundError:
            print(f"✗ Error: YAML file not found at {yaml_file}")
            raise
        except yaml.YAMLError as e:
            print(f"✗ Error parsing YAML: {e}")
            raise

    def normalize_device_params(self, device):
        """Ensure all device dictionaries have consistent structure."""
        return {
            'device': device.get('device'),
            'tcpport': device.get('tcpport'),
            'lo0ip': device.get('lo0ip', ''),
            'sysid': device.get('sysid', ''),
            'network': device.get('network', {}),
            'netaip': device.get('network', {}).get('ip', ''),
            'netamask': device.get('network', {}).get('mask', '')
        }

    def resolve_ports_from_api(self, inventory, api_client, lab_path):
        """Enrich inventory with live Telnet ports fetched from the EVE-NG REST API.

        For each device whose 'device' name matches an EVE-NG node name, tcpport is
        updated to the currently assigned value. Devices with a static tcpport and no
        API match retain their existing value. If the API call fails entirely, all
        existing static ports are preserved and a warning is logged.
        """
        import logging
        logger = logging.getLogger(__name__)

        try:
            port_map = api_client.get_lab_nodes(lab_path)
        except Exception as e:
            logger.warning(
                f"EVE-NG API port resolution failed ({e}); using static ports from inventory"
            )
            return inventory

        for device in inventory:
            node_name = device.get('device', '')
            if node_name in port_map:
                resolved = port_map[node_name]
                if device.get('tcpport') and device['tcpport'] != resolved:
                    logger.info(
                        f"  {node_name}: port updated {device['tcpport']} → {resolved} (EVE-NG API)"
                    )
                else:
                    logger.info(f"  {node_name}: port {resolved} (EVE-NG API)")
                device['tcpport'] = resolved
            elif not device.get('tcpport'):
                logger.warning(
                    f"  {node_name}: not found in EVE-NG API and no static port — will be skipped"
                )

        return inventory

    def close_connections(self):
        """Close all SSH tunnels and the SSH connection."""
        for port, tunnel in self.tunnels.items():
            tunnel.close()
        self.tunnels.clear()
        if self.ssh_client:
            self.ssh_client.close()
        print("\n✓ All connections closed.")
