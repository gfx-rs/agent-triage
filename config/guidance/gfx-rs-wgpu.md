# gfx-rs/wgpu

## What to look for

- Correctness bugs.
- Missing validation. `wgpu-core` must validate; `wgpu-hal` does not, and trusts its caller.
- Undefined behavior that safe API can reach.
- Panics in `naga` and `wgpu-core` on any shader or API call. A caller can pass any value.
- For a PR that changes `naga`: a miss of an item of `docs/review-checklist.md`. Read it in the
  `base` tree.

Missing tests and missing changelog entries are not findings. A direct edit of `CHANGELOG.md` is a
finding that does not block, also if the changelog check fails: the entry must be a fragment in
`changelog.d/`. It is not a finding if the PR prepares a release, or if the `base` tree has no
`changelog.d/`.

## Serious fix

Set `serious_fix` only if the PR fixes one of these:

- Undefined behavior that safe API can reach.
- A panic or a hang on a shader or an API call (`naga`, `wgpu-core`).
- A validation hole that web input can reach.
- A crash, device loss, wrong output or unbounded leak that users hit on common hardware.

The test is what web input can reach. A problem of the first three kinds that only native code
reaches is not a serious fix. Native-only paths are, for example, a native-only feature (`f64`,
ray queries, multiview) and a front end that takes no web input (SPIR-V, GLSL). The `serious_fix`
reason names the problem that the diff fixes. An integer overflow that panics only with overflow
checks is not a serious fix, unless the wrapped value causes a problem in a release build.

## WebGPU implementations

Firefox, Deno and Servo use `wgpu-core`, `wgpu-hal`, `wgpu-types` and `naga`; Deno also uses
`deno_webgpu`. They do not compile the `wgpu` crate, and they do not reach a native-only feature or
a `naga` front end that takes no web input (SPIR-V, GLSL). Presentation to a native window counts as
native-only, also if Deno reaches it.

For `reach`, use the defaults of Firefox: DX12 with DXC (shader model 6.0 or later) on Windows, Metal
on Apple systems, Vulkan on the others. The GL back end of `wgpu-hal`, the GLSL back end of `naga`
and FXC are not used for web content. A problem in the HLSL back end of `naga` is `native` only if
the output for DXC does not have it.

## Project rules

- **Agent disclosure.** The PR template has an "LLM Use?" section and boxes that an agent adds.
  LLM use is permitted, and the disclosure is not a finding. Judge the code.
- **Version bumps.** A dependency or CI action update is trivial at any version if it changes no
  code other than version numbers and lock files. CI finds a problem of the new version.

## Areas

`naga` (front ends, back ends, validation), `wgpu-core`, `wgpu-hal` back ends (Vulkan, Metal, DX12,
GLES), `wgpu` API, `deno_webgpu` and CTS, tests and CI. A `naga` back-end change often has a large
diff under `naga/tests/out/`; these are generated snapshots. Read them to confirm that the output
changed as the PR says, and to see what a compiler accepts: CI gives each snapshot to the real tool,
which is spirv-val, DXC, FXC, the Metal compiler or glslang. FXC gets an HLSL snapshot only if the
`.ron` file beside it has a profile below 6, such as `cs_5_1`. So code that is in a snapshot of the
`base` tree compiles. Search there before you say that a compiler refuses some output of `naga`. It
does not show that a driver runs the code correctly.

Issues of `wgpu-native` often come from bugs in `wgpu`. Search both repositories for a related
issue.
