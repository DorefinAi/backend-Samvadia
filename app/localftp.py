"""A test FTP server on this computer, laid out like the newsroom FTP, so testing never touches 10.1.1.20.

    python -m app.localftp                      # serves D:\\SamvadiaFTP on ftp://127.0.0.1:2221
    python -m app.localftp --root E:\\other      # another folder

The first run creates the tree: one folder per district and state (locations.ftp_folder, the same names as on the
newsroom FTP) and Vartamaan_DND, where Samvadia's own uploads land. Point the backend at it in .env:

    FTP_PROTOCOL=ftp  FTP_HOST=127.0.0.1  FTP_PORT=2221  FTP_USER=samvadia  FTP_PASSWORD=samvadia-test

Local test only: the login is fixed and the server listens on 127.0.0.1, never on the network.
"""
import argparse
import logging
from pathlib import Path

from app.services.districts import SEED

DEFAULT_ROOT = Path("D:/SamvadiaFTP")
PORT = 2221  # 2121 is the devstack's FTP
USER, PASSWORD = "samvadia", "samvadia-test"
WRITE_ROOT = "Vartamaan_DND"


def build_tree(root: Path) -> int:
    """Create the district, state and write-root folders that are missing. Returns how many were made."""
    made = 0
    for folder in [WRITE_ROOT, *sorted({f.strip("/") for _, _, _, f, _ in SEED if f})]:
        path = root / folder
        if not path.is_dir():
            path.mkdir(parents=True)
            made += 1
    return made


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m app.localftp")
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT, help=f"folder to serve (default {DEFAULT_ROOT})")
    parser.add_argument("--port", type=int, default=PORT)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    made = build_tree(args.root)
    from pyftpdlib.authorizers import DummyAuthorizer
    from pyftpdlib.handlers import FTPHandler
    from pyftpdlib.servers import FTPServer

    auth = DummyAuthorizer()
    auth.add_user(USER, PASSWORD, str(args.root), perm="elradfmwMT")
    handler = type("TestFtp", (FTPHandler,), {"authorizer": auth, "encoding": "utf-8"})
    print(f"\nTest FTP: ftp://127.0.0.1:{args.port}  serving {args.root}  ({made} folders created)")
    print(f"Samvadia uploads land in {args.root / WRITE_ROOT}. Ctrl+C stops it.\n")
    FTPServer(("127.0.0.1", args.port), handler).serve_forever()


if __name__ == "__main__":
    main()
