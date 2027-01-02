"""Animated graphics scenes (A2), rendered from HTML with HyperFrames (Apache 2.0).

The designs are fixed here; Gemini only picks a design per scene and fills its fields (JSON).
Animations are plain CSS (@keyframes), timed from each scene's own start (HyperFrames plays a
clip's animations from the clip's start): no GSAP, so no extra licence. Every text box shrinks its
own font until the text fits (and fields are cut at a word before that), so nothing spills out.

Use:
    html = composition(scenes, W, H, theme)      # scenes: [{"design", "fields", "start", "dur"}]
    render(html, out_mp4, work)                  # needs node 22+, `npx hyperframes`, Chrome, ffmpeg
"""

import html as _html
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent / "graphics"

DESIGNS = ("headline", "steps", "list", "compare", "number", "qa", "phone", "follow")

THEMES = {
    # main: steel blue + light grey (the app's colours), a little warm wood
    "steel": {"bg1": "#F4F7FA", "bg2": "#DCE5EE", "card": "#FFFFFF", "ink": "#1E2B38", "soft": "#5B6B7B",
              "primary": "#4D667F", "accent": "#7FA6C9", "warm": "#C8A27A", "line": "#C9D5E1", "onp": "#FFFFFF"},
    "orange": {"bg1": "#FFF6EC", "bg2": "#FFE0C2", "card": "#FFFFFF", "ink": "#3A1F0B", "soft": "#7A5535",
               "primary": "#E8641B", "accent": "#FFB067", "warm": "#B5462A", "line": "#F4C9A2", "onp": "#FFFFFF"},
    "dark": {"bg1": "#0E151E", "bg2": "#1C2A3B", "card": "#18222F", "ink": "#F1F5F9", "soft": "#A9B8C8",
             "primary": "#7FB3E6", "accent": "#F0A35E", "warm": "#E6C08F", "line": "#2E3E52", "onp": "#0E151E"},
}

# longest text each field may hold (cut at a word with "…" before that); the box also shrinks the font
LIMITS = {"kicker": 28, "title": 64, "sub": 90, "item": 44, "label": 24, "point": 40, "value": 9,
          "unit": 22, "question": 80, "answer": 110, "app": 18, "line": 60, "name": 30, "handle": 30,
          "cta": 34}


def cut(text, n):
    t = " ".join(str(text or "").split())
    if len(t) <= n:
        return t
    t = t[: n - 1]
    if " " in t:
        t = t[: t.rfind(" ")]
    return t.rstrip(",;:-–—") + "…"


def esc(t):
    return _html.escape(str(t or ""), quote=True)


def _fonts_css():
    css = []
    for w in (500, 700, 800):
        for sub, rng in (("devanagari", "U+0900-097F, U+1CD0-1CFF, U+200C-200D, U+20A8, U+20B9, U+25CC, U+A830-A839, U+A8E0-A8FF"),
                         ("latin", "U+0000-00FF, U+0131, U+0152-0153, U+02BB-02BC, U+2000-206F, U+20AC, U+2122, U+2212, U+2215")):
            css.append(f"@font-face{{font-family:'Mukta';font-weight:{w};font-style:normal;"
                       f"src:url('fonts/mukta-{sub}-{w}-normal.woff2') format('woff2');unicode-range:{rng}}}")
    return "\n".join(css)


BASE_CSS = """
*{margin:0;padding:0;box-sizing:border-box}
html,body{margin:0;width:var(--W);height:var(--H);overflow:hidden;background:var(--bg1)}
body{font-family:'Mukta','Noto Sans Devanagari',sans-serif;color:var(--ink)}
.clip{position:absolute;inset:0;overflow:hidden}
.bg{position:absolute;inset:0;background:linear-gradient(160deg,var(--bg1),var(--bg2))}
.blob{position:absolute;border-radius:50%;filter:blur(calc(var(--u)*6));opacity:.55}
.b1{width:calc(var(--u)*70);height:calc(var(--u)*70);background:var(--accent);left:-18%;top:-10%;
    animation:drift var(--d) ease-in-out var(--t0) both}
.b2{width:calc(var(--u)*55);height:calc(var(--u)*55);background:var(--warm);right:-15%;bottom:-8%;opacity:.35;
    animation:drift2 var(--d) ease-in-out var(--t0) both}
.dots{position:absolute;inset:0;opacity:.18;background-image:radial-gradient(var(--primary) 1.5px,transparent 1.6px);
      background-size:calc(var(--u)*4) calc(var(--u)*4)}
@keyframes drift{from{transform:translate(0,0) scale(1)}to{transform:translate(8%,6%) scale(1.15)}}
@keyframes drift2{from{transform:translate(0,0) scale(1.1)}to{transform:translate(-6%,-8%) scale(.95)}}
@keyframes up{from{opacity:0;transform:translateY(calc(var(--u)*5))}to{opacity:1;transform:none}}
@keyframes pop{0%{opacity:0;transform:scale(.6)}70%{opacity:1;transform:scale(1.06)}100%{opacity:1;transform:scale(1)}}
@keyframes wipe{from{transform:scaleX(0)}to{transform:scaleX(1)}}
@keyframes grow{from{transform:scaleY(0)}to{transform:scaleY(1)}}
@keyframes slideL{from{opacity:0;transform:translateX(calc(var(--u)*-10))}to{opacity:1;transform:none}}
@keyframes slideR{from{opacity:0;transform:translateX(calc(var(--u)*10))}to{opacity:1;transform:none}}
@keyframes zoomout{from{transform:scale(1.06)}to{transform:scale(1)}}
@keyframes out{from{opacity:1}to{opacity:0}}
.a{animation-fill-mode:both;animation-timing-function:cubic-bezier(.2,.8,.2,1)}
.stage{position:absolute;inset:var(--pad);display:flex;flex-direction:column;justify-content:center;gap:calc(var(--u)*3);
       animation:zoomout var(--d) ease-out var(--t0) both}
.fit{overflow:hidden;flex-shrink:0}
.row .fit{flex:1 1 auto}
.kicker{display:inline-block;align-self:flex-start;background:var(--primary);color:var(--onp);font-weight:700;
        border-radius:999px;padding:calc(var(--u)*1) calc(var(--u)*3);font-size:calc(var(--u)*4.6)}
.title{font-weight:800;line-height:1.12;color:var(--ink)}
.sub{font-weight:500;line-height:1.3;color:var(--soft)}
.bar{height:calc(var(--u)*1);width:calc(var(--u)*18);background:var(--warm);border-radius:9px;transform-origin:left}
.card{background:var(--card);border-radius:calc(var(--u)*3);box-shadow:0 calc(var(--u)*1.5) calc(var(--u)*5) rgba(20,40,60,.16);
      padding:calc(var(--u)*3.2) calc(var(--u)*3.6)}
.row{display:flex;align-items:center;gap:calc(var(--u)*2.6)}
.num{flex:none;width:calc(var(--u)*9);height:calc(var(--u)*9);border-radius:50%;background:var(--primary);color:var(--onp);
     display:flex;align-items:center;justify-content:center;font-weight:800;font-size:calc(var(--u)*4.6)}
.tick{flex:none;width:calc(var(--u)*7);height:calc(var(--u)*7);border-radius:calc(var(--u)*2);background:var(--accent);
      display:flex;align-items:center;justify-content:center}
.tick svg{width:62%;height:62%}
.item{font-weight:700;line-height:1.2;flex:1}
.cols{display:flex;gap:calc(var(--u)*2.4);align-items:stretch;position:relative}
.col{flex:1;display:flex;flex-direction:column;gap:calc(var(--u)*1.6)}
.col h3{font-weight:800;text-align:center;padding:calc(var(--u)*1.6);border-radius:calc(var(--u)*2);color:var(--onp)}
.pt{font-weight:700;line-height:1.15;display:flex;align-items:center;justify-content:center;text-align:center;background:var(--card);border-radius:calc(var(--u)*2);padding:calc(var(--u)*2);
    box-shadow:0 calc(var(--u)*.6) calc(var(--u)*2) rgba(20,40,60,.12)}
.vs{position:absolute;left:50%;top:55%;transform:translate(-50%,-50%);width:calc(var(--u)*10);height:calc(var(--u)*10);
    border-radius:50%;background:var(--warm);color:#fff;font-weight:800;display:flex;align-items:center;justify-content:center;
    font-size:calc(var(--u)*4);box-shadow:0 0 0 calc(var(--u)*1) var(--bg1)}
.big{font-weight:800;line-height:1;color:var(--primary);font-size:calc(var(--u)*30)}
.bars{display:flex;align-items:flex-end;gap:calc(var(--u)*2.4);height:calc(var(--u)*34)}
.bcol{flex:1;display:flex;flex-direction:column;align-items:center;gap:calc(var(--u)*1);height:100%;justify-content:flex-end}
.bfill{width:100%;border-radius:calc(var(--u)*1.6) calc(var(--u)*1.6) 0 0;background:var(--accent);transform-origin:bottom}
.bfill.hi{background:var(--primary)}
.blab{font-weight:700;font-size:calc(var(--u)*3);text-align:center;line-height:1.1}
.bval{font-weight:800;font-size:calc(var(--u)*3.4);color:var(--ink)}
.q{font-weight:800;line-height:1.15}
.qmark{font-weight:800;color:var(--primary);font-size:calc(var(--u)*16);line-height:.8}
.ans{border-left:calc(var(--u)*1.2) solid var(--warm)}
.phone{align-self:center;width:calc(var(--u)*62);height:calc(var(--u)*110);border-radius:calc(var(--u)*8);
       background:#111820;padding:calc(var(--u)*2.2);box-shadow:0 calc(var(--u)*3) calc(var(--u)*9) rgba(0,0,0,.35)}
.screen{width:100%;height:100%;border-radius:calc(var(--u)*6);overflow:hidden;position:relative;
        background:linear-gradient(170deg,var(--accent),var(--primary));padding:calc(var(--u)*9) calc(var(--u)*3) calc(var(--u)*3);
        display:flex;flex-direction:column;gap:calc(var(--u)*2.2)}
.notch{position:absolute;top:calc(var(--u)*2);left:50%;transform:translateX(-50%);width:calc(var(--u)*18);height:calc(var(--u)*3.6);
       background:#111820;border-radius:999px}
.clock{color:#fff;font-weight:800;text-align:center;font-size:calc(var(--u)*13);line-height:1;margin-bottom:calc(var(--u)*2)}
.note{background:rgba(255,255,255,.93);border-radius:calc(var(--u)*3);padding:calc(var(--u)*2.2) calc(var(--u)*2.6);color:#1E2B38}
.note b{display:block;font-weight:800;font-size:calc(var(--u)*3.8);color:#4D667F}
.note span{display:block;font-weight:700;font-size:calc(var(--u)*5.2);line-height:1.2}
.follow{align-items:center;text-align:center}
.logo{width:calc(var(--u)*26);height:calc(var(--u)*26);border-radius:calc(var(--u)*6);background:var(--card);
      box-shadow:0 calc(var(--u)*1.5) calc(var(--u)*5) rgba(20,40,60,.2);display:flex;align-items:center;justify-content:center;overflow:hidden}
.logo img{width:80%;height:80%;object-fit:contain}
.btn{display:inline-flex;align-items:center;gap:calc(var(--u)*1.6);background:var(--primary);color:var(--onp);font-weight:800;
     border-radius:999px;padding:calc(var(--u)*2.6) calc(var(--u)*6);font-size:calc(var(--u)*6)}
.handle{font-weight:700;color:var(--soft);font-size:calc(var(--u)*6.5)}
"""

TICK = ('<svg viewBox="0 0 24 24"><path d="M5 12.5l4.2 4.2L19 7" fill="none" stroke="#fff" '
        'stroke-width="3.2" stroke-linecap="round" stroke-linejoin="round"/></svg>')

FIT_JS = """
<script>
// shrink each .fit box's font until its text fits (deterministic: runs once at load)
(function(){
  function fit(el){
    var max=parseFloat(el.dataset.max), min=parseFloat(el.dataset.min||max*0.45), s=max;
    el.style.fontSize=s+'px';
    // the limit is the box's own max-height / height (Devanagari marks may stick out of a line a
    // little, so clientHeight alone would shrink every text)
    var lim=parseFloat(el.style.maxHeight||el.style.height)||el.clientHeight, guard=0;
    el.style.overflow='visible';
    while((el.scrollHeight>lim+2||el.scrollWidth>el.clientWidth+2)&&s>min&&guard++<120){
      s-=Math.max(1,s*0.04); el.style.fontSize=s+'px';
    }
    el.style.overflow='hidden'; el.style.maxHeight=(lim+Math.ceil(s*0.35))+'px';
  }
  function all(){document.querySelectorAll('.fit').forEach(fit);}
  if(document.fonts&&document.fonts.ready){document.fonts.ready.then(all);} all();
})();
</script>
"""


def _a(name, at, dur=0.6):
    """class + style for an entrance at `at` seconds after the scene starts"""
    return f'class="a" style="animation-name:{name};animation-duration:{dur}s;animation-delay:calc(var(--t0) + {at:.2f}s)"'


def _fit(cls, text, max_px, h_px, at, anim="up", extra=""):
    return (f'<div class="fit {cls}" data-max="{max_px:.0f}" style="max-height:{h_px:.0f}px;font-size:{max_px:.0f}px;'
            f'animation-name:{anim};animation-duration:.6s;animation-delay:calc(var(--t0) + {at:.2f}s);'
            f'animation-fill-mode:both;animation-timing-function:cubic-bezier(.2,.8,.2,1){extra}">{esc(text)}</div>')


def _spread(n, dur, first=0.35, last_gap=0.9):
    """entrance times for n items spread over the scene, so they come as they are spoken"""
    if n <= 1:
        return [first]
    span = max(0.6, dur - first - last_gap)
    return [first + span * i / (n - 1) for i in range(n)]


def scene_html(design, f, W, H, dur, logo_src=None):
    u = min(W, H) / 100.0          # 1 unit = 1% of the short side
    vertical = H > W
    cw = W - 2 * 7 * u             # content width
    g = ""
    if design == "headline":
        g += f'<div {_a("pop", .15)} style="align-self:flex-start"><span class="kicker">{esc(cut(f.get("kicker"), LIMITS["kicker"]))}</span></div>' if f.get("kicker") else ""
        g += _fit("title", cut(f.get("title"), LIMITS["title"]), u * (15 if vertical else 11), H * (0.32 if vertical else 0.34), .35)
        g += f'<div class="bar a" style="animation-name:wipe;animation-duration:.7s;animation-delay:calc(var(--t0) + .8s)"></div>'
        if f.get("sub"):
            g += _fit("sub", cut(f.get("sub"), LIMITS["sub"]), u * 7, H * (0.16 if vertical else 0.2), 1.1)
    elif design in ("steps", "list"):
        items = [cut(x, LIMITS["item"]) for x in (f.get("items") or [])][:5] or ["…"]
        g += _fit("title", cut(f.get("title"), LIMITS["title"]), u * 10, H * (0.14 if vertical else 0.17), .2)
        times = _spread(len(items), dur, 0.7)
        box_h = (H * (0.56 if vertical else 0.55)) / max(3, len(items)) - u * 2.6
        for i, (it, t) in enumerate(zip(items, times)):
            badge = f'<div class="num">{i + 1}</div>' if design == "steps" else f'<div class="tick">{TICK}</div>'
            g += (f'<div class="card row a" style="animation-name:slideL;animation-duration:.55s;'
                  f'animation-delay:calc(var(--t0) + {t:.2f}s)">{badge}'
                  f'<div class="fit item" data-max="{u * 7.2:.0f}" style="max-height:{max(u * 8, box_h - u * 2):.0f}px">'
                  f'{esc(it)}</div></div>')
    elif design == "compare":
        L, R = f.get("left") or {}, f.get("right") or {}
        g += _fit("title", cut(f.get("title"), LIMITS["title"]), u * 9.5, H * (0.12 if vertical else 0.15), .2)
        col_h = H * (0.5 if vertical else 0.55)

        def col(side, data, color, anim, at):
            pts = [cut(p, LIMITS["point"]) for p in (data.get("points") or [])][:3]
            ph = (col_h - u * 14) / max(1, len(pts)) - u * 1.6
            s = (f'<div class="col a" style="animation-name:{anim};animation-duration:.6s;animation-delay:calc(var(--t0) + {at:.2f}s)">'
                 f'<h3 class="fit" data-max="{u * 7:.0f}" style="background:{color};max-height:{u * 14:.0f}px">'
                 f'{esc(cut(data.get("label"), LIMITS["label"]))}</h3>')
            for k, p in enumerate(pts):
                s += (f'<div class="pt fit a" data-max="{u * 7:.0f}" style="height:{ph:.0f}px;animation-name:up;'
                      f'animation-duration:.5s;animation-delay:calc(var(--t0) + {at + 0.35 + 0.3 * k:.2f}s)">{esc(p)}</div>')
            return s + "</div>"
        g += (f'<div class="cols" style="height:{col_h:.0f}px">' + col("l", L, "var(--soft)", "slideL", .5)
              + col("r", R, "var(--primary)", "slideR", max(.9, dur * 0.42))
              + f'<div class="vs a" style="animation-name:pop;animation-duration:.5s;animation-delay:calc(var(--t0) + .7s)">VS</div></div>')
    elif design == "number":
        bars = (f.get("bars") or [])[:5]
        g += _fit("title", cut(f.get("title"), LIMITS["title"]), u * 10, H * (0.12 if vertical else 0.14), .2)
        if bars:
            vals = [float(b.get("value") or 0) for b in bars]
            mx = max(vals) or 1
            hi = vals.index(max(vals))
            g += f'<div class="bars card">'
            for i, (b, v) in enumerate(zip(bars, vals)):
                t = 0.6 + 0.25 * i
                g += (f'<div class="bcol"><div class="bval a" style="animation-name:up;animation-duration:.4s;'
                      f'animation-delay:calc(var(--t0) + {t + .5:.2f}s)">{esc(cut(b.get("shown") or str(b.get("value")), 8))}</div>'
                      f'<div class="bfill a{" hi" if i == hi else ""}" style="height:{max(4, 100 * v / mx):.0f}%;animation-name:grow;'
                      f'animation-duration:.8s;animation-delay:calc(var(--t0) + {t:.2f}s)"></div>'
                      f'<div class="blab">{esc(cut(b.get("label"), 14))}</div></div>')
            g += "</div>"
        else:
            g += (f'<div {_a("pop", .45, .7)} style="display:flex;align-items:baseline;gap:{u * 2:.0f}px;flex-wrap:wrap">'
                  f'<span class="big">{esc(cut(f.get("value"), LIMITS["value"]))}</span>'
                  f'<span class="sub" style="font-size:{u * 6:.0f}px;font-weight:700">{esc(cut(f.get("unit"), LIMITS["unit"]))}</span></div>')
        if f.get("label"):
            g += _fit("sub", cut(f.get("label"), LIMITS["sub"]), u * 7, H * (0.16 if vertical else 0.18), 1.2)
    elif design == "qa":
        g += f'<div class="qmark a" style="animation-name:pop;animation-duration:.5s;animation-delay:calc(var(--t0) + .1s)">?</div>'
        g += _fit("q", cut(f.get("question"), LIMITS["question"]), u * 11, H * (0.26 if vertical else 0.24), .3)
        at = max(1.0, dur * 0.45)
        g += (f'<div class="card ans a" style="animation-name:up;animation-duration:.6s;animation-delay:calc(var(--t0) + {at:.2f}s)">'
              f'<div class="fit sub" data-max="{u * 7.4:.0f}" style="max-height:{H * (0.22 if vertical else 0.22):.0f}px;color:var(--ink);'
              f'font-weight:600">{esc(cut(f.get("answer"), LIMITS["answer"]))}</div></div>')
    elif design == "phone":
        lines = [cut(x, LIMITS["line"]) for x in (f.get("lines") or [])][:3]
        app = esc(cut(f.get("app") or "", LIMITS["app"]))
        notes = "".join(
            f'<div class="note a" style="animation-name:slideR;animation-duration:.5s;animation-delay:calc(var(--t0) + {t:.2f}s)">'
            f'<b>{app}</b><span>{esc(x)}</span></div>' for x, t in zip(lines, _spread(len(lines), dur, 0.7)))
        clock = esc(cut(f.get("time") or "", 8))
        scale = 1 if vertical else 0.62
        g += (f'<div class="phone a" style="animation-name:pop;animation-duration:.6s;animation-delay:calc(var(--t0) + .1s);'
              f'transform-origin:center;zoom:{scale}"><div class="screen"><div class="notch"></div>'
              f'{f"<div class=clock>{clock}</div>" if clock else ""}{notes}</div></div>')
        if f.get("title"):
            g = _fit("title", cut(f.get("title"), LIMITS["title"]), u * 9, H * 0.1, .2, extra=";text-align:center") + g
    elif design == "follow":
        logo = f'<div class="logo a" style="animation-name:pop;animation-duration:.6s;animation-delay:calc(var(--t0) + .1s)">' \
               + (f'<img src="{esc(logo_src)}"/>' if logo_src else "") + "</div>"
        g += logo
        g += _fit("title", cut(f.get("name"), LIMITS["name"]), u * 12, u * 16, .45, extra=";text-align:center;width:100%")
        if f.get("handle"):
            g += f'<div class="handle a" style="animation-name:up;animation-duration:.5s;animation-delay:calc(var(--t0) + .7s)">{esc(cut(f.get("handle"), LIMITS["handle"]))}</div>'
        g += (f'<div class="a" style="animation-name:pop;animation-duration:.6s;animation-delay:calc(var(--t0) + 1.0s)">'
              f'<span class="btn">{esc(cut(f.get("cta") or "Follow करें", LIMITS["cta"]))}</span></div>')
    stage_cls = "stage follow" if design == "follow" else "stage"
    return (f'<div class="bg"></div><div class="blob b1"></div><div class="blob b2"></div><div class="dots"></div>'
            f'<div class="{stage_cls}">{g}</div>')


def composition(scenes, W, H, theme="steel", logo_src=None):
    """One HTML page with every graphics scene at its own time (seconds from 0)."""
    t = THEMES.get(theme, THEMES["steel"])
    u = min(W, H) / 100.0
    vars_ = ";".join(f"--{k}:{v}" for k, v in t.items())
    total = max((s["start"] + s["dur"]) for s in scenes)
    body = []
    for i, s in enumerate(scenes):
        body.append(
            f'<div class="clip" id="s{i}" data-start="{s["start"]:.3f}" data-duration="{s["dur"]:.3f}" data-track-index="0" '
            f'style="--t0:0s;--d:{s["dur"]:.3f}s">'
            + scene_html(s["design"], s.get("fields") or {}, W, H, s["dur"], logo_src) + "</div>")
    return f"""<!doctype html>
<html lang="hi"><head><meta charset="UTF-8"/><meta name="viewport" content="width={W}, height={H}"/>
<style>{_fonts_css()}
:root{{--W:{W}px;--H:{H}px;--u:{u:.3f}px;--pad:{7 * u:.0f}px;{vars_}}}
{BASE_CSS}</style></head><body>
<div id="root" data-composition-id="main" data-start="0" data-duration="{total:.3f}" data-width="{W}" data-height="{H}">
{''.join(body)}
</div>
{FIT_JS}
</body></html>"""


def render(html, out, work, fps=30, quality="looks", files=None):
    """Render the page to an MP4 (no sound). files: {name in the page: local path} (e.g. the logo).
    Returns seconds taken."""
    proj = Path(work) / "gfx"
    if proj.exists():
        shutil.rmtree(proj)
    proj.mkdir(parents=True)
    shutil.copytree(HERE / "fonts", proj / "fonts")
    for name, src in (files or {}).items():
        shutil.copy(src, proj / name)
    (proj / "index.html").write_text(html, encoding="utf-8")
    (proj / "hyperframes.json").write_text(json.dumps({"paths": {"assets": "assets"}}), encoding="utf-8")
    env = {**os.environ, "HYPERFRAMES_NO_TELEMETRY": "1", "DO_NOT_TRACK": "1", "HYPERFRAMES_SKIP_SKILLS": "1"}
    t0 = time.time()
    cmd = ["npx", "--yes", "hyperframes@0.10.87", "render", str(proj), "-o", str(out), "--fps", str(fps),
           "--quality", quality, "--quiet"]
    r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=1800)
    if r.returncode != 0 or not Path(out).exists():
        raise RuntimeError("Graphics render failed: " + (r.stderr or r.stdout)[-400:])
    return time.time() - t0
