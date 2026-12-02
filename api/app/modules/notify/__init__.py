"""notify: tell department owners about new access requests. Card M4-06.

Best effort: a failed notification is logged and never blocks the request. Approval happens
only in the app, never from the notification.

- base.py              the notice, and the Notifier interface (one operation)
- discord_webhook.py   today's notifier: each department's Discord channel webhook
- access_requests.py   `notify_owners_of_request`, called by the router after a request commits
"""
