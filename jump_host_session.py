#!/usr/bin/env python3
"""
jump_host_session.py — SSH session to the jump host, for the polyvendor
ZTP bootstrap pipeline: remote command execution, SFTP file transfer, and
direct-tcpip tunneling to devices reachable only from the jump host's own
network (not from the operator's workstation directly) — the same
tunnel-through-one-SSH-session pattern SecureTelnetManager already uses
for EVE-NG Telnet consoles, generalized here to arbitrary remote targets
and to real shell/SFTP access on the jump host itself.

SecureTelnetManager.py is intentionally left unmodified (kept as-is per
prior project decision, and it was never built for generic command exec
or file transfer — only Telnet-over-tunnel to one specific host) — this
is a new, separate class for this pipeline's broader jump-host needs.

Every pipeline script in this project runs from the operator's own
workstation and reaches its target host over SSH — this class is that
same convention, just carrying more capability than a Telnet tunnel.

Imported by: dhcp_ztp_core.py, dhcp_ztp_server.py, bootstrap_core.py,
bootstrap_discovery.py, cutover_core.py, cutover.py.
"""

import posixpath
import uuid

import paramiko


class JumpHostSession:
    def __init__(self, ssh_host, ssh_port, ssh_user, ssh_password):
        self.ssh_host = ssh_host
        self.ssh_port = ssh_port
        self.ssh_user = ssh_user
        self.ssh_password = ssh_password
        self.ssh_client = None
        self._sftp = None

    def connect(self):
        """Establish the SSH session to the jump host."""
        self.ssh_client = paramiko.SSHClient()
        self.ssh_client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        print("Connecting to {}:{} via SSH...".format(self.ssh_host, self.ssh_port))
        try:
            self.ssh_client.connect(
                self.ssh_host, port=self.ssh_port,
                username=self.ssh_user, password=self.ssh_password,
            )
            print("✓ SSH connection established.")
        except Exception as e:
            print("✗ SSH connection failed: {}".format(e))
            raise

    def _sftp_client(self):
        if self._sftp is None:
            self._sftp = self.ssh_client.open_sftp()
        return self._sftp

    def run_command(self, command, timeout=30):
        """Execute a command on the jump host. Returns (exit_status,
        stdout_text, stderr_text)."""
        stdin, stdout, stderr = self.ssh_client.exec_command(command, timeout=timeout)
        exit_status = stdout.channel.recv_exit_status()
        return (
            exit_status,
            stdout.read().decode("utf-8", errors="ignore"),
            stderr.read().decode("utf-8", errors="ignore"),
        )

    def start_background_process(self, command, pid_file):
        """Launch `command` on the jump host as a detached background
        process, writing its PID to pid_file (there's no local
        subprocess.Popen handle to hold onto over SSH, so the remote PID
        file is how callers later stop it — see stop_background_process).
        """
        wrapped = "nohup {} > /dev/null 2>&1 & echo $! > {}".format(command, pid_file)
        exit_status, _out, err = self.run_command(wrapped)
        if exit_status != 0:
            raise RuntimeError("Failed to start background process: {}".format(err.strip()))

    def stop_background_process(self, pid_file):
        """Stop a process started via start_background_process, using the
        PID recorded in pid_file."""
        exit_status, out, _err = self.run_command("cat {} 2>/dev/null".format(pid_file))
        pid = out.strip()
        if exit_status == 0 and pid:
            self.run_command("kill {} 2>/dev/null".format(pid))
            self.run_command("rm -f {}".format(pid_file))

    def write_file(self, remote_path, content, use_sudo=False):
        """Write content (str) to remote_path on the jump host, creating
        parent directories as needed.

        use_sudo=True stages the content somewhere the SSH user can write
        directly via SFTP (their own home directory), then moves it into
        place via `sudo mv` + a permission fixup. SFTP itself has no
        privilege-elevation concept — any path under a root-owned
        directory (confirmed on a real jump host: /etc/dnsmasq.d/, /opt/
        both root:root 755, not writable by an unprivileged SSH account
        even with passwordless sudo for *commands*) needs this path
        instead of a direct SFTP write, which fails with a plain
        'Permission denied' otherwise."""
        if use_sudo:
            self._write_file_sudo(remote_path, content)
            return
        sftp = self._sftp_client()
        remote_dir = posixpath.dirname(remote_path)
        if remote_dir:
            self._mkdir_p(remote_dir)
        with sftp.open(remote_path, "w") as f:
            f.write(content)

    def _write_file_sudo(self, remote_path, content):
        # /tmp is universally world-writable (sticky bit) — safer to stage
        # here than to rely on where an SFTP server resolves a relative
        # path (implementation-specific; usually $HOME, but not guaranteed).
        staging_path = "/tmp/elemmire_stage_{}".format(uuid.uuid4().hex)
        sftp = self._sftp_client()
        with sftp.open(staging_path, "w") as f:
            f.write(content)
        remote_dir = posixpath.dirname(remote_path)
        exit_status, _out, err = self.run_command(
            "sudo mkdir -p {} && sudo mv {} {} && sudo chmod 644 {}".format(
                remote_dir, staging_path, remote_path, remote_path))
        if exit_status != 0:
            raise RuntimeError("Privileged write to {} failed: {}".format(
                remote_path, err.strip()))

    def read_file(self, remote_path):
        """Read remote_path's contents via SFTP as text; returns '' if
        the file doesn't exist (matches dhcp_ztp_core.parse_leases'
        "no lease file yet" case, which isn't an error)."""
        sftp = self._sftp_client()
        try:
            with sftp.open(remote_path, "r") as f:
                return f.read().decode("utf-8", errors="ignore")
        except IOError:
            return ""

    def _mkdir_p(self, remote_dir):
        sftp = self._sftp_client()
        parts = remote_dir.strip("/").split("/")
        path = ""
        for part in parts:
            path += "/" + part
            try:
                sftp.stat(path)
            except IOError:
                sftp.mkdir(path)

    def open_direct_tcp_channel(self, dest_host, dest_port):
        """Open a direct-tcpip channel through this SSH session's
        transport to dest_host:dest_port — used to reach devices that are
        only reachable from the jump host's own network, not from the
        operator's workstation directly. Pass the result as
        network_devices.open_ssh_shell(..., sock=<this>) for SSH-speaking
        targets, or wrap it in a bare telnetlib.Telnet() (telnet_conn.sock
        = channel) for Telnet-speaking targets, mirroring
        SecureTelnetManager.get_telnet_connection()'s existing pattern."""
        return self.ssh_client.get_transport().open_channel(
            "direct-tcpip", (dest_host, dest_port), ("127.0.0.1", 0)
        )

    def close(self):
        if self._sftp is not None:
            self._sftp.close()
        if self.ssh_client:
            self.ssh_client.close()
        print("\n✓ Jump host session closed.")
