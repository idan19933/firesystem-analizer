#!/usr/bin/env python3
"""render_dxf_zones.py v2.0 — Zone-based DXF renderer with spatial metrics extraction.

Renders each plan sheet as a separate high-res PNG.
Uses hardcoded zone definitions for known multi-sheet layouts,
with auto-detection fallback via X-gap analysis.

v2.0: Adds real-world measurements, room area detection (Shoelace),
fire safety object detection by text keywords, and distance calculations.
Scale: 1 DXF unit = 0.1 meters (decimetre, typical 1:100 Israeli plans).
"""
import sys, json, os, time, math
import numpy as np
from PIL import Image

# Scale: 1 DXF unit = 1 decimetre = 0.1 meters

def compress_for_claude(png_path, max_px=4096, quality=92):
    """Compress a PNG zone image to JPEG. 4096px @ JPEG 92% for high detail.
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
    return jpg_path
DXF_UNIT_TO_METERS = 0.1

def log(msg):
    print(msg, file=sys.stderr)

# ---- Fire safety object detection keywords ----
OBJECT_KEYWORDS = {
    'sprinklers': ['ספרינקלר', 'מתז', 'sprinkler', 'spk', 'ראש מתז', 'מזנק'],
    'exits': ['יציאה', 'יציאת חירום', 'exit', 'מוצא', 'מוצא בטוח', 'דלת יציאה'],
    'stairs': ['מדרגות', 'חדר מדרגות', 'stair', 'גרם מדרגות', 'מדרגון'],
    'fire_doors': ['דלת אש', 'fire door', 'דלת חסינת אש', 'דא"ש', 'דלת עמידה'],
    'detectors': ['גלאי', 'גלאי עשן', 'גלאי חום', 'smoke det', 'detector', 'חיישן'],
    'extinguishers': ['מטף', 'מטפה', 'extinguisher', 'מטף כיבוי'],
    'hydrants': ['הידרנט', 'hydrant', 'ברז כיבוי', 'ברז שריפה', 'עמוד כיבוי'],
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

def detect_objects_in_zone(text_entities, zx0, zx1, zy0, zy1):
    """Detect fire safety objects from TEXT/MTEXT entities within zone bounds."""
    objects = {k: {'count': 0, 'positions': []} for k in OBJECT_KEYWORDS}
    zone_texts = [t for t in text_entities if zx0 <= t['x'] <= zx1 and zy0 <= t.get('y', 0) <= zy1]

    for te in zone_texts:
        txt = te['text'].lower()
        for obj_type, keywords in OBJECT_KEYWORDS.items():
            if any(kw in txt for kw in keywords):
                objects[obj_type]['count'] += 1
                objects[obj_type]['positions'].append([
                    round(te['x'] * DXF_UNIT_TO_METERS, 2),
                    round(te.get('y', 0) * DXF_UNIT_TO_METERS, 2)
                ])
                break  # each text matches at most one object type
    return objects

def compute_avg_spacing(positions):
    """Compute average nearest-neighbor spacing between positions (already in meters)."""
    if len(positions) < 2:
        return 0.0
    pts = np.array(positions)
    total_dist = 0.0
    for i in range(len(pts)):
        dists = np.sqrt(np.sum((pts - pts[i]) ** 2, axis=1))
        dists[i] = float('inf')  # exclude self
        total_dist += float(np.min(dists))
    return round(total_dist / len(pts), 1)

def measure_zone(zone_segs, zx0, zx1, zy0, zy1):
    """Compute bounding measurements for a zone in real meters."""
    if len(zone_segs) == 0:
        return {}
    unit = DXF_UNIT_TO_METERS
    # Zone bounding dimensions in meters
    bw = (zx1 - zx0) * unit
    bh = (zy1 - zy0) * unit

    # Segment lengths
    dx = (zone_segs[:, 1, 0] - zone_segs[:, 0, 0]) * unit
    dy = (zone_segs[:, 1, 1] - zone_segs[:, 0, 1]) * unit
    lengths = np.sqrt(dx**2 + dy**2)

    # Horizontal lines (nearly flat, >0.5m)
    horiz_mask = (np.abs(dy) < 0.05 * lengths) & (lengths > 0.5)
    vert_mask = (np.abs(dx) < 0.05 * lengths) & (lengths > 0.5)
    horiz = lengths[horiz_mask]
    vert = lengths[vert_mask]

    return {
        'bounding_width_m': round(float(bw), 1),
        'bounding_depth_m': round(float(bh), 1),
        'bounding_area_m2': round(float(bw * bh), 1),
        'longest_horiz_m': round(float(np.max(horiz)), 1) if len(horiz) > 0 else 0,
        'longest_vert_m': round(float(np.max(vert)), 1) if len(vert) > 0 else 0,
        'total_line_length_m': round(float(np.sum(lengths)), 1),
        'wall_count_gt_1m': int(np.sum(lengths > 1.0)),
    }

def extract_closed_polylines(msp, zx0, zx1, zy0, zy1):
    """Extract closed LWPOLYLINE/POLYLINE entities within zone, compute room areas."""
    rooms = []
    unit = DXF_UNIT_TO_METERS
    for e in msp:
        try:
            t = e.dxftype()
            if t == 'LWPOLYLINE' and e.closed:
                pts = list(e.get_points(format='xy'))
                if len(pts) < 3:
                    continue
                # Check if centroid is within zone
                cx = sum(p[0] for p in pts) / len(pts)
                cy = sum(p[1] for p in pts) / len(pts)
                if not (zx0 <= cx <= zx1 and zy0 <= cy <= zy1):
                    continue
                area_dxf = shoelace_area(pts)
                area_sqm = area_dxf * (unit ** 2)
                if area_sqm < 1.0 or area_sqm > 5000:  # filter noise and huge outlines
                    continue
                rooms.append({
                    'area_sqm': round(area_sqm, 1),
                    'centroid': [round(cx * unit, 1), round(cy * unit, 1)]
                })
            elif t == 'POLYLINE' and e.is_closed:
                pts = [(v.dxf.location.x, v.dxf.location.y) for v in e.vertices if v.dxf.location is not None]
                if len(pts) < 3:
                    continue
                cx = sum(p[0] for p in pts) / len(pts)
                cy = sum(p[1] for p in pts) / len(pts)
                if not (zx0 <= cx <= zx1 and zy0 <= cy <= zy1):
                    continue
                area_dxf = shoelace_area(pts)
                area_sqm = area_dxf * (unit ** 2)
                if area_sqm < 1.0 or area_sqm > 5000:
                    continue
                rooms.append({
                    'area_sqm': round(area_sqm, 1),
                    'centroid': [round(cx * unit, 1), round(cy * unit, 1)]
                })
        except:
            pass
    # Sort by area descending
    rooms.sort(key=lambda r: r['area_sqm'], reverse=True)
    return rooms

def compute_travel_distances(rooms, exits):
    """Compute max travel distance from any room centroid to nearest exit (in meters)."""
    if not rooms or not exits:
        return 0.0
    exit_pts = np.array(exits)  # already in meters
    max_dist = 0.0
    for room in rooms:
        rc = np.array(room['centroid'])
        dists = np.sqrt(np.sum((exit_pts - rc) ** 2, axis=1))
        min_d = float(np.min(dists))
        if min_d > max_dist:
            max_dist = min_d
    return round(max_dist, 1)

def extract_zone_metrics(msp, text_entities_full, zone_segs, zx0, zx1, zy0, zy1):
    """Extract all spatial metrics for a single zone."""
    t0 = time.time()

    # 1. Zone measurements
    measurements = measure_zone(zone_segs, zx0, zx1, zy0, zy1)

    # 2. Detect fire safety objects from text
    objects = detect_objects_in_zone(text_entities_full, zx0, zx1, zy0, zy1)

    # 3. Closed polyline room areas
    rooms = extract_closed_polylines(msp, zx0, zx1, zy0, zy1)
    total_room_area = round(sum(r['area_sqm'] for r in rooms), 1) if rooms else 0

    # 4. Spacing calculations
    sprinkler_spacing = compute_avg_spacing(objects['sprinklers']['positions'])
    detector_spacing = compute_avg_spacing(objects['detectors']['positions'])

    # 5. Travel distance to exits
    exit_positions = objects['exits']['positions'] + objects['stairs']['positions']
    max_travel = compute_travel_distances(rooms, exit_positions) if exit_positions else 0

    elapsed = time.time() - t0
    log(f"    Metrics: {len(rooms)} rooms, {total_room_area}m², "
        f"objects: spr={objects['sprinklers']['count']} det={objects['detectors']['count']} "
        f"exit={objects['exits']['count']} stairs={objects['stairs']['count']} "
        f"({elapsed:.2f}s)")

    # Build compact output — drop positions for large counts to keep JSON small
    objects_out = {}
    for k, v in objects.items():
        entry = {'count': v['count']}
        if v['positions'] and len(v['positions']) <= 50:
            entry['positions'] = v['positions']
        if k in ('sprinklers',) and sprinkler_spacing > 0:
            entry['avg_spacing_m'] = sprinkler_spacing
        if k in ('detectors',) and detector_spacing > 0:
            entry['avg_spacing_m'] = detector_spacing
        objects_out[k] = entry

    return {
        'measurements': measurements,
        'rooms': rooms[:30],  # cap at 30 largest rooms
        'total_area_sqm': total_room_area,
        'room_count': len(rooms),
        'objects': objects_out,
        'distances': {
            'max_travel_to_exit_m': max_travel,
            'avg_sprinkler_spacing_m': sprinkler_spacing,
            'avg_detector_spacing_m': detector_spacing,
        }
    }

# ---- Known zone definitions for common multi-sheet DXF files ----
# These are manually calibrated X-ranges for specific plan layouts.
# If the file's X extent matches, use these for precise cropping.
KNOWN_LAYOUTS = {
    # תוכנית מתוקנת 3 — 7 sheets across X: 42 → 3084
    'tochnit_metukenet': {
        'x_range': (30, 3100),  # approximate total X extent
        'zones': [
            {'id': 'water_schema',  'label_he': 'סכימת מים',           'x_min': 42,   'x_max': 285,  'priority': 2, 'type': 'water_schematic',  'checks': ['sprinkler_system', 'water_supply']},
            {'id': 'elevations',    'label_he': 'חזיתות הבניין',       'x_min': 285,  'x_max': 660,  'priority': 3, 'type': 'elevations',       'checks': ['building_height', 'external_escape']},
            {'id': 'sections',      'label_he': 'חתכים',               'x_min': 1100, 'x_max': 1700, 'priority': 3, 'type': 'sections',         'checks': ['headroom', 'floor_height', 'stairwell']},
            {'id': 'floor_plans',   'label_he': 'תכניות קומות',        'x_min': 1700, 'x_max': 2230, 'priority': 1, 'type': 'floor_plans',      'checks': ['escape_routes', 'travel_distance', 'exits', 'stairs', 'fire_doors']},
            {'id': 'upper_site',    'label_he': 'תוכנית עליונה / מגרש', 'x_min': 2230, 'x_max': 2700, 'priority': 3, 'type': 'site_plan',        'checks': ['fire_truck_access']},
            {'id': 'fire_notes',    'label_he': 'רישום שמורות + הערות', 'x_min': 2700, 'x_max': 3090, 'priority': 1, 'type': 'fire_safety_notes', 'checks': ['all']},
        ]
    }
}

def match_known_layout(xmin, xmax):
    """Check if drawing extent matches a known layout."""
    for name, layout in KNOWN_LAYOUTS.items():
        lx0, lx1 = layout['x_range']
        # Match if extents overlap by 80%+
        overlap = min(xmax, lx1) - max(xmin, lx0)
        extent = lx1 - lx0
        if extent > 0 and overlap / extent > 0.7:
            log(f"Matched known layout: {name}")
            return layout
    return None

def classify_by_text(sx0, sx1, texts):
    """Classify a section by Hebrew/English text found within its X range."""
    section_texts = [t['text'] for t in texts if sx0 <= t['x'] <= sx1]
    combined = ' '.join(section_texts).lower()

    if any(kw in combined for kw in ['סכימת מים', 'sprinkler', 'ספרינקלר', 'מים', 'water']):
        return {'type': 'water_schematic', 'name_he': 'סכימת מים', 'priority': 2, 'checks': ['sprinkler_system', 'water_supply']}
    if any(kw in combined for kw in ['חזית', 'elevation', 'חזיתות']):
        return {'type': 'elevations', 'name_he': 'חזיתות הבניין', 'priority': 3, 'checks': ['building_height', 'external_escape']}
    if any(kw in combined for kw in ['חתך', 'section', 'חתכים']):
        return {'type': 'sections', 'name_he': 'חתכים', 'priority': 3, 'checks': ['headroom', 'floor_height', 'stairwell']}
    if any(kw in combined for kw in ['קומת קרקע', 'קומת מרתף', 'תכנית קומה', 'floor plan', 'קומה']):
        return {'type': 'floor_plans', 'name_he': 'תכניות קומות', 'priority': 1, 'checks': ['escape_routes', 'travel_distance', 'exits', 'stairs', 'fire_doors']}
    if any(kw in combined for kw in ['תוכנית מצב', 'מגרש', 'site', 'אתר']):
        return {'type': 'site_plan', 'name_he': 'תוכנית מצב / מגרש', 'priority': 3, 'checks': ['fire_truck_access']}
    if any(kw in combined for kw in ['שמורות', 'הערות', 'לוחות', 'בטיחות אש', 'legend', 'notes', 'טבלה']):
        return {'type': 'fire_safety_notes', 'name_he': 'רישום שמורות + הערות', 'priority': 1, 'checks': ['all']}
    return {'type': 'unknown', 'name_he': 'גיליון תכנית', 'priority': 4, 'checks': []}

def auto_detect_zones(pts_x, xmin, xmax, ymin, ymax, text_entities):
    """Auto-detect zones via X-coordinate gap analysis."""
    width = xmax - xmin
    filtered = pts_x[(pts_x >= xmin) & (pts_x <= xmax)]
    hist, edges = np.histogram(filtered, bins=300)
    threshold = max(hist) * 0.01
    gap_indices = np.where(hist < threshold)[0]

    sections = []
    sec_start = xmin
    min_w = width * 0.03

    for idx in gap_indices:
        gap_x = float((edges[idx] + edges[idx + 1]) / 2)
        if gap_x - sec_start > min_w:
            sections.append((sec_start, gap_x))
            sec_start = gap_x
    if xmax - sec_start > min_w:
        sections.append((sec_start, xmax))

    zones = []
    for i, (sx0, sx1) in enumerate(sections):
        cls = classify_by_text(sx0, sx1, text_entities)
        zones.append({
            'id': f'auto_zone_{i}',
            'label_he': cls['name_he'],
            'x_min': sx0,
            'x_max': sx1,
            'priority': cls['priority'],
            'type': cls['type'],
            'checks': cls.get('checks', []),
        })

    return zones

def render_zones(dxf_path, output_dir):
    """Main rendering pipeline: collect geometry once, render each zone separately."""
    import ezdxf
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from matplotlib.collections import LineCollection
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = None

    start = time.time()
    os.makedirs(output_dir, exist_ok=True)

    # ---- Load DXF ----
    log(f"Loading {os.path.basename(dxf_path)}...")
    doc = ezdxf.readfile(dxf_path)
    msp = doc.modelspace()
    load_time = time.time() - start
    log(f"Loaded in {load_time:.1f}s")

    # ---- Collect ALL line segments in one pass ----
    log("Collecting geometry as segments...")
    t0 = time.time()
    segments = []  # list of [(x0,y0), (x1,y1)] pairs
    text_entities = []
    counts = {}

    for e in msp:
        try:
            t = e.dxftype()
            counts[t] = counts.get(t, 0) + 1

            if t == 'LINE':
                s, end = e.dxf.start, e.dxf.end
                segments.append([(s.x, s.y), (end.x, end.y)])

            elif t == 'LWPOLYLINE':
                pts = list(e.get_points(format='xy'))
                if len(pts) >= 2:
                    for j in range(len(pts) - 1):
                        segments.append([pts[j], pts[j+1]])
                    if e.closed and len(pts) > 2:
                        segments.append([pts[-1], pts[0]])

            elif t == 'POLYLINE':
                pts = [(v.dxf.location.x, v.dxf.location.y) for v in e.vertices if v.dxf.location is not None]
                if len(pts) >= 2:
                    for j in range(len(pts) - 1):
                        segments.append([pts[j], pts[j+1]])
                    if e.is_closed and len(pts) > 2:
                        segments.append([pts[-1], pts[0]])

            elif t == 'CIRCLE':
                c = e.dxf.center
                r = e.dxf.radius
                angles = np.linspace(0, 2*np.pi, 36)
                cx = c.x + r * np.cos(angles)
                cy = c.y + r * np.sin(angles)
                for j in range(len(angles) - 1):
                    segments.append([(cx[j], cy[j]), (cx[j+1], cy[j+1])])

            elif t == 'ARC':
                c = e.dxf.center
                r = e.dxf.radius
                sa = np.radians(e.dxf.start_angle)
                ea = np.radians(e.dxf.end_angle)
                if ea < sa:
                    ea += 2 * np.pi
                angles = np.linspace(sa, ea, max(12, int((ea - sa) / 0.15)))
                cx = c.x + r * np.cos(angles)
                cy = c.y + r * np.sin(angles)
                for j in range(len(angles) - 1):
                    segments.append([(cx[j], cy[j]), (cx[j+1], cy[j+1])])

            elif t in ('TEXT', 'MTEXT'):
                try:
                    txt = ''
                    if t == 'TEXT':
                        txt = e.dxf.text or ''
                        ix = e.dxf.insert.x
                        iy = e.dxf.insert.y
                    else:
                        txt = e.text or ''
                        ix = e.dxf.insert.x
                        iy = e.dxf.insert.y
                    if txt.strip():
                        text_entities.append({'text': txt.strip(), 'x': ix, 'y': iy})
                except:
                    pass

            elif t == 'INSERT':
                # Explode blocks into line segments
                try:
                    for ve in e.virtual_entities():
                        vt = ve.dxftype()
                        if vt == 'LINE':
                            s, end = ve.dxf.start, ve.dxf.end
                            segments.append([(s.x, s.y), (end.x, end.y)])
                        elif vt == 'LWPOLYLINE':
                            vpts = list(ve.get_points(format='xy'))
                            if len(vpts) >= 2:
                                for j in range(len(vpts) - 1):
                                    segments.append([vpts[j], vpts[j+1]])
                                if ve.closed and len(vpts) > 2:
                                    segments.append([vpts[-1], vpts[0]])
                except:
                    pass
        except:
            pass

    total_entities = sum(counts.values())
    collect_time = time.time() - t0
    log(f"Collected {len(segments)} segments, {len(text_entities)} text entities in {collect_time:.1f}s")

    if len(segments) < 10:
        print(json.dumps({'success': False, 'error': 'No geometry found'}))
        return

    # ---- Convert to numpy for fast bounds ----
    seg_arr = np.array(segments, dtype=np.float64)  # shape: (N, 2, 2)
    all_x = seg_arr[:, :, 0].flatten()
    all_y = seg_arr[:, :, 1].flatten()

    xmin, xmax = float(np.percentile(all_x, 0.5)), float(np.percentile(all_x, 99.5))
    ymin, ymax = float(np.percentile(all_y, 0.5)), float(np.percentile(all_y, 99.5))
    pad = max(xmax - xmin, ymax - ymin) * 0.01
    xmin -= pad; xmax += pad; ymin -= pad; ymax += pad
    width = xmax - xmin
    height = ymax - ymin
    aspect = width / max(height, 1)

    log(f"Bounds: X[{xmin:.1f}, {xmax:.1f}] Y[{ymin:.1f}, {ymax:.1f}] Aspect: {aspect:.1f}:1")

    # ---- Determine zones ----
    zones = []
    layout_source = 'auto'

    if aspect > 3:
        # Wide multi-sheet layout — try known layout first
        known = match_known_layout(xmin, xmax)
        if known:
            zones = known['zones']
            layout_source = 'known_layout'
            log(f"Using known layout with {len(zones)} zones")
        else:
            # Auto-detect via gap analysis
            zones = auto_detect_zones(all_x, xmin, xmax, ymin, ymax, text_entities)
            layout_source = 'auto_gap_detection'
            log(f"Auto-detected {len(zones)} zones")
    else:
        # Normal aspect — render 3x3 grid
        layout_source = 'grid_3x3'
        zone_labels = [
            'שמאל-עליון', 'מרכז-עליון', 'ימין-עליון',
            'שמאל-אמצע', 'מרכז', 'ימין-אמצע',
            'שמאל-תחתון', 'מרכז-תחתון', 'ימין-תחתון'
        ]
        for row in range(3):
            for col in range(3):
                zw = width / 2.7
                zh = height / 2.7
                zx0 = xmin + col * (width - zw) / 2
                zy0 = ymin + row * (height - zh) / 2
                idx = row * 3 + col
                zones.append({
                    'id': f'grid_{idx}',
                    'label_he': zone_labels[idx],
                    'x_min': zx0,
                    'x_max': zx0 + zw,
                    'y_min': zy0,
                    'y_max': zy0 + zh,
                    'priority': 2,
                    'type': 'grid_zone',
                    'checks': [],
                })

    # ---- Render overview ----
    log("Rendering overview with LineCollection...")
    t0 = time.time()
    fig_h = 12
    fig_w = min(fig_h * aspect, 120)

    fig, ax = plt.subplots(1, 1, figsize=(max(fig_w, 6), fig_h))
    ax.set_facecolor('white')
    ax.set_aspect('equal')
    ax.axis('off')
    ax.set_xlim(xmin, xmax)
    ax.set_ylim(ymin, ymax)

    lc = LineCollection(segments, colors='black', linewidths=0.15)
    ax.add_collection(lc)

    overview_path = os.path.join(output_dir, 'overview.png')
    fig.savefig(overview_path, dpi=300, bbox_inches='tight', facecolor='white', pad_inches=0.2)
    plt.close(fig)

    overview_path = compress_for_claude(overview_path)

    render_time = time.time() - t0
    log(f"Overview: {os.path.getsize(overview_path)//1024}KB in {render_time:.1f}s")

    # ---- Render each zone ----
    zone_results = []

    for zone_def in zones:
        t_zone = time.time()
        zx0 = zone_def['x_min']
        zx1 = zone_def['x_max']
        zy0 = zone_def.get('y_min', ymin)
        zy1 = zone_def.get('y_max', ymax)

        # Filter segments that intersect this zone's bounding box
        # A segment intersects if both endpoints aren't entirely outside
        mask_x = ~((seg_arr[:, 0, 0] > zx1) & (seg_arr[:, 1, 0] > zx1)) & \
                 ~((seg_arr[:, 0, 0] < zx0) & (seg_arr[:, 1, 0] < zx0))
        mask_y = ~((seg_arr[:, 0, 1] > zy1) & (seg_arr[:, 1, 1] > zy1)) & \
                 ~((seg_arr[:, 0, 1] < zy0) & (seg_arr[:, 1, 1] < zy0))
        zone_mask = mask_x & mask_y
        zone_segs = seg_arr[zone_mask]

        zone_id = zone_def['id']
        zpath = os.path.join(output_dir, f'{zone_id}.png')

        if len(zone_segs) < 5:
            log(f"  Skipping {zone_id} — only {len(zone_segs)} segments")
            continue

        # Calculate zone aspect ratio for figure size
        zw = zx1 - zx0
        zh = zy1 - zy0
        za = zw / max(zh, 1)
        sf_h = 16
        sf_w = max(min(sf_h * za, 50), 5)

        fig, ax = plt.subplots(1, 1, figsize=(sf_w, sf_h))
        ax.set_facecolor('white')
        ax.set_aspect('equal')
        ax.axis('off')
        ax.set_xlim(zx0, zx1)
        ax.set_ylim(zy0, zy1)

        lc = LineCollection(zone_segs.tolist(), colors='black', linewidths=0.3)
        ax.add_collection(lc)

        fig.savefig(zpath, dpi=300, bbox_inches='tight', facecolor='white', pad_inches=0.1)
        plt.close(fig)

        zpath = compress_for_claude(zpath)

        zimg = Image.open(zpath)
        zw_px, zh_px = zimg.size
        size_kb = os.path.getsize(zpath) // 1024

        # ---- Extract spatial metrics for this zone ----
        metrics = extract_zone_metrics(msp, text_entities, zone_segs, zx0, zx1, zy0, zy1)

        zone_time = time.time() - t_zone

        zone_results.append({
            'zone_id': zone_id,
            'label_he': zone_def['label_he'],
            'image_path': zpath,
            'bounds': {'x_min': zx0, 'x_max': zx1, 'y_min': zy0, 'y_max': zy1},
            'size_kb': size_kb,
            'dimensions': [zw_px, zh_px],
            'segment_count': int(zone_mask.sum()),
            'priority': zone_def.get('priority', 2),
            'type': zone_def.get('type', 'unknown'),
            'checks': zone_def.get('checks', []),
            'render_time': round(zone_time, 2),
            'metrics': metrics
        })

        blank_marker = ' — LIKELY BLANK' if size_kb < 50 else ''
        log(f"  {zone_id} ({zone_def['label_he']}): {size_kb}KB, {int(zone_mask.sum())} segs, {zone_time:.1f}s{blank_marker}")

    # ---- Aggregate global metrics across all zones ----
    global_metrics = {
        'building_width_m': round((xmax - xmin) * DXF_UNIT_TO_METERS, 1),
        'building_depth_m': round((ymax - ymin) * DXF_UNIT_TO_METERS, 1),
        'total_room_area_sqm': 0,
        'total_rooms': 0,
        'objects_total': {},
        'max_travel_to_exit_m': 0,
        'avg_sprinkler_spacing_m': 0,
        'avg_detector_spacing_m': 0,
    }
    all_spr_spacings = []
    all_det_spacings = []
    for zr in zone_results:
        m = zr.get('metrics', {})
        global_metrics['total_room_area_sqm'] += m.get('total_area_sqm', 0)
        global_metrics['total_rooms'] += m.get('room_count', 0)
        for obj_type, obj_data in m.get('objects', {}).items():
            if obj_type not in global_metrics['objects_total']:
                global_metrics['objects_total'][obj_type] = 0
            global_metrics['objects_total'][obj_type] += obj_data.get('count', 0)
        dists = m.get('distances', {})
        if dists.get('max_travel_to_exit_m', 0) > global_metrics['max_travel_to_exit_m']:
            global_metrics['max_travel_to_exit_m'] = dists['max_travel_to_exit_m']
        if dists.get('avg_sprinkler_spacing_m', 0) > 0:
            all_spr_spacings.append(dists['avg_sprinkler_spacing_m'])
        if dists.get('avg_detector_spacing_m', 0) > 0:
            all_det_spacings.append(dists['avg_detector_spacing_m'])

    global_metrics['total_room_area_sqm'] = round(global_metrics['total_room_area_sqm'], 1)
    if all_spr_spacings:
        global_metrics['avg_sprinkler_spacing_m'] = round(sum(all_spr_spacings) / len(all_spr_spacings), 1)
    if all_det_spacings:
        global_metrics['avg_detector_spacing_m'] = round(sum(all_det_spacings) / len(all_det_spacings), 1)

    log(f"Global metrics: {global_metrics['total_rooms']} rooms, "
        f"{global_metrics['total_room_area_sqm']}m² total, "
        f"objects: {global_metrics['objects_total']}")

    total_time = time.time() - start
    log(f"Done in {total_time:.1f}s — {len(zone_results)} zones rendered")

    result = {
        'success': True,
        'version': 'render_dxf_zones v2.0',
        'layout_source': layout_source,
        'total_entities': total_entities,
        'entity_counts': counts,
        'total_segments': len(segments),
        'bounds': {'x_min': xmin, 'x_max': xmax, 'y_min': ymin, 'y_max': ymax},
        'aspect_ratio': round(aspect, 1),
        'overview_image': overview_path,
        'zones': zone_results,
        'total_zones': len(zone_results),
        'global_metrics': global_metrics,
        'dxf_unit_to_meters': DXF_UNIT_TO_METERS,
        'timing': {
            'load': round(load_time, 1),
            'collect': round(collect_time, 1),
            'overview_render': round(render_time, 1),
            'total': round(total_time, 1)
        }
    }
    print(json.dumps(result))

if __name__ == '__main__':
    if len(sys.argv) < 3:
        print(json.dumps({'success': False, 'error': 'Usage: render_dxf_zones.py <dxf_path> <output_dir>'}))
        sys.exit(1)
    render_zones(sys.argv[1], sys.argv[2])
