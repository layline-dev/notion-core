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

The part most likely to matter:

- **The token.** It should reach `https://api.notion.com` and nothing else.
  Report any path that sends or shows the credential elsewhere.
