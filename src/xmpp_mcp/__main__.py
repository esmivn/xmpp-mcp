"""`python -m xmpp_mcp` runs the MCP server (also the PyInstaller entry point);
`python -m xmpp_mcp setup ...` sets up this machine's operator (INSTALL.md)."""

import sys

if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "setup":
        from xmpp_mcp.provision import main as setup_main

        sys.exit(setup_main(sys.argv[2:]))
    from xmpp_mcp.server import main

    main()
