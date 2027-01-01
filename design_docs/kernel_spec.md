# Sophios Kernel Specification (`lang_version: 0.2.0`)

> Normative specification of what a Sophios `0.2.0` workflow means and what every door must satisfy.

## Motivation

Sophios began as a YAML authoring layer (`0.0.1`) compiled directly to CWL. That shortcut worked while CWL was the only
backend, because CWL itself acted as the middle end. With Nextflow as a peer target—and WDL, Flyte 2, and native Python
tasks ahead—mutating a CWL-shaped middle end forces duplicate type systems and engine-emulation shims across the
compiler.

We base the replacement on Robert Harper's
[*Practical Foundations for Programming Languages* (PFPL, 2nd ed.)](https://www.cs.cmu.edu/~rwh/pfpl/) and Guy Steele's
[*Growing a Language*](https://doi.org/10.1023/A:1010085415024) for three reasons:

1. **Eliminate structural bugs by construction.** Lexically bound Abstract Binding Trees, labeled products (`Record`),
   labeled sums (`Sum`), explicit dynamic boundaries (`Any` / `box` / `unbox`), and strict type equality (`τ₁ == τ₂`)
   make dependency cycles unrepresentable, eliminate untagged-union ambiguity, and keep surface coercions explicit.
2. **Make every backend an independent door.** The Kernel defines one pure executable reference semantics. Back doors
   conform one-way to that oracle and emit idiomatic target code without proprietary runtime wrappers.
3. **Keep the core small enough for one human to audit.** Front doors, back doors, and runners sit outside the Kernel so
   adding a target language edits no core code.

`v0.7.0` shipped only `0.0.1` workflows. Unshipped `0.1.0` is dropped (`0.0.1 → 0.2.0`), while existing `0.0.1`
workflows continue to run behind a quarantined legacy door.

---

## 1. The 4-Gate Steele Rubric

A construct belongs in the Kernel if and only if it passes all four gates; everything else lives in authoring surfaces,
language doors, runners, standard tools, or `Opaque`:

| Gate | Question | YES → Kernel | NO → Outside Kernel |
|---|---|---|---|
| **1. Graph necessity** | Must binding, typing, or scheduling see it? | `Type`, `call`, `case`, `guard`, `choose`, `tolerate`, `after`, `map`, `group_by`, `join`, `Needs` | Diagnostics, door/runner protocols, YAML syntax, helper tools (`locate`, `list_files`) |
| **2. Cross-family orthogonality** | Do ≥2 dataflow families share the semantic concept? | `File`/`Dir`, `List`, `Map`, `Record`, `Sum`, `Exec`/`Script`, `map`, `group_by`, `join` | Nextflow `Bag`, CWL `int`/`long` widths, `CommandLineBinding`, `cwl_subinterpreter` |
| **3. Irreducibility** | Would composing it lose a native target lowering or asymptotic complexity? | `map`, `case`, `guard`, `choose`, `tolerate`, `after`, `zip`, `product`, `flatten`, `group_by`, `join` | `concat`, `coalesce`, `drop_nulls`, `list_files`, CWL `scatterMethod`/`linkMerge` |
| **4. Target-independent meaning** | One exact semantics in §4 without naming a runner? | Pure terminating predicates, strict scalars, canonical `Sum`, order-preserving `map`, `tolerate`, code-point glob order | JS `$(...)` coercion, `cwltool` float stringification, locale-dependent glob sorting, Groovy closures |

---

## 2. Formal Abstract Syntax (ABT)

Following PFPL Ch. 1, the Kernel uses **Abstract Binding Trees (ABTs)** with lexical binding (`let`-telescopes and
explicit binders in `case`, `map`, and reserved `loop`). Value references are α-equivalent `Var`s; filenames, YAML
syntax, `step/port` paths, and global anchors do not exist in the Kernel.

### 2.1 Sorts & Core Types (`τ`)

Products are labeled `Record({fᵢ: τᵢ})` (`Unit := Record({})`). Sums are labeled `Sum({lᵢ: τᵢ})` (PFPL Ch. 11),
subsuming `Opt`, `Enum`, and surface unions.

```text
Sorts:
  x, y, s  ∈ Var      (lexically bound identifiers; α-equivalent; binder notation `x. e`)
  id, f, l ∈ Name     (step IDs, record fields, port names, sum labels — not binders)
  τ        ∈ Type     |  v ∈ Val  |  p ∈ Pred  |  t ∈ Task  |  e ∈ Expr  |  b ∈ Binding  |  W ∈ Workflow

Types τ ::=
  | Bool | Int | Float | String              -- strict scalars (no silent coercion)
  | File(fmt?, enc?, companions)             -- fmt: slash prefix ("image/tiff/ome"); enc: "gzip"|"bgzip"|"zstd"|None;
                                             -- companions: frozenset[str] of plain suffixes (e.g. {".bai"})
  | Dir(fmt? | of: τ?)                       -- directory format or homogeneous element type `of: τ`, not both
  | List(τ)                                  -- ordered homogeneous sequence
  | Map(τ)                                   -- string-keyed map
  | Record({f₁: τ₁, ..., fₙ: τₙ})            -- closed labeled product (distinct fields)
  | Sum({l₁: τ₁, ..., lₙ: τₙ})               -- closed labeled sum (n ≥ 1, distinct labels)
  | Any                                      -- PFPL Ch. 21 Dyn type (strict Any == Any; foreign Opaque boundaries)

Surface shorthands (elaborated to Record / Sum by front doors):
  Unit              :=  Record({})
  Opt(τ)            :=  Sum({Null: Unit, Some: τ})
  Enum(C₁, ..., Cₙ) :=  Sum({C₁: Unit, ..., Cₙ: Unit})
  τ₁ | ... | τₙ     :=  Sum({l₁: τ₁, ..., lₙ: τₙ})
```

### 2.2 Canonical Values (`v`) & Predicates (`p`)

`Int` is exact mathematical `ℤ` in the Kernel; `Float` is finite IEEE-754 binary64.

```text
Val v ::=
  | true | false | n ∈ ℤ | r ∈ ℝ₆₄ (finite IEEE-754 binary64) | s ∈ Str
  | FileVal(loc: str, fmt?, enc?, companions: {suffix: FileVal})
  | DirVal(loc: str, fmt?)
  | [v₁, ..., vₙ]                            -- List
  | MapVal({k₁: v₁, ..., kₙ: vₙ})            -- Map
  | RecordVal({f₁: v₁, ..., fₙ: vₙ})         -- Record  (unit := RecordVal({}))
  | Inj(l, v)                                -- Sum value (exact tag `l` + payload `v`)
  | DynVal(v)                                -- PFPL Ch. 21 Dyn value

Pred p ::=                                   -- pure, terminating; used in guard / choose / loop.until
  | lit(v) | var(x) | field(p, f) | index(p₁, p₂)
  | len(p) | has(p₁, p₂)                     -- List/Map length (`Int`); Map key test (`Bool`)
  | is_tag(p, l)                             -- exact Sum label test
  | not(p) | and(p₁, p₂) | or(p₁, p₂)
  | cmp(op, p₁, p₂)                          -- op ∈ {==, !=, <, <=, >, >=}
```

### 2.3 Tasks (`t`) & Execution Needs (`Needs`)

`container` is a first-class field on `Exec`/`Script`/`Tool` (never `image`, which collides with imaging workflows).
`Needs` stores hardware/scheduler requirements only (`Bytes` and `Seconds` internally); task `env` bindings live
directly on `Exec` and `Script` alongside `stage`.
`gpu_runtime` and `gpu_capability` are optional uninterpreted scheduler strings (a blank is not a value) that
dynamics does not read: a door with a native spelling lowers them, and a door without one emits a NOTE and still
lowers `gpus`.

```text
Needs ::= { cores: Int?, memory: Bytes?, disk: Bytes?, gpus: Int?, time: Seconds?,
            network: Bool?, gpu_runtime: String?, gpu_capability: String? }

PortRef ::= (port: Name, field: Name?)       -- port or enclosing word binder; Record field, runtime.{cores,memory},
                                             -- File/Dir .basename (POSIX), or File .{nameroot,nameext} (splitext of basename)
Word    ::= Lit(str) | Hole(PortRef) | Join([Lit | Hole, ...])
          | Flag(src: PortRef, words: [Word])               -- Bool or Opt(Bool): emits words iff true / Some(true)
          | OptWord(src: PortRef, x. words: [Word])         -- Opt(τ): fresh binder x : τ (shadowing/reuse -> E202)
          | RepeatWord(src: PortRef, x. words: [Word])      -- List(τ): fresh binder x : τ (shadowing/reuse -> E202)
Stage   ::= StageInput(port: Name, as_name: Template, writable: Bool)
          | StageText(name: Template, content: Template)
          | StageData(port: Name, as_name: Template)
            -- pure-data inbound dual of ReadCapture: raw UTF-8 for String, canonical JSON otherwise; rejects File/Dir
Capture ::= Glob(Template) | Path(Template) | Stdout | Stderr | Read(Template | Stdout | Stderr)
ExecCmd ::= Command(program: Word, args: [Word], container: ContainerRef?)
          | Entrypoint(container: ContainerRef, args: [Word])
            -- invokes the container image's ENTRYPOINT with args; container required by construction

Task t ::=
  | Exec(name, inputs: [(kᵢ, τᵢ, defᵢ?)], outputs: [(oⱼ, τⱼ, Captureⱼ)],
         cmd: ExecCmd, stdin: PortRef?, stdout: Template?, stderr: Template?,
         env: [(str, Template)], stage: [Stage], needs: Needs, labels: frozenset[Label], secrets: frozenset[Name])
         -- direct argv execution (no shell); `secrets` are env var names injected at runtime without hitting disk
  | Script(name, inputs, outputs, interp: [str], body: str, container: ContainerRef?,
           args: [Word], stdin: PortRef?, stdout: Template?, stderr: Template?,
           env: [(str, Template)], stage: [Stage], needs: Needs, labels, secrets: frozenset[Name])
         -- raw script text (no template interpolation; pass values via args/env/stage/stdin); default interp ["bash", "-euo", "pipefail"]
  | Opaque(name, dialect: str, payload: Any, inputs, outputs: [(oⱼ, τⱼ)], container: ContainerRef?, needs, labels)
         -- foreign payload opaque to the Kernel; typed boundary so DAG still checks
  | Code(name, runtime: str, fn_ref: str, inputs, outputs: [(oⱼ, τⱼ)], container: ContainerRef?, needs, labels, secrets: frozenset[Name])
         -- Python `@task` / `.wic` `python: pkg.mod.fn`, lowered to a portable `Script` via `StageData` / `ReadCapture` / `GlobCapture`
```

### 2.4 Expressions (`e`), Erasable `StepMeta`, & Workflows (`W`)

`StepMeta` (`{id, labels, origin, title}`) is erasable metadata with no effect on typing or evaluation (`origin` is an
opaque front-door handle; `labels` route scheduling; `title` carries optional display text for drawings). Both
`tolerate` and `after` are first-class ABT expressions (`after` references bound `Var`s, preserving α-equivalence).

```text
FailureCodes ::= frozenset[int]              -- explicit, non-empty set of non-zero exit codes
StepMeta     ::= { id: Name, labels: frozenset[Label], origin: object?, title: str? }

Expr e ::=
  -- Values, products, sums, & explicit boundary coercions (9)
  | var(x)
  | lit(v, of?: τ)                                        -- `of` supplies expected type (e.g. empty MapVal({}))
  | record({f₁ = e₁, ..., fₙ = eₙ})
  | field(e, f)
  | list([e₁, ..., eₙ], of: τ)                            -- explicit element type τ (handles empty list([]))
  | inj(l: Name, e, as_type: Sum)                         -- labeled Sum introduction
  | widen(e, to_type: τ)                                  -- erasable File/Dir metadata refinement
  | box(e)                                                -- τ -> Any (total, erased on wire)
  | unbox(e, to_type: τ)                                  -- Any -> τ (checked in dynamics)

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
| `concat(a, b)` | `flatten(list([a, b], of: List(τ)))` |
| `coalesce(a, b)` | `case(a, { Some(x) => var(x), Null(_) => b })` |
| `drop_nulls: true` | `flatten(map(x. case(x, { Some(v) => list([v], of: τ), Null(_) => list([], of: τ) }), over: xs))` |
| Lockstep / cross-product scatter | `map(p. call(T, {a: field(p, _0), b: field(p, _1)}), over: zip/product(a, b))` |
| Nested scatter | `map(x. map(y. call(T, {a: x, b: y}), over: b), over: a)` |
| Per-item tolerance | `map(x. tolerate(codes, call(T, x)), over: xs)` (`List(Opt(τ))`) |
| Step with both `when:` and `on_failure: tolerate` | `case(guard(p, record({})), { Some(_) => tolerate(codes, call(T, args)), Null(_) => inj(Null, record({})) })` (`Opt(τ)`) |

---

## 3. Formal Statics & Surface Coercion Elaboration

### 3.1 Core Kernel Statics — Strict Type Equality (`τ₁ == τ₂`)

Core Kernel typing checks exact structural equality `τ₁ == τ₂` (`Any == Any`). The sole compatibility relation is
`File`/`Dir` metadata refinement `refines(τ₁, τ₂)`, used by `T-Widen`:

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

- **Predicates (`Γ ⊢ p : τ`):** `not`/`and`/`or` require `Bool`; `==`/`!=` require matching scalars (`Bool`, `Int`,
  `Float`, `String`) or `Enum`; `<`/`<=`/`>`/`>=` require matching `Int` or `Float`; `index`
  indexes `List(τ)` by `Int` or `Map(τ)` by `String`; `len(p)` takes `List(τ)` or `Map(τ)` ⇒ `Int`;
  `has(p₁, p₂)` takes `Map(τ)` and `String` ⇒ `Bool`; `is_tag(p, l)` checks `l ∈ dom(Sum)` ⇒ `Bool`. Surface `x == null`
  / `x != null` on `Opt(τ)` elaborates to `is_tag(x, Null)` / `not(is_tag(x, Null))`.
- **Workflow well-formedness (`⊢ W ok`):** Distinct input/output names, unique `meta.id`, each `let yᵢ = eᵢ` typed under
  prior bindings (acyclic by construction). Cross-workflow call cycles are rejected at load time (`E102`).

### 3.2 Surface Coercion Elaboration

Following PFPL Ch. 24.4, surface conveniences elaborate into explicit Core ABT nodes checked by the equality-based
Kernel:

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
| `e : τ` into an `Opaque` input port of type `Any` | `box(e)` (`0.2.0` never inserts `unbox`; legacy `0.0.1` inserts `unbox` for untyped edges) |

- **Bidirectional YAML literal checking:** `v ⇐ Opt(τ)` maps `null` to `Null` and non-null values to `Some`;
  `v ⇐ Enum(...)` matches a declared label; `v ⇐ (τ₁ | ... | τₖ)` requires a unique matching arm (0 or ≥2 matches ⇒
  `E203`).
- **Non-coercions:** `Enum` does not coerce to/from `String`; `Int` does not coerce to/from `Float`; `τ` does not wrap
  into `List(τ)`; `Opt(τ)` does not unwrap to `τ` (use `match` or `drop_nulls`).

---

## 4. Formal Dynamics & Reference Oracle

### 4.1 Invariants & Evaluation Rules (`ρ ⊢ e ⇓ Ok(v) | Fail(err)`)

Kernel evaluation yields either `Ok(v)` or one of three failure variants: `TaskFailed(step_id, exit_code)` (non-zero
exit), `CaptureFailed(step_id, output_name)` (exit 0 with invalid capture), or `EvalError(reason)` (pure evaluation
failure: out-of-bounds index, missing map key, zip length mismatch, target integer overflow, or `unbox` type mismatch).

- **Schedule invariance (Property P):** On `Ok`, deterministic tasks yield a unique output across all valid topological
  schedules. On uncaught `Fail`, every schedule fails from a genuinely failing node and runs no step past a failed data
  or `after` dependency.
- **Static step tree (Property S):** The set of step definitions in `W` is finite and known before execution.
- **Eager `let`-telescope:** Every `let xᵢ = eᵢ` runs in order even if `xᵢ` is unread; any uncaught `Fail` aborts the
  workflow.
- **Erasure:** `StepMeta` and `widen(e, _)` erase (`eval(widen(e, _)) = eval(e)`).
- **`box` / `unbox`:** `box(e)` wraps `Ok(v)` into `Ok(DynVal(v))`; `unbox(e, τ)` checks `v : τ` ⇒ `Ok(v)` or
  `Fail(EvalError)`.
- **Predicates:** Pure and terminating; `and`/`or` short-circuit left-to-right; `Int` compares exact integers; `Float`
  compares IEEE-754 numeric values (`-0.0 == 0.0` is `true`, `-0.0 < 0.0` is `false`).
- **`call(t, args)`:** Evaluates args and executes `t` in an isolated workdir (colliding `Stage` paths fail loudly;
  unnamed `Stdout`/`Stderr` use basenames `stdout`/`stderr`):
  - `exit_code == 0` with valid captures ⇒ `Ok(RecordVal(outputs))`:
    - `Glob` into `List` sorts by UTF-8 byte / Unicode code-point order of relative POSIX path (`[]` if 0 matches).
    - Single `File`/`Dir` requires 1 match (0 or ≥2 ⇒ `CaptureFailed`).
    - `Opt(File)`/`Opt(Dir)`: 0 matches ⇒ `Inj(Null, unit)`, 1 ⇒ `Inj(Some, v)`, ≥2 ⇒ `CaptureFailed`.
    - `Stdout`/`Stderr` capture a `File`; `Read` reads UTF-8 text (≤ 64 KiB) into `String` (raw) or any non-path data type via strict JSON decoding (else `CaptureFailed`).
  - `exit_code != 0` ⇒ `Fail(TaskFailed(step_id, exit_code))`.
- **`tolerate(codes, e)`:** Catches only `TaskFailed(exit_code)` with `exit_code ∈ codes` (never `CaptureFailed` or
  `EvalError`), discards partial outputs, returns `Ok(Inj(Null, unit))`, lets downstream `after` run, and lifts under
  `map` to `List(Opt(τ))`.
- **`guard(p, e)`:** `p ⇓ Ok(false)` ⇒ `Ok(Inj(Null, unit))` without running `e`; `p ⇓ Ok(true)` and `e ⇓ Ok(v)` ⇒
  `Ok(Inj(Some, v))`; any `Fail` propagates directly.
- **`case` / `choose`:** `case` binds the matched `Inj` payload and evaluates only that arm; `choose` evaluates only the
  first true branch (else default).
- **`map`:** Binds each input element and evaluates independently in index order.
- **Combinators & sequencing:** `zip` requires equal lengths; `product` is lexicographic (`e₁`-outer); `group_by`
  preserves first-seen key and item order; `join` is inner join (`e₁`-outer, `e₂`-inner); `after` waits for all deps to
  settle `Ok`; reserved `loop` iterates up to `max` times until `p(s)` holds.
- **Observable equivalence (`v₁ ≈ v₂`):** Scalars compare by `==`; `Inj` by tag and payload `≈`; `FileVal` by basename,
  SHA-256 content, and companion map (ignoring host path/mtime/symlink); `DirVal` by sorted relative POSIX tree of
  directories and file SHA-256s; collections structurally (order-preserving on `List`).

### 4.2 Sovereign Reference Oracle

`kernel/dynamics.py` is the reference oracle: a pure evaluator over an abstract `TaskExecutor`. Back doors conform to it
one way, and a mismatch blames the back door.

---

## 5. Door Laws & One-Way Conformance

Layer-0 (`kernel/` and `diagnostics.py`) sits below independent peer doors (`surface/`, `doors/*`, `runners/*`),
coordinated by `driver/`. Sibling doors do not import each other, and adding a door edits no core code.

- **Closed capability table:** Every back door `B` declares a total capability table over every Kernel construct. Each
  entry either lowers to standard target code (no proprietary runtime wrappers) or refuses at Stage 3 (`E303`) with an
  actionable `fix`. `Needs.gpu_runtime` and `Needs.gpu_capability` are not a refusal: a door without a native spelling
  emits a NOTE and still lowers `gpus`. Foreign `Opaque(dialect)` runs verbatim on its native target and refuses
  (`E301`) on other targets. Reserved `0.9.0` constructs (`Code`, `loop`) refuse with `E302`.
- **Representation injectivity (`B.check_type(τ)`):** Back door `B` accepts `τ` iff it has an injective native wire
  encoding `encode_B : Val(τ) ⇀ Wire_B` with partial inverse `decode_B` (`decode_B(encode_B(v)) ≈ v`) on `B`'s
  representable domain. Non-injective types refuse uniformly with `E303`.
- **One-way target soundness:** For every `⊢ W ok`, back door `B`, and agreeing leaf task executor `E`, `B.compile(W)`
  returns either an artifact or Stage 3 diagnostics; running that artifact on `encode_B(I)` either produces
  `decode_B(Wire_out) ≈ dynamics(W, I, E)` or fails loudly with `E504` if an integer exceeds `B`'s exact integer domain:

```text
       (W, I)  ─────────── dynamics ───────────►  O
         │                                        │
    encode_B (injective)                   ≈  (decode_B ∘ encode_B ≈ id)
         ▼                                        ▲
  B.compile(W), encode_B(I) ─── run_B ───►  Wire_out ── decode_B
```

- **Runner settings (`RunPolicy`):** Artifact-changing settings (`container`, `needs`, `tolerate`, `after`) go through
  back doors. Runner-behavior settings (`retries`, `max_parallel`, `after_failure: "stop" | "finish_running"`) are
  answered totally by each runner in one place (`answer_policy`): a setting becomes the runner's flags or, on Nextflow,
  lines of its `nextflow.config`, or the run is refused with `E403`. Two values of a setting never give a runner the
  same thing unless it refuses one of them.

---

## 6. Authoring Surfaces (`0.2.0`)

### 6.1 `0.2.0` `.wic` (YAML 1.2)

- **Root dispatch:** `workflow:` or `tool:` identifies `0.2.0`; legacy `steps:`/`wic:`-root files (`0.0.1`) route to the
  quarantined legacy door. `0.2.0` may call `0.0.1`/`.cwl`/`.nf` targets; `0.0.1 → 0.2.0` is `E207`.
- **Three YAML tags (on scalars only):** `!& name` (lexical data binder), `!* name` (bound data reference or
  `!* rec.field`), `!ii value` (optional explicit literal; plain YAML values are literals). On a `File` or `Dir` port,
  a path (`!ii data/note.txt`, or the bare path) is that file or folder, found from the folder of the `.wic` file.
  A value lives in one place. A folder written in place on an input a tool writes into, such as `outDir: results`,
  stays `Lit(DirVal(name))` in the kernel, with its name as written (it is not found from the folder of the `.wic`
  file). Only the CWL run path, where the job is built, also names it in the job, because cwltool and Toil make an
  output folder only when the job names it; on Nextflow the step makes it in its own work folder.
- **Loops (`each:`):** `each:` reads like `in:`: the name on the left is one item of the list on the right (`!* list`).
  An item whose name is an input port of what the step runs goes into that port (the same port in `in:` is `E202`);
  any other name is used under `in:` or `when:`. Names side by side walk together (`zip`); an `each:` inside the
  `each:` is the nested loop, grouped per item of the outer one; `drop_nulls: true` inside the block (one list only)
  filters `List(Opt(τ)) → List(τ)`, so no input port is named `each` or `drop_nulls` (`E102`). Item names belong
  to their step, so two steps may use the same one; within a step
  each is named once (`E202`). Other names are workflow-wide: reusing a binder raises `E202` (no shadowing), and steps
  are lexically ordered in YAML order (forward references raise `E201`). Under `each:`, `out:` binds the lifted `List`
  (`List(Opt(τ))` with `on_failure: tolerate`, default `{1}`).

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
type_atom    = "Bool" | "Int" | "Float" | "String" | "Unit" | "Any"
             | "File" [ "(" fmt_path [ "," "enc=" enc ] [ "," "companions=" str_list ] ")" ]
             | "Dir"  [ "(" ( fmt_path | "of=" type_expr ) ")" ]
             | ( "List" | "Map" | "Opt" ) "(" type_expr ")"
             | "Enum" "(" ident { "," ident } ")"
             | "Record" "(" ident ":" type_expr { "," ident ":" type_expr } ")"
             | "Sum" "(" ident ":" type_expr { "," ident ":" type_expr } ")" ;
port_decl    = type_expr [ "=" yaml_literal ] ;
out_decl     = type_expr "=" ( "glob" "(" string ")" | "path" "(" string ")"
                             | "stdout" | "stderr"
                             | "read" "(" ( string | "stdout" | "stderr" ) ")" ) ;
quantity     = number ( "B" | "KB" | "MB" | "GB" | "TB"          (* decimal SI: 10^3..10^12 *)
                      | "KiB" | "MiB" | "GiB" | "TiB"            (* binary IEC: 2^10..2^40 *)
                      | "s" | "m" | "h" | "d" ) ;

cmd_tpl      = { cmd_word } ;                                    (* whitespace-separated words, no shell; "{{" / "}}" escape *)
cmd_word     = { cmd_lit_char | cmd_hole | string } ;            (* adjacent atoms merge into Join; string is pure literal (no holes) *)
cmd_hole     = "{" ( ident [ "." ident ] [ ":" cmd_tpl ] | "runtime." ( "cores" | "memory" ) ) "}" ;

pred         = pred_or ;
pred_or      = pred_and { "or" pred_and } ;
pred_and     = pred_not { "and" pred_not } ;
pred_not     = "not" pred_not | pred_cmp ;
pred_cmp     = pred_atom [ ( "==" | "!=" | "<" | "<=" | ">" | ">=" ) pred_atom ] ;
pred_atom    = number | string | "true" | "false" | "null" | "." ident   (* "." ident = Enum label *)
             | "len" "(" pred ")" | "has" "(" pred "," pred ")"
             | ident { "." ident | "[" pred "]" } | "(" pred ")" ;
```

- **Union labels:** Each arm of `τ₁ | ... | τₙ` takes its top-level constructor name (`Bool`, `Int`, `Float`, `String`,
  `Unit`, `File`, `Dir`, `List`, `Map`, `Opt`, `Enum`, `Record`, `Sum`); duplicate constructor labels raise `E102`.
  A literal `{L: x}`, with `L` an arm label, is arm `L`. A plain literal is asked of the arms other than `File` and
  `Dir` first, and of `File` and `Dir` only when none of those takes it; two arms of the same group taking it is
  `E203`. So against `String | File`, `hello` is a `String` and `{File: hello}` a `File`. Writers write an arm's
  value plainly only when this rule reads it back as that arm, else as `{L: x}`.
- **Output captures:** `= stdout`/`= stderr` capture a `File`; `= path("...")` captures `File`, `Dir`, `Opt(File)`, or
  `Opt(Dir)`; `<Type> = read(stdout|stderr|"path")` captures `Read` for any non-path type (`String` raw UTF-8;
  `Int`/`Float`/`Bool`/`List`/`Map`/`Record`/`Opt`/`Enum`/`Sum` strict JSON); `String = stdout` without `read(...)` is
  `E203`.
- **Tool fields (`script:`, `args:`, `env:`, `stage:`):** `script:` holds raw script text (no `{port}` interpolation or
  `{{}}` escaping); pass inputs via `args:` (same `Word` grammar as `command:`, passed as `$1`, `$2`, …), `stdin:`,
  `stdout:`, `stderr:`, top-level `env:` (`needs:` is hardware/scheduler only), or `stage:`. `script:` accepts
  either a plain string (`interp` defaults to `["bash", "-euo", "pipefail"]`) or `{ interp, body }` where `interp: bash`
  expands to `["bash", "-euo", "pipefail"]`, any other string `s` expands to `[s]`, and a list `[...]` is kept verbatim.
  `stage:` uses `as:` in both forms (`{ input: port, as: "...", writable?: bool }` and `{ text: "...", as: "..." }`).
- **Step forms & metadata (`title:`, `out:`):** Every step may carry optional `title: <text>` (`StepMeta.title`; in
  `0.0.1` imports, `wic: graphviz: label` populates `title`, converting `\n` to a newline), `when:`, `each:`,
  `on_failure:`, `after:`, and `labels:`. Beside `run:`, `match:`, and `choose:`, a step may invoke Kernel collection
  or dynamic operators directly (`flatten: !* xs`, `zip: [!* a, !* b]`, `product: [!* a, !* b]`,
  `group_by: { over: !* rows, key: id }`, `join: { left: !* a, right: !* b, on: [lk, rk] | id }`, `box: !* x`,
  `unbox: { value: !* x, as: Type }`), binding whole-step results with `out: !& v` (or `out: { port: !& v }` for
  `Record`-returning steps).
- **What a step runs (`run:`):** `run:` holds the name or path of its target, or the target's whole `tool:` or
  `workflow:` document written in place. The ending of a reference decides what it names, never what is on disk:
  `x.cwl` is CWL, `x.nf` or `x.nf#NAME` is Nextflow, and anything else is native, the file `x.wic` (so `tools/tidy.v2`
  is `tools/tidy.v2.wic`; `tidy.wic` written in full is the same file). A native reference is written without `.wic`.
  A document in place is validated and elaborated exactly as a file of its own
  would be, and its names are its own. So one `.wic` text can hold a workflow together with every tool and
  sub-workflow it calls and load with no registry and no files beside it.
- **Branching (`match:`, `choose:`):** A match is keyed by the cases of the type it matches: an Enum's own members,
  `Some` and `Null` for an optional value, `File` and `Dir` for a value that is one or the other, and the cases of a
  declared `Sum`. A string is never a key. In `.wic` a case is written by its label (`Fast`, `Some`, `File`,
  `circle`); one check, that the key is a label of the matched type, covers every kind (`E205`). A `match:` case
  names only what runs (`{ run: tool }`), or is a plain value, or is `null` for nothing. `choose:` is a flat list of guarded arms
  `{ when: pred, run: tool }` or `{ when: pred, then: val }` ending with a mandatory `{ else: { run: tool } | val }`
  arm, and `then:`/`else:` may be `null` the same way. `in:`, `each:` and `when:` sit on the step and reach every case:
  a port in `in:` goes to each case that has it, and is refused (`E203`) only when none has it. Under the step's `in:`
  the matched name means, in each case, what that case carries (`!* x` in the `Some` case of an `Opt(File)` is the
  file); in a case that carries nothing (an `Enum` case, `Null`) it keeps its own meaning. A `null` case beside
  cases that run or give `τ` makes the result `Opt(τ)`.
- **Command holes:** `{port}` is `Hole(port)` (adjacent text merges into `Join`; `File`/`Dir` supports `.basename`,
  `File` supports `.nameroot`/`.nameext`); `{port: words}` is `Flag` on `Bool`/`Opt(Bool)` (emitted iff `true` /
  `Some(true)`), `OptWord` on `Opt(τ)` and `RepeatWord` on `List(τ)`; inside it the port's own name means the value
  (`{label: --label {label}}`) or the one item (`{tags: --tag {tags}}`). Other types ⇒ `E203`.

- **Writing back:** Whatever workflow Sophios reads (a `.wic` file in either format, a CWL file, a Nextflow process),
  it writes as a current `.wic` file that reads back to the same workflow, or refuses with `E301` and names the part
  the current format cannot say. `sophios import` is this path. The law is one round-trip property: for every kernel
  workflow a reader makes from the repository's fixtures and tutorials, writing it and reading it back gives the same
  meaning (observable equivalence on the kernel evaluator with generated inputs, or the same interface and
  alpha-equivalence where evaluation needs real tools). A reader makes the shape the language already says for each
  meaning, so the writer has no case of its own for any reader. `docs/old-format.md` lists the parts of the old format
  the current one cannot say.

```yaml
tool: fastqc
container: biocontainers/fastqc:0.12.1
needs: { cores: 4, memory: 4 GiB, time: 30 m }
labels: [high_cpu]
inputs:
  reads: File(bio/fastq)
  quiet: Bool = false
outputs:
  report: File(report/html) = glob("*.html")
command: "fastqc -t {runtime.cores} {quiet: --quiet} {reads}"
```

```yaml
workflow: greet_many
inputs:
  names: List(String)
  mode:  Enum(Fast, Accurate)
steps:
  make:
    run: touch
    each: { filename: !* names }
    out: { file: !& files }           # List(Opt(File))
    on_failure: tolerate              # defaults to exit code {1}
  show:
    run: cat                          # std/cat.wic declares: stdout: String = read(stdout)
    each: { file: !* files, drop_nulls: true }
    out: { stdout: !& shown }         # List(String)
  align:
    match:
      on: !* mode
      cases:
        Fast:     { run: quick_align }
        Accurate: { run: deep_align }
    in:  { reads: !* shown }
    out: { bam: !& aligned }
outputs:
  out: !* aligned
```

### 6.2 Python API (1-to-1 with `.wic`)

`sophios.api.python` exports `{Workflow, Step, Tool, Inputs, Outputs, stdout, stderr, path, glob, read, Needs, Stage, StageText, Runtime}`, `sophios.api.python.types` exports pure data types (`Bool`, `Int`, `Float`, `String`, `File`, `Dir`, `List`, `Map`, `Opt`, `Record`, `Sum`, `Enum`, `Unit`, `Any`, `symbol`, `Some`, `Null`), and `sophios.api.python.legacy` quarantines the CWL v1.2 `CommandLineTool` builder (bridging into `0.2.0` explicitly via `Tool.from_clt(clt)`). Every Python call is one `.wic` key, and the name always comes first. A `Tool` or `Workflow` is never called: `Step("name", target)` runs one, and a step is immutable. `.bind(port=value)` gives a port a value (bound again, the last value wins; an unknown port is `E203`), with eager bidirectional checking (`File`/`Dir` ports take a handle or a `Path`, written in place as `!ii path`, `Enum` ports require typed `Enum` symbols, `None` is refused in favor of omitting the port or passing `Null`, and `bool()` on a symbolic value raises `E206`). `.each(port=list)` runs the step once per item (`each:`): lists named in one call walk together, a second `.each` nests inside the first, `drop_nulls=True` skips absent items, and a name that is not a port only names the item. `.when(condition)` guards the step. `Step.match("name", value, {Mode.Fast: quick, ...})`: a match is keyed by the cases of the type it matches: an Enum's own members, `Some` and `Null` for an optional value, `File` and `Dir` for a value that is one or the other, and the cases of a declared `Sum`. A string is never a key (`E205`). A branch of `Null` (`types.Null`) is the case where nothing runs (bare `None` is refused with `E203`), and binding the matched value gives each case what it carries; `Step.choose("name", (condition, tool), ..., default=tool)` selects by conditions (also accepting `Null` and refusing `None`); `.bind`, `.each` and `.when` after either reach every branch that has the port. `Step.flatten`, `Step.product`, `Step.group_by`, `Step.join`, `Step.box`, and `Step.unbox` take the step's name first (`.wic` also offers a standalone `zip:` step; in Python, lockstep `.each(...)` zips lists directly). Any value a step takes can be a function of the item: a Python function that Sophios calls once, when it builds the step, with a placeholder for the item. What it returns becomes part of the `.wic`. One function resolves every value slot (a handle, a constant, a `Path`, or a function of the items in scope) in `.bind`, `.each`, `.when`, `Step.group_by(key=...)`, `Step.join(on=...)`, `port.opt` and `port.repeat`: it gets the items by position, a wrong count is `E102`, and no parameter name is ever read, so every name written to `.wic` comes from a port or from `each`. `.each(row=grid).each(msg=lambda r: r)` writes `each: {row: !* grid, each: {msg: !* row}}`; `Step.group_by(..., key=lambda r: r.id)` writes `key: id`, and `Step.join(..., on=lambda a, b: (a.id, b.sample))` writes `on: [id, sample]`; a `key=` or `on=` that returns anything but a field of the row is `E203`. A lambda's parameter never repeats a name given to `.each` (a convention, not a check). Tool outputs pass typed captures directly into `Outputs(...)`: `stdout` / `stdout("counts.txt")`, `stderr` / `stderr("err.log")`, `glob("*.bam", List(File))`, `path("out/cfg.json")` / `path(inp.out_dir, Dir)`, and `read(stdout)` / `read(stdout, Int)`. `Workflow("name", steps=[...])` works out its inputs (the declared inputs its steps read, each handle carrying its own declaration, plus each required port a step leaves unbound, under the port's name; two steps leaving one name unbound is `E202`) and its outputs (every step output no step reads) when `inputs=` or `outputs=` is not given, and `.write()` writes both explicitly.

`Tool.write(path=None, *, convert=False)` and `Workflow.write(path=None, *, convert=False)` return the canonical `.wic` text (also writing it when `path` is given) without converting references unless `convert=True`. `Tool.emit(target)` lowers a single tool through the CWL or Nextflow back door into an `Artifact` with `.write(out_dir)`, matching `Workflow.compile(target=...).write(out_dir)`. A step holds in place, in `run:`, a `Tool` or `Workflow` built in Python, and names by its reference, as given, one read from a file (`Tool.load`, `Workflow.load`, or `from_wic` of a file), a native `.wic` file without its ending. So the text reads back as the same workflow wherever those references resolve. `write(convert=True)` also converts every piece read from a file to `.wic` and writes it in place; it fails with `E301`, naming the piece, when one cannot be converted or does not load back with the same inputs and output types. A `Tool` or `Workflow` that was only loaded has no `.wic` text of its own, so writing it takes `convert=True`. One `Step` may be used by several workflows; reading both `.output` and `.outputs.<port>` of a step in one workflow is `E102`.

```python
from sophios.api.python import Inputs, Needs, Outputs, Runtime, Step, Tool, Workflow, glob
from sophios.api.python.types import Bool, Enum, File, List, symbol

class Mode(Enum):
    Fast = symbol()
    Accurate = symbol()

inp = Inputs(reads=File("bio/fastq"), mode=Mode(default=Mode.Fast), quiet=Bool(default=False))
out = Outputs(report=glob("*.html", File("report/html")))

fastqc = Tool(
    "fastqc",
    inputs=inp,
    outputs=out,
    command=["fastqc", "-t", Runtime.cores, inp.quiet.flag("--quiet"), inp.reads],
    container="biocontainers/fastqc:0.12.1",
    needs=Needs(cores=4, memory="4 GiB", time="30 m"),
)

wf_in = Inputs(reads=List(File("bio/fastq")), mode=Mode)
qc = Step("qc", fastqc, title="Quality\nControl").each(reads=wf_in.reads).bind(mode=wf_in.mode)
wf = Workflow("qc_pipeline", steps=[qc])
```

---

## 7. Five-Stage Diagnostics (`E1xx`–`E5xx`)

Diagnostics are organized into five strict stages—`1` `syntax` (`E1xx`), `2` `static` (`E2xx`), `3` `target` (`E3xx`),
`4` `preflight` (`E4xx`), and `5` `run` (`E5xx`). Stage `k` collects all diagnostics in stage `k` and stops before
`k+1`. Every `ERROR` requires a non-empty `fix`, and lower-layer failures preserve verbatim `upstream` text. The
authoritative code list and dataclass live in `src/sophios/diagnostics.py`.
