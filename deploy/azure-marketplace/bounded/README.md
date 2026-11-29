# Checklist report prototype

An approved report counts checked and unchecked Markdown list items on one open issue in the configured GitHub repository. Required labels must be present. The reader fetches the issue again at approval and before execution. The report executor checks the signed revision, instance, generation, epoch, action and expiry and stores the counts for human review. It only receives a public verification key. Nothing posts the report to GitHub.

The synthetic integration test exercises these components directly. Run `python3 -B -m unittest discover -s deploy/azure-marketplace/bounded -v` with Python cryptography installed. The test substitutes GitHub responses and uses an ephemeral signing key. It intercepts socket and shell calls during report generation.

This prototype has no installed route or production signing service. The authenticated operator session, CSRF token validation, server-stored preview expiry, signer identity, operating-system isolation and installer health checks still require integration and testing. It does not activate the Codex issue queue or issue deployment-wide managed leases.
