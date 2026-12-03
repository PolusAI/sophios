# Sophios Kernel Specification (`lang_version: 0.2.0`)

## Motivation: Why a Formal Kernel, Why PFPL, and Why Now?

Sophios began as a concise YAML authoring layer (`0.0.1`) compiled directly to CWL. That shortcut let us move fast
while CWL was our only backend, because the compiler could treat CWL itself as the middle end and pass CWL concepts
straight through.

Once Nextflow became a peer first-class target—and looking ahead to WDL, Flyte 2, and native Python tasks—that
architecture hit a wall. Mutating a CWL-shaped middle end in place forces duplicate type systems, passthrough shims for
engine-specific quirks, and fragile translation layers that emulate one workflow engine inside another. Every new
feature compounds complexity across the entire compiler rather than staying localized to one backend.

### Why go to the "extreme" of a formal PFPL specification?

Writing formal Abstract Binding Trees, typing rules, and big-step operational semantics for a scientific workflow
compiler can look heavy-handed at first glance. We borrow this discipline directly from Robert Harper's
[*Practical Foundations for Programming Languages* (PFPL, 2nd ed., Cambridge University Press)](https://www.cs.cmu.edu/~rwh/pfpl/)
and Guy Steele's [*Growing a Language*](https://doi.org/10.1023/A:1010085415024) for three concrete engineering reasons:

1. **Delete accidental complexity before writing code.** Workflow compilers accumulate most of their bugs in three
   places: stringly-typed graph wiring (`step/port` paths and global edge bags), ad-hoc subtyping over untagged unions
   (where runtime values like `[]`, `{}`, or JSON strings collide ambiguously), and implicit target-specific coercions.
   PFPL gives us a tiny, battle-tested core—lexically bound Abstract Binding Trees, labeled products (`Record`), labeled
   sums (`Sum`), explicit dynamic boundaries (`Dyn` / `box` / `unbox`), and strict type equality (`τ₁ == τ₂`)—where
   cycles are unrepresentable, canonical forms hold by construction, and front-door conveniences elaborate into an
   explicitly checked core.
2. **Make every backend a small, independent door.** Instead of defining Nextflow's behavior by replicating `cwltool`'s
   quirks (or vice versa), the Kernel defines one pure, executable reference semantics (`dynamics.py`). Each backend
   proves soundness strictly one-way against that sovereign oracle and erases Kernel constructs directly to idiomatic
   target code—with zero `sophios:` runtime wrappers.
3. **Keep the codebase small enough for one human to audit.** A rigorous core lets us retire the legacy CWL-coupled
   middle end (`ir/`, `lang/`, `cwl/`, `nextflow/`) cleanly while making each new workflow engine a self-contained door
   (`doors/<lang>/`) that touches zero core code.

### Why now?

`v0.7.0` shipped only `0.0.1` workflows (zero `.wic` tool definitions), and our `0.2.0` surface is intentionally
unfrozen before `1.0`. Once external users, large corpora, and Python `@task` workflows depend on `0.2.0`, fixing
foundational binding, type, or wire-semantics mistakes turns into permanent compatibility debt. Doing one clean
architectural reset now—while keeping existing `0.0.1` workflows running untouched behind a quarantined legacy door—is
the last low-cost window to get the foundation right.

> **Supersession:** This specification supersedes `design_docs/sophios_nextflow_backend.md` (which governed the legacy
> CWL-passthrough Nextflow backend removed in Phase 4) and `docs/dev/language_spec.md` (which described unshipped
> `0.1.0` on a CWL substrate). Unshipped `lang_version: 0.1.0` is dropped outright (`0.0.1 → 0.2.0`); in Phase 4,
> `docs/dev/language_spec.md` is retired in favor of this spec, `docs/wic-reference.md` (including §2.4 tool documents)
> is rewritten for `0.2.0`, and the few unshipped `0.1.0` files in `docs/cookbook/` and
> `tests/core/data/compiler/tools/` migrate to `0.2.0`.

---

## 1. Architecture & The 4-Gate Steele Rubric

Authoring surfaces (`surface/`), quarantined legacy `0.0.1` (`doors/legacy/`), and external languages (`doors/cwl/`,
`doors/nextflow/`, future WDL / Flyte 2) are all independent **doors** around one 4-file pure-stdlib Kernel (`kernel/`)
and a standalone pure-stdlib `diagnostics.py` leaf, coordinated by a thin straight-line compiler driver (`driver/`).
Adding a new language door requires **zero edits to `kernel/` or `surface/`**.

```text
  STAGE 1: LOAD (Parse & Resolve — E101–E104)  ──►  STAGE 2a: ELABORATE (E203–E208)
  ┌───────────────────────────┐  ┌──────────────────┐  ┌──────────────────────────┐
  │ src/sophios/surface/      │  │ doors/legacy/    │  │ Foreign Importers        │
  │ • syntax.py (+ ToolRes.)  │◄─┤ (quarantined     │  │ • doors/cwl/importer     │
  │ • schema · wic · elaborate│  │  0.0.1 only)     │  │ • doors/nextflow/importer│
  │ • python_api.py           │  └────────┬─────────┘  └────────────┬─────────────┘
  └─────────────┬─────────────┘           │                         │
                └─────────────────────────┼────────────┬────────────┘
                                          ▼            │ (sophios.std: 0.2.0 .wic tools)
  ╔════════════════════════════════════════════════════════════════════════════════════════╗
  ║  SOPHIOS KERNEL (src/sophios/kernel/ — 4 PURE-STDLIB PFPL FILES: abt/types/statics/dyn)║
  ║  Zero YAML, zero I/O, zero filenames, zero diagnostics prose, zero doors or runners    ║
  ║                                                                                        ║
  ║  ABT (lexical binders) ─► STAGE 2b: Statics (τ₁==τ₂ -> StaticError) ─► Pure dynamics   ║
  ╚════════════════════════════════════════════╤═══════════════════════════════════════════╝
                                               │  STAGE 3: LOWER  [driver/targets.py] (E3xx)
                     ┌─────────────────────────┼─────────────────────────┐
                     ▼                         ▼                         ▼
  ┌─────────────────────────┐  ┌─────────────────────────┐  ┌──────────────────────┐
  │ doors/cwl/backdoor      │  │ doors/nextflow/backdoor │  │ doors/<future>/      │
  │ • native CWL v1.2       │  │ • idiomatic DSL2        │  │ • importer.py        │
  │ • Opaque("cwl") verbatim│  │ • single-file compute   │  │ • backdoor.py        │
  │ • other Opaque -> E301  │  │ • other Opaque -> E301  │  │ (doors/protocols.py) │
  └────────────┬────────────┘  └────────────┬────────────┘  └──────────────────────┘
               └──────────────┬─────────────┘
                              ▼  (runtime/ coordinates driver/ + runners/ — doors/ & runners/ are peers)
  ┌────────────────────────────────────────────────────────────────────────────────────────┐
  │  EXECUTION  (runtime/ + runners/{protocols,cwltool,toil,nextflow}.py + sites + compute)│
  │  Stage 4 Preflight (RunPolicy, E4xx) · Stage 5 Run (Local/SSH/Slurm/Compute, E5xx)     │
  └────────────────────────────────────────────────────────────────────────────────────────┘
  [Top-level pure-stdlib leaf: src/sophios/diagnostics.py (E1xx–E5xx) — never imported by kernel/]
```

### The 4-Gate Steele Rubric

Following Guy Steele's [*Growing a Language*](https://doi.org/10.1023/A:1010085415024), a construct earns a place in
`kernel/` if and only if it passes **all four** gates; everything else lives in `diagnostics.py`, `surface/`, `doors/`,
`runners/`, `std/`, or `Opaque`:

| Gate | Question | YES → `kernel/` | NO → Diagnostics / Surface / Door / `std/` / `Opaque` |
|---|---|---|---|
| **1. Graph necessity** | Must binding, typing, or scheduling see it? | `Type`, `call`, `case`, `guard`, `choose`, `tolerate`, `after`, `map`, `group_by`, `join`, `Needs` | `diagnostics.py` (`E1xx`–`E5xx`, `fix`), `doors/protocols.py`, `runners/protocols.py`, `locate`, `list_files`, YAML syntax |
| **2. Cross-family orthogonality** | Do ≥2 dataflow families share the *semantic concept*? | `File`/`Dir`, `List`, `Map`, `Record`, `Sum`, `Exec`/`Script`, `map`, `group_by`, `join` (Nextflow / Flyte / Snakemake) | Nextflow `Bag`, CWL `int`/`long` & `float`/`double` widths, `CommandLineBinding` matrix, `cwl_subinterpreter` |
| **3. Irreducibility** | Impossible to compose cleanly without losing a native target lowering (e.g. CWL `flat_crossproduct`, Nextflow `.branch`/`.combine()`) or asymptotic complexity (`O(N)` keyed `join`)? | `map`, `case`, `guard`, `choose`, `tolerate`, `after`, `zip`, `product`, `flatten`, `group_by`, `join` | `concat` (`flatten(list([...]))`), `coalesce` (`case`), `drop_nulls` (`flatten(map(case(...)))`), `list_files` (`std/` tool), CWL `scatterMethod`, `linkMerge` |
| **4. Target-independent meaning** | One exact semantics in §4 without naming another runner? | Pure terminating predicates, strict `Int`/`Float`/`Bool`, canonical `Sum`, order-preserving `map`, `tolerate`, code-point glob order | JS `$(...)` coercion, `cwltool` float stringification, locale-dependent glob sorting, arbitrary Groovy closures |

---

## 2. Formal Abstract Syntax (ABT)

Following PFPL Ch. 1, the Kernel uses **Abstract Binding Trees (ABTs)** with native lexical binding (`let`-telescopes
and explicit binders in `case`, `map`, and reserved `loop`). Every value reference is an α-equivalent `Var`; filenames,
YAML syntax, `step/port` paths, and global `!&`/`!*` bags do not exist inside `kernel/`.

### 2.1 Sorts & Core Types (`τ`)

Products are labeled `Record({fᵢ: τᵢ})` (`Unit := Record({})`; no separate `Tuple`). Sums are **labeled sums
`Sum({lᵢ: τᵢ})`** (PFPL Ch. 11), subsuming `Null`, `Opt`, `Enum`, and multi-type ports—eliminating untagged `Union`
ambiguity and guaranteeing exact Canonical Forms.

```text
Sorts:
  x, y, s  ∈ Var      (lexically bound identifiers; α-equivalent; binder notation `x. e`)
  id, f, l ∈ Name     (step IDs, record fields, port names, sum labels — NOT binders)
  τ        ∈ Type     |  v ∈ Val  |  p ∈ Pred  |  t ∈ Task  |  e ∈ Expr  |  b ∈ Binding  |  W ∈ Workflow

Types τ ::=
  | Bool | Int | Float | String              -- strict scalars (no silent coercion)
  | File(fmt?, enc?, companions)             -- fmt: slash prefix ("image/tiff/ome"); enc: "gzip"|"bgzip"|"zstd"|None;
                                             -- companions: frozenset[str] of plain suffixes (e.g. {".bai"})
  | Dir(fmt? | of: τ?)                       -- directory format OR homogeneous element type `of: τ`, never both
  | List(τ)                                  -- ordered homogeneous sequence
  | Map(τ)                                   -- string-keyed map
  | Record({f₁: τ₁, ..., fₙ: τₙ})            -- closed labeled product (distinct fields)
  | Sum({l₁: τ₁, ..., lₙ: τₙ})               -- closed labeled sum (n ≥ 1, distinct labels)
  | Any                                      -- PFPL Ch. 21 Dyn type (strict Any == Any; Opaque foreign ports only)

Surface shorthands (elaborated to Record / Sum by front doors):
  Unit              :=  Record({})
  Opt(τ)            :=  Sum({Null: Unit, Some: τ})
  Enum(C₁, ..., Cₙ) :=  Sum({C₁: Unit, ..., Cₙ: Unit})
  τ₁ | ... | τₙ     :=  Sum({l₁: τ₁, ..., lₙ: τₙ})
```

### 2.2 Canonical Values (`v`) & Predicates (`p`)

`Int` is exact mathematical `ℤ` (`n ∈ ℤ`; zero target bit-widths inside `kernel/`). `Float` is finite **IEEE-754
binary64** (the universal ISO floating-point standard shared across Python, CWL, Nextflow `double`, WDL, and Flyte).

```text
Val v ::=
  | true | false | n ∈ ℤ | r ∈ ℝ₆₄ (finite IEEE-754 binary64) | s ∈ Str
  | FileVal(loc: str, fmt?, enc?, companions: {suffix: FileVal})
  | DirVal(loc: str, fmt?)
  | [v₁, ..., vₙ]                            -- List
  | MapVal({k₁: v₁, ..., kₙ: vₙ})            -- Map
  | RecordVal({f₁: v₁, ..., fₙ: vₙ})         -- Record  (unit := RecordVal({}))
  | Inj(l, v)                                -- Sum value (exact tag `l` + payload `v` — Canonical Forms!)
  | DynVal(v)                                -- PFPL Ch. 21 Dyn value (Opaque foreign ports only)

Pred p ::=                                   -- pure, terminating (no loops, no I/O); ONLY in guard / choose / loop.until
  | lit(v) | var(x) | field(p, f) | index(p₁, p₂)
  | is_tag(p, l)                             -- exact Sum label test (covers is_null: is_tag(p, Null) & enum .Fast)
  | not(p) | and(p₁, p₂) | or(p₁, p₂)
  | cmp(op, p₁, p₂)                          -- op ∈ {==, !=, <, <=, >, >=}
  | arith(op, p₁, p₂)                        -- op ∈ {+, -, *, /, %}
  | math(fn, p₁, ...)                        -- fn ∈ {abs, floor, ceil, round, sqrt, min, max, pow}
```

### 2.3 Tasks (`t`) & Execution Needs (`Needs`)

Surface keys use plain English verbs and nouns (`container`, `cores`, `memory`, `disk`, `gpus`, `time`, `network`,
`env`—never `image`, which collides with imaging workflows, and never `_mb`/`_sec` suffixes). `container` is a
first-class field on `Exec`/`Script`/`Tool` (what executes the task), while `Needs` holds hardware and environment
requirements (`Bytes` and `Seconds` internally).

```text
Needs ::= { cores: Int?, memory: Bytes?, disk: Bytes?, gpus: Int?, time: Seconds?,
            network: Bool?, env: Map[str, Template] }

Word    ::= Lit(str) | Hole(PortRef) | Join([Lit | Hole, ...])
          | OptFlag(port: Name, words: [Word]) | Repeat(port: Name, words: [Word])
Stage   ::= StageInput(port: Name, as_name: Template, writable: Bool)
          | StageText(name: Template, content: Template)
Capture ::= Glob(Template) | Path(Template) | Stdout | Stderr | TextOf(Template | Stdout | Stderr)
ExecCmd ::= Command(program: Word, args: [Word], container: ContainerRef?)
          | Entrypoint(container: ContainerRef, args: [Word])
            -- empty-program container ENTRYPOINT invocation; container required by construction

Task t ::=
  | Exec(name, inputs: [(kᵢ, τᵢ, defᵢ?)], outputs: [(oⱼ, τⱼ, Captureⱼ)],
         cmd: ExecCmd, stdin: PortRef?, stdout: Template?, stderr: Template?,
         stage: [Stage], needs: Needs, labels: frozenset[Label])
         -- pure OS execve (NO shell; see §5.2 matrix)
  | Script(name, inputs, outputs, interp: [str], body: Template, container: ContainerRef?,
           stage: [Stage], needs: Needs, labels)
         -- default interp ["bash", "-euo", "pipefail"] (zero entrypoint flag; --entrypoint overrides -> Opaque("nextflow"))
  | Opaque(name, dialect: str, payload: Any, inputs, outputs: [(oⱼ, τⱼ)], container: ContainerRef?, needs, labels)
         -- payload NEVER inspected by kernel/; typed boundary so DAG still checks
  | Code(name, runtime: str, fn_ref: str, inputs, outputs: [(oⱼ, τⱼ)], container: ContainerRef?, needs, labels)
         -- [RESERVED 0.9.0: Python @task / Flyte 2 ONLY — no Flyte 1 compatibility]
```

### 2.4 Expressions (`e`), Pure `StepMeta`, & Workflows (`W`)

`StepMeta` (`{id, labels, origin}`) is **100% pure erasable metadata** with zero effect on Statics or Dynamics (`origin`
is an opaque `object | None` attached by front doors—e.g. a `SourceSpan` from `diagnostics.py`—so `kernel/` never
imports filenames or diagnostic types; `labels` are read by `sites/` and `runners/` for cluster routing). Per-step
`needs:`, `container:`, and `on_failure: tolerate` live directly on the tool or step—there is no separate `Policy` DSL
in `kernel/`. Both `tolerate` and `after` are first-class ABT expressions (`after` references bound `Var`s, preserving
α-equivalence).

```text
FailureCodes ::= frozenset[int]              -- non-empty set of explicit non-zero exit codes (NO "any")
StepMeta     ::= { id: Name, labels: frozenset[Label], origin: object? }

Expr e ::=
  -- Values, products, sums, & explicit boundary coercions (9)
  | var(x)
  | lit(v, of?: τ)                                        -- `of` gives value type for empty MapVal({})
  | record({f₁ = e₁, ..., fₙ = eₙ})
  | field(e, f)
  | list([e₁, ..., eₙ], of: τ)                            -- explicit element type τ (handles empty list([]))
  | inj(l: Name, e, as_type: Sum)                         -- labeled Sum introduction
  | widen(e, to_type: τ)                                  -- erasable File/Dir metadata refinement ONLY
  | box(e)                                                -- τ -> Any (PFPL Ch. 21 Dyn intro; total, erased on wire)
  | unbox(e, to_type: τ)                                  -- Any -> τ (PFPL Ch. 21 Dyn elim; checked in dynamics)

  -- Invocation & control (6)
  | call(target: Task | Workflow, args: {k₁ = e₁, ..., kₘ = eₘ})
  | case(scrutinee: e, arms: {l₁: (x₁. e₁), ..., lₙ: (xₙ. eₙ)})  -- exhaustive labeled Sum elimination
  | guard(p, e)                                           -- if p then Inj(Some, e) else Inj(Null, unit) (: Opt(τ))
  | choose([(p₁, e₁), ..., (pₖ, eₖ)], default: e_d)       -- ordered predicate branch (all arms share exact type τ)
  | tolerate(codes: FailureCodes, e)                      -- catches TaskFailed(exit ∈ codes) => Inj(Null, unit)
  | after(deps: [Var, ...], e)                            -- lexically bound order-only edge

  -- Collection topology (6)
  | map(x. e_body, over: e_list)                          -- order-preserving parallel map
  | zip(e₁, ..., eₖ)                                      -- List(τ₁) × ... × List(τₖ) -> List(Record{_0: τ₁, ...})
  | product(e₁, ..., eₖ)                                  -- lexicographic Cartesian product
  | flatten(e)                                            -- List(List(τ)) -> List(τ)
  | group_by(e, key: f)                                   -- List(Record) -> List(Record{key: τ_k, items: List(Record)})
  | join(e₁, e₂, on: (f₁, f₂))                            -- inner join -> List(Record{key: τ_k, left: R₁, right: R₂})

  -- [RESERVED 0.9.0] Bounded local dynamism (1)
  | loop(init: e₀, max: Int, until: (s. p), body: (s. e_step))

Binding  b ::= let x = [StepMeta] e                       -- binds x in all later bindings & return
Workflow W ::= workflow name (x₁: τ₁ [= d₁], ..., xₘ: τₘ [= dₘ]) { b₁; ...; bₙ; return {oⱼ = eⱼ} }
```

### 2.5 Key Desugarings

| Construct | Kernel ABT representation |
|---|---|
| `concat(a, b)` / CWL `linkMerge: flattened` | `flatten(list([a, b], of: List(τ)))` |
| `coalesce(a, b)` / CWL `first_non_null` | `case(a, { Some(x) => var(x), Null(_) => b })` |
| `drop_nulls: true` / CWL `pickValue: all_non_null` | `flatten(map(x. case(x, { Some(v) => list([v], of: τ), Null(_) => list([], of: τ) }), over: xs))` |
| CWL `scatter: [a, b]`, `dotproduct` / `flat_crossproduct` | `map(p. call(T, {a: field(p, _0), b: field(p, _1)}), over: zip/product(a, b))` |
| CWL `scatter: [a, b]`, `nested_crossproduct` | `map(x. map(y. call(T, {a: x, b: y}), over: b), over: a)` |
| Per-item tolerance | `map(x. tolerate(codes, call(T, x)), over: xs)` (`List(Opt(τ))`) |
| Step with both `when:` and `on_failure: tolerate` | `case(guard(p, record({})), { Some(_) => tolerate(codes, call(T, args)), Null(_) => inj(Null, record({})) })` (`Opt(τ)`, never `Opt(Opt(τ))`) |
| Nextflow `.groupTuple()` / `.combine(by: 0)` | `group_by(ch, key: k)` / `join(ch1, ch2, on: (k1, k2))` |

---

## 3. Formal Statics & Surface Coercion Elaboration

### 3.1 Core Kernel Statics (`kernel/statics.py`) — Strict Type Equality (`τ₁ == τ₂`)

The Core Kernel has **no general subtyping** and **no untagged unions**. Every typing rule checks strict structural
equality `τ₁ == τ₂` (`Any` is an ordinary opaque type with `Any == Any`). The sole compatibility relation is pure
`File`/`Dir` metadata refinement `refines(τ₁, τ₂)`, used exclusively by `T-Widen`:

```text
refines(File(fmt₁, enc₁, comp₁), File(fmt₂, enc₂, comp₂))
  iff subformat(fmt₁, fmt₂) ∧ (enc₂ = None ∨ enc₁ = enc₂) ∧ comp₂ ⊆ comp₁
refines(Dir(fmt₁, of₁), Dir(fmt₂, of₂))
  iff subformat(fmt₁, fmt₂) ∧ (of₂ = None ∨ (of₁ ≠ None ∧ refines(of₁, of₂)))
refines(C(τ₁..), C(τ₂..))   -- lifted structurally across List, Map, Record (same fields), Sum (same labels)
refines(τ, τ) = true        -- where subformat(_, None) = true; subformat(a, b) = slash-segment prefix
```

```text
(T-Var)       (x : τ) ∈ Γ                       (T-Lit)      ⊢_val v : τ   (lit(MapVal({}), of: τ) : Map(τ))
              ────────────                                   ───────────────────────────────────────────────
              Γ ⊢ var(x) : τ                                 Γ ⊢ lit(v, of?: τ) : τ

(T-Rec)       ∀ i. Γ ⊢ eᵢ : τᵢ                  (T-Field)    Γ ⊢ e : Record(R)   (f : τ) ∈ R
              ────────────────────────────────               ───────────────────────────────
              Γ ⊢ record({fᵢ = eᵢ}) : Record(R)              Γ ⊢ field(e, f) : τ

(T-List)      ∀ i. Γ ⊢ eᵢ : τ                   (T-Widen)    Γ ⊢ e : τ₁   refines(τ₁, τ₂)
              ────────────────────────────────               ────────────────────────────
              Γ ⊢ list([e₁..eₙ], of: τ) : List(τ)            Γ ⊢ widen(e, τ₂) : τ₂

(T-Box)       Γ ⊢ e : τ                         (T-Unbox)    Γ ⊢ e : Any
              ──────────────────                             ────────────────────────
              Γ ⊢ box(e) : Any                               Γ ⊢ unbox(e, τ) : τ

(T-Inj)       S = Sum({..., l: τ, ...})   Γ ⊢ e : τ
              ──────────────────────────────────────
                       Γ ⊢ inj(l, e, S) : S

(T-Case)      Γ ⊢ e : Sum({l₁: τ₁, ..., lₙ: τₙ})   dom(arms) = {l₁..lₙ}  (else E205)
              ∀ i. Γ, xᵢ : τᵢ ⊢ eᵢ : σ          (all arms share exact result type σ)
              ──────────────────────────────────────────────────────────────────────
                             Γ ⊢ case(e, {lᵢ: xᵢ. eᵢ}) : σ

(T-Call)      target inputs {(kᵢ: τᵢ)}, outputs {(oⱼ: σⱼ)}  (omitted args filled by §3.2)
              dom(args) == {k₁, ..., kₘ}   ∀ i. Γ ⊢ args[kᵢ] : τᵢ
              ────────────────────────────────────────────────────
                         Γ ⊢ call(target, args) : Record({oⱼ: σⱼ})

(T-Guard)     Γ ⊢ p : Bool   Γ ⊢ e : τ          (T-Tolerate) Γ ⊢ e : τ   codes ≠ ∅ ∧ 0 ∉ codes
              ──────────────────────────                     ───────────────────────────────────
              Γ ⊢ guard(p, e) : Opt(τ)                       Γ ⊢ tolerate(codes, e) : Opt(τ)

(T-Choose)    ∀ i. Γ ⊢ pᵢ : Bool ∧ Γ ⊢ eᵢ : τ   Γ ⊢ e_d : τ
              ──────────────────────────────────────────────
              Γ ⊢ choose([(pᵢ, eᵢ)], default: e_d) : τ

(T-After)     ∀ i. dᵢ ∈ dom(Γ)   Γ ⊢ e : τ      (T-Map)      Γ ⊢ xs : List(τ₁)   Γ, x: τ₁ ⊢ e : τ₂
              ────────────────────────────                   ─────────────────────────────────────
              Γ ⊢ after([d₁..dₖ], e) : τ                     Γ ⊢ map(x. e, over: xs) : List(τ₂)

(T-Zip/Prod)  ∀ i. Γ ⊢ eᵢ : List(τᵢ)            (T-Flatten)  Γ ⊢ e : List(List(τ))
              ────────────────────────────────               ─────────────────────
              Γ ⊢ zip/product(e₁..eₖ) : List(Record{_0: τ₁, ...})   Γ ⊢ flatten(e) : List(τ)

(T-GroupBy)   Γ ⊢ e : List(Record(R))   (f : τ_k) ∈ R   τ_k ∈ {Int, String}
              ─────────────────────────────────────────────────────────────
              Γ ⊢ group_by(e, key: f) : List(Record{key: τ_k, items: List(Record(R))})

(T-Join)      Γ ⊢ e₁ : List(Record(R₁))  (f₁: τ_k) ∈ R₁  Γ ⊢ e₂ : List(Record(R₂))  (f₂: τ_k) ∈ R₂  τ_k ∈ {Int, String}
              ─────────────────────────────────────────────────────────────────────────────────────────────────────────
              Γ ⊢ join(e₁, e₂, on: (f₁, f₂)) : List(Record{key: τ_k, left: Record(R₁), right: Record(R₂)})

(T-Loop)      Γ ⊢ e₀: τ  Γ, s: τ ⊢ p: Bool  Γ, s: τ ⊢ e_s: τ  max ≥ 1   [RESERVED 0.9.0]
              ───────────────────────────────────────────────────────
                           Γ ⊢ loop(e₀, max, s. p, s. e_s) : τ
```

- **Predicates (`Γ ⊢ p : τ`):** `lit(v)` has the exact type of `v`; `var(x)` has `Γ(x)`; `field(p, f)` projects from
  `Record(R)`; `index(p₁, p₂)` indexes `List(τ)` by `Int` or `Map(τ)` by `String`; `not`/`and`/`or` require `Bool`;
  `cmp(==|!=)` requires matching **scalars (`Bool`, `Int`, `Float`, `String`) or `Enum`** (never `File`/`Dir`/
  collections/records); `cmp(<|<=|>|>=)` requires both `Int`, both `Float`, or both `String`; `arith(+|-|*|%)` requires
  both `Int` (⇒ `Int`) or both `Float` (⇒ `Float`), `/` takes both `Int` or both `Float` ⇒ `Float`; `math`:
  `abs`/`min`/`max` preserve matching `Int` or `Float`, `floor`/`ceil`/`round` take `Float → Int`, `sqrt`/`pow` take
  `Float → Float`; `is_tag(p, l)` requires `p : Sum` with `l ∈ dom(Sum)` ⇒ `Bool`. *(Surface `x == null` / `x != null`
  on `Opt(τ)` elaborates in `surface/` to `is_tag(x, Null)` / `not(is_tag(x, Null))`.)*
- **Workflow Well-Formedness (`⊢ W ok`):** distinct input/output names; each `let yᵢ = [meta] eᵢ` typed under prior
  bindings (acyclicity by construction); unique `meta.id` in `W`; `kernel/statics.py` collects all pure typed
  **`StaticError`** values (`UnboundName`, `DuplicateName`, `TypeMismatch`, `MissingInput`, `NonExhaustive`,
  `BadPredicate` — carrying `meta.origin`, zero CLI prose) in one linear pass, and `driver/compile.py` maps them
  6-for-6 to Stage 2 `Diagnostic`s (`E201`–`E206`). *(Cross-workflow call cycles `W₁ → W₂ → W₁` are rejected at Stage 1
  by `CompositeResolver` with `E102 bad_syntax`.)*

### 3.2 Surface Coercion Elaboration (`surface/` & Importers)

Following PFPL Ch. 24.4 (coercion interpretation of subtyping), ergonomic surface conveniences elaborate into explicit
Core ABT nodes checked by strict `kernel/statics.py`—so any elaborator bug is caught immediately by the equality-checked
core, with zero loss of expressiveness in `.wic` or Python:

| User writes | Elaborates to Core ABT |
|---|---|
| Omitted call arg (has default `d`, or `Opt` without default) | Explicit `d` (or `inj(Null, record({}))` for `Opt`; missing required arg ⇒ `E204`) |
| Empty `[]` or `{}` in typed context `List(τ)` / `Map(τ)` | `list([], of: τ)` / `lit(MapVal({}), of: τ)` (no context ⇒ `E203`) |
| `f : File` into `Opt(File)` / `null` into `Opt(File)` | `inj(Some, f)` / `inj(Null, record({}))` |
| `Fast` into `Enum(Fast, Accurate)` | `inj(Fast, record({}))` |
| `f : File` into `File \| Dir` (`Sum({File: File, Dir: Dir})`) | `inj(File, f)` |
| `e : Enum(A, B)` into `Enum(A, B, C)` | `case(e, { A(_) => inj(A, record({})), B(_) => inj(B, record({})) })` |
| `r : {a: Int, b: String}` into `{a: Int}` | `record({a = field(r, a)})` |
| `f : File("image/tiff/ome")` (or `List(...)`) into `File()` | `widen(f, File())` |
| `e : τ` into an `Opaque` input port of type `Any` | `box(e)` (`0.2.0` never inserts `unbox`: `Opaque` tools consumed by `0.2.0` declare typed output ports or pass `Any -> Any`; `doors/legacy/` inserts `unbox` for untyped `0.0.1` / `Any` edges) |

- **Bidirectional YAML literal checking (on surface types *before* lowering to Kernel `Sum`):**
  - `v ⇐ Opt(τ)`: YAML `null` ⇒ `inj(Null, record({}))`; else check `v ⇐ τ` ⇒ `inj(Some, e)`.
  - `v ⇐ Enum(C₁, ..., Cₙ)`: YAML scalar matching some `Cᵢ` ⇒ `inj(Cᵢ, record({}))`; else `E203 type_mismatch`.
  - `v ⇐ (τ₁ | ... | τₖ)`: check `v ⇐ τᵢ` for each surface member: **1** match ⇒ unique `inj`; **0** ⇒ `E203
    type_mismatch`; **≥2** (e.g. bare `Fast` against `String | Enum(Fast, Accurate)`) ⇒ `E203 ambiguous literal`.
- **Explicit non-coercions:** `Enum` never coerces to/from `String`; `Int` never coerces to/from `Float`; `τ` never
  silently wraps into `List(τ)`; `Opt(τ)` never silently unwraps to `τ` (must `match` or `drop_nulls`).

---

## 4. Formal Dynamics & Sovereign Reference Oracle

### 4.1 Invariants & Evaluation Rules (`ρ ⊢ e ⇓ Ok(v) | Fail(err)`)

There are exactly **3** Kernel runtime failure variants: `TaskFailed(step_id, exit_code)` (non-zero exit including
time-limit/OOM kills), `CaptureFailed(step_id, output_name)` (exit 0 with missing/ambiguous output, `TextOf > 64 KiB`,
or non-UTF-8 `TextOf`), and `EvalError(reason)` (pure evaluation failures: division/modulo by zero, out-of-bounds
`List` index, missing `Map` key `KEY_NOT_FOUND`, `zip` length mismatch, non-finite float/math domain error, target
integer arithmetic overflow `INT_OVERFLOW`, or `unbox` type mismatch).

- **Property P (Schedule Invariance):**
  - On success (`Ok(v)`): fixed inputs `I` + deterministic tasks yield a **unique** `Ok(v)` across all valid
    topological schedules.
  - On uncaught failure (`Fail`): every valid schedule fails with an error from a genuinely failing node and never
    executes any step past a failed data or `after` dependency (sibling race order and cancellation are runner-defined).
- **Property S (Static Step Tree):** The set of step definitions in `W` is finite and known before execution.
- **Eager, strict `let`-telescope:** Every `let xᵢ = eᵢ` runs in order (even if `xᵢ` is never read in `return`);
  `Ok(vᵢ)` binds `xᵢ = vᵢ`, and any uncaught `Fail(err)` aborts the workflow.
- **Erasure:** `StepMeta` and `widen(e, _)` are erased completely (`eval(widen(e, _)) = eval(e)`).
- **`box` / `unbox`:** `box(e)` wraps `Ok(v)` into `Ok(DynVal(v))`; `unbox(e, τ)` checks `val_has_type(v, τ)` on
  `DynVal(v)` ⇒ `Ok(v)` or `Fail(EvalError("TYPE_MISMATCH"))`.
- **Predicates (exact cross-target operator semantics):** Pure and terminating; `and`/`or` short-circuit left-to-right.
  - `%` is **floored modulo** (`a - floor(a / b) * b`, sign of divisor; `b == 0` ⇒ `EvalError`).
  - `round(x)` is **IEEE-754 round-half-to-even** (`round(2.5) == 2`, `round(3.5) == 4`).
  - `Int / Int` converts both operands to finite IEEE-754 binary64 (`Float`, `/ 0` ⇒ `EvalError`).
  - `Int` `+`/`-`/`*` are exact in `ℤ` in the oracle; target arithmetic exceeding the door's exact integer domain
    raises `EvalError("INT_OVERFLOW")` (`E504`), never wrapping or losing precision silently.
  - `String` `<`/`<=`/`>`/`>=` compare **Unicode code-point sequences** (never raw UTF-16 code units).
  - `/`/`%` by `0`, out-of-bounds `List` index, missing `Map` key (`KEY_NOT_FOUND`), math domain errors, or non-finite
    floats yield `Fail(EvalError(...))`.
- **`call(t, args)`:** Evaluate all args (complete by §3.2 elaboration) and invoke `executor.execute(t, args)`:
  - Leaf tasks run in an isolated workdir where colliding `Stage` target paths fail loudly (never silently overwrite),
    and unnamed `Stdout`/`Stderr` captures use fixed basenames `stdout` / `stderr` (never runner-invented hashes). All
    other OS/argv formatting details stay runner-native.
  - `exit_code == 0` with all captures valid ⇒ `Ok(RecordVal(outputs))`:
    - `Glob` into `List(File)` / `List(Dir)` sorts matched entries in **Unicode code-point order of their relative
      POSIX path** (locale-independent; empty list `[]` if 0 matches).
    - Single `File` / `Dir` requires exactly 1 match (0 or ≥2 ⇒ `Fail(CaptureFailed)`).
    - `Opt(File)` / `Opt(Dir)`: 0 matches ⇒ `Inj(Null, unit)`, 1 match ⇒ `Inj(Some, v)`, **≥2 matches ⇒
      `Fail(CaptureFailed)`**.
    - `Stdout` / `Stderr` capture a `File`; `TextOf(Template | Stdout | Stderr)` reads UTF-8 text (≤ 64 KiB) into
      `String` (`> 64 KiB` or non-UTF-8 ⇒ `Fail(CaptureFailed)`).
  - `exit_code != 0` (including timeouts/OOM) ⇒ `Fail(TaskFailed(step_id, exit_code))`.
- **`tolerate(codes, e)` (4 exact boundary rules):**
  1. Catches **ONLY `TaskFailed(exit_code)`** with `exit_code ∈ codes` (explicit non-zero set—never `"any"`, so OOM
     `137`, segfault `139`, and exit `127` fail loudly). Never swallows `CaptureFailed` or `EvalError`.
  2. **Discards partial outputs:** returns `Ok(Inj(Null, unit))` and discards any half-written task files.
  3. **With `after`:** settled `Ok(Inj(Null, unit))` lets `after([a], b)` **run `b`**; uncaught `Fail` blocks `b`.
  4. **With `map`:** `map(x. tolerate(codes, call(T, x)), xs)` ⇒ `List(Opt(τ))` in index order.
- **`guard(p, e)`:** `p ⇓ Ok(false)` ⇒ `Ok(Inj(Null, unit))` (`e` **not** executed); `p ⇓ Ok(true)` and `e ⇓ Ok(v)` ⇒
  `Ok(Inj(Some, v))`; any `Fail(err)` propagates directly.
- **`case(e, arms)`:** `eval(e)` yields canonical `Inj(l, v)`; binds `xₗ = v` and evaluates **ONLY** arm `l`.
- **`choose([(pᵢ, eᵢ)], default: e_d)`:** First `pᵢ ⇓ Ok(true)` runs **ONLY** `eᵢ`; else `e_d`.
- **`map(x. e, over: xs)`:** Evaluates `e[vᵢ/x]` independently (parallel), preserving index order.
- **`zip` / `product`:** `zip` requires equal lengths (else `Fail(EvalError("LENGTH_MISMATCH"))`); `product` is
  lexicographic (`e₁`-outer).
- **`group_by` / `join`:** `group_by` preserves first-seen key order and input order inside `items`; `join` is inner
  join with `e₁`-outer, `e₂`-inner order on duplicate keys.
- **`after([d₁..dₖ], e)`:** Waits for every `dᵢ` to settle (`Ok`), then evaluates `e`.
- **`loop` *(reserved `0.9.0`)*:** `s = eval(e₀)`; up to `max` times: if `p(s)` return `Ok(s)`, else `s = eval(e_step[s])`.
- **Observable Equivalence (`v₁ ≈ v₂`):** Back-door outputs are compared against `dynamics.py` by observable content,
  never by host staging path or OS directory listing order:
  - `Bool`, `Int`, `Float` (finite), `String`, `Unit`: exact equality (`==`).
  - `Inj(l₁, v₁) ≈ Inj(l₂, v₂)` iff `l₁ == l₂ ∧ v₁ ≈ v₂` (target wire outputs are decoded via `decode_B` from §5.2).
  - `FileVal`: equal **basename**, equal **SHA-256 byte contents**, and equal **companion map** (same suffixes, each
    companion `≈`), ignoring host directory path `loc`, mtime, inode, and symlink-vs-copy.
  - `DirVal`: equal **sorted relative POSIX tree** `{rel_posix_path: ("dir",) | ("file", sha256_bytes)}` (preserving
    empty subdirectories, ignoring host root `loc`, OS `readdir` order, and runner symlink-vs-copy).
  - `List`, `Map`, `Record`: structural element-wise / key-wise `≈` (order-preserving on `List`).

### 4.2 Sovereign Reference Oracle (`kernel/dynamics.py`) & Verification

`dynamics.py` is the **sole sovereign semantic oracle**—back doors conform **strictly one-way** to `dynamics.py` (a
mismatch blames the back door or a missing `E303`, never outvoting the Kernel). Because Python lacks a proof assistant,
`kernel/` achieves high assurance through five structural verification layers with zero combinatorial AST mutators and
zero external-engine coupling:

1. **100% pure evaluator (zero I/O):** `src/sophios/kernel/dynamics.py` is a pure big-step evaluator over immutable
   values (`tuple`, `MappingProxyType`, one `case` per ABT node matching §4.1 verbatim), parameterized solely by an
   abstract `TaskExecutor` protocol `(task, args) -> Result`. It imports zero `subprocess`, `tempfile`, `os`, or network
   code—every `tests/kernel/` property test is hermetic by construction. *(Any local subprocess `TaskExecutor` used for
   non-containerized POSIX conformance fixtures lives strictly in `tests/doors/`, never inside the sovereign oracle.)*
2. **Closed-union `mypy --strict` + Lowest-Layer Algebraic Cores:** every ABT node, `Type`, `Val`, `StaticError`, and
   `Result` uses closed frozen dataclass unions + `typing.assert_never`. Pure decision cores are tested directly on
   types and values: `refines(τ₁, τ₂)` soundness/sharpness, `T-Case` exhaustiveness, bidirectional `check_lit`
   (0 / 1 / ≥2 matches), plus one direct unit test per `StaticError` / `E2xx` code (verifying each rejection fires with
   a non-empty `fix` at the driver boundary).
3. **Algebraic & execution-trace laws (in-memory tracing mock executor):** Progress & Preservation (`statics` ok ⇒
   `dynamics` returns `Ok(v)` with `val_has_type(v, τ_out)` or defined `Fail`), α-equivalence, `StepMeta` erasure,
   subworkflow β-inlining, `guard`/`case` laziness, exact `tolerate` code filtering, and `after` ordering.
4. **Type-directed Hypothesis generator + lean hermetic harness:** synthesizes `(Γ, τ) -> e` directly (zero random AST
   mutation) so 100% of the fuzz budget exercises productive, well-typed deep workflows; reuses `network_refused()`
   (socket guard on compile/import tests) and `ORACLE`/`COVERAGE` Hypothesis budgets.
5. **Dual-model cross-check (`tests/kernel/`):** a zero-shared-code **small-step topological DAG scheduler** lowers the
   generated workflow to a dependency graph and fires ready nodes in arbitrary/adversarial topological schedules picked
   by Hypothesis, proving big-step `dynamics.py` matches small-step execution under Property P across all valid
   schedules (including `after` edge enforcement). The `tests/kernel/` layout also accommodates declarative boundary
   fixtures as real pipelines surface edge cases.

---

## 5. Physical Layout, Target Capability Matrix, & One-Way Conformance

### 5.1 Physical Module Layout & Layer Boundaries

New packages (`kernel/`, `diagnostics.py`, `std/`, `surface/`, `doors/`, `driver/`) are built completely beside the
frozen legacy pipeline with zero top-level filename collisions and zero Phase 4 renames:

```text
  src/sophios/
  ├── kernel/                    # LAYER 0 — 4 PURE-STDLIB PFPL FILES (zero yaml, I/O, filenames, or diagnostics)
  │   └── abt.py · types.py · statics.py · dynamics.py
  ├── diagnostics.py             # LAYER 0 — STANDALONE PURE-STDLIB LEAF (E1xx–E5xx, SourceSpan, Locator; imports nothing)
  ├── std/                       # `sophios.std` — packaged 0.2.0 .wic cookbook tools (zero .cwl)
  ├── surface/                   # LAYER 1 — imports ONLY kernel + diagnostics + ruamel.yaml + jsonschema
  │   ├── syntax.py              # shared YAML 1.2 (ruamel.yaml), !&/!*/!ii, type_expr, Pred, quantity, cmd_tpl, ToolResolver
  │   ├── schema.py              # single-source Draft-07 JSON Schema (drives both --generate_schemas and Stage-1 validation)
  │   ├── wic.py                 # 0.2.0 TypedDict surface documents, Stage-1 parse_wic, format_type, write_wic, from_wic
  │   ├── elaborate.py           # Stage-2a literal checking, §3.2 coercions, Kernel task/workflow elaboration
  │   └── python_api.py          # 0.2.0 zero-string Python builders (builds canonical 0.2.0 dicts -> wic.elaborate_*)
  ├── doors/                     # LAYER 1 — PURE SIBLINGS (no door imports another door!)
  │   ├── protocols.py           # Importer, Backdoor, TargetReport protocols (imports ONLY kernel + diagnostics)
  │   ├── legacy/                # quarantined 0.0.1 (imports ONLY kernel + diagnostics + doors.protocols + surface.syntax)
  │   │   └── parse.py · wire.py · infer.py · schema.py
  │   ├── cwl/                   # imports ONLY kernel + diagnostics + doors.protocols + cwl_utils/cwltool (EDAM confined here)
  │   │   └── importer.py · backdoor.py
  │   ├── nextflow/              # imports ONLY kernel + diagnostics + doors.protocols + nf-lang (on .nf import only)
  │   │   └── importer.py · backdoor.py
  │   └── <future: wdl / flyte>/ # ZERO edits to kernel/, surface/, or existing doors!
  │       └── importer.py · backdoor.py
  ├── runners/                   # LAYER 1 PEER (imports ONLY diagnostics; symmetric to doors/; NEVER imports surface/ or doors/)
  │   ├── protocols.py           # Runner protocol, RunPolicy, PolicySupport, require(), RunSettings, RunConfig
  │   └── cwltool.py · toil.py · nextflow.py · <future>.py
  └── driver/                    # LAYER 2 — straight-line compiler driver (Stages 1 -> 2 -> 3)
      ├── frontdoor.py           # Stage 1 LOAD: CompositeResolver (surface + importers + legacy + std)
      ├── targets.py             # Stage 3 LOWER: closed target capability table + artifact writer
      └── compile.py             # frontdoor -> elaborate -> kernel.statics (StaticError -> E2xx) -> targets
```

- **Cross-dialect `run:` resolution:** `surface/syntax.py` defines the `ToolResolver` protocol; `surface/wic.py`
  and `doors/legacy/` accept it via dependency injection (importing zero sibling doors); `driver/frontdoor.py` supplies
  `CompositeResolver` dispatching `.wic` (`workflow:`/`tool:`), `.wic` (`steps:`), `.cwl`, `.nf#PROC`, and
  `sophios.std` (rejecting cross-workflow call cycles with Stage 1 `E102 bad_syntax`; the `0.0.1 → 0.2.0` ban `E207` is
  checked in Stage 2a elaboration once Stage 1 load succeeds).
- **Compile-time JVM isolation:** pure `.wic` and `.cwl` workflows never invoke Nextflow or a JVM during compilation or
  `--check`; `nf-lang` runs only when a workflow imports a `.nf` file.

### 5.2 Representation Injectivity & Closed Target Capability Matrix

Every back door `B` is governed by **one universal law**: it declares a **total, closed capability table** over every
Kernel type, expression form, `Task` feature, and `Needs` field. Each entry is either **Lowered** (standard target
code—zero `sophios:` proprietary keys or wire wrappers; established ecosystem extensions like `cwltool:CUDARequirement`
allowed) or **Refused (`E303 target_limit`)** with a required `fix`. A back door **never silently degrades a semantic
guarantee** and **never inspects container daemons at compile time** (runtime container faults such as missing `bash` in
a distroless image surface naturally at Stage 5 `E501` exit `127`).

> **Representation Injectivity (`B.check_type(τ)`):** Back door `B` supports a Kernel type `τ` iff `B` has a lossless
> (**injective**) native wire encoding `encode_B : Val(τ) ⇀ Wire_B` (with partial inverse `decode_B`,
> `decode_B(encode_B(v)) ≈ v`) on `B`'s representable value domain. Non-injective types are refused uniformly at Stage 3
> (`E303`) across `case`, `Task` ports, and `Workflow` ports; out-of-range `Int` values are refused loudly by `encode_B`
> (Stage 3 `E303` for static literals, Stage 4/5 for runtime inputs) and target integer overflow raises `EvalError`
> (`E504`), never silently wrapping or truncating.

> **Normative vs. Door-Owned Boundary:** The spec governs **what** every back door must satisfy: Representation
> Injectivity (`B.check_type`), One-Way Target Soundness (`decode_B(Wire_out) ≈ dynamics`, §5.4), standard runnable
> target output (no proprietary keys), and loud refusal (`E303`) for anything the door cannot lower soundly. The CWL
> and Nextflow encoding table below is a **non-normative 0.8.0 design sketch**, not frozen law: each `doors/<target>/`
> owns its lowering mechanics and capability table (verified against `kernel/dynamics.py`), may adopt cleaner sound
> encodings (avoiding JS refusals wherever a sound non-JS lowering exists), and adding a new door (e.g. WDL) touches
> neither core code nor this spec.

- `widen(e, _)` and `box(e)` erase to `e` on both targets.

| Kernel Construct / Feature | `doors/cwl/backdoor` *(0.8.0 sketch)* | `doors/nextflow/backdoor` *(0.8.0 sketch)* |
|---|---|---|
| Core scalars, `File`, `Dir(fmt \| of)`, `List`, `Record`, & injective `Sum` (`Opt(τ)` iff `null ∉ encode_B(τ)`, `Enum`, `File \| Dir`, `File \| List`, `Int \| String`, `Bool \| List`) | Native CWL v1.2 (`long` 64-bit, `double` IEEE-754, `record`, `Directory` with `of` erased; JS `Int` domain `±(2^53 - 1)`) | Native Groovy (`Long` 64-bit, `Double` IEEE-754—never `BigDecimal`, `Map` for `Record`, staged `path` with `of` erased; `null` for values, `NO_FILE` sentinel for optional paths so `Opt(List)` stays injective) |
| Non-injective `Sum` (e.g. `Opt(Opt(τ))`, `List(Int) \| List(String)`, `String \| Enum`) | `E303` (`B.check_type`) | `E303` (`B.check_type`) |
| `Map(scalar)` / `Map(File)` / `Map(Dir)` | `Map(scalar)` → JSON; `Map(File)` / `Map(Dir)` → `E303` | `Map(scalar)` native Groovy `Map`; `Map(File)` / `Map(Dir)` → `E303` |
| `Any`, `box(e)`, `unbox(e, τ)` *(Opaque foreign ports)* | `box` erased; `unbox` emits standard JS runtime type check → `E504` on mismatch (`E303` if JS off or `τ` fails `check_type`) | `box` erased; `unbox` emits inline Groovy runtime type check → `E504` on mismatch (`E303` if `τ` fails `check_type`) |
| `Exec` (`Command` / `Entrypoint`) + `Word` (`Lit`, `Hole`, `Join`, `OptFlag`, `Repeat`), `Stage` (`StageInput` readonly/writable, `StageText`), `stdin` | Both native `CommandLineTool` (`baseCommand`, `inputBinding`/`arguments`, `InitialWorkDirRequirement` with `writable`, `stdin`); containerized `Command` assumes a plain image without a conflicting `ENTRYPOINT` | `Command`: native idiomatic DSL2 `process` (`argv` interpolation, `stageInMode: 'copy'` for writable `StageInput`, `StageText` file write, `< $stdin_file`; zero `beforeScript`; assumes a plain image without a conflicting `ENTRYPOINT`); `Entrypoint(container, args)`: Singularity/Apptainer `SINGULARITY_NO_EVAL=1 /.singularity.d/runscript <args>` (in-container, zero host CLI) / Docker `containerOptions "--entrypoint ''"` + runtime `beforeScript` (`docker image inspect <img> \|\| docker pull <img>; docker image inspect --format ... > .entrypoint` in task workdir, read inside `.command.sh`) (`E303` if `args` can render empty relying on image `CMD`; unsupported container engines fail at Stage 4 `E404`) |
| `Script` (`interp`, `body`) | Native `CommandLineTool` (`InitialWorkDirRequirement` + `baseCommand: interp`; assumes plain image without conflicting `ENTRYPOINT`) | Native idiomatic DSL2 `process` (zero `beforeScript`; assumes plain image without conflicting `ENTRYPOINT`) |
| `Opaque(dialect)` | Verbatim on `dialect == "cwl"`; else `E301` | Verbatim on `dialect == "nextflow"`; else `E301` |
| `Capture`: `Glob`, `Path`, `Stdout`, `Stderr` | Native; `Glob` → `List` explicitly sorted in Unicode code-point order of relative POSIX path (`outputEval`; `E303` if JS off) | Native; `Glob` → `List` explicitly sorted in Unicode code-point order of relative POSIX path |
| `Capture`: `TextOf(Template \| Stdout \| Stderr)` | ≤ 64 KiB (`loadContents: true`, enforced natively by CWL as `CaptureFailed`) | ≤ 64 KiB UTF-8 read (`> 64 KiB` or non-UTF-8 → `CaptureFailed`) |
| `Needs`: `cores`, `memory`, `disk`, `time`, `env` | Native `ResourceRequirement` (`ceil(bytes / 2^20)` MiB for `ramMin`/`outdirMin`), `EnvVarRequirement`, `ToolTimeLimit` | Native process directives (`"${ceil(bytes / 2^20)} MB"` matching NF binary `MB = 2^20`, `cpus`, `time`, `env`) |
| `Needs`: `gpus` | Ecosystem `cwltool:CUDARequirement` | Native `accelerator` directive |
| `Needs`: `network: false` | Native `NetworkAccess` | `E303` (never silently allow network) |
| `case`, `guard`, `choose`, & `Pred` operators (`%`, `round`, `Int / Int`, overflow, `String <`) | `when` + `pickValue` + `InlineJavascriptRequirement` with exact helpers (`((a%b)+b)%b`, half-to-even `round`, `Number.isSafeInteger` → `E504`, code-point `<`; `E303` if JS off) | `.branch` / `.filter` + Groovy exact helpers (`Math.floorMod`, half-to-even `round`, `(a as double)/(b as double)`, `Math.addExact`/`subtractExact`/`multiplyExact` on explicit `(long)` operands → `E504`, code-point `<`) |
| `after([d₁..dₖ], e)` | Synthetic pass-through step input / `valueFrom` ordering dependency (`E303` if JS off when `valueFrom` needed) | `.combine(dep.collect())` signal channel barrier |
| `tolerate(codes, call(Task))` *(explicit non-zero codes only)* | `successCodes: [0, *codes]` + standard `int` output `exit_code` (`outputEval: $(runtime.exitCode)`) + nullable outputs (preserving `Glob` code-point sort when `exitCode === 0`), paired with a `when: $(inputs.exit_code == 0)` non-nullable port check so exit `0` with a missing required output fails natively as `CaptureFailed` without JS `throw` (`E303` if JS off, subworkflow/non-task `e`, or incompatible `Opaque` `outputEval`) | `.command.sh` exit-code filter checks required outputs exist on inner exit `0` (failing with a non-tolerated exit code on missing capture so `CaptureFailed` is never swallowed) and emits `[ok_flag, o₁, ...]` (`ok_flag == true` iff exit `0`, else `false` + null/sentinel) (`E303` for subworkflow/non-task `e`) |
| `map`, `zip`, `product`, `flatten` | Native scatter / `linkMerge` | Channels + index-and-sort (deterministic order) |
| `group_by`, `join` | Standard `ExpressionTool` (`E303` if JS off) | `.groupTuple` / `.combine` + index-and-sort (deterministic order) |
| `Code` / `loop` *(reserved `0.9.0`)* | `E302` | `E302` |

### 5.3 Two-Tier Foreign Conversion (`sophios import [--scaffold]`)

- **Unambiguous (automatic, zero friction):**
  - Declarative `.cwl` `CommandLineTool`s (`baseCommand`—including empty `baseCommand` Polus WIPP plugins—`position`/
    `prefix`/`separate`, optional flags, `List`, `stdin`/`stdout`/`stderr`, plain `InitialWorkDirRequirement`,
    `EnvVarRequirement`, plain suffix `secondaryFiles`, plain globs—covering `image-workflows`, `mm-workflows`,
    `biobb_adapters`, and all 5 `nextflow_corpus` workflows `bbbc.*`, `molgan.wic`, `load_trained_molgan.wic` with zero
    source edits) flatten to portable Kernel `Exec` (`Command` when `baseCommand` is named; `Entrypoint(container, args)`
    when `baseCommand` is empty). *(Unused malformed `0.0.1` tool defaults such as `default: system.pkl` on `File` in
    `train_molgan_model.cwl` are checked only when a call site omits that port.)*
  - **EDAM format mapping (confined to `doors/cwl/`):** `doors/cwl/importer` maps common EDAM IRIs via a small
    bidirectional table (`edam:format_2572` ↔ `"bio/bam"`, `edam:format_1930` ↔ `"bio/fastq"`, etc.); unmapped IRIs
    become `"edam/format_NNNN"` on import and unmapped slash paths are omitted on CWL emit (never emitting a `sophios:`
    IRI).
  - Plain `.nf` DSL2 bash processes flatten to portable Kernel `Script` (`.nf` processes with explicit
    `containerOptions "--entrypoint ..."` become `Opaque("nextflow")`).
- **Ambiguous / foreign-only (`Opaque` + `--scaffold`):**
  - `ExpressionTool`, `ShellCommandRequirement` + `shellQuote: false`, JS `valueFrom`/complex `outputEval`, CWL
    `^`-stripping or `required: false` `secondaryFiles`, and dynamic Groovy closures become `Opaque(dialect, payload)`
    with typed `(inputs, outputs)`.
  - Runs verbatim on its native target; Stage 3 `E301` on foreign targets pointing to `sophios import <file> --scaffold`
    or `--target <dialect>`.
  - `sophios import <file>` writes portable `.wic` (when 100% unambiguous) or portable `.wic` + original file ref for
    stuck steps; `--scaffold` emits a starter `.wic` with typed ports, a structured `todo:` marker, and original snippet
    comments (an unfinished `todo:` is a Stage 1 `E102` error).
- **Multi-dialect steps:** any `.wic` step may reference `.cwl`, `.nf` (`file.nf#PROC_NAME` when >1 process), or future
  `.wdl`. Mixing two different `Opaque` dialects in one workflow refuses loudly at Stage 3 `E301` (never nest runners).

### 5.4 One-Way Target Soundness & `runners/` (`RunPolicy`)

- **Target Soundness (up to Observable Equivalence `≈`):** For every `⊢ W ok`, back door `B`, and task executor `E`
  agreeing with the target runner on leaf tasks:
  1. **Totality:** `B.compile(W)` returns `Artifact` or Stage 3 `Diagnostic`s (each with a non-empty `fix`).
  2. **Soundness (on `B`'s representable integer domain):** Running `Artifact` on `encode_B(I)` either produces wire
     outputs whose decoded value satisfies `decode_B(Wire_out) ≈ dynamics(W, I, E)` under §4.1's `≈`, or fails loudly
     with `E504` (`INT_OVERFLOW`) if an input or intermediate integer exceeds `B`'s exact integer domain (`±(2^53 - 1)`
     on CWL JS; 64-bit signed `Long` on Nextflow)—never silently returning a wrong `Ok` value:
     ```text
            (W, I)  ─────────── dynamics ───────────►  O
              │                                        │
         encode_B (injective)                   ≈  (decode_B ∘ encode_B ≈ id)
              ▼                                        ▲
       B.compile(W), encode_B(I) ─── run_B ───►  Wire_out ── decode_B
     ```
- **Runner settings (`RunPolicy` in `runners/protocols.py`):** Artifact-changing settings (`container`, `needs`,
  `tolerate`, `after`) go through Back Doors. Runner-behavior settings (`retries`, `max_parallel`,
  `after_failure: "stop" | "finish"`) live in `runners/protocols.py` (`RunPolicy`), where each runner (`Cwltool`,
  `Toil`, `Nextflow`) returns a total `PolicySupport`: `honoured`, `honoured_broadly(note)`, or `unavailable(note)`.
  Any `RunPolicy` field may be wrapped in `require(value)` (e.g. `RunPolicy(retries=require(3), max_parallel=8)`):
  unwrapped `unavailable` emits a `NOTE`, while `require(value)` fails loudly at Stage 4 with `E403 policy_unmet`.
  *(Legacy `ir/policy.py`'s `partial_failure` / `success_codes` is `0.0.1`-only, quarantined in `doors/legacy/` for
  `--partial_failure_enable` and deleted with `ir/` in Phase 4.)*

---

## 6. Authoring Surfaces, Quarantined `0.0.1`, & `sophios.std`

### 6.1 Clean Break on `0.2.0` `.wic` (Valid YAML 1.2)

- **Root dispatch (no mandatory `lang_version:`):** `workflow:` or `tool:` identifies `0.2.0` (`surface/wic.py`);
  legacy `steps:`-root files (`0.0.1`) route untouched to `doors/legacy/` (zero existing corpus files start with
  `workflow:`). `0.2.0` calls `0.0.1`/`.cwl`/`.nf` natively; `0.0.1 → 0.2.0` is `E207`.
- **Only 3 YAML tags — each on its own scalar node (no `!e`, no `!sym`, no tagged map keys):**
  - `!& name` — lexical **data** binder (values only, never step/port names).
  - `!* name` — bound **data** reference (or `!* rec.field` on a bound `Record`; never magic `step.port`).
  - `!ii value` — optional explicit literal (plain YAML values are literals in `0.2.0`).
- **Scoping & binder rules:**
  - `map.as` (`!& name`) is scoped strictly to that step (`map:` accepts a single `{over, as, drop_nulls?}` clause or an
    outer-to-inner list of clauses for nested maps).
  - Reusing any binder name in the same workflow raises `E202 duplicate_name` (no shadowing).
  - Under `map:`, `out: { port: !& xs }` binds `xs` to the lifted `List(...)` (`List(Opt(τ))` with `on_failure: tolerate`,
    which defaults to `{1}`). Adding `drop_nulls: true` filters `List(Opt(τ)) → List(τ)` via §2.5 desugaring.
    *(The `0.2.0` surface and Kernel allow `on_failure: tolerate` on any step—including subworkflows, `map:`, and
    `when:`; whether a given target lowers subworkflow `tolerate` or refuses it with Stage 3 `E303 target_limit` is a
    door capability choice, not a surface rule.)*
  - Steps are lexically ordered in YAML order (matching the Kernel `let`-telescope): forward references raise `E201`.
  - In `match:`, arm keys match exact `Sum` labels (`Some:` / `Null: null` on `Opt(τ)`, `Fast:` / `Accurate:` on `Enum`,
    `File:` / `Dir:` on `File | Dir`); `Null: null` returns `inj(Null, record({}))` with no special `skip` keyword.
- **Syntax vs tools:** `map:`, `match:`, `when:`, `choose:`, `on_failure:`, `after:` are core syntax; `touch`, `cat`,
  `locate`, `list_files`, `read_samplesheet` are ordinary `.wic` tools. Predicates in `when:`/`choose:` use bare vars,
  `"text"`, `.Fast` for Enum symbols, and `x == null` / `x != null` (elaborated to `is_tag(x, Null)` /
  `not(is_tag(x, Null))` on `Opt(τ)`).

#### Surface Micro-Grammar (EBNF for inline YAML strings)

```ebnf
ident        = [A-Za-z_][A-Za-z0-9_]* ;        (* reserved: true, false, null, and, or, not -> E102 as binder *)
number       = [ "-" ] [0-9]+ [ "." [0-9]+ ] [ ( "e" | "E" ) [ "+" | "-" ] [0-9]+ ] ;
string       = '"' { [^"\\] | '\\' . } '"' ;
fmt_path     = [a-z0-9_-]+ { "/" [a-z0-9_-]+ } ;
enc          = "gzip" | "bgzip" | "zstd" ;
str_list     = "[" [ string { "," string } ] "]" ;
yaml_literal = "true" | "false" | "null" | number | string | "[" ... "]" | "{" ... "}" ;

type_expr    = type_atom { "|" type_atom } ;
type_atom    = "Bool" | "Int" | "Float" | "String" | "Unit"
             | "File" [ "(" fmt_path [ "," "enc=" enc ] [ "," "companions=" str_list ] ")" ]
             | "Dir"  [ "(" ( fmt_path | "of=" type_expr ) ")" ]
             | ( "List" | "Map" | "Opt" ) "(" type_expr ")"
             | "Enum" "(" ident { "," ident } ")"
             | "Record" "(" ident ":" type_expr { "," ident ":" type_expr } ")"
             | "Sum" "(" ident ":" type_expr { "," ident ":" type_expr } ")" ;
port_decl    = type_expr [ "=" yaml_literal ] ;
out_decl     = type_expr ( "from" ( string | "path" string | "stdout" | "stderr" )
                         | "text" "from" ( string | "stdout" | "stderr" ) ) ;
quantity     = number ( "B" | "KB" | "MB" | "GB" | "TB"          (* decimal SI: 10^3..10^12 *)
                      | "KiB" | "MiB" | "GiB" | "TiB"            (* binary IEC: 2^10..2^40 *)
                      | "s" | "m" | "h" | "d" ) ;

cmd_tpl      = { cmd_word } ;                                    (* whitespace-separated words, NO shell; "{{" / "}}" escape *)
cmd_word     = { cmd_lit_char | cmd_hole | string } ;            (* adjacent atoms merge into Join([...]); string is pure literal *)
cmd_hole     = "{" ( ident { "." ident } | ident ":" cmd_tpl | "runtime." ( "cores" | "memory" ) ) "}" ;

pred         = pred_or ;
pred_or      = pred_and { "or" pred_and } ;
pred_and     = pred_not { "and" pred_not } ;
pred_not     = "not" pred_not | pred_cmp ;
pred_cmp     = pred_add [ ( "==" | "!=" | "<" | "<=" | ">" | ">=" ) pred_add ] ;
pred_add     = pred_mul { ( "+" | "-" ) pred_mul } ;
pred_mul     = pred_atom { ( "*" | "/" | "%" ) pred_atom } ;
pred_atom    = number | string | "true" | "false" | "null" | "." ident
             | ident "(" [ pred { "," pred } ] ")" | ident { "." ident | "[" pred "]" } | "(" pred ")" ;
```

- **Union label rule (`τ₁ | ... | τₙ`):** Each arm receives the canonical label of its top-level constructor (`Bool`,
  `Int`, `Float`, `String`, `Unit`, `File`, `Dir`, `List`, `Map`, `Opt`, `Enum`, `Record`, `Sum`); `Sum` is unordered
  by label so `File | Dir` and `Dir | File` elaborate to the exact same `Sum({Dir: Dir, File: File})`. Two arms sharing
  the same top-level constructor (e.g. `List(Int) | List(String)` or two `Record(...)`s) raise `E102 bad_syntax`
  pointing to explicit `Sum(LabelA: τ₁, LabelB: τ₂)`.
- **Output capture types (`out_decl`):** `from stdout` / `from stderr` capture a `File` (arbitrary size); `String text
  from stdout | stderr | "path"` captures `TextOf` (`String`, ≤ 64 KiB cap). `String from stdout` without `text` is
  rejected (`E203` with `fix`).
- **Command holes (`cmd_hole`):** `{port}` is `Hole(port)` (adjacent text such as `--out={file}` or `{prefix}.bam`
  parses as `Join`). `{port: words}` is type-directed on `port`: `Bool` → `OptFlag(port, words)` (emitted when `true`);
  `Opt(τ)` → `OptFlag(port, words)` (emitted when `Some(v)` with `{port}` bound to `v`); `List(τ)` →
  `Repeat(port, words)` (emitted once per element with `{port}` bound to each item, e.g. `{reads: -i {reads}}`); any
  other type raises `E203`.

```yaml
tool: fastqc
container: biocontainers/fastqc:0.12.1
needs: { cores: 4, memory: 4 GiB, time: 30 m }
labels: [high_cpu]
inputs:
  reads: File(bio/fastq)
  quiet: Bool = false
outputs:
  report: File(report/html) from "*.html"
command: fastqc -t {runtime.cores} {quiet: --quiet} {reads}
```

```yaml
workflow: greet_many
inputs:
  names: List(String)
  mode:  Enum(Fast, Accurate)
steps:
  make:
    run: touch
    map: { over: !* names, as: !& name }
    in:  { filename: !* name }
    out: { file: !& files }           # List(Opt(File))
    on_failure: tolerate              # defaults to exit code {1}
  show:
    run: cat                          # std/cat.wic declares: stdout: String text from stdout
    map: { over: !* files, drop_nulls: true, as: !& f }
    in:  { file: !* f }
    out: { stdout: !& shown }         # List(String)
  align:
    match:
      on: !* mode
      cases:
        Fast:     { run: quick_align, in: { reads: !* shown } }
        Accurate: { run: deep_align,  in: { reads: !* shown } }
    out: { bam: !& aligned }
outputs:
  out: !* aligned
```

### 6.2 Python API — Zero String Names for User Symbols (1-to-1 with `.wic`)

```python
class Mode(Enum):
    Fast = symbol()
    Accurate = symbol()

docking = Label("docking")                    # user-defined; standard labels ship as `Labels.*` (Labels.gpu, ...)
inp = Inputs(reads=Types.File("bio/fastq"), mode=Mode, quiet=Types.Bool(default=False))
out = Outputs(report=Output(Types.File("report/html"), glob="*.html"))

fastqc = Tool(
    "fastqc",
    inputs=inp, outputs=out,
    body=Exec(program="fastqc", args=["-t", Runtime.cores, Flag("--quiet", inp.quiet), inp.reads]),
    container="biocontainers/fastqc:0.12.1",
    needs=Needs(cores=4, memory="4 GiB", time="30 m"),
    labels=[Labels.high_cpu, docking],
)

wf_in = Inputs(reads=Types.List(Types.File("bio/fastq")), mode=Mode)
qc    = Map(wf_in.reads, lambda read: Step(fastqc).bind(reads=read, mode=wf_in.mode))
wf    = Workflow("qc_pipeline", inputs=wf_in, steps=[qc], outputs=Outputs(reports=qc.outputs.report))
```

- **Symbolic-trace binders (`Map`, `Match`):** `Map(over, body_fn)` and `Match(scrutinee, Some=..., ...)` read the
  callable's parameter name via `inspect.signature` (preserving authored names for `write_wic()`), pass a symbolic
  `Expr(abt.Var(name))` once at build time, and discard the Python closure—working identically for 1-line lambdas,
  multi-step `def` helpers, and nested `Map`s. `Expr.__bool__` raises `E206` so Python `if` cannot silently run on
  symbolic values.
- **API surface (`sophios.api.python`):** preserves existing `Step`, `Workflow`, `write_wic()`/`from_wic()`, and
  `clt_path`; introduces the neutral `0.2.0` builders `Tool`, `Exec`, `Script`, `Inputs`, `Outputs`, `Output`, `Types`,
  `Enum`, `Labels`, `Label`, `Needs`, `Map`, `Match`, `Choose`, `Predicate`, plus `RunPolicy` and `require` (re-exported
  from `sophios.runners.protocols`).
- **Quarantined legacy CWL builder:** the entire existing `sophios.api.python.tool_builder` surface (`CommandLineTool`,
  legacy CWL `Inputs`/`Outputs`, `InputSpec`/`OutputSpec`, `CommandLineBinding`, `DockerRequirement`, and its remaining
  CWL helper exports) moves intact to `sophios.api.python.legacy.tool_builder` (re-exported from
  `sophios.api.python.legacy`), stripped of old `lang/*` internals and routed through `doors/cwl/importer.py`
  (declarative `CommandLineTool`s become portable `Exec` on CWL and Nextflow; JS/`shellQuote` ones become
  `Opaque("cwl")`).

### 6.3 Quarantined `0.0.1` Compatibility (`doors/legacy/`) & `sophios.std`

To keep `0.0.1` small and cleanly removable without duplicating parsers, `doors/legacy/` (`parse.py`, `wire.py`,
`infer.py`, `schema.py`) is an isolated sibling door reusing `surface/syntax.py` and containing **only**
`0.0.1`-specific behavior:
- **Reproduced (zero cost to `mm-workflows`, `image-workflows`, `cookbook`, `nextflow_corpus`):** `steps:`-root syntax,
  cross-file global `!&`/`!*` anchors, `wic: steps:` nested tree overrides, `implementation:`, `scatter`/`scatterMethod`,
  `when:` predicates, automatic edge inference (`E208`, keeping `edam_format_index.json` quarantined in
  `doors/legacy/infer.py`), `--partial_failure_enable`, `--allow_raw_cwl` (`Opaque("cwl")`), and `cwl_subinterpreter`
  real-time declarations (CWL × `cwltool` only).
- **Single-source-of-truth `--generate_schemas` (CWL target only):** `surface/schema.py` defines the `0.2.0` Draft-07
  schema used by both Stage-1 `parse_wic` validation and `--generate_schemas`, `doors/legacy/schema.py` supplies the
  `0.0.1` schema, and the CLI composes `{"anyOf": [schema_0_2_0, schema_0_0_1]}`—zero duplicate schema definitions and
  zero `0.0.1` knowledge inside `surface/`.
- **Explicitly dropped in `0.8.0`:** unshipped `0.1.0`, legacy `lang/render.py`, `lang/subset.py`, `Unread` passthrough
  shims, and legacy `wic0NN`/`nf-sNNN` code numbers (superseded by `E1xx`–`E5xx`).
- **Packaged Cookbook (`sophios.std` — `src/sophios/std/`):** ships only the minimal `0.2.0` `.wic` tools needed to run
  `docs/cookbook/` after `pip install sophios` via `importlib.resources` (`touch`, `append`, `cat`, `echo`, `locate`,
  `list_files` — zero `.cwl` in wheel, no `~/wic`).

---

## 7. Rationalized 5-Stage Diagnostics (`src/sophios/diagnostics.py`, `E1xx`–`E5xx`)

In `0.8.0`, Sophios replaces its legacy `wic0NN`/`nf-sNNN` code set with a standalone, zero-dependency pure-stdlib leaf
module **`src/sophios/diagnostics.py`** (never imported by `kernel/`) providing **23 contiguous stage-indexed codes**,
**2 severities** (`error` | `note`), a required non-empty `fix` on every `ERROR`, and verbatim `upstream` text for
lower-layer failures (YAML, CWL schema, Nextflow, Docker, Slurm).

**Strict stage barrier:** Stage `k` collects all diagnostics in stage `k` and stops before `k+1` (a file with a YAML
syntax error in Stage 1 never cascades into Stage 2 type errors). Specifically:
- **Stage 1 (`syntax`, `E101`–`E104`):** Parse & resolve only (YAML 1.2, surface dataclasses, file/URI resolution,
  foreign tool parse).
- **Stage 2 (`static`, `E201`–`E208`):** Runs only after Stage 1 succeeds cleanly: Stage 2a front-door elaboration
  (`surface/` coercion elaboration `E203`/`E204`, Python symbolic-trace `E206`, version-direction check `E207`,
  `doors/legacy/` edge inference `E208`) followed by Stage 2b `kernel/statics.py` (whose pure `StaticError` values are
  mapped to `E201`–`E206` by `driver/compile.py`).
- **Stage 3 (`target`, `E301`–`E303`):** Back-door capability check & lowering (`driver/targets.py`).
- **Stage 4 (`preflight`, `E401`–`E404`):** Runner preflight & `RunPolicy` `require(...)` (`runners/` + `runtime/`).
- **Stage 5 (`run`, `E501`–`E504`):** Execution & `decode_B` (`runners/` + `runtime/`).

`--check` / `Workflow.check()` runs Stages 1–4; `--diagnostics json` emits structured JSON.

| Stage | Codes |
|---|---|
| **1. `syntax`** | `E101` `bad_yaml` (`upstream`) · `E102` `bad_syntax` (incl. unfinished `todo:`) · `E103` `bad_foreign_tool` (`upstream`) · `E104` `missing_file` |
| **2. `static`** | `E201` `unbound_name` · `E202` `duplicate_name` · `E203` `type_mismatch` (incl. ambiguous YAML literal) · `E204` `missing_input` · `E205` `non_exhaustive` · `E206` `bad_predicate` · `E207` `version_direction` · `E208` `inferred_edge` (`NOTE`; error under `--inference_strict`) |
| **3. `target`** | `E301` `opaque_foreign` · `E302` `reserved_feature` (`Code`/`loop`) · `E303` `target_limit` |
| **4. `preflight`** | `E401` `missing_path` · `E402` `runner_missing` · `E403` `policy_unmet` (`require`) · `E404` `pair_unsupported` |
| **5. `run`** | `E501` `step_failed` (decodes 126/127/137) · `E502` `runner_failed` · `E503` `service_error` · `E504` `eval_failed` |

```python
@dataclass(frozen=True, slots=True)
class Diagnostic:
    severity: Severity           # ERROR | NOTE
    code: Code                   # E1xx..E5xx (first digit == stage)
    message: str                 # terse factual statement
    fix: str | None = None       # REQUIRED non-empty str when severity is ERROR (__post_init__)
    span: SourceSpan | None = None
    locator: Locator | None = None
    target: str | None = None
    upstream: str | None = None  # verbatim YAML / cwltool / nextflow / Docker / Slurm text

    @property
    def kind(self) -> DiagnosticKind:  # derived from self.code (E1..E5) so mismatches are unrepresentable
        ...
```

---

## 8. Migration & Rollout Plan (`1 + 2 + 2 + 1 = 6 PRs`)

The legacy pipeline (`frontdoor.py`, `compiler.py`, `targets.py`, `ir/`, `lang/`, `cwl/`, `nextflow/`) remains
**frozen untouched** while the new `kernel/`, `diagnostics.py`, `std/`, `surface/`, `doors/`, and `driver/` packages
are built and verified alongside it, then removed in a single atomic cutover with zero file renames.

| Phase | PRs (6 total) | Scope | Exit Criteria |
|---|---|---|---|
| **1. Specification** | **1 PR** (docs) | `design_docs/kernel_spec.md` | Design review & approval |
| **2. Clean Kernel & Surface** | **2 PRs** | **PR 2A:** 4-file pure-stdlib `src/sophios/kernel/` (`abt`, `types`, `statics`, `dynamics`) + top-level pure-stdlib `src/sophios/diagnostics.py` + `tests/kernel/` (**zero YAML, zero I/O, zero legacy imports**).<br>**PR 2B:** `src/sophios/surface/` (`syntax`, `schema`, `wic`, `elaborate`, `python_api`) + coercion elaboration + round-trip | Structural Kernel suite (§4.2 layers 1–5): lowest-layer `refines`/exhaustiveness/literal laws, 1 test per `StaticError`/`E2xx`, type-directed Progress & Preservation, algebraic/trace laws, dual-model big-step vs small-step scheduler, `.wic`/Python round-trip |
| **3. Clean Doors & CI Proof** | **2 PRs** | **PR 3A:** `doors/protocols.py`, `doors/cwl/` (`importer`, `backdoor`), quarantined `doors/legacy/`, `std/` (`sophios.std`), `driver/`, and `tests/doors/test_cwl_corpus.py`.<br>**PR 3B:** `doors/nextflow/` (strict DSL2 `importer`, idiomatic `backdoor`, single-file compute pipeline) and `tests/doors/test_nextflow_corpus.py` | Strictly one-way conformance (`decode_B(Wire_out) ≈ dynamics` on deterministic POSIX fixtures in `tests/doors/`) + **CI green compiling and running `mm-workflows`, `image-workflows`, `nextflow_corpus`, and `cookbook` through `sophios.driver.compile` BEFORE Phase 4 deletes legacy code** |
| **4. Cutover & Cleanup** | **1 PR** | Add `runners/protocols.py` + `runners/{cwltool,toil,nextflow}.py` (re-exporting public runner API from `runners/__init__.py`); rewire `runtime/`, `sites/`, `compute.py`, `api/python/`, `cli.py`, `main.py` to `driver/` + `runners/` + `diagnostics.py`; move `sophios.api.python.tool_builder` to `sophios.api.python.legacy.tool_builder`; **delete legacy `frontdoor.py`, `compiler.py`, `targets.py`, `ir/`, `lang/`, `cwl/`, `nextflow/`** + dead-internal tests; retire `docs/dev/language_spec.md`, update `docs/wic-reference.md` & `docs/cookbook/` to `0.2.0`; update `pyproject.toml` layers; cut `0.8.0` | Full CI green (`mypy`, `lint-imports`, `autopep8`, `pytest`, corpus, `sites`, `compute`, `realtime`, `mm-workflows --generate_schemas`, pip-installed cookbook) |

### Architectural Guardrails (`import-linter`)
- `cli | api → sites | compute → runtime → driver | runners`
- `driver → surface | doors/* | std | kernel | diagnostics`
- `surface → {kernel, diagnostics}`, `doors/protocols → {kernel, diagnostics}`, `doors/legacy → {kernel, diagnostics, doors.protocols, surface.syntax}`, `doors/{cwl,nextflow} → {kernel, diagnostics, doors.protocols}`, `runners → diagnostics`
- **`kernel/` (4 files) and `diagnostics.py` are independent pure-stdlib Layer-0 leaves** (neither imports the other; zero `yaml`, `surface`, `doors`, `driver`, `runners`, or `contrib`).
- `doors/*` and `runners/` are independent peers; sibling doors (`legacy`, `cwl`, `nextflow`, future) never import each
  other; `doors/legacy` never imports `surface.wic`; `core ↛ contrib`.
