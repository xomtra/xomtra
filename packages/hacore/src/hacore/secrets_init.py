"""``python -m hacore.secrets_init``: the one-shot service secrets-init (ADR 077).

Without arguments it runs ``init`` (compose); the add-on runs ``addon <secrets.env>
<dir>`` on every start (ADR 107 point 3).
"""

import sys

from hacore.secretstore import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:] or ["init"]))
