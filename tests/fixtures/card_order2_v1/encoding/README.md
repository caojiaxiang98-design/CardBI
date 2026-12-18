# Synthetic encoding fixtures

These fixtures define the offline `exact-card-order2-header-detect-v1` contract.
They contain invented values only and are not retained SmartBI probe evidence.

`synthetic-exports.json` stores the exact UTF-8, UTF-8 BOM, and GB18030 source
exports as hexadecimal bytes, with independently fixed sizes and SHA-256 values.
The exports use CRLF records. Hex avoids Git line-ending conversion and the
repository's ignored CSV files; tests materialize bytes inside their workspace.

`canonical.json` stores the expected UTF-8 output as exact hexadecimal bytes,
without BOM and with LF records. It also labels this expectation as synthetic.
This representation survives checkout line-ending conversion and keeps plaintext
source headers out of retained evidence scans; no scanner rule is suppressed.
The merchant includes a supplementary Unicode character supported by all three
approved source encodings. No CLI version or reported encoding selects a decoder.
