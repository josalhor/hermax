"""Print interpreter details for a compliance-run crash report."""

import platform
import sys


if __name__ == "__main__":
    print("python=", sys.version)
    print("executable=", sys.executable)
    print("platform=", platform.platform())
    print("machine=", platform.machine())
