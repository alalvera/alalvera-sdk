# Alalvera SDKs

Send each finished conversation of your AI chatbot to [Alalvera](https://alalvera.net) for an independent audit of what the bot told your customers. Alalvera reports only proven errors, each with its evidence.

| Package | Install | Folder |
| --- | --- | --- |
| JavaScript and TypeScript (`@alalvera/sdk`) | `npm install @alalvera/sdk` | [`js/`](js/) |
| Python (`alalvera`) | `pip install alalvera` | [`python/`](python/) |

Both have no dependencies, never block or break the bot, and do nothing without an integration key, so local development needs nothing. Each folder's README has the quick start. Full instructions: [alalvera.net/sdk](https://alalvera.net/sdk).

## Releases

A tag publishes one package:

- `js-<version>` (for example `js-0.1.0`) stages `@alalvera/sdk` on npm with a provenance statement. The version goes live only after a maintainer approves it on npmjs.com with two-factor authentication.
- `py-<version>` (for example `py-0.1.0`) publishes `alalvera` on PyPI through trusted publishing.

The version in the tag must match the one in `js/package.json` or `python/pyproject.toml`; the workflow refuses a tag that does not.

## License

MIT. See [LICENSE](LICENSE). Questions: info@alalvera.net.
