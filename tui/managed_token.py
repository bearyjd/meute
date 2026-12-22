#!/usr/bin/env python3
"""Create and check managed API credentials (`meute managed-token`)."""
from __future__ import annotations

import argparse
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "lib"))
sys.path.insert(0, HERE)
import managed_web  # noqa: E402


def main(argv=None) -> int:
    os.umask(0o077)
    cli = argparse.ArgumentParser(prog="meute managed-token")
    actions = cli.add_subparsers(dest="action", required=True)
    create = actions.add_parser("create", help="add an operator and print its token once")
    create.add_argument("--operator", required=True)
    create.add_argument("--scopes", required=True, help="comma list of read,start,stop,reconcile,budget,repos")
    create.add_argument("--credentials", required=True, metavar="FILE")
    create.add_argument("--plaintext-file", metavar="FILE",
                        help='write {"token": ...} here (mode 0600) instead of stdout')
    check = actions.add_parser("check", help="fail if two credential files share a token")
    check.add_argument("--browser", required=True, metavar="FILE")
    check.add_argument("--paseo", required=True, metavar="FILE")
    args = cli.parse_args(argv)
    try:
        if args.action == "create":
            token = managed_web.create_credential(
                args.credentials, args.operator, [s for s in args.scopes.split(",") if s],
                args.plaintext_file)
            if args.plaintext_file:
                print(f"token written to {args.plaintext_file}; digest recorded in {args.credentials}",
                      file=sys.stderr)
            else:
                print(token)
            return 0
        shared = managed_web.shared_digests(managed_web.load_credentials(args.browser),
                                            managed_web.load_credentials(args.paseo))
        if shared:
            print("error: the browser and Paseo credential files share a token", file=sys.stderr)
            return 1
        print("ok: the credential files share no token")
        return 0
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
