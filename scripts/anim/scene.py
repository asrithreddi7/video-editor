# scene.py — v2: the FAIR look test.
#
#   blender -b -P scene.py -- --out DIR --char X.glb --grass Y.jpg
#
# v1 proved the spine but looked bad for three honest reasons: sphere person,
# no outlines (Blender 5.0 dropped auto-linestyle on linesets.new), no glow
# (5.0 removed scene.node_tree). v2 fixes all of it:
#   * real CC0 character (.glb) with baked animation, toon-ified materials
#   * ink outlines: freestyle with explicit linestyle creation (5.0 fix),
#     inverted-hull fallback per single-material object
#   * layered background: photo grass (Poly Haven CC0) + mountain layers +
#     shaped clouds + drifting birds + sun disc (bloom added in ffmpeg)
#   * rim light + key light + DOF for the cinematic anime read
# Glow is done in ffmpeg (version-proof), not the compositor.

import math
import os
import random
import sys

import bpy
from mathutils import Vector

# ---------------------------------------------------------------- args -----
argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
ARGS = {}
i = 0
while i < len(argv):
    if argv[i].startswith("--"):
        ARGS[argv[i]] = argv[i + 1]
        i += 2
    else:
        i += 1

OUT = ARGS.get("--out", "/tmp/anim/frames")
CHAR = ARGS.get("--char")
ANIM = ARGS.get("--anim")       # animation-library GLB (same skeleton)
GRASS = ARGS.get("--grass")
# frame slice for parallel shards: --start/--end (defaults = full sequence)
START = max(1, int(ARGS.get("--start", "1")))
END = max(START, int(ARGS.get("--end", "240")))
os.makedirs(OUT, exist_ok=True)

# ---------------------------------------------------------- fresh scene ----
bpy.ops.wm.read_factory_settings(use_empty=True)
scene = bpy.context.scene

scene.render.engine = "CYCLES"
scene.cycles.device = "CPU"
scene.cycles.samples = 24          # v1: 32 @ 12.6s/f — trim, denoiser covers
scene.cycles.use_denoising = True
try:
    scene.cycles.denoiser = "OPENIMAGEDENOISE"
except Exception:
    pass
scene.cycles.max_bounces = 4
scene.cycles.diffuse_bounces = 2
scene.render.resolution_x = 1280
scene.render.resolution_y = 720
scene.render.resolution_percentage = 100
scene.render.fps = 24
scene.frame_start = START
scene.frame_end = END
scene.render.image_settings.file_format = "PNG"
scene.render.filepath = os.path.join(OUT, "f_")
scene.render.film_transparent = False
try:
    scene.view_settings.view_transform = "Standard"   # flat cel colors
    scene.view_settings.look = "None"
except Exception as e:
    print(f"ANIM: view transform fallback ({e})", flush=True)

FREESTYLE_OK = True
try:
    scene.render.use_freestyle = True
    scene.render.line_thickness_mode = "ABSOLUTE"
    scene.render.line_thickness = 1.5
except Exception as e:
    print(f"ANIM: freestyle unavailable ({e})", flush=True)
    FREESTYLE_OK = False

# ------------------------------------------------------------- helpers -----
def toon(name, color, size=1.3, smooth=0.05):
    m = bpy.data.materials.new(name)
    m.use_nodes = True
    nt = m.node_tree
    nt.nodes.clear()
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    try:
        t = nt.nodes.new("ShaderNodeBsdfToon")
        t.component = "DIFFUSE"
        t.inputs["Color"].default_value = (*color, 1.0)
        t.inputs["Size"].default_value = size
        t.inputs["Smooth"].default_value = smooth
        nt.links.new(t.outputs[0], out.inputs["Surface"])
    except Exception:
        d = nt.nodes.new("ShaderNodeBsdfDiffuse")
        d.inputs["Color"].default_value = (*color, 1.0)
        nt.links.new(d.outputs[0], out.inputs["Surface"])
    return m


def emis(name, color, strength):
    m = bpy.data.materials.new(name)
    m.use_nodes = True
    nt = m.node_tree
    nt.nodes.clear()
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    e = nt.nodes.new("ShaderNodeEmission")
    e.inputs["Color"].default_value = (*color, 1.0)
    e.inputs["Strength"].default_value = strength
    nt.links.new(e.outputs[0], out.inputs["Surface"])
    return m


def smooth(o):
    for p in o.data.polygons:
        p.use_smooth = True


def sphere(r, loc, scale=(1, 1, 1), rot=(0, 0, 0), mat=None, name="p",
           sm=True, seg=32, ring=16):
    bpy.ops.mesh.primitive_uv_sphere_add(radius=r, location=loc,
                                         segments=seg, ring_count=ring)
    o = bpy.context.active_object
    o.name = name
    o.scale = scale
    o.rotation_euler = rot
    if sm:
        smooth(o)
    if mat:
        o.data.materials.append(mat)
    return o


def cone(r, depth, loc, rot=(0, 0, 0), mat=None, name="cone"):
    bpy.ops.mesh.primitive_cone_add(radius1=r, depth=depth, location=loc)
    o = bpy.context.active_object
    o.name = name
    o.rotation_euler = rot
    if mat:
        o.data.materials.append(mat)
    return o


def cyl(r, depth, loc, mat=None, name="cyl"):
    bpy.ops.mesh.primitive_cylinder_add(radius=r, depth=depth, location=loc)
    o = bpy.context.active_object
    o.name = name
    if mat:
        o.data.materials.append(mat)
    return o


def key(obj, prop, frame):
    obj.keyframe_insert(prop, frame=frame)


def _iter_fcurves(action):
    # legacy API (<= 4.3)
    if hasattr(action, "fcurves"):
        yield from action.fcurves
        return
    # slotted actions (4.4+/5.0)
    for layer in getattr(action, "layers", []):
        for strip in getattr(layer, "strips", []):
            if getattr(strip, "type", "") != "KEYFRAME":
                continue
            for cb in getattr(strip, "channelbags", []):
                yield from cb.fcurves


def fix_handles(obj):
    try:
        ad = obj.animation_data
        if not (ad and ad.action):
            return
        for fc in _iter_fcurves(ad.action):
            for kp in fc.keyframe_points:
                kp.handle_left_type = "AUTO_CLAMPED"
                kp.handle_right_type = "AUTO_CLAMPED"
                kp.interpolation = "BEZIER"
    except Exception as e:
        print(f"ANIM: fix_handles skipped ({e})", flush=True)


# ------------------------------------------------------------- palette -----
M_GROUND_TOON = toon("ground", (0.30, 0.46, 0.20), size=1.5, smooth=0.1)
M_TREE = toon("tree", (0.15, 0.38, 0.18))
M_TREE2 = toon("tree2", (0.21, 0.47, 0.23))
M_TRUNK = toon("trunk", (0.33, 0.20, 0.11))
M_ROCK = toon("rock", (0.50, 0.48, 0.52))
M_CLOUD = toon("cloud", (1.00, 0.96, 0.96), size=1.4, smooth=0.15)
M_CLOUD2 = toon("cloud2", (1.00, 0.88, 0.82), size=1.4, smooth=0.15)
M_HILL_FAR = toon("hill_far", (0.62, 0.52, 0.66), size=1.5, smooth=0.2)
M_HILL_MID = toon("hill_mid", (0.45, 0.42, 0.66), size=1.5, smooth=0.2)
M_HILL_NEAR = toon("hill_near", (0.30, 0.33, 0.56), size=1.5, smooth=0.2)
M_SUN = emis("sun", (1.0, 0.76, 0.46), 24.0)
M_BIRD = toon("bird", (0.12, 0.10, 0.14), size=1.5, smooth=0.0)
M_FLOWERS = [toon("fl_y", (1.00, 0.86, 0.30)),
             toon("fl_p", (1.00, 0.58, 0.68)),
             toon("fl_w", (0.97, 0.96, 1.00))]
M_OUTLINE = None  # created only if freestyle fails (inverted hull)

# --------------------------------------------------------------- world -----
world = bpy.data.worlds.new("SunsetWorld")
scene.world = world
world.use_nodes = True
nt = world.node_tree
nt.nodes.clear()
w_out = nt.nodes.new("ShaderNodeOutputWorld")
bg_cam = nt.nodes.new("ShaderNodeBackground")
bg_amb = nt.nodes.new("ShaderNodeBackground")
mix = nt.nodes.new("ShaderNodeMixShader")
lp = nt.nodes.new("ShaderNodeLightPath")
tc = nt.nodes.new("ShaderNodeTexCoord")
sep = nt.nodes.new("ShaderNodeSeparateXYZ")
ramp = nt.nodes.new("ShaderNodeValToRGB")
nt.links.new(tc.outputs["Window"], sep.inputs[0])
nt.links.new(sep.outputs["Y"], ramp.inputs["Fac"])
ramp.color_ramp.elements[0].position = 0.0
ramp.color_ramp.elements[0].color = (1.00, 0.38, 0.16, 1)    # hot horizon
mid = ramp.color_ramp.elements.new(0.40)
mid.color = (0.95, 0.50, 0.52, 1)                            # pink band
ramp.color_ramp.elements[-1].position = 1.0
ramp.color_ramp.elements[-1].color = (0.14, 0.24, 0.58, 1)   # deep blue
nt.links.new(ramp.outputs["Color"], bg_cam.inputs["Color"])
bg_cam.inputs["Strength"].default_value = 1.0
bg_amb.inputs["Color"].default_value = (0.58, 0.44, 0.44, 1)
bg_amb.inputs["Strength"].default_value = 0.55
nt.links.new(lp.outputs["Is Camera Ray"], mix.inputs["Fac"])
nt.links.new(bg_amb.outputs[0], mix.inputs[1])
nt.links.new(bg_cam.outputs[0], mix.inputs[2])
nt.links.new(mix.outputs[0], w_out.inputs["Surface"])

# ------------------------------------------------------------- lights ------
# key: warm, front-left (crisp toon bands across the character)
sun_k_d = bpy.data.lights.new("KeySun", "SUN")
sun_k_d.energy = 3.4
sun_k_d.color = (1.0, 0.86, 0.70)
sun_k_d.angle = math.radians(1.5)
sun_k = bpy.data.objects.new("KeySun", sun_k_d)
scene.collection.objects.link(sun_k)
sun_k.rotation_euler = (math.radians(50), 0, math.radians(-35))
# rim: strong, from behind-right (separates character from background)
sun_r_d = bpy.data.lights.new("RimSun", "SUN")
sun_r_d.energy = 5.0
sun_r_d.color = (1.0, 0.62, 0.42)
sun_r_d.angle = math.radians(2.0)
sun_r = bpy.data.objects.new("RimSun", sun_r_d)
scene.collection.objects.link(sun_r)
sun_r.rotation_euler = (math.radians(65), 0, math.radians(160))

# --------------------------------------------------------------- set -------
bpy.ops.mesh.primitive_plane_add(size=140, location=(0, 25, 0))
ground = bpy.context.active_object
ground.name = "ground"
if GRASS and os.path.exists(GRASS) and os.path.getsize(GRASS) > 1000:
    try:
        gm = bpy.data.materials.new("grass_photo")
        gm.use_nodes = True
        gnt = gm.node_tree
        gnt.nodes.clear()
        gout = gnt.nodes.new("ShaderNodeOutputMaterial")
        tex = gnt.nodes.new("ShaderNodeTexImage")
        tex.image = bpy.data.images.load(GRASS)
        mp = gnt.nodes.new("ShaderNodeMapping")
        mp.inputs["Scale"].default_value = (48, 48, 1)   # ~2.9m per tile
        uvc = gnt.nodes.new("ShaderNodeTexCoord")
        gt = gnt.nodes.new("ShaderNodeBsdfToon")
        gt.component = "DIFFUSE"
        gt.inputs["Size"].default_value = 1.5
        gt.inputs["Smooth"].default_value = 0.12
        gnt.links.new(uvc.outputs["UV"], mp.inputs["Vector"])
        gnt.links.new(mp.outputs["Vector"], tex.inputs["Vector"])
        gnt.links.new(tex.outputs["Color"], gt.inputs["Color"])
        gnt.links.new(gt.outputs[0], gout.inputs["Surface"])
        ground.data.materials.append(gm)
        print("ANIM: photo grass loaded", flush=True)
    except Exception as e:
        print(f"ANIM: grass texture failed ({e}) — flat green", flush=True)
        ground.data.materials.append(M_GROUND_TOON)
else:
    ground.data.materials.append(M_GROUND_TOON)

# layered mountains (atmospheric perspective: far = light + hazy)
for i, (x, y, z, r, sx, m) in enumerate([
        (-30, 85, -6, 30, 1.6, M_HILL_FAR),
        (28, 90, -8, 34, 1.4, M_HILL_FAR),
        (-12, 68, -6, 24, 1.5, M_HILL_MID),
        (22, 60, -7, 22, 1.5, M_HILL_NEAR)]):
    sphere(r, (x, y, z), scale=(sx, 1.0, 0.38), mat=m, name=f"hill{i}",
           seg=48, ring=24)

# sun ball near the horizon — ffmpeg blooms it
sphere(6.0, (14, 95, 15), mat=M_SUN, name="sunball")

# clouds: clustered puffs, high and wide, two tones
for i, (x, y, z, r) in enumerate([(-16, 46, 13, 2.4), (-12, 47, 14.2, 1.7),
                                  (10, 52, 16, 3.0), (15, 50, 15, 2.0),
                                  (-4, 60, 19, 3.4), (24, 44, 12, 1.8)]):
    m = M_CLOUD if i % 2 == 0 else M_CLOUD2
    sphere(r, (x, y, z), scale=(2.4, 1.3, 0.55), mat=m, name=f"cloud{i}")

# trees: trunk + 3-sphere canopy clusters
for tx, ty, s in [(-4.2, 7.5, 1.0), (4.6, 9.5, 1.25), (-6.5, 13, 1.4),
                  (7.5, 15, 1.15), (-9, 18, 1.3)]:
    cyl(0.15 * s, 1.5 * s, (tx, ty, 0.75 * s), mat=M_TRUNK,
        name=f"trunk_{tx}")
    for j, (ox, oy, oz, rr) in enumerate([(0, 0, 0, 1.0), (-0.5, 0.2, -0.3, 0.7),
                                          (0.5, -0.1, -0.25, 0.65)]):
        sphere(rr * 0.95 * s,
               (tx + ox * s, ty + oy * s, 1.5 * s + 1.0 * s + oz * s),
               scale=(1, 1, 0.9), mat=(M_TREE if j == 0 else M_TREE2),
               name=f"canopy_{tx}_{j}", seg=24, ring=12)

# rocks
sphere(0.55, (2.4, 3.2, 0.20), scale=(1.2, 0.9, 0.6), mat=M_ROCK,
       name="rock1", sm=False, seg=12, ring=8)
sphere(0.35, (-2.0, 4.0, 0.12), scale=(1.1, 0.9, 0.65), mat=M_ROCK,
       name="rock2", sm=False, seg=12, ring=8)

# flowers (deterministic scatter, clear of the character's spot)
rng = random.Random(7)
for f in range(34):
    fx = rng.uniform(-5.5, 5.5)
    fy = rng.uniform(-1.0, 7.0)
    if abs(fx) < 1.3 and fy < 1.8:
        continue
    fr = rng.uniform(0.05, 0.09)
    sphere(fr, (fx, fy, fr * 0.9), mat=rng.choice(M_FLOWERS),
           name=f"flower{f}", seg=10, ring=6)

# birds crossing the sky (silhouette specks = anime grammar)
for b, (z0, y0) in enumerate([(17, 40), (18.5, 46), (16, 34)]):
    bird = sphere(0.30, (-30, y0, z0), scale=(1.6, 0.5, 0.35),
                  mat=M_BIRD, name=f"bird{b}", sm=False, seg=10, ring=6)
    bird.location = (-30, y0, z0)
    key(bird, "location", 1)
    bird.location = (34, y0 + 4, z0 + 1.5)
    key(bird, "location", 240)
    fix_handles(bird)

# ---------------------------------------------------------- character ------
char_loaded = False
if CHAR and os.path.exists(CHAR) and os.path.getsize(CHAR) > 10000:
    before = set(bpy.data.objects)
    imported = None
    for opmod, opname in (("ops", "import_scene.gltf"),
                          ("ops", "wm.gltf_import")):
        try:
            parts = opname.split(".")
            op = getattr(getattr(bpy.ops, parts[0]), parts[1])
            op(filepath=CHAR)
            imported = True
            break
        except Exception as e:
            print(f"ANIM: import via {opname} failed ({e})", flush=True)
    if imported:
        new_objs = [o for o in bpy.data.objects if o not in before]
        print(f"ANIM: glb imported — {len(new_objs)} objects", flush=True)
        char_loaded = True

        # group under a root, normalize scale, feet on ground
        root = bpy.data.objects.new("CharRoot", None)
        scene.collection.objects.link(root)
        for o in new_objs:
            o.parent = root
        # bbox over all meshes
        mins = Vector((1e9, 1e9, 1e9))
        maxs = Vector((-1e9, -1e9, -1e9))
        for o in new_objs:
            if o.type != "MESH":
                continue
            for c in o.bound_box:
                w = o.matrix_world @ Vector(c)
                mins = Vector(map(min, mins, w))
                maxs = Vector(map(max, maxs, w))
        h = maxs.z - mins.z if maxs.z > mins.z else 1.0
        s = 1.7 / h
        root.scale = (s, s, s)
        root.location = (-s * (mins.x + maxs.x) / 2, 0, -s * mins.z)
        print(f"ANIM: char height {h:.2f} -> scaled {s:.2f}", flush=True)

        # toon-ify materials: keep base-color textures/flat colors, swap BSDF
        for o in new_objs:
            if o.type != "MESH":
                continue
            for mat in o.data.materials:
                try:
                    if not mat or not mat.use_nodes:
                        continue
                    mnt = mat.node_tree
                    princ = next((n for n in mnt.nodes
                                  if n.type == "BSDF_PRINCIPLED"), None)
                    if princ is None:
                        continue
                    src = None
                    col = (0.7, 0.7, 0.7, 1.0)
                    bc = princ.inputs.get("Base Color")
                    if bc is not None:
                        if bc.links:
                            src = bc.links[0].from_socket
                        else:
                            col = tuple(bc.default_value)
                    outn = next(n for n in mnt.nodes
                                if n.type == "OUTPUT_MATERIAL")
                    t = mnt.nodes.new("ShaderNodeBsdfToon")
                    t.component = "DIFFUSE"
                    t.inputs["Size"].default_value = 1.1
                    t.inputs["Smooth"].default_value = 0.04
                    if src is not None:
                        mnt.links.new(src, t.inputs["Color"])
                    else:
                        t.inputs["Color"].default_value = col
                    for l in list(outn.inputs["Surface"].links):
                        mnt.links.remove(l)
                    mnt.links.new(t.outputs[0], outn.inputs["Surface"])
                except Exception as e:
                    print(f"ANIM: toonify skipped ({e})", flush=True)

        # optional: import a separate animation-library GLB (KayKit ships
        # animations in their own file on the shared Rig_Medium skeleton).
        # The file's own mannequin gets removed after the action is taken.
        anim_objs = []
        if ANIM and os.path.exists(ANIM) and os.path.getsize(ANIM) > 10000:
            a_before = set(bpy.data.objects)
            a_ok = False
            for opname in ("import_scene.gltf", "wm.gltf_import"):
                try:
                    parts = opname.split(".")
                    op = getattr(getattr(bpy.ops, parts[0]), parts[1])
                    op(filepath=ANIM)
                    a_ok = True
                    break
                except Exception as e:
                    print(f"ANIM: anim import via {opname} failed ({e})",
                          flush=True)
            if a_ok:
                anim_objs = [o for o in bpy.data.objects if o not in a_before]
                print(f"ANIM: animation GLB loaded ({len(anim_objs)} objs)",
                      flush=True)

        # pick + loop an animation (dance > idle > wave > walk > run)
        act = None
        for kw in ("dance", "idle", "wave", "walk", "run"):
            for a in bpy.data.actions:
                if kw in a.name.lower():
                    act = a
                    break
            if act:
                break
        if act is None and len(bpy.data.actions) >= 1:
            act = bpy.data.actions[0]
        if act is not None:
            print(f"ANIM: action -> {act.name}", flush=True)
            targets = [o for o in new_objs if o.animation_data is not None]
            for o in targets:
                try:
                    o.animation_data.action = act
                    if hasattr(o.animation_data, "action_slot") and \
                            getattr(act, "slots", None):
                        o.animation_data.action_slot = act.slots[0]
                except Exception as e:
                    print(f"ANIM: action assign skipped ({e})", flush=True)
            if not targets:
                for o in new_objs:
                    if o.type == "ARMATURE" or "armature" in o.name.lower():
                        try:
                            ad = o.animation_data_create()
                            ad.action = act
                            # Blender 4.4+/5.0 slotted actions: without an
                            # explicit slot the fcurves silently don't bind
                            if hasattr(ad, "action_slot") and \
                                    getattr(act, "slots", None):
                                ad.action_slot = act.slots[0]
                            print(f"ANIM: action bound to {o.name}",
                                  flush=True)
                        except Exception as e:
                            print(f"ANIM: force action skipped ({e})",
                                  flush=True)
            # loop it across the 240 frames
            try:
                n = 0
                for fc in _iter_fcurves(act):
                    if not any(m.type == "CYCLES" for m in fc.modifiers):
                        fc.modifiers.new("CYCLES")
                        n += 1
                print(f"ANIM: looped {n} fcurves", flush=True)
            except Exception as e:
                print(f"ANIM: loop skipped ({e})", flush=True)

        # the animation file's own mannequin was only a carrier for the
        # action — remove it so it doesn't render next to our character
        for o in anim_objs:
            try:
                bpy.data.objects.remove(o, do_unlink=True)
            except Exception:
                pass
        if anim_objs:
            print(f"ANIM: removed {len(anim_objs)} anim-file objects",
                  flush=True)
else:
    raise RuntimeError(
        "ANIM: character .glb missing or too small — v2 requires it")

# Hard guard: if BOTH import methods failed we must NOT render (v2 shipped a
# character-less video because this was missing — the try/except swallowed the
# numpy error and the scene happily rendered an empty background).
if not char_loaded:
    raise RuntimeError(
        "ANIM: character import failed — refusing to render a scene with "
        "no one in it")

# ------------------------------------------------------------- camera ------
cam_d = bpy.data.cameras.new("Cam")
cam_d.lens = 35
cam_d.clip_end = 800
cam_d.dof.use_dof = True
cam_d.dof.focus_distance = 7.0
cam_d.dof.aperture_fstop = 5.0
cam = bpy.data.objects.new("Cam", cam_d)
scene.collection.objects.link(cam)
target = bpy.data.objects.new("CamTarget", None)
target.location = (0, 0, 1.0)
scene.collection.objects.link(target)
con = cam.constraints.new("TRACK_TO")
con.target = target
con.track_axis = "TRACK_NEGATIVE_Z"
con.up_axis = "UP_Y"
cam.location = (0.7, -7.8, 1.75)
key(cam, "location", 1)
cam.location = (0.25, -5.9, 1.45)
key(cam, "location", 240)
fix_handles(cam)
scene.camera = cam
cam_d.dof.focus_object = target

# ----------------------------------------------------------- freestyle -----
if FREESTYLE_OK:
    try:
        vl = scene.view_layers[0]
        fs = vl.freestyle_settings
        if fs is None:
            raise RuntimeError("no freestyle_settings")
        ls = fs.linesets[0] if len(fs.linesets) else fs.linesets.new("LineSet")
        # Blender 5.0: linesets.new() no longer auto-creates the linestyle
        if getattr(ls, "linestyle", None) is None:
            ls.linestyle = bpy.data.linestyles.new("AnimeLine")
        for attr in ("select_silhouette", "select_border", "select_crease",
                     "select_external_contour", "select_contour"):
            if hasattr(ls, attr):
                try:
                    setattr(ls, attr, True)
                except Exception:
                    pass
        ls.linestyle.color = (0.0, 0.0, 0.0)
        ls.linestyle.thickness = 1.5
        print("ANIM: freestyle outlines ON", flush=True)
    except Exception as e:
        print(f"ANIM: freestyle failed ({e}) — inverted hull fallback",
              flush=True)
        FREESTYLE_OK = False
        scene.render.use_freestyle = False

if not FREESTYLE_OK:
    # inverted hull: solidify flipped shell + backface-black material
    try:
        if M_OUTLINE is None:
            M_OUTLINE = bpy.data.materials.new("outline")
            M_OUTLINE.use_nodes = True
            ont = M_OUTLINE.node_tree
            ont.nodes.clear()
            oout = ont.nodes.new("ShaderNodeOutputMaterial")
            omix = ont.nodes.new("ShaderNodeMixShader")
            ogeo = ont.nodes.new("ShaderNodeNewGeometry")
            otr = ont.nodes.new("ShaderNodeBsdfTransparent")
            oem = ont.nodes.new("ShaderNodeEmission")
            oem.inputs["Color"].default_value = (0.0, 0.0, 0.0, 1.0)
            ont.links.new(ogeo.outputs["Backfacing"], omix.inputs["Fac"])
            ont.links.new(otr.outputs[0], omix.inputs[1])
            ont.links.new(oem.outputs[0], omix.inputs[2])
            ont.links.new(omix.outputs[0], oout.inputs["Surface"])
        hull_targets = [o for o in bpy.data.objects
                        if o.type == "MESH" and len(o.data.materials) == 1
                        and not o.name.startswith(("ground", "hill",
                                                  "cloud", "bird"))]
        for o in hull_targets:
            o.data.materials.append(M_OUTLINE)
            mod = o.modifiers.new("Outline", "SOLIDIFY")
            mod.thickness = 0.015
            mod.use_flip_normals = True
            mod.material_offset = 1
        print(f"ANIM: hull outlines on {len(hull_targets)} objects",
              flush=True)
    except Exception as e:
        print(f"ANIM: hull outline failed ({e}) — no outlines", flush=True)

# ------------------------------------------------------------- render ------
scene.frame_set(1)
print(f"ANIM: rendering {scene.frame_start}..{scene.frame_end} -> {OUT}",
      flush=True)
bpy.ops.render.render(animation=True)
print("ANIM_DONE", flush=True)
