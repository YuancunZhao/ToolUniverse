# MyVariant.info lookups: state the assembly, read the receipt

Applies to `MyVariant_query_variants`, `MyVariant_get_variant_annotation` and
`MyVariant_get_pathogenicity_scores`.

Two things have to be right for a MyVariant answer to mean anything: the
assembly the id is written in, and which allele a record is for. Both are easy
to get wrong silently, because MyVariant serves every coordinate in a reference
assembly that its payload never names, and files several alleles under one
position. When a request fails, the receipt has to say what was asked and why
it failed, so the failure is not mistaken for an absence.

Everything below was measured against the public API on 2026-12-07 and is
replayed by `tests/unit/test_myvariant_tls_failures.py`,
`test_myvariant_assembly_labelled.py` and
`test_myvariant_sibling_score_records.py`.

## State the assembly

MyVariant's default assembly is hg19/GRCh37. Pass `assembly='hg38'` for
hg38/GRCh38. Every response, success or failure, carries a top-level
`coordinate_assembly` — `"hg19 (GRCh37)"` or `"hg38 (GRCh38)"` — naming the
frame the request was bound to. Read it before reading any coordinate.

A positional query is a different question in each frame. With
`query='chr2:128318254'`:

| `assembly` | hits | first hit |
|---|---|---|
| `'hg38'` | 3 | `chr2:g.128318254G>C`, `…G>A`, `…G>T`, all HS6ST1 |
| omitted (hg19) | 1 | `chr2:g.128318254G>A`, a different record, with no gene and no REVEL |

The same string names different records under the two assemblies.

## Fetch one allele by id: the hg38 path

`/variant/<id>` is a verbatim key lookup. It never lifts coordinates over, so
an HGVS id must already be written in the assembly you request.

```python
result = MyVariant_get_pathogenicity_scores(
    variant_id="chr2:g.128318254G>T",        # HS6ST1 NM_004807.3:c.310C>A, p.Arg104Ser
    assembly="hg38",
    fields="dbnsfp.revel.score,vcf.ref,vcf.alt",
)
# result["coordinate_assembly"]            == "hg38 (GRCh38)"
# result["data"]["dbnsfp"]["revel"]["score"] == 0.774
# result["data"]["vcf"]                      == {"ref": "G", "alt": "T", ...}
```

- **Pass the assembly explicitly.** The same id under the default assembly is
  a 404, not a translation.
- **Pass the fields explicitly when the alleles matter.** The score tool's
  default field list returns the REVEL score but not `vcf.ref`/`vcf.alt`.
- **Match REF and ALT.** Before using a score, check the record's `vcf.ref` and
  `vcf.alt` against the alleles you mean. A prediction belongs to one allele.

An rsID resolves in either assembly. An id that has no record in the requested
assembly is a 404, reported as `error_code: "http_error"` with text naming the
id and the assembly.

## A positional query returns every ALT at the position

`query='chr2:128318254'` with `assembly='hg38'` returned three records:

| `_id` | REF | ALT | REVEL |
|---|---|---|---|
| `chr2:g.128318254G>C` | G | C | 0.775 |
| `chr2:g.128318254G>A` | G | A | 0.807 |
| `chr2:g.128318254G>T` | G | T | 0.774 |

- Add `vcf.ref,vcf.alt` to `fields`. With the query tool's default fields these
  hits came back carrying only `_id` and `_score`.
- Match both REF and ALT against the alleles you mean before using any score
  on a hit.

**An HGVS id as the whole query does not select a record.** On 2026-12-07,
`chr7:g.55249071G>A`, `chr2:g.128318254G>T` and `chr2:g.128318254G>A` each
returned 0 hits with `status: "success"`. That is a successful empty answer,
not an error, so nothing in the envelope flags it. Fetch one allele by id with
`MyVariant_get_variant_annotation` or `MyVariant_get_pathogenicity_scores`
instead.

## `_id` is MyVariant's provider identifier

A record's `_id` is the HGVS string in the requested assembly. It identifies
the record to MyVariant only; it is not a cross-database accession, and no
other database is guaranteed to share it as a key. Because the same string
files different records under hg19 and hg38, an `_id` means something only
together with the `coordinate_assembly` beside it. Pass it back to a MyVariant
tool unchanged; do not join on it.

## Failure receipts

A failed request returns no data and keeps the assembly label:

```json
{
  "status": "error",
  "coordinate_assembly": "hg38 (GRCh38)",
  "error": "MyVariant.info API request failed: …",
  "error_code": "timeout",
  "request_host": "myvariant.info"
}
```

That one is a real receipt: a live query that hit the tool's 30 s read timeout.

| `error_code` | when |
|---|---|
| `tls_error` | the HTTPS endpoint could not be reached securely — certificate, handshake, or hostname resolution. Carries `reason` and `hint`. |
| `timeout` | the request timed out |
| `connection_error` | the connection failed for a reason other than TLS or name resolution |
| `http_error` | an HTTP error status, including the 404 for an id with no record in the requested assembly |
| `invalid_response` | a 200 whose body is not JSON (a maintenance page, a truncated reply) |
| `request_failed` | any other failure of the request |

`status` and `error` are the legacy fields and read exactly as before.
`error_code`, `request_host` and `coordinate_assembly` are additive.

A **rejected argument** — a missing `query` or `variant_id`, an unknown
`assembly`, an out-of-range page — returns only `status` and `error`. No
request was made, so there is no code and no host.

### `tls_error`

| `reason` | means |
|---|---|
| `certificate_hostname_mismatch` | the certificate served does not name `myvariant.info` |
| `certificate_verify_failed` | the chain did not verify: expired, self-signed, untrusted, re-signed by an intercepting proxy, or a CA missing from this environment |
| `tls_handshake_failed` | the handshake failed for another reason, such as a protocol version error |
| `hostname_resolution_failed` | `myvariant.info` could not be resolved from this deployment; no request was made |

The reported symptom that motivated the code, built here from its text through
the real code path (an illustration, not an observed failure):

```json
{
  "status": "error",
  "coordinate_assembly": "hg38 (GRCh38)",
  "error": "MyVariant.info API request failed: … certificate verify failed: Hostname mismatch, certificate is not valid for 'myvariant.info'. …",
  "error_code": "tls_error",
  "request_host": "myvariant.info",
  "reason": "certificate_hostname_mismatch",
  "hint": "The certificate served for myvariant.info does not name that host, so the connection was not trusted and no data was returned. TLS verification is never disabled and the endpoint is never swapped. From the SAME deployment, compare the certificate with the host: openssl s_client -connect myvariant.info:443 -servername myvariant.info </dev/null | openssl x509 -noout -subject -issuer -dates -ext subjectAltName -- then check the proxy, VPN or DNS path the server uses."
}
```

`hint` always says to check from the **same** deployment. A certificate or
resolution failure is a property of the path from one machine to the host, and
a check from any other machine answers a different question.

## Diagnosing a `tls_error`

From the environment the server runs in:

```bash
# the certificate as that machine sees it, and whether it verifies
openssl s_client -connect myvariant.info:443 -servername myvariant.info </dev/null 2>/dev/null \
  | openssl x509 -noout -subject -issuer -dates -ext subjectAltName

# the chain, when the reason is certificate_verify_failed
openssl s_client -connect myvariant.info:443 -servername myvariant.info -showcerts </dev/null

# resolution, when the reason is hostname_resolution_failed
python -c "import socket; print(socket.getaddrinfo('myvariant.info', 443))"
```

Then check the proxy, VPN or firewall between the server and the host, and
which CA bundle the server process uses. `REQUESTS_CA_BUNDLE` and
`SSL_CERT_FILE` are the usual reasons a chain verifies in a shell and not in a
service.

For the record, the symptom could not be reproduced. On 2026-12-07 the public
endpoint completed the handshake under Python's default validation and served
a certificate with subject `CN=myvariant.info`, issuer
`CN=Amazon RSA 2048 M01, O=Amazon, C=US`, names `myvariant.info` and
`*.myvariant.info`, valid 2026-09-06 to 2027-03-22. That is why the failure has
a code of its own rather than a fix for one certificate: the next occurrence
has to be recognisable from the receipt alone.

## What is deliberately not done

- **TLS verification is never disabled.** No `verify=False`, on any path.
- **The endpoint is never swapped.** Not for another host and not for plain
  HTTP. The tools use `https://myvariant.info/v1` only.
- **Nothing is retried over an insecure channel.** A `tls_error` is final for
  that call.
- **Defaults are unchanged.** `assembly` still defaults to `hg19`, so a caller
  who never passes it gets exactly the frame — and now the label — it always
  got. No parameter was added or renamed.

A certificate that does not verify is a fact about the path between the
deployment and the host. Bypassing it would return data whose provenance could
not be vouched for.

## Related

gnomAD lookups carry their own request disclosure, with the same rule that a
build-bound id is only meaningful with its assembly beside it:
[`gnomad_get_variant`](gnomad_get_variant_request_provenance.md). A MyVariant
`_id` is never a key into gnomAD; bind a gnomAD allele with its own
`chrom-pos-ref-alt` id in the stated dataset.
