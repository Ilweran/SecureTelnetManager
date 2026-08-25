#!/usr/bin/env python3
import os
import paramiko
import telnetlib
import time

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

    def close_connections(self):
        """Close all SSH tunnels and the SSH connection."""
        for port, tunnel in self.tunnels.items():
            tunnel.close()
        self.tunnels.clear()
        if self.ssh_client:
            self.ssh_client.close()
        print("\n✓ All connections closed.")
