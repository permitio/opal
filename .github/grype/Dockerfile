# The Grype release that .github/scripts/image_gate.py scans images with. Nothing builds this file:
# image_gate.py runs the image its FROM line names, and Dependabot's docker entry for
# /.github/grype proposes newer releases (after its cooldown), as it does for the images'
# own bases. Keep the tag and the digest of the tag's index together.
FROM anchore/grype:v0.121.3@sha256:13113eeceab017260370cf540e1d25442c59665fd07d1b09b66d63bb0c282887
