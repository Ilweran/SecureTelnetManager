# connection_params.py

import ipaddress
import getpass
import sys

class ConnectionParameters:
    """
    Handles user input, validation, and secure storage of all connection parameters.
    Includes both SSH (console server) and CLI (network device) credentials.
    """
    def __init__(self):
        self._ssh_host = None
        self._ssh_port = None
        self._ssh_user = None
        self._ssh_password = None
        self._console_username = None
        self._console_password = None
        self._console_enable = None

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
        print("\n=== Console Server SSH Credentials ===")

        # Get and validate Host
        while not self._ssh_host:
            host_input = input("Enter SSH Host (IPv4 e.g., 192.168.3.18): ").strip()
            if self._validate_ipv4(host_input):
                self._ssh_host = host_input
            else:
                print(f"Error: '{host_input}' is not a valid IPv4 address. Please try again.")

        # Get and validate Port
        while not self._ssh_port:
            port_input = input("Enter SSH Port [22]: ").strip() or "22"
            if self._validate_port(port_input):
                self._ssh_port = int(port_input)

        # Get SSH Username
        while not self._ssh_user:
            user_input = input("Enter SSH User: ").strip()
            if user_input:
                self._ssh_user = user_input
            else:
                print("Error: Username cannot be empty.")

        # Get SSH Password
        while not self._ssh_password:
            try:
                self._ssh_password = getpass.getpass(prompt=f"Enter SSH Password for {self._ssh_user}: ")
            except Exception as e:
                print(f"Error getting password securely: {e}")
                self._ssh_password = input(f"Enter SSH Password for {self._ssh_user} (visible input): ")
            if not self._ssh_password:
                print("Error: Password cannot be empty.")

        print("\n=== Network Device CLI Credentials ===")

        # Get Console Username
        while not self._console_username:
            user_input = input("Enter CLI Username: ").strip()
            if user_input:
                self._console_username = user_input
            else:
                print("Error: Username cannot be empty.")

        # Get Console Password (BUG FIXED: was checking _ssh_password)
        while not self._console_password:
            try:
                self._console_password = getpass.getpass(prompt=f"Enter CLI Password for {self._console_username}: ")
            except Exception as e:
                print(f"Error getting password securely: {e}")
                self._console_password = input(f"Enter CLI Password for {self._console_username} (visible input): ")
            if not self._console_password:  # FIXED: was _ssh_password
                print("Error: Password cannot be empty.")

        # Get Console Enable Password
        while not self._console_enable:
            try:
                self._console_enable = getpass.getpass(prompt="Enter CLI Enable Password: ")
            except Exception as e:
                print(f"Error getting password securely: {e}")
                self._console_enable = input("Enter Enable Password (visible input): ")
            if not self._console_enable:
                print("Error: Password cannot be empty.")

        print("\n=== All Parameters Secured ===")

    # Properties for read-only access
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
        return self._ssh_password

    @property
    def console_username(self):
        return self._console_username

    @property
    def console_password(self):
        return self._console_password

    @property
    def console_enable(self):
        return self._console_enable

    def get_device_credentials(self):
        """Returns device credentials as a dictionary for easy passing to device classes."""
        return {
            'username': self._console_username,
            'password': self._console_password,
            'enable_secret': self._console_enable
        }
