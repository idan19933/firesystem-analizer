#!/usr/bin/env python3
"""Quick DXF probe: count TEXT, MTEXT, and INSERT entities in first 50K entities."""
import sys, json

if len(sys.argv) < 2:
    print(json.dumps({"error": "Usage: probe_dxf.py <dxf_path>"}))
    sys.exit(1)

try:
    import ezdxf
    doc = ezdxf.readfile(sys.argv[1])
    msp = doc.modelspace()
    tc = 0
    bc = 0
    n = 0
    for e in msp:
        t = e.dxftype()
        if t in ("TEXT", "MTEXT"):
            tc += 1
        elif t == "INSERT":
            bc += 1
        n += 1
        if n > 50000:
            break
    print(json.dumps({"text_count": tc, "block_count": bc, "sampled": n}))
except Exception as ex:
    print(json.dumps({"error": str(ex)}))
    sys.exit(1)
