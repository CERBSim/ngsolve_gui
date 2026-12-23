import itertools
import threading
import weakref

from ngsolve_webgpu import *
from webgpu.camera import Camera
from ngapp.components import Observable, batch, computed, creating_ui
from ngapp.state import default_scheduler
from ngapp.utils import is_pyodide

_uids = itertools.count(1)


class TabHandle:
    """What ``Draw`` returns: a tab whose component is built when first shown,
    or here on first use."""

    def __init__(self, app_data, uid):
        self._app_data = app_data
        self._uid = uid

    def __getattr__(self, name):
        comp = self._app_data.component(self._uid)
        if comp is None:
            raise AttributeError(name)
        return getattr(comp, name)


class AppData:
    """Workspace (tabs, active tab) and the services shared by all tabs: GPU
    cache, shared cameras, global clipping.

    ``tabs`` holds the records (name, title, type, icon, uid); a tab drawn
    again under its name gets a new uid. ``shown`` follows ``active``, after
    a short delay for Draw calls, so a burst of them mounts only the last tab.
    Components are built when first shown; while no script runs, the others
    are built and their data computed in the background (``prefetch``).
    """

    def __init__(self):
        self.tabs = Observable((), "tabs")
        self.active = Observable(None, "active_tab")
        self.shown = Observable(None, "shown_tab")
        self.current = computed(lambda: self._record(self.shown.value), "current_tab")
        self._components = {}   # uid -> component
        self._saved = {}        # uid -> saved data of a loaded tab, built when shown
        self._pending = {}      # uid -> (factory, data) of a drawn tab, built when shown
        self._build_lock = threading.RLock()
        self._flags_lock = threading.Lock()
        self._scripts = 0
        self._prefetching = False
        self._prefetch_again = False
        self._settings = {}     # settings of the tab under construction
        self._timer = None
        self._timer_lock = threading.Lock()
        self._clipping = Clipping()
        self._cameras = {}
        from .workspace import Workspace

        self.workspace = Workspace()

    @property
    def clipping(self):
        return self._clipping

    # -- workspace --------------------------------------------------------

    def _record(self, name):
        for t in self.tabs.value:
            if t["name"] == name:
                return t
        return None

    def get_tab(self, name):
        return self._record(name)

    def component(self, uid):
        """The component of a tab, built on first use."""
        comp = self._components.get(uid)
        if comp is not None:
            return comp
        with self._build_lock:
            comp = self._components.get(uid)
            if comp is not None:
                return comp
            rec = next((t for t in self.tabs.value if t["uid"] == uid), None)
            if rec is None:
                return None
            if uid in self._pending:
                factory = self._pending[uid][0]
            else:
                from .registry import get_component_info

                cls = get_component_info(rec["type"])["cls"]
                saved = self._saved.get(uid, {})
                factory = lambda: cls(rec["name"], saved.get("data", {}), app_data=self)
                self._settings = saved.get("settings", {})
            try:
                with creating_ui():
                    comp = factory()
            except Exception as e:
                import traceback

                traceback.print_exc()
                from ngapp.components import Div

                comp = Div(f"Could not show {rec['title']}: {e}")
            finally:
                self._settings = {}
            self._pending.pop(uid, None)
            self._saved.pop(uid, None)
            self._components[uid] = comp
        return comp

    def saved_settings(self):
        """Settings saved for the tab being built (empty for a new tab)."""
        return self._settings

    @property
    def active_component(self):
        rec = self.current.value
        return self.component(rec["uid"]) if rec is not None else None

    def select(self, name):
        self._cancel_timer()
        with batch():
            self.active.value = name
            self.shown.value = name

    def add_tab(self, title: str, cls: type, *args, **kwargs):
        """Add a tab and build its component now."""
        return self.component(self.draw_tab(title, cls, *args, **kwargs)._uid)

    def draw_tab(self, title: str, cls: type, *args, **kwargs):
        """Add a tab, its component ``cls(name, *args, **kwargs)`` is built when
        it is first shown or used."""
        from .registry import get_registry

        name = title.lower().replace(" ", "_")
        type_key, icon = "unknown", "mdi-vector-triangle"
        for key, info in get_registry().items():
            if info["cls"] is cls:
                type_key, icon = key, info["icon"]
                break
        rec = {"name": name, "title": title, "type": type_key, "icon": icon,
               "uid": next(_uids)}
        data = args[0] if args and isinstance(args[0], dict) else {}
        self._pending[rec["uid"]] = (lambda: cls(name, *args, **kwargs), data)
        tabs = [t for t in self.tabs.value if t["name"] != name] + [rec]
        self._drop_unused(tabs)
        with batch():
            self.tabs.value = tuple(tabs)
            self.active.value = name
        self._schedule_shown()
        if not self._scripts:
            self.prefetch()
        return TabHandle(self, rec["uid"])

    def delete_tab(self, name):
        tabs = [t for t in self.tabs.value if t["name"] != name]
        self._drop_unused(tabs)
        active = self.active.value
        if active == name or self._record(active) is None:
            active = tabs[0]["name"] if tabs else None
        with batch():
            self.tabs.value = tuple(tabs)
            self.select(active)

    def rename_tab(self, name, title):
        self.tabs.value = tuple(
            dict(t, title=title) if t["name"] == name else t for t in self.tabs.value)

    def _drop_unused(self, tabs):
        uids = {t["uid"] for t in tabs}
        for uid in [u for u in self._pending if u not in uids]:
            del self._pending[uid]
        for uid in [u for u in self._components if u not in uids]:
            comp = self._components.pop(uid)
            if hasattr(comp, "dispose"):
                comp.dispose()

    def _schedule_shown(self, delay=0.1):
        self._cancel_timer()
        with self._timer_lock:
            self._timer = default_scheduler().call_later(delay, self._show_active)

    def _cancel_timer(self):
        with self._timer_lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None

    def _show_active(self):
        with self._timer_lock:
            self._timer = None
        self.shown.value = self.active.value

    # -- persistence ------------------------------------------------------

    def get_save_data(self):
        from ngapp.observable import snapshot

        tabs = []
        for rec in self.tabs.value:
            comp = self._components.get(rec["uid"])
            if comp is not None:
                settings = comp.saved_state() if hasattr(comp, "saved_state") else snapshot(comp)
                saved = {"data": getattr(comp, "data", {}), "settings": settings}
            elif rec["uid"] in self._pending:
                saved = {"data": self._pending[rec["uid"]][1], "settings": {}}
            else:
                saved = self._saved.get(rec["uid"], {})
            tabs.append((rec, saved))
        return {"tabs": tabs, "active": self.active.value}

    def load_save_data(self, data):
        recs = []
        self._components.clear()
        self._saved.clear()
        self._pending.clear()
        for rec, saved in data["tabs"]:
            rec = dict(rec, uid=next(_uids))
            self._saved[rec["uid"]] = saved
            recs.append(rec)
        with batch():
            self.tabs.value = tuple(recs)
            self.select(data.get("active"))

    # -- background builds ------------------------------------------------

    def script_started(self):
        """No prefetch while a script runs, it would compete with it. Call
        ``script_done`` with the Event set at its end (None: ended already)."""
        with self._flags_lock:
            self._scripts += 1

    def script_done(self, done=None):
        def finish():
            if done is not None:
                done.wait()
            with self._flags_lock:
                self._scripts -= 1
            self.prefetch()
        if done is None:
            finish()
        else:
            threading.Thread(target=finish, daemon=True, name="script-watch").start()

    def prefetch(self):
        """Build the components of the tabs and compute their data in the
        background, newest tab first, in steps that give way to scene builds.
        Pyodide has no threads, there tabs are built when shown."""
        if is_pyodide():
            return
        with self._flags_lock:
            self._prefetch_again = True
            if self._prefetching:
                return
            self._prefetching = True
        threading.Thread(target=self._prefetch_loop, daemon=True, name="prefetch").start()

    def _prefetch_loop(self):
        from ngapp.components.visualization import run_when_idle

        while True:
            with self._flags_lock:
                if not self._prefetch_again or self._scripts:
                    self._prefetching = False
                    return
                self._prefetch_again = False
            for rec in reversed(self.tabs.value):
                if self._scripts or self._record(rec["name"]) is not rec:
                    continue
                try:
                    comp = run_when_idle(lambda: self.component(rec["uid"]))
                    if hasattr(comp, "prefetch"):
                        comp.prefetch(run_when_idle)
                except Exception:
                    import traceback

                    traceback.print_exc()

    # -- shared services --------------------------------------------------

    def get_shared_camera(self, group):
        """Camera shared by all views of the same mesh/geometry.

        *group* is the object identifying the sharing group (a geometry, or a
        mesh without one); ``None`` means "no sharing". Returns
        ``(camera, is_new)`` - with *is_new* True the caller owns the initial
        fit, otherwise it adopts the view the group already has.
        """
        if group is None:
            return Camera(), True
        key = id(group)
        entry = self._cameras.get(key)
        if entry is not None:
            return entry[1], False
        camera = Camera()
        try:
            ref = weakref.ref(group, lambda _r, k=key: self._cameras.pop(k, None))
        except TypeError:
            ref = group          # not weak-referenceable: hold it instead
        self._cameras[key] = [ref, camera]
        return camera, True

    def set_needs_redraw(self):
        for comp in list(self._components.values()):
            scene = getattr(comp, "scene", None)  # PlotComponent has no scene
            if scene is None:
                continue
            for obj in getattr(scene, "render_objects", []):
                obj.set_needs_update()
