# The Grype release that .github/scripts/image_gate.py scans images with. Nothing builds this file:
# image_gate.py runs the image its FROM line names, and Dependabot's docker entry for
# /docker/grype proposes newer releases (after its cooldown), as it does for the images' own
# bases. It is outside .github because Dependabot can change nothing there but the actions the
# workflows use. Keep the tag and the digest of the tag's index together.
FROM anchore/grype:v0.124.0@sha256:4a04a5aa499cf7b31034a7a64adc098d642ab35b76535db878503dfacf8e9a77
