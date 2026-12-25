# Candidate Registration Render service

Copy templates/ and static/ into the existing candidate registration source
and redeploy candidate-registration-system. This update does not replace app.py.
It supports both the original candidate routes and the newer UDA routes.
Verify the UDA registration page and View Application Status after deployment.
If the server still returns HTTP 500, inspect the traceback in this service's
Render Logs for the failing GET request.
