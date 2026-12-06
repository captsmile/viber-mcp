# Contributing

Thanks for helping! Bug reports, recalibrations for new Viber builds and fixes are
all welcome.

## Workflow
1. Open an issue first for anything bigger than a small fix, so we can agree on the
   approach.
2. Fork, create a branch, keep the change focused.
3. Open a pull request against `main` describing what you changed, how you tested
   it, and your Windows + Viber Desktop versions.

## Development setup
Windows, Python 3.10+, Viber Desktop signed in (see [README](README.md)).

    python -m venv .venv
    .venv\Scripts\pip install -r requirements.txt

Run the server directly (`stdio` or `sse`):

    .venv\Scripts\python -m viber_mcp.server sse

or call the backend from a scratch script:

    from viber_mcp.desktop import ViberDesktop
    from viber_mcp.server import load_cfg
    v = ViberDesktop(load_cfg())
    print(v.read_messages(10))

After changing the code, reconnect the MCP server in your client so it picks up the
new code and tool schemas.

## Testing
There is no mock of Viber: changes are tested against a real, signed-in Viber Desktop.

- **Send only to your own "My Notes" chat.** Never test sending in other people's chats.
- **Don't put real chat content in issues, PRs, logs or commits.** Message texts, names
  and phone numbers belong to the people you talk to. Mask them (e.g. print hashes or
  lengths) when debugging.
- **Check that focus is never stolen:** the user's foreground window must stay the same
  before and after every tool call. Input goes through `viber_mcp/winbg.py` (window
  messages, `PrintWindow`); don't use UIA `SetValue`/`Invoke`, `SetForegroundWindow`
  or real mouse/keyboard input.
- **Keep scrolling tests short.** History reads scroll the user's real chat. Leave the
  feed at the newest message when done (`read_messages(5)` does that).
- Mention which tools you exercised and on which Viber Desktop version in the PR.

## Recalibration for a new Viber build
Elements are found by class-name prefixes (`DEFAULT_CLASSES` in
`viber_mcp/desktop.py`, overridable via `desktop.classes` in `config.json`). If a
Viber update breaks something, run `dump_ui()`, find the new class prefix, and update
both `DEFAULT_CLASSES` and `config.example.json`.

## Code style
- Plain Python, standard library + `mcp` + `uiautomation`; avoid new dependencies
  unless really needed (the server should stay light).
- Keep tool docstrings in `viber_mcp/server.py` accurate: they are what agents read.
- Update `README.md` when tool behaviour or parameters change.

## License
By contributing you agree that your contributions are licensed under the
[MIT License](LICENSE).
