#!/usr/bin/env python3
import re
import time
from abc import ABC, abstractmethod

import paramiko

# =============================================================================
# GENERIC BASE CLASS
# =============================================================================

class GenericNetworkDevice(ABC):
    VENDOR_NAME = "Unknown"
    PROMPT_PATTERNS = []
    DETECTION_COMMANDS = []
    
    def __init__(self, telnet_conn, device_info):
        self.conn = telnet_conn
        self.device_info = device_info
        self.dev_data = {
            "vendor": self.VENDOR_NAME,
            "swversion": "",
            "firmware": "",
            "hostname": "",
            "model": "",
            "detection_confidence": 0
        }
        self.prompt_regex = rb"[\w-]+[>#]\s?"
        self.current_mode = "unknown"

    @abstractmethod
    def authenticate(self, creds):
        pass

    @abstractmethod
    def enter_config_mode(self):
        pass

    @abstractmethod
    def exit_config_mode(self):
        pass

    @abstractmethod
    def detect_version_info(self):
        pass

    @classmethod
    def get_detection_score(cls, output):
        """Return a confidence score (0-100) based on command output."""
        return 0

    def send_command(self, command, read_timeout=3, wait_time=0.5):
        """Send command and read response with better error handling."""
        try:
            cmd = command.encode('ascii') + b"\n"
            self.conn.write(cmd)
            time.sleep(wait_time)
            output = self.conn.read_very_eager().decode('ascii', errors='ignore')
            return output
        except Exception as e:
            print(f"    Warning: Command '{command}' failed: {e}")
            return ""

    def send_command_expect(self, command, expected_pattern, timeout=5):
        """Send command and wait for specific pattern."""
        try:
            cmd = command.encode('ascii') + b"\n"
            self.conn.write(cmd)
            output = self.conn.read_until(expected_pattern.encode('ascii'), timeout=timeout)
            return output.decode('ascii', errors='ignore')
        except Exception as e:
            return ""

    def apply_configuration(self, config_lines):
        """Push config lines; return the number of lines rejected by the device."""
        rejected = 0
        self.enter_config_mode()
        for line in config_lines:
            if line.strip():
                print(f"  → {line}")
                response = self.send_command(line)
                if "error" in response.lower() or "invalid" in response.lower():
                    detail = response.strip().splitlines()[-1] if response.strip() else "device rejected"
                    print(f"    ✗ Rejected: {detail}")
                    rejected += 1
        self.exit_config_mode()
        return rejected

# =============================================================================
# CISCO IOS DEVICE
# =============================================================================

class CiscoIOSDevice(GenericNetworkDevice):
    VENDOR_NAME = "Cisco IOS"
    PROMPT_PATTERNS = [
        rb"[\w-]+#",           # Privileged EXEC
        rb"[\w-]+>",           # User EXEC
        rb"\([\w-]+\)#",       # Config mode
    ]
    DETECTION_COMMANDS = [
        ("show version", r"Cisco IOS|Cisco Internetwork Operating System"),
        ("terminal length 0", r""),  # Cisco-specific command
        ("show running-config", r"version|hostname"),
    ]

    @classmethod
    def get_detection_score(cls, output):
        """Score based on Cisco-specific indicators."""
        score = 0
        output_lower = output.lower()
        
        # Strong indicators (50 points each)
        if re.search(r"cisco ios", output_lower):
            score += 50
        if re.search(r"internetwork operating system", output_lower):
            score += 50
        
        # Medium indicators (25 points each)
        if re.search(r"ios xe|ios-xe", output_lower):
            score += 25
        if re.search(r"catalyst|nexus|asr", output_lower):
            score += 25
        
        # Weak indicators (10 points each)
        if re.search(r"configuration register", output_lower):
            score += 10
        if re.search(r"system image", output_lower):
            score += 10
        
        # Command-specific responses
        if "invalid input detected" in output_lower:
            score += 5  # Cisco error message style
        
        return min(score, 100)

    def authenticate(self, creds):
        """Cisco-specific authentication flow."""
        self.conn.write(b"\n")
        time.sleep(0.5)
        output = self.conn.read_very_eager().decode('ascii', errors='ignore')
        
        # Check for login prompt
        if "login:" in output.lower() or "username:" in output.lower():
            self.conn.write(creds['username'].encode('ascii') + b"\n")
            time.sleep(0.5)
            self.conn.read_until(b"Password:", timeout=2)
            self.conn.write(creds['password'].encode('ascii') + b"\n")
            time.sleep(0.5)
            self.conn.read_until(b">", timeout=2)
        
        # Enter enable mode
        self.conn.write(b"enable\n")
        time.sleep(0.5)
        output = self.conn.read_very_eager().decode('ascii', errors='ignore')
        
        if "password:" in output.lower():
            self.conn.write(creds['enable_secret'].encode('ascii') + b"\n")
            time.sleep(0.5)
            self.conn.read_until(b"#", timeout=2)
        
        self.current_mode = "privileged"

    def enter_config_mode(self):
        self.send_command("terminal length 0")
        self.send_command("configure terminal")
        self.current_mode = "config"

    def exit_config_mode(self):
        self.send_command("end")
        self.send_command("write memory")
        self.current_mode = "privileged"

    def detect_version_info(self):
        output = self.send_command("show version")
        
        # Extract version
        version_match = re.search(r"Version (\S+)", output, re.IGNORECASE)
        if version_match:
            self.dev_data['swversion'] = version_match.group(1)
        
        # Extract hostname
        hostname_match = re.search(r"hostname (\S+)", output, re.IGNORECASE)
        if hostname_match:
            self.dev_data['hostname'] = hostname_match.group(1)
        
        # Extract model
        model_match = re.search(r"Cisco (.+?) .*(?:Processor|Memory)", output, re.IGNORECASE)
        if model_match:
            self.dev_data['model'] = model_match.group(1).strip()
        
        self.dev_data['vendor'] = self.VENDOR_NAME

# =============================================================================
# JUNIPER JUNOS DEVICE
# =============================================================================

class JuniperDevice(GenericNetworkDevice):
    VENDOR_NAME = "Juniper Junos"
    PROMPT_PATTERNS = [
        rb"[\w-]+>",           # Operational mode
        rb"[\w-]+#",           # Configuration mode
        rb"\[[\w-]+\]",        # Configuration hierarchy
    ]
    DETECTION_COMMANDS = [
        ("show version", r"JUNOS|Juniper"),
        ("show configuration", r"system|interfaces"),
        ("set cli pager off", r""),  # Juniper-specific
    ]

    @classmethod
    def get_detection_score(cls, output):
        """Score based on Juniper-specific indicators."""
        score = 0
        output_lower = output.lower()
        
        # Strong indicators (50 points each)
        if re.search(r"junos", output_lower):
            score += 50
        if re.search(r"juniper", output_lower):
            score += 50
        
        # Medium indicators (25 points each)
        if re.search(r"freebsd", output_lower):  # Junos runs on FreeBSD
            score += 25
        if re.search(r"junos os", output_lower):
            score += 25
        
        # Weak indicators (10 points each)
        if re.search(r"commit", output_lower):
            score += 10
        if re.search(r"rollback", output_lower):
            score += 10
        
        # Command-specific responses
        if "unknown command" in output_lower:
            score += 5  # Juniper error message style
        
        return min(score, 100)

    def authenticate(self, creds):
        """Juniper-specific authentication flow."""
        self.conn.write(b"\n")
        time.sleep(0.5)
        self.conn.read_until(b"login:", timeout=2)
        self.conn.write(creds['username'].encode('ascii') + b"\n")
        time.sleep(0.5)
        self.conn.read_until(b"Password:", timeout=2)
        self.conn.write(creds['password'].encode('ascii') + b"\n")
        time.sleep(0.5)
        self.conn.read_until(b">", timeout=2)
        self.current_mode = "operational"

    def enter_config_mode(self):
        self.send_command("configure")
        self.send_command("set cli pager off")
        self.current_mode = "config"

    def exit_config_mode(self):
        self.send_command("commit and-quit")
        self.current_mode = "operational"

    def detect_version_info(self):
        output = self.send_command("show version")
        
        # Extract version
        version_match = re.search(r"JUNOS Software Release, Version (\S+)", output)
        if version_match:
            self.dev_data['swversion'] = version_match.group(1)
        
        # Extract hostname
        hostname_match = re.search(r"hostname (\S+)", output)
        if hostname_match:
            self.dev_data['hostname'] = hostname_match.group(1)
        
        # Extract model
        model_match = re.search(r"Model: (.+)", output)
        if model_match:
            self.dev_data['model'] = model_match.group(1).strip()
        
        self.dev_data['vendor'] = self.VENDOR_NAME

# =============================================================================
# ARISTA EOS DEVICE
# =============================================================================

class AristaDevice(GenericNetworkDevice):
    VENDOR_NAME = "Arista EOS"
    PROMPT_PATTERNS = [
        rb"[\w-]+>",           # Exec mode
        rb"[\w-]+#",           # Privileged mode
        rb"\([\w-]+\)#",       # Config mode
    ]
    DETECTION_COMMANDS = [
        ("show version", r"Arista|EOS"),
        ("show running-config", r"transceiver|Ethernet"),
    ]

    @classmethod
    def get_detection_score(cls, output):
        """Score based on Arista-specific indicators."""
        score = 0
        output_lower = output.lower()
        
        if re.search(r"arista", output_lower):
            score += 50
        if re.search(r"eos", output_lower):
            score += 50
        if re.search(r"extensible operating system", output_lower):
            score += 25
        
        return min(score, 100)

    def authenticate(self, creds):
        """Arista-specific authentication (similar to Cisco)."""
        self.conn.write(b"\n")
        time.sleep(0.5)
        output = self.conn.read_very_eager().decode('ascii', errors='ignore')
        
        if "login:" in output.lower():
            self.conn.write(creds['username'].encode('ascii') + b"\n")
            time.sleep(0.5)
            self.conn.read_until(b"Password:", timeout=2)
            self.conn.write(creds['password'].encode('ascii') + b"\n")
            time.sleep(0.5)
            self.conn.read_until(b">", timeout=2)
        
        self.conn.write(b"enable\n")
        time.sleep(0.5)
        self.current_mode = "privileged"

    def enter_config_mode(self):
        self.send_command("terminal length 0")
        self.send_command("configure terminal")
        self.current_mode = "config"

    def exit_config_mode(self):
        self.send_command("end")
        self.send_command("copy running-config startup-config")
        self.current_mode = "privileged"

    def detect_version_info(self):
        output = self.send_command("show version")
        
        version_match = re.search(r"Software image version: (\S+)", output)
        if version_match:
            self.dev_data['swversion'] = version_match.group(1)
        
        self.dev_data['vendor'] = self.VENDOR_NAME

# =============================================================================
# VENDOR DETECTION FACTORY
# =============================================================================

class DeviceFactory:
    """
    Multi-method vendor detection with confidence scoring.
    Uses prompt patterns, command responses, and error messages.
    """
    
    SUPPORTED_VENDORS = [
        CiscoIOSDevice,
        JuniperDevice,
        AristaDevice,
    ]
    
    DETECTION_COMMANDS = [
        "show version",
        "show inventory",
        "show running-config",
    ]
    
    @staticmethod
    def _read_initial_prompt(telnet_conn, timeout=3):
        """Read initial prompt without sending commands."""
        telnet_conn.write(b"\n")
        time.sleep(0.5)
        output = telnet_conn.read_very_eager().decode('ascii', errors='ignore')
        return output

    @staticmethod
    def _score_by_prompt(output):
        """Score vendors based on prompt patterns."""
        scores = {}
        
        for vendor_class in DeviceFactory.SUPPORTED_VENDORS:
            score = 0
            for pattern in vendor_class.PROMPT_PATTERNS:
                if re.search(pattern, output.encode('ascii')):
                    score += 20
            scores[vendor_class] = score
        
        return scores

    @staticmethod
    def _score_by_commands(telnet_conn):
        """Score vendors based on command responses."""
        scores = {vendor_class: 0 for vendor_class in DeviceFactory.SUPPORTED_VENDORS}
        
        for command in DeviceFactory.DETECTION_COMMANDS:
            output = telnet_conn.read_very_eager().decode('ascii', errors='ignore')
            telnet_conn.write(f"{command}\n".encode('ascii'))
            time.sleep(1)
            output = telnet_conn.read_very_eager().decode('ascii', errors='ignore')
            
            for vendor_class in DeviceFactory.SUPPORTED_VENDORS:
                vendor_score = vendor_class.get_detection_score(output)
                scores[vendor_class] += vendor_score
        
        return scores

    @staticmethod
    def _score_by_errors(output):
        """Score based on error message patterns."""
        scores = {}
        output_lower = output.lower()
        
        # Cisco error patterns
        if "invalid input detected" in output_lower:
            scores[CiscoIOSDevice] = scores.get(CiscoIOSDevice, 0) + 15
        
        # Juniper error patterns
        if "unknown command" in output_lower:
            scores[JuniperDevice] = scores.get(JuniperDevice, 0) + 15
        
        # Arista error patterns
        if "incomplete command" in output_lower:
            scores[AristaDevice] = scores.get(AristaDevice, 0) + 15
        
        return scores

    @classmethod
    def detect_and_create(cls, telnet_conn, device_info, manual_vendor=None):
        """
        Detect vendor using multiple methods and return appropriate device class.
        
        Args:
            telnet_conn: Telnet connection object
            device_info: Dictionary with device parameters
            manual_vendor: Optional override (e.g., 'cisco', 'juniper', 'arista')
        
        Returns:
            Instance of appropriate vendor-specific device class
        """
        
        # Manual override takes precedence
        if manual_vendor:
            vendor_map = {
                'cisco': CiscoIOSDevice,
                'juniper': JuniperDevice,
                'arista': AristaDevice,
            }
            vendor_class = vendor_map.get(manual_vendor.lower(), CiscoIOSDevice)
            print(f"  ✓ Using manual vendor override: {vendor_class.VENDOR_NAME}")
            return vendor_class(telnet_conn, device_info)
        
        print("  🔍 Detecting vendor...")
        
        # Method 1: Read initial prompt
        initial_output = cls._read_initial_prompt(telnet_conn)
        print(f"  Initial prompt: {initial_output[:100]}...")
        
        prompt_scores = cls._score_by_prompt(initial_output)
        
        # Method 2: Send detection commands
        command_scores = cls._score_by_commands(telnet_conn)
        
        # Method 3: Analyze error messages
        error_scores = cls._score_by_errors(initial_output + str(command_scores))
        
        # Combine all scores
        total_scores = {}
        for vendor_class in cls.SUPPORTED_VENDORS:
            total = (
                prompt_scores.get(vendor_class, 0) +
                command_scores.get(vendor_class, 0) +
                error_scores.get(vendor_class, 0)
            )
            total_scores[vendor_class] = total
        
        # Find winner
        if total_scores:
            best_vendor = max(total_scores, key=total_scores.get)
            best_score = total_scores[best_vendor]
            
            print(f"  Detection scores: { {v.VENDOR_NAME: s for v, s in total_scores.items()} }")
            
            if best_score >= 50:
                print(f"  ✓ Detected {best_vendor.VENDOR_NAME} (confidence: {best_score}%)")
                device = best_vendor(telnet_conn, device_info)
                device.dev_data['detection_confidence'] = best_score
                return device
            elif best_score >= 25:
                print(f"  ⚠ Low confidence detection: {best_vendor.VENDOR_NAME} ({best_score}%)")
                device = best_vendor(telnet_conn, device_info)
                device.dev_data['detection_confidence'] = best_score
                return device
            else:
                print(f"  ⚠ Unable to detect vendor confidently (best score: {best_score}%)")
        
        # Fallback to Cisco (most common)
        print("  ⚠ Defaulting to Cisco IOS")
        device = CiscoIOSDevice(telnet_conn, device_info)
        device.dev_data['detection_confidence'] = 0
        return device

    @classmethod
    def add_vendor(cls, vendor_class):
        """Dynamically add support for new vendors."""
        if vendor_class not in cls.SUPPORTED_VENDORS:
            cls.SUPPORTED_VENDORS.append(vendor_class)
            print(f"  ✓ Added support for {vendor_class.VENDOR_NAME}")

# =============================================================================
# SSH TRANSPORT ADAPTER (for real hardware reached directly over SSH,
# instead of EVE-NG's Telnet-console-port model)
# =============================================================================

class SSHShellAdapter:
    """Wraps a paramiko Channel (from SSHClient.invoke_shell()) to expose
    the same .write()/.read_very_eager()/.read_until() surface that
    GenericNetworkDevice.send_command/send_command_expect and
    DeviceFactory's detection helpers expect from a telnetlib.Telnet-like
    object — a pure duck-typing adapter, so none of the device classes
    above need to change to be driven over SSH instead of Telnet.
    """

    def __init__(self, channel, ssh_client=None):
        self._channel = channel
        self._ssh_client = ssh_client

    def write(self, data):
        self._channel.send(data)

    def read_very_eager(self):
        """Drain everything currently buffered without blocking — mirrors
        telnetlib.Telnet.read_very_eager()'s non-blocking semantics."""
        out = b""
        while self._channel.recv_ready():
            out += self._channel.recv(4096)
        return out

    def read_until(self, expected, timeout=None):
        """Poll the channel until `expected` appears in the accumulated
        buffer or timeout elapses; returns everything read so far
        (including the match, if found) — mirrors telnetlib.Telnet.
        read_until()'s semantics closely enough for this project's
        existing authenticate()/detection code, which only checks for
        substring presence in the result rather than relying on the
        precise telnetlib return-on-no-match behavior."""
        deadline = None if timeout is None else time.time() + timeout
        buf = b""
        while expected not in buf:
            if self._channel.recv_ready():
                buf += self._channel.recv(4096)
            elif deadline is not None and time.time() >= deadline:
                break
            else:
                time.sleep(0.05)
        return buf

    def close(self):
        try:
            self._channel.close()
        except Exception:
            pass
        if self._ssh_client is not None:
            try:
                self._ssh_client.close()
            except Exception:
                pass


def open_ssh_shell(host, port, username, password=None, pkey=None, timeout=10, sock=None):
    """Open an SSH session to a device and return an SSHShellAdapter
    wrapping an interactive shell channel.

    `sock`, if given, is a pre-opened paramiko Channel (from
    JumpHostSession.open_direct_tcp_channel()) to tunnel this SSH session
    through — real devices in this pipeline are typically only reachable
    from the jump host's own network, not from the operator's workstation
    directly, the same reason SecureTelnetManager.get_telnet_connection()
    tunnels Telnet through one SSH session to the EVE-NG host. When `sock`
    is omitted, connects directly to `host`/`port` as normal.

    look_for_keys=False, allow_agent=False: confirmed against a real
    Cisco IOS SSH stack (IOSv/IOSvL2-style) that paramiko.SSHClient's
    default behavior of probing local identity files / a running
    ssh-agent BEFORE falling back to the given password causes the
    device to drop the connection outright, surfacing as a generic
    "Authentication failed: transport shut down or saw EOF" — even
    though the device's password auth is entirely fine on its own (a
    raw paramiko.Transport.auth_password() call, skipping that probing,
    succeeds immediately). Every caller in this pipeline always supplies
    an explicit password or key, so disabling both probes is also just
    correct behavior for automation code — never silently try unrelated
    local credentials against a network device.
    """
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    client.connect(host, port=port, username=username, password=password,
                    pkey=pkey, timeout=timeout, sock=sock,
                    look_for_keys=False, allow_agent=False)
    channel = client.invoke_shell()
    return SSHShellAdapter(channel, ssh_client=client)
