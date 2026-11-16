""

import sys


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] == "ui":
        from agentchat import ui
        return ui.main()
    raise NotImplementedError(argv[0])


if __name__ == "__main__":
    sys.exit(main())
