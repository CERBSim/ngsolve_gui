"""View core without a browser."""

import ast
import subprocess
import sys
from pathlib import Path

from ngapp.test_utils import mount, standalone_app_test

import ngsolve_gui.view.core as core
from ngsolve_gui.view.core import Raw, Viewport
from ngsolve_gui.view.core.tools.clipping import ClippingTools


class _Renderer:
    active = True

    def get_bounding_box(self):
        return ((0, 0, 0), (1, 1, 1))


@standalone_app_test
def test_new_scene_gets_the_input_handlers():
    # each draw creates a new scene with its own input handler
    view = Viewport()
    raw = Raw()
    view.add(raw, ClippingTools())
    mount(view)
    raw.set([_Renderer()])
    first = view.scene
    raw.set([_Renderer()])
    assert view.scene is not first
    assert {"dblclick", "drag", "wheel"} <= set(view.scene.input_handler._callbacks)


@standalone_app_test
def test_drawn_tabs_are_built_on_use_and_after_the_script():
    import time

    from ngsolve_gui.app_data import AppData

    built = []

    class Tab:
        def __init__(self, name, data, app_data):
            built.append(name)
            self.data = data

    app_data = AppData()
    app_data.script_started()
    first = app_data.draw_tab("a", Tab, {"x": 1}, app_data)
    app_data.draw_tab("b", Tab, {"x": 2}, app_data)
    assert built == []
    assert app_data.get_save_data()["tabs"][0][1]["data"] == {"x": 1}
    assert first.data == {"x": 1} and built == ["a"]
    app_data.script_done()
    for _ in range(100):
        if built == ["a", "b"]:
            break
        time.sleep(0.05)
    assert built == ["a", "b"]


def _imports(root):
    """(path, absolute module) of every import below ``root``."""
    for path in root.rglob("*.py"):
        package = ".".join(path.relative_to(root.parents[1]).parent.parts)
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                for a in node.names:
                    yield path, a.name
            elif isinstance(node, ast.ImportFrom):
                base = package.split(".")[:len(package.split(".")) - node.level + 1] if node.level else []
                yield path, ".".join(base + ([node.module] if node.module else []))


def test_core_imports_no_ngsolve_and_no_app():
    view = Path(core.__file__).parents[1]
    for path, name in _imports(view):
        # the view toolkit does not reach into the GUI shell
        assert not name.startswith("ngsolve_gui.") or name.startswith("ngsolve_gui.view"), (path, name)
        if "core" in path.relative_to(view).parts:
            assert name.split(".")[0] not in ("ngsolve", "netgen"), (path, name)
    code = ("import sys, ngsolve_gui.view.core\n"
            "bad = [m for m in ('ngsolve_gui.app', 'ngsolve_gui.app_data',"
            " 'ngsolve_gui.file_loader') if m in sys.modules]\n"
            "assert not bad, bad")
    subprocess.run([sys.executable, "-c", code], check=True)


@standalone_app_test
def test_mesh_view_rebuilds_once_and_keeps_regions():
    from netgen.occ import Box, Glue, OCCGeometry, Pnt
    from ngsolve import Mesh

    from ngsolve_gui.app_data import AppData
    from ngsolve_gui.mesh import MeshComponent

    left, right = Box(Pnt(0, 0, 0), Pnt(1, 1, 1)), Box(Pnt(1, 0, 0), Pnt(2, 1, 1))
    left.mat("left")
    right.mat("right")
    mesh = Mesh(OCCGeometry(Glue([left, right])).GenerateMesh(maxh=0.5))
    app_data = AppData()
    tab = app_data.add_tab("m", MeshComponent, {"obj": mesh}, app_data)
    mount(tab)
    tab.ensure_drawn()
    view = tab.view
    view.part("regions").set_region_visible("left", False)
    draws = view.draws
    view.part("elements3d").visible.value = True
    assert view.draws == draws + 1
    drawn = [r for r in view.scene_objects.value if hasattr(r, "region_visibility")]
    assert drawn and all(r.region_visibility is view.part("regions").visibility for r in drawn)

    # element filters use the bits of the visibility buffer, not own buffers
    el3d = view.part("elements3d")
    renderer = el3d.renderer
    tab.set_quality_threshold(0.0)
    assert view.part("regions").visibility.element_counts == (0, mesh.ne)
    assert el3d.renderer is not renderer and el3d.renderer.data is view.part("mesh").base_data
    renderer, draws = el3d.renderer, view.draws
    tab.set_quality_threshold(1e9)
    assert el3d.renderer is renderer and view.draws == draws


@standalone_app_test
def test_function_retarget_changes_bindings_without_remount():
    from ngsolve import CF, Mesh, unit_square, x, y

    from ngsolve_gui.app_data import AppData
    from ngsolve_gui.function import FunctionComponent

    mesh = Mesh(unit_square.GenerateMesh(maxh=0.3))
    app_data = AppData()
    tab = app_data.add_tab("f", FunctionComponent, {"obj": x, "mesh": mesh}, app_data)
    fe = mount(tab)
    tab.ensure_drawn()
    view, surface = tab.view, tab.view.part("surface").renderer

    def modes():
        return {t for t, _, _ in tab.get_keybindings()["modes"]}

    assert "d" in modes() and "x" not in modes()
    draws = view.draws
    tab.set_cf(CF((x, 1j * y)))
    assert view.draws == draws + 1 and view._index in fe.mounted
    assert "x" in modes() and "d" not in modes()
    assert view.part("surface").renderer is not surface


@standalone_app_test
def test_function_derived_quantities():
    import numpy as np
    from ngsolve import CF, Mesh, unit_cube, x, y, z

    from ngsolve_gui.app_data import AppData
    from ngsolve_gui.function import FunctionComponent

    mesh = Mesh(unit_cube.GenerateMesh(maxh=0.5))
    app_data = AppData()
    tensor = CF((x, y, 0, y, y, 0, 0, 0, z), dims=(3, 3))
    tab = app_data.add_tab("t", FunctionComponent, {"obj": tensor, "mesh": mesh}, app_data)
    mount(tab)
    tab.ensure_drawn()
    field = tab.view.part("field")
    assert "von Mises" in field.quantities.value and field.labels[1] == "xy"
    p = (0.3, 0.8, 0.5)
    lam = np.linalg.eigvalsh(np.array([[p[0], p[1], 0], [p[1], p[1], 0], [0, 0, p[2]]]))
    for name, value in (("λ max", lam[2]), ("λ mid", lam[1]), ("λ min", lam[0]),
                        ("max shear", (lam[2] - lam[0]) / 2),
                        ("von Mises", np.sqrt(((lam[0] - lam[1]) ** 2 + (lam[1] - lam[2]) ** 2
                                               + (lam[2] - lam[0]) ** 2) / 2))):
        field.quantity.value = name
        assert abs(float(field.evaluate(p)) - value) < 1e-3
    # another function drops the quantity
    tab.set_cf(x)
    assert field.quantities.value == () and field.quantity.value is None and field.dim == 1


@standalone_app_test
def test_function_frames_of_multidim():
    import numpy as np
    import ngsolve as ngs

    from ngsolve_gui.app_data import AppData
    from ngsolve_gui.function import FunctionComponent

    mesh = ngs.Mesh(ngs.unit_square.GenerateMesh(maxh=0.3))
    gf = ngs.GridFunction(ngs.H1(mesh, order=1), multidim=0)
    tmp = ngs.GridFunction(gf.space)
    for k in range(3):
        tmp.vec[:] = k + 1
        gf.AddMultiDimComponent(tmp.vec)
    app_data = AppData()
    tab = app_data.add_tab("t", FunctionComponent,
                           {"obj": ngs.BoundaryFromVolumeCF(2 * gf), "mesh": mesh}, app_data)
    mount(tab)
    tab.ensure_drawn()
    frames, field = tab.view.part("frames"), tab.view.part("field")
    assert frames.count.value == 3
    frames.interpolate.value = False
    for t in (2.0, 1.0, 0.0):
        frames.time.value = t
        assert abs(float(np.real(field.evaluate((0.5, 0.5, 0)))) - 2 * (t + 1)) < 1e-10
        # the frame is swapped in only while evaluating
        assert [v[0] for v in gf.vecs] == [1, 2, 3]
    # frames for the GPU blend, evaluated like the drawn data
    data = field.data.value
    assert frames._range(data, ([0.0, -2.0], [2.0, 1.0])) == (-2.0, 1.0)   # signed, no norm
    data._create_data()
    arrays, version, _ = data.frame_arrays(2)
    assert version == data.data_version
    assert np.allclose(arrays["data_2d"][5:], 3 * data.data_2d[5:])


def _changed(value):
    if isinstance(value, bool):
        return not value
    if isinstance(value, int):
        return value + 1
    if isinstance(value, float):
        return value * 2 + 0.5
    return value


@standalone_app_test
def test_state_round_trip_per_preset():
    from netgen.occ import Box, OCCGeometry, Pnt
    from ngsolve import CF, Mesh, x, y, z

    from ngsolve_gui.app_data import AppData
    from ngsolve_gui.function import FunctionComponent
    from ngsolve_gui.geometry import GeometryComponent
    from ngsolve_gui.mesh import MeshComponent

    geo = OCCGeometry(Box(Pnt(0, 0, 0), Pnt(1, 1, 1)))
    mesh = Mesh(geo.GenerateMesh(maxh=0.5))
    for cls, data in ((MeshComponent, {"obj": mesh}),
                      (FunctionComponent, {"obj": CF((x, y, z)), "mesh": mesh}),
                      (GeometryComponent, {"obj": geo})):
        app_data = AppData()
        tab = app_data.add_tab("t", cls, data, app_data)
        mount(tab)
        tab.ensure_drawn()
        state = tab.view.state()
        tab.view.load_state({k: _changed(v) for k, v in state.items()})
        saved = tab.saved_state()
        changed = {k for k in state if saved[k] != state[k]}
        assert len(changed) > len(state) // 2, cls

        app_data = AppData()
        app_data._settings = saved
        restored = app_data.add_tab("t", cls, data, app_data)
        mount(restored)
        restored.ensure_drawn()
        assert restored.saved_state() == saved, cls


@standalone_app_test
def test_tabs_draw_after_construction_and_fit_a_shared_camera():
    import numpy as np
    from netgen.occ import Box, OCCGeometry, Pnt

    from ngsolve_gui.app_data import AppData
    from ngsolve_gui.geometry import GeometryComponent

    geo = OCCGeometry(Box(Pnt(0, 0, 0), Pnt(5, 1, 1)))
    app_data = AppData()
    app_data.script_started()   # no prefetch
    first, second = (app_data.add_tab(n, GeometryComponent, data, app_data) for n, data in
                     (("a", {"obj": geo}), ("b", {"obj": geo, "clipping": True})))
    assert first.camera is second.camera and first.scene is None
    assert first.view.part("geometry").renderer._vis_data is None
    # keys pressed before the first scene
    first.view.part("clipping").enabled.value = True
    first.view.set_view("xy")
    second.ensure_drawn()   # the tab built last is shown first
    assert not np.allclose(second.camera.transform.mat, np.identity(4))
    assert np.allclose(second.clipping.center, [2.5, 0.5, 0.5])
    fitted = second.camera.transform.mat.copy()
    first.ensure_drawn()
    assert first.scene is not None and np.allclose(first.camera.transform.mat, fitted)
