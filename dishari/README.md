# Dishari compiler — standalone prototype
Python 3.10+, standard library only.

Run `python -m unittest -v` to execute tests.

```python
from verifier import verify
result = verify('Annual income must not exceed ₹2,50,000.')
print(result)
```

Files: normalizer.py extracts typed numerical entities with source offsets; verifier.py maps narrowly supported English sentences to candidates and checks bounds; test_compiler.py exercises valid and invalid inputs.

Integration: copy the modules into your compiler package and adapt imports and output to the agreed team schema. Decimal values are serialized as strings to preserve precision; offsets count Python Unicode characters. This is a proposed local contract, not the canonical shared rule schema. Candidate verification does not authorize publication or certify eligibility. Source authenticity, effective dates, applicability, multilingual text, compound conditions, and arbitrary legal prose require additional checks. Bigha and unspecified currencies are routed to review; different land units are not converted. Unsupported clauses trigger review for the whole result.
