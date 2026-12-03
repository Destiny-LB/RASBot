"""Run one command using the workbench's current SSH connections."""
import sys
from pathlib import Path
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from rasbot.precision.hardware.environment import remote_call

if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("bridge")
    p.add_argument("role", choices=["jump","npu","gpu"])
    p.add_argument("command")
    p.add_argument("--stdin", action="store_true")
    args = p.parse_args()
    sys.stdout.buffer.write(remote_call(args.bridge, args.role, args.command,
                                        sys.stdin.buffer.read() if args.stdin else b"", 600))
