#!/usr/bin/env python3
"""Property-based random Gren generator: the feature-co-occurrence axis.

Builds random-but-legal Gren modules with bounded depth and checks the standing
invariants on each: parses, formats without crashing, AST-equivalent, idempotent,
comment-preserving, and independent of the order the author wrote sortable things
in. Targets the *feature co-occurrence* axis the 2026-07-18 scan proved
productive — the axis every single-axis synthetic gate misses.

Three further oracles (7-9) ask about the SHAPE of the output rather than about a
round trip, because layout that is wrong but stable passes every invariant above:
no operator stranded alone on a row, no break the formatter invented, no author
break it threw away. See the "layout oracles" section and GENERATOR.md.

See GENERATOR.md for the full design (oracles, legal-layout emission, shrinking,
artifact management). Rebuild the app first: `cd ../../gren-format && ./build.sh`.

A tenth oracle is opt-in: `--diff-against OTHER_APP` also formats every module
with a second binary and reports any byte difference. That turns the sweep from
"is this output self-consistent?" into "did this change any output?", which is
the question a refactor actually raises -- a refactor's failure mode is a
DIFFERENT layout, not an invalid one, and every other oracle here judges one
binary against itself. See "differential runs" below.

    ./gen-random.py -n 2000 -j 12          # sweep
    ./gen-random.py --seed 12345           # replay one master seed, verbose
    ./gen-random.py --promote 12345 --name Foo --dir BracketComments  # promote to a fixture
    ./gen-random.py -n 50000 -j 12 --diff-against /path/to/app.baseline   # differential


## Differential runs

Build the baseline binary FIRST and keep it somewhere stable -- `gren-format`'s
`gren.json` pins the library as a published package, so building a baseline is
"set the pin, build, copy the app aside, set the pin back":

    cd ../../gren-format
    sed -i 's|"local:../gren-format-lib"|"1.0.1"|' gren.json   # or whichever baseline
    ./build.sh && cp app /tmp/app.baseline
    sed -i 's|"1.0.1"|"local:../gren-format-lib"|' gren.json
    ./build.sh                                                  # back to your tree

Check you really built two different binaries before trusting a clean result --
`grep -c <an-identifier-only-your-change-has> app /tmp/app.baseline`. Two
identical binaries produce a beautiful green.

Findings land in two buckets, kept apart because they mean different things:

  - `layout-drift` -- both binaries formatted the module, and the bytes differ.
    For a refactor this is the finding. For a genuine version-to-version
    comparison it is expected wherever a rule changed, so read it as a diff to
    review rather than a failure.
  - `ref-error` -- the baseline could not format a module the current binary
    can. Across versions that is usually just newer syntax, so it is counted
    but not treated as a find.

`fuzzrun.py` passes extra flags through, so a long distributed run is the same
command it always was with `--diff-against` added.
"""

import argparse
import concurrent.futures
import copy
import difflib
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from appcmd import NODE

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(HERE, "..", "..", "gren-format", "app")
OUT_DEFAULT = os.path.join(HERE, "gen-out")
TESTFILES = os.path.join(HERE, "testfiles")

BINOPS = ["||", "&&", "==", "/=", "<", ">", "<=", ">=", "++", "+", "-", "*",
          "/", "//", "^", "<<", ">>"]
PIPES = ["|>", "<|"]
WORDS = ["alpha", "bravo", "delta", "echo", "foxtrot", "sierra", "tango"]
# Escape sequences spliced into Str/PStr/PChar content — verified directly
# against the app: all round-trip stably, and a \u{...} is NORMALIZED on format
# rather than merely echoed back, in a string and a char alike. Which way it is
# normalized depends on the code point, so both kinds are listed here: one whose
# character is PRINTABLE contracts to that character (`\u{0041}` -> `A`,
# `\u{1F600}` -> the emoji), while one whose character is INVISIBLE stays an
# escape and is respelled in uppercase (`\u{feff}` -> `\u{FEFF}`).
STR_ESCAPES = ["\\n", "\\t", "\\\\", "\\\"", "\\u{0041}", "\\u{00e9}", "\\u{1F600}",
               "\\u{feff}", "\\u{00a0}", "\\u{200b}"]
CHAR_ESCAPES = ["\\n", "\\t", "\\\\", "\\'", "\\u{0041}", "\\u{1F600}",
                "\\u{feff}", "\\u{00a0}"]
# Concrete (arity-0) type-constructor names, used as leaf types and type-app args.
TYPE_CONS = ["Int", "Float", "String", "Bool", "Char"]
CLASSES = ["Eq", "Ord", "Inspect", "Num", "Basics.Eq"]
INDENT = 4


# ───────────────────────────── AST nodes ──────────────────────────────────
# Every node bakes its layout decisions (`broken`, comments) at generation time,
# so emission is a pure function of the tree. That is what makes --seed replay
# exact and shrinking sound (tree surgery + deterministic re-emit reproduces the
# same failure minus the removed part).

class E:
    """Base expression node. `pre` is an optional inline block-comment text
    (atoms only — a comment with continuation lines would misalign children)."""
    pre = None


class Int(E):
    def __init__(self, v, hex=False): self.v, self.hex = v, hex

class FloatLit(E):
    def __init__(self, v): self.v = v  # v: already-formatted source text, e.g. "3.14"

class Neg(E):
    """Unary minus (`-x`) — a distinct AST node from binary `-`, verified
    directly against the app: `foo -5` parses as a CALL whose argument is a
    negate node, not subtraction, and glues with no space before its operand
    in every position tried (bare, binop operand leading/trailing, call
    argument, when-scrutinee)."""
    def __init__(self, inner): self.inner = inner

class Str(E):
    def __init__(self, v): self.v = v

class MultilineStr(E):
    def __init__(self, lines, trailing=None, pre=None):
        # lines: list of str (a content row's already-escaped source text) or
        # None (a wholly empty row — legal; a row with SOME but too-little
        # indentation is not, see emit_multiline_str).
        self.lines = lines
        # An optional line/block comment riding the closing `"""` — legal in
        # every surrounding-expression position this atom reaches (record
        # field value, array item, call/binop/pipeline operand, decl body),
        # not just at a declaration's own end (the shape v1.3 originally
        # fixed) — verified directly against the app for each position before
        # generating; see GENERATOR.md.
        self.trailing = trailing
        # An optional block comment glued to the FRONT of the opening `"""`
        # (`{- c -} """`), mirroring every other atom's `.pre` (`maybe_inline_
        # comment`) — GENERATOR.md's "surrounding expression" addition. Unlike
        # a single-line atom, gluing this shifts where `"""` visually starts
        # on its own row, so `emit_multiline_str` must widen its content/close
        # column by the glue's width, not just prepend text — verified
        # directly against the app (a decl body glued this way is even
        # re-canonicalized, comment hoisted onto the `=` line, same as a plain
        # `{- c -} "str"` already does; the shape here only needs to PARSE and
        # round-trip, not match that canonical form byte-for-byte).
        self.pre = pre

class Var(E):
    def __init__(self, name): self.name = name

class Qual(E):
    def __init__(self, mod, name): self.mod, self.name = mod, name

class Ctor(E):
    def __init__(self, name): self.name = name

class Chr(E):
    def __init__(self, v): self.v = v  # v: already-escaped char content (see char_content)

class Field(E):
    def __init__(self, base, field): self.base, self.field = base, field

class Accessor(E):
    # Bare `.field` accessor FUNCTION (e.g. `Array.map .name xs`) — distinct
    # from `Field` (`x.name`), which has a base. No expr children.
    def __init__(self, field): self.field = field

class OpRef(E):
    # Operator reference `(+)` / `(|>)` — an operator used as a plain value /
    # function argument. Verified against the app: every operator in
    # BINOPS + PIPES parses as `(op)` in value position. No expr children.
    def __init__(self, op): self.op = op

class Paren(E):
    def __init__(self, inner, broken=False): self.inner, self.broken = inner, broken

class Call(E):
    # `arg_break` is one entry per argument, each None or a (kind, text) comment
    # written on the argument's OWN row above it, where the kind is one that
    # ENDS its row -- a `--` or a multi-line `{- -}`. It is the one comment slot
    # here whose presence makes the call multi-line by itself, which is why it
    # is separate from an atom's `.pre` (a single-line `{- -}` that rides).
    #
    # It exists for the `if`/`when` HEADER: a row-breaking comment nested inside
    # a condition is the shape those headers used to mishandle, and nothing
    # could generate it. `inline()` feeds conditions under a guaranteed
    # single-line contract, and the only comment reaching them was a riding
    # single-line block -- exactly half the recipe, forever.
    def __init__(self, fn, args, broken=False, arg_break=None):
        self.fn, self.args, self.broken = fn, args, broken
        self.arg_break = arg_break or [None] * len(args)


class Binop(E):
    def __init__(self, operands, ops, broken=False):
        self.operands, self.ops, self.broken = operands, ops, broken

class If(E):
    # `no_blank` drops the blank line the emitter puts above `else`; `chain_else`
    # writes an `If`-valued else branch as `else if c then` on the `else` row
    # instead of nested on its own row. Both are AUTHOR layout choices this
    # emitter used to make one way only — and `chain_else` is a different AST,
    # not just a different spelling: `else if` is one `If` with two branches,
    # while `else` ⏎ `if` is an `If` in another's else slot.
    # `flat_head` keeps `if`/`then` on the header's own logical row when the
    # CONDITION spans rows (a comment inside it), instead of stacking the
    # condition under an `if` of its own. See `emit_if`.
    def __init__(self, cond, then, els, broken=False, no_blank=False,
                 chain_else=False, flat_head=False):
        self.cond, self.then, self.els, self.broken = cond, then, els, broken
        self.no_blank, self.chain_else = no_blank, chain_else
        self.flat_head = flat_head


class When(E):
    # branches: [(pat, body, lead_comment, body_glued)]. `body_glued` writes the
    # body on the `->` row (`Just q -> q`) instead of below it — only ever set
    # for a single-line body, so no child's column can move. `blanks` is the
    # blank line between branches, which the emitter used to force.
    # `flat_head`: as `If.flat_head`, for `when <subject> is`.
    def __init__(self, scrut, branches, blanks=True, flat_head=False):
        self.scrut, self.branches = scrut, branches
        self.blanks = blanks
        self.flat_head = flat_head


class Let(E):
    def __init__(self, binds, body):  # binds: [LetBind]
        self.binds, self.body = binds, body

class LetBind:
    def __init__(self, lhs, val, params=None, sig=None, lead=None,
                 trailing=None, val_below=False):
        # `params` (list of patterns) makes this a local FUNCTION binding
        # (`f a b = ...`); when non-empty, `lhs` is a PVar (the function name).
        # `sig`, if set, is a gen_type IR emitted single-line as `name : Type`
        # on the line directly above the binding — only used when `lhs` is a
        # PVar (a signature needs a name, not a destructure).
        self.lhs, self.val = lhs, val
        # `val_below` drops a SINGLE-LINE value onto its own row under the `=`
        # (`x =` ⏎ `1`), the authoring the emitter could not produce — it
        # hung every single-line value after `= `.
        self.val_below = val_below
        self.params = params or []
        self.sig = sig
        self.lead, self.trailing = lead, trailing

class Lambda(E):
    # `pre` (inherited from E) is a single-line block comment leading the whole
    # lambda (`{- c -} \q -> q`); `body_pre` is one between the `->` and the
    # body (`\q -> {- c -} q`). Both are set ONLY when the body is single-line
    # (see `mk_lambda`), which keeps the whole lambda on one row and so leaves
    # every child's column unchanged — the restriction `E.pre`'s docstring
    # states for atoms, met here by construction rather than by node kind.
    # `body_below` writes a SINGLE-LINE body on the row under the `->` rather
    # than on it. Not cosmetic: a body starting on a later row reparses as an
    # `IndentedBlock`, a different container with its own comment-redirect arm,
    # so this is a distinct tree. Set only when neither comment slot is filled
    # (see `mk_lambda`) — the same restriction the block path below documents.
    def __init__(self, params, body, body_pre=None, body_below=False):
        self.params, self.body, self.body_pre = params, body, body_pre
        self.body_below = body_below

class ContStep:
    # One `seed <| \p ->` row of a continuation chain. `lead` is an own-line
    # comment run written ABOVE this step at the chain's base column — the
    # inter-token gap the aligned form created, which no other node can reach.
    # Never set on step 0, whose row is headless (its caller supplies the
    # padding), so a comment above it would be a comment above the whole
    # expression — a slot other machinery already covers.
    # `gap` is a single-row block comment written between this step's `<|` and
    # its `\` — the slot R1 has to decide about, and the only comment kind that
    # can stay on the glued row. A `--` or a multi-row `{- … -}` there takes the
    # row away and the step falls back to the pre-R1 staircase, so neither is
    # emitted here: this axis is for the shape that RIDES.
    def __init__(self, seed, params, lead=None, gap=None):
        self.seed, self.params, self.lead = seed, params, lead
        self.gap = gap

class Continuation(E):
    r"""A `<|` continuation chain: n steps of `seed <| \p ->` and a final body.

    Deliberately NOT built out of `Binop` + `Lambda`, though that is what it
    parses as. The point is the ALIGNED spelling — every step at one column,
    the final body at +4 — which is what the formatter emits for this shape
    since divergence #33, and which no combination of `emit_binop` and
    `emit_lambda` can write. Feeding the formatter its own output shape is the
    whole value: it is the fixed point that must hold, the layout the parser
    must read back, and the only place a comment can sit on its own row between
    two steps at the base column.

    `staircase` emits the pre-#33 spelling of the SAME tree instead — each step
    two indents deeper than the last. Both must come back as the aligned form
    (the change normalizes rather than preserving), so the two spellings are
    one property with two inputs.
    """
    def __init__(self, steps, body, body_lead=None, staircase=False):
        self.steps, self.body = steps, body
        self.body_lead, self.staircase = body_lead, staircase

class Record(E):
    def __init__(self, fields, broken=False):  # fields: [(name, val)]
        self.fields, self.broken = fields, broken

class Update(E):
    def __init__(self, base, fields, broken=False):
        self.base, self.fields, self.broken = base, fields, broken

class Array(E):
    def __init__(self, items, broken=False):
        self.items, self.broken = items, broken


# Patterns. Single line by construction EXCEPT for an array/record pattern in
# a parameter slot, which may carry a baked author-break — see `emit_pat_rows`.
class Meant(E):
    """`meant REASON EXPRESSION` (geng-lang m4-refine-t1.md TO23): the keyword,
    a reason (a constructor name, qualified or not) and an argument-sized
    expression. `broken` puts the expression on a row of its own below, which
    the formatter keeps; a multi-row expression is always emitted broken."""
    def __init__(self, reason, inner, broken=False):
        self.reason, self.inner, self.broken = reason, inner, broken


class Annot(E):
    """`(e : T)`, the expression annotation (geng-lang D358). `broken` puts the
    colon on a row below the expression, which the formatter keeps (D361); a
    multi-row expression is always emitted broken, since `: T` after its last
    row would read as annotating the last operand."""
    def __init__(self, inner, typ, broken=False):
        self.inner, self.typ, self.broken = inner, typ, broken


class PVar:
    def __init__(self, name): self.name = name
class PWild:
    # `name`: "" for a bare `_`, else a NAMED wildcard `_foo` — real, legal
    # Gren (`AST.PAnything`, compiler-common's Pattern.gren) verified directly
    # against the app in every position `PWild` reaches here (let-binding LHS,
    # when-branch/array-item/ctor-arg via `pattern_base`, function/lambda
    # params). The name is purely cosmetic: a `_`-prefixed identifier can
    # never be referenced in expression position at all (confirmed against
    # the app: "Wildcard patterns are not allowed in expressions") — this
    # generator never tries to reference a bound name anyway (a let/lambda
    # body is generated independently of its own params), so that restriction
    # never collides with anything here.
    def __init__(self, name=""): self.name = name
class PInt:
    def __init__(self, v, hex=False): self.v, self.hex = v, hex
class PStr:
    def __init__(self, v): self.v = v
class PChar:
    def __init__(self, v): self.v = v
class PCtor:
    # `mod`, if set, qualifies the constructor (`Mod.Ctor`) — verified
    # directly against the app in every position `pctor_ref`/`let_pattern`
    # reach (when-branch, lambda/decl param, array item, let LHS bare and
    # paren'd, `as`-aliased): a qualified 0-arg pattern parses bare same as
    # unqualified, and an applied one glues the same way (`Maybe.Just y`).
    def __init__(self, name, args, mod=None): self.name, self.args, self.mod = name, args, mod
class PRecord:
    # `broken` / `cont_delta` / `close_glued`: see `emit_pat_rows`. Only ever
    # set on the OUTERMOST pattern of a parameter slot, by `Gen.break_pattern`.
    def __init__(self, fields, broken=False, cont_delta=0, close_glued=False):
        self.fields, self.broken = fields, broken
        self.cont_delta, self.close_glued = cont_delta, close_glued
class PArray:
    def __init__(self, items, broken=False, cont_delta=0, close_glued=False):
        self.items, self.broken = items, broken
        self.cont_delta, self.close_glued = cont_delta, close_glued
class PAs:
    # `inner as name` — the parenthesization rule is verified empirically
    # (see Gen.pattern_base/pattern): bare `as` parses after PVar/PWild/PStr/
    # PChar/PArray/PRecord, but NEVER after PInt or PCtor (0-arg included) —
    # broader than the documented compiler-common#31 gap ("constructor
    # application"), which doesn't mention 0-arg constructors or int literals.
    def __init__(self, inner, name): self.inner, self.name = inner, name


class Decl:
    def __init__(self, name, params, body, sig=None, sig_broken=False,
                 doc=None, lead=None, trailing=None, arrow_comment=None,
                 body_below=False, sig_trailing=None, sig_lead=None,
                 sig_lead_spaced=False, ctx=None, capability=False):
        self.name, self.params, self.body = name, params, body
        # Geng: a constraint context on the signature (`Eq a =>`), and
        # `@capability` (D258) or `@inline` (D545) above it, which needs a
        # signature. `capability` is the attribute's text, or False.
        self.ctx = ctx or []
        self.capability = capability
        # As `LetBind.val_below`, for a top-level declaration's body.
        self.body_below = body_below
        self.sig, self.sig_broken = sig, sig_broken
        self.doc, self.lead, self.trailing = doc, lead, trailing
        self.arrow_comment = arrow_comment  # (seg_idx, (kind, text)) | None
        # Two comment slots INSIDE the signature-to-definition unit, both only
        # meaningful when `sig` is set. `trailing` above is the declaration's,
        # and lands on the BODY's last row; neither of these had a slot.
        #
        #   sig_trailing  a chain trailing the signature's own last row
        #                 (`f : Int -- c`)
        #   sig_lead      an own-line comment run between the signature and the
        #                 definition (`f : Int` / `-- c` / `f = 1`)
        #
        # The unit is where `VerticalSpace` suppresses author blank lines, and
        # it decides that from rows the same pass then moves — so a comment
        # inside it is measured against a gap that is about to close. Both
        # slots together are the shape that reached it: the trailing comment is
        # what opens a gap ABOVE the own-line one, and the own-line one is what
        # `floating` then had to judge. Either alone is stable, which is why no
        # hand-written fixture had found it.
        self.sig_trailing = sig_trailing
        self.sig_lead = sig_lead
        # Whether `sig_lead` is written with a BLANK line on each side. Author
        # blank lines inside the unit are exactly what `VerticalSpace`
        # suppresses, so without them the comment abuts the signature, `gap` is
        # False and `floating` is never asked -- the slot reaches the rule but
        # not the decision. `-n 200` with the fix reverted found nothing until
        # this flag existed.
        self.sig_lead_spaced = sig_lead_spaced


# Type-alias / custom-type declarations. Unlike Decl (function), these
# carry no expression body, so the shrinker's expr/list machinery (which walks
# `.body`) must skip them — only the "drop this whole decl" step applies.

class TypeAliasDecl:
    def __init__(self, name, params, rhs, broken=False, doc=None, lead=None,
                 trailing=None, arrow_comment=None):
        self.name, self.params, self.rhs, self.broken = name, params, rhs, broken
        self.doc, self.lead, self.trailing = doc, lead, trailing
        self.arrow_comment = arrow_comment


class Variant:
    def __init__(self, name, payload=None, lead=None, trailing=None, doc=None):
        # doc: None, or (rows, gap, below): a `{-| -}` before the name, its
        # rows as written (the first starts at the opener; later rows carry
        # their own indentation), `gap` spaces between the separator and the
        # opener, and `below` putting the name on the row after the doc.
        self.doc = doc
        # payload: None | ("record", [(field, type, None), ...]) | ("args", [type, ...])
        # (the payload record's fields are always comment-free — see
        # emit_variant_payload — the trailing None keeps the triple shape
        # gen_type's own record/exrecord fields use)
        self.name, self.payload = name, payload
        self.lead, self.trailing = lead, trailing


class UnionDecl:
    def __init__(self, name, params, variants, broken=False, doc=None, lead=None, trailing=None,
                 derives=None, affine=False):
        self.name, self.params, self.variants, self.broken = name, params, variants, broken
        self.doc, self.lead, self.trailing = doc, lead, trailing
        self.derives = derives or []  # `@derive(Eq, Ord)` above `type`
        self.affine = affine  # `@affine` above `type`, never with `@derive`


# Geng's declarations. None carries an expression body the shrinker walks --
# an instance's method bodies and an extern's Geng body are drawn flat and
# small -- so, like the type declarations, only "drop this whole decl" applies.

class ClassDecl:
    """`class Name a where` and its methods, or `class Name a` with none.
    methods: [(name, ctx, type)] -- ctx a constraint list, see `ctx_text`.
    method_docs: a doc's rows or None for each method (geng-lang
    geng-doc.md Dnene128), or None for no docs at all."""
    def __init__(self, name, var, methods, doc=None, lead=None, trailing=None, method_docs=None):
        self.name, self.var, self.methods = name, var, methods
        self.doc, self.lead, self.trailing = doc, lead, trailing
        self.method_docs = method_docs


class InstanceDecl:
    """`instance ctx => Cls Head where` and its methods, which are
    definitions with no signature. methods: [Decl] (sig always None)."""
    def __init__(self, ctx, cls, head, methods, doc=None, lead=None, trailing=None):
        self.ctx, self.cls, self.head, self.methods = ctx, cls, head, methods
        self.doc, self.lead, self.trailing = doc, lead, trailing
        self.name = cls  # for messages; an instance declares no name


class PrimDecl:
    """`@prim("name")` over an annotation."""
    def __init__(self, name, prim, sig, doc=None, lead=None, trailing=None):
        self.name, self.prim, self.sig = name, prim, sig
        self.doc, self.lead, self.trailing = doc, lead, trailing


class ExternDecl:
    """One `@extern` / `@externPure` row per language over an annotation, and
    maybe a Geng body. impls: [(pure, language, [names])]; body: Decl | None
    (its sig always None, its name the extern's)."""
    def __init__(self, name, impls, sig, body=None, doc=None, lead=None, trailing=None):
        self.name, self.impls, self.sig, self.body = name, impls, sig, body
        self.doc, self.lead, self.trailing = doc, lead, trailing


# `infix left 6 (+++) = add0` — a fixity declaration. Parsed by a dedicated
# loop that runs strictly after imports and before every other top-level
# declaration (`Compiler.Parse.Module.operatorLoopParser`), so these live on
# their own `Module.infixes` list, not mixed into `decls`. No `doc` field —
# `Compiler.Ast.Source.Infix` carries no doc-comment slot, unlike every other
# declaration kind — only a regular own-line `lead` / same-row `trailing`
# comment.

class InfixDecl:
    def __init__(self, assoc, prec, symbol, fn, lead=None, trailing=None):
        self.assoc, self.prec, self.symbol, self.fn = assoc, prec, symbol, fn
        self.lead, self.trailing = lead, trailing


# A single `import` statement. `SortSymbols` reorders a contiguous **run** of
# imports, and since 2026-07-23 a blank line is the ONLY thing that splits one
# (docs/sorting.md, "Runs and boundaries") — an own-line comment no longer
# breaks a run, it travels with the import below it. `blank` is therefore the
# run boundary, and every comment field is a placement case from that document:
#
#   anchor   own-line comment emitted BEFORE this import's blank line, so it has
#            a blank under it and leads nothing — the "section header keeps its
#            place" case. Only meaningful together with `blank`; pinned to the
#            position, it does NOT travel with the import when the run sorts.
#   lead     own-line comment directly above the import, no blank between —
#            belongs to it and MOVES with it. Legal on the first import of a run
#            too: cd1afeb made the head of a run uniform with the rest, so there
#            is deliberately no `i > 0` restriction here.
#   trailing rides the import's own last line (module name, `as` alias, `(..)`,
#            or the exposing list's close paren) and moves with it.
#
# `item_lead` is `(index, (kind, text)) | None`, an own-line-before comment on
# one item of a list-form `exposing` — verified directly against the app that
# this is legal and forces the list to break across lines; NEVER on a "(..)"
# or bare (no-exposing) import, which have no item to attach to.
#
# `item_trailing` is `(index, chain) | None`, `chain` a same-row-after CHAIN —
# see `Gen.comment_chain` — of one or more comments on that item.
#
# `trailing` is itself a chain (`Gen.comment_chain`'s return shape, a
# non-empty list of `(kind, text)`) rather than a single comment: a `block`
# comment trailing an import/item may be followed by more comments starting
# on the row it closes on (all single-row here, so glued on the same row) —
# docs/sorting.md "Trailing a comment that trails a name". A `line` comment
# eats the rest of its row, so it can only ever be the chain's LAST link.
class Import:
    def __init__(self, mod, as_name=None, exposing=None, lead=None, blank=False,
                 trailing=None, item_lead=None, item_trailing=None, anchor=None,
                 glued_lead=None, inner=None):
        self.mod, self.as_name, self.exposing = mod, as_name, exposing
        # `lead`: None, or a non-empty list of own-line comments stacked
        # directly above the import (docs/sorting.md's "stacked own-line
        # comments" gap — previously always a single comment). `glued_lead`:
        # None, or ONE block comment glued to the front of the `import`
        # keyword on the SAME row (`{- c -} import Foo`, the `LeadsInline`
        # role — docs/sorting.md's other named gap). Mutually exclusive with
        # `lead`, same pattern as `doc`/`lead` elsewhere in this generator —
        # combining an own-line stack with a glued front comment is a further,
        # untested interaction, not this addition's scope.
        self.lead, self.blank, self.trailing = lead, blank, trailing
        self.item_lead, self.item_trailing = item_lead, item_trailing
        self.anchor = anchor
        self.glued_lead = glued_lead
        # `inner`: None, or ONE block comment written BETWEEN the `import`
        # keyword and the module name (`import {- c -} Foo`). Distinct from
        # `glued_lead`, which sits in front of the keyword, and it is the
        # difference that matters: the module name rides the comment's LAST
        # row, so a multi-row one ENDS on the import's own first row.
        #
        # That geometry is what defeated both of `sortImportGroups`' row rules
        # (d2b927c): `takeGluedLeadingIdx` asked whether the next node starts
        # on `origRowsLast comment + 1` and overshot by one, and
        # `takeIndentedTrailingIdx` then claimed the comment for the import
        # ABOVE. The single-row spelling reaches neither misreading, which is
        # why `SortingCommentZoo` carried it for months without finding this.
        #
        # Mutually exclusive with `glued_lead` for the reason `glued_lead` is
        # exclusive with `lead`: two comments on one import's own row is a
        # further interaction, not this addition's scope.
        self.inner = inner


class Module:
    def __init__(self, name, imports, decls, infixes=None, doc=None, exposing="(..)",
                 imports_tail=None, exposing_broken=False,
                 exposing_item_lead=None, exposing_item_trailing=None,
                 header_trailing=None):
        self.name, self.imports, self.decls, self.doc = name, imports, decls, doc
        self.infixes = infixes if infixes is not None else []
        # The header export list: the literal string "(..)", or a list of item
        # strings built from the real declared names (see module_exposing).
        # The module header sorts and carries comments under exactly the same
        # rules as an import's own `exposing` (docs/sorting.md treats them
        # together), so these fields mirror `Import`'s:
        #   exposing_broken         render one item per row rather than flat
        #   exposing_item_lead      (index, comment) own-line above one item
        #   exposing_item_trailing  (index, chain) same-row-after CHAIN (see
        #                           `Gen.comment_chain`) on one item
        #   header_trailing         a CHAIN after the header's LAST line — the
        #                           `(..)` / `)` row. This is Bug A's shape.
        # Item comments are only emitted in the broken form, the same
        # restriction emit_import works under.
        self.exposing = exposing
        self.exposing_broken = exposing_broken
        self.exposing_item_lead = exposing_item_lead
        self.exposing_item_trailing = exposing_item_trailing
        self.header_trailing = header_trailing
        # Own-line comments emitted after the LAST import, before the blank
        # lines that separate the import block from the declarations. Such a
        # comment leads no import, so it stays at the end of the block while
        # the run above it sorts (docs/sorting.md, "Below the run's last
        # import"). Position-anchored: it never travels.
        self.imports_tail = imports_tail if imports_tail is not None else []


# ───────────────────────────── structural queries ─────────────────────────

BLOCK = (If, When, Let, Lambda)

def is_block(n):
    return isinstance(n, BLOCK)

def multiline(n):
    """Does this node render across >1 line? Structural (col-independent)."""
    if isinstance(n, (Int, Str, Var, Qual, Ctor, Chr, Accessor, OpRef)):
        return False
    if isinstance(n, MultilineStr):
        return True
    if isinstance(n, Field):
        return multiline(n.base)
    if isinstance(n, Paren):
        return n.broken or multiline(n.inner)
    if isinstance(n, Call):
        return (n.broken or any(multiline(a) for a in n.args)
                or any(getattr(n, "arg_break", None) or []))

    if isinstance(n, Binop):
        return n.broken or any(multiline(o) for o in n.operands)
    if isinstance(n, If):
        return n.broken or multiline(n.cond) or multiline(n.then) or multiline(n.els)
    if isinstance(n, (When, Let)):
        return True
    if isinstance(n, Lambda):
        # A broken PARAMETER makes the lambda multi-row even when its body is
        # one line — `\{ a` ⏎ `, b } -> 0`. Without this a parent asks
        # `one_line` of it and the emitter asserts.
        return (multiline(n.body) or n.body_below
                or any(getattr(p, "broken", False) for p in n.params))
    if isinstance(n, Continuation):
        # Always: the final body is on a row of its own under the last step.
        return True
    if isinstance(n, Record):
        return n.broken or any(multiline(v) for _, v in n.fields)
    if isinstance(n, Update):
        return n.broken or any(multiline(v) for _, v in n.fields)
    if isinstance(n, Array):
        return n.broken or any(multiline(v) for v in n.items)
    if isinstance(n, Annot):
        return n.broken or multiline(n.inner)
    if isinstance(n, Meant):
        return n.broken or multiline(n.inner)
    return False


# ───────────────────────────── emission ───────────────────────────────────
# emit(node, col) -> list[str]. Line 0 is HEADLESS (no leading indent — placed by
# the caller right after whatever precedes it). Lines 1.. are ABSOLUTE (carry
# their own indentation, computed from `col`, the column the head starts at).

def pad(n): return " " * n

def emit(n, col):
    if isinstance(n, Int):   return [_inline(n, _int_text(n.v, n.hex))]
    if isinstance(n, FloatLit): return [_inline(n, n.v)]
    if isinstance(n, Neg):   return [_inline(n, "-" + one_line(n.inner))]
    if isinstance(n, Str):   return [_inline(n, '"' + n.v + '"')]
    if isinstance(n, MultilineStr): return emit_multiline_str(n, col)
    if isinstance(n, Var):   return [_inline(n, n.name)]
    if isinstance(n, Qual):  return [_inline(n, n.mod + "." + n.name)]
    if isinstance(n, Ctor):  return [_inline(n, n.name)]
    if isinstance(n, Chr):   return [_inline(n, "'" + n.v + "'")]
    if isinstance(n, Accessor): return [_inline(n, "." + n.field)]
    if isinstance(n, OpRef): return [_inline(n, "(" + n.op + ")")]
    if isinstance(n, Field):
        base = one_line(n.base)
        return [_inline(n, base + "." + n.field)]
    if isinstance(n, Paren):  return emit_paren(n, col)
    if isinstance(n, Call):   return emit_call(n, col)
    if isinstance(n, Binop):  return emit_binop(n, col)
    if isinstance(n, If):     return emit_if(n, col)
    if isinstance(n, When):   return emit_when(n, col)
    if isinstance(n, Let):    return emit_let(n, col)
    if isinstance(n, Lambda): return emit_lambda(n, col)
    if isinstance(n, Continuation): return emit_continuation(n, col)
    if isinstance(n, Record): return emit_record(n.fields, None, n.broken, col)
    if isinstance(n, Update): return emit_record(n.fields, n.base, n.broken, col)
    if isinstance(n, Array):  return emit_array(n, col)
    if isinstance(n, Annot):  return emit_annot(n, col)
    if isinstance(n, Meant):  return emit_meant(n, col)
    raise ValueError("emit: unknown node " + type(n).__name__)


def _inline(n, s):
    """Prepend an inline block comment to a single-line atom, if present."""
    if getattr(n, "pre", None):
        return "{- " + n.pre + " -} " + s
    return s


def _int_text(v, is_hex):
    """Source text for an int literal. Hex is emitted with LOWERCASE digits,
    which the formatter keeps as written (geng-lang D602; it used to upper-case
    them), so a changed digit shows up as an AST difference."""
    if v < 0:
        return "-" + _int_text(-v, is_hex)
    return ("0x" + format(v, "x")) if is_hex else str(v)


def one_line(n):
    """Emit a node that MUST be single line (atoms / inline positions)."""
    ls = emit(n, 0)
    assert len(ls) == 1, "one_line on multiline node " + type(n).__name__
    return ls[0]


def emit_paren(n, col):
    if not n.broken and not multiline(n.inner):
        return ["( " + one_line(n.inner) + " )"]
    inner = emit(n.inner, col + 2)
    out = ["( " + inner[0]] + inner[1:]
    out.append(pad(col) + ")")
    return out


def emit_annot(n, col):
    """`(e : T)` on one row, or the expression from `(`+1 and `: T` on a row
    of its own at `(`+4, then `)` -- where the formatter puts a dropped
    annotation, so a formatted one reads back the same way."""
    typ = emit_type(n.typ)
    if not n.broken and not multiline(n.inner):
        return ["(" + one_line(n.inner) + " : " + typ + ")"]
    inner = emit(n.inner, col + 1)
    out = ["(" + inner[0]] + inner[1:]
    out.append(pad(col + INDENT) + ": " + typ)
    out.append(pad(col) + ")")
    return out


def emit_meant(n, col):
    """`meant R x` on one row, or `meant R` and the expression on the row
    below at `col`+4 -- the formatter's own layout for a broken one."""
    head = "meant " + n.reason
    if not n.broken and not multiline(n.inner):
        return [head + " " + one_line(n.inner)]
    inner = emit(n.inner, col + INDENT)
    return [head, pad(col + INDENT) + inner[0]] + inner[1:]


def emit_call(n, col):
    fn = one_line(n.fn)
    breaks = getattr(n, "arg_break", None) or [None] * len(n.args)
    if not n.broken and not any(multiline(a) for a in n.args) and not any(breaks):
        return [fn + "".join(" " + one_line(a) for a in n.args)]
    # broken: glue fn + first arg on the head line, rest own-line at col+4
    if not n.args:
        return [fn]
    # A continuation row's indent is measured from the head row's first REAL
    # token, not from where the row starts: a `{- c -}` riding in front of `fn`
    # pushes that token right, and an argument indented from `col` alone then
    # reads as a DEDENT and ends the expression. (`{- k7 -} item` ⏎ `····Ok` is
    # not `item Ok`; the parser stops at `item`.) So the argument column steps
    # off the real token.
    pre = getattr(n.fn, "pre", None)
    argcol = col + (len("{- " + pre + " -} ") if pre else 0) + INDENT
    if breaks[0]:
        # A comment above the FIRST argument takes it off the head row too --
        # there is nothing for `fn` to glue to.
        out = [fn]
        rest = list(zip(n.args, breaks))
    else:
        a0col = col + len(fn) + 1
        a0 = emit(n.args[0], a0col)
        out = [fn + " " + a0[0]] + a0[1:]
        rest = list(zip(n.args[1:], breaks[1:]))
    for a, brk in rest:
        if brk:
            out += comment_lines(brk, argcol)
        al = emit(a, argcol)
        out.append(pad(argcol) + al[0])
        out += al[1:]
    return out




def emit_binop(n, col):
    ops = n.ops
    if not n.broken and not any(multiline(o) for o in n.operands):
        parts = [one_line(n.operands[0])]
        for i, op in enumerate(ops):
            parts.append(op + " " + one_line(n.operands[i + 1]))
        return [" ".join(parts)]
    head = emit(n.operands[0], col)
    out = list(head)
    for i, op in enumerate(ops):
        prefix = op + " "
        ocol = col + INDENT + len(prefix)
        ol = emit(n.operands[i + 1], ocol)
        out.append(pad(col + INDENT) + prefix + ol[0])
        out += ol[1:]
    return out


def emit_if(n, col):
    inline = (not n.broken and not multiline(n.cond)
              and not multiline(n.then) and not multiline(n.els))
    if inline:
        return ["if " + one_line(n.cond) + " then "
                + one_line(n.then) + " else " + one_line(n.els)]
    if multiline(n.cond):
        # A condition that spans rows, in one of the two ways an author can
        # write it. This emitter had NEITHER -- `one_line(n.cond)` below
        # asserts -- so a condition could never carry anything that ends a row,
        # and `if <cond> then` on one row was the only header ever generated.
        #
        # `flat_head` is the one that matters. It keeps `if` and `then` on the
        # header's own logical row and lets the CONDITION wrap it, which is
        # what an author writes when the break comes from a comment rather than
        # from choosing to stack. It is also the only one of the two that
        # reaches the header bug: the broken form below already tells the
        # renderer "vertical" through the source rows, so the header never has
        # to work it out from the comment.
        if n.flat_head:
            crows = emit(n.cond, col + 3)
            out = ["if " + crows[0]] + crows[1:]
            out[-1] = out[-1] + " then"
        else:
            out = ["if"]
            out += own_line(n.cond, col + INDENT)
            out.append(pad(col) + "then")

        out += own_line(n.then, col + INDENT)
        if not n.no_blank:
            out.append("")
        out.append(pad(col) + "else")
        out += own_line(n.els, col + INDENT)
        return out
    cond = one_line(n.cond)
    out = ["if " + cond + " then"]

    out += own_line(n.then, col + INDENT)
    if not n.no_blank:
        out.append("")
    if n.chain_else and isinstance(n.els, If):
        # `else if c then` — the else branch's own rows glued onto the `else`
        # row. Its continuation rows are computed from `col`, so its branch
        # bodies land at `col + INDENT` alongside this one's, and its own
        # `else` lines up with this one. A chained inner `if` that emits INLINE
        # glues as a single row (`else if c then 0 else 1`), which is legal and
        # is what a partly-flat author writes. The `isinstance` guard is not
        # decoration: the shrinker replaces expression slots with `Int(0)`, so
        # the flag can outlive the `If` it was set for.
        rows = emit(n.els, col)
        out.append(pad(col) + "else " + rows[0])
        out += rows[1:]
        return out
    out.append(pad(col) + "else")
    out += own_line(n.els, col + INDENT)
    return out


def emit_when(n, col):
    if multiline(n.scrut):
        # The two header shapes `emit_if` grew, for the same reasons.
        if n.flat_head:
            srows = emit(n.scrut, col + 5)
            out = ["when " + srows[0]] + srows[1:]
            out[-1] = out[-1] + " is"
        else:
            out = ["when"]
            out += own_line(n.scrut, col + INDENT)
            out.append(pad(col) + "is")
    else:

        out = ["when " + one_line(n.scrut) + " is"]

    for i, (pat, body, lead, glued) in enumerate(n.branches):
        if lead is not None:
            out += comment_lines(lead, col + INDENT)
        prows = emit_pat_rows(pat, col + INDENT)
        prows[-1] = prows[-1] + " ->"
        out.append(pad(col + INDENT) + prows[0])
        out += prows[1:]
        if glued and not multiline(body):
            # On the `->` row. The `not multiline` re-test is for the shrinker,
            # which can swap the body out from under the flag.
            out[-1] = out[-1] + " " + one_line(body)
        else:
            out += own_line(body, col + 2 * INDENT)
        if i != len(n.branches) - 1 and n.blanks:
            out.append("")
    return out


def emit_let(n, col):
    out = ["let"]
    bcol = col + INDENT
    for b in n.binds:
        if b.lead is not None:
            out += comment_lines(b.lead, bcol)
        if b.sig is not None:
            # `name : Type` on its own line directly above the binding (no
            # blank between), exactly like a top-level signature.
            out.append(pad(bcol) + emit_pat(b.lhs) + " : " + emit_type(b.sig))
        head = emit_binding(b, bcol)
        line0 = head[0]
        if b.trailing is not None:
            # trailing comment rides the last line of the value
            head = head[:-1] + [head[-1] + " " + comment_text(b.trailing)] \
                if len(head) > 1 else [line0 + " " + comment_text(b.trailing)]
        out.append(pad(bcol) + head[0])
        out += head[1:]
    out.append(pad(col) + "in")
    out += own_line(n.body, col)
    return out


def emit_binding(b, col):
    """`lhs <params> = val` at column `col` (headless line0). A local function
    binding (`b.params` non-empty) puts its parameters after the name, exactly
    like a top-level declaration. A block/multiline value — or a single-line one
    the author chose to drop (`b.val_below`) — goes on its own line indented +4;
    otherwise it hangs after `= `."""
    rows = append_params(emit_pat_rows(b.lhs, col), b.params, col)
    if multiline(b.val) or b.val_below:
        rows[-1] = rows[-1] + " ="
        return rows + own_line(b.val, col + INDENT)
    rows[-1] = rows[-1] + " = "
    vl = emit(b.val, _end_col(rows, col))
    rows[-1] = rows[-1] + vl[0]
    return rows + vl[1:]


def emit_lambda(n, col):
    if multiline(n.body) or n.body_below:
        # Neither comment can be set here: `mk_lambda` attaches them only to a
        # single-line body, and sets `body_below` only when neither is attached.
        # A leading comment would move the `\` off `col` while `own_line` keeps
        # the body at `col + INDENT`, which is the child-misalignment `E.pre`'s
        # docstring rules out.
        rows = append_params(["\\"], n.params, col, first_sep="")
        rows[-1] = rows[-1] + " ->"
        return rows + own_line(n.body, col + INDENT)
    lead = ("{- " + n.pre + " -} ") if n.pre else ""
    body_lead = ("{- " + n.body_pre + " -} ") if n.body_pre else ""
    rows = append_params([lead + "\\"], n.params, col, first_sep="")
    rows[-1] = rows[-1] + " -> " + body_lead
    bl = emit(n.body, _end_col(rows, col))
    rows[-1] = rows[-1] + bl[0]
    return rows + bl[1:]


def _cont_head(st):
    r"""One step's row, without its indent: `seed <| {- c -} \p q ->`."""
    gap = (comment_text(st.gap) + " ") if st.gap else ""
    return (one_line(st.seed) + " <| " + gap + "\\"
            + " ".join(emit_param(p) for p in st.params) + " ->")


def emit_continuation(n, col):
    if n.staircase:
        # The pre-#33 spelling: the lambda drops below its `<|` and its body
        # drops again, so each step sits two indents deeper than the last.
        # Comments are not written into this form — `mk_continuation` attaches
        # them only to the aligned one, where every step shares a column and a
        # run above one step reads the same way at any depth.
        out = []
        c = col
        for i, st in enumerate(n.steps):
            head = one_line(st.seed) + " <|"
            out.append(head if i == 0 else pad(c) + head)
            out.append(pad(c + INDENT) + "\\"
                       + " ".join(emit_param(p) for p in st.params) + " ->")
            c += 2 * INDENT
        return out + own_line(n.body, c)

    out = [_cont_head(n.steps[0])]
    for st in n.steps[1:]:
        if st.lead is not None:
            out += comment_lines(st.lead, col)
        out.append(pad(col) + _cont_head(st))
    if n.body_lead is not None:
        out += comment_lines(n.body_lead, col + INDENT)
    return out + own_line(n.body, col + INDENT)


def emit_record(fields, base, broken, col):
    open_tok = "{ " + (base + " | " if base else "")
    if not fields and not base:
        return ["{}"]
    inline_ok = not broken and not any(multiline(v) for _, v in fields)
    if inline_ok:
        body = ", ".join(f + " = " + one_line(v) for f, v in fields)
        return [open_tok + body + " }"]
    out = []
    for i, (f, v) in enumerate(fields):
        prefix = (open_tok if i == 0 else ", ") + f + " = "
        vl = emit(v, col + len(prefix))
        line0 = prefix + vl[0]
        out.append(line0 if i == 0 else pad(col) + line0)
        out += vl[1:]
    out.append(pad(col) + "}")
    return out


def emit_array(n, col):
    if not n.items:
        return ["[]"]
    if not n.broken and not any(multiline(v) for v in n.items):
        return ["[ " + ", ".join(one_line(v) for v in n.items) + " ]"]
    out = []
    for i, v in enumerate(n.items):
        prefix = "[ " if i == 0 else ", "
        vl = emit(v, col + len(prefix))
        line0 = prefix + vl[0]
        out.append(line0 if i == 0 else pad(col) + line0)
        out += vl[1:]
    out.append(pad(col) + "]")
    return out


def emit_multiline_str(n, col):
    """`\"\"\"` at `col` (headless — the caller glues it after whatever
    precedes it, matching real Gren: the opener can follow other tokens on
    its row, e.g. `"prefix " ++ x ++ \"\"\"`). Content lines and the closing
    `\"\"\"` are absolute at `col` — every content row MUST be indented to AT
    LEAST that column (a real parser error otherwise: "Multi-line string
    lines are not indented equally"); a wholly empty row is the one exception
    and needs no padding at all. Rows may be indented DEEPER than `col`
    (`n.lines[i]` already includes any such extra indent as part of its own
    text) — only under-indenting is illegal.

    A `.pre` comment glued onto the opener (`{- c -} \"\"\"`) shifts where
    `\"\"\"` visually starts on ITS OWN row, and the required column tracks
    THAT position, not the caller's `col` — verified directly against the
    app (a content row indented only to `col` fails to parse once a glued
    prefix pushes the opener past it). So `col` widens by the prefix's width
    before it's used for anything after line 0."""
    prefix = ""
    if getattr(n, "pre", None) is not None:
        prefix = "{- " + n.pre + " -} "
    col = col + len(prefix)
    out = [prefix + '"""']
    for line in n.lines:
        out.append("" if line is None else pad(col) + line)
    close = pad(col) + '"""'
    if n.trailing is not None:
        close += " " + comment_text(n.trailing)
    out.append(close)
    return out


def own_line(n, ind):
    """Emit node on its own line(s) starting at absolute column `ind`."""
    ls = emit(n, ind)
    return [pad(ind) + ls[0]] + ls[1:]


def comment_text(c):
    """Render a comment as ONE string. Only valid for a `line` comment or a
    single-row `block` comment (`text` a plain `str`) — a multi-row `block`
    comment (`text` a `list[str]`, `Gen.maybe_multirow`'s shape, v1.25) has
    no single-string rendering by construction; callers that might see one
    use `comment_rows` instead."""
    kind, text = c
    return ("-- " + text) if kind == "line" else ("{- " + text + " -}")


def comment_rows(c):
    """Render ONE comment as a list of raw text ROWS — the multi-row-aware
    counterpart to `comment_text`. A `line` comment, or a `block` comment
    with plain `str` content, is always exactly one row (delegates to
    `comment_text`); a `block` comment whose content is a `list[str]`
    (`Gen.maybe_multirow`'s shape, v1.25 — one element per physical content
    line) becomes one row per element, `{-` glued onto the first and `-}`
    onto the last — mirroring exactly how the app renders a genuinely
    multi-row block comment, verified directly against it before wiring in."""
    kind, text = c
    if not isinstance(text, list):
        return [comment_text(c)]
    rows = list(text)
    rows[0] = "{- " + rows[0]
    rows[-1] = rows[-1] + " -}"
    return rows


def emit_comment_chain(chain):
    """Render a trailing comment CHAIN (`Gen.comment_chain`'s shape, a
    non-empty list of comments) as a list of raw text ROWS. Each link's own
    rows (`comment_rows`) are appended in turn; a link after the first is
    GLUED onto the previous link's LAST row with a space rather than started
    on a fresh row — the chain rule ("Trailing a comment that trails a
    name", docs/sorting.md): a comment starting on the row the previous one
    ends belongs to the same run. A multi-row link (v1.25) contributes its
    own extra rows the same way a genuinely multi-row single comment would;
    verified directly against the app that this composes correctly (a
    multi-row `block` link followed by a `line` link glues the `line` onto
    the block's closing row, exactly as a single-row chain would)."""
    rows = []
    for i, c in enumerate(chain):
        crows = comment_rows(c)
        if i == 0:
            rows = crows
        else:
            rows[-1] = rows[-1] + " " + crows[0]
            rows.extend(crows[1:])
    return rows


def _append_trailing(out, line, chain):
    """Append `line` to `out`, gluing a trailing CHAIN's first row onto it
    (or appending `line` bare if `chain` is `None`) and any further rows —
    a multi-row link, v1.25 — as their own rows right after it."""
    if chain is None:
        out.append(line)
        return
    rows = emit_comment_chain(chain)
    out.append(line + " " + rows[0])
    out.extend(rows[1:])


def _append_own_line(out, ind, c):
    """Append ONE comment on its own line(s) at indent `ind` — the
    multi-row-aware (v1.25) counterpart of `out.append(pad(ind) +
    comment_text(c))`. Only the FIRST row gets the structural indent;
    continuation rows already carry their own (possibly zero) leading
    whitespace, since a block comment's continuation-line column has no
    legality floor at all — verified directly against the app, unlike a
    multi-line STRING's "not indented equally" rule."""
    rows = comment_rows(c)
    out.append(pad(ind) + rows[0])
    out.extend(rows[1:])


def comment_lines(c, ind):
    """A leading comment — or a RUN of them, one per row — at column `ind`.

    A run reaches the two INNER own-line slots (`when` branch, `let` binding)
    since 2026-08-09. Every other gate that varies run length varies it over the
    fixed corpus (`fuzz-idempotency.py --run`/`--mix`) or the matrix's own
    vocabulary; neither reaches a run inside randomly generated structure, which
    is where a rule about a comment's NEIGHBOUR meets a conjunction of features
    nobody wrote by hand. A single comment still arrives as a bare tuple and
    renders exactly as it did."""
    run = c if isinstance(c, list) else [c]
    out = []
    for member in run:
        out += [pad(ind) + row for row in comment_rows(member)]
    return out


def emit_doc_comment(doc):
    """`{-| ... -}` doc comment, always at column 0 (module-level or a
    top-level declaration's own doc — Gren has no nested/local doc comments).
    `doc` is either a str (one-line shorthand, `{-| text -}`) or a list of
    raw content lines (opener/closer alone on their own lines, content
    verbatim at column 0 — per README divergence #11, gren-format NEVER
    reindents or reflows a doc comment's body, unlike a plain `{- -}` block
    comment). A multi-line doc missing a blank line before `-}` gets one
    inserted by the formatter (a stable, idempotent one-time normalization,
    verified directly against the app) — not modeled here, since including
    or omitting a trailing blank in the input is equally safe either way."""
    if isinstance(doc, str):
        return ["{-| " + doc + " -}"]
    return ["{-|"] + list(doc) + ["-}"]


def emit_leading(d):
    """A declaration's leading lines: its doc comment if it has one,
    otherwise its regular own-line comments (mutually exclusive — a decl
    never gets both, to avoid the untested "comment stacked above a doc
    comment" combination)."""
    if getattr(d, "doc", None) is not None:
        return emit_doc_comment(d.doc)
    if d.lead:
        return [comment_text(c) for c in d.lead]
    return []


def emit_pat(p):
    if isinstance(p, PVar):  return p.name
    if isinstance(p, PWild): return "_" + p.name
    if isinstance(p, PInt):  return _int_text(p.v, p.hex)
    if isinstance(p, PStr):  return '"' + p.v + '"'
    if isinstance(p, PChar): return "'" + p.v + "'"
    if isinstance(p, PRecord): return "{ " + ", ".join(p.fields) + " }"
    if isinstance(p, PArray):
        if not p.items:
            return "[]"
        return "[ " + ", ".join(emit_pat(i) for i in p.items) + " ]"
    if isinstance(p, PCtor):
        qname = (p.mod + "." + p.name) if p.mod else p.name
        if not p.args:
            return qname
        parts = []
        for a in p.args:
            s = emit_pat(a)
            if isinstance(a, PCtor) and a.args:
                s = "(" + s + ")"
            # A ctor's own argument slot is parsed without alias-awareness
            # (`Compiler.Parse.Pattern`'s `parserNoAlias`), so a bare `n as
            # whole` there doesn't parse at all — verified directly against
            # the app (`Just (n as whole) -> ...` needs exactly this wrap;
            # `Just (Nothing as whole)` still fails even wrapped once, since
            # the alias base itself ALSO needs its own inner paren, already
            # supplied by the `PAs` case below).
            elif isinstance(a, PAs):
                s = "(" + s + ")"
            parts.append(s)
        return qname + " " + " ".join(parts)
    if isinstance(p, PAs):
        inner = emit_pat(p.inner)
        # A `PAs` inner needs its own parens too, same reason as PCtor/PInt —
        # `x as a as b` bare fails to parse; `(x as a) as b` is required
        # (verified directly against the app: `Gen.pattern`'s alias-of-an-
        # alias addition).
        if isinstance(p.inner, (PCtor, PInt, PAs)):
            inner = "(" + inner + ")"
        return inner + " as " + p.name
    raise ValueError("emit_pat: " + type(p).__name__)


def emit_param(p):
    """A pattern in a function/lambda/let-binding PARAMETER slot. A bare
    `PAs` there DOES parse on its own (`f n as whole = whole` is legal,
    confirmed directly against the app) — but if the alias base is itself a
    multi-token constructor-with-argument, the ctor's own argument slot
    doesn't reach across the `as` at all: `f Just n as whole = whole`
    silently reparses as TWO separate params (`Just` a bare 0-arg pattern,
    `n as whole` the next param) rather than failing — a different AST, not
    a parse error, so no oracle would catch the drift. One extra pair of
    parens around the WHOLE alias sidesteps this uniformly for every inner
    kind (var/0-arg-ctor/ctor-with-arg/array/record), matching the exact
    canonical form gren-format itself always normalizes a param-position
    alias to — verified directly against the app for each kind before
    wiring in."""
    s = emit_pat(p)
    if isinstance(p, PAs):
        s = "(" + s + ")"
    return s


# ── author-broken (multi-row) patterns ─────────────────────────────────────
# Every other gate in this repo renders a pattern on one row: `emit_pat` has no
# multi-row path, and until 2026-08-09 `matrix-syntax.py` wrote every lambda as
# `\q ->`. So a pattern the AUTHOR broke across rows had no case anywhere — the
# axis that, closed in the matrix, immediately found the `makeMultilineLambdaArgBox`
# column-loss bug. This is that axis inside random nesting.

def _end_col(rows, col):
    """The column just past the last row's text.

    Row 0 of an emitted group is HEADLESS — its caller supplies the padding, so
    it starts at `col` — while every later row already carries its own absolute
    padding. Getting this backwards silently mis-columns only the multi-row
    case, which is exactly the case with no prior coverage."""
    return len(rows[-1]) + (col if len(rows) == 1 else 0)


def emit_pat_rows(p, col, flat=emit_pat):
    """A pattern as ROWS (row 0 headless, later rows self-padded).

    Only a pattern carrying a baked `broken` flag renders across rows, and only
    ever the OUTERMOST pattern of a parameter slot — `Gen.break_pattern` sets it
    nowhere else. That is the same restriction `emit_type_multiline` puts on a
    signature's type, and it keeps `emit_pat` the single-line renderer every
    nested position still calls.

    **The continuation column is free**, which is what makes this cheap to emit
    legally. Verified against the app for all five slots (lambda / declaration /
    let-binding param, `when` branch, `let` LHS) at every column from 0 to
    base+5, comparing each broken authoring's parsed AST against the one-row
    authoring's with positions stripped — so a *silent misparse* would have
    shown up as a different tree rather than as a parse error (the probe's
    detector was checked against a known such case, `fn Just n` vs
    `fn (Just n)`). A pattern is simply not layout-sensitive the way an
    expression is.

    The baked delta is kept small anyway, and clamped away from column 0: an
    item at column 0 reads as a new top-level declaration, and divergence #31
    already owns that shape."""
    if not getattr(p, "broken", False):
        return [flat(p)]
    cont = max(1, col + p.cont_delta)
    if isinstance(p, PRecord):
        parts = ["{ " + p.fields[0]] + [", " + f for f in p.fields[1:]]
        close = "}"
    else:
        parts = ["[ " + emit_pat(p.items[0])] + [", " + emit_pat(i)
                                                 for i in p.items[1:]]
        close = "]"
    if p.close_glued:
        parts[-1] = parts[-1] + " " + close
    else:
        parts.append(close)
    return [parts[0]] + [pad(cont) + s for s in parts[1:]]


def append_params(rows, params, col, first_sep=" "):
    """Append a parameter list to `rows`, any parameter of which may itself
    render across rows. `col` is where row 0 of `rows` starts."""
    for i, p in enumerate(params):
        rows[-1] = rows[-1] + (first_sep if i == 0 else " ")
        pr = emit_pat_rows(p, _end_col(rows, col), flat=emit_param)
        rows[-1] = rows[-1] + pr[0]
        rows = rows + pr[1:]
    return rows


def broken_patterns(m):
    """Every pattern in `m` carrying a baked break, for the shrinker."""
    for d in m.decls:
        if not isinstance(d, Decl):
            continue
        for p in d.params:
            if getattr(p, "broken", False):
                yield p
        for node in _all_nodes(d.body):
            if isinstance(node, Lambda):
                ps = node.params
            elif isinstance(node, When):
                ps = [br[0] for br in node.branches]
            elif isinstance(node, Let):
                ps = [b.lhs for b in node.binds] + [q for b in node.binds
                                                    for q in b.params]
            else:
                continue
            for p in ps:
                if getattr(p, "broken", False):
                    yield p


# ───────────────────────────── type signatures ─────────────────────────────
# emit_type renders a type as ONE line — used for nested/inner types (record
# fields, app args, a paren'd atom) which are never author-broken on their
# own. emit_type_multiline is the top-level entry point for a signature / type
# alias RHS, where the author's flat-vs-broken choice is baked in.

def emit_type(t):
    # t is a small tuple-based type IR built by gen_type
    kind = t[0]
    if kind == "con":  return t[1]
    if kind == "var":  return t[1]
    if kind == "app":  return t[1] + " " + " ".join(_type_atom(a) for a in t[2])
    if kind == "arrow": return " -> ".join(emit_type(x) for x in t[1])
    if kind == "record":
        # Fields are (name, type, lead) triples; `lead` is only ever non-None
        # on a `top` record generated `broken` (see Gen.gen_type), which
        # always renders through emit_type_multiline's own-line branch
        # instead of reaching here — so it's structurally guaranteed None
        # whenever this flat, single-line join runs.
        return "{ " + ", ".join(f + " : " + emit_type(ft) for f, ft, _ in t[1]) + " }"
    if kind == "exrecord":
        # Extensible record `{ base | field : T, … }`. Emitted inline like any
        # record type; the formatter breaks it (base on the `{` line, `|`/`,`
        # fields +4 beneath) only when the author wrote it broken — handled
        # by emit_type_multiline for a `top`, `broken` record (see there);
        # this flat join is for every other (always comment-free) occurrence.
        base, fields = t[1], t[2]
        return "{ " + base + " | " + ", ".join(f + " : " + emit_type(ft) for f, ft, _ in fields) + " }"
    if kind == "paren":
        return "(" + emit_type(t[1]) + ")"
    if kind == "where":
        # A record field's type and its predicate (geng-lang Dnene15).
        return emit_type(t[1]) + " where " + t[2]
    if kind == "named":
        # Geng's `(name : Type)` and `(name : Type where predicate)` (geng-lang
        # D814), already in the formatter's one-line shape (D820).
        _, name, inner, pred, moved = t
        return "(" + ("taken " if moved else "") + name + " : " + emit_type(inner) + (" where " + pred if pred else "") + ")"
    raise ValueError("emit_type")

def _type_atom(t):
    s = emit_type(t)
    if t[0] in ("app", "arrow"):
        return "(" + s + ")"
    return s


def _flatten_arrow(t):
    """gen_type's "arrow" branch can recursively nest an arrow inside one of
    its own elements (e.g. `("arrow", [("arrow", [A, B]), C])`) — harmless for
    single-line emit_type (string-joining with the same " -> " separator is
    associative, so it renders identically to a flat chain), but the per-line
    segment breaker below needs the TRUE flat segment list, matching how the
    type is actually written: `A -> B -> C` is always one flat chain, and the
    only way to make a sub-arrow its own segment is to wrap it in `paren`
    (which this does NOT recurse into — a paren'd arrow is genuinely one
    opaque segment, e.g. `(String -> Bool)` in README's own example)."""
    if t[0] != "arrow":
        return [t]
    out = []
    for x in t[1]:
        out += _flatten_arrow(x)
    return out


def emit_record_type(kind, base, fields):
    """Multi-line record TYPE — a `top`, `broken` record/exrecord from
    `Gen.gen_type` (fields are (name, type, lead) triples). Returned lines are
    in LOCAL coordinates (0 = the record's own `{` column); the caller pads
    every line by the enclosing INDENT, same as emit_type_multiline's arrow
    branch. Two shapes, both verified directly against the app:

    plain, field 0 glues onto the `{` line, every other field gets its own
    `, f : T` line at column 0 (RecordTypeLayoutByAuthor/Vertical,
    SignatureRecordTypeComment):

        { f0 : T0
        , f1 : T1
        }

    extensible, `base` is alone on the `{` line, and EVERY field (including
    0) gets its own `| `/`, ` line at column INDENT — so field 0 can carry a
    lead comment too, unlike the plain shape (RecordTypeLayoutByAuthor/
    ExtVertical, ExtensibleRecordTypeTrailingComment):

        { base
            | f0 : T0
            , f1 : T1
            }

    A field's `lead` (own-line comment right before its own line) rides at
    the SAME column as the field lines — confirmed against the app: it is
    NOT glued to the record's own `{`/base line."""
    if kind == "exrecord":
        lines = ["{ " + base]
        fcol = INDENT
    else:
        lines = []
        fcol = 0
    for i, (f, ft, lead) in enumerate(fields):
        if kind == "record" and i == 0:
            lines.append("{ " + f + " : " + emit_type(ft))
            continue
        if lead is not None:
            lines.append(pad(fcol) + comment_text(lead))
        prefix = "| " if (kind == "exrecord" and i == 0) else ", "
        lines.append(pad(fcol) + prefix + f + " : " + emit_type(ft))
    lines.append("}")
    return lines


def emit_type_multiline(t, broken, arrow_comment=None):
    """Emit a top-level signature/alias type. Per README "Type
    signatures": written across rows, the canonical shape puts each `->`
    segment on its own line, `->` leading each continuation — so this only
    ever applies when `t` is an arrow chain; a non-arrow RHS (record, con,
    var, app) has no `->` boundary to break at and always stays inline.

    A `top`, `broken` record/exrecord (see `Gen.gen_type`) is the other
    multi-line shape a type can take, independent of the arrow-breaking
    `broken` parameter below — its OWN broken flag lives in the tuple
    (`t[-1]`), checked first since a record/exrecord is never itself an arrow.

    `arrow_comment`, if given, is `(seg_idx, (kind, text))` — a comment riding
    the `->` that leads `segs[seg_idx]` (README divergence #5). A single-line
    block comment glues onto the SAME line as its segment (`-> {- k -} Type`);
    a line comment can't share a line with anything after it, so the segment
    drops to its own next line with no `->` prefix (it's a continuation of
    the same arrow step, not a new one)."""
    if t[0] in ("record", "exrecord") and t[-1]:
        if t[0] == "record":
            fields = t[1]
            return emit_record_type("record", None, fields)
        base, fields = t[1], t[2]
        return emit_record_type("exrecord", base, fields)
    if not broken or t[0] != "arrow":
        return [emit_type(t)]
    segs = _flatten_arrow(t)
    lines = [emit_type(segs[0])] + ["-> " + emit_type(s) for s in segs[1:]]
    if arrow_comment is not None:
        idx, c = arrow_comment
        kind, _ = c
        if 0 < idx < len(lines):
            if kind == "line":
                lines[idx:idx + 1] = ["-> " + comment_text(c), emit_type(segs[idx])]
            else:
                lines[idx] = "-> " + comment_text(c) + " " + emit_type(segs[idx])
    return lines


# ───────────────────────── type alias / union emission ─────────────────────
# Per README: a `type alias` RHS and a custom type's variant list ALWAYS drop
# to their own line(s) below the header, indented 4 — never glued to `=`, even
# when they'd fit on one line.

def emit_type_alias(d):
    header = "type alias " + d.name + "".join(" " + p for p in d.params) + " ="
    return [header] + [pad(INDENT) + l
                        for l in emit_type_multiline(d.rhs, d.broken, d.arrow_comment)]


def emit_variant_payload(payload):
    kind, val = payload
    if kind == "record":
        # A variant payload record is always flat/comment-free (never `top`,
        # so `gen_type` never applies to it — it's built by hand in
        # Gen.variant_payload) — pass broken=False to match emit_type's
        # 3-element "record" tuple shape.
        return emit_type(("record", val, False))
    return " ".join(_type_atom(t) for t in val)


def ctx_text(ctx):
    """A constraint context and its `=>`, or nothing: one constraint bare, two
    or more parenthesized, as the grammar needs to see where the list ends."""
    if not ctx:
        return ""
    parts = [c + " " + v for c, v in ctx]
    if len(parts) == 1:
        return parts[0] + " => "
    return "(" + ", ".join(parts) + ") => "


def emit_class(d):
    head = "class " + d.name + " " + d.var
    if not d.methods:
        return [head]
    out = [head + " where"]
    for i, (m, ctx, t) in enumerate(d.methods):
        doc = d.method_docs[i] if d.method_docs else None
        if doc:
            # the opener at the method's column, later rows where drawn
            out.append(pad(INDENT) + doc[0])
            out.extend(doc[1:])
        out.append(pad(INDENT) + m + " : " + ctx_text(ctx) + emit_type(t))
    return out


def emit_instance(d):
    out = ["instance " + ctx_text(d.ctx) + d.cls + " " + _type_atom(d.head) + " where"]
    for i, m in enumerate(d.methods):
        if i > 0:
            out.append("")
        out += [(pad(INDENT) + l) if l else l for l in emit_function_decl(m)]
    return out


def emit_extern(d):
    out = []
    for pure, lang, names in d.impls:
        out.append("@" + ("externPure" if pure else "extern") + "(" + lang
                   + "".join(', "' + n + '"' for n in names) + ")")
    out.append(d.name + " : " + emit_type(d.sig))
    if d.body is not None:
        out += emit_function_decl(d.body)
    return out


def emit_union(d):
    header = "type " + d.name + "".join(" " + p for p in d.params)
    parts = []
    for i, v in enumerate(d.variants):
        s = ("= " if i == 0 else "| ")
        body = v.name
        if v.payload is not None:
            body += " " + emit_variant_payload(v.payload)
        if v.trailing is not None:
            body += " " + comment_text(v.trailing)
        if v.doc is None:
            s += body
        else:
            rows, gap, below = v.doc
            # The doc's later rows are written at their own columns, so they
            # are joined bare; the name follows the last row's `-}`, or sits
            # on the row below it at the separator's column + 2.
            s = s[:1] + pad(gap) + "\n".join(rows)
            s += ("\n" + pad(INDENT + 2) + body) if below else (" " + body)
        parts.append(s)
    lines = [header]
    if d.derives:
        lines.insert(0, "@derive(" + ", ".join(d.derives) + ")")
    elif d.affine:
        lines.insert(0, "@affine")
    if not d.broken:
        lines.append(pad(INDENT) + " ".join(parts))
    else:
        for s, v in zip(parts, d.variants):
            if v.lead is not None:
                lines.append(pad(INDENT) + comment_text(v.lead))
            lines.append(pad(INDENT) + s)
    return lines



def emit_infix(d):
    """Always single-line — README: 'An infix declaration is always written
    on one line' — the generator never author-breaks it (the formatter
    collapses a broken one anyway; see the checked-in InfixWrapped fixture,
    which covers that collapse directly)."""
    out = emit_leading(d)
    line = "infix %s %d (%s) = %s" % (d.assoc, d.prec, d.symbol, d.fn)
    if d.trailing is not None:
        line += " " + comment_text(d.trailing)
    out.append(line)
    return out


def _import_head_rows(mod, inner):
    """The `import <mod>` head as rows, with `inner` between the two.

    The module name rides the comment's LAST row, so a multi-row comment ends
    on the import's own first row rather than above it. Returned as rows (not
    one string) because only the last row can carry `as` / `exposing`.
    """
    rows = comment_rows(inner)
    rows = ["import " + rows[0]] + rows[1:]
    rows[-1] = rows[-1] + " " + mod
    return rows


def emit_import(imp):
    """Emit one `import` statement, preceded by its own boundary lines and
    possibly broken across lines to carry a comment on one `exposing` item.

    Emission order is `anchor`, blank, `lead`, import — and the order is the
    whole point: an own-line comment ABOVE the blank line leads nothing and
    stays put, while one BELOW it (directly above the import) belongs to that
    import and travels with it. The two shapes are a comment on either side of
    the same blank line, so nothing but this ordering distinguishes them.
    `lead` may be a STACK of own-line comments (docs/sorting.md's "stacked
    own-line comments" gap); `glued_lead`, mutually exclusive with `lead`, is
    a single block comment glued to the front of `import` on the same row
    (`{- c -} import Foo`, `LeadsInline` — the other named gap)."""
    out = []
    if imp.anchor is not None:
        _append_own_line(out, 0, imp.anchor)
    if imp.blank:
        out.append("")
    if imp.lead:
        for c in imp.lead:
            _append_own_line(out, 0, c)
    head_rows = (["import " + imp.mod] if imp.inner is None
                 else _import_head_rows(imp.mod, imp.inner))
    if imp.glued_lead is not None:
        rows = comment_rows(imp.glued_lead)
        out.extend(rows[:-1])
        head_rows[0] = rows[-1] + " " + head_rows[0]
    out.extend(head_rows[:-1])
    head = head_rows[-1]
    if imp.as_name is not None:
        head += " as " + imp.as_name
    if imp.exposing is None or imp.exposing == "(..)":
        line = head if imp.exposing is None else head + " exposing (..)"
        _append_trailing(out, line, imp.trailing)
        return out
    items = imp.exposing
    if imp.item_lead is None and imp.item_trailing is None:
        line = head + " exposing (" + ", ".join(items) + ")"
        _append_trailing(out, line, imp.trailing)
        return out
    lead_idx, lead_c = imp.item_lead if imp.item_lead is not None else (None, None)
    trail_idx, trail_c = imp.item_trailing if imp.item_trailing is not None else (None, None)
    out.append(head + " exposing")
    for i, it in enumerate(items):
        if i == lead_idx:
            _append_own_line(out, INDENT, lead_c)
        prefix = "( " if i == 0 else ", "
        line = pad(INDENT) + prefix + it
        _append_trailing(out, line, trail_c if i == trail_idx else None)
    close = pad(INDENT) + ")"
    _append_trailing(out, close, imp.trailing)
    return out


# ───────────────────────────── module emission ────────────────────────────

def render_exposing_flat(exposing):
    """The header export list on one line: `(..)` verbatim, or `(a, B(..))`."""
    if isinstance(exposing, str):
        return exposing
    return "(" + ", ".join(exposing) + ")"


def emit_header_exposing(m, head):
    """Rows for `<head> exposing <list>`, flat or one item per row.

    The broken form is the same shape `emit_import` produces for an import's
    `exposing`, and for the same reason: an item comment only has a row to sit
    on once the list is broken. `header_trailing` rides the header's LAST row —
    the `(..)` or the closing `)` — which is where a trailing comment on the
    module header actually lands."""
    items = m.exposing
    if isinstance(items, str) or not m.exposing_broken:
        line = head + " exposing " + render_exposing_flat(items)
        out = []
        _append_trailing(out, line, m.header_trailing)
        return out
    lead_idx, lead_c = (m.exposing_item_lead
                        if m.exposing_item_lead is not None else (None, None))
    trail_idx, trail_c = (m.exposing_item_trailing
                          if m.exposing_item_trailing is not None else (None, None))
    out = [head + " exposing"]
    for i, it in enumerate(items):
        if i == lead_idx:
            _append_own_line(out, INDENT, lead_c)
        line = pad(INDENT) + ("( " if i == 0 else ", ") + it
        _append_trailing(out, line, trail_c if i == trail_idx else None)
    close = pad(INDENT) + ")"
    _append_trailing(out, close, m.header_trailing)
    return out


def emit_module(m):
    # Always plain `module`: Geng refuses `port module` and `effect module`
    # headers (geng-lang m1b-source.md §SO20, D280).
    head = "module " + m.name
    header = emit_header_exposing(m, head)
    if m.doc is not None:
        # Module doc: exactly one blank line after the header, verified
        # directly against the app — then the SAME import/decl spacing logic
        # applies as if the doc were part of the header block (one blank
        # before imports if any follow, else the standard two blanks before
        # the first top-level declaration).
        header.append("")
        header += emit_doc_comment(m.doc)
    lines = header + [""]
    for imp in m.imports:
        lines += emit_import(imp)
    if m.imports:
        # Only meaningful below an actual import — with no imports at all this
        # would just be a leading comment on the first declaration, a shape
        # emit_decl already covers. The shrinker can delete every import, so
        # this guard is load-bearing, not just a generation-time nicety.
        for c in m.imports_tail:
            _append_own_line(lines, 0, c)
        lines.append("")
    lines.append("")
    for d in m.infixes:
        lines += emit_infix(d)
    if m.infixes:
        lines.append("")
        lines.append("")
    body = []
    for i, d in enumerate(m.decls):
        body += emit_decl(d)
        if i != len(m.decls) - 1:
            body.append("")
            body.append("")
    return "\n".join(lines + body) + "\n"


def emit_decl(d):
    if isinstance(d, TypeAliasDecl):
        core = emit_type_alias(d)
    elif isinstance(d, UnionDecl):
        core = emit_union(d)
    elif isinstance(d, ClassDecl):
        core = emit_class(d)
    elif isinstance(d, InstanceDecl):
        core = emit_instance(d)
    elif isinstance(d, PrimDecl):
        core = ['@prim("' + d.prim + '")', d.name + " : " + emit_type(d.sig)]
    elif isinstance(d, ExternDecl):
        core = emit_extern(d)
    else:
        return emit_function_decl(d)
    out = emit_leading(d)
    out += core
    if d.trailing is not None:
        out[-1] = out[-1] + " " + comment_text(d.trailing)
    return out


def emit_function_decl(d):
    out = emit_leading(d)
    if d.sig is not None and getattr(d, "capability", False):
        out.append(d.capability)
    ctx = getattr(d, "ctx", [])
    if d.sig is not None:
        # A `top`, `broken` record/exrecord sig (see Gen.gen_type) also needs
        # the multiline path, same as a broken arrow — checked via the type's
        # own embedded broken flag (t[-1]) since d.sig_broken only ever tracks
        # arrow-breaking (it's False for a record sig by construction).
        sig_is_broken_record = d.sig[0] in ("record", "exrecord") and d.sig[-1]
        if (d.sig_broken and d.sig[0] == "arrow") or sig_is_broken_record:
            out.append(d.name + " :")
            segs = emit_type_multiline(d.sig, d.sig_broken, d.arrow_comment)
            if ctx and d.sig_broken and d.sig[0] == "arrow":
                # The context is a segment of its own (D116): its row, then
                # `=>` leading the type's first segment.
                out.append(pad(INDENT) + ctx_text(ctx)[:-len(" => ")])
                segs = ["=> " + segs[0]] + segs[1:]
            out += [pad(INDENT) + l for l in segs]
        else:
            out.append(d.name + " : " + ctx_text(ctx) + emit_type(d.sig))
        if d.sig_trailing is not None:
            # A CHAIN, like `d.trailing` — glue its first row onto the
            # signature's last row and let any further rows follow.
            rows = emit_comment_chain(d.sig_trailing)
            out[-1] = out[-1] + " " + rows[0]
            out.extend(rows[1:])
        if d.sig_lead:
            if d.sig_lead_spaced:
                out.append("")
            for c in d.sig_lead:
                _append_own_line(out, 0, c)
            if d.sig_lead_spaced:
                out.append("")
    rows = append_params([d.name], d.params, 0)
    if multiline(d.body) or d.body_below:
        rows[-1] = rows[-1] + " ="
        out += rows
        out += own_line(d.body, INDENT)
    else:
        rows[-1] = rows[-1] + " = "
        bl = emit(d.body, _end_col(rows, 0))
        rows[-1] = rows[-1] + bl[0]
        out += rows + bl[1:]
    if d.trailing is not None:
        out[-1] = out[-1] + " " + comment_text(d.trailing)
    return out


# ───────────────────────────── generator ──────────────────────────────────

class Gen:
    def __init__(self, rng, max_depth, comment_rate):
        self.rng = rng
        # Refinements' own stream (see `gen_type`), seeded from the first
        # one's state, which reading does not advance.
        self.named_rng = random.Random(hash(rng.getstate()[1]))
        # `taken` and `@affine`'s (geng-lang D920, D921), likewise.
        self.marks_rng = random.Random(hash(rng.getstate()[1]) + 1)
        # A record field's refinement's (geng-lang Dnene15), likewise.
        self.fields_rng = random.Random(hash(rng.getstate()[1]) + 2)
        # A predicate's remainders and `//` (geng-lang Dgmk6), likewise.
        self.remainders_rng = random.Random(hash(rng.getstate()[1]) + 3)
        # `@candidate` over a signed value (geng-lang Dgmk11), likewise.
        self.candidates_rng = random.Random(hash(rng.getstate()[1]) + 4)
        # A predicate's `Bitwise` calls by a constant (geng-lang Dgmk12),
        # likewise.
        self.bits_rng = random.Random(hash(rng.getstate()[1]) + 5)
        # Those calls between values and `popCount` (geng-lang Dgmk24),
        # likewise.
        self.bit_values_rng = random.Random(hash(rng.getstate()[1]) + 6)
        # A type argument named and refined, an array's element (geng-lang
        # Dgmk25, m4-refine-wrap.md §WR30), likewise.
        self.elements_rng = random.Random(hash(rng.getstate()[1]) + 7)
        # `meant` (geng-lang TO23), a variant's doc comment (TO24) and
        # `@measure` (TO14), likewise.
        self.meant_rng = random.Random(hash(rng.getstate()[1]) + 8)
        self.vdocs_rng = random.Random(hash(rng.getstate()[1]) + 9)
        self.measures_rng = random.Random(hash(rng.getstate()[1]) + 10)
        # a class method's doc comment (geng-lang geng-doc.md Dnene128)
        self.mdocs_rng = random.Random(hash(rng.getstate()[1]) + 11)
        self.mdoc_count = 0
        self.max_depth = max_depth
        self.crate = comment_rate
        self.cid = 0
        # Dynamically-scoped claim flag: set by `mk_multiline_str` when a
        # generated `MultilineStr` grabs its own trailing comment, read (and
        # save/restored) by `gen_body_with_trailing` — see that method.
        self._multiline_trailing_claimed = False
        self.vars = ["x", "y", "z", "acc", "item", "node"]
        self.fields = ["name", "count", "value", "next", "kind"]
        self.ctors = ["Just", "Nothing", "Ok", "Err", "Leaf", "Node"]
        self.mods = ["String", "Array", "Dict", "Maybe"]
        # Type-application heads paired with a realistic arg count, for richer
        # type application (`Dict String Int`, `Array (Array a)`) — see
        # `gen_type_app`. The parser this targets does not enforce arity, so the
        # count is cosmetic; these mirror Gren core types (`Array a`, `Maybe a`,
        # `Result e a`, `Dict k v`) so the generated types read as real code.
        self.type_apps = [("Array", 1), ("Maybe", 1), ("Result", 2), ("Dict", 2)]
        # Fake imported type names and operator symbols for import `exposing`
        # lists (`import Foo exposing (Alpha(..), (|=), value)`) — these name
        # things in OTHER modules, which a generated single module never
        # defines, so any parseable spelling is fine (verified they sort as
        # operators → types → values). Not reused for the module-header export
        # list, which draws only real declared names.
        self.exp_types = ["Alpha", "Bravo", "Gamma", "Delta"]
        self.exp_ops = ["(|=)", "(|.)", "(</>)", "(>>>)", "(<?>)"]
        # Bare (unparenthesized — `emit_infix` adds the parens) operator
        # symbols for `infix` fixity declarations. Each is built only from
        # `Compiler.Parse.Operator`'s accepted charset (+-/*=.<>:&|^?%!) and
        # confirmed distinct from its five reserved exact-match tokens
        # (".", "|", "->", "=", ":") — verified directly against the app
        # before use, alongside every other shape below.
        self.custom_ops = ["+++", "<+>", "^^", "%%", "&&&", "???", "<->", "==>", "**", "!!"]
        # Constructors declared by this module's own `union()` calls so far
        # (populated as decls are generated, in source order — see `union`).
        # [(name, kind)], kind in "none" / "record" / "value" (mirrors
        # `variant_payload`'s None / ("record", ...) / ("args", ...) shapes).
        # Referenced back from `leaf`/`pattern_base` (via `ctor_ref`/
        # `pctor_ref`) so a generated module actually constructs and matches
        # the unions it declares, instead of only ever declaring them — see
        # GENERATOR.md's "Remaining expansion targets".
        self.declared_ctors = []

    def value_below(self, val, p=0.35):
        """Should this single-line definition body go on the row BELOW its `=`?

        Both authorings are legal wherever they are offered, and they are
        different trees: the row a value starts on is what the formatter's
        author-driven layout and every comment glue-row test read. A
        multi-line value already renders below and is left alone — the flag
        would claim a choice that was not made."""
        return not multiline(val) and self.chance(p)

    def chance(self, p): return self.rng.random() < p
    def pick(self, xs):  return self.rng.choice(xs)

    def gen_body_with_trailing(self, gen_fn):
        """Run `gen_fn()` (a thunk building a decl/let-binding's value) and
        return `(value, trailing_comment_for_the_container)`. A `MultilineStr`
        ANYWHERE in that value — not just at the top: nested as a call's last
        argument, a binop's last operand, a record's last field, … — may end
        up rendering as the value's own last line, and `mk_multiline_str` may
        independently give IT a trailing comment (see GENERATOR.md's
        surrounding-expression addition). Two trailing comments would then
        collide on that one rendered line, merging into a single comment's
        text instead of staying distinct tokens (breaking the
        comment-preservation oracle's multiset check) — regardless of how
        deeply nested the multiline string is, or through how many
        containers, since none of them (`Call`/`Binop`/`Record`/`Array`/…)
        have a competing per-item comment mechanism of their own to
        disambiguate against.

        Rather than statically re-deriving "is this multiline string the
        rightmost rendered token" (a property of the renderer, not the tree —
        parens, container brackets, and layout choices all affect it), this
        tracks the claim DYNAMICALLY via `self._multiline_trailing_claimed`,
        save/restored around `gen_fn()` so a NESTED trailing-owning construct
        (a `let`'s own bindings, each independently calling this same method)
        doesn't leak its own claim into an outer caller's decision — only a
        claim that survives all the way to the top of `gen_fn()`, unconsumed
        by any inner scope, reaches this method's own read-back."""
        saved = self._multiline_trailing_claimed
        self._multiline_trailing_claimed = False
        val = gen_fn()
        claimed = self._multiline_trailing_claimed
        self._multiline_trailing_claimed = saved
        return val, (None if claimed else self.comment())

    def comment(self, kinds=("line", "block")):
        """Maybe return a fresh unique comment (kind, text), else None."""
        if not self.chance(self.crate):
            return None
        kind = self.pick(list(kinds))
        text = "k%d" % self.cid
        self.cid += 1
        return (kind, text)

    def forced_comment(self, kinds=("line", "block")):
        """A comment for a site that has ALREADY decided it wants one.

        `comment()` rolls the comment-rate dice itself, so a caller whose whole
        purpose is to place a comment (a run boundary, a section header) has to
        override that roll or it mostly gets None. The override stops at
        `--no-comments`, which promises structure only: rate 0 means no
        comments anywhere, not "no comments except the insistent ones"."""
        if self.crate <= 0:
            return None
        return self.comment(kinds) or (self.pick(list(kinds)),
                                       "k%d" % self.next_cid())

    def comment_run(self, max_len=2):
        """An own-line leading comment, sometimes a RUN of them.

        Distinct from `comment_chain`, which builds a run GLUED onto one row
        (each link starting on the row the previous one ends). Here every member
        gets a row of its own, so a `line` comment is legal in any position and
        the members may differ in kind — the composition axis
        (`fuzz-idempotency.py --mix`) inside random structure.

        Returns `None` or a non-empty list, so a caller that never wanted a run
        keeps the same `is None` test. A member may be multi-row: a run whose
        neighbour brings its own rows is a different question from one whose
        members are single-row, and it is the shape `spanTrailingOwnLine` and
        `commentRendersOwnLine` actually discriminate on."""
        first = self.comment()
        if first is None:
            return None
        run = [self.maybe_multirow(first, p=0.2)]
        while len(run) < max_len and self.chance(0.25):
            nxt = self.forced_comment()
            if nxt is None:
                break
            run.append(self.maybe_multirow(nxt, p=0.2))
        return run

    def forced_comments(self, n=1, kinds=("line", "block")):
        """`forced_comment` as a list — empty under `--no-comments`."""
        out = []
        for _ in range(n):
            c = self.forced_comment(kinds)
            if c is not None:
                out.append(c)
        return out

    def comment_chain(self, forced=False, max_len=3):
        """A trailing comment CHAIN: normally one comment, but sometimes 2-3
        chained together on the same row — docs/sorting.md's "Trailing a
        comment that trails a name" rule (a comment starting on the row the
        previous one ends joins its run, and the whole run travels with
        whatever it trails). Each link may independently be single- or
        multi-row (`maybe_multirow`, v1.25) — "starts on the row the
        previous one ends" collapses to "glued on the same row" only when
        both are single-row; a multi-row link glues the NEXT link onto its
        own closing row instead, which `emit_comment_chain` handles.

        A `line` comment eats the rest of its row, so it can only ever be the
        chain's LAST link — the loop below only extends past a `block`.
        Returns `None` (no trailing comment at all) or a non-empty list of
        comments, never a bare tuple, so every caller renders through
        `emit_comment_chain` uniformly regardless of chain length.

        `forced=True` mirrors `forced_comment` — the site has already decided
        it wants a comment and is only asking what shape; `forced=False`
        mirrors `comment` — the comment-rate dice decide whether there is one
        at all."""
        first = self.forced_comment() if forced else self.comment()
        if first is None:
            return None
        chain = [self.maybe_multirow(first)]
        while chain[-1][0] == "block" and len(chain) < max_len and self.chance(0.3):
            chain.append(self.maybe_multirow(self.forced_comment()))
        return chain

    def multirow_block_lines(self, first_word):
        """Extra continuation-line content for a multi-row `block` comment.

        Verified directly against the app before wiring in: a block
        comment's continuation lines have NO indentation-legality floor at
        all — even column 0 parses fine — unlike a multi-line STRING's "not
        indented equally" rule, so indentation here is purely a
        co-occurrence axis to fuzz, matching `multiline_string_line`'s
        randomized-indent style. A line's trailing whitespace is exercised
        too: the app right-trims it on reformat (also verified), which
        `comment_multiset`'s block-comment normalization already accounts
        for (GENERATOR.md v1.25)."""
        lines = [first_word]
        for _ in range(self.rng.randint(1, 2)):
            indent = " " * (4 * self.rng.randint(0, 3))
            trailing_ws = "  " if self.chance(0.2) else ""
            lines.append(indent + self.pick(WORDS) + trailing_ws)
        return lines

    def maybe_multirow(self, c, p=0.35):
        """Expand a `block` comment into multi-row content with probability
        `p`. A `line` comment (can't span rows — `--` eats the rest of its
        own row) or `None` passes through unchanged.

        Only called at the sorting-axis sites verified against the app to
        accept it (GENERATOR.md v1.25: import/header lead, anchor, item
        comments, trailing chains, imports-tail) — `comment`/`forced_comment`
        themselves stay single-row everywhere else in the generator, so
        every OTHER comment position is unaffected by this addition."""
        if c is None or c[0] != "block" or not self.chance(p):
            return c
        return (c[0], self.multirow_block_lines(c[1]))

    # -- expressions -------------------------------------------------------

    def atom(self, depth):
        """Single-line, argument-safe: leaf / field / qualified / parenthesized.
        MultilineStr is included bare (no parens) — like any string, it never
        needs them; this is also how it lands as a binop operand / call
        argument, matching how a real triple-quoted string glues onto a
        preceding binop chain in Gren source. `Neg` (unary minus) is included
        bare too, for the same reason — verified directly against the app
        that `foo -5` parses as a call whose argument is a distinct negate
        node (not subtraction), gluing with no space in every position
        tried (bare, binop operand, call argument, when-scrutinee)."""
        r = self.rng.random()
        if depth <= 0 or r < 0.42:
            n = self.leaf()
        elif r < 0.5:
            n = Neg(self._flat_leaf())
        elif r < 0.62:
            n = Field(self.field_base(depth), self.pick(self.fields))
        elif r < 0.72:
            n = self.mk_multiline_str()
        elif r < 0.85:
            n = Paren(self.inline(depth - 1))
        else:
            n = Paren(self.value(depth - 1))  # parenthesize anything (may break)
        self.maybe_inline_comment(n)
        return n

    def field_base(self, depth):
        """A base that can legally take `.field` — a var or a parenthesized expr
        (never a numeric/string literal: `3.f` mis-lexes as a float)."""
        if depth <= 0 or self.chance(0.8):
            return Var(self.pick(self.vars))
        return Paren(self.inline(depth - 1))  # base of `.field` must be single line

    def gen_int(self):
        """An int literal — usually a small decimal, ~25% a hex literal. Hex
        magnitude is log-uniform up to 2^44: this spans the everyday small
        values AND the >= 2^35 range that used to corrupt intToHex, while
        staying well under the 2^53 exact-integer limit. Emitted lowercase so
        the formatter's uppercasing is exercised."""
        if self.chance(0.25):
            return Int(self.rng.randint(0, (1 << self.rng.randint(1, 44)) - 1), hex=True)
        return Int(self.rng.randint(0, 99))

    def gen_pint(self):
        """A pattern int literal — same hex spread as `gen_int`, and a quarter
        of them negative, `-3 ->` and `-0x1f ->` (geng-lang Dnene139): a
        branch that begins with a minus sign is where the previous branch's
        body could be read on as a subtraction."""
        if self.chance(0.25):
            p = PInt(self.rng.randint(0, (1 << self.rng.randint(1, 44)) - 1), hex=True)
        else:
            p = PInt(self.rng.randint(0, 9))
        if self.chance(0.25):
            p.v = -p.v if p.v != 0 else -1
        return p

    def leaf(self):
        r = self.rng.random()
        if r < 0.30:  return Var(self.pick(self.vars))
        if r < 0.44:  return self.gen_int()
        if r < 0.52:  return self.float_lit()
        if r < 0.64:  return Str(self.str_word())
        if r < 0.70:  return Chr(self.char_content())
        if r < 0.82:  return self.ctor_ref()
        if r < 0.88:  return Accessor(self.pick(self.fields))
        if r < 0.93:  return OpRef(self.pick(BINOPS + PIPES))
        return Qual(self.pick(self.mods), self.pick(self.vars))

    def float_lit(self):
        """A Float literal's already-formatted source text. No PFloat pattern
        exists — verified directly against the app that the parser rejects a
        Float literal pattern outright ("Float patterns are not supported"),
        unlike Int, so this is expression-position only. Each form here was
        verified to parse/format/round-trip stably (bare, as a binop operand,
        negated, as a call argument, with a leading inline comment).

        ~30% of the time this is scientific notation instead — confirmed
        valid Gren via `Compiler/Parse/Number.gren`'s `exponentParser` (an
        exponent may follow either an integer or a fractional literal, with an
        optional `+`/`-` sign, `e` or `E`) and confirmed the formatter does
        NOT normalize it: case and sign are echoed verbatim (unlike a hex
        literal's forced-lowercase digits), since `FloatingPoint.text` is
        emitted as-is with no recomputation."""
        if self.chance(0.3):
            mantissa = self.pick(["1", "2.5", "0.5", "12", "3", "9.99"])
            e = self.pick(["e", "E"])
            sign = self.pick(["", "+", "-"])
            exp = str(self.rng.randint(0, 20))
            return FloatLit(mantissa + e + sign + exp)
        return FloatLit(self.pick(["0.0", "0.5", "1.0", "2.5", "3.14",
                                   "12.5", "100.0", "0.25"]))

    def str_word(self):
        """A Str/PStr content chunk: plain words normally, occasionally with
        an embedded escape sequence (`\\n`/`\\t`/`\\\\`/`\\"`/`\\u{...}`)
        spliced between them — verified directly against the app that each
        round-trips stably even though the formatter NORMALIZES some of them
        on format (a `\\u{...}` escape whose character is printable expands to
        that character, and one whose character is invisible stays an escape
        with its hex uppercased) — exercising that normalization is the
        point."""
        words = [self.pick(WORDS) for _ in range(self.rng.randint(1, 2))]
        if self.chance(0.25):
            words.insert(self.rng.randint(0, len(words)), self.pick(STR_ESCAPES))
        return " ".join(words)

    def char_content(self):
        """An already-escaped char content for a `PChar` pattern or a `Chr`
        expression: a plain letter normally, else one of `CHAR_ESCAPES` (a
        `\\u{...}` escape is normalized on format exactly as it is in a string —
        the same rule serves both — so this reaches that normalization in char
        position too)."""
        if self.chance(0.3):
            return self.pick(CHAR_ESCAPES)
        return self.pick(["a", "b", "x", "y", "z"])

    def ctor_ref(self):
        """A constructor reference: bare, or (for a declared 1-arg variant)
        applied to a matching-shape argument — half the time drawn from this
        module's own `declared_ctors` (see `union`), else the generic
        built-in-style pool, same as before this method existed.

        `leaf()` calls this, and `leaf()` is in turn called directly by
        `inline()`, whose contract is a GUARANTEED single-line result (it
        feeds `if`/`when` conditions and scrutinees, rendered via `one_line`,
        which asserts). So this — like every other `leaf()` branch — must
        always be single-line: `broken=False`, and the argument is a plain
        `_flat_leaf()` rather than `atom()`/`mk_record()`, neither of which
        that guarantee (an `atom()` can recurse into a multi-line `Paren`, and
        a record's OWN field values recurse through `value()`, which can nest
        an `if`/`when`/`let`/lambda). The richer, possibly-multi-line
        applied-constructor shape — including a bare record-literal argument,
        `Ctor { a = 1 }`, legal Gren and previously never generated at all —
        lives in `mk_call` instead, which is only ever reached from `value()`
        (no single-line contract)."""
        if self.declared_ctors and self.chance(0.5):
            name, kind = self.pick(self.declared_ctors)
            if kind == "none" or self.chance(0.25):
                return Ctor(name)
            if kind == "record":
                fields = [(self.pick(self.fields) + str(j), self._flat_leaf())
                          for j in range(self.rng.randint(1, 2))]
                return Call(Ctor(name), [Record(fields, broken=False)])
            return Call(Ctor(name), [self._flat_leaf()])
        return Ctor(self.pick(self.ctors))

    def _flat_leaf(self):
        """Like `leaf()`, but never `ctor_ref` — Var/Int/Str/Qual only.
        Guaranteed single-line AND guaranteed not to recurse back into
        `ctor_ref` (which `leaf()` otherwise would, geometrically-decaying
        but uncapped). Used as a constructor-call argument in the
        single-line-guaranteed path."""
        r = self.rng.random()
        if r < 0.38:  return Var(self.pick(self.vars))
        if r < 0.56:  return self.gen_int()
        if r < 0.64:  return self.float_lit()
        if r < 0.78:  return Str(self.str_word())
        if r < 0.85:  return Chr(self.char_content())
        return Qual(self.pick(self.mods), self.pick(self.vars))

    def maybe_inline_comment(self, n):
        # inline comments ride single-line atoms, PLUS MultilineStr (whose
        # `.pre` glues onto the opener rather than the whole atom — see
        # `emit_multiline_str`; this was the one atom `atom()` produces that
        # never got a chance at `.pre`, since `value()` also has its own
        # dedicated MultilineStr branch bypassing `atom()` entirely — see the
        # call added there, GENERATOR.md's "surrounding expression" addition)
        if isinstance(n, (Int, FloatLit, Str, Var, Qual, Ctor, Chr, MultilineStr)) \
           and n.pre is None:
            c = self.comment(kinds=("block",))
            if c:
                n.pre = c[1]

    def inline(self, depth):
        """A guaranteed single-line expression (for cond / scrutinee)."""
        r = self.rng.random()
        if depth <= 0 or r < 0.55:
            return self.leaf()
        if r < 0.75:
            return Field(Var(self.pick(self.vars)), self.pick(self.fields))
        if r < 0.9:
            # inline call: fn + atom args, all single line
            k = self.rng.randint(1, 2)
            return Call(Var(self.pick(self.vars)),
                        [self.leaf() for _ in range(k)], broken=False)
        return Paren(self.inline(depth - 1))

    def arg(self, depth):
        """Argument / operand position: atom or parenthesized anything."""
        if self.chance(0.7):
            return self.atom(depth)
        return Paren(self.value(depth - 1),
                     broken=self.chance(0.4))

    def value(self, depth):
        """Value position (def body, field value, item, branch body): block
        expressions are allowed BARE here."""
        if depth <= 0:
            return self.leaf()
        r = self.rng.random()
        d = depth - 1
        if self.chance(0.05):
            return self.mk_annot(d)
        # drawn on every call, so the stream stays in step
        if self.meant_rng.random() < 0.04:
            return self.mk_meant(d)
        if r < 0.14:  return self.mk_call(d)
        if r < 0.24:  return self.mk_binop(d)
        if r < 0.30:  return self.mk_pipeline(d)
        if r < 0.42:  return self.mk_record(d)
        if r < 0.50:  return self.mk_update(d)
        if r < 0.60:  return self.mk_array(d)
        if r < 0.63:  return self.mk_if(d)
        if r < 0.71:  return self.mk_when(d)
        if r < 0.79:  return self.mk_let(d)
        if r < 0.85:  return self.mk_lambda(d)
        if r < 0.94:  return self.mk_continuation(d)
        if r < 0.98:
            n = self.mk_multiline_str()
            # Unlike every other branch above (which fall through to `atom()`
            # below and get this for free), this branch returns straight from
            # `mk_multiline_str()` — so it needs its own call, or a MultilineStr
            # reached via `value()` (decl body / field value / item / branch
            # body) would never get a `.pre` at all, unlike one reached via
            # `atom()` (binop operand / call arg).
            self.maybe_inline_comment(n)
            return n
        return self.atom(d)

    def mk_call(self, d):
        # A declared 1-arg constructor applied here (unlike `ctor_ref`'s
        # single-line-guaranteed version) may go multi-line/broken — this is
        # only ever reached from `value()`, which carries no single-line
        # contract. A "record" payload gets a BARE record-literal argument
        # (`Ctor { a = 1, b = 2 }`, no parens) — legal Gren, and previously
        # never generated at all: the existing `arg()` call-argument
        # machinery only ever offers `atom()` or `Paren(value)`, never an
        # unparenthesized record literal (verified directly against the app
        # before wiring this in).
        applyable = [c for c in self.declared_ctors if c[1] != "none"]
        if applyable and self.chance(0.3):
            name, kind = self.pick(applyable)
            if kind == "record":
                return Call(Ctor(name), [self.mk_record(d)], broken=self.chance(0.5))
            return Call(Ctor(name), [self.arg(d)], broken=self.chance(0.5))
        k = self.rng.randint(1, 3)
        return Call(Var(self.pick(self.vars)),
                    [self.arg(d) for _ in range(k)],
                    broken=self.chance(0.5))

    def mk_binop(self, d):
        # Chain length is usually short (2-4 operands) but a meaningful
        # fraction stretch long (5-8 operands / 4-7 operators) to exercise
        # precedence-split layout and long-chain wrapping. Ops are drawn from
        # the full BINOPS+PIPES pool, so a long chain mixes precedence levels
        # and pipe directions — the shape that surfaced seed 608's buried
        # mixed pipeline.
        if self.chance(0.30):
            k = self.rng.randint(5, 8)
        else:
            k = self.rng.randint(2, 4)
        operands = [self.arg(d) for _ in range(k)]
        pool = BINOPS + PIPES
        ops = [self.pick(pool) for _ in range(k - 1)]
        return Binop(operands, ops, broken=self.chance(0.5))

    def mk_pipeline(self, d):
        # A dedicated, longer PIPELINE chain: 4-9 operands (3-8 steps),
        # predominantly forward `|>` with occasional backward `<|` steps — the
        # mixed shape `makeBackwardPipelineBox` always breaks one-per-line.
        # Operands are `arg(d)` (atom or parenthesized), so each step body
        # stays a self-contained unit and the chain is a genuine flat pipeline
        # rather than nested sub-pipelines. Distinct from `mk_binop` (which
        # mixes in arithmetic/comparison ops): this stresses pure and
        # mixed-direction pipeline wrapping at length.
        k = self.rng.randint(4, 9)
        operands = [self.arg(d) for _ in range(k)]
        ops = ["<|" if self.chance(0.25) else "|>" for _ in range(k - 1)]
        # v1.33: a BARE lambda as the chain's operand. `arg()` offers only an
        # atom or a `Paren`, so a lambda could never be a pipeline operand at
        # all — and `fn <| {- c -} \q -> q` is the shape `86ef9d7` fixed (a
        # comment leading a lambda operand rendered on the wrong side of the
        # operator), reached then by the corpus fuzzer because this generator
        # could not produce it. The v1.32 slots on `mk_lambda` come with it.
        #
        # LAST operand only: a lambda body swallows everything to its right, so
        # `a |> \q -> q |> b` would parse as one lambda body containing `|> b`
        # rather than a three-operand chain. At the end there is nothing left to
        # swallow. (Legality is enforced by the quarantine count, which must
        # stay 0 — a chain that failed to parse would land there.)
        if self.chance(0.25):
            operands[-1] = self.mk_lambda(d)
        return Binop(operands, ops, broken=self.chance(0.5))

    def mk_continuation(self, d):
        r"""v1.39: a `<|` continuation chain — n steps of `seed <| \p ->`
        closed by a body, emitted in the ALIGNED form divergence #33 defines.

        The tree was already reachable in principle (`mk_pipeline` may end its
        chain in a bare lambda, and a lambda body may be another pipeline), but
        only by coincidence and never more than one level deep, and never in
        the aligned SPELLING — `emit_binop` and `emit_lambda` between them can
        only write the staircase. So the three things the aligned form is new
        for had no case anywhere: two steps at exactly the same column (the
        shape family of compiler-common#14, which the formatter now emits
        rather than merely accepting), a comment on its own row between two
        steps at that column, and the final body's +4 against a run of rows
        that do not step.
        """
        k = self.rng.randint(1, 4)
        steps = []
        for i in range(k):
            params = [self.pattern_base(d)
                      for _ in range(self.rng.randint(1, 2))]
            # No lead on step 0 — see `ContStep`.
            steps.append(ContStep(self.cont_seed(d), params,
                                  None if i == 0 else self.comment_run(),
                                  gap=self.comment(kinds=("block",))))
        node = Continuation(steps, self.value(d),
                            body_lead=self.comment_run())
        # The staircase spelling of the same tree. Only without comments: the
        # two forms put a step's own row at different depths, so a run written
        # above one would be testing the staircase's comment placement rather
        # than the aligned form's, which is the gap this axis exists for.
        if (node.body_lead is None
                and all(st.lead is None and st.gap is None for st in steps)
                and self.chance(0.35)):
            node.staircase = True
        return node

    def cont_seed(self, d):
        """A continuation step's left-hand side, guaranteed single-row.

        **D2** turns R1 off for a left-hand side that renders across rows, so a
        multi-row seed is a different shape from the one this axis is for — and
        the aligned form has no column for it: every step's row starts at the
        base, and a seed that ends on a later row would put the `<|` there.
        (The multi-row seed has its own coverage through `mk_binop`.)
        """
        if self.chance(0.6):
            seed = Call(Var(self.pick(self.vars)),
                        [self.arg(d) for _ in range(self.rng.randint(1, 2))],
                        broken=False)
        else:
            seed = self.atom(d)
        return seed if not multiline(seed) else Var(self.pick(self.vars))

    def mk_record(self, d):
        k = self.rng.randint(0, 3)
        fields = [(self.pick(self.fields) + str(i), self.value(d)) for i in range(k)]
        return Record(fields, broken=self.chance(0.5))

    def mk_update(self, d):
        k = self.rng.randint(1, 3)
        fields = [(self.pick(self.fields) + str(i), self.value(d)) for i in range(k)]
        return Update(self.pick(self.vars), fields, broken=self.chance(0.5))

    def mk_array(self, d):
        k = self.rng.randint(0, 3)
        return Array([self.value(d) for _ in range(k)], broken=self.chance(0.5))

    def break_header_cond(self, cond):
        """Maybe put a ROW-BREAKING comment inside an `if`/`when` header's
        condition, and a riding one in front of it.

        The two together are the shape both headers used to get wrong: a
        leading comment holds the header's first row while something nested
        deeper breaks it. `inline()` guarantees a single-line expression and
        `maybe_inline_comment` only ever offers a riding single-line `{- -}`,
        so the breaking half was unreachable however long a sweep ran -- the
        gate that found it did so only because a hand-written fixture happened
        to have the riding half already.

        Only a `Call` with arguments has a slot for it (a comment ABOVE an
        argument), which is also the smallest shape that reproduces. Returns
        the condition either way."""
        if not isinstance(cond, Call) or not cond.args:
            return cond
        if not self.chance(0.5):
            return cond
        c = self.forced_comment(kinds=("line", "block"))
        if c is None:
            return cond
        kind, text = c
        if kind == "block":
            # A run of rows is what makes a `{- -}` end its row; a one-row one
            # rides instead, which is the case already covered.
            # `multirow_block_lines` is the shape verified against the app, and
            # draws its continuation words from `WORDS` -- a hand-rolled
            # `text + "b"` collides with the comment-identity the RUI oracle
            # extracts (`k7b` reads as a second `k7`) and reports a duplicate
            # that is not there.
            text = self.multirow_block_lines(text)

        i = self.rng.randrange(len(cond.args))
        cond.arg_break[i] = (kind, text)
        # The riding half, in front of the whole condition.
        self.maybe_inline_comment(cond.fn)
        return cond

    def mk_if(self, d):
        cond = self.break_header_cond(self.inline(d))
        then = self.arg(d)

        # ~25% of the time the else branch is another `if`, CHAINED (`else if c
        # then`). `value()` reaches a nested `if` in the else slot only ~3% of
        # the time and never the chained spelling, which is a different AST —
        # one `If` carrying two branches. Recurse on `d - 1` so a chain is
        # bounded by the depth budget like every other nesting here.
        if d > 0 and self.chance(0.25):
            els, chain = self.mk_if(d - 1), True
        else:
            els, chain = self.value(d), False
        return If(cond, then, els, broken=self.chance(0.6),
                  no_blank=self.chance(0.3), chain_else=chain,
                  flat_head=self.chance(0.5))


    def mk_when(self, d):
        k = self.rng.randint(1, 3)
        branches = []
        for _ in range(k):
            pat = self.break_pattern(self.pattern(d))
            body = self.value(d)
            lead = self.comment_run()
            # Body on the `->` row. Legal with a BROKEN pattern too (the glue
            # lands on the pattern's last row, which carries the `->`) —
            # verified directly against the app, along with every other shape
            # this axis emits, before wiring it in.
            glued = not multiline(body) and self.chance(0.25)
            branches.append((pat, body, lead, glued))
        return When(self.break_header_cond(self.inline(d)), branches,
                    blanks=not self.chance(0.3), flat_head=self.chance(0.5))



    def mk_let(self, d):
        k = self.rng.randint(1, 3)
        binds = [self.let_bind(d) for _ in range(k)]
        return Let(binds, self.value(d))

    def let_bind(self, d):
        """One `let` binding: usually a plain value/destructure binding, but
        ~30% of the time a local FUNCTION binding (`f a b = ...`) — a distinct
        formatter path (the let-flow blank-line/signature machinery) that only
        fixtures reached before. A function binding, and a value binding whose
        LHS is a plain name, may carry a single-line type signature on the line
        above (`f : Int -> Int`), verified directly against the app. Params use
        `pattern_base` like lambda/decl params (bare ctor params parse as
        separate params — harmless: the tree is only an emission recipe, and
        the oracles compare format-vs-reformat, not tree-vs-parse)."""
        if self.chance(0.30):
            name = PVar(self.pick(self.vars))
            nparams = self.rng.randint(1, 2)
            params = self.break_params([self.pattern_base(d)
                                        for _ in range(nparams)])
            sig = ("arrow", [self.gen_type(2) for _ in range(nparams + 1)]) \
                if self.chance(0.5) else None
            val, trailing = self.gen_body_with_trailing(lambda: self.value(d))
            return LetBind(name, val, params=params, sig=sig,
                           lead=self.comment_run(), trailing=trailing,
                           val_below=self.value_below(val))
        lhs = self.break_pattern(self.let_pattern(d))
        sig = self.gen_type(2) if isinstance(lhs, PVar) and self.chance(0.3) else None
        val, trailing = self.gen_body_with_trailing(lambda: self.value(d))
        return LetBind(lhs, val, sig=sig,
                       lead=self.comment_run(), trailing=trailing,
                       val_below=self.value_below(val))

    def let_pattern(self, depth):
        """A let-binding LHS: `PVar` most of the time, else a destructuring
        pattern legal there (verified directly against the app: `[ a, b ] =
        pair`, `(Just c) = maybeVal`, `_ = ignored`, `{ x, y } = point`,
        `Maybe.Nothing = pair` all parse — `PRecord`/`PArray`/0-arg-`PCtor`
        (qualified or not)/`PWild` are all fine bare; a `PVar as name` alias
        LHS does NOT parse there, so `PAs` is never used here). A 1-arg
        constructor pattern needs parens as a let-binding LHS (`(Just c) =
        ...`; bare `Just c = ...` fails to parse) — sidestepped by only ever
        using an ARITY-0 constructor here, rather than adding a
        pattern-level paren wrapper for this one caller."""
        r = self.rng.random()
        if r < 0.55:
            return PVar(self.pick(self.vars))
        if r < 0.65:
            return self.wild()
        if r < 0.8:
            return PRecord([self.pick(self.fields) for _ in range(self.rng.randint(1, 2))])
        if r < 0.9 and depth > 0:
            k = self.rng.randint(0, 2)
            return PArray([self.pattern_base(depth - 1) for _ in range(k)])
        none_ctors = [c for c in self.declared_ctors if c[1] == "none"]
        if none_ctors and self.chance(0.5):
            return PCtor(self.pick(none_ctors)[0], [])
        mod = self.pick(self.mods) if self.chance(0.35) else None
        return PCtor(self.pick(self.ctors), [], mod=mod)

    def mk_lambda(self, d):
        k = self.rng.randint(1, 2)
        body = self.value(d)
        lam = Lambda(self.break_params([self.pattern_base(d)
                                        for _ in range(k)]), body)
        # v1.32: the two comment slots a lambda has that no other node offers —
        # in FRONT of the lambda, and between its `->` and its body. Both were
        # unreachable before: `maybe_inline_comment` only ever sets `.pre` on a
        # single-line ATOM, and `mk_lambda` had no slot of its own, so the
        # generator could not produce `{- c -} \q -> q` or `\q -> {- c -} q` at
        # all. Three formatter non-idempotency bugs fixed on 2026-08-05 lived in
        # exactly those two positions, every one of them found by the corpus
        # fuzzer instead, because this generator could not reach them.
        #
        # Single-line bodies only: that keeps the lambda on one row, so no
        # child's column moves and the emitted layout stays legal without any
        # new indentation reasoning.
        if not multiline(body):
            c = self.comment(kinds=("block",))
            if c:
                lam.pre = c[1]
            c = self.comment(kinds=("block",))
            if c:
                lam.body_pre = c[1]
            # The body written on the row BELOW the `->`. Only with neither
            # comment attached, for the reason `emit_lambda`'s block path
            # states — and only for a single-line body, since a multi-line one
            # already renders there and the flag would say nothing.
            if lam.pre is None and lam.body_pre is None and self.chance(0.25):
                lam.body_below = True
        return lam

    # -- multi-line (triple-quoted) strings ---------------------------------
    # Content-line legality, verified directly against the built app: a row
    # may be indented DEEPER than the block's base column (freely — that
    # extra indent is just part of the row's own text), but never LESS —
    # under-indenting is a real parse error ("Multi-line string lines are not
    # indented equally"). A row may also be wholly empty (zero characters,
    # no padding at all) — always legal, that's the one exception.

    def multiline_string_line(self):
        r = self.rng.random()
        words = " ".join(self.pick(WORDS) for _ in range(self.rng.randint(1, 3)))
        if r < 0.5:
            text = words
        elif r < 0.65:
            text = "\\\"" + words + "\\\""                  # \"word\"
        elif r < 0.75:
            text = "\\\"\\\"\\\"" + words + "\\\"\\\"\\\""   # \"\"\"word\"\"\"
        elif r < 0.85:
            text = words + "\\\\"                            # trailing \\
        elif r < 0.93:
            text = words + "\t" + words                       # literal tab
        else:
            return None                                       # wholly empty row
        extra_indent = " " * (4 * self.rng.randint(0, 2))
        trailing_ws = "  " if self.chance(0.15) else ""
        return extra_indent + text + trailing_ws

    def mk_multiline_str(self):
        k = self.rng.randint(1, 3)
        trailing = None
        if not self._multiline_trailing_claimed:
            # A trailing `--` comment on a multiline string used as a
            # mid-chain binop/pipeline operand currently hits a real, OPEN
            # formatter bug (a backward-pipe step's operator glues onto the
            # same line as the `--`, silently swallowing the operator into
            # the comment text — an ast-mismatch). Left in place
            # DELIBERATELY, not restricted to block-only: the generator
            # should keep finding it (seeds 1480/2303/2767 reproduce it)
            # rather than being narrowed to hide it.
            trailing = self.comment()
            if trailing is not None:
                self._multiline_trailing_claimed = True
        return MultilineStr([self.multiline_string_line() for _ in range(k)],
                            trailing=trailing)

    # -- patterns ----------------------------------------------------------

    def pattern(self, depth):
        """Top-level pattern position (currently: a `when`-branch pattern
        only — see call sites). May wrap the base pattern in an `as` alias,
        and — with a further, smaller chance — wrap THAT in a second alias,
        an alias-of-an-alias (`(x as a) as b`): verified directly against the
        app before wiring in (`((Just y) as a) as b`, `({ y } as a) as b`,
        `(x as a) as b` all parse and round-trip; the bare, unparenthesized
        `x as a as b` does NOT — confirms the inner `PAs` needs its own
        parens, same as a `PCtor`/`PInt` alias base already does, so
        `emit_pat`'s `PAs` case now checks for a `PAs` inner too).

        Scoped to THIS position only — `pattern_base`'s own separate alias
        wrap (ctor args, array items, params) keeps its original guard against
        double-wrapping; a nested alias there is a further extension, still
        untested (`emit_param`'s own extra paren layer around a `PAs` isn't
        verified to compose correctly with a nested one).

        Deliberately NOT generated: a negative int literal pattern (`-3 ->`).
        Verified directly against the app that this parses ONLY as a `when`
        expression's very FIRST branch — `_ -> 1` / `-8 -> 0` / `_ -> 2`
        (negative pattern second) fails to parse with "Not a valid number",
        and even `-8 -> 0` / `-3 -> 1` (negative pattern second, first ALSO
        negative) fails the same way; only `-8 -> 0` as branch #1 works. A
        real (narrow) parser gap in the same family as compiler-common#31/#32
        — not modeled here since `pattern()` has no notion of "am I branch
        #1", and getting it wrong would put a quarantine-triggering shape
        back in the generator's own output."""
        base = self.pattern_base(depth)
        if isinstance(base, PAs):
            if self.chance(0.15):
                return PAs(base, self.pick(self.vars))
            return base
        if self.chance(0.08):
            return PAs(base, self.pick(self.vars))
        return base

    def pattern_base(self, depth):
        """Any NON-top-level pattern position: lambda/function/let-bound-function
        params, a ctor's own argument, an array item — `pattern()` above is
        the only caller that additionally allows the outermost `as`; every
        other position reaches its `as` through THIS function's own
        alias-wrapping instead, which recurses naturally into every position
        that itself calls `pattern_base` (ctor args, array items, params).

        The wrapping is bare here (`PAs(base, name)`, no parens baked in) —
        each RENDER call site adds exactly the wrap its own grammar position
        needs: `emit_pat`'s ctor-argument loop and the dedicated `emit_param`
        (function/lambda/let-binding params) both add one extra pair of
        parens around a `PAs` child; a plain array item needs none (verified
        directly against the app for all three positions, including the
        paren-count edge cases already known from `pattern()`'s v1.5 work —
        0-arg ctor / Int alias bases still need their OWN inner paren in
        every position, unchanged by nesting depth)."""
        base = self._pattern_base_core(depth)
        if not isinstance(base, PAs) and self.chance(0.08):
            return PAs(base, self.pick(self.vars))
        return base

    def break_pattern(self, p):
        """Sometimes bake an author-break into a destructuring pattern.

        Called on the OUTERMOST pattern of a parameter slot only — a nested
        pattern has no multi-row renderer (`emit_pat_rows`), so setting the flag
        deeper would be a flag that lies about the emitted text. An empty
        container has no item to break at and stays flat.

        The rate is deliberately modest: a broken pattern is a rare authoring,
        and every seed that spends its one destructuring slot on this is a seed
        not spending it on the flat form the corpus is full of."""
        if isinstance(p, (PArray, PRecord)) and self.chance(0.2):
            items = p.fields if isinstance(p, PRecord) else p.items
            if items:
                p.broken = True
                # NEVER negative. A continuation row that starts LEFT of the
                # pattern's own column can dedent out of the enclosing block:
                # inside a `let` with a second binding, `{ pa` ⏎ `, pb` one
                # column short of the binding column ends the `let` and the
                # module stops parsing. Deeper is always safe — it cannot
                # terminate a block — and >= 0 needs no knowledge of the
                # enclosing column, since the pattern's own start column is
                # already at or past it.
                #
                # A single-binding `let` tolerates the dedent, which is what
                # hid this: the first legality probe used one binding per slot
                # and reported every column from 0 up as legal. Three of the
                # first 300 seeds quarantined on it.
                p.cont_delta = self.rng.randint(0, 3)
                p.close_glued = self.chance(0.35)
        return p

    def break_params(self, params):
        """`break_pattern` over a parameter list."""
        return [self.break_pattern(p) for p in params]

    def wild(self):
        """A wildcard pattern `_`, occasionally NAMED (`_foo`) — see `PWild`."""
        if self.chance(0.25):
            return PWild(self.pick(self.vars))
        return PWild()

    def _pattern_base_core(self, depth):
        r = self.rng.random()
        if r < 0.32:  return PVar(self.pick(self.vars))
        if r < 0.42:  return self.wild()
        if r < 0.50:  return self.gen_pint()
        if r < 0.57:  return PStr(self.str_word())
        if r < 0.63:  return PChar(self.char_content())
        if r < 0.75:  return PRecord([self.pick(self.fields) for _ in range(self.rng.randint(1, 2))])
        if depth > 0 and r < 0.85:
            k = self.rng.randint(0, 2)
            return PArray([self.pattern_base(depth - 1) for _ in range(k)])
        # Constructor pattern. Current Gren allows AT MOST ONE argument (a
        # multi-field variant carries a record); `Ctor a b` does not parse.
        return self.pctor_ref(depth)

    def pctor_ref(self, depth):
        """Like `ctor_ref`, but for a `when`-branch/lambda/etc. pattern: half
        the time matches a declared union constructor with its REAL arity
        (0-arg bare, "record"-payload matched via `PRecord`, "value"-payload
        via a nested pattern) instead of the generic pool's arity-independent
        of any real declaration.

        A generic-pool pick (never a `declared_ctors` one — those are this
        module's OWN unions, in scope unqualified) is sometimes qualified
        (`Maybe.Just y`), reusing the same fake-module pool `Qual` draws
        from — verified directly against the app in every position this
        reaches: bare 0-arg, applied to a nested pattern, and (via
        `pattern`'s `PAs` wrapper) `as`-aliased."""
        if self.declared_ctors and self.chance(0.5):
            name, kind = self.pick(self.declared_ctors)
            if kind == "none" or depth <= 0:
                return PCtor(name, [])
            if kind == "record":
                return PCtor(name, [PRecord([self.pick(self.fields)
                                             for _ in range(self.rng.randint(1, 2))])])
            return PCtor(name, [self.pattern_base(depth - 1)])
        mod = self.pick(self.mods) if self.chance(0.35) else None
        if depth <= 0 or self.chance(0.4):
            return PCtor(self.pick(self.ctors), [], mod=mod)
        return PCtor(self.pick(self.ctors), [self.pattern_base(depth - 1)], mod=mod)

    # -- types (inline only) ----------------------------------------------

    def qualify_type_name(self, name):
        """Sometimes qualifies a builtin-style type name with a fake module
        (`Maybe.Maybe`, `Maybe.Int`) — reusing the same fake-module pool
        `Qual`/qualified constructor patterns already draw from (arbitrary
        pairing, since gren-format never type-checks). Verified directly
        against the app as a signature/alias-RHS/record-field/variant-
        arg type, both as a bare `con` and as an `app` head."""
        if self.chance(0.3):
            return self.pick(self.mods) + "." + name
        return name

    def gen_type_arg(self, depth, var_pool):
        """One argument of a type application. A concrete con, a var, or — when
        depth allows — a nested application (`Array (Maybe a)`). `_type_atom`
        parenthesizes a nested `app` automatically, so this returns the bare IR.
        Kept to con/var/app (no bare arrow or record arg) — those need their own
        verification pass and are a separate expansion target."""
        r = self.rng.random()
        if depth <= 0 or r < 0.5:
            arg = ("con", self.qualify_type_name(self.pick(TYPE_CONS)))
        elif r < 0.75:
            arg = ("var", self.pick(var_pool))
        else:
            arg = self.gen_type_app(depth - 1, var_pool)
        return self.element_named(arg)

    def element_named(self, arg):
        """A type argument sometimes named, and then mostly refined, as an
        array's element is (geng-lang Dgmk25, m4-refine-wrap.md §WR30):
        `Array (c : Int where 0 <= c && c < 256)`. The choice, the name and
        the predicate come from `elements_rng` alone, so the other streams
        draw what they drew before it existed; the predicate is one of a few
        written out, for the same reason."""
        if not self.elements_rng.random() < 0.05:
            return arg
        name = self.elements_rng.choice(["c", "e", "k"])
        pred = self.elements_rng.choice([
            None,
            "0 <= " + name + " && " + name + " < 256",
            name + " < Array.length xs",
            "0 <= " + name + " && " + name + " < n || " + name + " == -1",
            "Bitwise.and 255 " + name + " == " + name,
        ])
        return ("named", name, arg, pred, False)

    def gen_type_app(self, depth, var_pool):
        """A type application `Head arg…` with a realistic arg count from
        `self.type_apps` — concrete (`Array String`), multi-arg (`Dict String
        Int`), and nested (`Array (Array a)`) via `gen_type_arg`. The head may
        be qualified like any other type name (`Array.Dict String Int`)."""
        head, arity = self.pick(self.type_apps)
        args = [self.gen_type_arg(depth, var_pool) for _ in range(arity)]
        return ("app", self.qualify_type_name(head), args)

    def gen_type(self, depth, vars=None, top=False):
        """A type, sometimes named or refined (geng-lang D814). The choice and
        the predicate come from `named_rng`, a stream of their own, so every
        seed still makes the module it made before they existed, with some of
        its types wrapped. A `top` type is never wrapped: a broken record
        there renders through `emit_type_multiline`, which a wrapper would
        bypass, dropping its field comments."""
        t = self._gen_type(depth, vars, top)
        if top or not self.named_rng.random() < 0.06:
            return t
        name = self.named_rng.choice(["n", "m", "i", "xs"])
        pred = self.gen_predicate(name) if self.named_rng.random() < 0.75 else None
        # `taken` (geng-lang D920) from a stream of its own again, so the
        # refinements drawn are the ones drawn before it existed.
        moved = self.marks_rng.random() < 0.25
        return ("named", name, t, pred, moved)

    def gen_predicate(self, name, depth=2, rng=None):
        """A predicate over `name`, in the formatter's spacing: integers, the
        name, a measure applied to it, `not`, unary `-`, D808's operators and
        parentheses. It draws from `named_rng` unless given a stream."""
        rng = rng or self.named_rng

        def atom():
            # `//` and the remainders (geng-lang Dgmk6), from their own
            # stream so the draws below are the ones drawn before them
            if self.remainders_rng.random() < 0.08:
                divisor = self.remainders_rng.choice(["8", "(-4)", "-4", name, "(" + name + " + 1)"])
                if self.remainders_rng.random() < 0.25:
                    return name + " // " + self.remainders_rng.choice(["2", "16"])
                return self.remainders_rng.choice(["modBy", "divFloor", "remainderBy"]) + " " + divisor + " " + self.remainders_rng.choice([name, "(" + name + " - 1)"])
            # `Bitwise` by a constant (geng-lang Dgmk12), from a stream of
            # its own likewise: a mask or a count first or second, the other
            # operand a name, a negation or a chain in parentheses
            if self.bits_rng.random() < 0.06:
                value = self.bits_rng.choice([name, "(" + name + " + 1)", "-" + name])
                op = self.bits_rng.choice(["and", "or", "xor", "complement", "shiftLeftBy", "shiftRightBy", "shiftRightZfBy"])
                if op == "complement":
                    return "Bitwise.complement " + value
                constant = self.bits_rng.choice(["255", "0xFF", "(-8)", "-1", "3"])
                # between two values, a shift by a value and `popCount`
                # (Dgmk24), from a stream of their own likewise
                if self.bit_values_rng.random() < 0.25:
                    if self.bit_values_rng.random() < 0.4:
                        return "Bitwise.popCount " + value
                    constant = self.bit_values_rng.choice([name, "(" + name + " - 2)", "-" + name])
                if op.startswith("shift") or self.bits_rng.random() < 0.5:
                    return "Bitwise." + op + " " + constant + " " + value
                return "Bitwise." + op + " " + value + " " + constant
            r = rng.random()
            if r < 0.35:
                return name
            if r < 0.6:
                return str(rng.randint(0, 99))
            if r < 0.75:
                return rng.choice(["Array.length", "Bytes.length", "String.count"]) + " " + name
            if r < 0.85:
                return "-" + name
            return rng.choice(["True", "False"]) if depth <= 0 else "(" + self.gen_predicate(name, depth - 1, rng) + ")"

        cmp = atom() + " " + rng.choice(["<", "<=", ">", ">=", "==", "/="]) + " " + atom()
        r = rng.random()
        if r < 0.5 or depth <= 0:
            return cmp
        if r < 0.65:
            return "not (" + cmp + ")"
        if r < 0.8:
            return cmp + " " + rng.choice(["&&", "||"]) + " " + self.gen_predicate(name, depth - 1, rng)
        return atom() + " " + rng.choice(["+", "-", "*"]) + " " + atom() + " < " + atom()

    def _gen_type(self, depth, vars=None, top=False):
        """`top=True` marks a call that generates the WHOLE type of a
        signature/alias RHS (the only two call sites that pass it) — never a
        nested field type, type-app arg, or arrow segment, which always leave
        it False. A record/exrecord type may only be emitted `broken`
        (multi-line, with per-field lead comments) when `top` is True: the
        flat single-line `emit_type` renderer is what handles every non-top
        occurrence, and it has no way to render a comment, so a comment on a
        non-top record field would be silently dropped from the output —
        `top` is the guarantee that never happens. See GENERATOR.md's
        "Record type comments" section."""
        r = self.rng.random()
        var_pool = vars if vars else ["a", "b", "c"]
        if depth <= 0 or r < 0.4:
            return ("con", self.qualify_type_name(self.pick(TYPE_CONS)))
        if r < 0.55:
            return ("var", self.pick(var_pool))
        if r < 0.7:
            return self.gen_type_app(depth, var_pool)
        if r < 0.85:
            k = self.rng.randint(2, 3)
            return ("arrow", [self.gen_type(depth - 1, vars) for _ in range(k)])
        k = self.rng.randint(1, 3)
        # Sometimes an EXTENSIBLE record `{ base | field : T }` — a type var
        # (drawn from the same pool as a bare `var` type) extends the record.
        # gren-format never type-checks, so any lowercase base parses; realistic
        # ones (an alias param, `type alias Ext a = { a | … }`) fall out
        # naturally since the pool is the enclosing params for an alias RHS.
        is_ext = self.chance(0.35)
        broken = top and self.chance(0.4)
        fields = []
        for i in range(k):
            ftype = self.gen_type(depth - 1, vars)  # top=False: never itself broken
            # A field's own-line lead comment needs a dedicated line to sit
            # on. A broken PLAIN record glues field 0 onto the `{` line (no
            # room before it), but a broken EXTENSIBLE record gives every
            # field, including 0, its own `| `/`, ` line below `{ base` — both
            # verified directly against the app (RecordTypeLayoutByAuthor /
            # ExtensibleRecordTypeTrailingComment / SignatureRecordTypeComment).
            eligible = broken and (is_ext or i > 0)
            lead = self.comment() if (eligible and self.chance(0.3)) else None
            fname = self.pick(self.fields) + str(i)
            # A predicate after the field's type, `f0 : Int where f0 >= 0`
            # (geng-lang Dnene15), from a stream of its own so every seed's
            # module is the one it was, some fields refined.
            if self.fields_rng.random() < 0.08:
                ftype = ("where", ftype, self.gen_predicate(fname, rng=self.fields_rng))
            fields.append((fname, ftype, lead))
        if is_ext:
            return ("exrecord", self.pick(var_pool), fields, broken)
        return ("record", fields, broken)

    def maybe_arrow_comment(self, t, broken):
        """Maybe a comment riding one of an author-broken arrow type's `->`
        continuations (README divergence #5) — never the first segment,
        which has no leading `->` to ride."""
        if not broken or t[0] != "arrow":
            return None
        segs = _flatten_arrow(t)
        if len(segs) < 2:
            return None
        c = self.comment(kinds=("line", "block"))
        if c is None:
            return None
        idx = self.rng.randint(1, len(segs) - 1)
        return (idx, c)

    # -- declarations / module --------------------------------------------

    def doc_comment(self):
        """Maybe a `{-| ... -}` doc-comment content: None, a one-line
        string, or a list of 1-3 raw content lines. Doc comments are
        AST-level, not Context — excluded from the comment-preservation
        oracle, so plain prose (no unique `kN` tokens) is fine."""
        if not self.chance(0.3):
            return None
        words = " ".join(self.pick(WORDS) for _ in range(self.rng.randint(2, 4)))
        if self.chance(0.6):
            return words.capitalize() + "."
        k = self.rng.randint(1, 3)
        return [" ".join(self.pick(WORDS) for _ in range(self.rng.randint(2, 4)))
                for _ in range(k)]

    def decl(self, i):
        name = "fn%d" % i
        nparams = self.rng.randint(0, 3)
        params = self.break_params([self.pattern_base(self.max_depth)
                                    for _ in range(nparams)])
        body, trailing = self.gen_body_with_trailing(lambda: self.value(self.max_depth))
        sig = None
        sig_broken = False
        if self.chance(0.4):
            k = nparams + 1
            sig = ("arrow", [self.gen_type(2) for _ in range(k)]) if k > 1 \
                  else self.gen_type(2, top=True)
            sig_broken = sig[0] == "arrow" and self.chance(0.5)
        arrow_comment = self.maybe_arrow_comment(sig, sig_broken) if sig is not None else None
        doc = self.doc_comment()
        lead = None
        if doc is None and self.chance(self.crate):
            lead = [self.comment() or ("line", "k%d" % self.next_cid())]
        # The two signature-unit slots (see `Decl.__init__`). Rolled
        # independently so the pair occurs on its own, which is the shape that
        # matters — a comment inside the unit judged against a gap the blank
        # suppression is about to close.
        sig_trailing = sig_lead = None
        sig_lead_spaced = False
        if sig is not None:
            sig_trailing = self.comment_chain()
            if self.chance(self.crate):
                n = self.rng.randint(1, 2)
                sig_lead = [self.maybe_multirow(c)
                            for c in self.forced_comments(n)] or None
                sig_lead_spaced = sig_lead is not None and self.chance(0.5)
        # Geng: a constraint context, where the signature is not a record
        # broken across rows (its context would have no row of its own), and
        # `@capability` (D258) or `@inline` (D545) over some signed values.
        ctx = []
        capability = False
        if sig is not None:
            broken_record = sig[0] in ("record", "exrecord") and sig[-1]
            if not broken_record and self.chance(0.3):
                ctx = self.ctx()
            if self.chance(0.08):
                capability = "@capability"
            elif self.chance(0.04):
                capability = "@inline"
            # drawn whatever the draws above gave, so the stream stays in step
            if self.candidates_rng.random() < 0.15 and not capability:
                capability = "@candidate"
            if self.measures_rng.random() < 0.05 and not capability:
                capability = "@measure"
        return Decl(name, params, body, sig=sig, sig_broken=sig_broken,
                    doc=doc, lead=lead, trailing=trailing,
                    arrow_comment=arrow_comment,
                    body_below=self.value_below(body, p=0.5),
                    sig_trailing=sig_trailing, sig_lead=sig_lead,
                    sig_lead_spaced=sig_lead_spaced,
                    ctx=ctx, capability=capability)

    # -- Geng's declarations ------------------------------------------------

    def ctx(self):
        """A constraint context: one to three `Class var` pairs. The formatter
        does not type-check, so any class name over any lowercase var parses."""
        k = self.rng.choice([1, 1, 2, 3])
        return [(self.pick(CLASSES), self.pick(["a", "b", "c"])) for _ in range(k)]

    def flat_body(self, depth):
        """A method's or an extern's Geng body: any value, but no triple-quoted
        string, whose rows would move under the instance's +4 re-indent."""
        for _ in range(8):
            body = self.value(depth)
            if not any(isinstance(n, MultilineStr) for n in _all_nodes(body)):
                return body
        return self.leaf()

    def geng_decl_trimmings(self):
        doc = self.doc_comment()
        lead = None
        if doc is None and self.chance(self.crate):
            lead = [self.comment() or ("line", "k%d" % self.next_cid())]
        return doc, lead, self.comment()

    def class_decl(self, i):
        methods = []
        if not self.chance(0.15):  # a closed class has no methods (D133)
            for j in range(self.rng.randint(1, 3)):
                ctx = self.ctx() if self.chance(0.25) else []
                methods.append(("m%d_%d" % (i, j), ctx, self.gen_type(2)))
        doc, lead, trailing = self.geng_decl_trimmings()
        method_docs = [self.method_doc() for _ in methods]
        return ClassDecl("Class%d" % i, self.pick(["a", "f", "t"]), methods,
                         doc=doc, lead=lead, trailing=trailing,
                         method_docs=method_docs if any(method_docs) else None)

    def instance_decl(self, i):
        ctx = self.ctx() if self.chance(0.4) else []
        head = self.gen_type_app(1, ["a", "b"]) if self.chance(0.5) \
            else ("con", self.pick(TYPE_CONS))
        methods = []
        for j in range(self.rng.randint(1, 2)):
            nparams = self.rng.randint(0, 2)
            params = [self.pattern_base(1) for _ in range(nparams)]
            body = self.flat_body(max(1, self.max_depth - 2))
            methods.append(Decl("m%d_%d" % (i, j), params, body,
                                body_below=self.value_below(body, p=0.5)))
        doc, lead, trailing = self.geng_decl_trimmings()
        return InstanceDecl(ctx, self.pick(CLASSES), head, methods,
                            doc=doc, lead=lead, trailing=trailing)

    def prim_decl(self, i):
        doc, lead, trailing = self.geng_decl_trimmings()
        k = self.rng.randint(1, 3)
        sig = ("arrow", [self.gen_type(1) for _ in range(k)]) if k > 1 else self.gen_type(1)
        return PrimDecl("prim%d" % i, self.pick(["i32_add", "arr_get", "str_len"]), sig,
                        doc=doc, lead=lead, trailing=trailing)

    def extern_decl(self, i):
        name = "ext%d" % i
        impls = [(self.chance(0.3), "js", ["Mod%d" % i, name])]
        if self.chance(0.3):
            impls.append((impls[0][0], "c", ["mod_" + name]))
        sig = ("arrow", [self.gen_type(1), ("con", "Int")])
        body = None
        if self.chance(0.3):
            body = Decl(name, [PVar("x")], self.flat_body(2))
        doc, lead, trailing = self.geng_decl_trimmings()
        if body is not None:
            trailing = None  # a trailing comment on the body would be its own
        return ExternDecl(name, impls, sig, body=body, doc=doc, lead=lead, trailing=trailing)

    def mk_meant(self, d):
        reason = self.pick(["Input", "Unset", "Reason.Missing"])
        inner = self.arg(d)
        broken = multiline(inner) or self.chance(0.3)
        return Meant(reason, inner, broken=broken)

    def mk_annot(self, d):
        inner = self.value(d)
        typ = self.gen_type(1)
        broken = multiline(inner) or self.chance(0.4)
        return Annot(inner, typ, broken=broken)

    def type_params(self):
        if not self.chance(0.4):
            return []
        return self.rng.sample(["a", "b"], self.rng.randint(1, 2))

    def type_alias(self, i):
        name = "Alias%d" % i
        params = self.type_params()
        rhs = self.gen_type(2, params, top=True)
        broken = rhs[0] == "arrow" and self.chance(0.5)
        arrow_comment = self.maybe_arrow_comment(rhs, broken)
        doc = self.doc_comment()
        lead = None
        if doc is None and self.chance(self.crate):
            lead = [self.comment() or ("line", "k%d" % self.next_cid())]
        trailing = self.comment()
        return TypeAliasDecl(name, params, rhs, broken=broken, doc=doc,
                             lead=lead, trailing=trailing,
                             arrow_comment=arrow_comment)

    def variant_arg_type(self, depth, params):
        """A union variant's single positional argument. Current Gren limits a
        variant to 0 or 1 argument (a multi-field variant carries a record
        instead — see `variant_payload`'s "record" case), so this never needs
        to worry about position; it just needs to avoid `record` itself
        (which goes through the dedicated "record" payload kind, not here).
        The parser this generator targets does NOT enforce that 0-or-1 limit
        for a chain of bare constructor-name arguments (compiler-common#32:
        https://github.com/gren-lang/compiler-common/issues/32) — this
        generator still caps arity at 1 to match current valid Gren rather
        than lean on that gap. The fork's parser enforces it (geng-lang
        D738)."""
        r = self.rng.random()
        var_pool = params if params else ["a", "b", "c"]
        if depth <= 0 or r < 0.45:
            return ("con", self.qualify_type_name(self.pick(TYPE_CONS)))
        if r < 0.65:
            return ("var", self.pick(var_pool))
        if r < 0.85:
            return self.gen_type_app(depth, var_pool)
        k = self.rng.randint(2, 3)
        return ("arrow", [self.variant_arg_type(depth - 1, params) for _ in range(k)])

    def variant_payload(self, params):
        r = self.rng.random()
        if r < 0.4:
            return None
        if r < 0.7:
            k = self.rng.randint(1, 2)
            fields = [(self.pick(self.fields) + str(j), self.gen_type(1, params), None)
                      for j in range(k)]
            return ("record", fields)
        return ("args", [self.variant_arg_type(1, params)])

    def union(self, i, name=None, params=None):
        name = name if name is not None else "Union%d" % i
        params = params if params is not None else self.type_params()
        k = self.rng.randint(1, 4)
        variants = []
        for _ in range(k):
            vname = self.pick(["Alpha", "Bravo", "Charlie", "Delta", "Echo", "Foxtrot"]) \
                    + str(self.next_cid())
            lead = self.comment() if self.chance(0.3) else None
            trailing = self.comment()
            payload = self.variant_payload(params)
            variants.append(Variant(vname, payload, lead=lead, trailing=trailing,
                                    doc=self.variant_doc()))
            kind = "none" if payload is None else payload[0]  # "none"/"record"/"args"->"value"
            self.declared_ctors.append((vname, "value" if kind == "args" else kind))
        # A `--` trailing comment or an own-line lead comment can't share the
        # variant-list's flat line (README "Custom types"), so either forces
        # the broken (one-variant-per-line) layout.
        forced = any(v.lead is not None for v in variants) or \
                 any(v.trailing is not None and v.trailing[0] == "line" for v in variants)
        broken = forced or self.chance(0.5)
        # A doc of several rows, or one with the name below it, needs the
        # union's rows.
        if any(v.doc is not None and (len(v.doc[0]) > 1 or v.doc[2]) for v in variants):
            broken = True
        doc = self.doc_comment()
        lead = None
        if doc is None and self.chance(self.crate):
            lead = [self.comment() or ("line", "k%d" % self.next_cid())]
        # The decl's own trailing comment rides the union's LAST rendered
        # line (`emit_decl`), same as the last variant's own trailing — a
        # PRE-EXISTING collision (found incidentally while verifying the
        # multiline-string trailing-comment addition, unrelated to it): if
        # the last variant already has a LINE (`--`) trailing comment, `--`
        # has no closing delimiter, so anything appended after it becomes
        # part of THAT SAME comment's text instead of a second, distinct
        # comment (`| Delta7 -- k8 -- k10` is really ONE comment reading
        # "k8 -- k10", not two) — silently merging two comments that were
        # meant to stay separate. A BLOCK (`{- -}`) last-variant trailing is
        # self-delimiting, so it's safe to append after; only the LINE case
        # needs the guard.
        last_is_line = variants and variants[-1].trailing is not None \
                       and variants[-1].trailing[0] == "line"
        trailing = None if last_is_line else self.comment()
        derives = self.rng.sample(["Eq", "Ord", "Inspect"], self.rng.randint(1, 3)) \
            if self.chance(0.2) else []
        affine = not derives and self.marks_rng.random() < 0.15
        return UnionDecl(name, params, variants, broken=broken, doc=doc,
                         lead=lead, trailing=trailing, derives=derives, affine=affine)

    def variant_doc(self):
        """A variant's doc comment, from its own stream: one row, or two to
        three with each later row at its own indent -- deeper, shallower or
        level with the opener, which is the shape a re-indent mishandles --
        after 1 to 4 spaces, on the variant's row or the row above it."""
        r = self.vdocs_rng
        if r.random() >= 0.2:
            return None
        tag = "vd%d" % self.next_cid()
        if r.random() < 0.5:
            rows = ["{-| " + tag + " -}"]
        else:
            k = r.randint(1, 2)
            rows = ["{-| " + tag]
            for j in range(k):
                rows.append(pad(r.randint(0, 14)) + ("- " if r.random() < 0.3 else "") + "row%d" % j)
            rows[-1] += " -}"
        return (rows, r.randint(1, 4), r.random() < 0.4)

    def method_doc(self):
        """A class method's doc comment (geng-lang geng-doc.md Dnene128), from
        its own stream and with its own tags, so no other draw or comment tag
        moves: one row, or two to three with each later row at its own
        column, deeper, shallower or level with the opener, or in column 1."""
        r = self.mdocs_rng
        if r.random() >= 0.25:
            return None
        tag = "md%d" % self.mdoc_count
        self.mdoc_count += 1
        if r.random() < 0.5:
            return ["{-| " + tag + " -}"]
        rows = ["{-| " + tag]
        for j in range(r.randint(1, 2)):
            rows.append(pad(r.randint(0, 14)) + ("- " if r.random() < 0.3 else "") + "row%d" % j)
        if r.random() < 0.5:
            rows[-1] += " -}"
        else:
            rows.append(pad(r.randint(0, 8)) + "-}")
        return rows

    def infix_decl(self, i):
        assoc = self.pick(["left", "right", "non"])
        prec = self.rng.randint(0, 9)
        symbol = self.custom_ops[i % len(self.custom_ops)]
        fn = "infixFn%d" % i
        lead = None
        if self.chance(self.crate):
            lead = [self.comment() or ("line", "k%d" % self.next_cid())]
        trailing = self.comment()
        return InfixDecl(assoc, prec, symbol, fn, lead=lead, trailing=trailing)

    def next_cid(self):
        c = self.cid
        self.cid += 1
        return c

    def import_exposing_items(self):
        """A mixed import `exposing` list — value names, type names (bare `T` or
        open `T(..)`), and operators `(|=)`, in arbitrary author order (the
        formatter sorts them operators → types → values). Distinct within the
        list; at least one item."""
        items = []
        items += self.rng.sample(self.vars, k=self.rng.randint(0, 2))
        for tn in self.rng.sample(self.exp_types, k=self.rng.randint(0, 2)):
            items.append(tn + ("(..)" if self.chance(0.4) else ""))
        items += self.rng.sample(self.exp_ops, k=self.rng.randint(0, 2))
        if not items:
            items.append(self.pick(self.vars))
        self.rng.shuffle(items)
        return items

    def import_stmt(self, i):
        """One `import` — see the `Import` class for the shapes covered.

        `blank`/`lead`/`anchor` are eligible on EVERY import including the
        first. An earlier version gated them behind `i > 0`, reasoning that a
        marker before the first import merely doubles up with the header's own
        spacing; that reasoning predates cd1afeb, which made the head of a run
        obey the same rule as the rest, so the head is now exactly the position
        worth generating — a `lead` there must travel with its import when the
        run sorts, and nothing else in the corpus proves it does."""
        r = self.rng.random()
        mod = self.pick(["Foo", "Bar", "Baz", "Qux"]) + str(i)
        as_name, exposing = None, None
        if r < 0.4:
            pass
        elif r < 0.6:
            as_name = "M" + str(i)
        elif r < 0.8:
            exposing = self.import_exposing_items()
        else:
            exposing = "(..)"
        lead, blank, anchor, glued_lead, inner = None, False, None, None, None
        # `lead` (a stack of 1-2 own-line comments), `glued_lead` (one comment
        # glued to the front of `import` on the same row) and `inner` (one
        # BETWEEN `import` and the module name) are mutually exclusive — see
        # `Import.__init__`.
        r2 = self.rng.random()
        # A comment glued in front of `import` puts the keyword off column 1,
        # which `geng make` and, since geng-lang D685, the parser refuse, so
        # `glued_lead` is never drawn, and that tenth of the imports has no
        # comment.
        if r2 < 0.1:
            pass
        elif r2 < 0.2:
            inner = self.maybe_multirow(self.forced_comment(kinds=("block",)))
        elif r2 < 0.4:
            n = self.rng.randint(1, 2)
            lead = [self.maybe_multirow(c) for c in self.forced_comments(n)] or None
        if self.chance(0.2):
            blank = True
            # A section header: own-line comment with the blank UNDER it, so it
            # leads nothing and must stay put while the run below it sorts.
            # Only generated with `blank`, which is what makes it anchored —
            # without one it would be an ordinary `lead`.
            if self.chance(0.4):
                anchor = self.maybe_multirow(self.forced_comment())
        trailing = self.comment_chain()
        item_lead = item_trailing = None
        if isinstance(exposing, list) and self.chance(0.3):
            idx = self.rng.randrange(len(exposing))
            if self.chance(0.5):
                c = self.maybe_multirow(self.forced_comment())
                if c is not None:
                    item_lead = (idx, c)
            else:
                chain = self.comment_chain(forced=True)
                if chain is not None:
                    item_trailing = (idx, chain)
        return Import(mod, as_name=as_name, exposing=exposing, lead=lead, blank=blank,
                      trailing=trailing, item_lead=item_lead, item_trailing=item_trailing,
                      anchor=anchor, glued_lead=glued_lead, inner=inner)

    def module(self):
        name = "Gen%d" % self.rng.randint(0, 999)
        # Skewed toward small, but with a long tail: a run only exercises the
        # sort if it has several imports in it, and the boundary markers split
        # what is generated into shorter runs still.
        nimp = self.rng.choice([0, 1, 2, 2, 3, 3, 4, 5, 6, 7])
        imports = [self.import_stmt(i) for i in range(nimp)]
        # Own-line comments below the last import — they lead nothing and stay
        # at the end of the block while the run sorts.
        imports_tail = []
        if imports and self.chance(0.15):
            imports_tail = [self.maybe_multirow(c) for c in
                            self.forced_comments(self.rng.randint(1, 2))]
        ninfix = self.rng.randint(0, 2) if self.chance(0.4) else 0
        infixes = [self.infix_decl(i) for i in range(ninfix)]
        # No effect module headers, `port` declarations or `port module`
        # keyword flips: Geng removed all three from the language (geng-lang
        # m1b-source.md §SO20, D279-D280). The slice ports had is a union.
        ndecls = self.rng.randint(1, 4)
        decls = []
        for i in range(ndecls):
            r = self.rng.random()
            if r < 0.55:
                decls.append(self.decl(i))
            elif r < 0.67:
                decls.append(self.type_alias(i))
            elif r < 0.8:
                decls.append(self.union(i))
            elif r < 0.85:
                decls.append(self.class_decl(i))
            elif r < 0.9:
                decls.append(self.instance_decl(i))
            elif r < 0.95:
                decls.append(self.prim_decl(i))
            else:
                decls.append(self.extern_decl(i))
        exposing = self.module_exposing(decls)
        hdr = self.header_exposing_comments(exposing)
        return Module(name, imports, decls, infixes=infixes, doc=self.doc_comment(),
                      exposing=exposing,
                      imports_tail=imports_tail,
                      **hdr)

    def header_exposing_comments(self, exposing):
        """Layout and comments for the module header's export list.

        The header obeys the same rules as an import's `exposing`
        (docs/sorting.md covers both together), and until now it was emitted
        flat and comment-free, so every header-side case in that document was
        fixture-only. Returns the `Module` kwargs."""
        broken = isinstance(exposing, list) and len(exposing) > 1 and self.chance(0.4)
        item_lead = item_trailing = None
        if broken and self.chance(0.45):
            idx = self.rng.randrange(len(exposing))
            if self.chance(0.5):
                c = self.maybe_multirow(self.forced_comment())
                if c is not None:
                    item_lead = (idx, c)
            else:
                chain = self.comment_chain(forced=True)
                if chain is not None:
                    item_trailing = (idx, chain)
        header_trailing = None
        if self.chance(0.2):
            header_trailing = self.comment_chain(forced=True)
        return {"exposing_broken": broken,
                "exposing_item_lead": item_lead,
                "exposing_item_trailing": item_trailing,
                "header_trailing": header_trailing}

    def module_exposing(self, decls):
        """The module header's export list: the string `(..)` half the time,
        otherwise a LIST of the real declared names — a union may be exposed
        open (`Name(..)`, exposing its constructors) or closed, every other decl
        by its bare name. Arbitrary order (the formatter sorts it operators →
        types → values). Explicit lists reference only names this module
        actually declares, so the module is well-formed, not just parseable."""
        if self.chance(0.5):
            return "(..)"
        items = []
        for d in decls:
            if isinstance(d, (ClassDecl, InstanceDecl)):
                continue  # an instance names nothing; a class stays unexported
            if isinstance(d, UnionDecl):
                items.append(d.name + ("(..)" if self.chance(0.5) else ""))
            else:
                items.append(d.name)
        if not items:
            return "(..)"
        self.rng.shuffle(items)
        return items


def generate(seed, max_depth, comment_rate):
    rng = random.Random(seed)
    return Gen(rng, max_depth, comment_rate).module()


# ───────────────────────────── oracles ────────────────────────────────────

def run_app(args, timeout=60):
    return subprocess.run([NODE, APP] + args, capture_output=True,
                          text=True, timeout=timeout)


# Set by --diff-against. `None` disables oracle 10 entirely, so a plain sweep
# pays nothing for it.
_REF_APP = None


def run_ref_app(args, timeout=60):
    return subprocess.run([NODE, _REF_APP] + args, capture_output=True,
                          text=True, timeout=timeout)


def first_real_line(out):
    for line in out.splitlines():
        s = line.strip()
        if s and not s.startswith("--"):
            return s
    ls = out.splitlines()
    return ls[0] if ls else ""


def comment_multiset(path):
    """(type, normalizedText) multiset from the real lexer via --pre-context.

    A `block` comment's value is verbatim byte-for-byte ONLY while it stays
    on one physical row — verified directly against the app: `{-   x   -}`
    round-trips with its interior padding untouched. The instant a block
    comment spans multiple rows (v1.25), the formatter re-derives each
    continuation line's leading whitespace (re-based under `{-`, preserving
    the lines' RELATIVE indentation to each other but not their absolute
    column) and right-trims every line's trailing whitespace — verified by
    diffing a multi-row comment's `--pre-context` value before and after a
    `--show` round-trip. Comparing raw bytes there would report a false
    comment-loss finding on every multi-row block comment purely from that
    legitimate re-layout, so a multi-row value is compared as its sequence
    of per-line-stripped content instead — the same "positions are
    discarded, only content matters" principle a `line` comment's
    right-trim already applies, extended to each physical row."""
    r = run_app(["--pre-context", path])
    if r.returncode != 0:
        return None
    try:
        data = json.loads(r.stdout)
    except json.JSONDecodeError:
        return None
    ms = {}
    for c in data.get("comments", []):
        t = c.get("type")
        v = c.get("value", "")
        if t == "line":
            key = (t, v.rstrip())
        elif "\n" in v:
            key = (t, tuple(line.strip() for line in v.split("\n")))
        else:
            key = (t, v)
        ms[key] = ms.get(key, 0) + 1
    return ms


# ─────────────────── permutation oracle (author-order invariance) ─────────

def _base_name(item):
    """The sort key of an exposing item, minus its `(..)` suffix / operator
    parens — two items with the same base name are a TIE, and a tie makes the
    author's order observable through the stable sort."""
    s = item[:-4] if item.endswith("(..)") else item
    return s.strip("()")


def _split_runs(imports):
    """Split into runs at the blank lines. A blank line is the only boundary
    (docs/sorting.md), so an import carrying `blank` starts a new run."""
    runs, cur = [], []
    for imp in imports:
        if imp.blank and cur:
            runs.append(cur)
            cur = []
        cur.append(imp)
    if cur:
        runs.append(cur)
    return runs


def _reverse_run(run):
    """Reverse one import run, leaving the position-anchored markers behind.

    `blank` and `anchor` describe the SLOT, not the import — the run's blank
    line and the section header above it stay where they are while the imports
    beneath them move. Returns None if the run cannot be safely reordered."""
    if len(run) < 2:
        return None
    if any(imp.anchor is not None for imp in run[1:]):
        return None  # an anchor off the head slot: not a shape we can pin
    names = [imp.mod for imp in run]
    if len(set(names)) != len(names):
        return None  # duplicate module names sort stably, so order is observable
    head_blank, head_anchor = run[0].blank, run[0].anchor
    rev = list(reversed(run))
    for imp in rev:
        imp.blank, imp.anchor = False, None
    rev[0].blank, rev[0].anchor = head_blank, head_anchor
    return rev


def _reverse_exposing_items(items, lead, trailing):
    """Reverse an `exposing` list with index 0 pinned, remapping the commented
    items' indices. `(new_items, new_lead, new_trailing)`, or None if the list
    cannot be safely reordered.

    Index 0 is pinned because a comment leading the FIRST item is not attached
    to that item at all: the parser hands it back as a header comment after
    `exposing` (docs/sorting.md, "A comment written before the first name"), so
    it stays at the front of the list while the names sort. The same comment at
    index >= 1 travels with its name. Moving an item across that boundary would
    change the output for a legitimate reason and report a false find.

    Shared by an import's `exposing` and the module header's, which sort and
    carry comments under identical rules."""
    if not isinstance(items, list) or len(items) < 3:
        return None  # with index 0 pinned, < 3 items has no other arrangement
    bases = [_base_name(it) for it in items]
    if len(set(bases)) != len(bases):
        return None
    n = len(items)
    perm = [0] + list(range(n - 1, 0, -1))  # old index now sitting in each slot
    inv = {old: new for new, old in enumerate(perm)}
    remap = lambda t: None if t is None else (inv[t[0]], t[1])
    return [items[j] for j in perm], remap(lead), remap(trailing)


def _reverse_exposing(imp):
    """`_reverse_exposing_items` applied to one import. True if it moved."""
    r = _reverse_exposing_items(imp.exposing, imp.item_lead, imp.item_trailing)
    if r is None:
        return False
    imp.exposing, imp.item_lead, imp.item_trailing = r
    return True


def _reverse_header_exposing(m):
    """`_reverse_exposing_items` applied to the module header. True if it moved.

    One exemption, alongside the pinned index 0 and the tie bail-out: a **flat**
    header list carrying a trailing comment is order-dependent BY DESIGN, so
    permuting it would report a divergence that is documented behavior rather
    than a bug. On one row, a comment past the `)` and a comment trailing the
    last name are written in the same place, and the `)` has no position in the
    AST to separate them, so a comment close enough to it is read as trailing
    that name — and then travels with it through the sort. The README's "A
    comment past a flat list" explains why both readings are needed and why the
    gap width is the only signal available.

    The shape is still GENERATED, and still checked by every other oracle
    (crash, AST equivalence, idempotency, comment preservation) — it is legal,
    stable input. Only the invariance check, the one thing it cannot satisfy,
    skips it. A vertical list has no such problem: its `)` is on a row of its
    own, which is what made the pin possible, so it is permuted normally."""
    if not m.exposing_broken and m.header_trailing is not None:
        return False
    r = _reverse_exposing_items(m.exposing, m.exposing_item_lead,
                                m.exposing_item_trailing)
    if r is None:
        return False
    m.exposing, m.exposing_item_lead, m.exposing_item_trailing = r
    return True


def permute_module(m):
    """A copy of `m` with every sortable list written in a DIFFERENT author
    order, each comment still attached to the same owner. None if there is
    nothing safely reorderable.

    This is the sort's actual contract: reordering imports within a run, or
    names within an `exposing` list, must not change the formatted output.
    Unlike every other oracle here it needs no model of where a comment is
    supposed to land — only that both author orders agree on where it lands.
    A comment that travels with the wrong neighbour is invisible to the
    comment-multiset oracle (which discards positions) and to idempotency
    (a wrong-but-stable placement is still a fixed point); it shows up here.

    Reversal rather than a shuffle: it is a maximal reordering, and being
    deterministic it keeps `--seed` an exact replay."""
    p = copy.deepcopy(m)
    changed = False

    runs = _split_runs(p.imports)
    out = []
    for run in runs:
        rev = _reverse_run(run)
        if rev is None:
            out.extend(run)
        else:
            out.extend(rev)
            changed = True
    p.imports = out

    for imp in p.imports:
        if _reverse_exposing(imp):
            changed = True

    if _reverse_header_exposing(p):
        changed = True

    return p if changed else None


def check(src, tmpdir, m=None):
    """Run all oracles on `src`. Returns (bucket, detail_dict).
    bucket == 'ok' on full pass; 'quarantine' for a parse failure (generator bug).

    `m` is the module `src` was emitted from; passing it enables the three
    oracles that need the tree rather than the text -- the author-order
    permutation (4) and the two layout oracles that compare the output against
    what the author actually wrote (8 and 9).
    """
    inp = os.path.join(tmpdir, "input.gren")
    with open(inp, "w") as f:
        f.write(src)

    # Oracle 1: parses at all? A failure is a GENERATOR bug, not a formatter find.
    try:
        pre = run_app(["--pre-ast", inp])
    except subprocess.TimeoutExpired:
        return "quarantine", {"msg": "parse timed out"}
    if pre.returncode != 0 or "FAILED TO PARSE" in (pre.stdout + pre.stderr):
        return "quarantine", {"msg": first_real_line(pre.stdout + pre.stderr)}

    # Oracle 2: --show buys no-crash + AST-equiv + idempotent + reparses.
    try:
        show = run_app(["--show", inp])
    except subprocess.TimeoutExpired:
        return "timeout", {"msg": "format timed out (>60s)"}
    out = show.stdout + show.stderr
    if show.returncode != 0:
        return show_failure_class(out), {"msg": first_real_line(out), "stderr": out}

    # Oracle 10 (opt-in, --diff-against): does a SECOND binary format this module
    # to the same bytes?
    #
    # Every other oracle here judges one binary against itself: they ask whether
    # the output is stable, AST-preserving, comment-preserving and shaped the way
    # the author wrote it. A refactor that is supposed to change nothing can
    # satisfy all of them and still have moved a layout decision, because the
    # moved decision is stable, AST-preserving, comment-preserving and plausible.
    # The only oracle for "did this change anything?" is the other binary.
    #
    # Placed straight after oracle 2 so a drift is reported against a module the
    # binary under test formatted cleanly -- a difference from a baseline is only
    # interesting once our own side is known good.
    if _REF_APP is not None:
        try:
            ref = run_ref_app(["--show", inp])
        except subprocess.TimeoutExpired:
            return "ref-error", {"msg": "baseline format timed out (>60s)"}
        if ref.returncode != 0:
            # The baseline cannot format what we can. Across versions that is
            # usually syntax it predates, so it is counted apart from a drift
            # rather than called a find.
            return "ref-error", {"msg": first_real_line(ref.stdout + ref.stderr)}
        if ref.stdout != show.stdout:
            return "layout-drift", {"msg": "output differs from --diff-against baseline",
                                    "ours": show.stdout, "theirs": ref.stdout}

    # Oracle 3: comment preservation (the 4th oracle the generator enables).
    formatted = show.stdout
    fmt = os.path.join(tmpdir, "formatted.gren")
    with open(fmt, "w") as f:
        f.write(formatted)
    before = comment_multiset(inp)
    after = comment_multiset(fmt)
    if before is not None and after is not None and before != after:
        missing = _ms_diff(before, after)
        extra = _ms_diff(after, before)
        return "comment-loss", {"msg": "comments changed",
                                "missing": missing, "extra": extra,
                                "formatted": formatted}

    # Oracle 4: author-order invariance. Rewriting the same module with its
    # imports / exposing names in a different order must format identically.
    if m is not None:
        bucket, detail = _check_permutation(m, src, formatted, tmpdir)
        if bucket is not None:
            return bucket, detail

    # Oracle 5: predicate/renderer agreement.
    bucket, detail = _check_predicates(inp)
    if bucket is not None:
        detail["formatted"] = formatted
        return bucket, detail

    # Oracle 6: the --remove-unused-imports transform.
    bucket, detail = _check_remove_unused_imports(src, formatted, inp, tmpdir)
    if bucket is not None:
        return bucket, detail

    # Oracles 7-9: the LAYOUT oracles (see their section). These three ask about
    # the shape of the output rather than about a round trip, which is the only
    # way a stable-but-wrong layout is visible from here.
    bucket, detail = _check_stranded_operator(formatted)
    if bucket is not None:
        return bucket, detail

    bucket, detail = _check_spontaneous_break(m, formatted)
    if bucket is not None:
        return bucket, detail

    bucket, detail = _check_break_ignored(m, src, formatted, tmpdir)
    if bucket is not None:
        return bucket, detail

    return "ok", {"formatted": formatted}


def show_failure_class(out):
    """Which class a non-zero `--show` belongs to, read off its own message."""
    if "NOT IDEMPOTENT" in out:
        return "non-idempotent"
    if "Please report this" in out or "box:" in out or "unreachable" in out:
        return "crash"
    return "ast-mismatch"


def _check_remove_unused_imports(src, formatted, path, tmpdir):
    """`--remove-unused-imports` is a whole second transform over the same AST
    and comment stream: it deletes imports, trims exposing lists, invents
    placeholder comments, and renumbers every row after a cut
    (`ShiftPositions`). Until 2026-08-10 nothing but a fixture suite had ever
    run it — no fuzzer, no matrix cell, no oracle — while the row-shifting it
    does under comments is the exact shape that keeps producing comment bugs
    on the ordinary path.

    Three checks, in cost order:

    1. `--show` with the flag buys the same four invariants it buys without
       it, but about the POST-REMOVAL AST: no crash, the output reparses, its
       AST matches what the transform produced, and formatting is a fixed
       point. Reported under `rui-` names so a find is never confused with
       one on the ordinary path — which cannot be at fault, because oracle 2
       already passed on this very module.
    2. Removal is itself a fixed point: running it on its own output must
       change nothing. An import the first pass should have removed (or a
       comment it should have settled) shows up here as a second diff.
    3. **No pair of surviving comments swaps unless the author or the sort
       asked for it.** Removal may legitimately delete a comment — one inside
       a removed import, or trailing a trimmed name on its row — but never
       invent, duplicate, or reorder one, and a comment that changes place
       relative to its neighbours has moved to a different declaration.

       Getting the baseline right took three tries, because TWO legitimate
       reorderings exist and they point opposite ways. `SortSymbols` reorders
       an import run and a comment riding an import travels with it, so
       `import Qux {- a -}` above `import Baz {- b -}` comes back sorted, `b`
       first (seed 40000033) — the FORMATTED order. But *removing* an import
       takes its comment out of the run, and it falls back to where the
       author wrote it (seed 40000085) — the AUTHORED order. Nor is it one or
       the other per file: a module can do both at once, sorting the comments
       on its surviving imports while a removed import's comment stays put
       (seed 41000219), which fits neither sequence.

       Per PAIR there are only two possible orders, so the two baselines
       between them allow at most both — and when they AGREE on a pair, that
       is the only order either mechanism can produce. So the check is: for
       every pair of surviving comments whose authored and formatted order
       agree, the output must agree too. It permits every rearrangement the
       sort or the removal can explain and nothing else.

       The generator's `kN` tokens make this exact; the
       `-- removed import Foo` placeholders carry no `kN` and are correctly
       invisible to it. What it gives up: a comment failing to travel with a
       SURVIVING import reads as authored order and is accepted — that one is
       oracle 4's (author-order invariance), and it reaches it through the
       ordinary path where the same sort runs.

    Skipped for a module with no imports, where the transform has nothing to
    do at all."""
    if "\nimport " not in formatted and not formatted.startswith("import "):
        return None, None
    try:
        r1 = run_app(["--remove-unused-imports", "--show", path])
    except subprocess.TimeoutExpired:
        return "timeout", {"msg": "remove-unused-imports timed out (>60s)"}
    out = r1.stdout + r1.stderr
    if r1.returncode != 0:
        return "rui-" + show_failure_class(out), {
            "msg": first_real_line(out), "stderr": out}

    removed = r1.stdout
    second = os.path.join(tmpdir, "rui.gren")
    with open(second, "w") as f:
        f.write(removed)
    try:
        r2 = run_app(["--remove-unused-imports", "--show", second])
    except subprocess.TimeoutExpired:
        return "timeout", {"msg": "remove-unused-imports re-run timed out (>60s)"}
    if r2.returncode != 0:
        # The transform's own output no longer survives its own pipeline.
        return "rui-" + show_failure_class(r2.stdout + r2.stderr), {
            "msg": "on the transform's own output: %s"
                   % first_real_line(r2.stdout + r2.stderr),
            "stderr": r2.stdout + r2.stderr, "removed": removed}
    if r2.stdout != removed:
        return "rui-not-fixpoint", {
            "msg": "a second removal pass changed the file",
            "removed": removed, "removed2": r2.stdout}

    after = re.findall(r"k\d+", removed)
    authored = re.findall(r"k\d+", src)
    sorted_ = re.findall(r"k\d+", formatted)
    # A `-- removed import Foo` placeholder is a third legitimate way for a
    # comment to move, and one this cannot model: the placeholder becomes the
    # LEAD of the import below it and the pair travels together to that
    # import's sorted position, carrying the author's own comment above it
    # (fixture `GroupsSeparate` blesses exactly this). Its presence is the
    # signal that comments were deliberately re-anchored, so the ordering
    # check stands down for that module rather than reporting designed
    # behaviour (seed 41000014). Every other module is still judged, the
    # bug this check was added for among them — a glued lead makes no
    # placeholder.
    #
    # It is not free, and the cost is measured rather than assumed: of the
    # three seeds that caught the row-overlap bug before the gate went in
    # (40000007/67/101), two now go quiet, because those modules make a
    # placeholder somewhere else entirely. One in three still fires, which
    # over a sweep of any size is plenty, and the alternative is a check
    # that reports designed behaviour at three times the rate it reports
    # bugs.
    if "-- removed import " in removed:
        return None, None
    swap = _unexplained_swap(after, authored, sorted_)
    if swap is not None:
        a, b = swap
        return "rui-comment-order", {
            "msg": "%s and %s come back swapped, and neither the authored nor "
                   "the formatted order puts them that way: %s vs authored %s "
                   "vs formatted %s"
                   % (a, b, " ".join(after), " ".join(authored),
                      " ".join(sorted_)),
            "removed": removed}
    if len(set(after)) != len(after) or not set(after) <= set(authored):
        # Duplicated or invented outright -- the ordering check above only
        # looks at pairs it can find on both sides.
        return "rui-comment-order", {
            "msg": "comments duplicated or invented: %s vs authored %s"
                   % (" ".join(after), " ".join(authored)),
            "removed": removed}
    return None, None


def _unexplained_swap(after, authored, sorted_):
    """The first pair of surviving comments whose order flipped even though
    both baselines agreed on it, or None.

    A pair the two baselines DISAGREE on is unconstrained: one mechanism puts
    it each way, and a single file can use both (see the docstring above)."""
    pos_a = {k: i for i, k in enumerate(authored)}
    pos_s = {k: i for i, k in enumerate(sorted_)}
    for i, x in enumerate(after):
        for y in after[i + 1:]:
            if x not in pos_a or y not in pos_a or x not in pos_s or y not in pos_s:
                continue
            if (pos_a[x] < pos_a[y]) == (pos_s[x] < pos_s[y]) and pos_a[y] < pos_a[x]:
                return y, x
    return None


def _check_predicates(path):
    """`--audit-predicates`: every layout predicate that claims a node breaks
    must be telling the truth about that node's own rendered box.

    This is the ONE oracle here that is not a self-consistency check. Oracles
    1-4 all compare the formatter against itself or against its own input, so
    output that is wrongly laid out but deterministic, AST-equivalent, idempotent
    and comment-preserving passes every one of them. `audit-predicates.py` runs
    this over the corpus and `matrix-syntax.py` over its generated cells; until
    2026-08-09 nothing ran it over RANDOM structure, which is the only place a
    predicate meets a conjunction of features nobody wrote by hand.

    Only ROOT findings count. A recursive predicate's `Array.any … children`
    fallback makes one wrong leaf wrong at every ancestor too, so the propagated
    ones are the same bug counted again — the same split `audit-predicates.py`
    reports and for the same reason.

    An audit that cannot run is not a finding: the file already parsed and
    formatted by the time we get here, so a non-zero exit or unreadable JSON is
    this harness talking to the app wrongly, and it is surfaced as `gen-error`
    rather than blamed on the formatter."""
    try:
        proc = run_app(["--audit-predicates", path])
    except subprocess.TimeoutExpired:
        return "gen-error", {"msg": "predicate audit timed out"}
    if proc.returncode != 0:
        return "gen-error", {"msg": "predicate audit failed: %s"
                                    % first_real_line(proc.stdout + proc.stderr)}
    try:
        findings = json.loads(proc.stdout)
    except ValueError:
        return "gen-error", {"msg": "predicate audit emitted no JSON"}
    roots = [f for f in findings if not f.get("propagated")]
    if not roots:
        return None, None
    return "predicate-lie", {
        "msg": "%d predicate lie(s): %s" % (
            len(roots),
            ", ".join(sorted({"%s on %s" % (f.get("predicate"), f.get("boxKind"))
                              for f in roots}))),
        "findings": roots,
        "propagated": len(findings) - len(roots),
    }


def _check_permutation(m, src, formatted, tmpdir):
    """Format the reordered twin of `m` and require the same output.
    Returns (None, None) when the oracle passes or does not apply.

    A failure of ANY kind on the twin is reported as `sort-order` rather than
    as its own crash/idempotency class, because the artifact a human needs is
    the pair of inputs — the twin's own bucket is visible in the message."""
    perm = permute_module(m)
    if perm is None:
        return None, None
    try:
        psrc = emit_module(perm)
    except Exception as e:
        # The permuter built a tree the emitter cannot render — a bug in this
        # script, not a formatter find. Surfaced as gen-error rather than
        # swallowed, so it cannot quietly disable the oracle.
        return "gen-error", {"msg": "permuted emit failed: %r" % (e,)}
    if psrc == src:
        return None, None
    # Reordering must not lose, add, or rename a comment — the generator's
    # comments are unique `kN` tokens, so this is exact. A permuter that
    # dropped one would show up as a formatter find (two orders, two outputs)
    # when the real fault is in this script; check it before blaming anyone.
    if sorted(re.findall(r"k\d+", src)) != sorted(re.findall(r"k\d+", psrc)):
        return "gen-error", {"msg": "permutation changed the comment multiset"}
    ppath = os.path.join(tmpdir, "permuted.gren")
    with open(ppath, "w") as f:
        f.write(psrc)
    try:
        pshow = run_app(["--show", ppath])
    except subprocess.TimeoutExpired:
        return "sort-order", {"msg": "reordered twin timed out", "permuted": psrc}
    pout = pshow.stdout + pshow.stderr
    if pshow.returncode != 0:
        return "sort-order", {"msg": "reordered twin failed to format: %s"
                                     % first_real_line(pout),
                              "permuted": psrc, "stderr": pout}
    if pshow.stdout != formatted:
        return "sort-order", {"msg": "output depends on the author's order",
                              "permuted": psrc, "formatted": formatted,
                              "perm_formatted": pshow.stdout}
    return None, None


def _ms_diff(a, b):
    out = []
    for k, n in a.items():
        d = n - b.get(k, 0)
        if d > 0:
            out.append((k[0], k[1], d))
    return out


# ─────────────────────────── layout oracles ───────────────────────────────
#
# Oracles 7-9 ask about the SHAPE of the output. Oracles 1-6 all ask about a
# round trip, and that difference is the point: a formatter that lays a
# construct out wrongly but does so STABLY -- same AST, same comments, a fixed
# point -- passes 1-6 for ever. Three of the five bugs the `<|` work uncovered
# on 2026-08-19/20 were exactly that shape (`299c912` stranded a `|>`,
# `5fff8cc` broke a chain row the author kept flat, `afa9ea5` flattened one the
# author broke), and the only gate that saw any of them was `matrix-syntax.py`'s
# elm-format parity, which this generator has no twin of.
#
# Each of the three is a claim checkable from the emitted source and the
# formatted output alone, so none of them needs elm-format. Every exclusion
# below was MEASURED against the build of 2026-08-20 and the measurement is
# quoted where it decided something -- an exclusion that is really a guess is
# how one of these goes quietly vacuous.

_LONE_OPERATOR = re.compile(
    r"^\s*(" + "|".join(re.escape(o) for o in
                        sorted(BINOPS + PIPES, key=len, reverse=True)) + r")\s*$")


def _check_stranded_operator(formatted):
    r"""Oracle 7: an operator alone on a row of its own.

    `a |> \rows ->` rendered as `|>` alone with the lambda a tab stop below -- a
    shape gren-format emitted nowhere else, recorded in `settledDecisions.md` as
    "surely a bug" and fixed in `299c912`. Nothing here could see it: it is
    stable, AST-preserving and comment-preserving.

    Two exemptions, both read off the 388-fixture corpus rather than assumed.
    The corpus holds 14 lone-operator rows and every one is one of these:

      - `<|`, always. A backward chain whose step body ends multi-line puts the
        next `<|` on a row of its own by design (`BackwardPipeMultilineSeed`,
        `BackwardPipeCommentNesting`, `PipelineOperandLeadingComment`). Nothing
        in the text tells that apart from a stranding, so `<|` is skipped whole:
        this oracle covers `|>` and the ordinary binops, and says so rather than
        pretending to cover `<|`.
      - an operand that leads with a comment. The comment has taken the
        operator's row, so the operator has nothing left to share it with
        (`PipelineOperandLeadingComment`). The exemption tests the fact that
        makes it legal -- the next non-blank row opens with a comment.

    Rows inside a `\"\"\"` string are skipped: their content is arbitrary text
    and an operator alone on one of them is a string, not a layout.
    """
    lines = formatted.split("\n")
    in_string = False
    for i, line in enumerate(lines):
        if in_string:
            in_string = line.count('"""') % 2 == 0
            continue
        if line.count('"""') % 2 == 1:
            in_string = True
            continue
        hit = _LONE_OPERATOR.match(line)
        if hit is None or hit.group(1) == "<|":
            continue
        nxt = next((l for l in lines[i + 1:] if l.strip()), "")
        if nxt.lstrip().startswith(("--", "{-")):
            continue
        return "stranded-operator", {
            "msg": "`%s` alone on row %d" % (hit.group(1), i + 1),
            "row": i + 1, "formatted": formatted}
    return None, None


def _formatted_decl_block(formatted, name):
    """The formatted rows of top-level declaration `name`, head row first.

    A top-level declaration starts at column 1 and every continuation row is
    indented, so the block is the row that starts with the name plus every row
    after it that is blank or indented. The signature is skipped by SHAPE
    (`name :`) rather than by position, because a leading comment can sit
    between the signature and the body.

    Blank and comment-only rows are dropped. A trailing comment the formatter
    moves onto a row of its own is a comment decision -- oracle 3 and the
    idempotency half of oracle 2 own that question -- not a break in the
    expression, which is what the caller is counting.
    """
    lines = formatted.split("\n")
    head = re.compile(r"^%s\b" % re.escape(name))
    sig = re.compile(r"^%s\s*:" % re.escape(name))
    start = next((i for i, l in enumerate(lines)
                  if head.match(l) and not sig.match(l)), None)
    if start is None:
        return None
    block = [lines[start]]
    for l in lines[start + 1:]:
        if l.strip() and not l.startswith((" ", "\t")):
            break
        block.append(l)
    return [l for l in block if l.strip() and not re.match(r"^\s*(--|\{-)", l)]


def _has_if(node):
    """Does this subtree hold an `If`? The one construct where `multiline()`
    and the formatter disagree: `multiline()` is the EMITTER's model and calls
    an inline `if a then b else c` single-row, while the formatter always breaks
    an `if` (measured -- and the parenthesized form breaks too)."""
    return any(isinstance(x, If) for x in _all_nodes(node))


def _check_spontaneous_break(m, formatted):
    """Oracle 8: a declaration body the author wrote on ONE row must come back
    on one row.

    `v = seed |> fn <| one`, written flat with nothing in it that has to break,
    came back across three -- and only in that mixing order, because
    `a |> b <| c` is tagged `<|` by the parser and took the branch that gave
    every step its own row (`5fff8cc`). Stable, so oracles 1-6 were silent.

    The precondition is the emitter's own `multiline()`: when it says the body
    is one row, no child of it can be multi-row either, so any break in the
    output was the formatter's own idea. Two guards keep that honest -- a body
    holding an `If` is skipped (see `_has_if`), and so is a declaration with a
    broken parameter pattern, whose formatted HEAD is multi-row and would be
    counted as body rows.

    Every other single-row body was checked against the app directly and stays
    on one row: a lambda, a 2-field record literal, a record update, a 3-item
    array, a 3-argument call, a `++` chain, a mixed `|>`/`<|` chain, a negation,
    a field access.

    Yield, measured over 300 seeds at the defaults: 0.13 checks per seed, no
    false positives. Thin per seed -- most generated bodies are blocks -- but a
    million seeds is ~130k checks, and a flat operator chain as a whole
    declaration body is squarely inside the population it does reach.
    """
    if m is None:
        return None, None
    for d in m.decls:
        if not isinstance(d, Decl):
            continue
        if multiline(d.body) or d.body_below or _has_if(d.body):
            continue
        if any(getattr(p, "broken", False) for p in d.params):
            continue
        block = _formatted_decl_block(formatted, d.name)
        if block is None or len(block) - 1 <= 1:
            continue
        return "spontaneous-break", {
            "msg": "`%s`: body written on 1 row came back on %d"
                   % (d.name, len(block) - 1),
            "decl": d.name, "formatted": formatted}
    return None, None


# Which `broken` flags oracle 9 may ask about, and the smallest child count at
# which the flag is honoured at all. Everything here is measured (120 seeds, all
# sites, current build); the rate quoted is "flag off produced byte-identical
# output", i.e. the break bought nothing.
#
#   Binop  1+ ops     0/16 identical      Call  2+ args   0/17     Paren  0/54
#   Array  2+ items   0/6                 Record 2+       0/6      Update 2+  0/7
#
# Excluded, with the rate that excluded them:
#   If.broken            2/2 identical -- the formatter always breaks an `if`,
#                        so the flag can only ever be a no-op.
#   Call, 1 argument     2/5 -- `emit_call`'s broken path glues arg0 onto the
#                        head row, so a 1-arg broken call is usually the same
#                        TEXT as the flat one; the few that differ do so through
#                        `arg_break`, whose own placement rules make the
#                        comparison ambiguous rather than wrong.
#   Array/Record 0 or 1  2/3 and 4/5 -- a 0- or 1-item container is normalized
#                        onto one row either way.
_BREAK_FLAG_MIN = {"Binop": 1, "Call": 2, "Paren": 0,
                   "Array": 2, "Record": 2, "Update": 2}

# How many sites one seed may probe. Each costs one extra format, and the sites
# are taken in tree order rather than sampled: the shrinker re-runs `check` and
# demands the same bucket back, so the choice has to be a function of the module
# alone. The cap is NOT silent -- the report names the site it fired on.
_BREAK_PROBE_CAP = 2


def _break_flag_sites(m):
    """(decl index, node index, kind) for each author break oracle 9 may ask
    about, in tree order. See `_BREAK_FLAG_MIN` for what is left out and why."""
    sizes = {"Call": lambda n: len(n.args), "Binop": lambda n: len(n.ops),
             "Array": lambda n: len(n.items), "Record": lambda n: len(n.fields),
             "Update": lambda n: len(n.fields), "Paren": lambda n: 0}
    out = []
    for di, d in enumerate(m.decls):
        if not isinstance(d, Decl):
            continue
        for ni, n in enumerate(_all_nodes(d.body)):
            kind = type(n).__name__
            if not getattr(n, "broken", False) or kind not in _BREAK_FLAG_MIN:
                continue
            if sizes[kind](n) >= _BREAK_FLAG_MIN[kind]:
                out.append((di, ni, kind))
    return out


def _check_break_ignored(m, src, formatted, tmpdir):
    """Oracle 9: an author's break that the formatter throws away.

    `seed |> fn one` / `two` came back on one row: `InsertExpressions` unwraps a
    call operand's `AcrossOrVertical` into the step's children -- deliberately,
    to avoid a second +4 -- and that node was the only record of `forceVertical`
    (`afa9ea5`). Stable again, and unlike oracle 8 the shape has no witness in
    the output at all: a formatted file cannot say what the author wrote.

    So the test is differential. Re-emit the module with ONE `broken` flag
    turned off and format that; byte-identical output means the break bought
    nothing, i.e. it was not honoured. Two guards, each of which a measurement
    put there:

      - the flip must change the emitted SOURCE. Where it does not there is
        nothing to compare (a broken 1-arg call already glues arg0 onto its head
        row, so both spellings are the same text).
      - with the flag off the node must render on one row -- `multiline()` and
        `_has_if`. Without the `If` half, seed 165 fired on a chain holding an
        inline `if`: that chain breaks whatever the author wrote, so the extra
        break really did buy nothing and really was not a bug.

    After both, 800 seeds gave 543 comparisons and 0 findings.
    """
    if m is None:
        return None, None
    for (di, ni, kind) in _break_flag_sites(m)[:_BREAK_PROBE_CAP]:
        flat = copy.deepcopy(m)
        node = list(_all_nodes(flat.decls[di].body))[ni]
        node.broken = False
        if multiline(node) or _has_if(node):
            continue
        try:
            flat_src = emit_module(flat)
        except Exception:
            continue
        if flat_src == src:
            continue
        p = os.path.join(tmpdir, "unbroken.gren")
        with open(p, "w") as f:
            f.write(flat_src)
        try:
            shown = run_app(["--show", p])
        except subprocess.TimeoutExpired:
            continue
        if shown.returncode != 0:
            continue
        if shown.stdout == formatted:
            return "break-ignored", {
                "msg": "author break on a %s in `%s` changed nothing"
                       % (kind, flat.decls[di].name),
                "decl": flat.decls[di].name, "kind": kind,
                "unbroken": flat_src, "formatted": formatted}
    return None, None


# ───────────────────────────── shrinking ──────────────────────────────────

TRIVIAL = (Int, Var, Ctor, Qual)

def expr_slots(m):
    """Yield (node, setter) for every EXPR position, pre-order."""
    def walk(node, setter):
        yield node, setter
        for child, cset in child_slots(node):
            yield from walk(child, cset)
    for i, d in enumerate(m.decls):
        if isinstance(d, Decl):
            yield from walk(d.body, _attr_setter(d, "body"))


def child_slots(n):
    out = []
    if isinstance(n, Field):
        out.append((n.base, _attr_setter(n, "base")))
    elif isinstance(n, Paren):
        out.append((n.inner, _attr_setter(n, "inner")))
    elif isinstance(n, Annot):
        out.append((n.inner, _attr_setter(n, "inner")))
    elif isinstance(n, Meant):
        out.append((n.inner, _attr_setter(n, "inner")))
    elif isinstance(n, Call):
        out.append((n.fn, _attr_setter(n, "fn")))
        for i in range(len(n.args)):
            out.append((n.args[i], _list_setter(n.args, i)))
    elif isinstance(n, Binop):
        for i in range(len(n.operands)):
            out.append((n.operands[i], _list_setter(n.operands, i)))
    elif isinstance(n, If):
        out.append((n.cond, _attr_setter(n, "cond")))
        out.append((n.then, _attr_setter(n, "then")))
        out.append((n.els, _attr_setter(n, "els")))
    elif isinstance(n, When):
        out.append((n.scrut, _attr_setter(n, "scrut")))
        for i in range(len(n.branches)):
            out.append((n.branches[i][1], _branch_body_setter(n.branches, i)))
    elif isinstance(n, Let):
        for b in n.binds:
            out.append((b.val, _attr_setter(b, "val")))
        out.append((n.body, _attr_setter(n, "body")))
    elif isinstance(n, Lambda):
        out.append((n.body, _attr_setter(n, "body")))
    elif isinstance(n, Continuation):
        for st in n.steps:
            out.append((st.seed, _attr_setter(st, "seed")))
        out.append((n.body, _attr_setter(n, "body")))
    elif isinstance(n, (Record, Update)):
        for i in range(len(n.fields)):
            out.append((n.fields[i][1], _field_setter(n.fields, i)))
    elif isinstance(n, Array):
        for i in range(len(n.items)):
            out.append((n.items[i], _list_setter(n.items, i)))
    return out


def _attr_setter(obj, attr):
    def s(v): setattr(obj, attr, v)
    return s

def _list_setter(lst, i):
    def s(v): lst[i] = v
    return s

def _field_setter(fields, i):
    def s(v): fields[i] = (fields[i][0], v)
    return s

def _branch_body_setter(branches, i):
    def s(v): branches[i] = (branches[i][0], v, branches[i][2], branches[i][3])
    return s


def list_containers(m):
    """Yield (owner, attr, min_len) for every reducible list in the module."""
    yield m, "decls", 1
    yield m, "infixes", 0
    yield m, "imports", 0
    yield m, "imports_tail", 0
    for d in m.decls:
        if isinstance(d, UnionDecl):
            yield d, "variants", 1
        if not isinstance(d, Decl):
            continue
        for node in _all_nodes(d.body):
            if isinstance(node, Call):
                yield node, "args", 0
            elif isinstance(node, Array):
                yield node, "items", 0
            elif isinstance(node, (Record, Update)):
                yield node, "fields", 0
            elif isinstance(node, When):
                yield node, "branches", 1
            elif isinstance(node, Let):
                yield node, "binds", 1
            elif isinstance(node, Continuation):
                # Down to one step, which is still a `<|` lambda and still the
                # shape R1 glues — the chain is what R2 adds on top.
                yield node, "steps", 1


def _all_nodes(n):
    yield n
    for c, _ in child_slots(n):
        yield from _all_nodes(c)


def comment_clearers(m):
    """Yield closures that remove one comment (for the shrinker)."""
    def clear_attr(obj, attr):
        return lambda: setattr(obj, attr, None)
    def unset_flag(obj, attr):
        """Turn a boolean layout flag off — `clear_attr`'s counterpart for a
        field whose empty value is `False`, not `None` (`sig_lead_spaced`)."""
        return lambda: setattr(obj, attr, False)
    def chain_pop(obj, attr):
        """Shrink a CHAIN-shaped field (`Gen.comment_chain`'s plain-list
        shape — `imp.trailing` / `m.header_trailing`) by one link, finer
        grained than `clear_attr`'s drop-the-whole-field. Only meaningful
        when the chain has >1 link; callers gate on that."""
        return lambda: setattr(obj, attr, getattr(obj, attr)[:-1])
    def indexed_chain_pop(obj, attr):
        """Same, for the `(index, chain)` shape (`item_trailing` /
        `exposing_item_trailing`) — the index is preserved, only the chain
        loses its last link."""
        def pop():
            idx, chain = getattr(obj, attr)
            setattr(obj, attr, (idx, chain[:-1]))
        return pop
    if getattr(m, "doc", None) is not None:
        yield clear_attr(m, "doc")
    if m.header_trailing is not None:
        yield clear_attr(m, "header_trailing")
        if len(m.header_trailing) > 1:
            yield chain_pop(m, "header_trailing")
    if m.exposing_item_lead is not None:
        yield clear_attr(m, "exposing_item_lead")
    if m.exposing_item_trailing is not None:
        yield clear_attr(m, "exposing_item_trailing")
        if len(m.exposing_item_trailing[1]) > 1:
            yield indexed_chain_pop(m, "exposing_item_trailing")
    for d in m.infixes:
        if d.lead:
            yield clear_attr(d, "lead")
        if d.trailing is not None:
            yield clear_attr(d, "trailing")
    for imp in m.imports:
        if imp.lead:
            yield clear_attr(imp, "lead")
            if len(imp.lead) > 1:
                yield chain_pop(imp, "lead")
        if imp.glued_lead is not None:
            yield clear_attr(imp, "glued_lead")
        if imp.inner is not None:
            yield clear_attr(imp, "inner")
        if imp.anchor is not None:
            yield clear_attr(imp, "anchor")
        if imp.trailing is not None:
            yield clear_attr(imp, "trailing")
            if len(imp.trailing) > 1:
                yield chain_pop(imp, "trailing")
        if imp.item_lead is not None:
            yield clear_attr(imp, "item_lead")
        if imp.item_trailing is not None:
            yield clear_attr(imp, "item_trailing")
            if len(imp.item_trailing[1]) > 1:
                yield indexed_chain_pop(imp, "item_trailing")
    for d in m.decls:
        if getattr(d, "doc", None) is not None:
            yield clear_attr(d, "doc")
        if d.lead:
            yield clear_attr(d, "lead")
        if getattr(d, "sig_trailing", None) is not None:
            yield clear_attr(d, "sig_trailing")
            if len(d.sig_trailing) > 1:
                yield chain_pop(d, "sig_trailing")
        if getattr(d, "sig_lead", None):
            yield clear_attr(d, "sig_lead")
            if len(d.sig_lead) > 1:
                yield chain_pop(d, "sig_lead")
            if getattr(d, "sig_lead_spaced", False):
                yield unset_flag(d, "sig_lead_spaced")
        if d.trailing is not None:
            yield clear_attr(d, "trailing")
        if getattr(d, "arrow_comment", None) is not None:
            yield clear_attr(d, "arrow_comment")
        if isinstance(d, UnionDecl):
            for v in d.variants:
                if v.lead is not None:
                    yield clear_attr(v, "lead")
                if v.trailing is not None:
                    yield clear_attr(v, "trailing")
        if not isinstance(d, Decl):
            continue
        for node in _all_nodes(d.body):
            if getattr(node, "pre", None):
                yield clear_attr(node, "pre")
            if isinstance(node, MultilineStr) and node.trailing is not None:
                yield clear_attr(node, "trailing")
            if isinstance(node, Let):
                for b in node.binds:
                    if b.lead is not None:
                        yield clear_attr(b, "lead")
                        # A RUN (`Gen.comment_run`) shrinks a member at a time
                        # first: a find that needs two comments in the slot must
                        # not be minimized straight past the run to no comment
                        # at all, and one that needs only one should say so.
                        if len(b.lead) > 1:
                            yield chain_pop(b, "lead")
                    if b.trailing is not None:
                        yield clear_attr(b, "trailing")
            if isinstance(node, Continuation):
                if node.body_lead is not None:
                    yield clear_attr(node, "body_lead")
                    if len(node.body_lead) > 1:
                        yield chain_pop(node, "body_lead")
                for st in node.steps:
                    if st.gap is not None:
                        yield clear_attr(st, "gap")
                    if st.lead is not None:
                        yield clear_attr(st, "lead")
                        if len(st.lead) > 1:
                            yield chain_pop(st, "lead")
            if isinstance(node, When):
                for i in range(len(node.branches)):
                    if node.branches[i][2] is not None:
                        def clr(br=node.branches, idx=i):
                            br[idx] = (br[idx][0], br[idx][1], None,
                                       br[idx][3])
                        yield clr
                        if len(node.branches[i][2]) > 1:
                            def pop(br=node.branches, idx=i):
                                br[idx] = (br[idx][0], br[idx][1],
                                           br[idx][2][:-1], br[idx][3])
                            yield pop


def layout_resetters(m):
    """Yield closures that put ONE baked block-layout choice back to the shape
    this emitter produced before that axis existed (v1.36): body below the `=`
    / `->`, branch body on its own row, blank lines in, `else if` unchained.

    Same rationale as `broken_patterns`, one construct family over: a find that
    survives every other reduction but not this one is a find ABOUT the
    authored layout, and one that survives this too was never about it."""
    def off(obj, attr):
        return lambda: setattr(obj, attr, False)
    def on(obj, attr):
        return lambda: setattr(obj, attr, True)
    for d in m.decls:
        if not isinstance(d, Decl):
            continue
        if d.body_below:
            yield off(d, "body_below")
        for node in _all_nodes(d.body):
            if isinstance(node, If):
                if node.no_blank:
                    yield off(node, "no_blank")
                if node.chain_else:
                    yield off(node, "chain_else")
            elif isinstance(node, When):
                if not node.blanks:
                    yield on(node, "blanks")
                for i in range(len(node.branches)):
                    if node.branches[i][3]:
                        def unglue(br=node.branches, idx=i):
                            br[idx] = (br[idx][0], br[idx][1], br[idx][2],
                                       False)
                        yield unglue
            elif isinstance(node, Lambda):
                if node.body_below:
                    yield off(node, "body_below")
            elif isinstance(node, Continuation):
                # Toward the aligned spelling, which is the formatter's own
                # output — so a find that survives this was never about the
                # author having written the staircase.
                if node.staircase:
                    yield off(node, "staircase")
            elif isinstance(node, Let):
                for b in node.binds:
                    if b.val_below:
                        yield off(b, "val_below")


def variants(m):
    """All one-step reductions of module m (each a fresh deepcopy)."""
    # 1. drop a top-level decl
    if len(m.decls) > 1:
        for i in range(len(m.decls)):
            c = copy.deepcopy(m)
            del c.decls[i]
            # An explicit header export list names the declared decls; once one
            # is gone, fall back to `(..)` so the shrunk module never exposes a
            # removed name (harmless — it parses — but confusing in a repro).
            # The item-comment fields index INTO that list, so they have to go
            # with it or they dangle past the end of a list that no longer
            # exists; `(..)` has no items to hang a comment on either way.
            c.exposing = "(..)"
            c.exposing_broken = False
            c.exposing_item_lead = None
            c.exposing_item_trailing = None
            yield c
    # 2. drop a list item
    base = copy.deepcopy(m)
    conts = list(list_containers(base))
    for idx in range(len(conts)):
        owner, attr, minlen = conts[idx]
        lst = getattr(owner, attr)
        if len(lst) > minlen:
            for j in range(len(lst)):
                c = copy.deepcopy(base)
                oc, ac, _ = list(list_containers(c))[idx]
                getattr(oc, ac).pop(j)
                yield c
    # 3. replace an expr subtree with a trivial atom
    slots = list(expr_slots(m))
    for k in range(len(slots)):
        node, _ = slots[k]
        if isinstance(node, TRIVIAL):
            continue
        c = copy.deepcopy(m)
        cslots = list(expr_slots(c))
        cslots[k][1](Int(0))
        yield c
    # 4. drop a comment
    clearers = list(comment_clearers(m))
    for k in range(len(clearers)):
        c = copy.deepcopy(m)
        list(comment_clearers(c))[k]()
        yield c
    # 5. unbreak an author-broken pattern. Worth its own step rather than being
    # left to the item-drop: a find that survives every other reduction but not
    # this one is a find ABOUT the break, and one that survives this too was
    # never about it — which is the first question to ask of a repro from a
    # newly-added axis.
    brks = list(broken_patterns(m))
    for k in range(len(brks)):
        c = copy.deepcopy(m)
        list(broken_patterns(c))[k].broken = False
        yield c
    # 6. reset one baked block-layout choice (see `layout_resetters`).
    lays = list(layout_resetters(m))
    for k in range(len(lays)):
        c = copy.deepcopy(m)
        list(layout_resetters(c))[k]()
        yield c


# Shrinking is per-failure and unbounded, which is right for a hand-run sweep
# but wrong for an unattended one: a sweep over a broken build can spend all of
# its time minimizing hundreds of hits of the same bug. `--max-shrinks` caps how
# many failures in a run get minimized; the rest are reported unshrunk and
# counted, so the cap is never silent.
_SHRINK_CAP = None          # None = unlimited
_SHRINKS_TAKEN = 0
_SHRINKS_SKIPPED = 0
_SHRINK_LOCK = threading.Lock()


def take_shrink_slot():
    """True if this failure may be minimized. Workers are threads, so the
    counter is shared and needs the lock."""
    global _SHRINKS_TAKEN, _SHRINKS_SKIPPED
    with _SHRINK_LOCK:
        if _SHRINK_CAP is not None and _SHRINKS_TAKEN >= _SHRINK_CAP:
            _SHRINKS_SKIPPED += 1
            return False
        _SHRINKS_TAKEN += 1
        return True


def shrink(m, target_bucket, tmpdir, budget=4000):
    cur = m
    steps = 0
    improved = True
    while improved and steps < budget:
        improved = False
        for v in variants(cur):
            steps += 1
            if steps >= budget:
                break
            try:
                src = emit_module(v)
            except Exception:
                continue
            bucket, _ = check(src, tmpdir, v)
            if bucket == target_bucket:
                cur = v
                improved = True
                break
    return cur


# ───────────────────────────── artifacts ──────────────────────────────────

def app_build_id():
    try:
        with open(APP, "rb") as f:
            return hashlib.sha1(f.read()).hexdigest()[:12]
    except OSError:
        return "unknown"


def next_run_dir(out_root):
    os.makedirs(out_root, exist_ok=True)
    n = 0
    while os.path.exists(os.path.join(out_root, "run-%06d" % n)):
        n += 1
    d = os.path.join(out_root, "run-%06d" % n)
    os.makedirs(d)
    return d


def write_report(fdir, seed, bucket, detail, src_full, src_min, tmpdir,
                 max_depth=None, comment_rate=None):
    os.makedirs(fdir, exist_ok=True)
    with open(os.path.join(fdir, "input.gren"), "w") as f:
        f.write(src_full)
    with open(os.path.join(fdir, "input.min.gren"), "w") as f:
        f.write(src_min)
    # The repro must carry the sweep's OWN parameters. `--seed` alone re-runs at
    # the defaults, which generates a different module and usually replays as
    # `ok` — a report that cannot reproduce its own find is worse than no repro.
    repro = "./gen-random.py --seed %d" % seed
    if max_depth is not None:
        repro += " --max-depth %d" % max_depth
    if comment_rate is not None:
        repro += (" --no-comments" if comment_rate <= 0
                  else " --comment-rate %g" % comment_rate)
    shrunk = not detail.get("unshrunk", False)
    lines = [
        "class:   %s" % bucket,
        "seed:    %d" % seed,
        "reproduce: %s" % repro,
        "message: %s" % detail.get("msg", ""),
        "minimized: %s" % ("yes" if shrunk else
                           "NO (run shrink budget exhausted; "
                           "input.min.gren is the full module)"),
        "",
    ]
    # Machine-readable twin of the header, so a runner never parses report.txt.
    with open(os.path.join(fdir, "meta.json"), "w") as f:
        json.dump({"seed": seed, "bucket": bucket, "shrunk": shrunk,
                   "msg": detail.get("msg", ""), "repro": repro,
                   "max_depth": max_depth, "comment_rate": comment_rate,
                   "app_build": app_build_id()}, f, indent=2)
    # relevant diff per class
    if bucket == "layout-drift":
        ours = detail.get("ours", "").splitlines()
        theirs = detail.get("theirs", "").splitlines()
        lines.append("DIFF (--- baseline / +++ this build):")
        lines.extend(difflib.unified_diff(theirs, ours,
                                          fromfile="baseline", tofile="this build",
                                          lineterm="", n=3))
        lines.append("")
    if bucket == "comment-loss":
        lines.append("MISSING (in input, absent from output):")
        for t, v, n in detail.get("missing", []):
            lines.append("  %dx %s: %r" % (n, t, v))
        lines.append("EXTRA (in output, absent from input):")
        for t, v, n in detail.get("extra", []):
            lines.append("  %dx %s: %r" % (n, t, v))
        fmt = check_and_format(src_min, tmpdir)
        if fmt is not None:
            with open(os.path.join(fdir, "formatted.gren"), "w") as f:
                f.write(fmt)
    elif bucket == "sort-order":
        # The artifact is the PAIR: same module, two author orders, two
        # outputs. Both inputs and the diff go in, so the reader never has to
        # re-derive the permutation.
        perm_src = detail.get("permuted", "")
        with open(os.path.join(fdir, "permuted.gren"), "w") as f:
            f.write(perm_src)
        lines.append("input.gren and permuted.gren are the same module written")
        lines.append("in two author orders; the sort should erase the difference.")
        lines.append("")
        a, b = detail.get("formatted"), detail.get("perm_formatted")
        if a is not None and b is not None:
            with open(os.path.join(fdir, "formatted.gren"), "w") as f:
                f.write(a)
            with open(os.path.join(fdir, "permuted.formatted.gren"), "w") as f:
                f.write(b)
            lines.append("format(input) vs format(permuted):")
            lines += list(difflib.unified_diff(
                a.splitlines(), b.splitlines(),
                "format(input)", "format(permuted)", lineterm=""))
        else:
            lines.append("stderr:")
            lines.append(detail.get("stderr", ""))
    elif bucket == "non-idempotent":
        f1 = format_once(src_min, tmpdir)
        if f1 is not None:
            with open(os.path.join(fdir, "formatted.gren"), "w") as f:
                f.write(f1)
            f2 = format_once(f1, tmpdir)
            if f2 is not None:
                with open(os.path.join(fdir, "formatted2.gren"), "w") as f:
                    f.write(f2)
                diff = difflib.unified_diff(f1.splitlines(), f2.splitlines(),
                                            "format1", "format2", lineterm="")
                lines.append("format1 vs format2:")
                lines += list(diff)
    elif bucket == "predicate-lie":
        # The finding names its own work-list: which predicate, on which box
        # kind, at which node. The formatted output goes in too — a predicate
        # lie is about the box the renderer built, so the reader wants to see it.
        lines.append("A layout predicate claimed a node breaks; the node's own")
        lines.append("box rendered on one line. Root findings only (a recursive")
        lines.append("predicate propagates one wrong leaf to every ancestor).")
        lines.append("")
        for f in detail.get("findings", []):
            lines.append("  %s on %s%s" % (
                f.get("predicate"), f.get("boxKind"),
                ("  " + json.dumps({k: v for k, v in f.items()
                                    if k not in ("predicate", "boxKind",
                                                 "propagated")}))
                if len(f) > 3 else ""))
        if detail.get("propagated"):
            lines.append("")
            lines.append("(+%d propagated finding(s) not listed)"
                         % detail["propagated"])
        fmt = detail.get("formatted")
        if fmt is not None:
            with open(os.path.join(fdir, "formatted.gren"), "w") as f:
                f.write(fmt)
    elif bucket in ("stranded-operator", "spontaneous-break"):
        # Both are read off the formatted output alone, so that output IS the
        # artifact; `msg` already names the row or the declaration.
        fmt = detail.get("formatted")
        if fmt is not None:
            with open(os.path.join(fdir, "formatted.gren"), "w") as f:
                f.write(fmt)
        lines.append("The finding is in formatted.gren -- see `message` above.")
    elif bucket == "break-ignored":
        # The artifact is the PAIR, as with `sort-order`: the module as written
        # and the same module with one author break taken out. They format to
        # the same bytes, which is the finding.
        flat = detail.get("unbroken")
        if flat is not None:
            with open(os.path.join(fdir, "unbroken.gren"), "w") as f:
                f.write(flat)
        fmt = detail.get("formatted")
        if fmt is not None:
            with open(os.path.join(fdir, "formatted.gren"), "w") as f:
                f.write(fmt)
        lines.append("input.gren breaks a %s the author wrote; unbroken.gren is"
                     % detail.get("kind", "node"))
        lines.append("the same module without that break. Both format to")
        lines.append("formatted.gren, byte for byte -- so the break was ignored.")
    elif bucket.startswith("rui-"):
        # Every one of these is about the SECOND transform, so the artifact a
        # reader needs first is its output -- the input formats cleanly on the
        # ordinary path by the time this oracle runs.
        removed = detail.get("removed")
        if removed is not None:
            with open(os.path.join(fdir, "rui.gren"), "w") as f:
                f.write(removed)
        removed2 = detail.get("removed2")
        if removed2 is not None:
            with open(os.path.join(fdir, "rui2.gren"), "w") as f:
                f.write(removed2)
            lines.append("removal pass 1 vs pass 2:")
            lines += list(difflib.unified_diff(
                removed.splitlines(), removed2.splitlines(),
                "rui1", "rui2", lineterm=""))
        else:
            lines.append("stderr:")
            lines.append(detail.get("stderr", detail.get("msg", "")))
    else:
        lines.append("stderr:")
        lines.append(detail.get("stderr", detail.get("msg", "")))
    with open(os.path.join(fdir, "report.txt"), "w") as f:
        f.write("\n".join(lines) + "\n")


def format_once(src, tmpdir):
    p = os.path.join(tmpdir, "fmt_in.gren")
    with open(p, "w") as f:
        f.write(src)
    try:
        r = run_app(["--show-first", p])
    except subprocess.TimeoutExpired:
        return None
    return r.stdout if r.returncode == 0 else None


def check_and_format(src, tmpdir):
    p = os.path.join(tmpdir, "cf.gren")
    with open(p, "w") as f:
        f.write(src)
    try:
        r = run_app(["--show", p])
    except subprocess.TimeoutExpired:
        return None
    return r.stdout if r.returncode == 0 else None


# ───────────────────────────── worker ─────────────────────────────────────

def process_seed(args_tuple):
    seed, max_depth, comment_rate = args_tuple
    with tempfile.TemporaryDirectory() as tmp:
        try:
            m = generate(seed, max_depth, comment_rate)
            src = emit_module(m)
        except Exception as e:
            return seed, "gen-error", {"msg": repr(e)}, None, None
        bucket, detail = check(src, tmp, m)
        if bucket == "ok":
            return seed, "ok", detail, None, None
        if bucket == "quarantine":
            return seed, "quarantine", detail, src, None
        # a real find — shrink it, unless the run's shrink budget is used up
        if take_shrink_slot():
            try:
                minm = shrink(m, bucket, tmp)
                minsrc = emit_module(minm)
            except Exception:
                minm, minsrc = None, src
        else:
            minm, minsrc = None, src
            detail = dict(detail, unshrunk=True)
        if (bucket in ("sort-order", "stranded-operator", "spontaneous-break",
                       "break-ignored")
                or bucket.startswith("rui-")) and minm is not None:
            # The report's artifacts have to describe the SHRUNK module, not
            # the one the find came in on — `detail` here still holds the
            # unminimized pair (`sort-order`'s permuted twin, a `rui-` bucket's
            # transform output, a layout oracle's `formatted.gren` and the row
            # number that indexes into it). A stale `rui.gren` is especially
            # misleading: it is a whole different module from
            # `input.min.gren`, and reads like one.
            b2, d2 = check(minsrc, tmp, minm)
            if b2 == bucket:
                detail = d2
        return seed, bucket, detail, src, minsrc


def recheck_seed(args_tuple):
    """`process_seed` without the shrink or the artifacts — just the verdict."""
    seed, max_depth, comment_rate = args_tuple
    with tempfile.TemporaryDirectory() as tmp:
        try:
            m = generate(seed, max_depth, comment_rate)
            src = emit_module(m)
        except Exception as e:
            return seed, "gen-error", {"msg": repr(e)}, None, None
        bucket, detail = check(src, tmp, m)
        return seed, bucket, detail, None, None


# ───────────────────────────── promote ────────────────────────────────────

def promote(out_root, seed, name, suite_dir):
    # find the failure dir for this seed in the latest run(s)
    for run in sorted(os.listdir(out_root), reverse=True):
        fdir = os.path.join(out_root, run, "failures", str(seed))
        minf = os.path.join(fdir, "input.min.gren")
        if os.path.exists(minf):
            dest = os.path.join(TESTFILES, suite_dir)
            os.makedirs(dest, exist_ok=True)
            dirty = os.path.join(dest, name + ".dirty.geng")
            shutil.copy(minf, dirty)
            r = subprocess.run([NODE, APP, "--show", dirty],
                               capture_output=True, text=True)
            if r.returncode != 0:
                print("WARNING: --show still fails on the promoted case:")
                print(r.stdout + r.stderr)
            formatted = os.path.join(dest, name + ".formatted.geng")
            with open(formatted, "w") as f:
                f.write(r.stdout)
            print("Wrote:")
            print("  " + dirty)
            print("  " + formatted + ("  (from a STILL-FAILING case — review!)"
                                       if r.returncode != 0 else ""))
            print("\nAdd to tests/src/Test/Formatter/Format.gren:")
            print('    , assertPrettyIn fsPerm "%s" "<description>" "%s"'
                  % (suite_dir, name))
            return 0
    print("no failure dir found for seed %d under %s" % (seed, out_root))
    return 1


# ───────────────────────────── main ───────────────────────────────────────

def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-n", "--count", type=int, default=1000)
    ap.add_argument("-j", "--jobs", type=int, default=4)
    ap.add_argument("--seed", type=int, default=None,
                    help="replay a single master seed (verbose, no artifacts)")
    ap.add_argument("--base-seed", type=int, default=1,
                    help="first seed of the sweep (seeds are base..base+n)")
    ap.add_argument("--max-depth", type=int, default=5)
    ap.add_argument("--comment-rate", type=float, default=0.25)
    ap.add_argument("--no-comments", action="store_true")
    ap.add_argument("--keep-all", action="store_true")
    ap.add_argument("--out", default=OUT_DEFAULT)
    ap.add_argument("--max-shrinks", type=int, default=None, metavar="N",
                    help="minimize at most N failures this run; the rest are "
                         "reported unshrunk and counted (for unattended sweeps, "
                         "where one bug can otherwise eat the whole run)")
    ap.add_argument("--seeds", metavar="LIST",
                    help="re-check exactly these seeds (comma-separated); no "
                         "shrinking, no artifacts. For re-testing known "
                         "failures against a new build.")
    ap.add_argument("--json", action="store_true",
                    help="with --seeds: one JSON verdict per line on stdout")
    ap.add_argument("--diff-against", metavar="APP", default=None,
                    help="also format every module with this second gren-format "
                         "binary and report byte differences (oracle 10). Turns "
                         "the sweep into a regression oracle for a refactor; see "
                         "the module docstring.")
    ap.add_argument("--promote", type=int, metavar="SEED")
    ap.add_argument("--name", help="fixture name for --promote")
    ap.add_argument("--dir", help="suite directory under testfiles/ for --promote "
                                  "(e.g. BracketComments) — the fixture is added to "
                                  "whichever suite you plan to add its assertPrettyIn "
                                  "line to")
    args = ap.parse_args()

    global _SHRINK_CAP, _REF_APP
    _SHRINK_CAP = args.max_shrinks
    if args.diff_against:
        _REF_APP = os.path.abspath(args.diff_against)
        if not os.path.exists(_REF_APP):
            print("--diff-against: no such binary: %s" % _REF_APP, file=sys.stderr)
            return 2
        if os.path.abspath(APP) == _REF_APP:
            print("--diff-against: that is the binary under test; a run comparing "
                  "one binary with itself passes vacuously.", file=sys.stderr)
            return 2
    crate = 0.0 if args.no_comments else args.comment_rate

    if args.promote is not None:
        if not args.name:
            print("--promote requires --name", file=sys.stderr)
            return 2
        if not args.dir:
            print("--promote requires --dir (which suite directory under testfiles/ "
                  "the fixture belongs to)", file=sys.stderr)
            return 2
        return promote(args.out, args.promote, args.name, args.dir)

    if not os.path.exists(APP):
        print("app not found: %s\n(cd ../../gren-format && ./build.sh)" % APP,
              file=sys.stderr)
        return 2

    # Re-check an explicit seed list: verdict only, no shrinking, no artifacts.
    # Exit 1 if any seed still fails, so a caller can gate on it.
    if args.seeds:
        try:
            seed_list = [int(s) for s in args.seeds.replace(",", " ").split()]
        except ValueError:
            print("--seeds takes a comma-separated list of integers",
                  file=sys.stderr)
            return 2
        bad = 0
        jobs = [(s, args.max_depth, crate) for s in seed_list]
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as ex:
            for seed, bucket, detail, _src, _min in ex.map(recheck_seed, jobs):
                if bucket != "ok":
                    bad += 1
                if args.json:
                    print(json.dumps({"seed": seed, "bucket": bucket,
                                      "msg": detail.get("msg", "")}),
                          flush=True)
                else:
                    print("%d %s %s" % (seed, bucket, detail.get("msg", "")))
        return 1 if bad else 0

    # Single-seed replay: print the source and the verdict, write nothing.
    if args.seed is not None:
        with tempfile.TemporaryDirectory() as tmp:
            m = generate(args.seed, args.max_depth, crate)
            src = emit_module(m)
            print(src)
            print("=" * 60)
            bucket, detail = check(src, tmp, m)
            print("seed %d -> %s: %s" % (args.seed, bucket, detail.get("msg", "")))
            if bucket == "sort-order" and detail.get("permuted"):
                print("=" * 60)
                print("PERMUTED (same module, different author order):")
                print(detail["permuted"])
            if bucket not in ("ok", "quarantine"):
                minm = shrink(m, bucket, tmp)
                print("=" * 60)
                print("SHRUNK:")
                print(emit_module(minm))
        return 0

    seeds = list(range(args.base_seed, args.base_seed + args.count))
    jobs = [(s, args.max_depth, crate) for s in seeds]

    print("generating %d modules (seeds %d..%d, -j %d, max-depth %d, "
          "comment-rate %.2f) ..."
          % (len(seeds), seeds[0], seeds[-1], args.jobs, args.max_depth, crate))

    run_dir = next_run_dir(args.out)
    buckets = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as ex:
        for seed, bucket, detail, src, minsrc in ex.map(process_seed, jobs):
            buckets.setdefault(bucket, []).append(seed)
            if bucket == "ok" and not args.keep_all:
                continue
            if bucket == "quarantine":
                qd = os.path.join(run_dir, "quarantine")
                os.makedirs(qd, exist_ok=True)
                with open(os.path.join(qd, "%d.gren" % seed), "w") as f:
                    f.write(src or "")
                with open(os.path.join(qd, "%d.stderr" % seed), "w") as f:
                    f.write(detail.get("msg", ""))
                continue
            if bucket in ("ok", "gen-error"):
                continue
            fdir = os.path.join(run_dir, "failures", str(seed))
            with tempfile.TemporaryDirectory() as tmp:
                write_report(fdir, seed, bucket, detail, src,
                             minsrc or src, tmp,
                             max_depth=args.max_depth, comment_rate=crate)

    # summary
    order = ["crash", "ast-mismatch", "non-idempotent", "comment-loss",
             "sort-order", "predicate-lie", "rui-crash", "rui-ast-mismatch",
             "rui-non-idempotent", "rui-not-fixpoint", "rui-comment-order",
             "stranded-operator", "spontaneous-break", "break-ignored",
             "layout-drift", "timeout", "gen-error", "quarantine", "ref-error"]
    counts = {b: len(v) for b, v in buckets.items()}
    ok = counts.get("ok", 0)
    finds = sum(counts.get(b, 0) for b in
                ("crash", "ast-mismatch", "non-idempotent", "comment-loss",
                 "sort-order", "predicate-lie", "rui-crash",
                 "rui-ast-mismatch", "rui-non-idempotent", "rui-not-fixpoint",
                 "rui-comment-order", "stranded-operator",
                 "spontaneous-break", "break-ignored", "layout-drift",
                 "timeout"))
    summary_lines = ["%d/%d clean" % (ok, len(seeds)),
                     "app build: %s" % app_build_id(), ""]
    for b in order:
        if counts.get(b):
            summary_lines.append("%-18s %d   seeds: %s" %
                                 (b, counts[b],
                                  " ".join(map(str, sorted(buckets[b])[:40]))))
    if _SHRINKS_SKIPPED:
        summary_lines.append("")
        summary_lines.append(
            "NOTE: %d failure(s) left unshrunk — --max-shrinks %d was reached; "
            "their input.min.gren is the full module."
            % (_SHRINKS_SKIPPED, _SHRINK_CAP))
    summary = "\n".join(summary_lines) + "\n"
    with open(os.path.join(run_dir, "SUMMARY.txt"), "w") as f:
        f.write(summary)
    with open(os.path.join(run_dir, "run.json"), "w") as f:
        json.dump({"base_seed": args.base_seed, "count": args.count,
                   "max_depth": args.max_depth, "comment_rate": crate,
                   "app_build": app_build_id(), "counts": counts,
                   "max_shrinks": _SHRINK_CAP,
                   "unshrunk": _SHRINKS_SKIPPED}, f, indent=2)
    latest = os.path.join(args.out, "latest")
    try:
        if os.path.islink(latest) or os.path.exists(latest):
            os.remove(latest)
        os.symlink(os.path.basename(run_dir), latest)
    except OSError:
        pass

    print("\n" + summary)
    print("artifacts: %s" % run_dir)
    if counts.get("quarantine"):
        print("NOTE: %d quarantined (parse failures = generator bugs, not finds)"
              % counts["quarantine"])
    return 1 if finds else 0


if __name__ == "__main__":
    sys.exit(main())
