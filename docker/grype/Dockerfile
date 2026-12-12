# The Grype release that .github/scripts/image_gate.py scans images with. Nothing builds this file:
# image_gate.py runs the image its FROM line names, and Dependabot's docker entry for
# /docker/grype proposes newer releases (after its cooldown), as it does for the images' own
# bases. It is outside .github because Dependabot can change nothing there but the actions the
# workflows use. Keep the tag and the digest of the tag's index together.
FROM anchore/grype:v0.122.1@sha256:661583704a253c0448ed63998b5ea2cd9d5a76ee71eedc4aed439b8ce3e93a1c
