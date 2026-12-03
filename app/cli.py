import json
import sys

from .router import Router

if __name__ == "__main__":
    r = Router()
    if sys.argv[1:] == ["models"]:
        print(json.dumps(r.status(), indent=2))
    else:
        print(r.chat([{"role": "user", "content": " ".join(sys.argv[1:]) or "say hi"}], role="chat"))
