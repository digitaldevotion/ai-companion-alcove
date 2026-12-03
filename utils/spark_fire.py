#!/usr/bin/env python3
"""Flame engine for Alcove Spark's grand finale.

A spark falls onto a pair of logs, ignites, and grows into a roaring fire
with drifting embers. Standard library only.

How it looks as good as text can:
  * Every terminal cell is two stacked "pixels" (the upper-half-block
    character with a foreground AND a background colour), doubling the
    vertical resolution.
  * The flame is a heat-diffusion fire (the classic "demoscene" cellular
    automaton) with per-column cooling waves, wind sway, and a gaussian heat
    source, so it licks and tapers like a real flame.
  * 24-bit colour where the terminal supports it, otherwise the nearest
    colours of the xterm 256 palette.

The engine is deliberately free of any I/O: `Scene` simulates, and
`Scene.frame_rows()` returns the finished screen rows as strings.
"""

import math
import os
import random

# ============================================================
# Palette
# ============================================================

N_HEAT = 56                    # heat levels 0..55; 0 is "nothing" (black)
_STOPS = [                     # no white anywhere: the core is pale gold
    (0.00, (0, 0, 0)), (0.07, (38, 0, 0)), (0.20, (112, 8, 0)),
    (0.35, (192, 32, 0)), (0.50, (236, 78, 4)), (0.65, (255, 134, 10)),
    (0.80, (255, 188, 32)), (0.92, (255, 226, 72)), (1.00, (255, 242, 140)),
]


def _heat_rgb(level):
    t = level / (N_HEAT - 1)
    for (t0, c0), (t1, c1) in zip(_STOPS, _STOPS[1:]):
        if t <= t1:
            k = (t - t0) / (t1 - t0)
            return tuple(int(round(a + (b - a) * k)) for a, b in zip(c0, c1))
    return _STOPS[-1][1]


HEAT_RGB = [_heat_rgb(i) for i in range(N_HEAT)]
HEAT_RGB[0] = (0, 0, 0)
LOG_BASE = N_HEAT                                  # log shades, dark -> lit
LOG_RGB = [(30, 18, 11), (52, 31, 18), (84, 52, 27), (128, 80, 36)]
PAL_RGB = HEAT_RGB + LOG_RGB


def _nearest_256(rgb):
    steps = (0, 95, 135, 175, 215, 255)
    best, best_d = 16, 1 << 30
    cands = [(16 + 36 * r + 6 * g + b, (steps[r], steps[g], steps[b]))
             for r in range(6) for g in range(6) for b in range(6)]
    cands += [(232 + i, (8 + 10 * i,) * 3) for i in range(24)]
    for idx, c in cands:
        d = sum((x - y) ** 2 for x, y in zip(rgb, c))
        if d < best_d:
            best, best_d = idx, d
    return best


def supports_truecolor():
    forced = os.environ.get("ALCOVE_TRUECOLOR")
    if forced is not None:
        return forced.strip().lower() not in ("0", "false", "no", "")
    if os.environ.get("COLORTERM", "").lower() in ("truecolor", "24bit"):
        return True
    if os.name == "nt":
        return bool(os.environ.get("WT_SESSION"))
    return os.environ.get("TERM_PROGRAM", "") in (
        "iTerm.app", "WezTerm", "vscode", "ghostty", "Hyper")


def build_escapes(truecolor):
    """Per-level foreground / background escape sequences."""
    fg, bg = [], []
    for rgb in PAL_RGB:
        if truecolor:
            fg.append("\x1b[38;2;%d;%d;%dm" % rgb)
            bg.append("\x1b[48;2;%d;%d;%dm" % rgb)
        else:
            i = _nearest_256(rgb)
            fg.append("\x1b[38;5;%dm" % i)
            bg.append("\x1b[48;5;%dm" % i)
    return fg, bg


# Ember glyph colours (256-colour codes), hottest first.
EMBER_CODES = ["1;38;5;228", "1;38;5;226", "38;5;220", "38;5;214",
               "38;5;208", "38;5;202", "38;5;196", "38;5;160", "38;5;124"]


# ============================================================
# The fire grid
# ============================================================

class Fire:
    """Heat grid W x H "pixels" (H is twice the number of text rows)."""

    def __init__(self, width, height, rng):
        self.W, self.H, self.rng = width, height, rng
        self.px = [[0] * width for _ in range(height)]
        # How fast heat dies per pixel climbed: the flame's core should
        # reach roughly 85% of the grid height and then fade out.
        self.base_decay = 2 * (N_HEAT / (1.6 * height)) + 1
        self.logs = self._build_logs()

    # -- simulation ------------------------------------------------
    def step(self, t, ig):
        """Advance one tick. ig = ignition 0..1 (flame size / strength)."""
        W, H, px, rnd = self.W, self.H, self.px, self.rng.random
        cx = (W - 1) / 2.0

        # Heat source along the bottom row: a gaussian that widens as the
        # fire grows, with a little wandering and per-column shimmer.
        bottom = px[H - 1]
        amp = ig * (0.93 + 0.07 * math.sin(t * 3.3) + 0.04 * math.sin(t * 9.1))
        sigma = max(0.8, W * 0.10 * (0.2 + 0.8 * ig))
        centre = cx + 2.0 * math.sin(t * 1.1) * ig
        for x in range(W):
            if amp <= 0.01:
                bottom[x] = 0
                continue
            g = math.exp(-0.5 * ((x - centre) / sigma) ** 2)
            v = (N_HEAT - 1) * amp * g * (0.82 + 0.18 * rnd())
            bottom[x] = int(v)

        # Cooling: travelling waves per column make separate tongues.
        dm = []
        for x in range(W):
            wave = 0.5 + 0.5 * math.sin(x * 0.42 + t * 4.3) * \
                math.cos(x * 0.17 - t * 2.1)
            dm.append(self.base_decay * (0.55 + 0.9 * wave))

        sway = 0.55 * math.sin(t * 1.35) + 0.30 * math.sin(t * 3.7 + 1.0)
        last = W - 1
        for y in range(1, H):
            row, up = px[y], px[y - 1]
            lift = 1.0 - y / H                      # more sway near the top
            bias = sway * lift * 0.55
            for x in range(W):
                v = row[x]
                if v:
                    d = int(rnd() * dm[x])
                    nx = x + int(rnd() * 3 + bias + 2.0) - 2
                    if nx < 0:
                        nx = 0
                    elif nx > last:
                        nx = last
                    v -= d
                    up[nx] = v if v > 0 else 0
                else:
                    up[x] = 0

    # -- logs ------------------------------------------------------
    def _build_logs(self):
        """Two logs in a shallow V, as (x, y, shade_row, frac) tuples."""
        W, H = self.W, self.H
        cx = (W - 1) / 2.0
        half = 0.40 * W
        rise = max(2, min(7, int(H * 0.17)))
        thick = 3
        out = []
        for side in (-1, 1):
            for dx in range(2, int(half)):
                frac = dx / half
                top = H - thick - int(round(rise * frac))
                for k in range(thick):
                    if dx >= int(half) - 2 and k != 1:
                        continue                         # rounded log end
                    out.append((int(round(cx + side * (dx + 0.5))),
                                top + k, k, frac))
        return out

    def draw_logs(self, disp_rows, t, ig):
        """Overlay lit logs onto the display rows (never the sim grid)."""
        for x, y, k, frac in self.logs:
            if not (0 <= x < self.W and 0 <= y < self.H):
                continue
            lit = ig * (1.05 - 0.8 * frac) * (1.0 - 0.38 * k)
            level = LOG_BASE + max(0, min(3, int(lit * 4.0)))
            if k == 0 and ig > 0.05:
                n = 0.5 + 0.5 * math.sin(x * 2.3 + t * 7.0) * \
                    math.sin(x * 0.7 - t * 3.1)
                if n * ig * (1.2 - frac) > 0.42:
                    level = int(N_HEAT * (0.22 + 0.5 * n * ig))
            disp_rows[y][x] = level


# ============================================================
# The scene: logs + falling spark + fire + embers + glyph layer
# ============================================================

class Scene:
    SPARK_START = 0.5      # seconds before the spark begins to fall
    FALL_TIME = 1.1
    GROW_TIME = 3.4

    def __init__(self, cols, rows, fire_rows, rng=None):
        self.rng = rng or random.Random()
        self.cols, self.rows, self.F = cols, rows, fire_rows
        self.Fw = max(20, min(cols, 72))
        self.fx0 = (cols - self.Fw) // 2
        self.upper = rows - fire_rows                  # text rows above fire
        self.fy0 = 2 * self.upper                      # fire's top, in px
        self.fire = Fire(self.Fw, 2 * fire_rows, self.rng)
        self.t = 0.0
        self.ig = 0.0
        self.landed = False
        self.parts = []          # [x, y, vx, vy, life, maxlife, phase, kind, g]
        self._emit = 0.0
        self.events = []         # one-shot cues for the caller: "fall", "land"
        self._fell = False

    # -- helpers ---------------------------------------------------
    @property
    def land_time(self):
        return self.SPARK_START + self.FALL_TIME

    @property
    def cx(self):
        return self.cols / 2.0

    def _land_y(self):
        return self.fy0 + self.fire.H - 5

    def _spawn(self, x, y, vx, vy, life, kind, g=0.0):
        self.parts.append([x, y, vx, vy, life, life,
                           self.rng.random() * 6.28, kind, g])

    # -- update ----------------------------------------------------
    def update(self, dt):
        rng = self.rng
        self.t += dt
        t = self.t

        if t >= self.SPARK_START and not self._fell:
            self._fell = True
            self.events.append("fall")

        # the falling spark
        if self.SPARK_START <= t < self.land_time:
            u = (t - self.SPARK_START) / self.FALL_TIME
            x = self.cx + 9.0 * (1.0 - u) * math.sin(u * 7.0)
            y = self._land_y() * (u * u)
            self._spawn(x, y, 0, 0, dt * 1.6, "head")
            self._spawn(x + rng.uniform(-.6, .6), y - 1, 0, 0, 0.55, "trail")
        elif t >= self.land_time and not self.landed:
            self.landed = True
            self.events.append("land")
            x, y = self.cx, self._land_y()
            for _ in range(26):
                ang = rng.uniform(math.pi * 1.08, math.pi * 1.92)
                sp = rng.uniform(12, 46)
                self._spawn(x, y, math.cos(ang) * sp * 0.8,
                            math.sin(ang) * sp, rng.uniform(0.7, 1.7),
                            "burst", g=34.0)

        # ignition ramp
        if self.landed:
            u = min(1.0, (t - self.land_time) / self.GROW_TIME)
            self.ig = 0.05 + 0.95 * (u * u * (3 - 2 * u))
        else:
            self.ig = 0.0
        self.fire.step(t, self.ig)

        # rising embers
        if self.ig > 0.15:
            self._emit += dt * 16.0 * self.ig
            while self._emit >= 1.0:
                self._emit -= 1.0
                x = self.cx + rng.gauss(0, self.Fw * 0.07 * self.ig)
                y = self.fy0 + self.fire.H * rng.uniform(0.35, 0.8)
                self._spawn(x, y, rng.uniform(-2.0, 2.0),
                            -rng.uniform(5.0, 15.0), rng.uniform(1.6, 4.2),
                            "ember")

        keep = []
        for p in self.parts:
            p[4] -= dt
            if p[4] <= 0:
                continue
            p[0] += (p[2] + math.sin(t * 2.6 + p[6]) * 2.2
                     * (p[7] == "ember")) * dt
            p[1] += p[3] * dt
            p[3] += p[8] * dt
            if p[7] == "burst" and p[1] > self._land_y() + 3:
                continue
            if p[1] < 0 or not (0 <= p[0] < self.cols):
                continue
            keep.append(p)
        self.parts = keep

    # -- drawing ---------------------------------------------------
    def level_for(self, p):
        frac = max(0.0, p[4] / p[5])
        if p[7] == "head":
            return N_HEAT - 1
        return max(1, int(N_HEAT * (0.18 + 0.8 * frac)))

    def glyph_for(self, p):
        """(char, sgr) for a particle drawn in the text area above the fire."""
        frac = max(0.0, p[4] / p[5])
        code = EMBER_CODES[min(len(EMBER_CODES) - 1,
                               int((1.0 - frac) * len(EMBER_CODES)))]
        if p[7] == "head":
            return "✦", "1;38;5;229"
        if p[7] == "trail":
            return "·", code
        ch = "✦" if frac > 0.78 else "*" if frac > 0.5 else \
            "•" if frac > 0.28 else "·"
        return ch, code

    def display(self):
        """Fire-grid rows with logs and embers composited on top."""
        fire = self.fire
        # Soften the grain: a light 1-2-1 blur sideways, plus a touch of the
        # row below (heat rises, so this adds a little vertical continuity).
        px, W = fire.px, fire.W
        disp = []
        for y, r in enumerate(px):
            nxt = px[y + 1] if y + 1 < fire.H else r
            a = [0] + r + [0]
            disp.append([((((a[x] + 2 * a[x + 1] + a[x + 2]) >> 2) * 3
                           + nxt[x]) >> 2) for x in range(W)])

        fire.draw_logs(disp, self.t, self.ig)
        for p in self.parts:
            gx, gy = int(p[0]) - self.fx0, int(p[1]) - self.fy0
            if 0 <= gx < fire.W and 0 <= gy < fire.H:
                row = disp[gy]
                lv = self.level_for(p)
                if lv > row[gx]:
                    row[gx] = lv
        return disp

    def upper_particles(self):
        """Particles living above the fire: [(row, col, char, sgr)]."""
        out = []
        for p in self.parts:
            if p[1] >= self.fy0:
                continue
            ch, code = self.glyph_for(p)
            out.append((int(p[1]) // 2, int(p[0]), ch, code))
        return out


# ============================================================
# Serialising to terminal rows
# ============================================================

class Renderer:
    def __init__(self, truecolor):
        self.truecolor = truecolor
        self.fg, self.bg = build_escapes(truecolor)
        self.black = self.bg[0]

    def fire_row(self, scene, disp, r):
        """One text row of the fire (two pixel rows) -> escape string."""
        fg, bg = self.fg, self.bg
        top, bot = disp[2 * r], disp[2 * r + 1]
        parts = ["\x1b[0m", self.black, " " * scene.fx0]
        cur_fg, cur_bg = None, 0
        for x in range(scene.Fw):
            t, b = top[x], bot[x]
            if t == b:
                if b != cur_bg:
                    parts.append(bg[b])
                    cur_bg = b
                parts.append(" ")
            else:
                if t != cur_fg:
                    parts.append(fg[t])
                    cur_fg = t
                if b != cur_bg:
                    parts.append(bg[b])
                    cur_bg = b
                parts.append("▀")
        if cur_bg != 0:
            parts.append(self.black)
        parts.append(" " * (scene.cols - scene.fx0 - scene.Fw))
        return "".join(parts)

    def glyph_row(self, cells):
        """cells: list of (char, sgr) -> escape string on a black ground."""
        parts = ["\x1b[0m", self.black]
        cur = ""
        for ch, code in cells:
            if code != cur:
                parts.append("\x1b[0m" + self.black +
                             ("\x1b[%sm" % code if code else ""))
                cur = code
            parts.append(ch)
        return "".join(parts)
