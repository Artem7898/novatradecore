# Security policy

## Supported versions

Security fixes for NovaTradeCore target the latest commit on `master`. The project tests Python 3.12 and 3.13 with Django 5.2 LTS. There are no separately maintained backport branches. If you run an older revision, include its commit or release tag in your report.

## Report a security concern privately

Email the maintainer, [Artem Alimpiev](mailto:alimpievne@gmail.com), at **alimpievne@gmail.com**. Use the subject `[NovaTradeCore security] <short summary>`. You may write in English or Russian.

Please include the following information when available.

- The affected version or commit, component and deployment mode.
- The expected behavior, what you observed and the potential impact.
- A minimal example using synthetic data in an environment you control.
- A way to contact you privately and your preference for attribution.

Keep sensitive details out of public issues, discussions, pull requests and CI logs. Omit credentials, private keys, tokens, raw trading records, customer data and complete environment files. If a credential was exposed, revoke or rotate it promptly through the issuing service.

## Coordinated disclosure

The maintainer reviews reports privately, follows up for clarification and coordinates the fix and disclosure with the reporter. Please allow time for affected deployments to apply the fix before sharing details publicly. If you have not received a reply after seven days, follow up in the same email thread.

## Updates and deployment

Follow the [changelog](CHANGELOG.md) and the [dependency update procedure](docs/dependency-management.md). Before deploying, review the [production configuration](docs/configuration.md) and [operations guide](docs/operations.md). Use dedicated production credentials and never deploy development or test settings.
