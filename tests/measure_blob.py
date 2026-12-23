"""Resource measurement in a fresh uninstrumented process for each size."""

import asyncio
import hashlib
import json
import random
import resource
import sys
import time
from pathlib import Path
from uuid import UUID

import httpx

from regulator.api import create_app
from regulator.contracts import LodPyramid
from regulator.disclosure import Reader
from regulator.library import Library
from regulator.storage.database import MIB, Database


def block(i):
    return random.Random(17321 + i).randbytes(MIB)


def measure(folder, n):
    with Database(folder) as db:
        library = Library(db)
        reader = Reader(library, UUID(int=1))
        store = library.blobs
        app = create_app(reader, "z" * 32)
        digest = hashlib.sha256()

        async def parts():
            for i in range(n):
                data = block(i)
                digest.update(data)
                yield data

        async def upload():
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://127.0.0.1",
                    headers={"X-Session-Token": "z" * 32},
                ) as client,
            ):
                response = await client.post(
                    "/v1/imports",
                    content=parts(),
                    headers={"Content-Type": "application/octet-stream"},
                )
                response.raise_for_status()
                aid = response.json()["artifact_id"]
                row = library.row(reader.branch.scope, aid)
                return LodPyramid.model_validate_json(row["pyramid"]).lod4.ref

        t = time.perf_counter()
        ref = asyncio.run(upload())
        elapsed = time.perf_counter() - t
        assert ref.sha256 == digest.hexdigest()
        data, index = store.paths("vault", ref.sha256)
        assert data.stat().st_size == n * MIB
        assert index.stat().st_size == (2 * n - 1) * 32
        rng = random.Random(20261223)
        peak_blocks = total = proof = 0
        for j in range(100):
            length = rng.randrange(1, 65537)
            a = rng.randrange(n * MIB - length)
            if j == 0:
                a, length = MIB - 100, 65536
            i = a // MIB
            want = block(i)
            if a + length > (i + 1) * MIB:
                want += block(i + 1)
            stats = {}
            assert (
                store.read("vault", ref, a, a + length, stats=stats)
                == want[a % MIB : a % MIB + length]
            )
            assert stats["read_bytes"] <= 2 * MIB
            peak_blocks = max(peak_blocks, stats["blocks"])
            total += stats["read_bytes"]
            proof = max(proof, stats["proof_bytes"])
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        print(
            json.dumps(
                dict(
                    size_mib=n,
                    rss_mib=rss / (MIB if sys.platform == "darwin" else 1024),
                    seconds=elapsed,
                    index_bytes=index.stat().st_size,
                    sha256=ref.sha256,
                    merkle=ref.merkle_root,
                    ranges=100,
                    max_blocks=peak_blocks,
                    total_read_mib=total // MIB,
                    max_proof=proof,
                )
            )
        )


if __name__ == "__main__":
    measure(Path(sys.argv[1]), int(sys.argv[2]))
