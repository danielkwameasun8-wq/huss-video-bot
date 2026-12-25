"""Render one story beat: a blocky toy-style town street with a narrator character.

Run with Blender:   blender -b --factory-startup -P render_scene.py -- --beat beat.json --duration 3.2 --out frames/
Or with the bpy module (pip install bpy):   python render_scene.py --beat beat.json --duration 3.2 --out frames/

Beat JSON fields (all optional except text, which is ignored here):
  camera:  wide | closeup | action | board | aerial | versus | rival_closeup   (default wide)
  hero:    {"look": {"hat": null, "hair": "#1c1c1c", "top": "#17191f", ...}}  (default red beanie)
  rival:   true or {"action": ..., "emotion": ..., "look": {"top": "#hex", "hair": "#hex", "hat": "#hex", "long_hair": true}}
           puts a second character next to the narrator (needed for versus / rival_closeup)
  extras:  additional characters with x, y, action, emotion, and a look object
  action:  idle | walk | talk | shock | sad | celebrate | work (locked in)   (default idle)
  emotion: neutral | happy | sad | shock | love | focused (default neutral; focused for work)
  crowd:   true to fill the street with townspeople
  crowd_action: walk | idle | celebrate                   (default walk)
  board:   "3 + 4 × 2"  or  {"lines": ["3 + 4 × 2", "= 11"], "highlight": "4 × 2"}
  seed:    int, changes small details (town layout stays fixed via town_seed)
  town_seed: int, the town layout (keep the same for a whole episode)

Default output: 1080x1920 at RENDER_SCALE percent (env, default 50) as JPEG frames.
Engine: Cycles on CPU (env RENDER_ENGINE=cycles, the default). EEVEE needs a GPU;
set RENDER_ENGINE=eevee only on a machine that has one.
"""
import json
import math
import os
import random
import sys

import bpy

HERE = os.path.dirname(os.path.abspath(__file__))


# ----------------------------------------------------------------- args
def parse_args():
    argv = sys.argv
    argv = argv[argv.index("--") + 1:] if "--" in argv else argv[1:]
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("--beat", required=True, help="beat JSON string or path to a .json file")
    p.add_argument("--duration", type=float, required=True, help="seconds")
    p.add_argument("--fps", type=int, default=24)
    p.add_argument("--out", required=True, help="output folder for frame_####.jpg")
    p.add_argument("--still", action="store_true", help="render only the middle frame (preview)")
    return p.parse_args(argv)


ARGS = parse_args()
BEAT = json.load(open(ARGS.beat)) if os.path.isfile(ARGS.beat) else json.loads(ARGS.beat)
FPS = ARGS.fps
NFRAMES = max(2, int(math.ceil(ARGS.duration * FPS)))
TOWN_SEED = int(BEAT.get("town_seed", 7))
SEED = int(BEAT.get("seed", 1))


# ----------------------------------------------------------------- scene reset
bpy.ops.wm.read_factory_settings(use_empty=True)
scene = bpy.context.scene
bpy.context.preferences.edit.keyframe_new_interpolation_type = "LINEAR"

_mats = {}


def mat(name, rgb, rough=0.65, emit=0.0):
    key = (name, tuple(rgb), rough, emit)
    if key in _mats:
        return _mats[key]
    m = bpy.data.materials.new(name)
    try:
        m.use_nodes = True
    except Exception:
        pass
    m.diffuse_color = (*rgb, 1)
    bsdf = m.node_tree.nodes.get("Principled BSDF")
    if bsdf:
        bsdf.inputs["Base Color"].default_value = (*rgb, 1)
        bsdf.inputs["Roughness"].default_value = rough
        if emit and "Emission Color" in bsdf.inputs:
            bsdf.inputs["Emission Color"].default_value = (*rgb, 1)
            bsdf.inputs["Emission Strength"].default_value = emit
            try:  # glow only; don't make Cycles sample every lamp/text as a light (big speedup)
                m.cycles.emission_sampling = "NONE"
            except Exception:
                pass
    _mats[key] = m
    return m


def srgb(h):
    h = h.lstrip("#")
    c = [int(h[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    return tuple((x / 12.92) if x <= 0.04045 else ((x + 0.055) / 1.055) ** 2.4 for x in c)


def box(name, size, loc, material, origin="center", parent=None, bevel=0.0):
    """Axis-aligned box. origin: center | top | bottom (pivot point of the object)."""
    sx, sy, sz = (s / 2 for s in size)
    dz = {"center": 0.0, "top": -sz, "bottom": sz}[origin]
    v = [(x, y, z + dz) for x in (-sx, sx) for y in (-sy, sy) for z in (-sz, sz)]
    f = [(0, 1, 3, 2), (4, 6, 7, 5), (0, 4, 5, 1), (2, 3, 7, 6), (0, 2, 6, 4), (1, 5, 7, 3)]
    me = bpy.data.meshes.new(name)
    me.from_pydata(v, [], f)
    me.update()
    ob = bpy.data.objects.new(name, me)
    ob.location = loc
    me.materials.append(material)
    scene.collection.objects.link(ob)
    if parent:
        ob.parent = parent
    if bevel:
        mod = ob.modifiers.new("bev", "BEVEL")
        mod.width = bevel
        mod.segments = 2
    return ob


def prism_roof(name, w, d, h, loc, material):
    """Gable roof: ridge runs along Y."""
    x, y = w / 2, d / 2
    v = [(-x, -y, 0), (x, -y, 0), (0, -y, h), (-x, y, 0), (x, y, 0), (0, y, h)]
    f = [(0, 1, 2), (3, 5, 4), (0, 3, 4, 1), (0, 2, 5, 3), (1, 4, 5, 2)]
    me = bpy.data.meshes.new(name)
    me.from_pydata(v, [], f)
    me.update()
    ob = bpy.data.objects.new(name, me)
    ob.location = loc
    me.materials.append(material)
    scene.collection.objects.link(ob)
    return ob


def empty(name, loc=(0, 0, 0), parent=None):
    ob = bpy.data.objects.new(name, None)
    ob.location = loc
    scene.collection.objects.link(ob)
    if parent:
        ob.parent = parent
    return ob


# ----------------------------------------------------------------- world + light
world = bpy.data.worlds.new("sky")
scene.world = world
try:
    world.use_nodes = True
except Exception:
    pass
nt = world.node_tree
bg = nt.nodes.get("Background") or nt.nodes.new("ShaderNodeBackground")
out = nt.nodes.get("World Output") or nt.nodes.new("ShaderNodeOutputWorld")
# vertical gradient sky: warm horizon -> soft blue top
tc = nt.nodes.new("ShaderNodeTexCoord")
sep = nt.nodes.new("ShaderNodeSeparateXYZ")
ramp = nt.nodes.new("ShaderNodeValToRGB")
ramp.color_ramp.elements[0].position = 0.5
ramp.color_ramp.elements[0].color = (*srgb("#f6d9b8"), 1)
ramp.color_ramp.elements[1].position = 0.585
ramp.color_ramp.elements[1].color = (*srgb("#7eb4ea"), 1)
nt.links.new(tc.outputs["Generated"], sep.inputs[0])
nt.links.new(sep.outputs["Z"], ramp.inputs["Fac"])
nt.links.new(ramp.outputs["Color"], bg.inputs["Color"])
nt.links.new(bg.outputs[0], out.inputs[0])
bg.inputs["Strength"].default_value = 0.9

sun_data = bpy.data.lights.new("sun", "SUN")
sun_data.energy = 3.2
sun_data.color = (1.0, 0.9, 0.78)
sun_data.angle = math.radians(3)
sun = bpy.data.objects.new("sun", sun_data)
sun.rotation_euler = (math.radians(58), 0, math.radians(-38))
scene.collection.objects.link(sun)

# ----------------------------------------------------------------- town
rt = random.Random(TOWN_SEED)
GRASS = mat("grass", srgb("#6fb04a"), 0.9)
ROAD = mat("road", srgb("#3b3d42"), 0.85)
LINE = mat("line", srgb("#f2c84b"), 0.6)
WALK = mat("walk", srgb("#c9c4ba"), 0.85)
CURB = mat("curb", srgb("#a8a39a"), 0.85)
TRUNK = mat("trunk", srgb("#7a5133"), 0.9)
LEAF = [mat("leaf1", srgb("#4f9a3c"), 0.9), mat("leaf2", srgb("#5fae46"), 0.9), mat("leaf3", srgb("#3f8a35"), 0.9)]
POLE = mat("pole", srgb("#2c2f36"), 0.5)
LAMP = mat("lamp", srgb("#fff2c6"), 0.3, emit=1.5)
WHITE = mat("white", srgb("#f4f1ea"), 0.7)
GLASS = mat("glass", srgb("#7fa7c9"), 0.15)
DOOR = mat("door", srgb("#6b4430"), 0.7)
WALLS = [mat("w%d" % i, srgb(c), 0.85) for i, c in enumerate(
    ["#f1e6cf", "#cfe0ee", "#f3e3a6", "#e9eef0", "#d6e5c8", "#efd2c4"])]
ROOFS = [mat("r%d" % i, srgb(c), 0.8) for i, c in enumerate(["#b4473b", "#55606e", "#7a4b36", "#9c3d3d"])]

Y0, Y1 = -60, 150
box("grass", (240, Y1 - Y0 + 60, 0.2), (0, (Y0 + Y1) / 2, -0.1), GRASS)
box("road", (8, Y1 - Y0, 0.04), (0, (Y0 + Y1) / 2, 0.02), ROAD)
for y in range(Y0, Y1, 5):
    box("dash", (0.18, 2.0, 0.02), (0, y, 0.05), LINE)
for s in (-1, 1):
    box("walk", (3.0, Y1 - Y0, 0.16), (s * 5.5, (Y0 + Y1) / 2, 0.08), WALK)
    box("curb", (0.25, Y1 - Y0, 0.2), (s * 4.1, (Y0 + Y1) / 2, 0.1), CURB)
    # houses
    for y in range(-36, 140, 13):
        cx = s * (14 + rt.uniform(-0.6, 0.6))
        w, d, h = rt.uniform(6.5, 8), rt.uniform(7, 8.5), rt.uniform(4.2, 5.6)
        wall = rt.choice(WALLS)
        box("house", (w, d, h), (cx, y, h / 2), wall)
        rf = prism_roof("roof", w + 0.8, d + 0.6, rt.uniform(2.0, 2.8), (cx, y, h), rt.choice(ROOFS))
        front = cx - s * (w / 2 + 0.02)  # wall facing the road
        box("door", (0.06, 1.1, 2.1), (front, y - d * 0.18, 1.05), DOOR)
        for wy in (y + d * 0.18, y - d * 0.42 + 0.9):
            box("win", (0.06, 1.2, 1.1), (front, wy, 2.6), GLASS)
            box("winframe", (0.08, 1.4, 0.12), (front, wy, 2.0), WHITE)
        if h > 5.0:
            box("win2", (0.06, 1.0, 0.9), (front, y, h - 1.0), GLASS)
        # porch + picket fence along the yard
        box("porch", (1.4, 2.2, 0.25), (front - s * 0.7, y - d * 0.18, 0.13), WHITE)
        fx = s * 7.6
        for k in range(9):
            box("picket", (0.08, 0.12, 0.8), (fx, y - 4.5 + k * 0.55, 0.4), WHITE)
        box("rail", (0.06, 4.6, 0.08), (fx, y - 2.3, 0.6), WHITE)
    # trees between houses
    for y in range(-30, 140, 13):
        tx = s * (9.3 + rt.uniform(-0.3, 0.3))
        ty = y + 6.5 + rt.uniform(-1, 1)
        th = rt.uniform(2.0, 2.8)
        box("trunk", (0.45, 0.45, th), (tx, ty, th / 2), TRUNK)
        sz = rt.uniform(2.2, 2.8)
        box("leaf", (sz, sz, sz), (tx, ty, th + sz / 2 - 0.2), rt.choice(LEAF))
        box("leaf", (sz * 0.7, sz * 0.7, sz * 0.7), (tx + rt.uniform(-0.4, 0.4), ty + rt.uniform(-0.4, 0.4),
                                                    th + sz + 0.1), rt.choice(LEAF))
    # lamp posts
    for y in range(-28, 140, 16):
        lx = s * 6.8
        box("pole", (0.18, 0.18, 4.6), (lx, y, 2.3), POLE)
        box("arm", (1.0, 0.14, 0.14), (lx - s * 0.45, y, 4.55), POLE)
        box("lamp", (0.45, 0.35, 0.18), (lx - s * 0.9, y, 4.45), LAMP)
    # mailboxes
    for y in range(-34, 140, 13):
        mx = s * 4.6
        box("mpost", (0.1, 0.1, 1.0), (mx, y, 0.5), POLE)
        box("mbox", (0.3, 0.5, 0.3), (mx, y, 1.1), mat("mail", srgb("#2f4b7c"), 0.5))


# ----------------------------------------------------------------- characters
class Rig:
    pass


def make_character(name, pos, skin="#f0c39b", hat="#d6312f", top="#2b2f3a", pants="#3d4f6e",
                   shoes="#1e1f24", hair=None, scale=1.0, face_dir=0.0, long_hair=False, backpack=None):
    r = Rig()
    r.root = empty(name, pos)
    r.root.scale = (scale,) * 3
    r.root.rotation_euler = (0, 0, face_dir)
    SK, TP, PN, SH = mat("skin" + skin, srgb(skin), 0.6), mat("top" + top, srgb(top), 0.85), \
        mat("pants" + pants, srgb(pants), 0.8), mat("shoe" + shoes, srgb(shoes), 0.6)
    BLACK, EYEW = mat("eye", srgb("#16181d"), 0.3), mat("eyew", srgb("#ffffff"), 0.3)
    r.legs = []
    for sx in (-0.2, 0.2):
        leg = box(name + "leg", (0.38, 0.42, 0.9), (sx, 0, 0.95), PN, origin="top", parent=r.root, bevel=0.03)
        box(name + "shoe", (0.4, 0.5, 0.16), (0, -0.04, -0.87), SH, parent=leg, bevel=0.03)
        r.legs.append(leg)
    r.torso = box(name + "torso", (0.84, 0.46, 0.95), (0, 0, 0.93), TP, origin="bottom", parent=r.root, bevel=0.04)
    box(name + "hood", (0.62, 0.16, 0.34), (0, 0.27, 0.78), TP, parent=r.torso, bevel=0.04)
    if backpack:
        pack = mat("pack" + backpack, srgb(backpack), 0.85)
        box(name + "backpack", (0.56, 0.3, 0.68), (0, 0.34, 1.38), pack, parent=r.root, bevel=0.04)
    box(name + "pocket", (0.5, 0.03, 0.22), (0, -0.235, 0.22), mat("pk" + top, [c * 0.7 for c in srgb(top)], 0.9),
        parent=r.torso)
    for sx in (-0.1, 0.1):
        box(name + "str", (0.035, 0.03, 0.28), (sx, -0.24, 0.72), WHITE, parent=r.torso)
    r.arms = []
    for sx in (-0.6, 0.6):
        arm = box(name + "arm", (0.34, 0.4, 0.82), (sx, 0, 1.84), TP, origin="top", parent=r.root, bevel=0.03)
        box(name + "hand", (0.3, 0.34, 0.18), (0, 0, -0.88), SK, parent=arm, bevel=0.03)
        r.arms.append(arm)
    r.head = box(name + "head", (0.72, 0.66, 0.68), (0, 0, 1.9), SK, origin="bottom", parent=r.root, bevel=0.06)
    fy = -0.335
    r.eyes = []
    for sx in (-0.16, 0.16):
        e = box(name + "eye", (0.1, 0.03, 0.14), (sx, fy, 0.38), BLACK, parent=r.head)
        box(name + "eyehl", (0.035, 0.02, 0.04), (0.02, -0.012, 0.03), EYEW, parent=e)
        r.eyes.append(e)
    r.brows = [box(name + "brow", (0.14, 0.03, 0.03), (sx, fy, 0.5), BLACK, parent=r.head) for sx in (-0.16, 0.16)]
    # mouths (one visible at a time, toggled by scale)
    r.mouth = {}
    m_neu = empty(name + "m_neutral", (0, fy, 0.18), r.head)
    box(name + "mn", (0.18, 0.03, 0.035), (0, 0, 0), BLACK, parent=m_neu)
    m_hap = empty(name + "m_happy", (0, fy, 0.19), r.head)
    for x, z in ((-0.11, 0.03), (0, 0), (0.11, 0.03)):
        box(name + "mh", (0.09, 0.03, 0.035), (x, 0, z), BLACK, parent=m_hap)
    m_sad = empty(name + "m_sad", (0, fy, 0.16), r.head)
    for x, z in ((-0.1, -0.025), (0, 0.0), (0.1, -0.025)):
        box(name + "ms", (0.09, 0.03, 0.035), (x, 0, z), BLACK, parent=m_sad)
    m_sho = empty(name + "m_shock", (0, fy, 0.16), r.head)
    box(name + "mo", (0.13, 0.03, 0.15), (0, 0, 0), BLACK, parent=m_sho)
    r.mouth = {"neutral": m_neu, "happy": m_hap, "love": m_hap, "sad": m_sad, "shock": m_sho}
    # hearts for "love" eyes
    r.hearts = []
    HEART = mat("heart", srgb("#e8344a"), 0.4)
    for e in r.eyes:
        h = empty(name + "heart", (0, -0.01, 0), e)
        box(name + "hl", (0.08, 0.03, 0.08), (-0.035, 0, 0.02), HEART, parent=h)
        box(name + "hr", (0.08, 0.03, 0.08), (0.035, 0, 0.02), HEART, parent=h)
        box(name + "hb", (0.07, 0.03, 0.07), (0, 0, -0.035), HEART, parent=h)
        h.scale = (0, 0, 0)
        r.hearts.append(h)
    if hat:
        HT = mat("hat" + hat, srgb(hat), 0.9)
        box(name + "beanie", (0.76, 0.7, 0.3), (0, 0, 0.75), HT, parent=r.head, bevel=0.06)
        box(name + "band", (0.78, 0.72, 0.12), (0, 0, 0.64), mat("band" + hat, [c * 0.75 for c in srgb(hat)], 0.9),
            parent=r.head, bevel=0.03)
        box(name + "pom", (0.18, 0.18, 0.14), (0, 0, 0.95), HT, parent=r.head, bevel=0.04)
    elif hair:
        HR = mat("hair" + hair, srgb(hair), 0.8)
        box(name + "hair", (0.76, 0.7, 0.18), (0, 0.02, 0.73), HR, parent=r.head, bevel=0.04)
        box(name + "hairb", (0.76, 0.2, 0.45), (0, 0.26, 0.5), HR, parent=r.head, bevel=0.04)
        if long_hair:
            box(name + "hairl", (0.8, 0.24, 0.85), (0, 0.24, 0.12), HR, parent=r.head, bevel=0.04)
            for sx in (-0.43, 0.43):
                box(name + "hairs", (0.14, 0.6, 0.8), (sx, 0.03, 0.26), HR, parent=r.head, bevel=0.03)
            box(name + "fringe", (0.78, 0.08, 0.13), (0, -0.33, 0.63), HR, parent=r.head, bevel=0.02)
    return r


def ease(t):
    return 0.5 - 0.5 * math.cos(math.pi * max(0.0, min(1.0, t)))


def key(ob, f, loc=None, rot=None, scl=None):
    if loc is not None:
        ob.location = loc
        ob.keyframe_insert("location", frame=f)
    if rot is not None:
        ob.rotation_euler = rot
        ob.keyframe_insert("rotation_euler", frame=f)
    if scl is not None:
        ob.scale = scl
        ob.keyframe_insert("scale", frame=f)


def animate(r, action, emotion, start, speed=1.15, phase=0.0, direction=-1):
    """Bake per-frame keys. direction -1 = walk toward -Y (toward camera)."""
    sx, sy, sz = start
    path = []
    hz = 1.0  # walk cycles per second (2 steps)
    shock_f = int(NFRAMES * 0.3)
    for f in range(1, NFRAMES + 1):
        t = (f - 1) / FPS
        w = 2 * math.pi * hz * t + phase
        x, y, z = sx, sy, sz
        legA = 0.0
        a0 = [0.0, 0.0, 0.0]   # arm rotations (x = swing forward/back, y = raise sideways)
        a1 = [0.0, 0.0, 0.0]
        headX = headZ = 0.0
        if action == "walk":
            y = sy + direction * speed * t
            legA = 0.5 * math.sin(w)
            a0[0], a1[0] = -0.42 * math.sin(w), 0.42 * math.sin(w)
            z = sz + 0.05 * abs(math.sin(w))
            headX = 0.03 * math.sin(2 * w)
        elif action == "celebrate":
            hop = abs(math.sin(2 * math.pi * 1.4 * t + phase))
            z = sz + 0.35 * hop
            wave = 0.18 * math.sin(9 * t + phase)
            a0[1], a1[1] = math.radians(150) + wave, -math.radians(150) - wave
            legA = 0.15 * math.sin(2 * math.pi * 1.4 * t)
            headX = -0.12
        elif action == "shock":
            k = ease((f - shock_f) / (0.25 * FPS))
            y = sy + 0.45 * k
            a0[0] = a1[0] = -1.9 * k
            a0[1], a1[1] = 0.35 * k, -0.35 * k
            headX = -0.22 * k
            z = sz + 0.18 * math.sin(math.pi * k)
        elif action == "sad":
            headX = 0.3
            a0[0] = a1[0] = 0.05 * math.sin(1.3 * t)
            z = sz - 0.03
        elif action in ("work", "lockedin"):
            # locked in: head down, fast alternating arm strokes like writing / practicing, small rhythmic bob
            pump = math.sin(2 * math.pi * 3.4 * t + phase)
            a0[0], a1[0] = -1.15 + 0.28 * pump, -1.15 - 0.28 * pump
            a0[1], a1[1] = 0.18, -0.18
            headX = 0.22 + 0.03 * math.sin(2 * math.pi * 1.7 * t)
            z = sz + 0.02 * abs(math.sin(2 * math.pi * 1.7 * t))
        elif action == "talk":
            headX = 0.06 * math.sin(2 * math.pi * 1.6 * t + phase)
            headZ = 0.08 * math.sin(2 * math.pi * 0.4 * t)
            g = 0.5 + 0.5 * math.sin(2 * math.pi * 0.7 * t)
            a1[0], a1[1] = -0.9 * g - 0.2, -0.25 * g
        else:  # idle: breathing
            z = sz + 0.015 * math.sin(2 * math.pi * 0.35 * t + phase)
            headZ = 0.05 * math.sin(2 * math.pi * 0.25 * t + phase)
            a0[1], a1[1] = 0.06, -0.06
        key(r.root, f, loc=(x, y, z))
        key(r.legs[0], f, rot=(legA, 0, 0))
        key(r.legs[1], f, rot=(-legA, 0, 0))
        key(r.arms[0], f, rot=tuple(a0))
        key(r.arms[1], f, rot=tuple(a1))
        key(r.head, f, rot=(headX, 0, headZ))
        path.append((x, y, z))
    # face
    emo = emotion if emotion in r.mouth else "neutral"
    for name, m in r.mouth.items():
        if m is r.mouth.get(emo):
            continue
        m.scale = (0, 0, 0)
    shown = r.mouth[emo]
    if action == "shock" and emo != "shock":
        key(shown, max(1, shock_f - 1), scl=(1, 1, 1))
        key(shown, shock_f, scl=(0, 0, 0))
        key(r.mouth["shock"], 1, scl=(0, 0, 0))
        key(r.mouth["shock"], max(1, shock_f - 1), scl=(0, 0, 0))
        key(r.mouth["shock"], shock_f, scl=(1, 1, 1))
    if emo == "love":
        for e, h in zip(r.eyes, r.hearts):
            h.scale = (1.6, 1.6, 1.6)
            e.data.materials[0] = mat("heart", srgb("#e8344a"), 0.4)
    if emotion == "focused":
        emo_brow = (-0.03, 0.32)
    else:
        emo_brow = {"sad": (0.0, -0.25), "shock": (0.06, 0.0), "happy": (0.02, 0.1)}.get(emo, (0, 0))
    brow = emo_brow
    for i, b in enumerate(r.brows):
        b.location.z += brow[0]
        b.rotation_euler.y = brow[1] * (1 if i == 0 else -1)
    return path


# hero (+ optional rival standing next to them)
action = BEAT.get("action", "idle")
emotion = BEAT.get("emotion", "happy" if action == "celebrate" else "focused" if action in ("work", "lockedin") else "neutral")
rival_cfg = BEAT.get("rival")
if rival_cfg is True:
    rival_cfg = {}
hx0 = -0.9 if rival_cfg is not None else 0.6
hero_look = BEAT.get("hero", {}).get("look", {})
hero = make_character("hero", (hx0, 2.0, 0.16), skin=hero_look.get("skin", "#f0c39b"),
                      hat=hero_look.get("hat", "#d6312f"), top=hero_look.get("top", "#2b2f3a"),
                      pants=hero_look.get("pants", "#3d4f6e"), shoes=hero_look.get("shoes", "#1e1f24"),
                      hair=hero_look.get("hair"), long_hair=bool(hero_look.get("long_hair", False)),
                      backpack=hero_look.get("backpack"))
hero_start = (hx0, 2.0 if action == "walk" else 0.0, 0.16)
hero_path = animate(hero, action, emotion, hero_start)
rival_path = None
if rival_cfg is not None:
    look = rival_cfg.get("look", {})
    rival = make_character("rival", (0.95, 0.0, 0.16), skin=look.get("skin", "#d9a273"), hat=look.get("hat"),
                           top=look.get("top", "#2f9c8f"), pants=look.get("pants", "#2a2a30"),
                           shoes=look.get("shoes", "#1e1f24"), hair=look.get("hair", "#2b1a12"),
                           long_hair=bool(look.get("long_hair", False)), backpack=look.get("backpack"))
    ra = rival_cfg.get("action", "idle")
    rival_path = animate(rival, ra, rival_cfg.get("emotion", "happy" if ra == "celebrate" else "neutral"),
                         (0.95, 2.0 if ra == "walk" else 0.0, 0.16), phase=1.7)

extra_paths = []
for i, cfg in enumerate(BEAT.get("extras", [])):
    look = cfg.get("look", {})
    x, y = float(cfg.get("x", -2.2 + i * 1.4)), float(cfg.get("y", 0.8))
    rig = make_character("extra%d" % i, (x, y, 0.16), skin=look.get("skin", "#d9a273"),
                         hat=look.get("hat"), top=look.get("top", "#2f9c8f"),
                         pants=look.get("pants", "#2a2a30"), shoes=look.get("shoes", "#1e1f24"),
                         hair=look.get("hair", "#2b1a12"), long_hair=bool(look.get("long_hair", False)),
                         backpack=look.get("backpack"))
    ea = cfg.get("action", "idle")
    path = animate(rig, ea, cfg.get("emotion", "happy" if ea == "celebrate" else "neutral"),
                   (x, y, 0.16), phase=2.3 + i)
    extra_paths.append(path)

# crowd
rc = random.Random(SEED * 31 + 5)
crowd_rigs = []
if BEAT.get("crowd"):
    ca = BEAT.get("crowd_action", "walk")
    palette = ["#3f8f5a", "#c44b3d", "#3b6fb6", "#e0a33a", "#7b4fa8", "#2f9c9c", "#d66a8f", "#58606b"]
    hairs = ["#3a2618", "#1c1c1c", "#7a4a26", "#b88a4a", "#4a2f1f"]
    skins = ["#f0c39b", "#d9a273", "#a8704a", "#7a4e30", "#f5d2b0"]
    spots = [(-2.4, 9), (2.6, 13), (-5.4, 4), (5.6, 7), (-1.6, 19), (3.2, 24), (-5.5, 16), (5.4, 21),
             (-3.0, -3), (6.0, 1)]
    rc.shuffle(spots)
    for i, (x, y) in enumerate(spots[: int(BEAT.get("crowd_size", 8))]):
        d = rc.choice([-1, 1])
        rig = make_character("npc%d" % i, (x, y, 0.16 if abs(x) > 4 else 0.04), skin=rc.choice(skins), hat=None,
                             top=rc.choice(palette), pants=rc.choice(["#3d4f6e", "#2a2a30", "#6b5a45", "#4a5a3a"]),
                             hair=rc.choice(hairs), face_dir=0 if d < 0 else math.pi)
        z0 = 0.16 if abs(x) > 4 else 0.04
        animate(rig, ca, "happy" if ca == "celebrate" else "neutral", (x, y, z0),
                speed=rc.uniform(0.9, 1.3), phase=rc.uniform(0, 6), direction=d)
        crowd_rigs.append(rig)

# lesson board
board_obj = None
board = BEAT.get("board")
if board:
    if isinstance(board, str):
        board = {"lines": [board]}
    lines = board.get("lines") or [board.get("text", "")]
    bx, by = 2.9, 1.2
    BOARD = mat("board", srgb("#23432f"), 0.9)
    FRAME = mat("frame", srgb("#8a5a33"), 0.7)
    bw, bh = 3.4, 0.8 + 0.75 * len(lines)
    box("post", (0.14, 0.14, 1.2 + bh), (bx - bw / 2 + 0.2, by + 0.1, (1.2 + bh) / 2), FRAME)
    box("post", (0.14, 0.14, 1.2 + bh), (bx + bw / 2 - 0.2, by + 0.1, (1.2 + bh) / 2), FRAME)
    box("frame", (bw + 0.2, 0.1, bh + 0.2), (bx, by, 1.2 + bh / 2), FRAME)
    board_obj = box("board", (bw, 0.12, bh), (bx, by - 0.02, 1.2 + bh / 2), BOARD)
    fnt = None
    fpath = os.path.join(HERE, "fonts", "Poppins-Bold.ttf")
    if os.path.exists(fpath):
        fnt = bpy.data.fonts.load(fpath)
    cu = bpy.data.curves.new("boardtext", "FONT")
    cu.body = "\n".join(lines)
    if fnt:
        cu.font = fnt
    cu.align_x, cu.align_y = "CENTER", "CENTER"
    cu.size = 0.55
    cu.space_line = 1.1
    cu.extrude = 0.01
    txt = bpy.data.objects.new("boardtext", cu)
    txt.location = (bx, by - 0.1, 1.2 + bh / 2)
    txt.rotation_euler = (math.radians(90), 0, 0)
    cu.materials.append(mat("chalk", srgb("#f6f3e8"), 0.6, emit=0.4))
    cu.materials.append(mat("hilite", srgb("#ffd34d"), 0.5, emit=0.6))
    scene.collection.objects.link(txt)
    hl = board.get("highlight")
    if hl and hl in cu.body:
        i0 = cu.body.index(hl)
        for i in range(i0, i0 + len(hl)):
            cu.body_format[i].material_index = 1

# ----------------------------------------------------------------- camera
cam_data = bpy.data.cameras.new("cam")
cam = bpy.data.objects.new("cam", cam_data)
scene.collection.objects.link(cam)
scene.camera = cam
target = empty("target")
con = cam.constraints.new("TRACK_TO")
con.target = target
con.track_axis = "TRACK_NEGATIVE_Z"
con.up_axis = "UP_Y"

mode = BEAT.get("camera", "wide")
presets = {
    #           start offset          end offset          target z  lens  shake
    "wide":    ((3.0, -12.0, 4.4), (1.8, -8.2, 3.2), 1.45, 26, 0.0),
    "closeup": ((0.6, -4.3, 2.75), (0.3, -3.0, 2.6), 2.32, 36, 0.0),
    "action":  ((-1.9, -4.9, 0.55), (-1.0, -3.1, 0.85), 1.5, 22, 0.035),
    "aerial":  ((7.0, -15.0, 17.0), (4.0, -10.0, 12.0), 0.5, 30, 0.0),
}
rs = random.Random(SEED)
for f in range(1, NFRAMES + 1):
    u = ease((f - 1) / max(1, NFRAMES - 1))
    hx, hy, hz = hero_path[f - 1]
    if mode == "board" and board_obj is not None:
        bxw, byw, bzw = board_obj.location
        s0, s1 = (bxw - 0.6, byw - 7.2, bzw + 0.2), (bxw - 0.2, byw - 5.0, bzw + 0.05)
        cl = tuple(a + (b - a) * u for a, b in zip(s0, s1))
        tl = (bxw - 0.25, byw, bzw)
        lens, shake = 32, 0.0
    elif mode == "versus" and rival_path is not None:
        rx, ry, rz = rival_path[f - 1]
        mx, my = (hx + rx) / 2, (hy + ry) / 2
        s0, s1 = (0.0, -7.2, 2.35), (0.0, -5.4, 2.2)
        off = tuple(a + (b - a) * u for a, b in zip(s0, s1))
        cl, tl, lens, shake = (mx + off[0], my + off[1], off[2]), (mx, my, 1.55), 30, 0.0
    else:
        so, eo, tz, lens, shake = presets.get(mode, presets["wide"])
        off = tuple(a + (b - a) * u for a, b in zip(so, eo))
        if mode == "rival_closeup" and rival_path is not None:
            hx, hy, hz = rival_path[f - 1]
            so, eo, tz, lens, shake = presets["closeup"]
            off = tuple(a + (b - a) * u for a, b in zip((-0.6, -4.3, 2.75), (-0.3, -3.0, 2.6)))
        cl = (hx + off[0], hy + off[1], off[2])
        tl = (hx, hy, tz)
    if shake:
        cl = tuple(c + shake * math.sin(f * 0.9 + i * 2.1 + rs.random()) for i, c in enumerate(cl))
    key(cam, f, loc=cl)
    key(target, f, loc=tl)
cam_data.lens = lens
cam_data.clip_end = 400

# ----------------------------------------------------------------- render settings
r = scene.render
r.resolution_x, r.resolution_y = 1080, 1920
r.resolution_percentage = int(os.environ.get("RENDER_SCALE", "50"))
r.fps = FPS
scene.frame_start, scene.frame_end = 1, NFRAMES
r.image_settings.file_format = "JPEG"
r.image_settings.quality = 92
r.use_persistent_data = True
try:
    scene.view_settings.view_transform = "AgX"
    scene.view_settings.exposure = 0.25
except Exception:
    pass

engine = os.environ.get("RENDER_ENGINE", "cycles").lower()
if engine == "eevee":
    r.engine = "BLENDER_EEVEE"
else:
    r.engine = "CYCLES"
    c = scene.cycles
    c.device = "CPU"
    c.samples = int(os.environ.get("CYCLES_SAMPLES", "8"))
    c.use_adaptive_sampling = True
    c.adaptive_threshold = 0.05
    c.use_denoising = True
    try:
        c.denoiser = "OPENIMAGEDENOISE"
    except Exception:
        pass
    c.max_bounces, c.diffuse_bounces, c.glossy_bounces = 3, 2, 1
    c.transmission_bounces = c.volume_bounces = c.transparent_max_bounces = 0
    c.caustics_reflective = c.caustics_refractive = False
    r.threads_mode = "AUTO"

os.makedirs(ARGS.out, exist_ok=True)
if ARGS.still:
    scene.frame_set(NFRAMES // 2)
    r.filepath = os.path.join(ARGS.out, "still.jpg")
    bpy.ops.render.render(write_still=True)
else:
    r.filepath = os.path.join(ARGS.out, "frame_")
    bpy.ops.render.render(animation=True)
print("RENDER_SCENE_DONE", NFRAMES, "frames")
