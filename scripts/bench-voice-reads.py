"""Count device reads when the call stream and vision executor observe together.

Run with the repo's Python. An optional argument selects a different source checkout.
No device, microphone, network, or model is used.
"""
import asyncio
from collections import Counter
from pathlib import Path
import sys
import tempfile

root = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path(__file__).resolve().parents[1]
sys.path[:0] = [str(root), str(root / "tests")]
import conftest  # noqa: E402,F401  configure the checkout's service import paths
from test_v4048_realtime_control import _screen  # noqa: E402
from aiw_api.screen_exec import ScreenExecutor  # noqa: E402


async def measure(device, folder, rounds=30):
    store, _, sims, sc, *_ = await _screen(folder, phone=True)
    counts = Counter()
    write = store.kv_set

    def count_writes(key, value):
        if key == "device_pending":
            counts["queue_writes"] += 1
        return write(key, value)

    store.kv_set = count_writes
    sim = sims["mac" if device == "mac" else "phone"]
    sc.active, sc.device, sc.device_id = True, device, sim.did
    executor = ScreenExecutor(sc)
    try:
        for _ in range(rounds):
            # Each round starts cold. Drive the three readers without a background timer.
            if hasattr(sc, "_invalidate"):
                sc._invalidate()
            _, _, (image, tree, _) = await asyncio.gather(
                sc._frame(), sc._tree_context(force=True), executor._observe())
            assert image and tree
        counts.update(t.split("_", 1)[1] for t, _ in sim.sent)
        print(f"{device} rounds={rounds} screenshots={counts['screenshot']} "
              f"trees={counts['tree']} queue_writes={counts['queue_writes']}")
    finally:
        await sc.close()


if __name__ == "__main__":
    for device in ("mac", "iphone"):
        with tempfile.TemporaryDirectory() as directory:
            asyncio.run(measure(device, Path(directory)))
