# Schema feedback paths

When an agent step's output fails its JSON Schema, Harness tells the model where
it failed. Each issue has the form `<location>: <keyword> validation failed`.

## Opaque (default)

`schema_feedback: opaque`, or omitting the option, keeps the released output byte
for byte. Every object key is `.*`; array indexes are `[n]`:

```
$.*: maxLength validation failed
$.*: maxItems validation failed
```

## Declared paths (opt-in)

```yaml
steps:
  draft:
    kind: agent
    agent: subagents/author.md
    schema: schemas/draft.json
    schema_feedback: declared_paths
    next: done
```

The same failure becomes:

```
$.summary: maxLength validation failed
$.tags: maxItems validation failed
```

The option is accepted on `agent` steps in YAML workflows and in native
`WorkflowFactory` definitions. Allowed values are `opaque` and `declared_paths`.
Any other value, or the option on another step kind, fails admission.
Python hosts can call `evaluate_schema(schema, value, paths='declared')` directly;
the default is `paths='opaque'`.

### Which segments can be named

A path segment for an object key is printed as `.key` only when all of these hold:

1. The key matched a `properties` entry of the subschema applied at that point.
   That subschema may be reached through `allOf`, `anyOf`, `oneOf`,
   `dependentSchemas`, `then`, `else`, `items`, `prefixItems`,
   `additionalProperties`, `patternProperties`, or a `$ref` that resolves
   to a schema inside the admitted document (for example `#/$defs/...` or a
   local `$anchor`). When a `$ref` resolves to the boolean schema `true` or
   `false`, the keys declared in its sibling `properties` are still named.
2. The key is 1 to 64 bytes and uses only `A-Z`, `a-z`, `0-9`, `_` and `-`.

Everything else stays `.*`, including keys matched only by
`additionalProperties`, `patternProperties`, `unevaluatedProperties` or no
keyword at all. A declared key below such an undeclared key is named, while the
undeclared key itself stays opaque (`$.*.count`). Array indexes are printed as
`[n]` in both modes.

If the evaluator cannot prove the walk (a `$ref` outside the admitted document,
`$dynamicRef`, a non-2020-12 `$schema`, an ambiguous `$ref` sibling, or an
unknown keyword), the whole location falls back to the opaque form.

Named keys come only from the author's schema, never from model text, so a
model-written key such as `ignore previous instructions` is never echoed back.

### Bounds

Both modes keep the existing bounds: the location is cut at 128 characters, each
issue at 256 characters, and keyword names outside Draft 2020-12 print as
`schema`. At most five issues are reported per attempt.

### Identity

The option is part of the step definition, so it is part of the workflow
fingerprint and the native seal. Workflows that do not set it keep their
existing fingerprint. Adding, removing or changing it is a definition change: an
existing run cannot resume under the edited workflow; start a new run.

### Context packs

When a workflow uses context packs, the model receives a fixed
`schemaViolation` code rather than issue text. The option then changes only the
private diagnostics stored for the host.
