#!/usr/bin/env python3

import os
import paramiko
import re
import telnetlib
import time
import csv
import jinja2
import json
import credsmanager
from connection_params import ConnectionParameters

"""
Connect
For each command
    Send command
    Receive output
"""


class SecureTelnetManager:
    PROMPT_REGEX = rb"[\w-]+[>#]\s?"

    def __init__(self, ssh_host, ssh_port, ssh_user, ssh_password):
        self.ssh_host = ssh_host
        self.ssh_port = ssh_port
        self.ssh_user = ssh_user
        self.ssh_password = ssh_password
        self.ssh_client = None
        self.tunnels = {}  # Store tunnels for different telnet ports

    def connect_via_ssh(self):
        """ Establish an SSH connection to the remote server. """
        self.ssh_client = paramiko.SSHClient()
        self.ssh_client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

        print(f"Connecting to {self.ssh_host} via SSH...")
        self.ssh_client.connect(self.ssh_host, port=self.ssh_port, username=self.ssh_user, password=self.ssh_password)
        print("SSH connection established.")

    def open_telnet_tunnel(self, tcp_port):
        """ Open an SSH tunnel for Telnet to a specific port. """
        if tcp_port in self.tunnels:
          print(f"Reusing existing tunnel for port {tcp_port}")
          return self.tunnels[tcp_port]

        print(f"Opening SSH tunnel for Telnet on port {tcp_port}...")
        tunnel = self.ssh_client.get_transport().open_channel("direct-tcpip",
                                                             ("127.0.0.1", tcp_port),
                                                             ("127.0.0.1", 0))
        # DEBUG output - print tunnel info
        print(tunnel)
        self.tunnels[tcp_port] = tunnel
        return tunnel

    def send_no_read(self, telnet_conn, command: str):
        command_to_send = command.encode('ascii')
        # DEBUGGING output
        # print(command_to_send)
        telnet_conn.write(bytes(command_to_send) + b"\r")

    def parse_prompt(self, device, telnet_conn):
        cli_mode = ""
        output_login = ""
        output_enable = ""
        output_enablepwd = ""
        telnet_conn.write(b"\r")
        output = telnet_conn.read_until(b"[>#]", timeout=2)
        output = output.decode('ascii')
        cli_mode = output
        print(cli_mode)

        # Check if initial configuration dialog is proposed. Decline.
        if "initial configuration dialog? [yes/no]:" in output:
            self.send_no_read(telnet_conn, "no")
            print("Pause for 30 seconds to let router to fully boot ...")
            time.sleep(30)
            # Test CLI mode once again
            telnet_conn.write(b"\r")
            output = telnet_conn.read_until(b"[>#]", timeout=2)
            output = output.decode('ascii')
      
        # Check if login is required
        if "login:" in output:
            self.creds = CredentialsManager()
            user, pwd = self.creds.get_credentials()
            self.send_no_read(telnet_conn, user)
            output_login = telnet_conn.read_until(b"[>#]", timeout=2)
            output_login = output_login.decode('ascii')
            if "Password:" in output_login:
                self.send_no_read(telnet_conn, pwd)
                output_pwd = telnet_conn.read_until(b"[>#]", timeout=2)
                output_pwd = output_pwd.decode('ascii')
                cli_mode = output_pwd
        # If the router is already at a prompt (R1>, Router>), proceed normally

        elif output.strip() and re.search("[\w-]+>", output):
            print(f"Detected user mode on {device}")
            # Enter privileged EXEC mode
            self.send_no_read(telnet_conn, "enable")
            output_enable = telnet_conn.read_until(b"[>#]", timeout=2)
            output_enable = output_enable.decode('ascii')
            cli_mode = output_enable
            #print(f"{cli_mode}" + output)
            if "Password:" in output_enable:
                self.send_no_read(telnet_conn, "Cisc0123")
                output_enablepwd = telnet_conn.read_until(b"[>#]", timeout=2)
                output_enablepwd = output_enablepwd.decode('ascii')
                cli_mode = output_enablepwd
            if cli_mode.strip() and re.search("[\w-]+#", cli_mode):
                print(f"Successfully entered privileged mode on {device}")
        
        elif cli_mode.strip() and re.search("[\w-]+#", cli_mode):
            print(f"Detected privileged mode on {device}")

        # Disable domain lookup to prevent "Translating" issues
        self.send_no_read(telnet_conn, "terminal length 0")
        self.send_no_read(telnet_conn, "conf t")
        self.send_no_read(telnet_conn, "no ip domain-lookup")
        self.send_no_read(telnet_conn, "end")
        self.send_no_read(telnet_conn, "conf t")

    def find(self, expected):
        output = self.connection.read_until(bytes(expected, encoding="ascii"))
        print(output.decode("ascii"), end="")
        return output

    def expected_regex(self):
        return self.PROMPT_REGEX.format(self.base_prompt)

    def prepare_device_params(self, csv_file):
        inventory = {} # Dictionary of commands for each device
        inv_list = [] # The list of dictionaries for devices

        # Parse the CSV file
        with open(csv_file) as f:
            read_csv = csv.DictReader(f)
            for vals in read_csv:
                # Create a list of dictionaries based on the CSV file
                # Each dictionary describes one specific device in the lab
                for item in vals:
                    inventory[item] = vals[item]
                # Build a list with each row as a dictionary element
                inv_list.append(inventory.copy())
        return inv_list

    def configure_device(self, device_name, tcp_port, commands):
        """ Connect to a device via Telnet over SSH tunnel and send commands. """
        tcp_port = int(tcp_port)
        tunnel = self.open_telnet_tunnel(tcp_port)
        print(f"Connecting to {device_name} (Telnet port {tcp_port})...")
        telnet_conn = telnetlib.Telnet()
        telnet_conn.sock = tunnel  # Use SSH tunnel as the Telnet socket
        self.parse_prompt(device_name, telnet_conn)

        for command in commands:
            print(f"Sending to {device_name}: {command}")
            telnet_conn.write(command.encode('ascii') + b"\n")
            time.sleep(0.4)
            response = telnet_conn.read_very_eager().decode('ascii')
            print(response)
        telnet_conn.write(b"\n")

        # Exit Telnet session
        telnet_conn.write(b"exit\n")
        print(f"Configuration on {device_name} complete.")
        telnet_conn.close()
        print(f"Disconnected from {device_name}.")

    def configure_devices(self, inv_list):
        for items in inv_list:
            print("*" * 50 + "\n")
            print('Current device: ' + items['device'])

            # Generate configuration lines with Jinja2
            with open(jinja_template) as f:
                tfile = f.read()

            template = jinja2.Template(tfile)
            # Convert each line into a list element
            cfg_list = template.render(items).split('\n')
            print(cfg_list)
      
            #tcpport = int(items['tcpport'])
            self.configure_device(items['device'], items['tcpport'], cfg_list)

    def close_connections(self):
        """ Close all SSH tunnels and the SSH connection. """
        for port, tunnel in self.tunnels.items():
            tunnel.close()
        self.tunnels.clear()

        if self.ssh_client:
            self.ssh_client.close()

        print("All connections closed.")


if __name__ == "__main__":

    # Get the directory of the current script
    script_dir = os.path.dirname(os.path.abspath(__file__))
    # Construct the path to the templates directory
    templates_dir = os.path.join(script_dir, "config_templates")
  
    # Construct the path to the CSV and template files
    csv_file = os.path.join(script_dir, "config_templates", "hosts.csv")
    jinja_template = os.path.join(script_dir, "config_templates", "template_R.j2")

    print(csv_file)  # Debugging: Check the constructed path

    # --- Configuration ---

    #Ask for credentials @ to ssh to the reverse telnet server
    # 1. Initialize the parameter manager
    param_manager = ConnectionParameters()
    
    # 2. Prompt user for input and validate
    param_manager.get_parameters_from_user()

    # 3. Access the validated parameters
    ssh_host = param_manager.ssh_host
    ssh_port = param_manager.ssh_port
    ssh_user = param_manager.ssh_user
    ssh_password = param_manager.ssh_password


    # Initialize the SSH connection
    session = SecureTelnetManager(ssh_host, ssh_port, ssh_user, ssh_password)
    session.connect_via_ssh()

    list_of_device_inventories = session.prepare_device_params(csv_file)

    # Connect and configure multiple devices
    session.configure_devices(list_of_device_inventories)

    # Close all connections
    session.close_connections()
