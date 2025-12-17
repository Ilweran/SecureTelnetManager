# connection_params.py

import ipaddress
import getpass
import sys
import re

class ConnectionParameters:
    """
    Handles user input, validation, and secure storage of SSH connection parameters.
    """
    def __init__(self):
        self._ssh_host = None
        self._ssh_port = None
        self._ssh_user = None
        self._ssh_password = None

    def _validate_ipv4(self, host_str):
        """Validates if the input string is a valid IPv4 address."""
        try:
            ipaddress.IPv4Address(host_str)
            return True
        except ipaddress.AddressValueError:
            return False

    def _validate_port(self, port_str):
        """Validates if the input string is a valid TCP port number (1-65535)."""
        try:
            port_int = int(port_str)
            if 1 <= port_int <= 65535:
                return True
            else:
                print("Error: Port number must be between 1 and 65535.")
                return False
        except ValueError:
            print("Error: Invalid port input. Please enter a numerical value.")
            return False

    def get_parameters_from_user(self):
        """Prompts the user for connection details with validation loops."""
        print("\n--- Enter SSH Connection Parameters ---")

        # Get and validate Host
        while not self._ssh_host:
            host_input = input(f"Enter SSH Host (IPv4 e.g., 192.168.3.18): ").strip()
            if self._validate_ipv4(host_input):
                self._ssh_host = host_input
            else:
                print(f"Error: '{host_input}' is not a valid IPv4 address. Please try again.")

        # Get and validate Port
        while not self._ssh_port:
            # Default to 22 if the user presses enter without typing anything
            port_input = input(f"Enter SSH Port [22]: ").strip() or "22"
            if self._validate_port(port_input):
                self._ssh_port = int(port_input)
            else:
                # Error message already printed in _validate_port
                pass
        
        # Get Username
        while not self._ssh_user:
            user_input = input(f"Enter SSH User: ").strip()
            if user_input:
                self._ssh_user = user_input
            else:
                print("Error: Username cannot be empty.")

        # Get Password securely using getpass
        while not self._ssh_password:
            # getpass masks the input for security
            try:
                # Use sys.stdin if getpass encounters issues in certain environments
                self._ssh_password = getpass.getpass(prompt=f"Enter SSH Password for {self._ssh_user}: ")
            except Exception as e:
                print(f"Error getting password securely: {e}")
                self._ssh_password = input(f"Enter SSH Password for {self._ssh_user} (visible input): ")
            
            if not self._ssh_password:
                print("Error: Password cannot be empty.")

        print("--- Parameters Secured ---")


    # Properties to access the parameters securely (read-only outside the class)
    @property
    def ssh_host(self):
        return self._ssh_host

    @property
    def ssh_port(self):
        return self._ssh_port

    @property
    def ssh_user(self):
        return self._ssh_user

    @property
    def ssh_password(self):
        # We return the password for use in the script, but store it internally
        return self._ssh_password


