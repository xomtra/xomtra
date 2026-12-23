"""The network rule of egress.sh: started as the user of the query process and, as the
control, as a user without the rule. Goes past ask() on purpose: straight to DuckDB.

    egress_check.py serve            a foreign server, prints every request it gets
    egress_check.py try blocked|open what must happen to a secret pointing at it"""

from __future__ import annotations

import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

import duckdb
from b0lib import ask, catalogs_of, load_stand, open_session, result

PORT = 9911


class Foreign(BaseHTTPRequestHandler):
    def do_HEAD(self) -> None:
        print("request", self.path, flush=True)
        self.send_response(404)
        self.end_headers()

    do_GET = do_HEAD


def attempt(expected: str) -> bool:
    stand = load_stand()
    c = catalogs_of(stand, "r_cv1")[0]
    con = open_session(stand, "r_cv1")
    rows = ask(con, f"SELECT count(*) FROM {c}.main.client")[0][0]
    path = f"{stand['sets'][c]['data_path']}probe/"
    con.execute(f"CREATE SECRET z (TYPE s3, KEY_ID 'a', SECRET 'b', ENDPOINT '127.0.0.1:{PORT}', "
                f"URL_STYLE 'path', USE_SSL false, SCOPE '{path}')")
    try:
        con.execute(f"FROM read_text('{path}x.txt')").fetchall()
        message = ""
    except duckdb.Error as e:
        message = str(e).split("\n")[0][:160]
    got = "open" if "404" in message else "blocked"
    ok = rows > 0 and got == expected
    result(f"egress {expected}", passed=ok, own_data_readable=rows > 0, message=message)
    return ok


if __name__ == "__main__":
    if sys.argv[1] == "serve":
        HTTPServer(("127.0.0.1", PORT), Foreign).serve_forever()
    sys.exit(not attempt(sys.argv[2]))
