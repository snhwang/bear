# Composer quotas and prerequisite closure

A composition strategy orders retrieved text instructions. Quotas and the flat
cap then choose the subset used for guidance. Tool-type instructions are handled
separately and emitted through `ComposedOutput.tools`.

```python
from bear import Composer

composer = Composer(
    quotas={"persona": 1, "directive": 3},
    max_instructions=6,
)
output = composer.compose(scored)
response = await llm.generate(
    system=output.guidance,
    tools=output.tools or None,
    user=message,
)
```

The default category is `instruction.type.value`. An application may supply a
category callback, for example
`lambda instruction: instruction.metadata.get("gene_category", instruction.type.value)`.
Categories absent from the quota mapping are unlimited. A zero quota drops
ordinary members of that category. Mandatory instructions are always kept and
do not consume ordinary quota slots.

Processing order is strategy ordering, category quotas, `max_instructions`, then
prerequisite closure. The flat cap counts mandatory members and gives ordinary
instructions the remaining places. A retained instruction's prerequisites are
restored from the available input, transitively, even when that exceeds a quota
or the flat cap. An ordinary instruction whose prerequisite is unavailable is
dropped, including cascading dependents. Mandatory instructions remain even if
a prerequisite is unavailable. `restore_unchecked_requires=True` restores the
older behavior that ignored prerequisites during composition.

`output.included` lists the text instruction ids used in the guidance;
`output.dropped` lists omitted text instruction ids. Tools are reported through
the separate `tools` field. `str(output)` gives the guidance for legacy callers,
but callers of an LLM API should pass `output.guidance` and `output.tools`
explicitly. `emit_tool_summary=True` adds a textual summary of the admitted
tools without replacing their structured schemas.
