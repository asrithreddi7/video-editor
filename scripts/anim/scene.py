# scene.py — Batch 8 spike: 10s chibi bounce, rendered headless on CI.
#
# Runs INSIDE blender:  blender -b -P scene.py -- --out /tmp/anim/frames
#
# What it proves (before any real pipeline is built on top):
#   * Blender installs + runs headless on a GitHub Actions runner
#   * Cycles CPU renders our toon look (Toon BSDF = cel bands)
#   * Freestyle draws the anime outlines
#   * camera dolly, squash-and-stretch keyframes, blinks, drifting clouds
#   * zero assets — every object is a primitive built by this script
#
# Target: 1280x720, 24 fps, frames 1..240 (10.0s), 32 samples + OIDN denoise.

import math
import os
import sys

import bpy

# ---------------------------------------------------------------- args -----
argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
OUT = "/tmp/anim/frames"
if "--out" in argv:
    OUT = argv[argv.index("--out") + 1]
os.makedirs(OUT, exist_ok=True)

# ---------------------------------------------------------- fresh scene ----
bpy.ops.wm.read_factory_settings(use_empty=True)
scene = bpy.context.scene

scene.render.engine = "CYCLES"
scene.cycles.device = "CPU"
scene.cycles.samples = 32
scene.cycles.use_denoising = True
try:
    scene.cycles.denoiser = "OPENIMAGEDENOISE"
except Exception:
    pass
scene.cycles.max_bounces = 3
scene.cycles.diffuse_bounces = 2
scene.render.resolution_x = 1280
scene.render.resolution_y = 720
scene.render.resolution_percentage = 100
scene.render.fps = 24
scene.frame_start = 1
scene.frame_end = 240
scene.render.image_settings.file_format = "PNG"
scene.render.filepath = os.path.join(OUT, "f_")
scene.render.film_transparent = False
# flat punchy colors — AgX/Filmic wash out the cel palette
try:
    scene.view_settings.view_transform = "Standard"
    scene.view_settings.look = "None"
except Exception as e:  # noqa: BLE001
    print(f"ANIM: view transform fallback ({e})", flush=True)
scene.render.use_compositing = True
# anime ink lines (freestyle — optional, guarded: render must not die without it)
try:
    scene.render.use_freestyle = True
    scene.render.line_thickness_mode = "ABSOLUTE"
    scene.render.line_thickness = 1.6
except Exception as e:  # noqa: BLE001
    print(f"ANIM: freestyle unavailable ({e})", flush=True)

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
    except Exception as e:  # noqa: BLE001 — toon BSDF missing → flat diffuse
        print(f"ANIM: toon fallback for {name} ({e})", flush=True)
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
    # slotted actions (4.4+/5.0 — CI ships Blender 5.0)
    for layer in getattr(action, "layers", []):
        for strip in getattr(layer, "strips", []):
            if getattr(strip, "type", "") != "KEYFRAME":
                continue
            for cb in getattr(strip, "channelbags", []):
                yield from cb.fcurves


def fix_handles(obj):
    """Best-effort: factory defaults are already bezier/auto-clamped, so a
    failure here only means we skip a cosmetic normalization."""
    try:
        ad = obj.animation_data
        if not (ad and ad.action):
            return
        for fc in _iter_fcurves(ad.action):
            for kp in fc.keyframe_points:
                kp.handle_left_type = "AUTO_CLAMPED"
                kp.handle_right_type = "AUTO_CLAMPED"
                kp.interpolation = "BEZIER"
    except Exception as e:  # noqa: BLE001 — never kill the render over handles
        print(f"ANIM: fix_handles skipped ({e})", flush=True)


# ------------------------------------------------------------- palette -----
M_GINGER = toon("ginger", (1.0, 0.42, 0.10))
M_CREAM = toon("cream", (1.0, 0.90, 0.78))
M_NOSE = toon("nose", (0.95, 0.40, 0.50))
M_EYE = toon("eye", (0.04, 0.03, 0.03), size=1.5, smooth=0.0)
M_GROUND = toon("ground", (0.30, 0.46, 0.20))
M_TREE = toon("tree", (0.13, 0.35, 0.17))
M_TRUNK = toon("trunk", (0.32, 0.19, 0.10))
M_ROCK = toon("rock", (0.50, 0.48, 0.52))
M_CLOUD = toon("cloud", (0.97, 0.97, 1.00))
M_HILL = toon("hill", (0.34, 0.37, 0.62))
M_SUN = emis("sun", (1.0, 0.80, 0.52), 18.0)

# --------------------------------------------------------------- world -----
# camera rays see a screen-space sunset gradient; everything else gets a warm
# flat ambient (Window coords are only safe for camera rays)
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
ramp.color_ramp.elements[0].color = (1.00, 0.42, 0.20, 1)   # horizon orange
mid = ramp.color_ramp.elements.new(0.42)
mid.color = (0.93, 0.48, 0.50, 1)                            # pink band
ramp.color_ramp.elements[-1].position = 1.0
ramp.color_ramp.elements[-1].color = (0.16, 0.28, 0.62, 1)   # deep blue top
nt.links.new(ramp.outputs["Color"], bg_cam.inputs["Color"])
bg_cam.inputs["Strength"].default_value = 1.0
bg_amb.inputs["Color"].default_value = (0.60, 0.45, 0.42, 1)
bg_amb.inputs["Strength"].default_value = 0.55
nt.links.new(lp.outputs["Is Camera Ray"], mix.inputs["Fac"])
nt.links.new(bg_amb.outputs[0], mix.inputs[1])
nt.links.new(bg_cam.outputs[0], mix.inputs[2])
nt.links.new(mix.outputs[0], w_out.inputs["Surface"])

# --------------------------------------------------------------- light -----
sun_d = bpy.data.lights.new("Sun", "SUN")
sun_d.energy = 4.0
sun_d.color = (1.0, 0.82, 0.62)
sun_d.angle = math.radians(1.5)
sun = bpy.data.objects.new("Sun", sun_d)
scene.collection.objects.link(sun)
sun.rotation_euler = (math.radians(50), 0, math.radians(-35))

# ------------------------------------------------------------- set ---------
bpy.ops.mesh.primitive_plane_add(size=120, location=(0, 20, 0))
ground = bpy.context.active_object
ground.name = "ground"
ground.data.materials.append(M_GROUND)

# distant hills (two flattened spheres = layered blue ridges)
for i, (x, y, z, s) in enumerate([(-14, 45, -3, 1.5), (16, 52, -4, 1.7)]):
    h = sphere(14, (x, y, z), scale=(s, 1.0, 0.40), mat=M_HILL,
               name=f"hill{i}", seg=48, ring=24)

# sun disc (emission sphere — the glare node blooms it)
sunball = sphere(5.5, (10, 88, 14), mat=M_SUN, name="sunball")

# trees: trunk + cone canopy
for i, (x, y, sc) in enumerate([(-3.4, 6.5, 1.0), (3.8, 8.5, 1.2),
                                (-5.5, 12.0, 1.3), (6.2, 14.0, 1.1)]):
    cyl(0.16 * sc, 1.4 * sc, (x, y, 0.7 * sc), mat=M_TRUNK, name=f"trunk{i}")
    cone(1.15 * sc, 2.8 * sc, (x, y, 1.4 * sc + 1.4 * sc),
         mat=M_TREE, name=f"tree{i}")

# rocks
r1 = sphere(0.55, (1.9, 2.6, 0.20), scale=(1.2, 0.9, 0.6), mat=M_ROCK,
            name="rock1", sm=False, seg=12, ring=8)
r2 = sphere(0.35, (-1.7, 3.4, 0.12), scale=(1.1, 0.9, 0.65), mat=M_ROCK,
            name="rock2", sm=False, seg=12, ring=8)

# clouds on a drift root
clouds_root = bpy.data.objects.new("Clouds", None)
scene.collection.objects.link(clouds_root)
for i, (x, y, z, r) in enumerate([(-7, 32, 9, 1.6), (5, 36, 11, 2.0),
                                  (-2, 42, 13, 2.4), (9, 30, 8.5, 1.3)]):
    c = sphere(r, (x, y, z), scale=(2.2, 1.2, 0.55), mat=M_CLOUD,
               name=f"cloud{i}")
    c.parent = clouds_root
clouds_root.location = (0, 0, 0)
key(clouds_root, "location", 1)
clouds_root.location = (2.4, 0, 0)
key(clouds_root, "location", 240)
fix_handles(clouds_root)

# ---------------------------------------------------------- character ------
root = bpy.data.objects.new("Root", None)
scene.collection.objects.link(root)

parts = []
parts.append(sphere(0.50, (0, 0.05, 0.62), scale=(0.78, 0.68, 0.95),
                    mat=M_GINGER, name="body"))                       # torso
parts.append(sphere(0.42, (0, -0.02, 1.25), mat=M_GINGER, name="head"))
parts.append(sphere(0.17, (0, -0.37, 1.13), scale=(1.25, 0.5, 0.85),
                    mat=M_CREAM, name="muzzle"))                      # snout
parts.append(sphere(0.045, (0, -0.46, 1.17), mat=M_NOSE, name="nose"))
parts.append(cone(0.15, 0.34, (-0.24, 0.0, 1.72),
                  rot=(0, math.radians(-18), 0), mat=M_GINGER, name="earL"))
parts.append(cone(0.15, 0.34, (0.24, 0.0, 1.72),
                  rot=(0, math.radians(18), 0), mat=M_GINGER, name="earR"))
parts.append(sphere(0.15, (-0.48, 0.03, 0.66),
                    scale=(0.75, 0.75, 1.35), rot=(0, math.radians(-20), 0),
                    mat=M_GINGER, name="armL"))
parts.append(sphere(0.15, (0.48, 0.03, 0.66),
                    scale=(0.75, 0.75, 1.35), rot=(0, math.radians(20), 0),
                    mat=M_GINGER, name="armR"))
parts.append(sphere(0.16, (-0.17, -0.10, 0.09), scale=(1.1, 1.4, 0.6),
                    mat=M_GINGER, name="footL"))
parts.append(sphere(0.16, (0.17, -0.10, 0.09), scale=(1.1, 1.4, 0.6),
                    mat=M_GINGER, name="footR"))
parts.append(sphere(0.14, (0.0, 0.50, 0.55), scale=(0.6, 0.6, 2.2),
                    rot=(math.radians(-50), 0, 0), mat=M_GINGER, name="tail"))
# eyes kept separate (they blink)
eyeL = sphere(0.06, (-0.155, -0.43, 1.30), scale=(1, 0.45, 1.35),
              mat=M_EYE, name="eyeL")
eyeR = sphere(0.06, (0.155, -0.43, 1.30), scale=(1, 0.45, 1.35),
              mat=M_EYE, name="eyeR")
parts += [eyeL, eyeR]
for o in parts:
    o.parent = root

# ------------------------------------------------- bounce animation ---------
# contacts: frames where feet touch ground; apex = midpoint of each arc
C = [1, 49, 97, 145, 193, 239]
SQUASH = (1.16, 1.16, 0.80)
STRETCH = (0.93, 0.93, 1.10)
NEUTRAL = (1.0, 1.0, 1.0)

for i in range(len(C) - 1):
    c0, c1 = C[i], C[i + 1]
    mid = (c0 + c1) // 2
    q1 = c0 + (mid - c0) // 2
    q3 = mid + (c1 - mid) // 2
    # height arc
    root.location = (0, 0, 0.0);   key(root, "location", c0)
    root.location = (0, 0, 0.78);  key(root, "location", q1)
    root.location = (0, 0, 1.05);  key(root, "location", mid)
    root.location = (0, 0, 0.78);  key(root, "location", q3)
    root.location = (0, 0, 0.0);   key(root, "location", c1)
    # squash & stretch (about the feet — root sits at ground level)
    root.scale = SQUASH;   key(root, "scale", c0)
    root.scale = NEUTRAL;  key(root, "scale", q1)
    root.scale = STRETCH;  key(root, "scale", mid)
    root.scale = NEUTRAL;  key(root, "scale", q3)
    root.scale = SQUASH;   key(root, "scale", c1)
fix_handles(root)

# blinks
for e in (eyeL, eyeR):
    e.scale = (1, 0.45, 1.35); key(e, "scale", 1)
    for b in (56, 150):
        e.scale = (1, 0.45, 1.35); key(e, "scale", b - 2)
        e.scale = (1, 0.45, 0.10); key(e, "scale", b + 2)
        e.scale = (1, 0.45, 1.35); key(e, "scale", b + 4)
    fix_handles(e)

# ------------------------------------------------------------- camera ------
cam_d = bpy.data.cameras.new("Cam")
cam_d.lens = 35
cam_d.clip_end = 600
cam = bpy.data.objects.new("Cam", cam_d)
scene.collection.objects.link(cam)
target = bpy.data.objects.new("CamTarget", None)
target.location = (0, 0, 0.95)
scene.collection.objects.link(target)
con = cam.constraints.new("TRACK_TO")
con.target = target
con.track_axis = "TRACK_NEGATIVE_Z"
con.up_axis = "UP_Y"
cam.location = (0.15, -7.0, 1.55)
key(cam, "location", 1)
cam.location = (0.35, -5.4, 1.35)
key(cam, "location", 240)
fix_handles(cam)
scene.camera = cam

# ----------------------------------------------------------- freestyle -----
try:
    vl = scene.view_layers[0]
    fs = vl.freestyle_settings
    if fs is not None:
        ls = fs.linesets[0] if len(fs.linesets) else fs.linesets.new("LineSet")
        for attr in ("select_silhouette", "select_border", "select_crease",
                     "select_external_contour", "select_contour"):
            if hasattr(ls, attr):
                try:
                    setattr(ls, attr, True)
                except Exception:
                    pass
        ls.linestyle.color = (0.0, 0.0, 0.0)
        ls.linestyle.thickness = 1.6
except Exception as e:  # noqa: BLE001 — outlines are cosmetic, render must go
    print(f"ANIM: lineset setup skipped ({e})", flush=True)
    scene.render.use_freestyle = False

# ---------------------------------------------------------- compositor -----
try:
    scene.use_nodes = True
    ct = scene.node_tree
    if ct is None:
        raise RuntimeError("no compositor node tree")
    ct.nodes.clear()
    rl = ct.nodes.new("CompositorNodeRLayers")
    gl = ct.nodes.new("CompositorNodeGlare")
    gl.glare_type = "FOG_GLOW"
    for a, v in (("threshold", 1.4), ("size", 7), ("mix", 0.0),
                 ("quality", "MEDIUM")):
        if hasattr(gl, a):
            try:
                setattr(gl, a, v)
            except Exception:
                pass
    for sname, v in (("Threshold", 1.4), ("Size", 7), ("Strength", 0.65)):
        if sname in gl.inputs:
            try:
                gl.inputs[sname].default_value = v
            except Exception:
                pass
    comp = ct.nodes.new("CompositorNodeComposite")
    ct.links.new(rl.outputs["Image"], gl.inputs["Image"])
    ct.links.new(gl.outputs["Image"], comp.inputs["Image"])
except Exception as e:  # noqa: BLE001 — glow is cosmetic; render raw instead
    print(f"ANIM: compositor skipped ({e})", flush=True)
    scene.render.use_compositing = False

# ------------------------------------------------------------- render ------
scene.frame_set(1)
print(f"ANIM: rendering {scene.frame_start}..{scene.frame_end} -> {OUT}",
      flush=True)
bpy.ops.render.render(animation=True)
print("ANIM_DONE", flush=True)
