"""Frames: the vectors of multidim GridFunctions (stored time steps) as the
shown time of a function view, played through on request. Between two frames
the GPU blends their function data linearly."""

import math
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace

import ngsolve as ngs
from ngapp.components import *
from ngsolve_webgpu.animate import FrameBlend
from ngsolve_webgpu.cf import ComplexSettings, FunctionData

import cerbsim_ngapp_style as cb
from ..core.part import Binding, Layer

SPEEDS = (0.5, 1, 2, 5, 10, 25)   # stored steps per second
TICK = 1 / 60   # seconds between blended frames while playing
_CACHED = 4     # evaluated frames kept for the blend

# the shown frame is swapped into gf.vec while data is evaluated, views of
# one function must not interleave
_SWAP = threading.RLock()


def multidim_functions(*cfs):
    """The multidim GridFunctions in the trees of ``cfs``, each once."""
    found, seen = [], set()

    def crawl(f):
        if isinstance(f, ngs.GridFunction):
            if len(f.vecs) > 1:
                # python wrappers of one function differ, their vectors not
                key = f.vec.FV().NumPy().ctypes.data
                if key not in seen:
                    seen.add(key)
                    found.append(f)
        elif isinstance(f, ngs.CoefficientFunction):
            for c in f.data["childs"]:
                crawl(c)

    for cf in cfs:
        crawl(cf)
    return tuple(found)


class FrameData(FunctionData):
    """FunctionData evaluated at the frame ``frames`` shows; values picked
    between two frames are blended like the drawn data."""

    def __init__(self, frames, *args, **kwargs):
        self.frames = frames
        super().__init__(*args, **kwargs)

    def _create_data(self):
        with self.frames.shown():
            super()._create_data()

    def update(self, options):
        version = self.data_version
        super().update(options)
        if self.data_version != version:
            self.frames.data_changed()

    def evaluate(self, point):
        i, w = self.frames.shown_frame
        with self.frames.shown(i):
            a = super().evaluate(point)
        if not w or a is None:
            return a
        with self.frames.shown(i + 1):
            b = super().evaluate(point)
        return a if b is None else (1 - w) * a + w * b

    def compute_range(self, *args, **kwargs):
        with self.frames.shown():
            return super().compute_range(*args, **kwargs)

    def frame_arrays(self, frame):
        """``({"data_2d": .., "data_3d": ..}, data_version, (minval, maxval))``
        of ``frame``, evaluated like the data is now; empty if not evaluated yet."""
        with _SWAP:
            version = self.data_version
            if self.data_2d is None and self.data_3d is None:
                return {}, version, None
            keep = (self.data_2d, self.data_3d, self.minval, self.maxval, self.order)
            try:
                with self.frames.shown(frame):
                    FunctionData._create_data(self)
                return ({"data_2d": self.data_2d, "data_3d": self.data_3d}, version,
                        (self.minval, self.maxval))
            finally:
                self.data_2d, self.data_3d, self.minval, self.maxval, self.order = keep


class Frames(Layer):
    """``time`` runs over the indices of ``gf.vecs`` of the multidim
    GridFunctions the source draws, ``count`` is the number of frames. With
    ``interpolate`` a time between two frames shows their blend (computed on
    the GPU by a FrameBlend), else the frame below. Playing advances the time
    with ``speed`` stored steps per second; while playing, an autoscaled colormap
    only widens."""

    key = "frames"
    order = 1000   # after the renderers of the data it blends

    def __init__(self):
        super().__init__()
        self.time = Observable(0.0, "frame_time", converter=float)
        self.count = Observable(0, "frame_count")
        self.playing = Observable(False, "frames_playing")
        self.speed = self.observable("frames_speed", 2.0, converter=float)
        self.loop = self.observable("frames_loop", True)
        self.interpolate = self.observable("frames_interpolate", True)
        self.gfs = ()
        self.blend = None
        self._shown = (0, 0.0)   # frame and weight of the next one
        self._slots = [None, None]
        self._cache = {}          # frame -> (arrays, versions, range of the field)
        self._lock = threading.RLock()
        self._thread = None
        self._prefetch = None
        self._reload = None

    def attach(self, view):
        super().attach(view)
        self.effect(self._push_time)
        self.effect(self._push_interpolate)
        self.effect(self._push_playing)

    def applies(self):
        return self.count.value > 1

    def build(self):
        if not self.interpolate.value:
            return []
        field, deformation = self.view.part("field"), self.view.part("deformation")
        datas = [field.data.value, field.vectors.value,
                 deformation.data.value if deformation is not None else None]
        datas = [d for i, d in enumerate(datas)
                 if isinstance(d, FrameData) and all(d is not e for e in datas[:i])]
        if not datas:
            return []
        with self._lock:
            self.blend = FrameBlend(datas)
            self._slots, self._cache = [None, None], {}
        return [self.blend]

    def set_functions(self, *cfs):
        self.gfs = multidim_functions(*cfs)
        with self._lock:
            self._cache = {}
        self.refresh()

    def refresh(self):
        """Count the frames again, a running script may have added some."""
        n = min((len(gf.vecs) for gf in self.gfs), default=0)
        with batch():
            self.count.value = n
            if untracked(lambda: self.time.value) > max(0, n - 1):
                self.time.value = float(max(0, n - 1))
        return n

    @property
    def shown_frame(self):
        return self._shown

    @contextmanager
    def shown(self, frame=None):
        """The GridFunctions hold ``frame`` (default: the shown one) in ``vec``
        (= ``vecs[0]``)."""
        if not self.gfs:
            yield
            return
        with _SWAP:
            i = self._shown[0] if frame is None else frame
            saved = []
            if i > 0:
                for gf in self.gfs:
                    if i < len(gf.vecs):
                        keep = gf.vec.CreateVector()
                        keep.data = gf.vec
                        saved.append((gf, keep))
                        gf.vec.data = gf.vecs[i]
            try:
                yield
            finally:
                for gf, keep in reversed(saved):
                    gf.vec.data = keep

    def step(self, delta):
        n = self.count.value
        if n:
            self.time.value = float((round(self.time.value) + delta) % n)

    # -- showing a time ---------------------------------------------------

    def _blending(self):
        return self.blend is not None and untracked(lambda: self.interpolate.value)

    def _push_time(self):
        t = self.time.value
        untracked(lambda: self._show(t))

    def _push_interpolate(self):
        self.interpolate.value
        with untracked():
            self.renderers.value   # the blend is built (or gone) before it is used
            if self.count.value < 2:
                return
            if not self.interpolate.value:
                self.time.value = float(round(self.time.value))
            # the drawn data holds the blend or misses the frame below the time
            self._shown = (-1, 0.0)
            self._show(self.time.value)

    def _show(self, t):
        n = self.count.value
        if n < 2:
            return
        t = min(max(t, 0.0), n - 1.0)
        with self._lock:
            if not self._blending():
                i = int(round(t))
                if self._shown != (i, 0.0):
                    self._shown = (i, 0.0)
                    self.view.redraw()
                return
            i = int(t)
            w = t - i if i < n - 1 else 0.0
            j = min(i, n - 2)
            if not self._load_pair(j):
                return
            self._shown = (i, w)
            blend = self.blend
            blend.set_weight(t - j if self._slots[0] == j else 1.0 - (t - j))
        self.view.render()

    def _versions(self):
        return tuple(d.data_version for d in self.blend.datas)

    @staticmethod
    def _evaluate(blend, k):
        results = [d.frame_arrays(k) for d in blend.datas]
        return [r[0] for r in results], tuple(r[1] for r in results), results[0][2]

    def _store(self, k, entry):
        self._cache[k] = entry
        for old in sorted(self._cache, key=lambda f: abs(f - k))[_CACHED:]:
            del self._cache[old]

    def _frame(self, k):
        """Arrays of frame k for the blend, from the cache if still fitting."""
        cached = self._cache.get(k)
        if cached is not None and cached[1] == self._versions():
            return cached
        entry = self._evaluate(self.blend, k)
        self._store(k, entry)
        return entry

    def _load_pair(self, j):
        """Frames j and j + 1 in the two slots of the blend."""
        blend, need = self.blend, (j, j + 1)
        for attempt in range(2):
            for k in need:
                if k not in self._slots:
                    slot = 0 if self._slots[0] not in need else 1
                    arrays, versions, _ = self._frame(k)
                    blend.load(slot, arrays, versions)
                    self._slots[slot] = k
            if blend.ready:
                return True
            self._slots = [None, None]   # evaluated again since: load anew
        return False

    def data_changed(self):
        """The drawn data was evaluated again (at the frame below the time):
        show the blend again."""
        if not self._blending() or not self._shown[1] or self.playing.value:
            return
        if self._reload is None or not self._reload.is_alive():
            self._reload = threading.Thread(
                target=lambda: self._show(self.time.value), daemon=True)
            self._reload.start()

    def _prefetch_frame(self, k):
        if k >= self.count.value or k in self._cache:
            return
        if self._prefetch is not None and self._prefetch.is_alive():
            return

        blend = self.blend

        def run():
            entry = self._evaluate(blend, k)   # not under the lock: ticks go on
            with self._lock:
                if self.blend is blend:
                    self._store(k, entry)
        self._prefetch = threading.Thread(target=run, daemon=True)
        self._prefetch.start()

    # -- playing ----------------------------------------------------------

    def _push_playing(self):
        if not self.playing.value or (self._thread is not None and self._thread.is_alive()):
            return
        self._thread = threading.Thread(target=self._play, daemon=True)
        self._thread.start()

    def _rendered(self, timeout):
        """Wait until the field shows the frame, so slow frames are not skipped."""
        data = self.view.part("field").data.value
        end = time.monotonic() + timeout
        while data is not None and data._timestamp < 0 and time.monotonic() < end:
            time.sleep(0.005)
        return data is not None and data._timestamp >= 0

    def _range(self, data, minmax):
        field = self.view.part("field")
        complex_ = self.view.part("complex")
        mode = complex_.mode.value if complex_ is not None and complex_.applies() else None
        mode = {"abs": ComplexSettings.ABS, "arg": ComplexSettings.ARG}.get(mode)
        values = SimpleNamespace(minval=minmax[0], maxval=minmax[1], is_complex=data.is_complex,
                                 num_components=data.num_components)
        component = field._shown_component()
        if component == -1 and data.num_components == 1:
            component = 0   # a scalar is drawn signed, not as its norm
        return FunctionData.value_range(values, component, mode)

    def _widen(self, colormap, ranges):
        lo = min(r[0] for r in ranges)
        hi = max(r[1] for r in ranges)
        if lo < colormap.min.value or hi > colormap.max.value:
            with batch():
                colormap.min.value = min(colormap.min.value, lo)
                colormap.max.value = max(colormap.max.value, hi)

    def _shown_ranges(self):
        """Value ranges of the field at the blended frames."""
        data = self.view.part("field").data.value
        if self.blend is None or not self.blend.datas or self.blend.datas[0] is not data:
            return []
        i, w = self._shown
        frames = (i, i + 1) if w else (i,)
        return [self._range(data, self._cache[k][2]) for k in frames
                if k in self._cache and self._cache[k][2] is not None]

    def _play(self):
        colormap = self.view.part("colormap")
        widen = colormap is not None and colormap.autoscale.value
        if widen:
            colormap.autoscale.value = False
        last = time.monotonic()
        while self.playing.value:
            start = time.monotonic()
            n = self.refresh()
            if n < 2:
                self.playing.value = False
                break
            if self._blending():
                # slow evaluations skip no frame: at most one frame per tick
                t = self.time.value + min(1.0, (start - last) * max(self.speed.value, 0.1))
                end = n - 1.0
            else:
                t = round(self.time.value) + 1.0
                end = float(n)
            last = start
            if t >= end:
                if not self.loop.value:
                    self.time.value = n - 1.0
                    self.playing.value = False
                    break
                t = t % end if self._blending() else 0.0
            self.time.value = t
            if self._blending():
                self._prefetch_frame(int(t) + 2)
                if widen:
                    self._widen(colormap, self._shown_ranges())
                time.sleep(max(0.0, TICK - (time.monotonic() - start)))
            else:
                data = self.view.part("field").data.value
                if self._rendered(1.0) and widen and data is not None:
                    self._widen(colormap, [self._range(data, (data.minval, data.maxval))])
                time.sleep(max(0.0, 1.0 / max(self.speed.value, 0.1)
                               - (time.monotonic() - start)))

    # -- contributions ----------------------------------------------------

    def overlays(self):
        return [self._bar()]

    def _bar(self):
        """Playback bar along the bottom edge, shown for more than one frame."""
        button = self.view.tool_button
        play = Div(QIcon(ui_name=computed(
            lambda: "mdi-pause" if self.playing.value else "mdi-play")),
            QTooltip("Play / pause  ·  t space"), ui_class=str(cb.vp_tool))
        play.on("click", lambda e=None: self.playing.toggle())
        slider = QSlider(ui_min=0, ui_max=computed(lambda: max(1, self.count.value - 1)),
                         ui_step=computed(lambda: 0.01 if self.interpolate.value else 1),
                         ui_model_value=self.time, ui_dense=True,
                         ui_style="width: calc(10 * var(--row));")

        def label():
            t, last = self.time.value, max(0, self.count.value - 1)
            return f"{t:.1f} / {last}" if self.interpolate.value else f"{round(t)} / {last}"
        shown = Div(computed(label), ui_class=str(cb.vc_o_val),
                    ui_style="min-width: calc(3 * var(--row));")
        speed = QSelect(ui_options=[{"label": f"{v} steps/s", "value": float(v)} for v in SPEEDS],
                        ui_model_value=self.speed, ui_emit_value=True, ui_map_options=True,
                        ui_dense=True, ui_options_dense=True, ui_borderless=True,
                        ui_style="font-size: var(--t-small);")
        speed = Div(speed, QTooltip("Playback speed: stored steps per second"))
        return Div(
            Div(QIcon(ui_name="mdi-filmstrip"), "Frame", ui_class=str(cb.vc_lab)),
            button("mdi-skip-previous", "Previous frame  ·  t left",
                   lambda: self.step(-1), dock=False),
            play,
            button("mdi-skip-next", "Next frame  ·  t right", lambda: self.step(1), dock=False),
            Div(slider, shown, ui_class=str(cb.vc_offset)),
            speed,
            button("mdi-chart-bell-curve-cumulative", "Interpolate between frames  ·  t i",
                   self.interpolate.toggle, active=self.interpolate, dock=False),
            button("mdi-repeat", "Loop", self.loop.toggle, active=self.loop, dock=False),
            ui_class=str(cb.vp_clip), ui_style="top: auto; bottom: var(--sp-5);",
            ui_hidden=computed(lambda: not self.applies()),
        )

    def dispose(self):
        self.playing.value = False
        super().dispose()

    def bindings(self):
        return [
            Binding("space", self.playing.toggle, "Play / pause frames", mode="t"),
            Binding("right", lambda: self.step(1), "Next frame", mode="t"),
            Binding("left", lambda: self.step(-1), "Previous frame", mode="t"),
            Binding("i", self.interpolate.toggle, "Interpolate between frames", mode="t"),
        ]
