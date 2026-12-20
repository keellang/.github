<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/keellang/keel/main/assets/logo-dark.svg" />
    <img src="https://raw.githubusercontent.com/keellang/keel/main/assets/logo.svg" alt="Keel Enso Mon Logo" height="96" />
  </picture>
  &nbsp;&nbsp;&nbsp;&nbsp;
  <img src="https://raw.githubusercontent.com/keellang/keel/main/assets/mascot.png" alt="Keel Albatross Mascot" height="96" />
</p>

<h1 align="center">Keel</h1>

<p align="center">
  <strong>Keel v1.0.0</strong> — a GC-first, statically typed, immutable-by-default programming language built around <strong>five strictly orthogonal axes</strong>, backed by a <strong>zero-OCaml self-hosted compiler</strong> (LLVM + WebAssembly) and <strong>58 machine-checked Rocq/Iris/CompCert/VST proofs</strong> (<code>Admitted = 0</code>).
</p>

<p align="center">
  <a href="https://keellang.github.io">Website &amp; Wabi-Sabi Playground</a> ·
  <a href="https://github.com/keellang/keel/releases/tag/v1.0.0">Download v1.0.0</a> ·
  <a href="https://github.com/keellang/keel/blob/main/docs/spec.md">Language Spec</a> ·
  <a href="https://github.com/keellang/keel/blob/main/LICENSE">MIT License</a>
</p>

## Repositories

| Repository | Description |
| --- | --- |
| **[keellang/keel](https://github.com/keellang/keel)** | Core language, zero-OCaml self-hosted compiler, C11 generational GC runtime, async OS reactor (`kqueue`/`epoll`/`IOCP`), bundled `std`, Playground, and 58 Rocq/Iris/VST proofs |
| **[keellang/keel-ssg](https://github.com/keellang/keel-ssg)** | Pure-Keel static page generator powering [keellang.github.io](https://keellang.github.io) |
| **[keellang/keel-web](https://github.com/keellang/keel-web)** | Pure-Keel web framework built on `std.http` and `std.net` |
| **[keellang/keel-contract](https://github.com/keellang/keel-contract)** | Out-of-core interface & Z3-backed `opaque` legal-representation contract verifier |
| **[keellang/keel-vscode](https://github.com/keellang/keel-vscode)** | VS Code / Cursor TextMate syntax highlighting & `keel lsp` extension |
| **[keellang/keel-benchmarks](https://github.com/keellang/keel-benchmarks)** | Cross-language 7-benchmark × 3-OS suite and interactive dashboard |
| **[keellang/keellang.github.io](https://github.com/keellang/keellang.github.io)** | Official organization website & embedded wabi-sabi Playground |
