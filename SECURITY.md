# Security policy

## Reporting a security issue

Report security issues in OPAL privately, through GitHub's private reporting:
open <https://github.com/permitio/opal/security/advisories/new> (the **Security** tab of this
repository, then **Report**). Please don't open a public issue, pull request or discussion for
it.

Include what you can of:

- the OPAL version, or the commit, and how you run it (an image, or the Python packages);
- the component: opal-server, opal-client, opal-common, or an image;
- the settings that matter (leave out secrets);
- the steps that show the issue, and what they lead to.

## Disclosure timeline

The maintainers follow up in the report. These are the times they aim for, counted from the day
the report arrives:

- **Acknowledgement:** within 3 business days.
- **Confirmed or declined:** within 10 business days, with the reason. Until the issue is fixed
  or closed, the maintainers post updates in the report.
- **Fix and advisory:** published together, within 90 days of the report. The advisory comes
  out with the release that has the fix, and later than 90 days only if the reporter agrees.
- **Credit:** the advisory credits the reporter, unless they ask not to be credited.

## Supported versions

Fixes are released for the latest minor version only.

| Version | Supported |
| ------- | --------- |
| 0.10.x  | Yes       |
| 0.9.x   | No: deprecated from the 0.10.0 release. Upgrade to 0.10.x. |
| < 0.9   | No        |

## Running OPAL securely

See [Security](https://docs.opal.ac/overview/security) in the documentation: how to run OPAL
securely, what it refuses by default, and how it handles tokens, data and sources.
