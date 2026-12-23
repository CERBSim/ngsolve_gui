"""Bottom panel with the console: an xterm.js terminal connected to ``console``."""

from pathlib import Path

from ngapp.components import Div, QBtn, QTooltip

from . import cerbsim_style as cb

_XTERM = Path(__file__).parent / "assets" / "xterm"

# ANSI colors without a token, readable on --bg of the theme
_COLORS = {
    "light": {"magenta": "#8b3fa8", "cyan": "#1a7f8e", "blue": "#2f62b5",  # style: ok
              "black": "#1b222d", "white": "#6b7280"},  # style: ok
    "dark": {"magenta": "#c98be0", "cyan": "#5cc3cf", "blue": "#7aa7f0",  # style: ok
             "black": "#52585f", "white": "#d7dadf"},  # style: ok
}

_SETUP_JS = """
if (!window.Terminal) {
  (0, eval)(lib.xterm);
  (0, eval)(lib.fit);
  const style = document.createElement('style');
  style.textContent = lib.css;
  document.head.appendChild(style);
}
const root = document.documentElement;
// #rrggbb of a over b
const mix = (a, b, alpha) => '#' + [1, 3, 5].map((i) => Math.round(
  alpha * parseInt(a.slice(i, i + 2), 16) + (1 - alpha) * parseInt(b.slice(i, i + 2), 16)
).toString(16).padStart(2, '0')).join('');
const theme = () => {
  const css = getComputedStyle(root);
  const v = (name) => css.getPropertyValue(name).trim();
  const t = {
    ...colors[root.getAttribute('data-theme') === 'dark' ? 'dark' : 'light'],
    background: v('--bg'), foreground: v('--fg'), cursor: v('--fg'), cursorAccent: v('--bg'),
    selectionBackground: v('--fg-faint') + '66',
    red: v('--danger'), green: v('--success'), yellow: v('--warning'), brightBlack: v('--fg-subtle'),
  };
  for (const c of ['red', 'green', 'yellow', 'blue', 'magenta', 'cyan', 'white'])
    t['bright' + c[0].toUpperCase() + c.slice(1)] = t[c];
  // completion menu, colors 52-57 (_MENU_STYLE in console.py)
  const menu = v('--panel-header');
  t.extendedAnsi = Array(42);
  t.extendedAnsi.splice(36, 6, menu, v('--fg'), mix(v('--accent'), menu, 0.25), v('--accent'),
                        v('--fg-subtle'), v('--fg-faint'));
  t.extendedAnsi[28 - 16] = v('--success');  // keywords of IPython, dark green
  return t;
};
const css = getComputedStyle(root);
const fontSize = parseInt(css.getPropertyValue('--t-mono'));
const fontFamily = css.getPropertyValue('--font-mono').trim();
const term = new Terminal({
  convertEol: true, scrollback: 10000, fontSize, fontFamily, theme: theme(),
});
const fit = new FitAddon.FitAddon();
term.loadAddon(fit);

// one call at a time: the python side handles calls in parallel
let keys = '', sending = false;
term.onData(async (data) => {
  keys += data;
  if (sending) return;
  sending = true;
  while (keys) {
    const text = keys;
    keys = '';
    try { await onKeys(text); } catch (e) { console.error(e); }
  }
  sending = false;
});
term.onResize(({cols, rows}) => onResize(cols, rows));
term.attachCustomKeyEventHandler((ev) => {
  if (!ev.ctrlKey || ev.altKey || ev.metaKey) return true;
  const key = ev.key.toLowerCase();
  if (key === 'v') return false;  // the browser pastes
  if (key === 'c' && (ev.shiftKey || term.hasSelection())) {
    if (ev.type === 'keydown') {
      navigator.clipboard.writeText(term.getSelection());
      term.clearSelection();
      ev.preventDefault();
    }
    return false;
  }
  if (key === 'j') {
    if (ev.type === 'keydown') { ev.preventDefault(); onToggle(); }
    return false;
  }
  return true;
});

const refit = () => { if (term.element && el.offsetWidth > 50 && el.offsetHeight > 30) fit.fit(); };
const sizes = new ResizeObserver(refit);
const themes = new MutationObserver(() => { term.options.theme = theme(); });
let opened = false, focused = false;
// the cell size is measured on open
document.fonts.load(`${fontSize}px ${fontFamily}`).catch(() => {}).then(() => {
  term.open(el);
  opened = true;
  if (focused) term.focus();
  sizes.observe(el);
  themes.observe(root, {attributes: true, attributeFilter: ['data-theme']});
});
return {
  write: (text) => term.write(text),
  clear: () => term.clear(),
  focus: (on) => { focused = on; if (opened) on ? term.focus() : term.blur(); },
};
"""


class ConsolePanel(Div):
    """``visible``: observable of the panel state."""

    def __init__(self, console, visible):
        self._console = console
        self._visible = visible
        self._term = None
        self._focused = False
        self._proxies = []

        def button(icon, tip, handler):
            btn = QBtn(QTooltip(tip), ui_icon=icon, ui_flat=True, ui_dense=True,
                       ui_round=True, ui_size="sm")
            return btn.on_click(handler)

        self._body = Div(ui_style="flex: 1; min-height: 0; overflow: hidden;")
        super().__init__(
            Div(Div("Console", ui_class=cb.panel_header_title),
                Div(button("mdi-notification-clear-all", "Clear", self._clear),
                    button("mdi-close", "Hide  ·  ctrl+j", lambda: setattr(visible, "value", False)),
                    ui_class="row items-center no-wrap"),
                ui_class=cb.panel_header),
            Div(self._body,
                ui_style="flex: 1; min-height: 0; display: flex; flex-direction: column;"
                         " padding: var(--sp-2) 0 var(--sp-2) var(--sp-3);"),
            ui_class="column no-wrap full-height",
            ui_style="background: var(--bg); border-top: 1px solid var(--border);",
        )
        self._body.on_mounted(lambda: self._body.call_js(self._setup))
        visible.on_change(lambda on, _old: self._focus(on))

    def _setup(self, js):
        import webgpu.platform as pl

        lib = {"xterm": "xterm.js", "fit": "addon-fit.js", "css": "xterm.css"}
        lib = {k: (_XTERM / f).read_text(encoding="utf-8") for k, f in lib.items()}
        self._proxies = [pl.create_proxy(self._console.key_input),
                         pl.create_proxy(self._console.resize, True),
                         pl.create_proxy(self._visible.toggle, True)]
        term = js.Function(
            "el", "lib", "colors", "onKeys", "onResize", "onToggle", _SETUP_JS)(
                self._body._js_component, lib, _COLORS, *self._proxies)
        self._term = term
        self._console.attach(
            lambda text: term._call_method_ignore_return("write", [text]))
        if self._focused:
            self._focus(True)

    def _focus(self, on):
        self._focused = bool(on)
        if self._term is not None:
            self._term._call_method_ignore_return("focus", [self._focused])

    def _clear(self):
        self._console.clear()
        self._term._call_method_ignore_return("clear", [])
        self._focus(True)
