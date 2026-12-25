# Candidate registration service

Apply app.patch to the existing app.py with git apply after checking it with
git apply --check. The included complete app.py is based on the Verify ID
Button release and is an alternative only for that same baseline. Copy the
templates and static files alongside the patched app. Redeploy
candidate-registration-system.

Use /odm/candidate/register and /uda/candidate/register concurrently. Each
URL fixes the party for the verified candidate session. Templates and server
changes should be deployed together. Candidate list locks remain per party.
Existing duplicate records are preserved. New cross-party applications are
checked at entry and under the existing transaction lock at save.
