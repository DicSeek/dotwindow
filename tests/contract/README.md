# Local contract baseline (M0)

Run `.venv\\Scripts\\python.exe -B -m unittest discover -s tests -p test_native_contract.py` from the repository root. Uses a random loopback-only HTTP port, a temporary test token and a synthetic reply from the in-process queue. No Dot, hosted inference, credentials file or payment required.

| Source | Pinned baseline |
|---|---|
| [OpenAI OpenAPI](https://github.com/openai/openai-openapi/blob/a87fd4c77133a1d3142804403c8c277d9bfe85e4/openapi.json) | `a87fd4c77133a1d3142804403c8c277d9bfe85e4`, OpenAPI 3.1.0, API 2.3.0 |
| Full source SHA-256 | `86444d413be5a18dbd7e04c81cd476457c7230189f03fcc546a53328864bc8d7` |
| Samples | Responses/Chat basic JSON, 8 Responses SSE events, 3 Chat SSE JSON blocks + DONE, mixed output/parallel function choices, refusal |
| Client baseline specified by the plan | openai (Python) 3.74.1, openai (Node) 7.80.0, openai-agents 0.28.0; structural tests above use jsonschema 4.25.1 independently of client permissiveness |

The gzip fixture is the transitive closure of the four schemas, unmodified within each referenced component, plus a provenance header. It is derived from the official specification; see `OPENAI-SNAPSHOT-LICENSE.txt`. To regenerate from an externally saved exact source file, run `python tests/contract/generate_m0_fixture.py PATH_TO_OPENAPI_JSON` offline. The generator checks the full source digest and the test pins the decompressed fixture digest. A spec or client version change requires explicit review. Passing validates these objects and cases, not all fields, endpoints or actual Dot generation. Deltas for this route replay completed output; they do not represent live token arrival.


The same on-wire schema tests run on both the legacy advanced profile and the unified `--api` entry point. Success, SSE, and unauthenticated error paths assert distinct server request IDs; a validated client correlation ID is separate. To reproduce the Python/Node SDK checks, install the above pinned SDKs into an isolated dependency root with a `pylibs/` target and `node_modules/openai/`, then run `.venv\Scripts\python.exe -B tests/contract/sdk_matrix.py DEPENDENCY_ROOT` (add `--legacy` for the earlier mode). Both clients use the genuine loopback HTTP handler, isolated fixture state, mock final answers and no SDK retries.
