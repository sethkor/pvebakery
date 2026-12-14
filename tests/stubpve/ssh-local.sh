#!/usr/bin/env bash
# stubpve's ssh to a node, for code that runs node-side shell over root SSH: runs the remote command (the last
# argument) here, so every "node" is this machine and its paths are the test's directories. Never a real ssh.
exec bash -c "${!#}"
