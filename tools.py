"""Tools that make a new file in the app's Downloads list.

job["tool"] = {"type": ...}
  compress    {"mb": 16|64}                         url = saved://videos/<id> or saved://downloads/<id>
  bg_remove   {"path": <recordings path>, "bg": "transparent"|"white"|"blur"|"#RRGGBB"}
  edit        {"parts": [{"src": saved://... | upload://recordings/..., "start", "end", "cuts": [{start,end}]}],
               "speed": 0.5-2, "music": <recordings path> | None, "music_level": "low"|"same"|"only",
               "vertical": bool}
  photo_reel  {"photos": [paths], "lines": text, "voice": "none"|"ai_male"|"ai_female", "music": bool,
               "seconds": 2-6, "add_logo": bool, "logo_pos": ...}
"""

import json
import subprocess
import sys
from pathlib import Path

import make_video as M
import transcribe as T

FPS = 30


def log(*a):
    print(*a, flush=True)


# ------------------------------------------------------------- shared --
def _get_saved(url, work: Path, name):
    """A file already made in the app (whole)."""
    table, row_id = url[len("saved://"):].split("/", 1)
    rows = M.sb_select(table, {"id": f"eq.{row_id}", "select": "*"})
    if not rows or rows[0].get("status") != "done":
        raise RuntimeError("The original file was not found (it may have been deleted or expired).")
    row = rows[0]
    path = row.get("video_path") if table == "videos" else row.get("file_path")
    if not path:
        raise RuntimeError("The original file was not found (it may have been deleted or expired).")
    dest = work / f"{name}{Path(path.split('?')[0]).suffix or '.mp4'}"
    if row.get("storage") == "github":
        M.gh_release_download_by_url(path, dest)
    else:
        M.storage_download("videos" if table == "videos" else "downloads", path, dest)
    return dest, row.get("title")


def _get_upload(path, work: Path, name):
    dest = work / f"{name}{Path(path).suffix or '.bin'}"
    T.storage_get(f"upload://recordings/{path}", dest)
    return dest


def _brand(user_id):
    """The owner's brand kit (saved in the app), or {}."""
    folder = f"{user_id}/" if user_id else ""
    try:
        rows = M.sb_select("app_state", {"key": f"eq.brand:{folder}", "select": "value"})
        return json.loads(rows[0]["value"]) if rows else {}
    except Exception as e:  # noqa: BLE001
        log("brand skipped:", type(e).__name__)
        return {}


def _has_audio(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
                          "-of", "csv=p=0", str(path)], capture_output=True, text=True)
    return bool(out.stdout.strip())


def _open_photo(src: Path):
    """Photo turned the right way up (EXIF), in sRGB."""
    from PIL import Image, ImageCms, ImageOps

    im = Image.open(src)
    im = ImageOps.exif_transpose(im)
    icc = im.info.get("icc_profile")
    if icc:
        try:
            import io

            im = ImageCms.profileToProfile(im.convert("RGB"), ImageCms.ImageCmsProfile(io.BytesIO(icc)),
                                           ImageCms.createProfile("sRGB"))
        except Exception:  # noqa: BLE001
            pass
    return im


# ----------------------------------------------------------- compress --
def compress(job, work: Path, progress, is_user):
    mb = 64 if int(job["tool"].get("mb") or 16) == 64 else 16
    progress("Getting the file", 15)
    src, title = _get_saved(job["url"], work, "orig")
    limit = mb * 1000 * 1000  # decimal MB, the safer reading of WhatsApp's limit
    size = src.stat().st_size
    if size <= limit * 0.97:
        log(f"already small: {size / 1e6:.1f} MB")
        return src, {"title": title}
    dur = M.media_duration(src) or 0
    if dur <= 0:
        raise RuntimeError("This file could not be read.")
    abr = 64 if mb == 16 else 96
    target = limit * 0.93
    kbps = int(target * 8 / 1024 / dur) - abr
    if kbps < 90:
        raise RuntimeError(f"This video is too long to fit in {mb} MB ({dur / 60:.0f} min). "
                           + ("Choose 64 MB, or save only a part." if mb == 16 else "Save only a part first."))
    out = work / "small.mp4"
    for attempt in range(3):
        h = 720 if kbps >= 1000 else 540 if kbps >= 600 else 480 if kbps >= 380 else 360
        progress(f"Making it smaller for WhatsApp ({h}p)", 40 + attempt * 15)
        M.run(["ffmpeg", "-y", "-v", "error", "-i", src, "-vf", f"scale=-2:'min({h},ih)'",
               "-c:v", "libx264", "-preset", "veryfast", "-b:v", f"{kbps}k", "-maxrate", f"{int(kbps * 1.2)}k",
               "-bufsize", f"{kbps * 2}k", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", f"{abr}k",
               "-movflags", "+faststart", out], timeout=5400)
        got = out.stat().st_size
        log(f"compress try {attempt + 1}: {got / 1e6:.1f} MB at {h}p {kbps}k")
        if got <= limit:
            return out, {"title": title}
        kbps = int(kbps * limit / got * 0.9)
        if kbps < 90:
            break
    raise RuntimeError(f"Could not bring this video under {mb} MB. Save only a part first.")


# --------------------------------------------------------- bg remove --
def bg_remove(job, work: Path, progress, is_user):
    t = job["tool"]
    progress("Getting the photo", 10)
    src = _get_upload(t["path"], work, "photo")
    progress("Preparing (first time takes a minute)", 25)
    import importlib.util

    if importlib.util.find_spec("rembg") is None:
        subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "rembg", "onnxruntime"], check=True)
    from PIL import Image, ImageFilter
    from rembg import new_session, remove

    im = _open_photo(src).convert("RGB")
    # big photos are slow and need no more detail for a cut-out
    if max(im.size) > 2400:
        im.thumbnail((2400, 2400))
    progress("Removing the background", 50)
    session = new_session("isnet-general-use")
    cut = remove(im, session=session, post_process_mask=True)
    bg = t.get("bg") or "transparent"
    progress("Saving", 80)
    if bg == "transparent":
        out = work / "no_bg.png"
        cut.save(out)
        return out, {}
    if bg == "blur":
        base = im.filter(ImageFilter.GaussianBlur(max(8, max(im.size) // 60))).convert("RGBA")
    else:
        colour = "#FFFFFF" if bg == "white" else bg
        base = Image.new("RGBA", cut.size, colour)
    base.alpha_composite(cut)
    out = work / "no_bg.jpg"
    base.convert("RGB").save(out, quality=92)
    return out, {}


# --------------------------------------------------------------- edit --
def _keep_ranges(total, start, end, cuts):
    a = max(0.0, float(start or 0))
    b = min(total, float(end)) if end is not None else total
    ranges = [(a, b)]
    for c in sorted(cuts or [], key=lambda c: c["start"]):
        out = []
        for x, y in ranges:
            cs, ce = float(c["start"]), float(c["end"])
            if ce <= x or cs >= y:
                out.append((x, y))
                continue
            if cs > x:
                out.append((x, cs))
            if ce < y:
                out.append((ce, y))
        ranges = out
    return [(x, y) for x, y in ranges if y - x >= 0.3]


def edit(job, work: Path, progress, is_user):
    t = job["tool"]
    parts = t.get("parts") or []
    files, title = [], None
    for i, p in enumerate(parts):
        progress(f"Getting video {i + 1} of {len(parts)}", 5 + int(20 * i / max(1, len(parts))))
        if p["src"].startswith("saved://"):
            f, tt = _get_saved(p["src"], work, f"in{i}")
            title = title or tt
        else:
            f = _get_upload(p["src"][len("upload://recordings/"):], work, f"in{i}")
        files.append(f)

    # the size of the result: vertical reel, or the size of the first video (max 1080 high)
    if t.get("vertical"):
        W, H = 1080, 1920
    else:
        w0, h0 = M.probe_size(files[0])
        H = min(1080, h0 - h0 % 2)
        W = int(w0 * H / h0) // 2 * 2
    if is_user:
        scale = min(1.0, 1280 / max(W, H))
        W, H = int(W * scale) // 2 * 2, int(H * scale) // 2 * 2

    pieces = []
    for i, (f, p) in enumerate(zip(files, parts)):
        total = M.media_duration(f)
        ranges = _keep_ranges(total, p.get("start"), p.get("end"), p.get("cuts"))
        if not ranges:
            raise RuntimeError(f"Nothing is left of video {i + 1}. Check its times.")
        audio = _has_audio(f)
        for j, (a, b) in enumerate(ranges):
            progress(f"Cutting video {i + 1}", 30 + int(30 * i / max(1, len(files))))
            out = work / f"piece{i}_{j}.mp4"
            vf = (f"split[a][b];[a]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
                  f"boxblur=20:2[bg];[b]scale={W}:{H}:force_original_aspect_ratio=decrease[fg];"
                  f"[bg][fg]overlay=(W-w)/2:(H-h)/2,fps={FPS},format=yuv420p,setsar=1")
            cmd = ["ffmpeg", "-y", "-v", "error", "-ss", f"{a:.3f}", "-t", f"{b - a:.3f}", "-i", f]
            if not audio:
                cmd += ["-f", "lavfi", "-t", f"{b - a:.3f}", "-i", "anullsrc=r=44100:cl=stereo"]
            cmd += ["-filter_complex", f"[0:v]{vf}[v]", "-map", "[v]", "-map", "0:a:0" if audio else "1:a",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-c:a", "aac", "-b:a", "160k",
                    "-ar", "44100", "-ac", "2", "-shortest", out]
            M.run(cmd, timeout=3000)
            pieces.append(out)

    progress("Joining", 65)
    joined = work / "joined.mp4"
    if t.get("transitions", False) and len(pieces) > 1:
        _join_soft(pieces, joined)  # fade / slide between the clips, the sound crossfades too
    else:
        M.concat_files(pieces, joined, copy=True, list_name="pieces.txt")
    total = M.media_duration(joined)

    speed = float(t.get("speed") or 1)
    music = t.get("music")
    # music: an uploaded file (music), or made here / Freesound (music_mode), or none
    mode = t.get("music_mode") or ("own" if music else "none")
    if mode in ("app", "freesound") and not music:
        made = M.make_music(total / speed, work, mode == "freesound" and not job.get("user_id"))
        music = str(made) if made else None
    if abs(speed - 1) < 0.01 and not music:
        return joined, {"title": title}

    progress("Speed and music", 80)
    out = work / "edited.mp4"
    vchain = f"[0:v]setpts=PTS/{speed:.3f}[v]" if abs(speed - 1) >= 0.01 else "[0:v]null[v]"
    achain = f"[0:a]atempo={speed:.3f}[va]" if abs(speed - 1) >= 0.01 else "[0:a]anull[va]"
    final = total / speed
    inputs = ["-i", joined]
    fc = [vchain, achain]
    if music:
        mfile = Path(music) if Path(music).is_absolute() else _get_upload(music, work, "music")
        inputs += ["-stream_loop", "-1", "-i", mfile]
        fade = max(0.0, final - 2.5)
        level = t.get("music_level") or "low"
        mv = {"low": 0.18, "same": 0.7, "only": 1.0}[level]
        fc.append(f"[1:a]volume={mv},afade=t=out:st={fade:.2f}:d=2.5,aresample=44100,"
                  "aformat=channel_layouts=stereo[m]")
        if level == "only":
            fc.append("[m]anull[a]")
        else:
            fc.append("[va][m]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[a]")
    else:
        fc.append("[va]anull[a]")
    crf = "23" if is_user else "20"
    M.run(["ffmpeg", "-y", "-v", "error", *inputs, "-filter_complex", ";".join(fc), "-map", "[v]", "-map", "[a]",
           "-t", f"{final:.3f}", "-c:v", "libx264", "-preset", "veryfast", "-crf", crf, "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", out], timeout=5400)
    return out, {"title": title}


# --------------------------------------------------------- photo reel --
def _compose(src: Path, W, H, dst: Path):
    """Photo fitted inside a vertical frame, with a blurred copy of itself behind."""
    from PIL import Image, ImageFilter

    im = _open_photo(src).convert("RGB")
    r = max(W / im.width, H / im.height)
    bg = im.resize((max(W, int(im.width * r)), max(H, int(im.height * r))))
    bg = bg.crop(((bg.width - W) // 2, (bg.height - H) // 2, (bg.width - W) // 2 + W, (bg.height - H) // 2 + H))
    bg = bg.resize((W // 8, H // 8)).filter(ImageFilter.GaussianBlur(6)).resize((W, H))
    r = min(W * 0.92 / im.width, H * 0.72 / im.height)
    fg = im.resize((int(im.width * r), int(im.height * r)), Image.LANCZOS)
    bg.paste(fg, ((W - fg.width) // 2, int(H * 0.12) + (int(H * 0.72) - fg.height) // 2))
    bg.save(dst, quality=93)
    return dst


def _kenburns(frames, per, W, H, work: Path, lengths=None):
    """each picture slowly zooms in / out for `per` seconds, with a short fade. With `lengths` (seconds of
    each clip, a little longer for the soft change into the next picture) there is no fade: the pictures
    are then joined with M.join_clips (crossfade, slide ...)."""
    clips = []
    for i, img in enumerate(frames):
        sec = lengths[i] if lengths else per
        n = max(2, int(round(sec * FPS)))
        z = f"min(1+0.10*on/{n},1.10)" if i % 2 == 0 else f"max(1.10-0.10*on/{n},1)"
        fade = "" if lengths else f",fade=t=in:d=0.25,fade=t=out:st={max(0, per - 0.25):.2f}:d=0.25"
        out = work / f"pc{i}.mp4"
        M.run(["ffmpeg", "-y", "-v", "error", "-loop", "1", "-i", img, "-vf",
               f"scale={W * 2}:{H * 2},zoompan=z='{z}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={n}:"
               f"s={W}x{H}:fps={FPS}{fade},format=yuv420p",
               "-frames:v", str(n), "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", out], timeout=1200)
        clips.append(out)
    return clips


def _join_soft(pieces, dst: Path):
    """clips joined with soft changes (crossfade, slide ...) and crossfaded sound; the result is a bit
    shorter than all clips together (each change overlaps the two clips)"""
    import random

    durs = [M.media_duration(p) for p in pieces]
    inputs, fc = [], []
    for k, p in enumerate(pieces):
        inputs += ["-i", p]
        fc.append(f"[{k}:v]settb=AVTB,setpts=PTS-STARTPTS,fps={FPS},format=yuv420p[v{k}]")
        fc.append(f"[{k}:a]asetpts=PTS-STARTPTS,aresample=44100[a{k}]")
    lv, la, t = "v0", "a0", 0.0
    for k in range(1, len(pieces)):
        x = round(max(0.1, min(0.5, 0.3 * durs[k - 1], 0.3 * durs[k])), 3)
        t += durs[k - 1] - x
        fc.append(f"[{lv}][v{k}]xfade=transition={random.choice(M.TRANSITIONS)}:duration={x}:offset={t:.3f}[xv{k}]")
        fc.append(f"[{la}][a{k}]acrossfade=d={x}[xa{k}]")
        lv, la = f"xv{k}", f"xa{k}"
    M.run(["ffmpeg", "-y", "-v", "error", *inputs, "-filter_complex", ";".join(fc), "-map", f"[{lv}]",
           "-map", f"[{la}]", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-b:a", "160k", dst], timeout=5400)


def photo_reel(job, work: Path, progress, is_user):
    t = job["tool"]
    W, H = 1080, 1920
    photos = t.get("photos") or []
    lines = [ln.strip() for ln in (t.get("lines") or "").splitlines() if ln.strip()]
    brand = _brand(job.get("user_id"))
    voice = t.get("voice") or "none"

    narration, vdur = None, 0.0
    if voice in M.VOICES and lines:
        progress("Making the voice", 10)
        narration = work / "voice.mp3"
        M.tts_ai("। ".join(lines), M.VOICES[voice], narration)
        vdur = M.media_duration(narration)

    sec = float(t.get("seconds") or 3)
    total = max(sec * len(photos), vdur + 1.2)
    per = total / len(photos)

    frames = []
    for i, p in enumerate(photos):
        progress(f"Photo {i + 1} of {len(photos)}", 15 + int(45 * i / len(photos)))
        frames.append(_compose(_get_upload(p, work, f"ph{i}"), W, H, work / f"frame{i}.jpg"))
    # soft changes between the photos (crossfade, slide ...), as in the Video Maker
    durs = [per] * len(frames)
    clips = _kenburns(frames, per, W, H, work, [per + M.overlap(durs, i) for i in range(len(frames))])
    silent = work / "silent.mp4"
    M.join_clips(clips, durs, silent)

    # the lines as big captions, one after another; brand name and number at the end
    caps = []
    if lines:
        step = total / len(lines)
        caps = [(i * step + 0.2, (i + 1) * step - 0.1, ln) for i, ln in enumerate(lines)]
    # no-break spaces inside the name and the number: if the line wraps, it wraps between the two
    nb = lambda x: (x or "").strip().replace(" ", "\u00a0")  # noqa: E731
    phone = f"मो.\u00a0{nb(brand.get('phone'))}" if brand.get("phone") else ""
    end_text = brand.get("end_text") or " ".join(x for x in (nb(brand.get("name")), phone) if x)
    subs = work / "lines.ass"
    M.write_ass(caps, W, H, subs, style="box", end_text=end_text or None, total=total)

    progress("Adding music", 70)
    if narration is None:
        narration = work / "quiet.wav"
        M.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-t", f"{total:.2f}", "-i",
               "anullsrc=r=44100:cl=stereo", narration])
    # music: "app" (made here), "freesound" (admin), "own" (an uploaded file), "none"; old jobs: true/false
    mode = t.get("music", True)
    mode = "app" if mode is True else "none" if mode is False else str(mode)
    music = None
    if mode == "own" and t.get("music_file"):
        src = _get_upload(t["music_file"], work, "own_music")
        music = work / "own_music.wav"
        M.run(["ffmpeg", "-y", "-v", "error", "-stream_loop", "-1", "-i", src, "-t", f"{total:.2f}",
               "-af", f"afade=t=in:d=0.5,afade=t=out:st={max(0.0, total - 2):.2f}:d=2", "-ar", "44100",
               "-ac", "2", music], timeout=600)
    elif mode in ("app", "freesound"):
        music = M.make_music(total, work, mode == "freesound" and not job.get("user_id"))
    if music is None:
        music = work / "nomusic.wav"
        M.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-t", f"{total:.2f}", "-i",
               "anullsrc=r=44100:cl=stereo", music])
    elif voice not in M.VOICES or not lines:
        # no voice: the music is the only sound, so make it louder (final_mix plays it softly)
        loud = work / "music_loud.wav"
        M.run(["ffmpeg", "-y", "-v", "error", "-i", music, "-af", "volume=4", loud])
        music = loud
    logo = M.get_logo({"add_logo": t.get("add_logo", True), "user_id": job.get("user_id")}, work)
    out = work / "product_reel.mp4"
    progress("Making the reel", 80)
    M.final_mix(silent, narration, music, subs, total, True, is_user, out, logo=logo, W=W,
                logo_pos=t.get("logo_pos") or "top_right")
    return out, {"title": None}


# ------------------------------------------------------- greeting video --
def greet(job, work: Path, progress, is_user):
    """Festival / good-morning reel: the wish picture made (and approved) in the app is laid over
    the user's video, the user's photos or pictures chosen by the app."""
    t = job["tool"]
    W, H = 1080, 1920
    progress("Getting the wish", 5)
    overlay = _get_upload(t["overlay"], work, "overlay")
    src = t.get("source") or {}
    kind = src.get("kind")
    audio = None
    if kind in ("upload", "saved"):
        progress("Getting the video", 15)
        if kind == "saved":
            f, _ = _get_saved(src["src"], work, "in")
        else:
            f = _get_upload(src["path"], work, "in")
        total = M.media_duration(f)
        if is_user:
            total = min(total, 60.0)
        progress("Making it a vertical reel", 35)
        base = work / "base.mp4"
        has_a = _has_audio(f)
        cmd = ["ffmpeg", "-y", "-v", "error", "-t", f"{total:.3f}", "-i", f]
        if not has_a:
            cmd += ["-f", "lavfi", "-t", f"{total:.3f}", "-i", "anullsrc=r=44100:cl=stereo"]
        cmd += ["-filter_complex",
                f"[0:v]split[a][b];[a]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
                f"boxblur=20:2[bg];[b]scale={W}:{H}:force_original_aspect_ratio=decrease[fg];"
                f"[bg][fg]overlay=(W-w)/2:(H-h)/2,fps={FPS},format=yuv420p,setsar=1[v]",
                "-map", "[v]", "-map", "0:a:0" if has_a else "1:a", "-c:v", "libx264", "-preset", "veryfast",
                "-crf", "20", "-c:a", "aac", "-b:a", "160k", "-ar", "44100", "-ac", "2", "-shortest", base]
        M.run(cmd, timeout=3000)
        audio = "own" if t.get("keep_sound", True) else None
    else:
        frames = []
        if kind == "photos":
            for i, p in enumerate((src.get("photos") or [])[:10]):
                progress(f"Photo {i + 1}", 15 + i * 4)
                frames.append(_compose(_get_upload(p, work, f"ph{i}"), W, H, work / f"frame{i}.jpg"))
        else:
            progress("Choosing pictures", 15)
            queries = [q for q in (src.get("queries") or []) if isinstance(q, str)][:4] or ["flowers sunrise"]
            for i in range(int(src.get("count") or 4)):
                dest = work / f"stock{i}.jpg"
                if M.pick_stock_image(queries, True, dest):
                    frames.append(_compose(dest, W, H, work / f"frame{i}.jpg"))
            if not frames:
                raise RuntimeError("No pictures could be found for this occasion. Use your own photos.")
        per = float(t.get("seconds") or 3)
        progress("Moving pictures", 40)
        clips = _kenburns(frames, per, W, H, work)
        base = work / "base.mp4"
        M.concat_files(clips, base, copy=True, list_name="frames.txt")
        total = per * len(frames)

    progress("Adding the wish", 65)
    music = M.make_music(total, work, False) if t.get("music", True) else None
    out = work / "greeting.mp4"
    inputs = ["-i", base, "-loop", "1", "-i", overlay]
    fc = [f"[1:v]scale={W}:{H},format=rgba[ov];[0:v][ov]overlay=0:0:shortest=1,format=yuv420p[v]"]
    fade = max(0.0, total - 2.0)
    if music:
        inputs += ["-stream_loop", "-1", "-i", music]
        mv = 0.15 if audio == "own" else 0.45
        fc.append(f"[2:a]volume={mv},afade=t=out:st={fade:.2f}:d=2,aresample=44100,aformat=channel_layouts=stereo[m]")
        fc.append("[0:a][m]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[a]" if audio == "own"
                  else "[m]anull[a]")
        amap = ["-map", "[a]"]
    elif audio == "own":
        amap = ["-map", "0:a"]
    else:
        amap = []
    crf = "23" if is_user else "21"
    M.run(["ffmpeg", "-y", "-v", "error", *inputs, "-filter_complex", ";".join(fc), "-map", "[v]", *amap,
           "-t", f"{total:.3f}", "-c:v", "libx264", "-preset", "veryfast", "-crf", crf, "-pix_fmt", "yuv420p",
           *(["-c:a", "aac", "-b:a", "128k"] if amap else ["-an"]), "-movflags", "+faststart", out], timeout=3000)
    return out, {"title": None}


TOOLS = {"greet": greet, "compress": compress, "bg_remove": bg_remove, "edit": edit, "photo_reel": photo_reel}


def run(job, work: Path, progress, is_user):
    kind = (job.get("tool") or {}).get("type")
    fn = TOOLS.get(kind)
    if not fn:
        raise RuntimeError("Unknown tool")
    log(f"tool: {kind}")
    return fn(job, work, progress, is_user)
