# The Gren Formatter Library

This package is the library behind
[`gren-format`](https://github.com/gilramir/gren-format): given the parser's
output for a Gren source file, it produces a formatted version of that
file — consistent spacing, consistent indentation, comments and blank
lines kept where they belong, while also honoring the single-line or multi-line
formatting choice of the author of the code.

How to call it, with an example, is in the docs for the **Formatter**
module — the one function you need. Everything else — a formatted example,
the formatting philosophy, the seven comment rules, known limitations,
performance, and the comparison with `elm-format` — is in **[the documentation
index](https://github.com/gilramir/gren-format-lib/blob/main/docs/index.md)**, which also
links to every companion document.

---

## Formatting API

To format Gren code, you only need one module and one function:
**`Formatter`** and its **`prettyPrint`** function. Hand it the parser's
`Src.Module` and `Ctx.Context` for a file and it gives you back the formatted
source, or an error. That is the whole API.

Nothing else is exposed. Everything `gren-format` uses to look inside a
format (the JSON dumps behind `--lpt`, `--pre-ast`, `--decisions` and the
others), the stages on their own, the audits, and the AST comparison that
proves a format did not change the code are compiled from `src/` as their own
modules by `gren-format`, the Geng compiler and this package's tests
(geng-lang `releasing.md` Dnene118).
