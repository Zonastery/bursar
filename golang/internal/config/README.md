# Go v3 configuration contracts

The Go SDK remains independently versioned at v3. Its embedded configuration
schema is based on the authoring schema shipped at `golang/v3.1.7`, with the
`admission.policies.*.deferred_settlement` map added for the Go implementation
introduced after that tag. Update this schema with Go v3 changes; the Python v4
schema generator does not own it.

The versioned example and parity fixtures preserve v3-specific input shapes and
public methods from that release. Shared configuration cases without version
metadata apply to both versions. An explicitly versioned shared case runs only
for its listed SDK generations. New shared cases default to both generations.
