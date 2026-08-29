# CLAUDE.md

Project instructions for Claude Code, for the **Elemmire** project (formerly "SecureTelnetManager").

## Package installation

- Always use `pip3 install ...` instead of `pip install ...` when installing Python packages or in log messages for a user.

## Code organization for new functionality

When implementing new functionality, split it across two files:

1. **Definitions file** — contains all class and method/function definitions for the new functionality (the implementation logic itself).
2. **Main/runner file** — contains all required imports and a `main()` function that wires up and invokes the definitions from the first file. This is the entry point that actually runs the logic.

Do not mix definitions and execution logic in a single file for new functionality — keep definitions and the runnable entry point separate.
