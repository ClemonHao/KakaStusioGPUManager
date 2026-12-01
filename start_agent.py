#!/usr/bin/env python3
"""One entry point for Windows, Linux and macOS: python start_agent.py."""
from app.launcher import main

if __name__ == '__main__':
    raise SystemExit(main('agent'))
