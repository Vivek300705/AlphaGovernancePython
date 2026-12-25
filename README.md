# Alpha for Python (unofficial sample)

A Python client for the [Alpha Data API](https://docs.alpha.ac/api/overview): governance ratings, signals, attestation and webhooks. One file, standard library only, Python 3.9 or later. Built from the public docs by Vivek Kumar Sulaniya. Not affiliated with Alpha Governance PBC.

```
pip install git+https://github.com/Vivek300705/AlphaGovernancePython
```

The public Registry needs no key:

```python
from alpha_governance import company_record

print(company_record("hp-inc")["identity"]["display_name"])
```

Everything else needs a key that Alpha has approved:

```python
import os
from alpha_governance import Alpha

alpha = Alpha(os.environ["ALPHA_API_KEY"])
print(alpha.rating("MSFT")["rating"]["grade"])

signals, checkpoint = alpha.new_signals(since="2026-04-03T00:00:00Z")
for signal in signals:
    print(signal["ticker"], signal["title"])
# Save the checkpoint now, and pass it as since the next time.
```

Webhooks need the raw body:

```python
from alpha_governance import verify_webhook

def receive(raw_body, headers, secret):
    event = verify_webhook(raw_body, headers.get("X-Alpha-Signature"), secret)
    print(event["event"], event["data"]["ticker"])
```

## What it handles for you

- **ETags.** An answer that has not changed comes from memory, as the docs recommend.
- **The daily limit.** A 429 is raised at once with Alpha's own `resets_at`, unless Alpha says to come back within a minute.
- **Lost answers.** Reads are repeated. `attest()` and `create_webhook()` are sent only once, because a repeat could make a second one.
- **The signal feed.** `new_signals()` reads every page before it gives you the checkpoint, so no signal is skipped.
- **Errors.** `AlphaError` has `status`, `code` and `body`.

## Tests

`python -m unittest` runs against a local stand-in server, so it needs no key. `ALPHA_LIVE=1 python -m unittest` also reads one public record. Nothing has been run with a real key yet, so the answers come from the examples in the docs.
