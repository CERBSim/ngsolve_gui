# Notes for AI agents

## UI styling

The UI follows the CERBSim style of the package `cerbsim_ngapp_style`. Before writing or
changing UI code, read its guide and class list:

```
python -c "import cerbsim_ngapp_style, pathlib; print(pathlib.Path(cerbsim_ngapp_style.__file__).parent)"
```

prints the folder with `STYLE.md` and `CLASSES.md`.

The guide gives defaults. An explicit instruction from the user, or an existing deliberate
choice in this app, takes precedence; do not change such choices to match the guide.

Without other instructions: use the tokens and classes of the package instead of literal
colours, sizes and radii, and put app-specific styles into the style module of this app.
`python -m cerbsim_ngapp_style.check src` lists literal values.
