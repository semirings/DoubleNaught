# Execution Model — DoubleNaught Node Graph

This document specifies how the node graph actually executes — order,
triggering, and validation — as a companion to `GLOBAL_UX_CONTRACT.md`
(which covers per-node visual/behavioral rules). This is graph-level logic,
not any single node's concern, and should be implemented once in the
graph-execution engine, not duplicated per node.

---

## 1. Root Node Detection

A node is a **root** if none of its *required* input ports have an
incoming wire. This is standard in-degree-zero detection, restricted to
required ports:

```
for each node N in the graph:
    N.is_root = all(
        port.is_wired == False
        for port in N.input_ports
        if port.required
    )
```

- Every input port needs a `required: bool` flag in its definition. A node
  with unwired *optional* inputs but wired/satisfied required inputs is
  NOT a root and is not in an error state — it simply doesn't need that
  optional input yet.
- Nodes with zero required input ports at all (Load File, and any future
  node that only generates data rather than transforming it) are trivially
  always roots.
- A root-capable node may also carry an *optional* `trigger` input (§8). It
  is optional on purpose: wiring or not wiring it never changes whether the
  node is a root.
- Canvas X/Y position is NEVER used to determine root status or execution
  order — only the wiring graph matters. (Position is purely a
  human-readability convention, not a mechanism.)

---

## 2. Execution Order

Execution order is the **topological order of the dependency graph**
derived from actual port connections — not canvas position, not creation
order, except as an explicit tie-break (see §3).

---

## 3. Multiple Roots / Ties

When multiple nodes have no unmet required-input dependencies at the same
point in execution:

- **v1 behavior: sequential, deterministic.** Do not run nodes in
  parallel. Use a deterministic tie-break (e.g. top-to-bottom canvas Y, or
  graph-creation order) so the same graph always executes in the same
  order.
- Which roots run at all, and from where, is decided by the entry-point rules
  in §8 (Start nodes); the tie-break above only orders the roots that do run.
- Parallel execution was explicitly deferred as a v2+ consideration — it
  adds real UX complexity (simultaneous running-states, interleaved
  errors/logs) that should be earned once the sequential model is proven,
  not built in from the start.

---

## 4. Cycle Detection

If a subgraph has no nodes with satisfiable required inputs (i.e. a cycle:
A requires B's output, B requires A's output), **Go must refuse to run**
and surface a clear, specific error (e.g. "Cycle detected between Node A
and Node B") rather than silently doing nothing or hanging. This should be
validated before execution starts, not discovered mid-run.

---

## 5. Triggering — How a Node Actually Fires

See `GLOBAL_UX_CONTRACT.md` §3 for the full Wait/Execute mechanism. Summary
for graph-level purposes:

- **Reactive nodes** (Wait unchecked) fire the instant their required
  inputs become satisfied — this can cascade automatically through a chain
  of reactive nodes.
- **Gated nodes** (Wait checked) do not auto-fire on satisfaction — they
  wait for an explicit Execute click (or an equivalent manual uncheck of
  Wait).
- **Any node with cost or an external side effect (paid API calls, LLM
  calls, anything billed) should default to gated (Wait checked) and must
  NEVER fire automatically just because a wire was connected or a value
  changed during graph editing.** This is a hard rule, not a preference —
  informed directly by a real billing incident during this project where
  an unexpected model default caused a large unattended charge. Nothing
  with cost or a side effect runs before an explicit trigger, under any
  circumstance.
- Cheap, local, side-effect-free operations (schema detection, basic
  validation, parsing) may run eagerly during graph editing if it improves
  UX (e.g. validating a URL as the user types) — this is unrelated to the
  Wait/Execute node-firing mechanism and should not be confused with it.

---

## 6. Visual Feedback During Execution

- The currently-executing node shows the `executing` (white) border state
  and, where present, the `running` status-row state.
- Not-yet-reached nodes remain in their idle/normal state.
- Completed nodes show `success` or `error` per their actual outcome.
- A node that cannot yet run because it's missing required input(s) should
  make this diagnosable at a glance via its **port states** (§4 of the
  Global UX Contract) — an unfilled or non-transmitting required port
  tells the user exactly what's blocking that node, without needing to
  click into it.
- For graphs too large to eyeball at once, consider a lightweight global
  progress indicator (e.g. "Step 3 of 7 — Function Extraction") — not yet
  designed visually, flagged here as a future consideration rather than a
  current requirement.

---

## 7. Node-Specific Structural Patterns (for reference)

These are per-node-type mechanics that informed the graph model but are
specific to individual nodes, not global rules:

- **D4M's dynamic input ports:** a single "+" affordance appends the next
  lettered port (A → B → C → ...) below the existing port list. All port
  names are user-editable after creation.
- **D4M's chain-nav arrows** (bottom of the card, "← +" / "+ →"): these
  insert a new sibling D4M node to the left/right in the graph — this is
  NOT a port-management control and should not be confused with the
  add-port "+" above (an earlier design draft conflated these; corrected).

---

## 8. Entry Points — Start, `trigger`, and Go

**Status: decided (hybrid); not yet implemented.** Today the Go button
resolves the topological order and checks for cycles but does not run
anything, and nodes start themselves when their own inputs arrive. This
section is the target; §8.7 lists what is still open.

### 8.1 Two meanings of "start"

Earlier drafts used one idea, "trigger", for two different things:

1. **Data is ready.** A wire carrying data already means this. A node with a
   required data input fires (§5) when that data arrives. It needs no trigger
   port.
2. **Go ahead.** A node with *no required data input* (Load File, Load Model,
   Inventory, anything that only generates data) has nothing upstream to wait
   for. It needs something to say "begin". This is control flow, not data.

Only the second needs a `trigger` port.

### 8.2 The `trigger` input port

- It exists **only on root-capable nodes** (nodes with no required data
  input). It is not added to every node.
- It is **optional** (§1): it never makes a node a non-root.
- Its payload is ignored except for an optional `runId` (§8.3). Arrival
  counts as the user's explicit Execute for that node, exactly as if the
  button had been pressed (§5).
- A root-capable node with its `trigger` unwired still works: it keeps its
  own Execute button, and Go still reaches it when no Start exists (§8.4).

### 8.3 The Start node

- Start has no inputs and one output, `trigger`, which may be wired to any
  number of roots.
- Pressing Start's Go emits the trigger AA (row `trigger`; columns `signal`,
  `timestamp`, and `runId`, a fresh id per press). Roots wired to one Start
  are fired one at a time in the §3 tie-break order, not in parallel.
- A workflow may contain **several Start nodes**. Each is a named entry point
  ("Train", "Infer", …), with an editable name, and runs only what lies
  downstream of it.

### 8.4 What Go does

| Canvas has | Go runs |
|---|---|
| Exactly one Start | the nodes downstream of that Start |
| Several Starts | only the Start whose own Go was pressed; the toolbar Go asks which one |
| No Start | every root, in the §3 order (the v1 behaviour) |

- **When a Start exists, roots not wired to any Start do not run**, and each
  is marked "not connected to a Start" so that it is never silently skipped
  (see §6 for the port-state convention).
- Scope is the downstream closure from the Start(s) pressed. Nodes outside it
  are left exactly as they were.
- Order inside the scope is the §2 topological order. Cycles are refused
  before anything runs (§4).

### 8.5 Gated nodes during a run

A run does **not** release a gated node (Wait checked) that has a cost or
side effect (§5, hard rule). The run proceeds up to that node, marks it
"waiting for Execute", and continues with the branches that do not depend on
it. Pressing Start or Go is not an explicit trigger for a billed step.

### 8.6 What each node must provide

Go and Start can only start nodes that offer one entry point. Every node
implements, once, the same contract:

```
Future<RunResult> run(RunContext ctx)   // RunResult: success | error | waiting
```

- Reactive firing (§5) is expressed through the same `run()`; a node's own
  button, an arriving wire and Go all call it.
- `RunContext` carries the `runId` when there is one; nodes may stamp it on
  their output so a result can be traced to the run that made it.
- Until every node has it, Go keeps the current behaviour (resolve and report
  the order) and must not claim work it did not do.

### 8.7 Open questions

- Whether a confirmed "run through" should be offered for gated costly nodes
  (§8.5), and what the confirmation looks like.
- Whether `runId` is carried through every output or only stamped by sinks
  (Save File, Preview).
- Re-running part of a workflow: from a chosen node, or only from a Start.

---

## 9. Source of Truth

As with the Global UX Contract, the authoritative detail for any given
node's specific ports, fields, and states is that node's
`build_<node>.py` in this folder. This document covers only the
graph-level mechanics that apply across all of them.
