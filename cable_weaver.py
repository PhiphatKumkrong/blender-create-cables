bl_info = {
    "name": "Cable Weaver",
    "author": "Private",
    "version": (1, 1, 0),
    "blender": (4, 1, 0),
    "location": "3D Viewport > Add > Cable Weaver (Shift+Alt+C)  |  Sidebar (N) > Cables",
    "description": "Create cables by clicking or drawing on surfaces, from edges, between faces or objects; "
                   "connectors, hooks, cloth simulation and rope",
    "category": "Add Curve",
}

import math
import random
from collections import defaultdict

import bpy
import blf
import bmesh
import gpu
from bpy.props import BoolProperty, EnumProperty, FloatProperty, IntProperty, PointerProperty, StringProperty
from bpy_extras import view3d_utils
from gpu_extras.batch import batch_for_shader
from mathutils import Matrix, Vector
from mathutils.geometry import interpolate_bezier

CABLE_TAG = "cable_weaver"
PART_TAG = "cable_weaver_part"
HOOK_TAG = "cable_weaver_hook"
SIM_TAG = "cable_weaver_sim"

NAV_EVENTS = {
    'MIDDLEMOUSE', 'WHEELUPMOUSE', 'WHEELDOWNMOUSE', 'TRACKPADPAN', 'TRACKPADZOOM',
    'MOUSEROTATE', 'NDOF_MOTION',
    'NUMPAD_0', 'NUMPAD_1', 'NUMPAD_2', 'NUMPAD_3', 'NUMPAD_4', 'NUMPAD_5',
    'NUMPAD_6', 'NUMPAD_7', 'NUMPAD_8', 'NUMPAD_9', 'NUMPAD_PERIOD',
    'NUMPAD_PLUS', 'NUMPAD_MINUS',
}


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

class CW_Settings(bpy.types.PropertyGroup):
    width: FloatProperty(name="Width", default=0.02, min=0.0001, precision=4, unit='LENGTH')
    tension: FloatProperty(
        name="Tension", default=0.5, min=0.0, soft_max=2.0,
        description="How far the cable leaves the surface along the normal before bending",
    )
    resolution: IntProperty(name="Bevel Resolution", default=4, min=0, max=32)
    sag: FloatProperty(
        name="Sag", default=0.25, min=0.0, soft_max=2.0,
        description="How far hanging cables droop, relative to their length",
    )


def _settings(context):
    return context.scene.cable_weaver


def _twist_modes():
    return [i.identifier for i in bpy.types.Curve.bl_rna.properties["twist_mode"].enum_items]


def _selected_cables(context):
    return [o for o in context.selected_objects if o.type == 'CURVE' and not o.get(PART_TAG)]


# ---------------------------------------------------------------------------
# Geometry helpers
# ---------------------------------------------------------------------------

def sample_spline(spline, mw, res=12):
    """World-space points along a spline."""
    pts = []
    if spline.type == 'BEZIER':
        bps = spline.bezier_points
        n = len(bps)
        segs = n if spline.use_cyclic_u else n - 1
        for i in range(segs):
            a, b = bps[i], bps[(i + 1) % n]
            pts.extend(interpolate_bezier(a.co, a.handle_right, b.handle_left, b.co, res + 1)[:-1])
        pts.append((bps[0] if spline.use_cyclic_u else bps[-1]).co.copy())
    else:
        pts = [p.co.xyz for p in spline.points]
    return [mw @ Vector(p) for p in pts]


def resample(points, count):
    """`count` points evenly spaced by arc length."""
    if len(points) < 2 or count < 2:
        return list(points)
    lengths = [0.0]
    for a, b in zip(points, points[1:]):
        lengths.append(lengths[-1] + (b - a).length)
    total = lengths[-1]
    if total <= 0:
        return [points[0].copy() for _ in range(count)]
    out, j = [], 0
    for k in range(count):
        target = total * k / (count - 1)
        while j < len(lengths) - 2 and lengths[j + 1] < target:
            j += 1
        seg = lengths[j + 1] - lengths[j]
        f = 0.0 if seg <= 0 else (target - lengths[j]) / seg
        out.append(points[j].lerp(points[j + 1], min(max(f, 0.0), 1.0)))
    return out


def simplify(points, eps):
    """Ramer-Douglas-Peucker in 3D."""
    if len(points) < 3:
        return list(points)
    keep = [False] * len(points)
    keep[0] = keep[-1] = True
    stack = [(0, len(points) - 1)]
    while stack:
        i0, i1 = stack.pop()
        a, b = points[i0], points[i1]
        ab = b - a
        L = ab.length
        best, idx = 0.0, None
        for i in range(i0 + 1, i1):
            p = points[i]
            d = (p - a).length if L == 0 else ab.cross(p - a).length / L
            if d > best:
                best, idx = d, i
        if idx is not None and best > eps:
            keep[idx] = True
            stack.append((i0, idx))
            stack.append((idx, i1))
    return [p for p, k in zip(points, keep) if k]


def transport_frames(points):
    """Tangent, normal, binormal per point using parallel transport (no flipping)."""
    n = len(points)
    tangents = []
    for i in range(n):
        t = points[min(i + 1, n - 1)] - points[max(i - 1, 0)]
        if t.length == 0:
            t = tangents[-1].copy() if tangents else Vector((1, 0, 0))
        tangents.append(t.normalized())
    up = Vector((0, 0, 1)) if abs(tangents[0].z) < 0.9 else Vector((1, 0, 0))
    nrm = tangents[0].cross(up).normalized()
    normals = [nrm]
    for i in range(1, n):
        nrm = (tangents[i - 1].rotation_difference(tangents[i]) @ nrm).normalized()
        normals.append(nrm)
    binormals = [t.cross(nm) for t, nm in zip(tangents, normals)]
    return tangents, normals, binormals


# ---------------------------------------------------------------------------
# Cable building
# ---------------------------------------------------------------------------

def new_cable_object(context, collection=None, name="Cable"):
    cu = bpy.data.curves.new(name, 'CURVE')
    cu.dimensions = '3D'
    cu.resolution_u = 24
    cu.use_fill_caps = True
    obj = bpy.data.objects.new(name, cu)
    obj[CABLE_TAG] = True
    (collection or context.collection).objects.link(obj)
    return obj


def remove_cable_object(obj):
    cu = obj.data
    bpy.data.objects.remove(obj, do_unlink=True)
    if cu and cu.users == 0:
        bpy.data.curves.remove(cu)


def apply_profile(cu, width, resolution, profile_src=None, twist=None):
    """Round bevel of `width`, or copy the bevel/material setup of another cable."""
    if profile_src is not None:
        cu.bevel_mode = profile_src.bevel_mode
        cu.bevel_object = profile_src.bevel_object
        cu.bevel_resolution = profile_src.bevel_resolution
        cu.extrude = profile_src.extrude
        cu.use_fill_caps = profile_src.use_fill_caps
        cu.materials.clear()
        for m in profile_src.materials:
            cu.materials.append(m)
    else:
        cu.bevel_mode = 'ROUND'
        cu.bevel_object = None
        cu.bevel_resolution = resolution
    cu.bevel_depth = width
    if twist:
        cu.twist_mode = twist


def add_surface_spline(cu, points, normals, tension, radius=1.0, gravity=0.0):
    """End points leave the surface along their normals; middle points are smooth."""
    points, normals = list(points), list(normals)
    if gravity > 0 and len(points) == 2:
        a, b = points
        points.insert(1, (a + b) / 2 - Vector((0, 0, (b - a).length * gravity)))
        normals.insert(1, None)
    sp = cu.splines.new('BEZIER')
    sp.bezier_points.add(len(points) - 1)
    last = len(points) - 1
    bps = sp.bezier_points
    for i, bp in enumerate(bps):
        kind = 'FREE' if i in (0, last) else 'AUTO'
        bp.handle_left_type = kind
        bp.handle_right_type = kind
        bp.radius = radius
    for bp, p in zip(bps, points):
        bp.co = p
    for i in (0, last):
        p = points[i]
        seg = (points[1] - points[0]).length if i == 0 else (points[last] - points[last - 1]).length
        nm = normals[i]
        nm = nm.normalized() if nm is not None and nm.length > 0 else Vector((0, 0, 1))
        h = nm * max(seg * tension, 1e-4)
        if i == 0:
            bps[i].handle_right = p + h
            bps[i].handle_left = p - h
        else:
            bps[i].handle_left = p + h
            bps[i].handle_right = p - h
    return sp


def set_surface_points(cu, points, normals, tension):
    cu.splines.clear()
    add_surface_spline(cu, points, normals, tension)


def add_smooth_spline(cu, points, radius=1.0):
    sp = cu.splines.new('BEZIER')
    sp.bezier_points.add(len(points) - 1)
    for bp, p in zip(sp.bezier_points, points):
        bp.handle_left_type = 'AUTO'
        bp.handle_right_type = 'AUTO'
        bp.co = p
        bp.radius = radius
    return sp


def set_hanging_points(cu, a, b, sag):
    cu.splines.clear()
    mid = (a + b) / 2 - Vector((0, 0, (b - a).length * sag))
    add_smooth_spline(cu, [a, mid, b])


def pick_surface(context, region, rv3d, coord, ignore, fallback_depth):
    """Ray cast from the mouse; returns (location, normal). Skips objects named in `ignore`."""
    origin = view3d_utils.region_2d_to_origin_3d(region, rv3d, coord)
    direction = view3d_utils.region_2d_to_vector_3d(region, rv3d, coord)
    depsgraph = context.evaluated_depsgraph_get()
    for _ in range(32):
        hit, loc, nor, _idx, obj, _mat = context.scene.ray_cast(depsgraph, origin, direction)
        if not hit:
            break
        if obj.original.name in ignore:
            origin = loc + direction * 1e-4
            continue
        return loc, nor, True
    loc = view3d_utils.region_2d_to_location_3d(region, rv3d, coord, fallback_depth)
    return loc, Vector((0, 0, 1)), False


# ---------------------------------------------------------------------------
# Modal drawing (shared HUD)
# ---------------------------------------------------------------------------

def _draw_hud(op):
    ctx = bpy.context
    if ctx.area != op.area or ctx.region != op.region:
        return
    rows = op.hud_rows()
    scale = ctx.preferences.system.ui_scale
    font = 0
    blf.size(font, 13 * scale)
    lh = 20 * scale
    pad = 10 * scale
    label_w = max(blf.dimensions(font, r[0])[0] for r in rows)
    value_w = max(blf.dimensions(font, r[1])[0] for r in rows)
    w = label_w + value_w + pad * 3
    h = lh * len(rows) + pad
    x0, y0 = 20 * scale, 20 * scale

    shader = gpu.shader.from_builtin('UNIFORM_COLOR')
    verts = [(x0, y0), (x0 + w, y0), (x0 + w, y0 + h), (x0, y0 + h)]
    batch = batch_for_shader(shader, 'TRIS', {"pos": verts}, indices=[(0, 1, 2), (0, 2, 3)])
    gpu.state.blend_set('ALPHA')
    shader.bind()
    shader.uniform_float("color", (0.05, 0.05, 0.05, 0.75))
    batch.draw(shader)
    gpu.state.blend_set('NONE')

    y = y0 + h - lh
    for label, value, state in rows:
        blf.color(font, 0.9, 0.9, 0.9, 1.0)
        blf.position(font, x0 + pad, y, 0)
        blf.draw(font, label)
        if value:
            if state == 'adjust':
                blf.color(font, 1.0, 0.8, 0.2, 1.0)
            elif state is True:
                blf.color(font, 0.45, 0.9, 0.45, 1.0)
            else:
                blf.color(font, 0.6, 0.6, 0.6, 1.0)
            blf.position(font, x0 + pad * 2 + label_w, y, 0)
            blf.draw(font, value)
        y -= lh


def _draw_points(op):
    ctx = bpy.context
    if ctx.area != op.area or not op.points:
        return
    try:
        shader = gpu.shader.from_builtin('POINT_UNIFORM_COLOR')
    except (ValueError, TypeError):
        shader = gpu.shader.from_builtin('UNIFORM_COLOR')
    batch = batch_for_shader(shader, 'POINTS', {"pos": [tuple(p) for p in op.points]})
    gpu.state.point_size_set(9 if len(op.points) < 50 else 5)
    gpu.state.depth_test_set('NONE')
    shader.bind()
    shader.uniform_float("color", (1.0, 0.6, 0.1, 1.0))
    batch.draw(shader)
    gpu.state.point_size_set(1)


class _CableModal:
    """Shared setup for the interactive tools."""

    def _setup(self, context, event):
        self.area = context.area
        self.region = next((r for r in self.area.regions if r.type == 'WINDOW'), None)
        self.rv3d = self.area.spaces.active.region_3d
        if self.region is None:
            return False
        self.collection = context.collection
        self.done = []
        self.adjust = None
        self.adjust_start = 0.0
        self.last_x = event.mouse_x
        args = (self,)
        self._h_hud = bpy.types.SpaceView3D.draw_handler_add(_draw_hud, args, 'WINDOW', 'POST_PIXEL')
        self._h_pts = bpy.types.SpaceView3D.draw_handler_add(_draw_points, args, 'WINDOW', 'POST_VIEW')
        context.window_manager.modal_handler_add(self)
        self.area.tag_redraw()
        return True

    def _teardown(self, context):
        bpy.types.SpaceView3D.draw_handler_remove(self._h_hud, 'WINDOW')
        bpy.types.SpaceView3D.draw_handler_remove(self._h_pts, 'WINDOW')
        self.area.tag_redraw()

    def _region_coord(self, event):
        x = event.mouse_x - self.region.x
        y = event.mouse_y - self.region.y
        if 0 <= x < self.region.width and 0 <= y < self.region.height:
            return (x, y)
        return None

    def _select_done(self, context):
        for o in context.selected_objects:
            o.select_set(False)
        for o in self.done:
            o.select_set(True)
        if self.done:
            context.view_layer.objects.active = self.done[-1]


# ---------------------------------------------------------------------------
# Create Cable: click on surfaces
# ---------------------------------------------------------------------------

class CW_OT_create_cable(_CableModal, bpy.types.Operator):
    bl_idname = "cable_weaver.create"
    bl_label = "Create Cable"
    bl_description = "Click on surfaces to lay down a cable; adjust it live with hotkeys"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.area is not None and context.area.type == 'VIEW_3D' and context.mode == 'OBJECT'

    def invoke(self, context, event):
        s = _settings(context)
        self.width = s.width
        self.tension = s.tension
        self.resolution = s.resolution
        self.twist_modes = _twist_modes()
        self.twist = 'Z_UP' if 'Z_UP' in self.twist_modes else self.twist_modes[0]

        src = context.active_object
        self.profile_src = src.data if src is not None and src.type == 'CURVE' else None
        self.use_profile = False
        if self.profile_src is not None:
            self.use_profile = True
            if self.profile_src.bevel_depth > 0:
                self.width = self.profile_src.bevel_depth
            self.twist = self.profile_src.twist_mode

        self.points, self.normals = [], []
        self.cable = None
        if not self._setup(context, event):
            return {'CANCELLED'}
        return {'RUNNING_MODAL'}

    def hud_rows(self):
        n = len(self.points)
        profile_txt = ("Yes" if self.use_profile else "No") if self.profile_src else "No active cable"
        rows = [
            ("Create a cable.", "", None),
            ("Point 1:", "Set" if n >= 1 else "Click a surface", n >= 1),
            ("Point 2:", "Set" if n >= 2 else "Click a surface", n >= 2),
        ]
        if n > 2:
            rows.append(("Extra points:", str(n - 2), True))
        rows += [
            ("Width (S):", f"{self.width:.4f}", 'adjust' if self.adjust == 'WIDTH' else None),
            ("Tension (D):", f"{self.tension:.3f}", 'adjust' if self.adjust == 'TENSION' else None),
            ("Use Active as Bevel Object (A):", profile_txt, self.use_profile),
            ("Twist Method (H):", self.twist.replace("_", "-").title(), None),
            ("Create Another (Q)", "", None),
            ("Backspace undo point  |  Enter/RMB finish  |  Esc cancel", "", None),
        ]
        return rows

    def _finish(self, context):
        self._commit_current()
        self._teardown(context)
        s = _settings(context)
        s.width, s.tension = self.width, self.tension
        if not self.done:
            return {'CANCELLED'}
        self._select_done(context)
        self.report({'INFO'}, f"Created {len(self.done)} cable(s)")
        return {'FINISHED'}

    def _commit_current(self):
        if self.cable is not None:
            if len(self.points) >= 2:
                self.done.append(self.cable)
            else:
                remove_cable_object(self.cable)
        self.cable = None
        self.points, self.normals = [], []

    def _update_cable(self, context):
        if len(self.points) < 2:
            if self.cable is not None:
                remove_cable_object(self.cable)
                self.cable = None
            return
        if self.cable is None:
            self.cable = new_cable_object(context, self.collection)
        cu = self.cable.data
        set_surface_points(cu, self.points, self.normals, self.tension)
        apply_profile(cu, self.width, self.resolution,
                      self.profile_src if self.use_profile else None, self.twist)

    def _cancel_adjust(self, context):
        if self.adjust == 'WIDTH':
            self.width = self.adjust_start
        else:
            self.tension = self.adjust_start
        self.adjust = None
        self._update_cable(context)

    def modal(self, context, event):
        self.area.tag_redraw()

        if self.adjust and event.type == 'MOUSEMOVE':
            d = event.mouse_x - self.last_x
            self.last_x = event.mouse_x
            fine = 0.2 if event.shift else 1.0
            if self.adjust == 'WIDTH':
                self.width = max(0.0001, self.width * (1.0 + d * 0.01 * fine))
            else:
                self.tension = max(0.0, self.tension + d * 0.004 * fine)
            self._update_cable(context)
            return {'RUNNING_MODAL'}

        if event.type in NAV_EVENTS or event.type == 'MOUSEMOVE':
            return {'PASS_THROUGH'}
        if event.value != 'PRESS':
            return {'RUNNING_MODAL'}

        t = event.type
        if t in {'S', 'D'}:
            mode = 'WIDTH' if t == 'S' else 'TENSION'
            if self.adjust == mode:
                self.adjust = None
            else:
                self.adjust = mode
                self.adjust_start = self.width if mode == 'WIDTH' else self.tension
                self.last_x = event.mouse_x
            return {'RUNNING_MODAL'}

        if t == 'LEFTMOUSE':
            if self.adjust:
                self.adjust = None
                return {'RUNNING_MODAL'}
            coord = self._region_coord(event)
            if coord is None:
                return {'PASS_THROUGH'}
            ignore = {o.name for o in self.done}
            if self.cable is not None:
                ignore.add(self.cable.name)
            depth = self.points[-1] if self.points else context.scene.cursor.location
            loc, nor, _hit = pick_surface(context, self.region, self.rv3d, coord, ignore, depth)
            self.points.append(loc.copy())
            self.normals.append(nor.copy())
            self._update_cable(context)
            return {'RUNNING_MODAL'}

        if t == 'A':
            if self.profile_src is not None:
                self.use_profile = not self.use_profile
                self._update_cable(context)
            return {'RUNNING_MODAL'}

        if t == 'H':
            i = self.twist_modes.index(self.twist) if self.twist in self.twist_modes else -1
            self.twist = self.twist_modes[(i + 1) % len(self.twist_modes)]
            self._update_cable(context)
            return {'RUNNING_MODAL'}

        if t == 'Q':
            self._commit_current()
            return {'RUNNING_MODAL'}

        if t == 'BACK_SPACE' or (t == 'Z' and event.ctrl):
            if self.points:
                self.points.pop()
                self.normals.pop()
                self._update_cable(context)
            return {'RUNNING_MODAL'}

        if t in {'RET', 'NUMPAD_ENTER', 'SPACE'}:
            return self._finish(context)

        if t in {'RIGHTMOUSE', 'ESC'}:
            if self.adjust:
                self._cancel_adjust(context)
                return {'RUNNING_MODAL'}
            if t == 'ESC':
                if self.cable is not None:
                    remove_cable_object(self.cable)
                    self.cable = None
                self.points, self.normals = [], []
            return self._finish(context)

        return {'RUNNING_MODAL'}


# ---------------------------------------------------------------------------
# Draw Cable: freehand strokes on surfaces
# ---------------------------------------------------------------------------

class CW_OT_draw_cable(_CableModal, bpy.types.Operator):
    bl_idname = "cable_weaver.draw"
    bl_label = "Draw Cable"
    bl_description = "Hold the left mouse button and draw cables on surfaces"
    bl_options = {'REGISTER', 'UNDO'}

    spacing_px = 10

    @classmethod
    def poll(cls, context):
        return context.area is not None and context.area.type == 'VIEW_3D' and context.mode == 'OBJECT'

    def invoke(self, context, event):
        s = _settings(context)
        self.width = s.width
        self.resolution = s.resolution
        self.sit_on_surface = True
        self.smooth = 1.0
        self.points = []          # current stroke (world) - also drawn as dots
        self.last_px = None
        self.drawing = False
        if not self._setup(context, event):
            return {'CANCELLED'}
        return {'RUNNING_MODAL'}

    def hud_rows(self):
        return [
            ("Draw a cable (hold LMB).", "", None),
            ("Cables drawn:", str(len(self.done)), len(self.done) > 0),
            ("Width (S):", f"{self.width:.4f}", 'adjust' if self.adjust == 'WIDTH' else None),
            ("Smoothing (D):", f"{self.smooth:.2f}", 'adjust' if self.adjust == 'SMOOTH' else None),
            ("Sit on Surface (F):", "Yes" if self.sit_on_surface else "No", self.sit_on_surface),
            ("Backspace remove last  |  Enter/RMB/Esc finish", "", None),
        ]

    def _sample(self, context, coord):
        ignore = {o.name for o in self.done}
        depth = self.points[-1] if self.points else context.scene.cursor.location
        loc, nor, hit = pick_surface(context, self.region, self.rv3d, coord, ignore, depth)
        if hit and self.sit_on_surface:
            loc = loc + nor.normalized() * self.width
        self.points.append(loc.copy())
        self.last_px = coord

    def _build(self, context):
        pts = simplify(self.points, max(self.width * 0.75 * self.smooth, 1e-5))
        self.points = []
        if len(pts) < 2:
            return
        cab = new_cable_object(context, self.collection)
        add_smooth_spline(cab.data, pts)
        apply_profile(cab.data, self.width, self.resolution)
        self.done.append(cab)

    def _finish(self, context):
        if self.drawing:
            self._build(context)
        self._teardown(context)
        _settings(context).width = self.width
        if not self.done:
            return {'CANCELLED'}
        self._select_done(context)
        self.report({'INFO'}, f"Drew {len(self.done)} cable(s)")
        return {'FINISHED'}

    def modal(self, context, event):
        self.area.tag_redraw()

        if self.adjust and event.type == 'MOUSEMOVE':
            d = event.mouse_x - self.last_x
            self.last_x = event.mouse_x
            fine = 0.2 if event.shift else 1.0
            if self.adjust == 'WIDTH':
                self.width = max(0.0001, self.width * (1.0 + d * 0.01 * fine))
                if self.done:
                    self.done[-1].data.bevel_depth = self.width
            else:
                self.smooth = min(max(0.05, self.smooth + d * 0.01 * fine), 20.0)
            return {'RUNNING_MODAL'}

        if self.drawing:
            if event.type == 'MOUSEMOVE':
                coord = self._region_coord(event)
                if coord and (self.last_px is None or
                              math.dist(coord, self.last_px) >= self.spacing_px):
                    self._sample(context, coord)
                return {'RUNNING_MODAL'}
            if event.type == 'LEFTMOUSE' and event.value == 'RELEASE':
                self.drawing = False
                self._build(context)
                return {'RUNNING_MODAL'}

        if event.type in NAV_EVENTS or event.type == 'MOUSEMOVE':
            return {'PASS_THROUGH'}
        if event.value != 'PRESS':
            return {'RUNNING_MODAL'}

        t = event.type
        if t in {'S', 'D'}:
            mode = 'WIDTH' if t == 'S' else 'SMOOTH'
            if self.adjust == mode:
                self.adjust = None
            else:
                self.adjust = mode
                self.adjust_start = self.width if mode == 'WIDTH' else self.smooth
                self.last_x = event.mouse_x
            return {'RUNNING_MODAL'}

        if t == 'LEFTMOUSE':
            if self.adjust:
                self.adjust = None
                return {'RUNNING_MODAL'}
            coord = self._region_coord(event)
            if coord is None:
                return {'PASS_THROUGH'}
            self.drawing = True
            self.points = []
            self._sample(context, coord)
            return {'RUNNING_MODAL'}

        if t == 'F':
            self.sit_on_surface = not self.sit_on_surface
            return {'RUNNING_MODAL'}

        if t == 'BACK_SPACE' or (t == 'Z' and event.ctrl):
            if self.done:
                remove_cable_object(self.done.pop())
            return {'RUNNING_MODAL'}

        if t in {'RIGHTMOUSE', 'ESC'} and self.adjust:
            if self.adjust == 'WIDTH':
                self.width = self.adjust_start
                if self.done:
                    self.done[-1].data.bevel_depth = self.width
            else:
                self.smooth = self.adjust_start
            self.adjust = None
            return {'RUNNING_MODAL'}

        if t in {'RET', 'NUMPAD_ENTER', 'SPACE', 'RIGHTMOUSE', 'ESC'}:
            return self._finish(context)

        return {'RUNNING_MODAL'}


# ---------------------------------------------------------------------------
# Cables from edges
# ---------------------------------------------------------------------------

def _edge_chains(edges):
    adj = defaultdict(list)
    for e in edges:
        a, b = e.verts
        adj[a].append((b, e))
        adj[b].append((a, e))
    used, chains = set(), []
    starts = [v for v in adj if len(adj[v]) != 2] + list(adj)
    for s in starts:
        for n, e in adj[s]:
            if e in used:
                continue
            chain, nxt, edge = [s], n, e
            while True:
                used.add(edge)
                chain.append(nxt)
                if len(adj[nxt]) != 2:
                    break
                cand = [(m, f) for m, f in adj[nxt] if f not in used]
                if not cand:
                    break
                nxt, edge = cand[0]
            chains.append(chain)
    return chains


class CW_OT_from_edges(bpy.types.Operator):
    bl_idname = "cable_weaver.from_edges"
    bl_label = "Cables from Edges"
    bl_description = "Turn each chain of selected edges into a cable (Edit Mode)"
    bl_options = {'REGISTER', 'UNDO'}

    width: FloatProperty(name="Width", default=0.02, min=0.0001, precision=4, unit='LENGTH')
    tension: FloatProperty(name="Tension", default=0.3, min=0.0, soft_max=2.0)
    offset: FloatProperty(
        name="Surface Offset", default=0.0, soft_min=-0.1, soft_max=0.1, unit='LENGTH',
        description="Push the cable out along the vertex normals",
    )

    @classmethod
    def poll(cls, context):
        return context.mode == 'EDIT_MESH'

    def invoke(self, context, event):
        s = _settings(context)
        self.width, self.tension = s.width, s.tension
        return self.execute(context)

    def execute(self, context):
        obj = context.edit_object
        bm = bmesh.from_edit_mesh(obj.data)
        edges = [e for e in bm.edges if e.select]
        if not edges:
            self.report({'WARNING'}, "Select some edges first")
            return {'CANCELLED'}
        mw = obj.matrix_world
        nmat = mw.inverted_safe().transposed().to_3x3()
        res = _settings(context).resolution
        count = 0
        for chain in _edge_chains(edges):
            normals = [(nmat @ v.normal).normalized() for v in chain]
            pts = [mw @ v.co + n * self.offset for v, n in zip(chain, normals)]
            cab = new_cable_object(context)
            set_surface_points(cab.data, pts, normals, self.tension)
            apply_profile(cab.data, self.width, res)
            count += 1
        self.report({'INFO'}, f"Created {count} cable(s)")
        return {'FINISHED'}


# ---------------------------------------------------------------------------
# Mass cables between faces
# ---------------------------------------------------------------------------

def _face_samples(obj):
    mw = obj.matrix_world
    nmat = mw.inverted_safe().transposed().to_3x3()
    polys = [p for p in obj.data.polygons if p.select] or list(obj.data.polygons)
    return [(mw @ p.center, (nmat @ p.normal).normalized()) for p in polys]


class CW_OT_mass_faces(bpy.types.Operator):
    bl_idname = "cable_weaver.mass_faces"
    bl_label = "Mass Cables Between Faces"
    bl_description = ("Connect many cables from the active mesh's selected faces to the selected faces "
                      "of the other selected meshes (all faces if none are selected)")
    bl_options = {'REGISTER', 'UNDO'}

    count: IntProperty(name="Count", default=20, min=1, soft_max=500)
    pairing: EnumProperty(
        name="Pairing",
        items=[('NEAREST', "Nearest", "Connect each start face to the closest free target face (fewer crossings)"),
               ('RANDOM', "Random", "Random target faces")],
        default='NEAREST',
    )
    seed: IntProperty(name="Seed", default=0)
    width: FloatProperty(name="Width", default=0.02, min=0.0001, precision=4, unit='LENGTH')
    width_random: FloatProperty(name="Width Random", default=0.4, min=0.0, max=0.95, subtype='FACTOR')
    tension: FloatProperty(name="Tension", default=0.5, min=0.0, soft_max=2.0)
    tension_random: FloatProperty(name="Tension Random", default=0.5, min=0.0, max=1.0, subtype='FACTOR')
    gravity: FloatProperty(name="Gravity", default=0.15, min=0.0, soft_max=1.0,
                           description="Droop in the middle, relative to the cable length")
    separate: BoolProperty(name="Separate Objects", default=False,
                           description="One object per cable instead of one bundle object")

    @classmethod
    def poll(cls, context):
        a = context.active_object
        return (context.mode == 'OBJECT' and a is not None and a.type == 'MESH'
                and sum(1 for o in context.selected_objects if o.type == 'MESH') >= 2)

    def invoke(self, context, event):
        s = _settings(context)
        self.width, self.tension = s.width, s.tension
        return self.execute(context)

    def execute(self, context):
        src = context.active_object
        targets = [o for o in context.selected_objects if o.type == 'MESH' and o != src]
        A = _face_samples(src)
        B = [f for o in targets for f in _face_samples(o)]
        if not A or not B:
            self.report({'WARNING'}, "Both sides need faces")
            return {'CANCELLED'}
        rng = random.Random(self.seed)
        order = list(range(len(A)))
        rng.shuffle(order)
        free = set(range(len(B)))
        pairs = []
        for k in range(self.count):
            a = A[order[k % len(order)]]
            if not free:
                free = set(range(len(B)))
            if self.pairing == 'NEAREST':
                j = min(free, key=lambda i: (B[i][0] - a[0]).length_squared)
            else:
                j = rng.choice(tuple(free))
            free.discard(j)
            pairs.append((a, B[j]))

        res = _settings(context).resolution
        made = []
        bundle = None
        for (pa, na), (pb, nb) in pairs:
            radius = 1.0 - self.width_random * rng.random()
            tension = self.tension * (1.0 - self.tension_random * rng.random())
            if self.separate or bundle is None:
                cab = new_cable_object(context, name="CableBundle" if not self.separate else "Cable")
                apply_profile(cab.data, self.width, res)
                made.append(cab)
                if not self.separate:
                    bundle = cab
            target = bundle if bundle is not None else made[-1]
            add_surface_spline(target.data, [pa, pb], [na, nb], tension, radius, self.gravity)

        for o in context.selected_objects:
            o.select_set(False)
        for o in made:
            o.select_set(True)
        context.view_layer.objects.active = made[-1]
        self.report({'INFO'}, f"Created {len(pairs)} cable(s)")
        return {'FINISHED'}


# ---------------------------------------------------------------------------
# Hanging cables between objects
# ---------------------------------------------------------------------------

class CW_OT_between_objects(bpy.types.Operator):
    bl_idname = "cable_weaver.between_objects"
    bl_label = "Hanging Cables Between Objects"
    bl_description = "Hang cables between the origins of the selected objects"
    bl_options = {'REGISTER', 'UNDO'}

    mode: EnumProperty(
        name="Connect",
        items=[
            ('CHAIN', "Chain", "A to B to C ... (sorted by name)"),
            ('ACTIVE', "From Active", "Active object to every other selected object"),
        ],
        default='CHAIN',
    )
    width: FloatProperty(name="Width", default=0.02, min=0.0001, precision=4, unit='LENGTH')
    sag: FloatProperty(name="Sag", default=0.25, min=0.0, soft_max=2.0)

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and len(context.selected_objects) >= 2

    def invoke(self, context, event):
        s = _settings(context)
        self.width, self.sag = s.width, s.sag
        return self.execute(context)

    def execute(self, context):
        objs = [o for o in context.selected_objects if not o.get(CABLE_TAG)]
        if len(objs) < 2:
            self.report({'WARNING'}, "Select at least two (non-cable) objects")
            return {'CANCELLED'}
        if self.mode == 'ACTIVE' and context.active_object in objs:
            a = context.active_object
            pairs = [(a, o) for o in objs if o != a]
        else:
            objs.sort(key=lambda o: o.name)
            pairs = list(zip(objs, objs[1:]))
        res = _settings(context).resolution
        for a, b in pairs:
            cab = new_cable_object(context)
            set_hanging_points(cab.data, a.matrix_world.translation.copy(),
                               b.matrix_world.translation.copy(), self.sag)
            apply_profile(cab.data, self.width, res)
        self.report({'INFO'}, f"Created {len(pairs)} cable(s)")
        return {'FINISHED'}


# ---------------------------------------------------------------------------
# Connectors / end caps / segments
# ---------------------------------------------------------------------------

_FORWARD_AXES = [
    ('FORWARD_X', "X", ""), ('FORWARD_Y', "Y", ""), ('FORWARD_Z', "Z", ""),
    ('TRACK_NEGATIVE_X', "-X", ""), ('TRACK_NEGATIVE_Y', "-Y", ""), ('TRACK_NEGATIVE_Z', "-Z", ""),
]


class CW_OT_add_connectors(bpy.types.Operator):
    bl_idname = "cable_weaver.add_connectors"
    bl_label = "Add Connectors"
    bl_description = ("Put a mesh on cable ends and/or along the cable. Select the cables, then the "
                      "connector mesh last (active). Connectors follow the cable when you edit it")
    bl_options = {'REGISTER', 'UNDO'}

    connector: StringProperty(name="Connector Mesh")
    ends: BoolProperty(name="End Caps", default=True)
    segments: IntProperty(name="Segments Along Cable", default=0, min=0, soft_max=50)
    scale: FloatProperty(name="Scale", default=1.0, min=0.0001, soft_max=10.0)
    forward_axis: EnumProperty(name="Forward Axis", items=_FORWARD_AXES, default='FORWARD_Y',
                               description="Axis of the connector mesh that points along the cable")
    flip_end: BoolProperty(name="Flip End Cap", default=True,
                           description="Turn the cap at the far end around so it faces outwards")

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and _selected_cables(context)

    def invoke(self, context, event):
        a = context.active_object
        if a is not None and a.type == 'MESH':
            self.connector = a.name
        return self.execute(context)

    def draw(self, context):
        layout = self.layout
        layout.prop_search(self, "connector", bpy.data, "objects")
        for p in ("ends", "segments", "scale", "forward_axis", "flip_end"):
            layout.prop(self, p)

    def execute(self, context):
        a = context.active_object
        if not self.connector and a is not None and a.type == 'MESH':
            self.connector = a.name
        src = bpy.data.objects.get(self.connector)
        if src is None or src.type != 'MESH':
            self.report({'WARNING'}, "Pick a connector mesh (select it last, or choose it in the redo panel)")
            return {'CANCELLED'}
        forward_z = self.forward_axis.endswith('Z')
        count = 0
        for cab in _selected_cables(context):
            cab.data.use_path = True
            spots = []
            if self.ends:
                spots += [(0.0, False), (1.0, self.flip_end)]
            n = self.segments
            spots += [((i + 1) / (n + 1), False) for i in range(n)]
            coll = cab.users_collection[0] if cab.users_collection else context.collection
            for t, flip in spots:
                inst = bpy.data.objects.new(f"{cab.name}_{src.name}", src.data)
                inst[PART_TAG] = cab.name
                inst.scale = (self.scale,) * 3
                if flip:
                    inst.rotation_euler = (math.pi, 0, 0) if forward_z else (0, 0, math.pi)
                coll.objects.link(inst)
                c = inst.constraints.new('FOLLOW_PATH')
                c.target = cab
                c.use_curve_follow = True
                c.use_fixed_location = True
                c.offset_factor = t
                c.forward_axis = self.forward_axis
                c.up_axis = 'UP_Y' if forward_z else 'UP_Z'
                count += 1
        self.report({'INFO'}, f"Added {count} connector(s)")
        return {'FINISHED'}


# ---------------------------------------------------------------------------
# Hooks
# ---------------------------------------------------------------------------

class CW_OT_add_hooks(bpy.types.Operator):
    bl_idname = "cable_weaver.add_hooks"
    bl_label = "Add Hooks"
    bl_description = "Add an empty + Hook modifier to cable points, so you can move them like handles"
    bl_options = {'REGISTER', 'UNDO'}

    which: EnumProperty(name="Points", items=[('ENDS', "End Points", ""), ('ALL', "All Points", "")],
                        default='ENDS')
    size: FloatProperty(name="Empty Size", default=0.05, min=0.001, unit='LENGTH')

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and _selected_cables(context)

    def execute(self, context):
        count = 0
        for cab in _selected_cables(context):
            mw = cab.matrix_world
            coll = cab.users_collection[0] if cab.users_collection else context.collection
            base = 0
            for sp in cab.data.splines:
                if sp.type != 'BEZIER':
                    base += len(sp.points)
                    continue
                n = len(sp.bezier_points)
                ids = range(n) if self.which == 'ALL' else sorted({0, n - 1})
                for i in ids:
                    bp = sp.bezier_points[i]
                    world = mw @ bp.co
                    e = bpy.data.objects.new(f"{cab.name}_hook", None)
                    e.empty_display_type = 'SPHERE'
                    e.empty_display_size = self.size
                    e.location = world
                    e[HOOK_TAG] = cab.name
                    coll.objects.link(e)
                    mod = cab.modifiers.new(name=f"Hook {e.name}", type='HOOK')
                    mod.object = e
                    idx = (base + i) * 3
                    mod.vertex_indices_set([idx, idx + 1, idx + 2])
                    mod.center = bp.co
                    mod.matrix_inverse = (mw.inverted() @ Matrix.Translation(world)).inverted()
                    count += 1
                base += n
        self.report({'INFO'}, f"Added {count} hook(s)")
        return {'FINISHED'}


class CW_OT_remove_hooks(bpy.types.Operator):
    bl_idname = "cable_weaver.remove_hooks"
    bl_label = "Remove Hooks"
    bl_description = "Remove Cable Weaver hooks (modifiers and empties) from the selected cables"
    bl_options = {'REGISTER', 'UNDO'}

    apply: BoolProperty(name="Keep Current Shape", default=True,
                        description="Bake the hooked shape into the cable before removing the hooks")

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and _selected_cables(context)

    def execute(self, context):
        count = 0
        for cab in _selected_cables(context):
            hooks = [m for m in cab.modifiers if m.type == 'HOOK' and m.object is not None
                     and m.object.get(HOOK_TAG) == cab.name]
            if self.apply and hooks:
                with context.temp_override(object=cab, active_object=cab, selected_objects=[cab]):
                    for m in list(hooks):
                        bpy.ops.object.modifier_apply(modifier=m.name)
            else:
                for m in hooks:
                    cab.modifiers.remove(m)
            for e in [o for o in bpy.data.objects if o.get(HOOK_TAG) == cab.name]:
                bpy.data.objects.remove(e, do_unlink=True)
                count += 1
        self.report({'INFO'}, f"Removed {count} hook(s)")
        return {'FINISHED'}


# ---------------------------------------------------------------------------
# Physics: simulate with cloth, then bake back into the cable
# ---------------------------------------------------------------------------

class CW_OT_simulate(bpy.types.Operator):
    bl_idname = "cable_weaver.simulate"
    bl_label = "Simulate Cables"
    bl_description = ("Make a cloth simulation copy of each selected cable (ends pinned). Press Play, "
                      "stop on a frame you like, then use Apply Simulation")
    bl_options = {'REGISTER', 'UNDO'}

    segments: IntProperty(name="Segments", default=40, min=4, max=400)
    stiffness: FloatProperty(name="Stiffness", default=40.0, min=0.0, soft_max=200.0,
                             description="Resistance to stretching")
    mass: FloatProperty(name="Mass", default=0.3, min=0.001, soft_max=5.0)
    slack: FloatProperty(name="Slack", default=0.15, min=0.0, soft_max=1.0,
                         description="Extra droop given before simulating, so pinned cables have length to hang")
    pin_ends: BoolProperty(name="Pin Ends", default=True)
    add_collision: BoolProperty(
        name="Add Collision to Visible Meshes", default=False,
        description="Add a Collision modifier to every visible mesh so cables drape over them",
    )

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and _selected_cables(context)

    def execute(self, context):
        scene = context.scene
        cables = [c for c in _selected_cables(context) if c.data.splines]
        sims = []
        for cab in cables:
            pts = resample(sample_spline(cab.data.splines[0], cab.matrix_world, 16), self.segments + 1)
            if self.slack > 0:
                span = (pts[-1] - pts[0]).length
                last = len(pts) - 1
                for i in range(1, last):
                    s = i / last
                    pts[i] = pts[i] - Vector((0, 0, 4 * s * (1 - s) * span * self.slack))
            me =bpy.data.meshes.new(f"{cab.name}_sim")
            me.from_pydata([tuple(p) for p in pts], [(i, i + 1) for i in range(len(pts) - 1)], [])
            sim = bpy.data.objects.new(f"{cab.name}_sim", me)
            sim[SIM_TAG] = cab.name
            (cab.users_collection[0] if cab.users_collection else context.collection).objects.link(sim)
            vg = sim.vertex_groups.new(name="pin")
            if self.pin_ends:
                vg.add([0, len(pts) - 1], 1.0, 'REPLACE')
            cloth = sim.modifiers.new("Cloth", 'CLOTH')
            st = cloth.settings
            st.quality = 10
            st.mass = self.mass
            st.tension_stiffness = self.stiffness
            st.compression_stiffness = self.stiffness
            st.vertex_group_mass = "pin"
            cloth.collision_settings.use_collision = True
            cloth.point_cache.frame_start = scene.frame_start
            cloth.point_cache.frame_end = max(scene.frame_end, scene.frame_start + 120)
            sim.show_in_front = True
            cab.hide_set(True)
            sims.append(sim)

        if self.add_collision:
            sim_names = {s.name for s in sims}
            for o in context.visible_objects:
                if (o.type == 'MESH' and o.name not in sim_names
                        and not any(m.type == 'COLLISION' for m in o.modifiers)):
                    o.modifiers.new("Collision", 'COLLISION')

        for o in context.selected_objects:
            o.select_set(False)
        for s in sims:
            s.select_set(True)
        if sims:
            context.view_layer.objects.active = sims[-1]
        scene.frame_set(scene.frame_start)
        self.report({'INFO'}, f"{len(sims)} simulation(s) ready: press Play, then Apply Simulation")
        return {'FINISHED'}


class CW_OT_apply_simulation(bpy.types.Operator):
    bl_idname = "cable_weaver.apply_simulation"
    bl_label = "Apply Simulation"
    bl_description = ("Write the simulated shape at the current frame back into the cables and remove "
                      "the simulation copies (selected ones, or all if none are selected)")
    bl_options = {'REGISTER', 'UNDO'}

    points: IntProperty(name="Control Points", default=16, min=2, max=200,
                        description="How many bezier points the finished cable gets")

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and any(o.get(SIM_TAG) for o in context.scene.objects)

    def execute(self, context):
        sims = [o for o in context.selected_objects if o.get(SIM_TAG)]
        if not sims:
            sims = [o for o in context.scene.objects if o.get(SIM_TAG)]
        depsgraph = context.evaluated_depsgraph_get()
        done = []
        for sim in sims:
            cab = bpy.data.objects.get(sim[SIM_TAG])
            ev = sim.evaluated_get(depsgraph)
            m = ev.to_mesh()
            world = [sim.matrix_world @ v.co for v in m.vertices]
            ev.to_mesh_clear()
            if cab is not None and len(world) >= 2:
                inv = cab.matrix_world.inverted()
                pts = resample([inv @ p for p in world], self.points)
                cu = cab.data
                old = cu.splines[0] if cu.splines else None
                radius = old.bezier_points[0].radius if old is not None and old.type == 'BEZIER' else 1.0
                if old is not None:
                    cu.splines.remove(old)
                add_smooth_spline(cu, pts, radius)
                cab.hide_set(False)
                done.append(cab)
            me = sim.data
            bpy.data.objects.remove(sim, do_unlink=True)
            if me.users == 0:
                bpy.data.meshes.remove(me)
        for o in context.selected_objects:
            o.select_set(False)
        for c in done:
            c.select_set(True)
        if done:
            context.view_layer.objects.active = done[-1]
        self.report({'INFO'}, f"Applied {len(done)} simulation(s)")
        return {'FINISHED'}


# ---------------------------------------------------------------------------
# Rope: twisted strands around a cable
# ---------------------------------------------------------------------------

class CW_OT_rope(bpy.types.Operator):
    bl_idname = "cable_weaver.rope"
    bl_label = "Twist into Rope"
    bl_description = "Wrap twisted strands around each selected cable to make a rope"
    bl_options = {'REGISTER', 'UNDO'}

    strands: IntProperty(name="Strands", default=3, min=2, max=12)
    twists: FloatProperty(name="Twists per Meter", default=8.0, min=0.0, soft_max=100.0)
    radius: FloatProperty(name="Rope Radius", default=0.02, min=0.0001, precision=4, unit='LENGTH')
    strand_width: FloatProperty(name="Strand Width", default=0.012, min=0.0001, precision=4, unit='LENGTH')
    detail: IntProperty(name="Detail", default=24, min=4, max=128,
                        description="Samples per cable segment")
    hide_original: BoolProperty(name="Hide Original Cable", default=True)

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and _selected_cables(context)

    def invoke(self, context, event):
        a = context.active_object
        r = a.data.bevel_depth if a is not None and a.type == 'CURVE' and a.data.bevel_depth > 0 \
            else _settings(context).width
        self.radius = r
        self.strand_width = r * 0.6
        return self.execute(context)

    def execute(self, context):
        made = []
        for cab in _selected_cables(context):
            cu = bpy.data.curves.new(f"{cab.name}_rope", 'CURVE')
            cu.dimensions = '3D'
            cu.bevel_depth = self.strand_width
            cu.bevel_resolution = 3
            cu.use_fill_caps = True
            for m in cab.data.materials:
                cu.materials.append(m)
            for spline in cab.data.splines:
                pts = sample_spline(spline, cab.matrix_world, self.detail)
                if len(pts) < 2:
                    continue
                _t, normals, binormals = transport_frames(pts)
                dist = [0.0]
                for a, b in zip(pts, pts[1:]):
                    dist.append(dist[-1] + (b - a).length)
                off = self.radius - self.strand_width * 0.5
                for k in range(self.strands):
                    phase = 2 * math.pi * k / self.strands
                    sp = cu.splines.new('POLY')
                    sp.points.add(len(pts) - 1)
                    for p, q, nm, bn, d in zip(sp.points, pts, normals, binormals, dist):
                        ang = phase + 2 * math.pi * self.twists * d
                        pos = q + (nm * math.cos(ang) + bn * math.sin(ang)) * off
                        p.co = (pos.x, pos.y, pos.z, 1.0)
            obj = bpy.data.objects.new(f"{cab.name}_rope", cu)
            obj[PART_TAG] = cab.name
            (cab.users_collection[0] if cab.users_collection else context.collection).objects.link(obj)
            if self.hide_original:
                cab.hide_set(True)
            made.append(obj)
        for o in context.selected_objects:
            o.select_set(False)
        for o in made:
            o.select_set(True)
        if made:
            context.view_layer.objects.active = made[-1]
        self.report({'INFO'}, f"Made {len(made)} rope(s)")
        return {'FINISHED'}


# ---------------------------------------------------------------------------
# Edit selected cables
# ---------------------------------------------------------------------------

class CW_OT_edit_selected(bpy.types.Operator):
    bl_idname = "cable_weaver.edit_selected"
    bl_label = "Edit Selected Cables"
    bl_description = "Set width and bevel resolution on all selected curves at once"
    bl_options = {'REGISTER', 'UNDO'}

    width: FloatProperty(name="Width", default=0.02, min=0.0, precision=4, unit='LENGTH')
    resolution: IntProperty(name="Bevel Resolution", default=4, min=0, max=32)
    copy_active_profile: BoolProperty(
        name="Copy Active Profile", default=False,
        description="Give every selected cable the bevel object and materials of the active one",
    )

    @classmethod
    def poll(cls, context):
        return any(o.type == 'CURVE' for o in context.selected_objects)

    def invoke(self, context, event):
        a = context.active_object
        if a is not None and a.type == 'CURVE':
            self.width = a.data.bevel_depth
            self.resolution = a.data.bevel_resolution
        return self.execute(context)

    def execute(self, context):
        a = context.active_object
        src = a.data if (self.copy_active_profile and a is not None and a.type == 'CURVE') else None
        curves = {o.data for o in context.selected_objects if o.type == 'CURVE'}
        for cu in curves:
            if src is not None and cu is not src:
                apply_profile(cu, self.width, self.resolution, src)
            else:
                cu.bevel_depth = self.width
                cu.bevel_resolution = self.resolution
        return {'FINISHED'}


# ---------------------------------------------------------------------------
# UI
# ---------------------------------------------------------------------------

def _draw_tools(layout):
    layout.operator_context = 'INVOKE_REGION_WIN'
    col = layout.column(align=True)
    col.label(text="Create")
    col.operator("cable_weaver.create", icon='CURVE_BEZCURVE')
    col.operator("cable_weaver.draw", icon='GREASEPENCIL')
    col.operator("cable_weaver.from_edges", icon='EDGESEL')
    col.operator("cable_weaver.mass_faces", icon='FACESEL')
    col.operator("cable_weaver.between_objects", icon='CON_TRACKTO')
    col = layout.column(align=True)
    col.label(text="Edit")
    col.operator("cable_weaver.edit_selected", icon='MODIFIER')
    col.operator("cable_weaver.add_connectors", icon='PLUGIN')
    col.operator("cable_weaver.rope", icon='MOD_SCREW')
    row = col.row(align=True)
    row.operator("cable_weaver.add_hooks", icon='HOOK')
    row.operator("cable_weaver.remove_hooks", text="", icon='X')
    col = layout.column(align=True)
    col.label(text="Physics")
    col.operator("cable_weaver.simulate", icon='PHYSICS')
    col.operator("cable_weaver.apply_simulation", icon='CHECKMARK')


class CW_MT_add(bpy.types.Menu):
    bl_idname = "VIEW3D_MT_cable_weaver"
    bl_label = "Cable Weaver"

    def draw(self, context):
        _draw_tools(self.layout)


class CW_PT_panel(bpy.types.Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Cables"
    bl_label = "Cable Weaver"

    def draw(self, context):
        s = _settings(context)
        layout = self.layout
        col = layout.column(align=True)
        col.prop(s, "width")
        col.prop(s, "tension")
        col.prop(s, "resolution")
        col.prop(s, "sag")
        _draw_tools(layout)


def _menu_add(self, context):
    self.layout.separator()
    self.layout.menu(CW_MT_add.bl_idname, icon='CURVE_BEZCURVE')


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

classes = (
    CW_Settings,
    CW_OT_create_cable,
    CW_OT_draw_cable,
    CW_OT_from_edges,
    CW_OT_mass_faces,
    CW_OT_between_objects,
    CW_OT_add_connectors,
    CW_OT_add_hooks,
    CW_OT_remove_hooks,
    CW_OT_simulate,
    CW_OT_apply_simulation,
    CW_OT_rope,
    CW_OT_edit_selected,
    CW_MT_add,
    CW_PT_panel,
)
_keymaps = []


def register():
    for c in classes:
        bpy.utils.register_class(c)
    bpy.types.Scene.cable_weaver = PointerProperty(type=CW_Settings)
    bpy.types.VIEW3D_MT_add.append(_menu_add)
    kc = bpy.context.window_manager.keyconfigs.addon
    if kc:
        for km_name in ("Object Mode", "Mesh"):
            km = kc.keymaps.new(name=km_name, space_type='EMPTY')
            kmi = km.keymap_items.new("wm.call_menu", 'C', 'PRESS', shift=True, alt=True)
            kmi.properties.name = CW_MT_add.bl_idname
            _keymaps.append((km, kmi))


def unregister():
    for km, kmi in _keymaps:
        km.keymap_items.remove(kmi)
    _keymaps.clear()
    bpy.types.VIEW3D_MT_add.remove(_menu_add)
    del bpy.types.Scene.cable_weaver
    for c in reversed(classes):
        bpy.utils.unregister_class(c)


if __name__ == "__main__":
    register()
