# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, Ambiq
"""Command adapters for the device pack catalog."""

import argparse

from .. import api
from ..models import CommandCategory, CommandScope
from ._hints import command_hint


@command_hint("pack list", CommandCategory.MAINTENANCE, CommandScope.GLOBAL, "nsx pack fetch")
def cmd_pack_list(args: argparse.Namespace) -> None:
    for pack in api.list_packs():
        status = "cached" if pack.cached else "not cached"
        print(f"{pack.name}  {pack.version}  {status}  {pack.filename}")


@command_hint("pack fetch", CommandCategory.MAINTENANCE, CommandScope.GLOBAL, "nsx pack list")
def cmd_pack_fetch(args: argparse.Namespace) -> None:
    print(api.fetch_pack(args.name, url=args.url, file=args.file))
