# notion-core

A small, read-only, synchronous Notion reader built on the Python
[notion-client](https://github.com/ramnes/notion-sdk-py) SDK, a
community-maintained library.

> **Status: in development.** Nothing is released yet. This README grows with
> the code; the sections below describe what exists today.

It reads databases, data sources, pages, block children and property values,
and returns Notion's JSON as it arrives, checked before anything in it is
returned.

## What it does not do

- It never writes to Notion.
- It is not a general HTTP client: it talks to `https://api.notion.com` only.
- It does not recurse through block trees, convert content, or cache.
- It keeps no global clients and does nothing at import time.
- It has no async API.

## Compatibility

| | Supported |
|---|---|
| Python | 3.11, 3.12, 3.13, 3.14 |
| notion-client | 3.1 and later 3.x |
| httpx | 0.28.1 and later 0.x |

## Install

```console
pip install notion-core
```

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

BSD 3-Clause. See [LICENSE](LICENSE).
