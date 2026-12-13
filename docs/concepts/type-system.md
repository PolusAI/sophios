# The Type System

Sophios uses **strict structural type equality** (`τ₁ == τ₂` in `src/sophios/kernel/types.py`) with zero silent scalar coercions and zero untagged-union ambiguity. Every type mismatch is caught statically at Stage 2 (`E203`) before any target files are written or containers pulled.

---

## Complete type grammar

```text
τ ::= Bool | Int | Float | String              strict scalars (no silent Int <-> Float or Str coercion)
    | File(fmt?, enc?, companions)             hierarchical format, compression, sidecar suffixes
    | Dir(fmt? | of: τ?)                       directory format OR homogeneous element type (not both)
    | List(τ)                                  ordered homogeneous sequence
    | Map(τ)                                   string-keyed homogeneous dictionary
    | Record({f₁: τ₁, ..., fₙ: τₙ})            closed labeled product   (Unit := Record({}))
    | Sum({l₁: τ₁, ..., lₙ: τₙ})               closed labeled sum (n >= 1, distinct labels)
    | Any                                      explicit dynamic boundary (box / unbox)

Surface shorthands (elaborated directly to Record / Sum):
  Unit               :=  Record({})
  Opt(τ)             :=  Sum({Null: Unit, Some: τ})
  Enum(C₁, ..., Cₙ)  :=  Sum({C₁: Unit, ..., Cₙ: Unit})
  τ₁ | ... | τₙ      :=  Sum({l₁: τ₁, ..., lₙ: τₙ})    (distinct type-word labels)
```

---

## Strict scalars (no silent coercion)

- **`Bool`:** `true` / `false`. Python `True`/`False` are **not** accepted for `Int` ports (unlike Python's `isinstance(True, int)` quirk).
- **`Int`:** Exact mathematical integer in the Kernel; CWL enforces 53-bit IEEE-754 exact bounds (`±(2^53 - 1)`) and Nextflow enforces 64-bit signed Long bounds (`±(2^63 - 1)`), rejecting out-of-range literals with `E303`.
- **`Float`:** Finite IEEE-754 binary64 (`NaN` and `±Inf` are rejected statically with `E203`). An `Int` is **not** silently coerced to `Float`.
- **`String`:** UTF-8 text. Never silently coerced to `File`, `Int`, or `Enum`.

---

## `File` and `Dir` contracts

Files and directories carry first-class metadata in the type itself:

| Feature | Example | Checking rule |
|---|---|---|
| Hierarchical format | `File(image/tiff/ome)` | Prefix match: `File(image/tiff/ome)` satisfies `File(image/tiff)` and bare `File`; `File(image/png)` fails (`E203`). |
| Encoding | `File(bio/fastq, enc=gzip)` | Exact match (`gzip`, `bgzip`, `zstd`, or unencoded). |
| Companions | `File(bio/bam, companions=[.bai])` | Producer must supply at least every companion suffix the consumer requires. |
| Directory element type | `Dir(of=File(image/tiff))` | Distinguishes typed asset directories from untyped `Dir`. Mutually exclusive with `Dir(format)`. |

---

## Products (`Record`) and tagged sums (`Sum`, `Opt`, `Enum`, unions)

### Closed `Record`

A `Record` declares an exact, closed set of named fields:

```yaml
samples: 'List(Record(id: String, reads: File, lane: Int))'
```

- Missing or unexpected fields in a literal fail with `E203`.
- Accessing a non-existent field (`sample.typo`) fails statically at authoring time (`AttributeError` in Python, `E203` in `.wic`).
- `Unit` is simply the empty record `Record({})`.

### Closed `Sum` (and why there are no untagged unions)

Untagged unions (such as CWL's `[File, string]` where both serialize as JSON strings) create subtle ambiguity across engines. In Sophios, every variant type is a **tagged `Sum`**:

- **`Opt(T)`** is `Sum(Null=Unit, Some=T)`. In Python, `None` is never a valid binding or default — pass `types.Null` explicitly so omitted keyword arguments and explicit nulls can never be confused.
- **`Enum(Fast, Careful)`** is `Sum(Fast=Unit, Careful=Unit)`. Enum members are distinct typed symbols, never strings (`Mode.Fast != "Fast"`).
- **Surface unions (`File | Dir`)** elaborate to `Sum(File=File, Dir=Dir)` using the type word as the label. Unions whose members would collide on the same type word (such as `List(Int) | List(String)`) are rejected (`E102`) — declare an explicit `Sum(ints=List(Int), strs=List(String))` instead.

Because every sum is closed and tagged, `match` can prove **exhaustiveness** (`E205`) and safely narrow the payload type inside each arm (`Some` unwraps `Opt(File)` to `File`).

---

## Dynamic boundaries (`Any`, `box`, `unbox`)

Sometimes a workflow must interface with a loosely typed foreign CWL or Nextflow port whose exact runtime shape is unknown statically. Sophios handles this explicitly via PFPL-style dynamic typing (`Any`, `box`, `unbox`):

- **`Any` is NOT a silent wildcard.** Passing a `String` where `Any` is expected requires an explicit **`box`** step; passing an `Any` where `File` is expected requires an explicit **`unbox(..., as_type=File)`** step.
- `unbox` verifies the runtime value against the declared type and fails cleanly with **`E504` (`eval_failed`)** if runtime data violates the assertion.

This keeps dynamic escape hatches visible, auditable, and strictly contained at the boundary of foreign tools.
