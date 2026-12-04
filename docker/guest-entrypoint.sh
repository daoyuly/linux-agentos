#!/bin/sh
set -e
if [ "$1" = "verify" ]; then
    exec python3 /opt/agentos/host/verify.py
fi
if [ "$1" = "reason" ]; then
    exec python3 /opt/agentos/host/verify.py reason
fi
if [ "$1" = "mcp" ]; then
    exec python3 /opt/agentos/host/mcp_server.py
fi
if [ "$1" = "agent" ]; then
    shift
    exec python3 /opt/agentos/host/agent.py "$@"
fi
mkdir -p /logs
: > /logs/com1.log
mode=$1
set -- \
    -m 16M \
    -machine pc \
    -boot a \
    -drive format=raw,if=floppy,file=/images/Image \
    -drive format=raw,if=ide,file=/images/hdc-0.11.img \
    -serial file:/logs/com1.log \
    -serial tcp:0.0.0.0:2202,server=on,wait=off \
    -no-reboot
if [ "$mode" = "console" ]; then
    qemu-system-i386 -display none \
        -monitor tcp:127.0.0.1:4444,server=on,wait=off \
        "$@" &
    qpid=$!
    trap 'kill "$qpid" 2>/dev/null || true' EXIT INT TERM
    python3 /opt/agentos/host/console_tty.py
    status=$?
    kill "$qpid" 2>/dev/null || true
    exit "$status"
fi
exec qemu-system-i386 -display none \
    -monitor tcp:0.0.0.0:4444,server=on,wait=off \
    "$@"
