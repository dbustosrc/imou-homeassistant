# Resource Safety Rules (RAM, CPU, Connections, Threads)

This integration runs inside the shared Home Assistant process: a single resource leak can exhaust memory and trigger a Home Assistant restart. All new code must follow these rules; the first three are enforced automatically via AST tests (`tests/test_quy_tac_tai_nguyen.py`).

1. **All queues must be bounded.** Every `asyncio.Queue` must specify `maxsize`; when full, drop the **oldest** chunk (`hang_doi.day_bo_cu_nhat`) so RAM never grows if the camera talk channel stalls. Time-based buffers (such as pre-speech buffers) must be bounded by seconds.
2. **Never block the event loop.** Async code must never call `time.sleep`, `requests`, `urllib.request`, or `subprocess.run`. Blocking operations (synchronous sockets, FFmpeg wrappers, native SDK calls) must run in a dedicated thread or executor.
3. **Always clean up child processes.** Every `Popen` or `create_subprocess_exec` must call `kill()` followed by a bounded `wait()` in `finally` so orphaned `ffmpeg` processes never leak CPU or RAM.
4. **Open fast, close fast.** Open camera/speaker connections only when needed and close them immediately when done; open talkback streams when voice is present and close them after silence (`IM_GIAY`).
5. **Exponential backoff on repeated errors.** Every `while True` loop must contain a real `await`, and every background task must be bound to entity/entry lifecycle and cancelled on unload.
6. **Log repeated error types once.** Never spam logs on every loop iteration, and never log secrets or credentials.
