# huss-video-bot

Free, automated "In this town…" story videos: a blocky toy-style town, a narrator in a red beanie and dark hoodie, deadpan narration, a *huss, huss, huss* on the locked-in moments, and big word-by-word captions. Everything renders on GitHub Actions (free for public repos) and the finished `output.mp4` is published as a GitHub Release.

## Run it

Actions → **render** → *Run workflow*, or with the API:

```bash
gh workflow run render.yml -R HanishDasari/huss-video-bot \
  -f episode_id=ep-01 \
  -f story_json="$(cat story.json)"
```

When it finishes, the video is at:

```
https://github.com/HanishDasari/huss-video-bot/releases/download/<episode_id>/output.mp4
```

The same release also has `cover.jpg` (first frame, for the thumbnail) and `output.json` (timings and text of every beat). Re-running an `episode_id` replaces its release.

## Story format

```json
{
  "title": "Left to right",
  "town_seed": 7,
  "beats": [
    {"text": "In this town, everyone does math *left to right*.", "camera": "wide", "action": "walk", "crowd": true},
    {"text": "Except me.", "camera": "closeup", "action": "idle", "emotion": "neutral"},
    {"text": "3 plus 4 times 2?", "camera": "board", "board": {"lines": ["3 + 4 × 2"], "highlight": "4 × 2"}},
    {"text": "Eleven was right.", "camera": "action", "action": "celebrate", "emotion": "happy", "huss": false}
  ],
  "end_card": {"head": "Free classes, grades 6–8", "sub": "Weekends · link in bio", "button": "Free · link in bio →", "duration": 3}
}
```

| Beat field | Values | Default |
|---|---|---|
| `text` | narration; wrap a word in `*stars*` to show it in yellow | required |
| `camera` | `wide`, `closeup`, `action`, `board`, `aerial`, `versus` (narrator + rival side by side), `rival_closeup` (each one slowly pushes in) | `wide` |
| `action` | `idle`, `walk`, `talk`, `shock`, `sad`, `celebrate`, `work` (locked in: focused face, fast arm strokes) | `idle` |
| `emotion` | `neutral`, `happy`, `sad`, `shock`, `love`, `focused` | `neutral` (`focused` for `work`) |
| `crowd` | `true` fills the street with townspeople (`crowd_action`: `walk`, `idle`, `celebrate`) | `false` |
| `board` | text on a chalkboard sign: `"3 + 4 × 2"` or `{"lines": [...], "highlight": "..."}` | none |
| `rival` | `true` or `{"action", "emotion", "look": {"top": "#7b4fa8", "hair": "#2b1a12", "long_hair": true}}`: a second character next to the narrator | none |
| `hero` | top-level `{"look": {"hat": null, "hair": "#1c1c1c", "top": "#17191f", "pants": "#202124", "shoes": "#111111", "backpack": "#242424"}}` customizes the narrator consistently across beats; omit it to keep the default red beanie look | default narrator |
| `extras` | per-beat list of extra characters, each with `x`, `y`, `action`, `emotion`, and a `look` using the same color keys as `rival` | none |
| `vote` | `{"question": "Who's right?", "left": "Me: 11", "right": "Maya: 14"}`: question at the top and a name tag under each character (use with `versus`) | none |
| `huss` | `true` plays the huss after this beat: use it only on "locked in" moments (someone working, practicing, solving under pressure), usually with `"action": "work"` | `false` |
| `pause` | extra seconds of silence after the beat | `0` |

Pacing: the narration is tightened automatically (silence trimmed at both ends of each line, long pauses inside a line shortened to 0.25 s, a 0.15 s beat between lines). Top-level `"max_pause"` (seconds) and `"beat_gap"` adjust it, `"tighten": false` turns it off.

Voice: `en-US-GuyNeural` at `+70%`, pitch `+25Hz` (sped up and pitched up like the trend narrators) (override with top-level `voice`, `rate` and `pitch`). The **voice-samples** workflow renders the same line in several voices and compares the huss options.

Top-level `huss` picks the sound after each beat: `"clip"` (default, `huss.mp3`, the trend clip, one set of three), `"clip2"` (`huss_double.mp3`, two sets), `"voice"` (the narrator says it), `"synth1"`/`"synth2"` (synthesized breaths), or a path to your own audio file. Top-level `pitch` shifts the voice, e.g. `"+12Hz"`.

## How it works

1. **prepare**: `edge-tts` narrates each beat, `huss.mp3` is spliced after it, word timings become captions (bold white, black outline, centred at 72% of the height).
2. **render**: one GitHub Actions job per beat runs `render_scene.py` in Blender (official `bpy` 5.3.1 build) in parallel. Free runners have no GPU, so EEVEE took about 50 s per frame in testing; the default is Cycles on the CPU with 8 samples plus denoising, at 50% of 1080x1920, upscaled with lanczos. On a machine with a GPU set `RENDER_ENGINE=eevee` and `RENDER_SCALE=100`.
3. **publish**: segments are joined, loudness-normalized to -14 LUFS, and uploaded to the release.

Run locally without the network: `python build_pipeline.py all --story story.json --fake-tts` (silent voice).

## Notes

- `edge-tts` uses Microsoft Edge's online read-aloud voices. It is free but unofficial, so it can change or break without notice.
- `huss.mp3` is synthesized from filtered noise by this project (no recorded audio).
- Characters and town are original blocky designs, not Roblox assets.
- Font: Poppins Bold, SIL Open Font License (`fonts/OFL.txt`).

## Music

`music.mp3` is an original 16-bar loop (D major, 143 BPM, soft chords + half-time trap beat) made by `tools/make_music.py`. It loops under the whole video, ducks automatically under the narration and huss, and fades out at the end. Story options: `"music": "other.mp3"` to use your own file from the repo, `"music": false` to turn it off, `"music_volume": 0.3` to change the level.
