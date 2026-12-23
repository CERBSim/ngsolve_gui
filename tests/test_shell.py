"""Shell without a browser: tabs are For/Show rows over the workspace."""

import threading
import time

from ngapp.components import Div
from ngapp.test_utils import mount, standalone_app_test

from ngsolve_gui.app import TabHost
from ngsolve_gui.app_data import AppData


class _View(Div):
    def __init__(self, name, data, app_data):
        self.name = name
        super().__init__(name)


@standalone_app_test
def test_draw_burst_mounts_one_view():
    app_data = AppData()
    fe = mount(TabHost(app_data, app_data.component, lambda: []))

    def script():
        for i in range(20):
            app_data.add_tab(f"T{i}", _View, {}, app_data)

    t = threading.Thread(target=script)
    t.start()
    t.join()
    time.sleep(0.3)
    views = list(app_data._components.values())
    assert len(views) == 20
    assert [v for v in views if v._index in fe.mounted] == [app_data.active_component]

    app_data.select("t3")
    app_data.delete_tab("t3")
    assert app_data.active_component.name == "t0"
    assert sum(v._index in fe.mounted for v in app_data._components.values()) == 2
