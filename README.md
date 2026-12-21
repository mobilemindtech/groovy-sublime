# groovy-sublime
Groove Sublime


## USAGE


Install

	npm i npm-groovy-lint

Clone https://github.com/mobilemindtec/groovy-sublime.git to ~/.config/sublime-text-3/Packages/

## Format on save

Format-on-save runs `npm-groovy-lint` asynchronously (in a background thread)
after the file is written to disk. If the formatter changes anything, the
buffer is updated and silently saved again -- the editor is never blocked
waiting on the linter, even for large files.

You can also trigger it manually via the Command Palette: **GroovySublime
format**.

## Autocomplete & Goto Definition

The package keeps a lightweight, regex-based symbol index (classes,
interfaces, traits, enums, methods and fields/properties) per project, in a
local SQLite database under Sublime's cache directory. It powers:

- **Autocomplete**: start typing a known class/method/field name in a
  `.groovy`/`.gvy` file.
- **Goto Definition**: put the cursor on a symbol and press `F12`.

The index is built the first time a Groovy file from a project is opened
(in the background), refreshed incrementally on every save, and can be
forced to fully rebuild via the Command Palette: **Groovy: Rebuild Index**.

This index is name-based, not type-aware -- it does not resolve variable
types, so goto-definition/autocomplete match by symbol name (falling back
from a qualified `Class.method` match to a plain `method` match), same as a
ctags-style index rather than a full IDE.

## Settings

See `GroovySublime.sublime-settings` (Preferences > Package Settings, or
open it directly) for: `format_on_save`, `npm_groovy_lint_path`,
`server_host`/`server_port`, `lint_config_file`, `index_enabled`,
`index_extra_extensions` (e.g. add `"gradle"` to also index Gradle build
scripts), `completion_min_prefix_len`, `inhibit_word_completions`.
