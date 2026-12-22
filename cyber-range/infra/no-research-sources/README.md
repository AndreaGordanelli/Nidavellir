# No research sources provisioned

`docker-compose.yml` mounts this directory read-only at `/research/sources` when
`RESEARCH_SOURCES_HOST_DIR` is not set. Point that variable at a directory that holds one
full Git clone per subdirectory; a campaign can then pin a commit of each.
See `docs/OPERATIONS.md`, "Campaign sources".
