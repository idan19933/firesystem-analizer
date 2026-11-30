#!/usr/bin/env python3
"""
dxf_parser.py v1.0 — Color-based DXF analyzer for fire safety plans.
Classifies entities by ACI color code instead of text keywords.
Works on DXF files with 0 TEXT entities and 0 named blocks.
Scale: 1 DXF unit = 0.1 meters (decimetre, typical 1:100 Israeli plans).
"""
import sys, json, os, time, math
import numpy as np
from PIL import Image

DXF_UNIT_TO_METERS = 0.1

def log(msg):
    print(msg, file=sys.stderr)

def compress_for_claude(png_path, max_px=4096, quality=92):
    """Compress a PNG zone image to JPEG. 4096px @ JPEG 92% ~ 1-3MB per image.
    Files API handles anything over 3.5MB (up to 500MB)."""
    img = Image.open(png_path)
    w, h = img.size
    if w > max_px or h > max_px:
        scale = min(max_px / w, max_px / h)
        img = img.resize((int(w * scale), int(h * scale)), Image.LANCZOS)
    if img.mode in ('RGBA', 'P'):
        img = img.convert('RGB')
    jpg_path = png_path.replace('.png', '.jpg')
    img.save(jpg_path, 'JPEG', quality=quality, optimize=True)
    size_mb = os.path.getsize(jpg_path) / (1024 * 1024)
    if size_mb > 4.0:
        img.save(jpg_path, 'JPEG', quality=65, optimize=True)
    os.remove(png_path)
    log(f"  Compressed {os.path.basename(png_path)} -> {os.path.basename(jpg_path)} ({os.path.getsize(jpg_path)//1024}KB)")
    return jpg_path

# ---- ACI Color Classification Map ----
COLOR_ROLES = {
    0:   {'role': 'walls',              'label_he': '\u05e7\u05d9\u05e8\u05d5\u05ea',              'weight': 1.0},
    7:   {'role': 'annotations',        'label_he': '\u05d4\u05e2\u05e8\u05d5\u05ea / \u05db\u05d9\u05ea\u05d5\u05d1',      'weight': 0.1},
    12:  {'role': 'structural',         'label_he': '\u05d0\u05dc\u05de\u05e0\u05d8\u05d9\u05dd \u05e7\u05d5\u05e0\u05e1\u05d8\u05e8\u05d5\u05e7\u05d8\u05d9\u05d1\u05d9\u05d9\u05dd', 'weight': 0.8},
    92:  {'role': 'dimensions',         'label_he': '\u05de\u05d9\u05d3\u05d5\u05ea',              'weight': 0.1},
    134: {'role': 'stairs',             'label_he': '\u05d7\u05d3\u05e8\u05d9 \u05de\u05d3\u05e8\u05d2\u05d5\u05ea',        'weight': 1.0},
    150: {'role': 'openings',           'label_he': '\u05e4\u05ea\u05d7\u05d9\u05dd \u05d5\u05d3\u05dc\u05ea\u05d5\u05ea',       'weight': 1.0},
    160: {'role': 'secondary_struct',   'label_he': '\u05de\u05d1\u05e0\u05d4 \u05de\u05e9\u05e0\u05d9',          'weight': 0.5},
    252: {'role': 'partitions',         'label_he': '\u05de\u05d7\u05d9\u05e6\u05d5\u05ea',             'weight': 0.7},
    253: {'role': 'rooms',              'label_he': '\u05d7\u05d3\u05e8\u05d9\u05dd \u05d5\u05d0\u05d6\u05d5\u05e8\u05d9\u05dd',      'weight': 1.0},
    254: {'role': 'secondary_spaces',   'label_he': '\u05de\u05e8\u05d7\u05d1\u05d9\u05dd \u05de\u05e9\u05e0\u05d9\u05d9\u05dd',      'weight': 0.5},
    1:   {'role': 'fire_safety',        'label_he': '\u05d0\u05dc\u05de\u05e0\u05d8\u05d9 \u05d1\u05d8\u05d9\u05d7\u05d5\u05ea \u05d0\u05e9',  'weight': 1.0},
}

def shoelace_area(pts):
    """Compute polygon area via Shoelace formula. Returns area in DXF units squared."""
    n = len(pts)
    if n < 3:
        return 0.0
    area = 0.0
    for i in range(n):
        j = (i + 1) % n
        area += pts[i][0] * pts[j][1]
        area -= pts[j][0] * pts[i][1]
    return abs(area) / 2.0

def classify_color(aci_color):
    """Returns role string from COLOR_ROLES, or 'other' for unmapped colors."""
    if aci_color in COLOR_ROLES:
        return COLOR_ROLES[aci_color]['role']
    return 'other'

def collect_geometry(msp):
    """
    Single pass over modelspace. Accumulates segments per color role.
    Returns:
        segs_by_color: dict of color_int -> list of [(x0,y0),(x1,y1)]
        polylines_by_color: dict of color_int -> list of point-lists (for Shoelace)
        counts: dict of entity_type -> count
        total_entities: int
    """
    segs_by_color = {}
    polylines_by_color = {}
    counts = {}

    for e in msp:
        try:
            t = e.dxftype()
            counts[t] = counts.get(t, 0) + 1

            # Get ACI color (default 0 = BYLAYER, treat as 0/black)
            # Note: color 0 means BYLAYER. For files with only default layers,
            # the actual rendered color depends on layer definition. Treating as walls is safe
            # for typical Israeli fire safety plans with minimal layer structure.
            try:
                color = e.dxf.color
            except Exception:
                color = 0

            if color not in segs_by_color:
                segs_by_color[color] = []
            if color not in polylines_by_color:
                polylines_by_color[color] = []

            if t == 'LINE':
                s, end = e.dxf.start, e.dxf.end
                segs_by_color[color].append([(s.x, s.y), (end.x, end.y)])

            elif t == 'LWPOLYLINE':
                pts = list(e.get_points(format='xy'))
                if len(pts) >= 2:
                    for j in range(len(pts) - 1):
                        segs_by_color[color].append([pts[j], pts[j+1]])
                    if e.closed and len(pts) > 2:
                        segs_by_color[color].append([pts[-1], pts[0]])
                        polylines_by_color[color].append(pts)

            elif t == 'POLYLINE':
                pts = [(v.dxf.location.x, v.dxf.location.y)
                       for v in e.vertices if v.dxf.location is not None]
                if len(pts) >= 2:
                    for j in range(len(pts) - 1):
                        segs_by_color[color].append([pts[j], pts[j+1]])
                    if e.is_closed and len(pts) > 2:
                        segs_by_color[color].append([pts[-1], pts[0]])
                        polylines_by_color[color].append(pts)

            elif t == 'CIRCLE':
                c = e.dxf.center
                r = e.dxf.radius
                angles = np.linspace(0, 2 * np.pi, 36)
                cx = c.x + r * np.cos(angles)
                cy = c.y + r * np.sin(angles)
                for j in range(len(angles) - 1):
                    segs_by_color[color].append([(cx[j], cy[j]), (cx[j+1], cy[j+1])])

            elif t == 'ARC':
                c = e.dxf.center
                r = e.dxf.radius
                sa = np.radians(e.dxf.start_angle)
                ea = np.radians(e.dxf.end_angle)
                if ea < sa:
                    ea += 2 * np.pi
                angles = np.linspace(sa, ea, max(12, int((ea - sa) / 0.2)))
                cx = c.x + r * np.cos(angles)
                cy = c.y + r * np.sin(angles)
                for j in range(len(angles) - 1):
                    segs_by_color[color].append([(cx[j], cy[j]), (cx[j+1], cy[j+1])])

        except Exception:
            pass

    total_entities = sum(counts.values())
    return segs_by_color, polylines_by_color, counts, total_entities


def compute_bounds(seg_arr):
    """Returns (xmin, xmax, ymin, ymax, aspect) from segment array."""
    all_x = seg_arr[:, :, 0].flatten()
    all_y = seg_arr[:, :, 1].flatten()
    xmin = float(np.percentile(all_x, 0.5))
    xmax = float(np.percentile(all_x, 99.5))
    ymin = float(np.percentile(all_y, 0.5))
    ymax = float(np.percentile(all_y, 99.5))
    pad = max(xmax - xmin, ymax - ymin) * 0.01
    xmin -= pad
    xmax += pad
    ymin -= pad
    ymax += pad
    aspect = (xmax - xmin) / max(ymax - ymin, 1)
    return (xmin, xmax, ymin, ymax, aspect)


def detect_staircases(lines_134, dxf_unit_to_meters=0.1):
    """
    Detect staircase zones from diagonal LINE entities (color 134).
    Uses spatial clustering: group lines whose midpoints are within ~50 DXF units.
    """
    if len(lines_134) == 0:
        return []

    arr = np.array(lines_134, dtype=np.float64)  # shape (N, 2, 2)

    # Compute angles (0-180 degrees)
    dx = arr[:, 1, 0] - arr[:, 0, 0]
    dy = arr[:, 1, 1] - arr[:, 0, 1]
    angles = np.degrees(np.arctan2(dy, dx)) % 180.0

    # Filter diagonal lines: 140-175 degrees range (matching ~164 deg staircase hatch)
    diagonal_mask = (angles >= 140) & (angles <= 175)
    diag_lines = arr[diagonal_mask]

    if len(diag_lines) == 0:
        log("No diagonal staircase lines found")
        return []

    # Compute midpoints
    midpoints = (diag_lines[:, 0] + diag_lines[:, 1]) / 2.0

    # Greedy spatial clustering with epsilon = 50 DXF units
    EPSILON = 50.0
    used = np.zeros(len(midpoints), dtype=bool)
    clusters = []

    for i in range(len(midpoints)):
        if used[i]:
            continue
        dists = np.sqrt(np.sum((midpoints - midpoints[i]) ** 2, axis=1))
        members = np.where(dists < EPSILON)[0]
        used[members] = True

        member_lines = diag_lines[members]
        all_pts = member_lines.reshape(-1, 2)
        cx0 = float(all_pts[:, 0].min())
        cx1 = float(all_pts[:, 0].max())
        cy0 = float(all_pts[:, 1].min())
        cy1 = float(all_pts[:, 1].max())
        centroid = [float(midpoints[members, 0].mean()), float(midpoints[members, 1].mean())]

        clusters.append({
            'centroid_dxf': centroid,
            'centroid_m': [round(centroid[0] * dxf_unit_to_meters, 1),
                           round(centroid[1] * dxf_unit_to_meters, 1)],
            'bbox': {'x0': cx0, 'x1': cx1, 'y0': cy0, 'y1': cy1},
            'line_count': int(len(members)),
        })

    log(f"Detected {len(clusters)} staircase clusters from {len(diag_lines)} diagonal lines")
    return clusters


def detect_openings(polylines_150, dxf_unit_to_meters=0.1):
    """
    Measure door/window opening widths from LWPOLYLINE entities at color 150.
    Width = min(bbox_width, bbox_height) to get the clear opening dimension.
    """
    openings = []
    for pts in polylines_150:
        if len(pts) < 2:
            continue
        arr = np.array(pts)
        w = float(arr[:, 0].max() - arr[:, 0].min())
        h = float(arr[:, 1].max() - arr[:, 1].min())
        clear = min(w, h) if min(w, h) > 1 else max(w, h)
        clear_m = round(clear * dxf_unit_to_meters, 2)
        cx = float(arr[:, 0].mean())
        cy = float(arr[:, 1].mean())

        if clear_m >= 1.6:
            kind = 'double_door'
        elif clear_m >= 0.6:
            kind = 'door'
        else:
            kind = 'window'

        openings.append({
            'kind': kind,
            'width_m': clear_m,
            'position_m': [round(cx * dxf_unit_to_meters, 1), round(cy * dxf_unit_to_meters, 1)],
            'centroid_dxf': [cx, cy],
        })

    doors = [o for o in openings if o['kind'] in ('door', 'double_door')]
    log(f"Detected {len(openings)} openings ({len(doors)} doors)")
    return openings


def detect_rooms(polylines_253, dxf_unit_to_meters=0.1):
    """
    Compute room areas from closed LWPOLYLINE entities at color 253.
    Filters out tiny polygons (< 1 sqm) and huge ones (> 5000 sqm).
    Caps at 200 largest rooms.
    """
    rooms = []
    unit_sq = dxf_unit_to_meters ** 2

    for pts in polylines_253:
        if len(pts) < 3:
            continue
        area_dxf = shoelace_area(pts)
        area_sqm = area_dxf * unit_sq
        if area_sqm < 1.0 or area_sqm > 5000.0:
            continue
        arr = np.array(pts)
        cx = float(arr[:, 0].mean())
        cy = float(arr[:, 1].mean())
        rooms.append({
            'area_sqm': round(area_sqm, 1),
            'centroid_m': [round(cx * dxf_unit_to_meters, 1), round(cy * dxf_unit_to_meters, 1)],
            'centroid_dxf': [cx, cy],
            'vertex_count': len(pts),
        })

    rooms.sort(key=lambda r: r['area_sqm'], reverse=True)
    rooms = rooms[:200]
    total_area = round(sum(r['area_sqm'] for r in rooms), 1)
    log(f"Detected {len(rooms)} rooms, total area {total_area} sqm")
    return rooms, total_area


def detect_fire_elements(segs_color_1, dxf_unit_to_meters=0.1):
    """
    Cluster RED entities (ACI color 1) into fire safety zones.
    Uses centroid-based clustering with epsilon = 30 DXF units (3m).
    """
    if len(segs_color_1) == 0:
        return []

    arr = np.array(segs_color_1, dtype=np.float64)
    midpoints = (arr[:, 0] + arr[:, 1]) / 2.0

    # Subsample for speed if very large
    if len(midpoints) > 5000:
        idx = np.linspace(0, len(midpoints) - 1, 5000, dtype=int)
        midpoints = midpoints[idx]

    EPSILON = 30.0
    used = np.zeros(len(midpoints), dtype=bool)
    clusters = []

    for i in range(len(midpoints)):
        if used[i]:
            continue
        dists = np.sqrt(np.sum((midpoints - midpoints[i]) ** 2, axis=1))
        members = np.where(dists < EPSILON)[0]
        used[members] = True

        member_pts = midpoints[members]
        cx0 = float(member_pts[:, 0].min())
        cx1 = float(member_pts[:, 0].max())
        cy0 = float(member_pts[:, 1].min())
        cy1 = float(member_pts[:, 1].max())
        centroid = [float(member_pts[:, 0].mean()), float(member_pts[:, 1].mean())]
        spread = max(cx1 - cx0, cy1 - cy0)

        kind = 'fire_zone_annotation' if spread > 200 else 'fire_element'
        clusters.append({
            'kind': kind,
            'centroid_m': [round(centroid[0] * dxf_unit_to_meters, 1),
                           round(centroid[1] * dxf_unit_to_meters, 1)],
            'centroid_dxf': centroid,
            'member_count': int(len(members)),
            'spread_m': round(spread * dxf_unit_to_meters, 1),
        })

    log(f"Detected {len(clusters)} fire element clusters from {len(segs_color_1)} segments")
    return clusters


def detect_sheets(seg_arr, xmin, xmax, ymin, ymax):
    """
    Detect individual plan sheets by finding X-coordinate gaps in segment distribution.
    Mirrors auto_detect_zones() from render_dxf_zones.py but works without text entities.
    """
    width = xmax - xmin
    all_x = seg_arr[:, :, 0].flatten()
    filtered = all_x[(all_x >= xmin) & (all_x <= xmax)]

    hist, edges = np.histogram(filtered, bins=300)
    threshold = max(hist) * 0.01
    gap_indices = np.where(hist < threshold)[0]

    sheets = []
    sec_start = xmin
    min_w = width * 0.03
    sheet_idx = 0

    SHEET_LABELS = [
        '\u05d2\u05d9\u05dc\u05d9\u05d5\u05df \u05d0',
        '\u05d2\u05d9\u05dc\u05d9\u05d5\u05df \u05d1',
        '\u05d2\u05d9\u05dc\u05d9\u05d5\u05df \u05d2',
        '\u05d2\u05d9\u05dc\u05d9\u05d5\u05df \u05d3',
        '\u05d2\u05d9\u05dc\u05d9\u05d5\u05df \u05d4',
        '\u05d2\u05d9\u05dc\u05d9\u05d5\u05df \u05d5',
        '\u05d2\u05d9\u05dc\u05d9\u05d5\u05df \u05d6',
        '\u05d2\u05d9\u05dc\u05d9\u05d5\u05df \u05d7',
    ]

    for idx in gap_indices:
        gap_x = float((edges[idx] + edges[idx + 1]) / 2)
        if gap_x - sec_start > min_w:
            label = SHEET_LABELS[sheet_idx] if sheet_idx < len(SHEET_LABELS) else f'\u05d2\u05d9\u05dc\u05d9\u05d5\u05df {sheet_idx+1}'
            sheets.append({
                'id': f'sheet_{sheet_idx}',
                'label_he': label,
                'x_min': sec_start,
                'x_max': gap_x,
                'y_min': ymin,
                'y_max': ymax,
                'priority': 1,
                'type': 'floor_plan',
                'checks': ['escape_routes', 'travel_distance', 'stairs', 'fire_doors'],
            })
            sec_start = gap_x
            sheet_idx += 1

    if xmax - sec_start > min_w:
        label = SHEET_LABELS[sheet_idx] if sheet_idx < len(SHEET_LABELS) else f'\u05d2\u05d9\u05dc\u05d9\u05d5\u05df {sheet_idx+1}'
        sheets.append({
            'id': f'sheet_{sheet_idx}',
            'label_he': label,
            'x_min': sec_start,
            'x_max': xmax,
            'y_min': ymin,
            'y_max': ymax,
            'priority': 1,
            'type': 'floor_plan',
            'checks': ['escape_routes', 'travel_distance', 'stairs', 'fire_doors'],
        })

    # If no gaps detected, treat the whole drawing as one sheet
    if not sheets:
        sheets.append({
            'id': 'sheet_0',
            'label_he': '\u05ea\u05db\u05e0\u05d9\u05ea \u05e9\u05dc\u05de\u05d4',
            'x_min': xmin, 'x_max': xmax, 'y_min': ymin, 'y_max': ymax,
            'priority': 1, 'type': 'floor_plan', 'checks': [],
        })

    log(f"Detected {len(sheets)} sheets")
    return sheets


def compute_escape_routes(rooms, staircases, openings, dxf_unit_to_meters=0.1):
    """
    Estimate maximum travel distance to nearest exit/staircase.
    Uses straight-line distance from each room centroid to nearest stair/door centroid.
    """
    if not rooms or (not staircases and not openings):
        return {'max_travel_to_exit_m': 0.0, 'avg_travel_to_exit_m': 0.0}

    exit_pts = []
    for s in staircases:
        exit_pts.append(s['centroid_m'])
    for o in openings:
        if o['kind'] in ('door', 'double_door'):
            exit_pts.append(o['position_m'])

    if not exit_pts:
        return {'max_travel_to_exit_m': 0.0, 'avg_travel_to_exit_m': 0.0}

    exit_arr = np.array(exit_pts)
    room_arr = np.array([r['centroid_m'] for r in rooms])

    travels = []
    for i in range(len(room_arr)):
        dists = np.sqrt(np.sum((exit_arr - room_arr[i]) ** 2, axis=1))
        travels.append(float(np.min(dists)))

    return {
        'max_travel_to_exit_m': round(max(travels), 1),
        'avg_travel_to_exit_m': round(sum(travels) / len(travels), 1),
    }


def render_overview(segs_by_color, bounds, output_dir):
    """Render color-coded overview PNG. Each ACI color group rendered with a distinct color."""
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from matplotlib.collections import LineCollection
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = None

    xmin, xmax, ymin, ymax, aspect = bounds

    VISUAL_COLORS = {
        0:   '#2d3748',   # walls -> dark gray
        7:   '#a0aec0',   # annotations -> light gray
        12:  '#744210',   # structural -> brown
        92:  '#4a5568',   # dimensions -> gray
        134: '#d69e2e',   # stairs -> gold
        150: '#3182ce',   # openings -> blue
        160: '#718096',   # secondary struct -> medium gray
        252: '#553c9a',   # partitions -> purple
        253: '#38a169',   # rooms -> green
        254: '#81e6d9',   # secondary spaces -> teal
        1:   '#e53e3e',   # fire safety -> red
    }

    fig_h = 14
    fig_w = min(fig_h * aspect, 140)
    fig, ax = plt.subplots(1, 1, figsize=(max(fig_w, 6), fig_h))
    ax.set_facecolor('white')
    ax.set_aspect('equal')
    ax.axis('off')
    ax.set_xlim(xmin, xmax)
    ax.set_ylim(ymin, ymax)

    for color, segs in sorted(segs_by_color.items(), key=lambda x: len(x[1])):
        if not segs:
            continue
        vis_color = VISUAL_COLORS.get(color, '#718096')
        lw = 0.3 if color in (253, 254, 92) else 0.5
        lc = LineCollection(segs, colors=vis_color, linewidths=lw, alpha=0.8)
        ax.add_collection(lc)

    overview_path = os.path.join(output_dir, 'overview.png')
    fig.savefig(overview_path, dpi=300, bbox_inches='tight',
                facecolor='white', pad_inches=0.2)
    plt.close(fig)

    overview_path = compress_for_claude(overview_path)

    size_kb = os.path.getsize(overview_path) // 1024
    log(f"Overview: {size_kb}KB")
    return overview_path


def render_sheets(seg_arr, segs_by_color, sheet_defs, bounds, output_dir):
    """Render one PNG per detected sheet, filtered to each sheet's X bounds."""
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from matplotlib.collections import LineCollection
    from PIL import Image

    xmin, xmax, ymin, ymax, aspect = bounds
    results = []

    for sheet in sheet_defs:
        sx0, sx1 = sheet['x_min'], sheet['x_max']
        sy0, sy1 = sheet.get('y_min', ymin), sheet.get('y_max', ymax)

        # Filter segments: bounding box clip (matching render_dxf_zones.py lines 520-524)
        mask_x = ~((seg_arr[:, 0, 0] > sx1) & (seg_arr[:, 1, 0] > sx1)) & \
                 ~((seg_arr[:, 0, 0] < sx0) & (seg_arr[:, 1, 0] < sx0))
        mask_y = ~((seg_arr[:, 0, 1] > sy1) & (seg_arr[:, 1, 1] > sy1)) & \
                 ~((seg_arr[:, 0, 1] < sy0) & (seg_arr[:, 1, 1] < sy0))
        sheet_mask = mask_x & mask_y
        sheet_segs = seg_arr[sheet_mask]
        seg_count = int(sheet_mask.sum())

        if seg_count < 5:
            log(f"  Skipping {sheet['id']} -- only {seg_count} segments")
            continue

        sw = sx1 - sx0
        sh_h = sy1 - sy0
        sa = sw / max(sh_h, 1)
        fig_h = 16
        fig_w = max(min(fig_h * sa, 60), 5)

        fig, ax = plt.subplots(1, 1, figsize=(fig_w, fig_h))
        ax.set_facecolor('white')
        ax.set_aspect('equal')
        ax.axis('off')
        ax.set_xlim(sx0, sx1)
        ax.set_ylim(sy0, sy1)

        lc = LineCollection(sheet_segs.tolist(), colors='#1a202c', linewidths=0.3)
        ax.add_collection(lc)

        zpath = os.path.join(output_dir, f'{sheet["id"]}.png')
        fig.savefig(zpath, dpi=300, bbox_inches='tight', facecolor='white', pad_inches=0.1)
        plt.close(fig)

        zpath = compress_for_claude(zpath)

        zimg = Image.open(zpath)
        zw_px, zh_px = zimg.size
        size_kb = os.path.getsize(zpath) // 1024
        results.append((sheet, zpath, size_kb, [zw_px, zh_px], seg_count))
        log(f"  {sheet['id']}: {size_kb}KB, {seg_count} segs, {zw_px}x{zh_px}px")

    return results


def parse_dxf(dxf_path, output_dir):
    """Main entry point. Produces JSON matching render_dxf_zones.py v2.0 output schema."""
    import ezdxf
    import matplotlib
    matplotlib.use('Agg')

    start = time.time()
    os.makedirs(output_dir, exist_ok=True)

    log(f"Loading {os.path.basename(dxf_path)}...")
    doc = ezdxf.readfile(dxf_path)
    msp = doc.modelspace()
    load_time = time.time() - start
    log(f"Loaded in {load_time:.1f}s")

    # Step 1: Collect geometry by color
    t0 = time.time()
    segs_by_color, polys_by_color, counts, total_entities = collect_geometry(msp)
    collect_time = time.time() - t0
    log(f"Collected geometry in {collect_time:.1f}s — {total_entities} entities")

    # Step 2: Build combined segment array for sheet detection and rendering
    all_segs = []
    for color, segs in segs_by_color.items():
        all_segs.extend(segs)

    if len(all_segs) < 10:
        print(json.dumps({'success': False, 'error': 'No geometry found'}))
        return

    seg_arr = np.array(all_segs, dtype=np.float64)  # shape (N, 2, 2)
    bounds = compute_bounds(seg_arr)
    xmin, xmax, ymin, ymax, aspect = bounds
    log(f"Bounds: X[{xmin:.1f},{xmax:.1f}] Y[{ymin:.1f},{ymax:.1f}] Aspect: {aspect:.1f}")

    # Step 3: Detect features
    staircases = detect_staircases(segs_by_color.get(134, []))
    openings   = detect_openings(polys_by_color.get(150, []))
    rooms, total_area = detect_rooms(polys_by_color.get(253, []))
    fire_elems = detect_fire_elements(segs_by_color.get(1, []))
    escape     = compute_escape_routes(rooms, staircases, openings)

    # Step 4: Detect sheet layout
    sheet_defs = detect_sheets(seg_arr, xmin, xmax, ymin, ymax)

    # Step 5: Render overview
    t_render = time.time()
    overview_path = render_overview(segs_by_color, bounds, output_dir)
    overview_time = time.time() - t_render

    # Step 6: Render sheets
    sheet_renders = render_sheets(seg_arr, segs_by_color, sheet_defs, bounds, output_dir)

    # Step 7: Build zone_results list (matches render_dxf_zones.py zone_results schema)
    zone_results = []
    for sheet, zpath, size_kb, dims, seg_count in sheet_renders:
        # Filter rooms/objects to this sheet's X range
        sheet_rooms = [r for r in rooms
                       if sheet['x_min'] <= r['centroid_dxf'][0] <= sheet['x_max']]
        sheet_stairs = [s for s in staircases
                        if sheet['x_min'] <= s['centroid_dxf'][0] <= sheet['x_max']]
        sheet_doors = [o for o in openings if o['kind'] != 'window'
                       and sheet['x_min'] <= o['centroid_dxf'][0] <= sheet['x_max']]
        sheet_fire = [f for f in fire_elems
                      if sheet['x_min'] <= f['centroid_dxf'][0] <= sheet['x_max']]

        metrics = {
            'measurements': {
                'width_m': round((sheet['x_max'] - sheet['x_min']) * DXF_UNIT_TO_METERS, 1),
                'height_m': round((sheet['y_max'] - sheet['y_min']) * DXF_UNIT_TO_METERS, 1),
            },
            'rooms': sheet_rooms[:30],
            'total_area_sqm': round(sum(r['area_sqm'] for r in sheet_rooms), 1),
            'room_count': len(sheet_rooms),
            'objects': {
                'stairs':        {'count': len(sheet_stairs), 'positions': []},
                'exits':         {'count': len(sheet_doors), 'positions': []},
                'fire_elements': {'count': len(sheet_fire), 'positions': []},
            },
            'distances': {
                'max_travel_to_exit_m': escape['max_travel_to_exit_m'],
                'avg_sprinkler_spacing_m': 0.0,
                'avg_detector_spacing_m': 0.0,
            },
            'openings': [o for o in openings
                         if sheet['x_min'] <= o['centroid_dxf'][0] <= sheet['x_max']],
            'staircases': sheet_stairs,
        }

        zone_results.append({
            'zone_id': sheet['id'],
            'label_he': sheet['label_he'],
            'image_path': zpath,
            'bounds': {'x_min': sheet['x_min'], 'x_max': sheet['x_max'],
                       'y_min': sheet.get('y_min', ymin), 'y_max': sheet.get('y_max', ymax)},
            'size_kb': size_kb,
            'dimensions': dims,
            'segment_count': seg_count,
            'priority': sheet.get('priority', 1),
            'type': sheet.get('type', 'floor_plan'),
            'checks': sheet.get('checks', []),
            'render_time': 0.0,
            'metrics': metrics,
        })

    # Step 8: Global metrics
    global_metrics = {
        'building_width_m':      round((xmax - xmin) * DXF_UNIT_TO_METERS, 1),
        'building_depth_m':      round((ymax - ymin) * DXF_UNIT_TO_METERS, 1),
        'total_room_area_sqm':   total_area,
        'total_rooms':           len(rooms),
        'staircase_count':       len(staircases),
        'opening_count':         len(openings),
        'door_count':            len([o for o in openings if o['kind'] != 'window']),
        'fire_element_clusters': len(fire_elems),
        'objects_total': {
            'stairs':       len(staircases),
            'exits':        len([o for o in openings if o['kind'] != 'window']),
            'fire_elements': len(fire_elems),
            'sprinklers':   0,
            'detectors':    0,
        },
        'max_travel_to_exit_m':      escape['max_travel_to_exit_m'],
        'avg_sprinkler_spacing_m':   0.0,
        'avg_detector_spacing_m':    0.0,
    }

    total_time = time.time() - start

    # Step 9: Output JSON to stdout (matching render_dxf_zones.py result schema)
    result = {
        'success': True,
        'version': 'dxf_parser v1.0 (color-based)',
        'layout_source': 'color_gap_detection',
        'total_entities': total_entities,
        'entity_counts': counts,
        'total_segments': len(all_segs),
        'bounds': {'x_min': xmin, 'x_max': xmax, 'y_min': ymin, 'y_max': ymax},
        'aspect_ratio': round(aspect, 1),
        'overview_image': overview_path,
        'zones': zone_results,
        'total_zones': len(zone_results),
        'global_metrics': global_metrics,
        'dxf_unit_to_meters': DXF_UNIT_TO_METERS,
        'color_summary': {str(c): len(s) for c, s in segs_by_color.items()},
        'timing': {
            'load': round(load_time, 1),
            'collect': round(collect_time, 1),
            'overview_render': round(overview_time, 1),
            'total': round(total_time, 1),
        }
    }
    print(json.dumps(result))


if __name__ == '__main__':
    if len(sys.argv) < 3:
        print(json.dumps({'success': False, 'error': 'Usage: dxf_parser.py <dxf_path> <output_dir>'}))
        sys.exit(1)
    parse_dxf(sys.argv[1], sys.argv[2])
