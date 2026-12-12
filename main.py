"""Lab Manager launcher. Usage: python main.py [web | console | listener | --version]."""
import sys

from labmanager.__main__ import main

if __name__ == "__main__":
    sys.exit(main())
