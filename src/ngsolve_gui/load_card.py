"""Card over the viewport while a geometry file is loaded."""

from ngapp.components import Div, QBtn, QSpinner, computed

from . import cerbsim_style as cb


class LoadCard(Div):
    """What is loaded, the current stage and its progress, from the footer."""

    def __init__(self, footer):
        pct = footer.percent
        fill = Div(
            ui_class=computed(lambda: str(
                cb.status_fill_indeterminate if pct.value is None else cb.status_fill)),
            ui_style=computed(lambda: "" if pct.value is None else f"width: {pct.value:.1f}%;"),
        )
        cancel = QBtn(ui_label="Cancel", ui_outline=True, ui_dense=True, ui_no_caps=True,
                      ui_padding="xs md")
        cancel.on_click(footer.cancel)
        between = "row items-center justify-between no-wrap"
        card = Div(
            Div(QSpinner(ui_color="primary", ui_size="16px"),
                Div(computed(lambda: f"Opening {footer.filename.value}"), ui_class="ellipsis"),
                ui_class="row items-center no-wrap " + str(cb.gap_sm),
                ui_style="font-size: var(--t-body); font-weight: 600;"),
            Div(footer.status, ui_style="font-size: var(--t-small);"),
            Div(fill, ui_class=cb.status_track_inline, ui_style="width: 100%;"),
            Div(Div(computed(lambda: "" if pct.value is None else f"{pct.value:.0f} %")),
                Div(computed(lambda: f"{footer.elapsed.value} s")),
                ui_class=between,
                ui_style="font-size: var(--t-micro); color: var(--fg-muted);"),
            Div(cancel, ui_class="row justify-end"),
            ui_class="column no-wrap",
            ui_style="width: min(400px, 90%); padding: var(--sp-5); gap: var(--sp-3);"
                     " background: var(--surface); color: var(--fg);"
                     " border: 1px solid var(--border); border-radius: var(--r-sm);"
                     " box-shadow: var(--shadow-pop); pointer-events: auto;",
        )
        super().__init__(
            card,
            ui_class="absolute-full row items-center justify-center",
            ui_style="z-index: 20; pointer-events: none;",
            ui_hidden=computed(lambda: not footer.loading.value),
        )
