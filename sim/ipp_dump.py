#!/usr/bin/env python3
"""Print every Get-Printer-Attributes value for a queue, the way the booth app sees it over IPP.

    python3 ipp_dump.py [host] [queue]        defaults: localhost dnp
"""
import sys

import cups

host = sys.argv[1] if len(sys.argv) > 1 else "localhost"
queue = sys.argv[2] if len(sys.argv) > 2 else "dnp"
cups.setServer(host)
attrs = cups.Connection().getPrinterAttributes(queue)
for key in sorted(attrs):
    print(f"{key} = {attrs[key]!r}")
