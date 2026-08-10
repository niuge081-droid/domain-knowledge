## What changed

## Why

## Verification

- [ ] `python -m unittest discover -s tests -v`
- [ ] `python tools/public_safety_scan.py --root . --output /tmp/public-safety.json`
- [ ] `gitleaks dir --redact .`
- [ ] New fixtures and examples are synthetic or explicitly public
- [ ] No credentials, personal paths, private IDs, cookies, databases, logs, or Vault content
- [ ] Documentation matches the behavior actually tested

## Data and provider impact

Describe any change to local storage or data sent to an external provider.
