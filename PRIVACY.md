# Privacy policy of merlin-desk

merlin-desk is a personal tool. One person runs it for himself on his own computer; it is not offered to anyone
else.

## Google Calendar

When its owner signs in with Google, merlin-desk asks for two permissions and nothing else:

- **Calendars this app creates** (`calendar.app.created`): it creates its own calendars ("Merlin …") and creates,
  moves and cancels events only in them.
- **View events in your calendars** (`calendar.events.readonly`): it reads the events of the calendars its owner
  names in its configuration, to list them to him.

It never adds guests, never sends invitations, and never changes or deletes events in any other calendar.

## Where the data goes

- The Google sign-in token is stored only on the owner's computer, readable only by the service.
- Event data is read when needed and shown to the owner: in his chat assistant and in a short morning message. It
  is not stored, sold, shared or used for advertising, and it is not sent anywhere except to the owner.
- merlin-desk talks to no service other than Google's sign-in and Calendar API and, when its owner configures a
  place for the weather, Open-Meteo's forecast API. That request carries only the place's coordinates (rounded to about a kilometre) and time zone,
  never calendar or Google data.
- Use of information received from Google APIs adheres to the Google API Services User Data Policy, including the
  Limited Use requirements.

## Revoking access

The owner can revoke access at any time at https://myaccount.google.com/permissions. Deleting the token file on his
computer has the same effect for merlin-desk.

## Contact

Questions: open an issue at https://github.com/ChristianNorbertBraun/merlin-desk/issues.
