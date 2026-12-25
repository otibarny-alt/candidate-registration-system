# Candidate registration service

Apply app.patch to the current candidate registration repository with
`git apply app.patch`, preserving any newer code in app.py. Copy the two
templates and static asset to their matching paths and deploy the
candidate-registration-system service.

The UDA registration screen links to /uda/candidate-access. Both screens
link back to the UDA launcher. The previous active-party check is still
enforced before creating a UDA candidate session.
