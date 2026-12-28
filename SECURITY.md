# Security policy

## Supported versions

Until 1.0, only the latest release gets security fixes.

## Reporting a vulnerability

Please don't open a public issue. Report it privately through GitHub instead:
go to the repository's **Security** tab and choose **Report a vulnerability**
([direct link](https://github.com/layline-dev/notion-core/security/advisories/new)).

Include what you found, how to reproduce it, and the versions of the package,
notion-client, httpx and Python you used. You should get a reply within a
week. Once a fix is released, the advisory is published, with credit to you
unless you'd rather not be named.

## Scope

These are the parts most likely to matter:

- **The token.** It should reach `https://api.notion.com` and nothing else.
  The package does not include it in its own diagnostics (a `ReadError`'s
  message, fields or `repr`, a record it logs, or the `repr` of a reader),
  does not copy Notion's error text into them, and never chains a
  `ReadError` to the exception it came from. It refuses IDs and pagination
  cursors that contain the token, literally or after one percent-decoding
  pass. Query filters and the content Notion returns are application data
  and are not inspected. Redirects are not followed, and unless
  `trust_env=True` is passed, proxy settings from the environment are
  ignored; a proxy you enable that way carries the request, token
  included, as its configuration allows. Report any path that sends or
  shows the token elsewhere.
- **Shared pacing state.** `SharedPacer` refuses a directory or file that
  another OS user owns or can access, and refuses platforms without POSIX
  file ownership. Report a way to make it use state another user controls.
- **Logging by other libraries.** httpx and httpcore log through the
  application's logging configuration. httpx's request lines (at `INFO`)
  hold object IDs, property IDs and cursors; httpcore's `DEBUG` records hold
  the status and headers of Notion's responses. The SDK's own log is
  discarded.
- **Request paths.** IDs are checked before they are put into a URL. Report
  an ID that passes the checks and changes which endpoint is called.
- **Notion's answers.** Malformed or incomplete answers raise errors instead
  of being returned in part. Report an answer that gets partial or looping
  results past the checks. An iteration that fails part-way has already
  yielded the items of earlier batches; see the README.
