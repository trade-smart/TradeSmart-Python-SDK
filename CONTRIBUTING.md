# Contributing

Thanks for helping improve the TradeSmart Python SDK. The SDK lives in `sdk-python/`; its
contributing guide has the setup, test and style instructions:
[sdk-python/CONTRIBUTING.md](sdk-python/CONTRIBUTING.md).

Each other SDK has a contributing guide of its own. The JavaScript SDK lives in its own repository,
[TradeSmart-JavaScript-SDK](https://github.com/trade-smart/TradeSmart-JavaScript-SDK); the
Java SDK lives in its own repository,
[TradeSmart-Java-SDK](https://github.com/trade-smart/TradeSmart-Java-SDK); and so do the .NET, Go
and Rust SDKs: [TradeSmart-DotNet-SDK](https://github.com/trade-smart/TradeSmart-DotNet-SDK),
[TradeSmart-Go-SDK](https://github.com/trade-smart/TradeSmart-Go-SDK) and
[TradeSmart-Rust-SDK](https://github.com/trade-smart/TradeSmart-Rust-SDK).

Language-neutral material lives at the root: documentation in [`docs/`](docs/README.md) and the
behaviour contract, conformance vectors and test fixtures in [`specifications/`](specifications/).
SDKs for other languages use the same contract, so keep it free of Python-specific code.

## Pull requests

- Keep changes focused and explain the reason for them.
- Add or update tests, and update the docs and the relevant CHANGELOG.
- Make sure the CI checks pass.
- No Developer Certificate of Origin sign-off is required.
- Be kind: see the [code of conduct](CODE_OF_CONDUCT.md).

## Never commit credentials

Do not commit tokens, secret keys, app keys, checksums, auth codes, or `.env` files. Tests and fixtures
must use synthetic values only. Report security issues privately as described in
[SECURITY.md](SECURITY.md).
