"""Story JSON -> narrated 1080x1920 output.mp4.

Steps (run all at once with `all`, or split so GitHub Actions can render beats in parallel):
  prepare   edge-tts narration per beat (en-US-GuyNeural, +70%, pitch +25Hz), splice huss.mp3 after
            each beat, time word-by-word captions, write build/plan.json
  render    call Blender (render_scene.py) for one beat, upscale to 1080x1920, burn captions
  assemble  join the beats, add the full soundtrack, loudness-normalize -> output.mp4,
            plus cover.jpg (first frame) and output.json (timings + text)

Usage:
  python build_pipeline.py all      --story story.json --out output.mp4
  python build_pipeline.py prepare  --story story.json --work build
  python build_pipeline.py render   --work build --beat 3
  python build_pipeline.py assemble --work build --out output.mp4
Add --fake-tts to prepare/all to test without network (silent voice, estimated timings).
"""
import argparse
import asyncio
import json
import math
import os
import re
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
FPS = 24
SR = 48000
VOICE = "en-US-GuyNeural"   # sped up + pitched up, like the trend narrators
RATE = "+70%"
PITCH = "+25Hz"
CAP_Y = 0.72          # caption centre, as a fraction of frame height
W, H = 1080, 1920


def run(cmd, **kw):
    print("+", " ".join(str(c) for c in cmd)[:300], flush=True)
    subprocess.run(cmd, check=True, **kw)


def probe_duration(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                         capture_output=True, text=True, check=True).stdout.strip()
    return float(out)


# ----------------------------------------------------------------- text helpers
def parse_words(text):
    """Split display text into words; *a phrase* marks highlighted (yellow) words."""
    words, inside = [], False
    for tok in text.split():
        starts, ends = tok.startswith("*") or "*" in tok[:2], tok.rstrip(".,!?;:…\"'").endswith("*")
        hl = inside or starts
        if starts and not ends:
            inside = True
        if ends:
            inside = False
        words.append({"text": tok.replace("*", ""), "hl": hl, "span_end": ends or not hl})
    return words


def spoken_text(text):
    return text.replace("*", "")


def chunk_words(words, max_words=2):
    """Group into on-screen chunks of 1-2 words, breaking after punctuation or long words.
    A highlighted phrase of up to 3 words stays together on one screen."""
    chunks, cur = [], []
    for i, w in enumerate(words):
        if w["hl"] and not cur and not w["span_end"]:
            span = [w]
            for nxt in words[i + 1:]:
                span.append(nxt)
                if nxt["span_end"]:
                    break
            if len(span) <= 3:
                w["_keep"] = len(span)
        cur.append(w)
        keep = cur[0].get("_keep", 0)
        if keep and len(cur) < keep:
            continue
        end_punct = re.search(r"[.,!?;:…]$", w["text"])
        nxt_hl_span = i + 1 < len(words) and words[i + 1]["hl"] and not words[i + 1]["span_end"]
        if keep or len(cur) >= max_words or end_punct or len(w["text"]) >= 10 or nxt_hl_span:
            chunks.append(cur)
            cur = []
    if cur:
        chunks.append(cur)
    return chunks


# ----------------------------------------------------------------- TTS
async def _edge_tts(text, voice, rate, path, pitch="+0Hz"):
    import edge_tts
    com = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch, boundary="WordBoundary")
    marks = []
    with open(path, "wb") as f:
        async for ch in com.stream():
            if ch["type"] == "audio":
                f.write(ch["data"])
            elif ch["type"] == "WordBoundary":
                marks.append((ch["offset"] / 1e7, (ch["offset"] + ch["duration"]) / 1e7, ch["text"]))
    return marks


def tts(text, voice, rate, path, fake=False, pitch="+0Hz"):
    if fake:
        n = max(1, len(text.split()))
        dur = 0.34 * n + 0.2
        run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"anullsrc=r={SR}:cl=mono", "-t", f"{dur:.3f}", path])
        return [(0.1 + 0.34 * i, 0.1 + 0.34 * i + 0.3, w) for i, w in enumerate(text.split())]
    import time
    last = None
    for attempt in range(7):
        try:
            marks = asyncio.run(_edge_tts(text, voice, rate, path, pitch))
            if os.path.getsize(path) > 1000:
                return marks
        except Exception as e:  # the free service drops connections now and then; wait and retry
            last = e
            print("edge-tts retry", attempt + 1, e, flush=True)
        time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"edge-tts failed after retries: {last}")


def align(words, marks, voice_dur):
    """Give every display word a start time using the TTS word boundaries."""
    if not marks:
        step = voice_dur / max(1, len(words))
        return [i * step for i in range(len(words))]
    if len(marks) == len(words):
        return [m[0] for m in marks]
    out = []
    for i in range(len(words)):
        j = min(len(marks) - 1, round(i * len(marks) / len(words)))
        out.append(marks[j][0])
    return sorted(out)


# ----------------------------------------------------------------- pause tightening
def tighten(src, marks, out_wav, max_pause=0.25, lead=0.02, tail=0.04):
    """Cut dead air from a narration clip: trim silence at both ends and shorten every pause
    inside it to at most max_pause seconds. Word-boundary times are shifted to match."""
    import numpy as np
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", src, "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"],
                         capture_output=True, check=True).stdout
    x = np.frombuffer(raw, "<i2").astype(np.float32) / 32768
    if len(x) == 0:
        raise RuntimeError("empty narration audio")
    hop = int(0.01 * SR)
    n = len(x) // hop
    rms = np.sqrt((x[: n * hop].reshape(n, hop) ** 2).mean(axis=1) + 1e-12)
    db = 20 * np.log10(rms)
    quiet = db < (db.max() - 38)
    cuts = []  # (start_sample, end_sample) to remove
    i = 0
    while i < n:
        if not quiet[i]:
            i += 1
            continue
        j = i
        while j < n and quiet[j]:
            j += 1
        a, b = i * hop, (j * hop if j < n else len(x))
        if i == 0:
            cuts.append((0, max(0, b - int(lead * SR))))
        elif j >= n:
            cuts.append((min(len(x), a + int(tail * SR)), len(x)))
        elif (b - a) > max_pause * SR:
            keep = int(max_pause * SR / 2)
            cuts.append((a + keep, b - keep))
        i = j
    cuts = [(a, b) for a, b in cuts if b > a]
    pieces, last = [], 0
    for a, b in cuts:
        pieces.append(x[last:a])
        last = b
    pieces.append(x[last:])
    y = np.concatenate(pieces) if pieces else x

    def remap(t):
        smp, removed = t * SR, 0
        for a, b in cuts:
            if smp >= b:
                removed += b - a
            elif smp > a:
                removed += smp - a
        return max(0.0, (smp - removed) / SR)

    new_marks = [(remap(s0), remap(s1), w) for s0, s1, w in marks]
    pcm = (np.clip(y, -1, 1) * 32767).astype("<i2").tobytes()
    run(["ffmpeg", "-v", "error", "-y", "-f", "s16le", "-ar", str(SR), "-ac", "1", "-i", "-", "-ac", "2", out_wav],
        input=pcm)
    return len(y) / SR, new_marks


# ----------------------------------------------------------------- captions (ASS)
def ass_time(t):
    t = max(0.0, t)
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"


def ass_escape(s):
    return s.replace("\\", "\\\\").replace("{", "(").replace("}", ")")


ASS_HEADER = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Cap,Poppins,132,&H00FFFFFF,&H00FFFFFF,&H00000000,&H78000000,-1,0,0,0,100,100,0,0,1,11,5,5,50,50,0,1
Style: Head,Poppins,104,&H00FFFFFF,&H00FFFFFF,&H00000000,&H78000000,-1,0,0,0,100,100,0,0,1,8,4,5,60,60,0,1
Style: Sub,Poppins,68,&H00FFFFFF,&H00FFFFFF,&H00000000,&H78000000,-1,0,0,0,100,100,0,0,1,6,3,5,60,60,0,1
Style: Btn,Poppins,66,&H00181818,&H00181818,&H0034D2FF,&H00000000,-1,0,0,0,100,100,0,0,3,22,0,5,60,60,0,1
Style: VoteQ,Poppins,140,&H0034D2FF,&H0034D2FF,&H00000000,&H78000000,-1,0,0,0,100,100,0,0,1,12,5,5,40,40,0,1
Style: VoteTag,Poppins,84,&H00181818,&H00181818,&H0034D2FF,&H00000000,-1,0,0,0,100,100,0,0,3,26,0,5,40,40,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
YELLOW = "&H0034D2FF&"
WHITE = "&H00FFFFFF&"
POP = r"\fscx72\fscy72\t(0,90,\fscx106\fscy106)\t(90,160,\fscx100\fscy100)"


VOTE_LABEL_X = (275, 805)   # under the narrator (left) and the rival (right) in the "versus" shot
VOTE_LABEL_Y = 0.80
VOTE_Q_Y = 0.14


def vote_events(vote, beat_end, delay=0.0):
    """'Who's right?' overlay: question at the top, a yellow name tag under each character."""
    ev = []
    q = vote.get("question", "Who's right?")
    ev.append(f"Dialogue: 1,{ass_time(delay)},{ass_time(beat_end)},VoteQ,,0,0,0,,"
              f"{{\\pos(540,{int(H * VOTE_Q_Y)}){POP}}}{ass_escape(q)}\n")
    for k, side in enumerate(("left", "right")):
        if vote.get(side):
            ev.append(f"Dialogue: 1,{ass_time(delay + 0.25 + 0.2 * k)},{ass_time(beat_end)},VoteTag,,0,0,0,,"
                      f"{{\\pos({VOTE_LABEL_X[k]},{int(H * VOTE_LABEL_Y)}){POP}}}{ass_escape(vote[side])}\n")
    return ev


def write_beat_ass(path, chunks, times, beat_end, vote=None):
    cy = int(H * CAP_Y)
    lines = [ASS_HEADER]
    if vote:
        lines += vote_events(vote, beat_end)
    flat_i = 0
    starts = []
    for ch in chunks:
        starts.append(times[flat_i])
        flat_i += len(ch)
    for k, ch in enumerate(chunks):
        st = starts[k]
        en = starts[k + 1] if k + 1 < len(chunks) else beat_end
        txt = " ".join(("{\\c%s}%s{\\c%s}" % (YELLOW, ass_escape(w["text"]), WHITE)) if w["hl"]
                       else ass_escape(w["text"]) for w in ch)
        lines.append(f"Dialogue: 0,{ass_time(st)},{ass_time(en)},Cap,,0,0,0,,{{\\pos(540,{cy}){POP}}}{txt}\n")
    open(path, "w").write("".join(lines))


def write_card_ass(path, card, dur):
    lines = [ASS_HEADER]
    fade = r"\fad(200,0)"
    rows = [("Head", card.get("head", ""), 0.60, 0.0), ("Sub", card.get("sub", ""), 0.665, 0.15),
            ("Btn", card.get("button", ""), 0.75, 0.3)]
    for style, text, y, delay in rows:
        if text:
            lines.append(f"Dialogue: 0,{ass_time(delay)},{ass_time(dur)},{style},,0,0,0,,"
                         f"{{\\pos(540,{int(H * y)}){fade}{POP}}}{ass_escape(text)}\n")
    open(path, "w").write("".join(lines))


# ----------------------------------------------------------------- steps
def prepare(story_path, work, fake=False):
    story = json.load(open(story_path))
    beats = story.get("beats") or []
    if not beats:
        sys.exit("story has no beats")
    voice, rate, pitch = story.get("voice", VOICE), story.get("rate", RATE), story.get("pitch", PITCH)
    town_seed = int(story.get("town_seed", 7))
    os.makedirs(work, exist_ok=True)
    huss = make_huss(story, voice, work, fake, pitch)
    segments, t_cursor = [], 0.0
    for i, b in enumerate(beats):
        text = b.get("text", "").strip()
        vpath = os.path.join(work, f"voice_{i:02d}.mp3")
        marks = tts(spoken_text(text), voice, rate, vpath, fake, pitch)
        if not fake and story.get("tighten", True):
            tight = os.path.join(work, f"voice_{i:02d}.wav")
            # shorten (not remove) pauses: a sentence-end breath stays, long dead air goes
            vdur, marks = tighten(vpath, marks, tight, float(story.get("max_pause", 0.25)))
            vpath = tight
        else:
            vdur = probe_duration(vpath)
        use_huss = b.get("huss", False)   # only on "locked in" beats (someone working hard)
        gap = float(b.get("gap", 0.08 if use_huss else float(story.get("beat_gap", 0.15))))
        pause = float(b.get("pause", 0.0))
        raw = vdur + gap + (probe_duration(huss) if use_huss else 0.06) + pause
        nframes = int(math.ceil(raw * FPS))
        dur = nframes / FPS
        wav = os.path.join(work, f"seg_{i:02d}.wav")
        inputs = ["-i", vpath] + (["-i", huss] if use_huss else [])
        if use_huss:
            fc = (f"[0:a]aresample={SR},aformat=channel_layouts=stereo,apad=pad_dur={gap}[v];"
                  f"[1:a]aresample={SR},aformat=channel_layouts=stereo,volume=0.85[h];"
                  f"[v][h]concat=n=2:v=0:a=1,apad[a]")
        else:
            fc = f"[0:a]aresample={SR},aformat=channel_layouts=stereo,apad[a]"
        run(["ffmpeg", "-v", "error", "-y", *inputs, "-filter_complex", fc, "-map", "[a]",
             "-t", f"{dur:.6f}", "-ar", str(SR), "-ac", "2", wav])
        words = parse_words(text)
        times = align(words, marks, vdur)
        chunks = chunk_words(words, int(b.get("words_per_caption", 2)))
        ass = os.path.join(work, f"seg_{i:02d}.ass")
        write_beat_ass(ass, chunks, times, dur, b.get("vote"))
        scene_beat = {k: v for k, v in b.items() if k not in ("text",)}
        scene_beat.setdefault("town_seed", town_seed)
        scene_beat.setdefault("seed", i + 1)
        if "hero" in story:
            scene_beat.setdefault("hero", story["hero"])
        segments.append({"index": i, "kind": "beat", "text": text, "duration": dur, "frames": nframes,
                         "start": t_cursor, "scene": scene_beat})
        t_cursor += dur
    card = story.get("end_card")
    if card:
        i = len(segments)
        dur = round(float(card.get("duration", 3.0)) * FPS) / FPS
        wav = os.path.join(work, f"seg_{i:02d}.wav")
        run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"anullsrc=r={SR}:cl=stereo", "-t", f"{dur:.6f}", wav])
        write_card_ass(os.path.join(work, f"seg_{i:02d}.ass"), card, dur)
        scene = {"camera": card.get("camera", "wide"), "action": card.get("action", "celebrate"),
                 "crowd": card.get("crowd", True), "crowd_action": card.get("crowd_action", "celebrate"),
                 "town_seed": town_seed, "seed": 99}
        segments.append({"index": i, "kind": "card", "text": " / ".join(
            card.get(k, "") for k in ("head", "sub", "button") if card.get(k)), "duration": dur,
            "frames": int(round(dur * FPS)), "start": t_cursor, "scene": scene})
        t_cursor += dur
    plan = {"title": story.get("title", ""), "fps": FPS, "duration": t_cursor, "segments": segments,
            "voice": voice, "rate": rate, "pitch": pitch,
            "music": story.get("music", "music.mp3"), "music_volume": story.get("music_volume", 0.30)}
    json.dump(plan, open(os.path.join(work, "plan.json"), "w"), indent=2)
    print(f"PREPARED {len(segments)} segments, {t_cursor:.1f} s", flush=True)
    return plan


def make_huss(story, voice, work, fake=False, pitch="+0Hz"):
    """The sound after each beat. story["huss"]:
      "clip"    (default) huss.mp3: the trend's "huss, huss, huss" (one set of three)
      "clip2"   huss_double.mp3: two sets of three
      "voice"   the narrator says "Huss. Huss. Huss."
      "synth1" / "synth2"  synthesized breaths (huss_synth_v1.mp3 / huss_synth_v2.mp3)
      or a path to your own audio file in the repo."""
    mode = story.get("huss", "clip")
    files = {"clip": "huss.mp3", "clip2": "huss_double.mp3", "synth1": "huss_synth_v1.mp3",
             "synth2": "huss_synth_v2.mp3", "breath": "huss_synth_v1.mp3", "breath2": "huss_synth_v2.mp3"}
    if mode in files:
        return os.path.join(HERE, files[mode])
    if mode != "voice":
        p = os.path.join(HERE, mode)
        return p if os.path.exists(p) else os.path.join(HERE, "huss.mp3")
    if fake:
        return os.path.join(HERE, "huss.mp3")
    raw, out = os.path.join(work, "huss_voice_raw.mp3"), os.path.join(work, "huss_voice.wav")
    try:
        tts(story.get("huss_text", "Huss. Huss. Huss."), voice, story.get("huss_rate", "+15%"), raw, pitch=pitch)
        run(["ffmpeg", "-v", "error", "-y", "-i", raw, "-af",
             "silenceremove=start_periods=1:start_threshold=-45dB,areverse,"
             "silenceremove=start_periods=1:start_threshold=-45dB,areverse,volume=0.9",
             "-ar", str(SR), out])
        return out
    except Exception as e:
        print("voice huss failed, using huss.mp3:", e, flush=True)
        return os.path.join(HERE, "huss.mp3")


def blender_cmd():
    exe = os.environ.get("BLENDER_BIN") or shutil.which("blender")
    script = os.path.join(HERE, "render_scene.py")
    if exe and os.environ.get("USE_BPY") != "1":
        return [exe, "-b", "--factory-startup", "-P", script, "--"]
    return [sys.executable, script]  # Blender as a Python module (pip install bpy)


def render(work, idx):
    plan = json.load(open(os.path.join(work, "plan.json")))
    seg = plan["segments"][idx]
    frames_dir = os.path.join(work, f"frames_{idx:02d}")
    shutil.rmtree(frames_dir, ignore_errors=True)
    beat_file = os.path.join(work, f"scene_{idx:02d}.json")
    json.dump(seg["scene"], open(beat_file, "w"))
    run(blender_cmd() + ["--beat", beat_file, "--duration", f"{seg['duration']:.6f}", "--fps", str(FPS),
                         "--out", frames_dir])
    ass = os.path.join(work, f"seg_{idx:02d}.ass")
    out = os.path.join(work, f"seg_{idx:02d}.mp4")
    fonts = os.path.join(HERE, "fonts")
    vf = (f"scale={W}:{H}:flags=lanczos,setsar=1,"
          f"ass={ass}:fontsdir={fonts},format=yuv420p")
    run(["ffmpeg", "-v", "error", "-y", "-framerate", str(FPS), "-i", os.path.join(frames_dir, "frame_%04d.jpg"),
         "-vf", vf, "-frames:v", str(seg["frames"]), "-c:v", "libx264", "-preset", "medium", "-crf", "19",
         "-r", str(FPS), "-pix_fmt", "yuv420p", "-an", out])
    shutil.rmtree(frames_dir, ignore_errors=True)
    print("RENDERED", out, flush=True)


def assemble(work, out_path):
    plan = json.load(open(os.path.join(work, "plan.json")))
    n = len(plan["segments"])
    missing = [i for i in range(n) if not os.path.exists(os.path.join(work, f"seg_{i:02d}.mp4"))]
    if missing:
        sys.exit(f"missing rendered segments: {missing}")
    with open(os.path.join(work, "video_list.txt"), "w") as f:
        for i in range(n):
            f.write(f"file 'seg_{i:02d}.mp4'\n")
    with open(os.path.join(work, "audio_list.txt"), "w") as f:
        for i in range(n):
            f.write(f"file 'seg_{i:02d}.wav'\n")
    run(["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", os.path.join(work, "video_list.txt"),
         "-c", "copy", os.path.join(work, "video_only.mp4")])
    run(["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", os.path.join(work, "audio_list.txt"),
         "-c", "pcm_s16le", os.path.join(work, "soundtrack.wav")])
    dur = probe_duration(os.path.join(work, "soundtrack.wav"))
    music = plan.get("music", "music.mp3")
    mpath = os.path.join(HERE, music) if music else None
    if mpath and os.path.exists(mpath):
        mv = float(plan.get("music_volume", 0.30))
        # music loops under everything, ducks whenever the narrator/huss is playing, fades out at the end
        fc = (f"[1:a]aformat=channel_layouts=stereo,asplit=2[vo][key];"
              f"[2:a]aresample={SR},aformat=channel_layouts=stereo,volume={mv},atrim=0:{dur:.3f},"
              f"afade=t=in:d=0.4,afade=t=out:st={max(0.0, dur - 1.8):.3f}:d=1.8[m];"
              f"[m][key]sidechaincompress=threshold=0.03:ratio=5:attack=15:release=350:makeup=1[md];"
              f"[vo][md]amix=inputs=2:duration=first:normalize=0,loudnorm=I=-14:TP=-1.5:LRA=11[a]")
        run(["ffmpeg", "-v", "error", "-y", "-i", os.path.join(work, "video_only.mp4"),
             "-i", os.path.join(work, "soundtrack.wav"), "-stream_loop", "-1", "-i", mpath,
             "-filter_complex", fc, "-map", "0:v", "-map", "[a]", "-c:v", "copy",
             "-c:a", "aac", "-b:a", "192k", "-ar", str(SR), "-movflags", "+faststart", "-t", f"{dur:.3f}", out_path])
    else:
        run(["ffmpeg", "-v", "error", "-y", "-i", os.path.join(work, "video_only.mp4"),
             "-i", os.path.join(work, "soundtrack.wav"), "-map", "0:v", "-map", "1:a", "-c:v", "copy",
             "-af", "loudnorm=I=-14:TP=-1.5:LRA=11", "-c:a", "aac", "-b:a", "192k", "-ar", str(SR),
             "-movflags", "+faststart", "-shortest", out_path])
    out_dir = os.path.dirname(os.path.abspath(out_path))
    run(["ffmpeg", "-v", "error", "-y", "-ss", "0.05", "-i", out_path, "-frames:v", "1", "-q:v", "2",
         os.path.join(out_dir, "cover.jpg")])
    meta = {"title": plan["title"], "duration": probe_duration(out_path), "width": W, "height": H, "fps": FPS,
            "segments": [{"start": round(s["start"], 3), "duration": round(s["duration"], 3), "text": s["text"]}
                         for s in plan["segments"]]}
    json.dump(meta, open(os.path.join(out_dir, "output.json"), "w"), indent=2)
    print(f"DONE {out_path} {meta['duration']:.1f} s", flush=True)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("step", choices=["all", "prepare", "render", "assemble"])
    p.add_argument("--story")
    p.add_argument("--work", default="build")
    p.add_argument("--out", default="output.mp4")
    p.add_argument("--beat", type=int)
    p.add_argument("--fake-tts", action="store_true")
    a = p.parse_args()
    if a.step in ("all", "prepare"):
        if not a.story:
            sys.exit("--story is required")
        plan = prepare(a.story, a.work, a.fake_tts)
    if a.step == "render":
        render(a.work, a.beat)
    if a.step == "all":
        for i in range(len(plan["segments"])):
            render(a.work, i)
    if a.step in ("all", "assemble"):
        assemble(a.work, a.out)


if __name__ == "__main__":
    main()
