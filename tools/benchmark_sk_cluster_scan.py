"""Measure the two discovery calls used by the SK Batch list on a live root."""
import argparse
import hashlib
import json
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument(
        "--checkout", type=Path, default=Path(__file__).resolve().parents[1],
        help="source checkout whose discovery code should run",
    )
    parser.add_argument("--repeat", type=int, default=5)
    args = parser.parse_args()
    if not args.root.is_dir() or args.repeat < 1:
        parser.error("provide an existing root and a positive repeat count")
    sys.path.insert(0, str(args.checkout.resolve()))
    from sk_batch import sk_common
    from pcg_st9_texture_batch import cluster_connection_index as index

    durations = []
    expected_digest = None
    with tempfile.TemporaryDirectory() as temp:
        cache = Path(temp) / "connections.json"
        if index.CLUSTER_CONNECTION_CACHE_PATH.is_file():
            shutil.copyfile(index.CLUSTER_CONNECTION_CACHE_PATH, cache)
        index.CLUSTER_CONNECTION_CACHE_PATH = cache
        for run in range(args.repeat + 1):  # Populate the isolated cache first.
            started = time.perf_counter()
            trees = sk_common.scan_sk_spms(args.root)
            clusters = sk_common.scan_cluster_spm_sources(args.root)
            elapsed = time.perf_counter() - started
            payload = json.dumps(
                (trees, clusters), default=str, ensure_ascii=False, sort_keys=True
            )
            digest = hashlib.sha256(payload.encode()).hexdigest()
            if run:
                if digest != expected_digest:
                    raise RuntimeError("SK Batch discovery results changed during measurement")
                durations.append(elapsed)
            expected_digest = digest
    print(json.dumps({
        "sk_count": len(trees),
        "cluster_count": len(clusters),
        "rows_sha256": expected_digest,
        "warm_scan_seconds": durations,
        "median_seconds": statistics.median(durations),
    }))


if __name__ == "__main__":
    main()
