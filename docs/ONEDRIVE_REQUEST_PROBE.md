# Isolated file request connectivity test

This branch is not deployed to Render. It uses a standard public-repository
GitHub-hosted runner for a one-time development test. The owner must store the
existing upload-only link in the repository Actions secret ONEDRIVE_REQUEST_URL.
Never put the URL in source, workflow inputs, issue text, artifacts or logs.
Only the final step receives the secret. No credentials or bot data are copied.

A local browser fixture verifies the basic file chooser and success detection.
The real test uploads a unique, harmless text file and checks the browser's
success message. It cannot read the destination. The folder owner must verify
the resulting file independently before considering transport confirmed.

No recurring workflow, Render changes, order operations, deletion, archive
migration or additional compute subscription. This is browser UI automation,
not a supported anonymous Graph upload API. UI changes may break it. The
production backup credential scanner and restore verification remain required.
