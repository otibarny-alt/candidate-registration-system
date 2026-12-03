Candidate Registration Portal V1.84

Built cumulatively on V1.83 and the attached working V1.77 base.

- Protects both candidate-applicant gallery addresses with a registered-voter
  login page.
- Login requires a National ID and registered phone number belonging to the
  same active membership/voters-register record.
- Uses the existing authoritative PostgreSQL-first membership lookup, with the
  configured Kobo/CSV fallback behavior.
- Adds rate limiting, CSRF protection, private session access and voter logout.
- Candidate filters, selected-party banners, statuses and rejected/presidential
  exclusions remain unchanged after login.
