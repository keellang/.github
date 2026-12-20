# Keel

**Keel v1.0.0** — a GC-first, statically typed, immutable-by-default programming language built around **five strictly orthogonal axes**, backed by a **zero-OCaml self-hosted compiler** (LLVM + WebAssembly) and **58 machine-checked Rocq/Iris/CompCert/VST proofs** (`Admitted = 0`).

- **Website & Browser Playground:** [keellang.github.io](https://keellang.github.io)
- **Downloads:** [Keel v1.0.0 Releases](https://github.com/keellang/keel/releases/tag/v1.0.0) (Windows x64, macOS arm64, Linux x86_64)
- **License:** MIT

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
