# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **A refinement's `where` position in the JSON** (geng-lang
  `generate-ast.md` §GA5, Dnene164). `Compiler.Ast.Source.Json` writes
  `"whereAt"` beside `"predicate"` on a named type and a record field, so
  the JSON holds every field of the tree; it was the one it dropped, and
  `geng generate ast` writes this JSON. `Compiler.Parse.Context.Json`
  exposes `encodeComments`, the comments alone, as `geng generate ast`
  writes them.
- **A class method's doc comment** (geng-lang `geng-doc.md` Dnene128). A
  method may have a `{-| -}` on the rows above it, which compiler-common
  now parses. It is printed on the row above the method at the methods'
  column, wherever it was written, with its later rows keeping their shape
  and the least-indented one under the opening delimiter, as a top-level
  doc's are. A comment before the doc stays above it.
  `Classes/MethodDoc` pins it, and `gen-random.py` writes method docs from a
  stream of their own.

### Changed

- **A comment on a line of its own in a list gets a blank line above it**
  (geng-lang `m1a-fmt.md` §F24, Dnene127, ohnotype's wishlist item 6). In a
  list (`[ ]`, a literal or a pattern), one blank line goes above such a
  comment after an item, or above a run of them, before `]` too, so groups
  of items under comments read as groups. It is decided from the comments'
  stored roles, never from the author's blank lines. A comment after `[`,
  one trailing an item and one leading the next item are untouched, and
  records keep their rows. It is rule C5's one exception, and in lists it
  closes divergence #25.

### Removed

- **Only `Formatter` is exposed** (geng-lang `releasing.md` Dnene118):
  `Compiler.Ast.Compare`, the four JSON encoders, `Formatter.Audit.*`,
  `Formatter.Logical`, `Formatter.Logical.LiteralFormat`, `Formatter.Render`
  and `Formatter.RenderTree` are not. `gren-format`, the Geng compiler and
  the tests compile them from `src/`.

### Fixed

- **A run of comments after a constraint context's last constraint stays
  together, inside the list** (geng-lang `m1a-fmt.md` §F24). `( Eq x` ⏎
  `, Ord y {- one` ⏎ `two -} -- three` ⏎ `)` put `-- three` after the `)`,
  and the next format moved it again. The `)` had no recorded position and
  was guessed to sit at the start of the row below the last constraint, so a
  comment glued after a multi-line `-}` on that row fell past it. The parser
  now records the `)` (`contextClose` on an annotation, a signature and an
  instance, in compiler-common), so a comment written before it stays in the
  list and one written after it stays out. `(Eq x, Ord y {- c -}) => x` keeps
  its comment inside too, where it used to move it after the `=>`.

- **A variant's doc comment of several rows formats the same whatever the
  spaces before its `{-|`** (geng-lang `m1a-fmt.md` §F24). Its later rows were
  moved left by the column the doc was written at, so writing the `{-|`
  further right moved the doc's body with it, and `fuzz-whitespace.py`
  found the output changing. They are now re-indented as a block comment's
  are: the least-indented row goes four columns in, under the text after
  `{-| `, and the rest keep their indent relative to it. A row written level
  with the `{-|` now goes under the text.

- **A list, record or update written across rows with a lambda in it stays
  across rows** (geng-lang `m1a-fmt.md` §F24). `[ \a -> y` ⏎ `, 1` ⏎ `]` was
  joined onto one row: the fork's compiler-common ended a lambda past the
  spaces after its body, on the next `,`'s row, so each item looked written on
  one row with the next. Stock Gren never did this. The parser now ends a
  lambda where its body does, and the formatter's output matches stock
  gren-format's.

- **A module with thousands of declarations, or a list with thousands of
  items, formats in time proportional to its size.** Six places built an
  array one element at a time with `Array.pushLast` (or `++`) inside a fold.
  Each call copies the whole array, so n siblings cost n * n / 2 copies:
  `RenderTree.lowerChildren` and `segmentsBrokenAtArrow` (which ran on every
  node, the RootBox included), `Box.stack1` / `Box.andThen` / `Box.allBy`,
  the list-item and call-argument folds in `InsertExpressions`, and
  `CommentBox.pairInlineComments`. Each now builds its result with whole-array
  operations. Output is unchanged. A module of 40,000 one-line declarations
  went from 137 s to 19 s and from 1.1 GB to 560 MB peak; a 40,000-item list
  from 73 s to 14 s. Files of ordinary size are unaffected. What is still
  superlinear is in `gren-lang/compiler-common`'s parser.
- **`Compiler.Ast.Compare` compares two arrays in time proportional to their
  length.** `compareArrayItems` took the first element of each array with
  `popFirst` at every step, which copies the rest, so comparing two arrays of
  `n` items copied `n * n / 2` of them. It now walks both by index. On a
  formatter run over a large source tree this was 141 MB of the 6.5 GB it
  allocates.

## [1.1.1] - 2026-09-04

### Fixed

- **An invisible character no longer loses the `\u{...}` escape that made it
  visible.** A string literal was rebuilt with every code point from U+0080 up
  written out verbatim, so `"\u{FEFF}"` came back as a byte order mark with
  nothing to see between the quotes, `"\u{200B}"` as a zero-width space, and
  `"\u{00A0}"` as something no reader, `grep` or diff can tell from a plain
  space. A char literal did the opposite and kept the escape, so the two rules
  disagreed with each other.

### Changed

- **One rule now decides how every literal is written**, shared by `"..."`,
  `"""..."""` and `'x'` so they cannot drift apart again. A code point is
  written as itself when it is printable, and keeps a `\u{...}` escape when it
  is not: control characters, format characters (the byte order mark, the
  zero-width space, the bidi controls, an emoji sequence's zero-width joiner),
  every space separator but U+0020 and U+3000, the line and paragraph
  separators, surrogates, private-use code points and noncharacters. This is
  elm-format's rule, with one deliberate exemption: elm-format escapes U+3000
  IDEOGRAPHIC SPACE along with the rest of the space separators, and
  gren-format writes it as itself, because a full-width space is a full
  character cell wide and is the space of CJK text — escaping it is what would
  hide it. See divergence #35 in `docs/elmFormatComparison.md`. Letters, marks,
  numbers, punctuation and symbols are unaffected — `"é"`, `"日本"` and `"😀"`
  come back as themselves, as before.
- **A char literal no longer escapes every non-ASCII character**, which is the
  half of that rule that changes existing output: `'☃'` and `'é'` are now
  written as themselves rather than as `'\u{2603}'` and `'\u{00e9}'`, the same
  way a string has always written them.
- **`\u{...}` escapes are written in uppercase hex** — `\u{001B}`, not
  `\u{001b}` — matching elm-format. The case you wrote is not recoverable
  either way, since the parser hands the formatter a decoded value in which
  `\u{001B}`, `\u{001b}` and a raw ESC byte are one and the same character; see
  divergence #9 in `docs/elmFormatComparison.md`.


## [1.1.0] - 2026-08-26

### Added

- **`Formatter.RenderTree` and `Formatter.RenderTree.Json` are exposed.** The
  first is the barrier between the formatter's two stages: `lower` copies the
  Logical Printing Tree with every source position taken off, so no stage-two
  code can re-derive a layout decision from the author's rows — the rule that
  used to be a lint script is now a type error. The second serialises that tree
  for the CLI's new `--rt` flag, including the four author-intent booleans
  `lower` computes, which appear in no other dump.

### Fixed

- **Import sorting no longer misplaces a comment written inside an `import`
  statement**, and a unit's row extent now spans its leading comments, so a
  comment above an import sorts with the import it belongs to rather than being
  left behind.
- **Two non-idempotencies** found by sweeping the dirty half of the fixture
  corpus for the first time: files whose second format differed from the first.

### Changed

- The render stage must not access (row, col) positions from the Logical
  Printing Tree. Remove the remaining static-analysis enforcement script
  `tests/check-render-invariant.py`, and replace with a RenderTree
  type that does not provide (row, col). Nothing about the formatter's
  output changes; see `docs/testing.md`.


## [1.0.1] - 2026-08-22

The exposed API is unchanged from 1.0.0. Everything here is formatter
behaviour: the `<|` and `|>` chain layouts, and the comment placements around
them.

### Changed

- **`<|` chains have a stated layout, R1–R3** (settled decision SD5, divergence
  #33). A lambda after `<|` keeps its head on the operator's row rather than
  being pushed below it (R1); continuation steps of a chain align with each
  other (R2); and the body that closes a chain always takes a row of its own
  (R3).
- **A bare `if` / `when` / `let` / lambda operand after `|>` keeps its head on
  the operator's row** (divergence #34). elm-format parenthesizes such an
  operand; gren-format does not add parens, so the head glues to the `|>`.
- **A mixed `|>` / `<|` chain follows the author's rows**, like every other
  chain, instead of being laid out independently of what was written.

### Fixed

- `|>` with a bare lambda operand no longer strands the operator alone on its
  row.
- `|>` with a multi-line string operand no longer strands the operator.
- A `|>` / `<|` step no longer flattens a break the author wrote.
- A `{- c -}` written before a lambda item no longer force-breaks the bracket
  around it (`[ 0, {- c -} \x -> 1 ]` stays on one line), and no longer moves
  the comment to a row of its own. The author's own broken spelling of the same
  array is preserved too — before, both spellings rendered identically.
- A `--` ending a `<|` chain no longer sends the chain vertical. Nothing is
  appended after the final body's row, so its trailing comment swallows
  nothing; `|>`, `+` and `++` already behaved this way at every chain length.
- A comment leading an `if` / `when` header no longer makes the formatter
  refuse the file with `unreachable: multi-line non-paren unclassified
  soft-glue item`. Relatedly, an `if` whose condition cannot fit beside such a
  comment now puts the comment on its own row, so the output reparses — it
  previously emitted a file no parser accepts.
- A single-line `{- … -}` comment no longer breaks a flat mixed `|>` / `<|`
  chain.

### Documentation

- Divergence catalogue entries **#33** (lambda after `<|`) and **#34** (bare
  operand after `|>`) added; the catalogue's entry↔fixture index is at 34/34.
- Divergence **#31** is recorded as an upstream parser bug
  (`gren-lang/compiler-common#37`, a declaration that doesn't start in column 1),
  not a deliberate choice, and is described in `docs/knownLimitations.md`.
- `docs/settledDecisions.md` entries are numbered **SD1–SD5**, and SD5 (`<|`
  lambda head) is condensed from a decision record into the rule it settled on.

## [1.0.0] - 2026-08-15

- First release. The formatter library behind the `gren-format` CLI: the
  `Formatter` entry point, the logical and render stages, the two audit
  modules, and the three AST utilities (`Compiler.Ast.Compare`,
  `Compiler.Ast.Source.Json`, `Compiler.Parse.Context.Json`) moved here out of
  `compiler-common`.
