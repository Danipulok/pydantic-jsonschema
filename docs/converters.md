# Creating Models from Schemas

This guide shows how to convert JSON Schema into Pydantic models for type-safe validation.

## Basic Conversion

Convert a simple schema to a Pydantic model:

```python title="basic_conversion.py"
from pydantic_jsonschema import Schema, to_model

schema = Schema.model_validate(
    {
        "type": "object",
        "properties": {
            "username": {"type": "string"},
            "email": {"type": "string"},
        },
        "required": ["username"],
    }
)

User = to_model(schema, model_name="User")

user = User(
    username="alice",
    email="alice@example.com",
)

print(user.username)
#> alice
```

The `to_model()` function is a convenience wrapper that creates a model with strict validation.

## Defining Schemas

You can define schemas with the `Schema` class or validate a plain `dict` into `Schema`.

| Input style                  | Best for                                     | Example                                     |
|------------------------------|----------------------------------------------|---------------------------------------------|
| `Schema(...)`                | Python code that builds schemas directly     | `Schema(type=DataType.OBJECT)`              |
| `Schema.model_validate(...)` | JSON-like data from files, APIs, or literals | `Schema.model_validate({"type": "object"})` |

Both approaches are equivalent after validation.

### Using `Schema`

```python title="schema_class.py"
from pydantic_jsonschema import DataType, Schema

schema = Schema(
    type=DataType.OBJECT,
    properties={
        "name": Schema(type=DataType.STRING),
        "age": Schema(
            type=DataType.INTEGER,
            minimum=0,
        ),
    },
    required=["name"],
)
```

### Using `model_validate()`

```python title="schema_dict.py"
from pydantic_jsonschema import Schema

schema = Schema.model_validate(
    {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "age": {"type": "integer", "minimum": 0},
        },
        "required": ["name"],
    }
)
```

## Conversion Map

Use this table as the quick reference for what each JSON Schema feature becomes.

| JSON Schema input                            | Pydantic result                             | Example result                      |
|----------------------------------------------|---------------------------------------------|-------------------------------------|
| root `{"type": "object"}`                    | generated `BaseModel` subclass              | empty model with extra handling     |
| object property without `properties`         | untyped dictionary field                    | `metadata: dict[str, Any]`          |
| `{"type": "string"}`                         | `str`                                       | `name: str`                         |
| `{"type": "integer"}`                        | `int`                                       | `age: int`                          |
| `{"type": "number"}`                         | `float`                                     | `score: float`                      |
| `{"type": "boolean"}`                        | `bool`                                      | `is_active: bool`                   |
| `{"type": "null"}`                           | `None` type                                 | `value: None`                       |
| `{"type": ["string", "integer"]}`            | union annotation                            | `str` or `int`                      |
| `{"type": "array", "items": {...}}`          | typed `list[...]`                           | `tags: list[str]`                   |
| `{"enum": [...]}`                            | `Literal[...]`                              | `Literal["draft", "published"]`     |
| `{"const": "active"}`                        | single-value `Literal[...]`                 | `Literal["active"]`                 |
| `anyOf`                                      | union annotation                            | `str` or `int`                      |
| `oneOf`                                      | discriminated or exactly-one-branch union   | tagged union or ambiguous rejected  |
| `allOf`                                      | object branches inherited, others `AllOf`   | combined model, branches checked    |
| nested object property                       | nested generated model                      | `post.author.name`                  |
| property with `$ref: "#/$defs/Person"`       | model generated from `$defs.Person`         | shared `Person` field type          |
| `$ref` passed through `refs`                 | existing Pydantic model                     | existing `Address` class            |
| `$ref` beside a validating keyword           | `allOf` of the target and the keywords      | both apply, root `$ref` included    |
| `$ref` beside annotations only               | model generated from the target             | shared type, its annotations apply  |
| root object + `additionalProperties: false`  | generated model with `extra="forbid"`       | unknown fields rejected             |
| root object + `additionalProperties: {...}`  | typed dictionary root model                 | `RootModel[dict[str, int]]`         |
| field object + `additionalProperties: false` | generated empty model field                 | only `{}` is valid                  |
| field object + `additionalProperties: {...}` | typed dictionary field                      | `dict[str, int]`                    |
| `required` entry                             | required Pydantic field                     | `Field required` validation         |
| `default`                                    | field default                               | omitted input uses default value    |
| `minimum`, `maximum`, `multipleOf`           | numeric constraints                         | `ge`, `le`, `multiple_of`           |
| `minLength`, `maxLength`                     | string length constraints                   | `min_length`, `max_length`          |
| `pattern`                                    | string regex constraint                     | `pattern`                           |
| `minItems`, `maxItems`                       | list length constraints                     | `min_length`, `max_length`          |
| `uniqueItems: true`                          | array uniqueness constraint                 | `AfterValidator` rejecting dupes    |
| `contains`, `minContains`, `maxContains`     | array match-count constraint                | `Contains` validator                |
| `prefixItems`                                | positional (tuple-style) array validation   | `PrefixItems` validator             |
| `not`                                        | value must not match the subschema          | `Not` validator                     |
| `if` / `then` / `else`                       | conditional subschema application           | `IfThenElse` validator              |
| `minProperties`, `maxProperties`             | object property-count constraints           | `before` validator / `dict` length  |
| `dependentRequired`                          | conditionally required properties           | `before` validator                  |
| `dependentSchemas`                           | conditionally applied object subschema      | `DependentSchemas` validator        |
| `patternProperties`                          | regex-keyed property-value subschemas       | `PatternProperties` validator       |
| `propertyNames`                              | schema every property name must match       | `PropertyNames` validator           |
| `additionalProperties` + `patternProperties` | keys no pattern names                       | `dict` value type, or a validator   |
| object keywords beside another host          | objects checked, any other value passes     | `IfObject` validator                |
| keywords of a type `type` does not pin       | values of their type checked, others pass   | `IfType` validator                  |
| `format` with validators                     | configured format validation                | see [Formats](formats.md)           |
| `title`, `model_name`, `default_model_name`  | generated class name                        | `User`, `CustomUser`, `Model`       |

`uniqueItems` compares the items as JSON values: a boolean never equals a number, while `1`
and `1.0` are the same number. So `[true, 1]` passes and `[1, 1.0]` fails.

Beside `items` without `prefixItems` in the same schema it compares the items `items`
validated, so against `"items": {"type": "number"}` the input `[true, 1]` reads as `[1.0, 1.0]`
and fails. Everywhere else, beside `prefixItems` too, it compares the input as given. The other
way round, beside `items` again, items that may be a boolean or a number can read `1.0` as
`true`: against `"items": {"enum": [1, true]}`, or `{"type": ["boolean", "integer"]}` or an
`anyOf` of the two with the boolean listed first, `[1, 1.0]` reads as `[1, true]` and passes.
For the `type` and `anyOf` forms, list the integer first, which reads `1.0` as `1`; an `enum`
with the number written `1` reads `1.0` as `true` either way, so check for duplicates yourself.
An `enum` listing `1.0` before `true` reads `true` as `1.0`, so `[true, 1]` fails there.

In a schema that says `"type": "array"`, `uniqueItems` beside an `anyOf`, `oneOf`, `enum` or
`const` is not checked yet, so `["a", "a"]` passes there.

An object counts only the properties the input gave: a `default` fills a missing property in
the validated value but is not compared, as JSON Schema never changes the input. So with
`"a": {"default": 1}`, `[{}, {"a": 1}]` passes, even though both items read back as `{"a": 1}`.

## Unknown Keywords

All JSON Schema 2020-12 validation and applicator keywords are enforced on conversion.
Unknown or custom keywords are still parsed and preserved on the `Schema` model (`extra="allow"`)
but do not affect the generated model.

## Known Limitations

- Only the root `$defs` is resolved. A `$defs` below the root is ignored, and a `$ref` into one
  raises `SchemaReferenceError`.
- Only local references (`#/$defs/...`) and pre-built `refs` models are resolved; external
  `$ref` URLs are not fetched.
- `pattern` is compiled by Pydantic's default Rust regex engine, which does not support
  ECMA-262 lookarounds, so such patterns fail at model build time.
- `format` is metadata unless a matching entry is passed in `formats`. Built-in aliases cover all
  19 spec-defined formats, some with minor differences from the spec; see [Formats](formats.md).
- In an `allOf` that is not over object models, the first branch produces the value and the other
  branches only check the input, so their coercion (`"5"` to `5`) does not shape the value.
- A `$ref` beside a validating keyword converts as that `allOf`, so the field is no longer the
  shared model of its target, even when the keyword (a matching `type`) adds nothing.
  Beside a `$ref` to the definition it sits in, the keywords are checked but left out of
  `model_json_schema()`.
- A field whose first `allOf` branch is a `$ref`, written so or moved there from beside a
  validating keyword, takes the `title`, `description`, `default` and `examples` of that target
  where it sets none.
- A root `$ref` returns the model of its target, as a root `allOf` over one definition does, so
  `model_name` does not rename it.
- `patternProperties` checks the values it covers but keeps them as given, so a rule at its path
  runs and its result is dropped. So does `additionalProperties` on an object built as a model; on
  a map (no `properties`) its values come out converted, and the map is typed `dict[str, Any]`
  when a nonempty `patternProperties` sits beside it, since the values a pattern matches stay as
  given. A dump outputs those values as given too: neither the `additionalProperties` model's
  fields nor a `Dump` rule at its path limit what they publish.
- An object `allOf` branch with `additionalProperties: false` is inherited and also checked on its
  own, since the combined model keeps one `extra` setting. So is a branch with a property that
  another branch or the schema's own `properties` declares again, since the model keeps one field
  per name.
- A renamed property in one `allOf` branch and a property spelled like its field name in another
  (`_id`, whose field is `id_`, and `id_`) raise `SchemaConversionError`, since the combined model
  would give both one field.
- Object keywords on a schema whose value is not built as an object (no `type`, a `type` list,
  `anyOf` / `oneOf`, `enum`, `const`) check an object instance but do not shape it, and
  `model_json_schema()` does not emit them.

## Common Conversions

The sections below show the most common conversions in runnable examples.

### Object Schemas

Object conversion depends on where the schema appears.

| Schema position | Input                                               | Result                                |
|-----------------|-----------------------------------------------------|---------------------------------------|
| root schema     | `{"type": "object"}`                                | generated model with no fields        |
| root schema     | `{"type": "object", "properties": ...}`             | generated model with fields           |
| root schema     | `{"type": "object", "additionalProperties": false}` | generated model with `extra="forbid"` |
| root schema     | `{"type": "object", "additionalProperties": {...}}` | typed dictionary root model           |
| property schema | `{"type": "object"}`                                | `dict[str, Any]` field                |
| property schema | `{"type": "object", "properties": ...}`             | nested generated model                |
| property schema | `{"type": "object", "additionalProperties": false}` | only an empty object is valid         |

For a property schema, plain `{"type": "object"}` means the value must be a JSON object, so the
field becomes `dict[str, Any]`. It is not `Any`, because non-object values like strings, numbers,
arrays, and `null` are rejected. The `required`, `dependentRequired`, `dependentSchemas`,
`propertyNames` and `patternProperties` of an object without `properties` are checked on that
`dict`, also when `additionalProperties` is a schema.

### Objects

Object schemas with `properties` become Pydantic models:

```python title="object_schema.py"
from pydantic_jsonschema import Schema, to_model

schema = Schema.model_validate(
    {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "views": {"type": "integer", "minimum": 0},
        },
        "required": ["title"],
    }
)

Post = to_model(schema, model_name="Post")

post = Post(
    title="Hello World",
    views=100,
)

print(post.title)
#> Hello World
```

A property name that Pydantic refuses as a field name (a leading underscore, or a `BaseModel`
attribute starting with `model_`, such as `model_config`) gets a field name without the leading
underscores, or `field` when nothing is left, and with one trailing underscore, plus one more while
another field uses it: `_id` becomes `id_`, `_` becomes `field_`, and `_id` beside an `id_`
property becomes `id__`. A property spelled like a field an `allOf` base gives a renamed property
(`id_` beside a base `_id`) is renamed the same way. Each
renamed field keeps the property name as its `alias`, so `model_fields` maps field names to
property names. Validation, the dump and `model_json_schema()` use the property name. Another
`BaseModel` attribute, such as `copy`, stays the field name, and Pydantic warns that it shadows
the attribute:

```python title="renamed_property.py"
from pydantic_jsonschema import Schema, to_model

schema = Schema.model_validate(
    {"type": "object", "properties": {"_id": {"type": "string"}, "model_config": {"type": "string"}}}
)

Document = to_model(schema, model_name="Document")

document = Document.model_validate({"_id": "42", "model_config": "draft"})
print(document.id_, document.model_config_)
#> 42 draft
print(document.model_dump())
#> {'_id': '42', 'model_config': 'draft'}
```

### Arrays

Arrays become typed lists when `items` is present:

```python title="array_schema.py"
from pydantic_jsonschema import Schema, to_model

schema = Schema.model_validate(
    {
        "type": "object",
        "properties": {
            "tags": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 1,
            }
        },
    }
)

Model = to_model(schema)

data = Model(tags=["python", "pydantic"])
print(data.tags)
#> ['python', 'pydantic']
```

### Enums

Enums become `Literal` types:

```python title="enum_schema.py"
from pydantic import ValidationError

from pydantic_jsonschema import Schema, to_model

schema = Schema.model_validate(
    {
        "type": "object",
        "properties": {
            "status": {
                "type": "string",
                "enum": ["draft", "published", "archived"],
            }
        },
    }
)

Article = to_model(schema, model_name="Article")

article = Article(status="published")
print(article.status)
#> published

try:
    Article(status="invalid")
except ValidationError as er:
    print(type(er).__name__)
    #> ValidationError
```

### Unions

`anyOf`, `oneOf`, and list-valued `type` become union annotations:

```python title="union_schema.py"
from pydantic_jsonschema import Schema, to_model

schema = Schema.model_validate(
    {
        "type": "object",
        "properties": {
            "value": {
                "anyOf": [
                    {"type": "string"},
                    {"type": "integer"},
                ]
            }
        },
    }
)

Model = to_model(schema)

text_data = Model(value="hello")
number_data = Model(value=42)

print(text_data.value)
#> hello
print(number_data.value)
#> 42
```

!!! note "`oneOf` requires exactly one matching branch"

    `anyOf` maps to a plain `Union` and accepts a value when *any* branch matches.
    `oneOf` additionally enforces JSON Schema semantics: a value matching more than one branch (or none) is rejected.
    The generated model also dumps the union back as `oneOf` in `model_json_schema()`.

```python title="one_of_schema.py"
from pydantic import ValidationError

from pydantic_jsonschema import Schema, to_model

schema = Schema.model_validate(
    {
        "type": "object",
        "properties": {
            "value": {
                "oneOf": [
                    {"type": "integer"},
                    {"type": "number"},
                ]
            }
        },
    }
)

Model = to_model(schema)

print(Model(value=1.5).value)
#> 1.5

try:
    # `1` matches both `integer` and `number` -> not exactly one branch
    Model(value=1)
except ValidationError as er:
    print(type(er).__name__)
    #> ValidationError

print(Model.model_json_schema()["properties"]["value"]["oneOf"])
#> [{'type': 'integer'}, {'type': 'number'}]
```

### Discriminated `oneOf`

When every `oneOf` branch is an object schema tagged by a shared property (a required field
whose value is a single constant (`const` or single-value `enum`) with a distinct value per
branch), the union maps to a native Pydantic
[discriminated union](https://docs.pydantic.dev/latest/concepts/unions/#discriminated-unions)
via `Field(discriminator=...)`.

Pydantic then routes to a single branch by the tag value instead of probing every branch:
validation is faster and errors point at the selected branch rather than reporting an
ambiguous match. When the branches do not form a tagged union, the converter falls back to
the exactly-one-branch validator above. So does a tag renamed as a field (`_type`), since
Pydantic reads a tag by field name first and an extra `type_` key would override it.

```python title="discriminated_one_of.py"
from pydantic import ValidationError

from pydantic_jsonschema import Schema, to_model

schema = Schema.model_validate(
    {
        "type": "object",
        "properties": {
            "pet": {
                "oneOf": [
                    {
                        "type": "object",
                        "title": "Cat",
                        "properties": {
                            "type": {"const": "cat"},
                            "meow": {"type": "boolean"},
                        },
                        "required": ["type", "meow"],
                    },
                    {
                        "type": "object",
                        "title": "Dog",
                        "properties": {
                            "type": {"const": "dog"},
                            "bark": {"type": "boolean"},
                        },
                        "required": ["type", "bark"],
                    },
                ]
            }
        },
    }
)

Model = to_model(schema)

pet = Model(pet={"type": "cat", "meow": True}).pet
# the `cat` tag routed to the generated `Cat` model
print(type(pet).__name__)
#> Cat

try:
    # `fish` matches no branch tag -> rejected by the discriminator
    Model(pet={"type": "fish"})
except ValidationError as er:
    print(er.errors()[0]["type"])
    #> union_tag_invalid

print(Model.model_json_schema()["properties"]["pet"]["oneOf"])
#> [{'$ref': '#/$defs/Cat'}, {'$ref': '#/$defs/Dog'}]
```

## Nested Objects

Nested schemas automatically create nested models:

```python title="nested_objects.py"
from pydantic_jsonschema import Schema, to_model

schema = Schema.model_validate(
    {
        "type": "object",
        "properties": {
            "author": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "email": {"type": "string"},
                },
                "required": ["name"],
            }
        },
    }
)

BlogPost = to_model(schema, model_name="BlogPost")

post = BlogPost(author={"name": "Alice", "email": "alice@example.com"})
print(post.author.name)
#> Alice
```

## Schema References

Use `$ref` to reuse schema definitions:

```python title="schema_references.py"
from pydantic_jsonschema import Schema, to_model

schema = Schema.model_validate(
    {
        "type": "object",
        "properties": {
            "author": {"$ref": "#/$defs/Person"},
            "editor": {"$ref": "#/$defs/Person"},
        },
        "$defs": {
            "Person": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "email": {"type": "string"},
                },
                "required": ["name"],
            }
        },
    }
)

Document = to_model(schema, model_name="Document")

document = Document(
    author={"name": "Alice", "email": "alice@example.com"},
    editor={"name": "Bob", "email": "bob@example.com"},
)

print(document.author.name)
#> Alice
```

Both `author` and `editor` reference the same `Person` model definition.

## Pre-built References

Pass existing Pydantic models through `refs` when a `$ref` should resolve to a model you already
have:

```python title="prebuilt_references.py"
from pydantic import BaseModel

from pydantic_jsonschema import Schema, to_model


class Address(BaseModel):
    street: str
    city: str
    country: str


schema = Schema.model_validate(
    {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "address": {"$ref": "#/$defs/Address"},
        },
    }
)

Person = to_model(schema, refs={"#/$defs/Address": Address})

person = Person(
    name="Alice",
    address=Address(
        street="123 Main St",
        city="NYC",
        country="USA",
    ),
)

print(type(person.address) is Address)
#> True
```

## Validation Constraints

Schema constraints map to Pydantic field validation:

```python title="validation_constraints.py"
from pydantic import ValidationError

from pydantic_jsonschema import Schema, to_model

schema = Schema.model_validate(
    {
        "type": "object",
        "properties": {
            "username": {
                "type": "string",
                "minLength": 3,
                "maxLength": 20,
            },
            "age": {
                "type": "integer",
                "minimum": 18,
                "maximum": 120,
            },
            "score": {
                "type": "number",
                "multipleOf": 0.5,
            },
        },
    }
)

User = to_model(schema, model_name="User")

user = User(
    username="alice",
    age=25,
    score=4.5,
)

print(user.score)
#> 4.5

try:
    User(username="ab")
except ValidationError as er:
    print(type(er).__name__)
    #> ValidationError
```

## Additional Properties

Control whether extra fields are allowed:

```python title="additional_properties.py"
from pydantic import ValidationError

from pydantic_jsonschema import Schema, to_model

strict_schema = Schema.model_validate(
    {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
        },
        "additionalProperties": False,
    }
)

Strict = to_model(strict_schema)

try:
    Strict(
        name="Alice",
        age=30,
    )
except ValidationError as er:
    print(type(er).__name__)
    #> ValidationError

flexible_schema = Schema.model_validate(
    {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
        },
        "additionalProperties": True,
    }
)

Flexible = to_model(flexible_schema)
data = Flexible(
    name="Alice",
    age=30,
)

print(data.age)
#> 30
```

## Model Names

Every generated model needs a class name. The name is resolved in this order:

| Priority | Source                | Used when                                     | Example                                       |
|---------:|-----------------------|-----------------------------------------------|-----------------------------------------------|
|        1 | `model_name` argument | passed to `to_model()` or `convert_schema()`  | `to_model(schema, model_name="User")`         |
|        2 | schema `title`        | no `model_name` is provided                   | `{"title": "User"}`                           |
|        3 | `default_model_name`  | neither `model_name` nor `title` is available | `SchemaConverter(default_model_name="Model")` |

This matters because the model name appears in validation errors, `repr()`, and debugging output.

```python title="model_names.py"
from pydantic_jsonschema import Schema, to_model

schema = Schema.model_validate(
    {
        "title": "User",
        "type": "object",
        "properties": {
            "name": {"type": "string"},
        },
    }
)

UserModel = to_model(schema)
print(UserModel.__name__)
#> User

CustomModel = to_model(schema, model_name="CustomUser")
print(CustomModel.__name__)
#> CustomUser
```

## Using `SchemaConverter`

For more control, use the `SchemaConverter` class directly:

```python title="schema_converter.py"
from pydantic_jsonschema import Schema, SchemaConverter

converter = SchemaConverter(
    default_model_name="MyModel",
    refs={},
    formats={},
    rules=[],
)

schema = Schema.model_validate({})

Model = converter.convert_schema(schema, model_name="SpecificName")
print(Model.__name__)
#> SpecificName
```

A converter shares only its settings between calls: no model, `$defs` entry or `model_name`
carries over from an earlier call, so converting the same schema twice builds two classes. Only a
model given in `refs` is returned as is.

## Common Patterns

| Need                                      | Use                                  | Why                                                          |
|-------------------------------------------|--------------------------------------|--------------------------------------------------------------|
| One generated model                       | `to_model(schema, model_name="...")` | Shortest path and clear class name                           |
| Existing model for a `$ref`               | `refs={"#/$defs/Name": Model}`       | Keeps generated models connected to your own classes         |
| Repeated conversions with shared settings | `SchemaConverter(...)`               | Reuses `refs`, `formats`, `rules`, and `default_model_name`  |
| Clear validation errors                   | `model_name` or schema `title`       | Avoids generic `Model` in error output                       |
| Custom `format` handling                  | `formats`                            | Adds validation for strings or domain-specific values        |
| Input in a shape the schema omits         | `rules`                              | Coerces or serializes a node without hand-writing the model  |

## Next Steps

- [Formats](formats.md) - Add custom validation for special formats
- [Rules](rules.md) - Coerce input and reshape output per node
- [Examples](examples.md) - See real-world applications
