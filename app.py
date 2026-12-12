"""StreamClip command line and backwards-compatible Python entry point."""
import sys

from streamclip import api

if __name__ == "__main__":
    sys.modules["app"] = api
    api.main()
else:
    sys.modules[__name__] = api
