# `hik` — Talkback via HCNetSDK (Hikvision / EZVIZ, port 8000)

- `hik_noi.c` — C helper source code. Rebuild with:
  ```bash
  gcc -O2 -o hik_noi-x86_64 hik_noi.c -ldl
  ```
  (Built on Ubuntu 22.04 with glibc 2.35; rebuilt on 2026-10-01 for upstream issue #2 — requires glibc ≥ 2.34.)
- `hik_noi-x86_64` — prebuilt x86_64 helper binary.
- `glibc-x86_64/` — dynamic loader and runtime libraries (`glibc`, `libstdc++`, `libgcc_s`, `libuuid`) sourced from Ubuntu 22.04 so the helper can execute inside Alpine/musl Home Assistant containers. `glibc` and `libuuid` are licensed under LGPL-2.1; `libstdc++` and `libgcc_s` are licensed under GPL-3.0 with the GCC Runtime Library Exception. Source packages: Ubuntu 22.04 `glibc`, `gcc-12`, and `util-linux` (https://launchpad.net/ubuntu/+source/).

Hikvision's proprietary **HCNetSDK** libraries are **not** bundled in this repository: download *Device Network SDK (Linux 64-bit)* from Hikvision and copy its `lib` directory to `/config/hcnetsdk/lib`.
