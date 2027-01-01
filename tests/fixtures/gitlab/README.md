# Redacted GitLab Self-Managed recordings

Recorded on a disposable GitLab CE 19.7.0 instance (plan `free`) for #884.
Nothing here identifies a real host, person or credential:

- hosts are `gitlab.example.test`, never a real address;
- avatar links and the random part of token bot usernames are placeholders;
- the accounts existed only on that instance; credentials never appear;
- ids and timestamps are kept as recorded.

`issue_label_events_two_pages_200.json`
: `GET /projects/:id/issues/:iid/resource_label_events?per_page=100`, both
  pages with their pagination headers, plus `GET /users/:id` for each actor.
  A project access token bot adds `agent:implement` and a human removes it on
  page 1. Page 2 has the bot's second addition, its removal by another human
  and that human's own addition, which is the effective one. Page 1 also
  holds an event whose label was deleted later (`label: null`).

`project_autoclose_off_200.json`
: `GET /projects/:id` as the Agent Identity (Developer), with automatic
  issue closing turned off. It pins the field names startup reads, which
  the in-memory fake only copies from the code.
