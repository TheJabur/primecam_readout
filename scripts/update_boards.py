#!/usr/bin/env python3
"""Update board repositories using their configured Git upstreams."""

import argparse
import ipaddress
import math
import shlex
import sys
import time
from pathlib import Path

import paramiko
import yaml


ROOT = Path(__file__).resolve().parents[1]


def load_boards(path):
    """Return unique board addresses and their drone IDs from the master list."""
    with open(path, encoding="utf-8") as file:
        drones = yaml.safe_load(file)
    if not isinstance(drones, dict) or not drones:
        raise ValueError("the master drone list must be a non-empty mapping")

    boards = {}
    board_addresses = {}
    for drone_id, properties in drones.items():
        parts = str(drone_id).split(".")
        if (len(parts) != 2 or not all(part.isdigit() for part in parts)
                or not isinstance(properties, dict)):
            raise ValueError(f"invalid drone entry: {drone_id!r}")
        address = properties.get("ip")
        try:
            address = str(ipaddress.ip_address(address))
        except ValueError as exc:
            raise ValueError(f"invalid IP address for drone {drone_id}: {address!r}") from exc
        board_id = int(parts[0])
        if board_id in board_addresses and board_addresses[board_id] != address:
            raise ValueError(f"board {board_id} has conflicting IP addresses")
        board_addresses[board_id] = address
        boards.setdefault(address, []).append(str(drone_id))
    return boards


def update_command(board_path, source):
    path = shlex.quote(board_path)
    # Do not let a Git process on the board wait for interactive credentials.
    prefix = ("export GIT_TERMINAL_PROMPT=0 "
              "GIT_SSH_COMMAND='ssh -o BatchMode=yes -o ConnectTimeout=10'; ")
    if source is None:
        return prefix + f"git -C {path} pull --ff-only"
    return (prefix + f"branch=$(git -C {path} symbolic-ref --quiet --short HEAD) "
            "|| { echo 'Cannot determine current branch' >&2; exit 1; }; "
            f"git -C {path} pull --ff-only -- {shlex.quote(source)} \"$branch\"")


def update_board(address, username, password, command, timeout):
    client = paramiko.SSHClient()
    client.load_system_host_keys()
    try:
        client.connect(address, username=username, password=password,
                       timeout=timeout, banner_timeout=timeout,
                       auth_timeout=timeout)
        stdin, stdout, stderr = client.exec_command(command, timeout=timeout)
        stdin.close()
        channel = stdout.channel
        deadline = time.monotonic() + timeout
        output, errors = [], []
        while True:
            if channel.recv_ready():
                output.append(channel.recv(32768))
            if channel.recv_stderr_ready():
                errors.append(channel.recv_stderr(32768))
            if (channel.exit_status_ready() and not channel.recv_ready()
                    and not channel.recv_stderr_ready()):
                break
            if time.monotonic() >= deadline:
                raise TimeoutError(f"update exceeded {timeout} seconds")
            time.sleep(0.05)
        status = channel.recv_exit_status()
        return status, b"".join(output).decode(errors="replace"), b"".join(errors).decode(errors="replace")
    finally:
        client.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", help="Git repository URL or path accessible from each board; defaults to its configured upstream")
    parser.add_argument("--board-path", default="primecam_readout",
                        help="repository path on each board (default: primecam_readout in the SSH user's home directory)")
    parser.add_argument("--timeout", type=float, default=120,
                        help="SSH connection and update timeout in seconds (default: 120)")
    args = parser.parse_args(argv)
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeout must be finite and positive")
    if not args.board_path or args.source == "":
        parser.error("--board-path and --source must not be empty")

    sys.path.insert(0, str(ROOT))
    try:
        from cfg import _cfg_queen as cfg
        boards = load_boards(ROOT / cfg.master_drone_list_file)
        username, password = cfg.ssh_user, cfg.ssh_pass
    except (ImportError, AttributeError, OSError, ValueError, yaml.YAMLError) as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 1

    command = update_command(args.board_path, args.source)
    failed = 0
    for address, drones in boards.items():
        label = f"{address} (drones {', '.join(drones)})"
        print(f"{label}: updating", flush=True)
        try:
            status, output, errors = update_board(address, username, password, command, args.timeout)
        except (OSError, EOFError, paramiko.SSHException) as exc:
            failed += 1
            print(f"{label}: FAILED: {exc}", flush=True)
            continue
        if output:
            print(output.rstrip())
        if errors:
            print(errors.rstrip(), file=sys.stderr)
        if status != 0:
            failed += 1
            print(f"{label}: FAILED (exit {status})", flush=True)
        else:
            print(f"{label}: OK", flush=True)
    print(f"Finished: {len(boards) - failed} succeeded, {failed} failed.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
