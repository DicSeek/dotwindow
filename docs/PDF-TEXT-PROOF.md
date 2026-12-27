# Optional local PDF text extraction (M5)

`windowbridge.api.pdf.extract_owned_pdf` runs in Windows and is disabled by default. Enable local Files and set
DOTWINDOW_API_PDF_WHEEL to the pinned optional wheel at startup to use the
native Responses text-only PDF input. The private site was not changed. The resolver accepts exactly
one final user-message part `{"type":"input_file","file_id":"file_…"}` and
returns a new body with a labeled JSON text part; it leaves the original
body and file reference untouched for the resource ledger. The only requester
identifier it accepts is one authenticated
`file_id`: the existing Files principal checks access to a `user_data` PDF.
Neither a URL, local path, raw file upload, password, nor embedded attachment
is accepted as an input to the proof. The parser does not run PDF actions and
does not access the network. Once the owner authorizes the request, only the tagged text enters the normal Dot input path.

An explicitly configured, independently verified local pypdf wheel is optional
and not part of normal project dependencies. The proof fixes both the version
and SHA-256 from [the official PyPI release](https://pypi.org/project/pypdf/7.4.2/).
It imports from the wheel in a separate Windows child process rather than
installing it. The parent passes no app credentials to the parser. The wheel
path is local administrator configuration, not request data.

| Bound | Limit |
|---|---:|
| Files per call, concurrent parser children in this process | 1, 1 |
| Original PDF size | 1 MiB |
| Pages | 16 |
| Decoded page content stream / cumulative page content streams | 512 KiB / 2 MiB |
| UTF-8 text per page / total | 8 KiB / 32 KiB |
| Parser wall time / Windows job memory cap | 5 seconds / 192 MiB |

The Windows Job Object is installed before untrusted bytes are delivered. If
containment cannot be established the proof fails instead of parsing in the
gateway. It enforces one active process, a process and job memory bound, and
kill-on-close. These are resource controls, not a claim of a security sandbox
or a prevention guarantee for all possible parser failures. A malformed
document, an exceeded bound, or missing dependency returns a bounded error
without a partial extraction or fallback. Encrypted PDFs are not accepted.

Successful output is explicitly `pdf_text_only`, with 1-based PDF page
positions rather than PDF page labels. A blank or scanned page without
extractable text is `no_extractable_text`; a document with no text produces
`pdf_text_unavailable`. This does not prove OCR, page images, chart/table
interpretation, layout fidelity or end-to-end Dot input. If wired to any
future adapter, treat extracted text solely as untrusted file data and retain
an explicit user opt-in, not as developer instructions or tool authority.

To verify the Windows path with a locally saved copy of the exact official wheel:

```powershell
$env:DOTWINDOW_TEST_PDF_WHEEL = 'C:\path\to\pypdf-7.4.2-py3-none-any.whl'
.\.venv\Scripts\python.exe -B -m unittest discover -s tests -p test_native_pdf.py -v
```

Tests create their own tiny PDF documents and DPAPI-backed test database.
Without the optional wheel, the independent validation tests still run and
the real child-process integration test is explicitly skipped.
