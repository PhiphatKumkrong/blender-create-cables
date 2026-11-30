bl_info = {
    "name": "Cable Weaver",
    "author": "Private",
    "version": (1, 0, 0),
    "blender": (4, 1, 0),
    "location": "3D Viewport > Add > Cable Weaver (Shift+Alt+C)  |  Sidebar (N) > Cables",
    "description": "Create cables by clicking on surfaces, from edges, or between objects",
    "category": "Add Curve",
}

from collections import defaultdict

import bpy
import blf
import bmesh
import gpu
from bpy.props import EnumProperty, FloatProperty, IntProperty, PointerProperty
from bpy_extras import view3d_utils
from gpu_extras.batch import batch_for_shader
from mathutils import Vector

CABLE_TAG = "cable_weaver"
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


def set_surface_points(cu, points, normals, tension):
    """End points leave the surface along their normals; middle points are smooth."""
    cu.splines.clear()
    sp = cu.splines.new('BEZIER')
    sp.bezier_points.add(len(points) - 1)
    last = len(points) - 1
    bps = sp.bezier_points
    for i, bp in enumerate(bps):
        if i in (0, last):
            bp.handle_left_type = 'FREE'
            bp.handle_right_type = 'FREE'
        else:
            bp.handle_left_type = 'AUTO'
            bp.handle_right_type = 'AUTO'
    for i, (bp, p) in enumerate(zip(bps, points)):
        bp.co = p
    for i in (0, last):
        p = points[i]
        seg = (points[1] - points[0]).length if i == 0 else (points[last] - points[last - 1]).length
        n = normals[i].normalized() if normals[i] is not None and normals[i].length > 0 else Vector((0, 0, 1))
        h = n * max(seg * tension, 1e-4)
        if i == 0:
            bps[i].handle_right = p + h
            bps[i].handle_left = p - h
        else:
            bps[i].handle_left = p + h
            bps[i].handle_right = p - h


def set_hanging_points(cu, a, b, sag):
    cu.splines.clear()
    sp = cu.splines.new('BEZIER')
    sp.bezier_points.add(2)
    mid = (a + b) / 2 - Vector((0, 0, (b - a).length * sag))
    for bp, p in zip(sp.bezier_points, (a, mid, b)):
        bp.handle_left_type = 'AUTO'
        bp.handle_right_type = 'AUTO'
        bp.co = p


# ---------------------------------------------------------------------------
# Modal: click on surfaces
# ---------------------------------------------------------------------------

def _draw_hud(op):
    ctx = bpy.context
    if ctx.area != op.area or ctx.region != op.region:
        return
    scale = ctx.preferences.system.ui_scale
    font = 0
    blf.size(font, 13 * scale)
    profile_txt = ("Yes" if op.use_profile else "No") if op.profile_src else "No active cable"
    n = len(op.points)
    rows = [
        ("Create a cable.", "", None),
        ("Point 1:", "Set" if n >= 1 else "Click a surface", n >= 1),
        ("Point 2:", "Set" if n >= 2 else "Click a surface", n >= 2),
    ]
    if n > 2:
        rows.append(("Extra points:", str(n - 2), True))
    rows += [
        ("Width (S):", f"{op.width:.4f}", 'adjust' if op.adjust == 'WIDTH' else None),
        ("Tension (D):", f"{op.tension:.3f}", 'adjust' if op.adjust == 'TENSION' else None),
        ("Use Active as Bevel Object (A):", profile_txt, op.use_profile),
        ("Twist Method (H):", op.twist.replace("_", "-").title(), None),
        ("Create Another (Q)", "", None),
        ("Backspace undo point  |  Enter/RMB finish  |  Esc cancel", "", None),
    ]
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
    gpu.state.point_size_set(9)
    gpu.state.depth_test_set('NONE')
    shader.bind()
    shader.uniform_float("color", (1.0, 0.6, 0.1, 1.0))
    batch.draw(shader)
    gpu.state.point_size_set(1)


class CW_OT_create_cable(bpy.types.Operator):
    bl_idname = "cable_weaver.create"
    bl_label = "Create Cable"
    bl_description = "Click on surfaces to lay down a cable; adjust it live with hotkeys"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.area is not None and context.area.type == 'VIEW_3D' and context.mode == 'OBJECT'

    # -- lifecycle ---------------------------------------------------------
    def invoke(self, context, event):
        self.area = context.area
        self.region = next((r for r in self.area.regions if r.type == 'WINDOW'), None)
        self.rv3d = self.area.spaces.active.region_3d
        if self.region is None:
            return {'CANCELLED'}
        s = _settings(context)
        self.collection = context.collection
        self.width = s.width
        self.tension = s.tension
        self.resolution = s.resolution
        modes = _twist_modes()
        self.twist_modes = modes
        self.twist = 'Z_UP' if 'Z_UP' in modes else modes[0]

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
        self.done = []
        self.adjust = None
        self.adjust_start = 0.0
        self.last_x = event.mouse_x

        args = (self,)
        self._h_hud = bpy.types.SpaceView3D.draw_handler_add(_draw_hud, args, 'WINDOW', 'POST_PIXEL')
        self._h_pts = bpy.types.SpaceView3D.draw_handler_add(_draw_points, args, 'WINDOW', 'POST_VIEW')
        context.window_manager.modal_handler_add(self)
        self.area.tag_redraw()
        return {'RUNNING_MODAL'}

    def _cleanup(self, context):
        bpy.types.SpaceView3D.draw_handler_remove(self._h_hud, 'WINDOW')
        bpy.types.SpaceView3D.draw_handler_remove(self._h_pts, 'WINDOW')
        s = _settings(context)
        s.width = self.width
        s.tension = self.tension
        self.area.tag_redraw()

    def _finish(self, context):
        self._commit_current()
        self._cleanup(context)
        if not self.done:
            return {'CANCELLED'}
        for o in context.selected_objects:
            o.select_set(False)
        for o in self.done:
            o.select_set(True)
        context.view_layer.objects.active = self.done[-1]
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

    # -- picking -------------------------------------------------------------
    def _region_coord(self, event):
        x = event.mouse_x - self.region.x
        y = event.mouse_y - self.region.y
        if 0 <= x < self.region.width and 0 <= y < self.region.height:
            return (x, y)
        return None

    def _pick(self, context, coord):
        origin = view3d_utils.region_2d_to_origin_3d(self.region, self.rv3d, coord)
        direction = view3d_utils.region_2d_to_vector_3d(self.region, self.rv3d, coord)
        ignore = {o.name for o in self.done}
        if self.cable is not None:
            ignore.add(self.cable.name)
        depsgraph = context.evaluated_depsgraph_get()
        for _ in range(32):
            hit, loc, nor, _idx, obj, _mat = context.scene.ray_cast(depsgraph, origin, direction)
            if not hit:
                break
            if obj.original.name in ignore:
                origin = loc + direction * 1e-4
                continue
            return loc, nor
        # Nothing hit: place the point in mid-air at the depth of the last point / 3D cursor.
        depth = self.points[-1] if self.points else context.scene.cursor.location
        loc = view3d_utils.region_2d_to_location_3d(self.region, self.rv3d, coord, depth)
        return loc, Vector((0, 0, 1))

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
        apply_profile(
            cu, self.width, self.resolution,
            self.profile_src if self.use_profile else None, self.twist,
        )

    # -- events --------------------------------------------------------------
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

        if event.type in NAV_EVENTS:
            return {'PASS_THROUGH'}
        if event.type == 'MOUSEMOVE':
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
            loc, nor = self._pick(context, coord)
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

        if t == 'RIGHTMOUSE':
            if self.adjust:
                self._cancel_adjust(context)
                return {'RUNNING_MODAL'}
            return self._finish(context)

        if t == 'ESC':
            if self.adjust:
                self._cancel_adjust(context)
                return {'RUNNING_MODAL'}
            if self.cable is not None:
                remove_cable_object(self.cable)
                self.cable = None
            self.points, self.normals = [], []
            return self._finish(context)

        return {'RUNNING_MODAL'}

    def _cancel_adjust(self, context):
        if self.adjust == 'WIDTH':
            self.width = self.adjust_start
        else:
            self.tension = self.adjust_start
        self.adjust = None
        self._update_cable(context)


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
# Edit selected cables
# ---------------------------------------------------------------------------

class CW_OT_edit_selected(bpy.types.Operator):
    bl_idname = "cable_weaver.edit_selected"
    bl_label = "Edit Selected Cables"
    bl_description = "Set width, bevel resolution and twist on all selected curves at once"
    bl_options = {'REGISTER', 'UNDO'}

    width: FloatProperty(name="Width", default=0.02, min=0.0, precision=4, unit='LENGTH')
    resolution: IntProperty(name="Bevel Resolution", default=4, min=0, max=32)
    copy_active_profile: bpy.props.BoolProperty(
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

class CW_MT_add(bpy.types.Menu):
    bl_idname = "VIEW3D_MT_cable_weaver"
    bl_label = "Cable Weaver"

    def draw(self, context):
        layout = self.layout
        layout.operator_context = 'INVOKE_REGION_WIN'
        layout.operator("cable_weaver.create", icon='CURVE_BEZCURVE')
        layout.operator("cable_weaver.from_edges", icon='EDGESEL')
        layout.operator("cable_weaver.between_objects", icon='CON_TRACKTO')
        layout.separator()
        layout.operator("cable_weaver.edit_selected", icon='MODIFIER')


class CW_PT_panel(bpy.types.Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Cables"
    bl_label = "Cable Weaver"

    def draw(self, context):
        s = _settings(context)
        layout = self.layout
        layout.operator_context = 'INVOKE_REGION_WIN'
        col = layout.column(align=True)
        col.prop(s, "width")
        col.prop(s, "tension")
        col.prop(s, "resolution")
        col.prop(s, "sag")
        col = layout.column(align=True)
        col.operator("cable_weaver.create", icon='CURVE_BEZCURVE')
        col.operator("cable_weaver.from_edges", icon='EDGESEL')
        col.operator("cable_weaver.between_objects", icon='CON_TRACKTO')
        col.operator("cable_weaver.edit_selected", icon='MODIFIER')


def _menu_add(self, context):
    self.layout.separator()
    self.layout.menu(CW_MT_add.bl_idname, icon='CURVE_BEZCURVE')


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

classes = (
    CW_Settings,
    CW_OT_create_cable,
    CW_OT_from_edges,
    CW_OT_between_objects,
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
