#!/usr/bin/env python3
"""Lab memory pressure: random reads over a file much larger than the container's memory limit (page-cache thrash)."""

import mmap
import os
import random
import sys
import time

fd = os.open("/var/tmp/big", os.O_RDONLY)
view = mmap.mmap(fd, 0, prot=mmap.PROT_READ)
size = len(view)
end = time.time() + float(sys.argv[1])
total = 0
while time.time() < end:
    total += view[random.randrange(size)]
