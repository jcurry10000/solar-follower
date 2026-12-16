# Security policy

## The local protocol has no authentication

The protocol this software speaks (see `docs/drivers/pomcube-protocol.md`) is plaintext UDP with no encryption,
no key and no token. The unit obeys a command when it names the unit's DevCode. Therefore:

- Anyone on the same network who knows the DevCode can read the unit's data and change its
  configuration and schedule, including settings that affect the battery's output.
- Anyone who can see traffic on that network can read the DevCode, and the data, in clear text.
- The DevCode is an identifier you should treat like a password. Do not publish it, and do not put
  it in screenshots, logs or issues.

Recommended precautions:

- Keep the unit and the machine that controls it on a network you trust, and do not expose UDP
  port 11018 to the internet. Do not forward it through your router.
- If your router supports it, put the unit on its own VLAN and allow only the controlling machine to
  reach it.
- Keep `.env` readable only by you (`chmod 600 .env`). It holds the DevCode and, if you use them,
  your EV charger key and thermostat login.
- The ntfy topic name in `config/notify.json` is the only secret of the notification channel. Use a
  long random name.
- The MQTT broker started by `deploy/docker-compose.yml` allows anonymous connections, which is
  suitable only for a private home network. Add a password file for anything else.

## Reporting a problem in this project

If you find a vulnerability in this software, for example a way to make it send unintended writes
or leak identifiers, please report it privately through the repository's security advisory feature
(GitHub: the Security tab, "Report a vulnerability"). If that is not available, open an issue that
says only that you have a security report and ask for a private way to send it. Do not put exploit
details, identifiers or keys in a public issue.

We will acknowledge a report within a reasonable time, work on a fix and credit you if you wish.
This is a volunteer project, so we cannot promise a fixed response time.

## Problems in the unit's firmware or the vendor's services

Weaknesses of the battery's own firmware or of the vendor's cloud are outside this project, and
the project does not test, attack or document the vendor's cloud. Report those to the vendor.
