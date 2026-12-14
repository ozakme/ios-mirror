"""Tek giriş noktası: iPhone Yansıtıcı + Geliştirici Modu aracı."""
from __future__ import annotations

import sys


def main() -> None:
    argv = sys.argv[1:]
    if "--devmode" in argv:
        sys.argv = [sys.argv[0]] + [a for a in argv if a != "--devmode"]
        import dev_mode_tool

        dev_mode_tool.main()
        return
    import server

    server.main()


if __name__ == "__main__":
    main()
